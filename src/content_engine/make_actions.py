"""Stateless entry point for Make's Code module.

Make owns Airtable reads and writes (through its own Airtable connection, so no token lives in
this code). For each step, the scenario:
  1. searches Airtable for the records the step needs,
  2. passes them to `run()` together with the action and its arguments,
  3. applies the writes that `run()` returns (creates and updates, per table).

Inside, `run()` loads the records into an in-memory Airtable, runs the same Engine the tests
use, and reports what changed. So Make gets exactly the tested behavior, with no logic copied
into scenario filters.

Input (the Code module's `input` dict; nested values may be JSON strings):
  action:      "intake" | "draft" | "edit" | "approve" | "reject" | "deliver"
  brand_id:    a brand ID from brands/*.json
  records:     {"Assets": [{"id": "rec..", "fields": {...}}], "Content Versions": [...], ...}
  drive_file:  {"drive_id", "file_id", "duration_sec"}      (intake, draft)
  submission:  intake contract dict                          (intake)
  asset_id, destination_id, format_id, model_output          (draft; model_output optional)
  version_id, reviewer, seen_content_hash, note, changes     (edit / approve / reject)
  approval_id, outbox_ref                                     (deliver; outbox_ref if the staging
                                                               outbox already holds this key)
Output:
  ok, reasons, result, writes: {table: {"create": [fields], "update": [{"id", "fields"}]}}
"""
from __future__ import annotations

import json
import re
import uuid
from typing import Any
from urllib.parse import quote

from .airtable_store import (APPROVALS, ASSETS, EVENTS, JOBS, VERSIONS, AirtableWorkStore,
                             FakeAirtableClient)
from .brand import BrandConfig, brand_from_dict
from .engine import Blocked, Engine
from .fakes import FakeContentModel

TABLES = (ASSETS, VERSIONS, APPROVALS, JOBS, EVENTS)
OUTBOX = "Staging Outbox"


class _RecordingClient(FakeAirtableClient):
    """In-memory Airtable preloaded with Make's search results; remembers what changed."""

    def __init__(self, records: dict[str, list[dict[str, Any]]]):
        super().__init__()
        self.created: dict[str, list[str]] = {}
        self.updated: dict[str, set[str]] = {}
        self.original: dict[tuple[str, str], dict[str, Any]] = {}
        for table, rows in (records or {}).items():
            if table not in TABLES:
                raise ValueError(f"unknown table in records: {table}")
            for row in _rows(rows):
                self.tables.setdefault(table, {})[row["id"]] = dict(row.get("fields") or {})
                self.original[(table, row["id"])] = dict(row.get("fields") or {})

    def create_record(self, table, fields):
        rec = super().create_record(table, fields)
        rec_id = "new_" + rec["id"]
        self.tables[table][rec_id] = self.tables[table].pop(rec["id"])
        self.created.setdefault(table, []).append(rec_id)
        return {"id": rec_id, "fields": dict(fields)}

    def update_record(self, table, record_id, fields):
        out = super().update_record(table, record_id, fields)
        if not record_id.startswith("new_"):
            self.updated.setdefault(table, set()).add(record_id)
        return out

    def writes(self) -> dict[str, dict[str, list]]:
        out: dict[str, dict[str, list]] = {}
        for table in TABLES:
            creates = [_clean(self.tables[table][rid]) for rid in self.created.get(table, [])]
            updates = []
            for rid in sorted(self.updated.get(table, set())):
                # Send only changed fields: rows from Airtable also hold computed fields
                # (created / last-modified time) that Airtable refuses on write.
                before = self.original.get((table, rid), {})
                changed = {k: v for k, v in self.tables[table][rid].items() if before.get(k) != v}
                if changed:
                    updates.append({"id": rid, "fields": changed})
            out[table] = {"create": creates, "update": updates}
        return out


def _clean(fields: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in fields.items() if v is not None}


class _ModelFromInput:
    """Uses the model output Make got from its AI step; falls back to the fixture template."""

    def __init__(self, model_output: dict[str, Any] | None):
        self.model_output = model_output
        self.fallback = FakeContentModel()

    def draft(self, request):
        return self.model_output if self.model_output is not None else self.fallback.draft(request)


class _DriveFromInput:
    def __init__(self, drive_file: dict[str, Any] | None):
        self.f = drive_file or {}

    def get_metadata(self, drive_id, file_id):
        if self.f.get("drive_id") == drive_id and self.f.get("file_id") == file_id:
            return dict(self.f)
        return None


class _StagingOutbox:
    """Staging Outbox rows Make found for this version; `put` only records a create."""

    def __init__(self, existing_ref: str | None, rows: Any = None):
        self.existing_ref = existing_ref
        self.keys = {r.get("fields", {}).get("Idempotency Key") for r in _rows(rows)}
        self.created: list[dict[str, Any]] = []

    def put(self, key, package):
        existing = self.lookup(key)
        if existing:
            return existing
        self.created.append({"Idempotency Key": key, "Package JSON": json.dumps(package, indent=2),
                             "Version ID": package["version_id"], "Brand ID": package["brand_id"]})
        return f"staging:{key}"

    def lookup(self, key):
        if self.existing_ref:
            return self.existing_ref
        return f"staging:{key}" if key in self.keys else None


def _rows(value: Any) -> list[dict[str, Any]]:
    """Accepts a list of Airtable records, a JSON string of one, or Make's empty value."""
    value = _maybe_json(value)
    if not value:
        return []
    if isinstance(value, dict):
        value = value.get("records", [value])
    return [r for r in value if isinstance(r, dict) and r.get("id")]


def _maybe_json(value: Any) -> Any:
    if isinstance(value, str) and value.strip()[:1] in ("{", "["):
        return json.loads(value)
    return value


INTAKE_REQUESTS = "Intake Requests"


def _engine(inp: dict[str, Any], brands: dict[str, dict[str, Any]], records: dict[str, Any],
            drive_file: dict[str, Any] | None, outbox: _StagingOutbox):
    brand_configs = {bid: brand_from_dict(raw, source=bid) for bid, raw in brands.items()}
    client = _RecordingClient(records)
    eng = Engine(
        brands=brand_configs,
        drive=_DriveFromInput(drive_file),
        store=AirtableWorkStore(client),
        model=_ModelFromInput(inp.get("model_output")),
        outbox=outbox,
        run_id=str(inp.get("run_id") or f"make-{uuid.uuid4().hex[:8]}"),
        new_id=lambda prefix: f"{prefix}_{uuid.uuid4().hex[:12]}",
    )
    return eng, client, brand_configs


_TABLE_IDS: dict[str, str] = {}


def _finish(action, ok, reasons, result, client, outbox, extra_updates=None):
    writes = client.writes()
    writes[OUTBOX] = {"create": outbox.created, "update": []}
    for table, rows in (extra_updates or {}).items():
        writes.setdefault(table, {"create": [], "update": []})["update"] += rows
    return {"ok": ok, "action": action, "reasons": reasons, "result": result, "writes": writes,
            "api_calls": api_calls(writes, _TABLE_IDS)}


def _summary(ok: bool, reasons: list[str], result: dict[str, Any]) -> str:
    return json.dumps({"ok": ok, "reasons": reasons, **result}, sort_keys=True)


def run(inp: dict[str, Any], brands: dict[str, dict[str, Any]]) -> dict[str, Any]:
    inp = {k: _maybe_json(v) for k, v in dict(inp).items()}
    _TABLE_IDS.clear()
    _TABLE_IDS.update(inp.get("table_ids") or {})
    action = inp.get("action")
    if action == "intake_and_draft":
        return _intake_and_draft(inp, brands)
    if action == "review":
        return _review(inp, brands)
    outbox = _StagingOutbox(inp.get("outbox_ref"))
    eng, client, _ = _engine(inp, brands, inp.get("records") or {}, inp.get("drive_file"), outbox)

    brand_id = inp.get("brand_id")
    ok, reasons, result = True, [], {}
    try:
        if action == "intake":
            asset = eng.intake(inp["submission"])
            result = {"asset_id": asset.asset_id, "status": asset.status.value,
                      "hold_reasons": asset.hold_reasons, "intake_key": asset.intake_key}
        elif action == "draft":
            ok, reasons, result = _draft(eng, brand_id, inp["asset_id"], inp["destination_id"], inp["format_id"])
        elif action == "edit":
            ok, reasons, result = _edit(eng, brand_id, inp["version_id"], inp["reviewer"], inp.get("changes") or {})
        elif action == "approve":
            a = eng.approve(brand_id, inp["version_id"], inp["reviewer"], inp["seen_content_hash"])
            result = {"approval_id": a.approval_id}
        elif action == "reject":
            a = eng.reject(brand_id, inp["version_id"], inp["reviewer"], inp.get("note", ""))
            result = {"approval_id": a.approval_id}
        elif action == "deliver":
            result = _deliver(eng, brand_id, inp["approval_id"])
        else:
            ok, reasons = False, [f"unknown_action:{action}"]
    except Blocked as b:
        ok, reasons = False, b.reasons
    except (KeyError, TypeError, ValueError) as e:
        ok, reasons = False, [f"bad_input:{type(e).__name__}:{e}"]
    return _finish(action, ok, reasons, result, client, outbox)


def _draft(eng, brand_id, asset_id, destination_id, format_id):
    res = eng.generate_draft(brand_id, asset_id, destination_id, format_id)
    ok = res.version is not None and not res.reasons
    return ok, res.reasons, {"version_id": res.version.version_id if res.version else None,
                             "status": res.status.value if res.status else "not_generated",
                             "content_hash": res.version.content_hash if res.version else None}


def _edit(eng, brand_id, version_id, reviewer, ch):
    res = eng.edit(brand_id, version_id, reviewer, hook=ch.get("hook") or None,
                   caption=ch.get("caption") or None, cta_id=ch.get("cta_id") or None,
                   destination_id=ch.get("destination_id") or None)
    return not res.reasons, res.reasons, {"version_id": res.version.version_id, "status": res.status.value,
                                          "content_hash": res.version.content_hash}


def _deliver(eng, brand_id, approval_id):
    d = eng.deliver(brand_id, approval_id)
    return {"job_status": d.job.status.value, "idempotency_key": d.job.idempotency_key,
            "duplicate_suppressed": d.duplicate_suppressed}


def _json_field(value: Any, default: Any) -> Any:
    value = _maybe_json(value)
    return default if value in (None, "") else value


def _form_evidence(f: dict[str, Any]) -> list[dict[str, str]]:
    """Evidence from the intake form's plain fields. No reference means no evidence (fail closed)."""
    kind, ref = (f.get("Evidence Type") or "").strip(), (f.get("Evidence Reference") or "").strip()
    return [{"kind": kind, "ref": ref}] if kind and ref else []


def _form_context(f: dict[str, Any]) -> dict[str, Any]:
    return {"dog_name": (f.get("Dog Name") or "").strip() or None,
            "session_type": (f.get("Session Type") or "").strip() or "slatmill session",
            "notes": (f.get("Notes") or "").strip()}


_LINK_ID = re.compile(r"(?:/d/|/folders/|[?&]id=)([A-Za-z0-9_-]{10,})")


def _file_id(f: dict[str, Any]) -> str | None:
    """Drive File ID if typed, else the ID pulled out of a pasted share link."""
    fid = (f.get("Drive File ID") or "").strip()
    if fid:
        return fid
    m = _LINK_ID.search(f.get("Share Link") or "")
    return m.group(1) if m else None


def _drive_id(f: dict[str, Any], brands: dict[str, dict[str, Any]]) -> str | None:
    """Drive ID if given, else the brand's default intake source (the watched test folder)."""
    did = (f.get("Drive ID") or "").strip()
    if did:
        return did
    return (brands.get(f.get("Brand ID") or "") or {}).get("default_drive_id")


def _seconds(value: Any) -> int | None:
    """Clip length as whole seconds: a number (Airtable duration fields arrive as seconds)
    or text like "2:33" / "0:02:33". Empty or unreadable gives None (fail closed)."""
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        return int(round(value))
    parts = str(value).strip().split(":")
    try:
        nums = [float(p) for p in parts]
    except ValueError:
        return None
    if len(nums) > 3:
        return None
    total = 0.0
    for n in nums:
        total = total * 60 + n
    return int(round(total))


def _intake_and_draft(inp: dict[str, Any], brands: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Scenario A in one call. `request` is the Intake Requests record ({id, fields}) and
    `assets` the Assets rows for its Drive file. Marks the request Processed with the result."""
    req = _maybe_json(inp.get("request")) or {}
    f = dict(req.get("fields") or {})
    f["Brand ID"] = (f.get("Brand ID") or "").strip().lower() or None  # brand IDs are lowercase
    f["Drive File ID"], f["Drive ID"] = _file_id(f), _drive_id(f, brands)
    drive_file = None
    secs = _seconds(f.get("Duration Sec"))
    if secs is None:
        secs = _seconds(f.get("Length"))
    if secs is not None:
        drive_file = {"drive_id": f.get("Drive ID"), "file_id": f.get("Drive File ID"),
                      "duration_sec": secs}
    outbox = _StagingOutbox(None)
    eng, client, cfgs = _engine(inp, brands, {ASSETS: inp.get("assets")}, drive_file, outbox)
    ok, reasons, result = True, [], {}
    try:
        sub = {"brand_id": f.get("Brand ID"), "drive_id": f.get("Drive ID"), "file_id": f.get("Drive File ID"),
               "submitted_by": f.get("Submitted By"), "permission": f.get("Permission"),
               "evidence": _json_field(f.get("Evidence JSON"), None) or _form_evidence(f),
               "privacy_flag": bool(f.get("Privacy Flag")),
               "known_context": _json_field(f.get("Known Context JSON"), None) or _form_context(f)}
        asset = eng.intake(sub)
        result = {"asset_id": asset.asset_id, "asset_status": asset.status.value,
                  "hold_reasons": asset.hold_reasons}
        if asset.status.value == "cataloged":
            brand = cfgs[sub["brand_id"]]
            dest = inp.get("destination_id") or next(iter(brand.destinations))
            fmt = inp.get("format_id") or next(iter(brand.formats))
            ok, reasons, draft = _draft(eng, sub["brand_id"], asset.asset_id, dest, fmt)
            result.update(draft)
        else:
            ok, reasons = False, list(asset.hold_reasons) or [f"asset_{asset.status.value}"]
    except Blocked as b:
        ok, reasons = False, b.reasons
    except (KeyError, TypeError, ValueError) as e:
        ok, reasons = False, [f"bad_input:{type(e).__name__}:{e}"]
    extra = {}
    if req.get("id"):
        done = {"Processed": True, "Result": _summary(ok, reasons, result)}
        orig = req.get("fields") or {}
        for k in ("Drive ID", "Drive File ID"):  # record IDs resolved from a share link / default folder
            if f.get(k) and f[k] != orig.get(k):
                done[k] = f[k]
        extra[INTAKE_REQUESTS] = [{"id": req["id"], "fields": done}]
    return _finish("intake_and_draft", ok, reasons, result, client, outbox, extra)


def _review(inp: dict[str, Any], brands: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Scenario B in one call. `version` is the Content Versions record the reviewer marked;
    `assets`, `jobs`, `outbox` are the rows Make found for it. Approve also delivers to the
    staging outbox. Writes the outcome to the row's Review Result."""
    row = _maybe_json(inp.get("version")) or {}
    f = row.get("fields") or {}
    outbox = _StagingOutbox(None, inp.get("outbox"))
    records = {VERSIONS: [row] if row.get("id") else [], ASSETS: inp.get("assets"), JOBS: inp.get("jobs")}
    ok, reasons, result = True, [], {}
    try:
        eng, client, _ = _engine(inp, brands, records, None, outbox)
    except (KeyError, TypeError, ValueError) as e:
        return {"ok": False, "action": "review", "reasons": [f"bad_input:{type(e).__name__}:{e}"],
                "result": {}, "writes": {}, "api_calls": []}
    brand_id, version_id = f.get("Brand ID"), f.get("Version ID")
    decision = (f.get("Review Action") or "").strip().lower()
    reviewer = f.get("Reviewer") or ""
    try:
        if decision == "approve":
            a = eng.approve(brand_id, version_id, reviewer, f.get("Content Hash") or "")
            result = {"approval_id": a.approval_id}
            result.update(_deliver(eng, brand_id, a.approval_id))
        elif decision == "reject":
            a = eng.reject(brand_id, version_id, reviewer, f.get("Review Note") or "")
            result = {"approval_id": a.approval_id}
        elif decision == "edit":
            ok, reasons, result = _edit(eng, brand_id, version_id, reviewer,
                                        {"hook": f.get("Edit Hook"), "caption": f.get("Edit Caption")})
        else:
            ok, reasons = False, [f"unknown_review_action:{decision or 'empty'}"]
    except Blocked as b:
        ok, reasons = False, b.reasons
    except (KeyError, TypeError, ValueError) as e:
        ok, reasons = False, [f"bad_input:{type(e).__name__}:{e}"]
    if row.get("id"):
        client.tables[VERSIONS][row["id"]]["Review Result"] = _summary(ok, reasons, result)
        client.updated.setdefault(VERSIONS, set()).add(row["id"])
    return _finish("review", ok, reasons, result, client, outbox)


def api_calls(writes: dict[str, dict[str, list]], table_ids: dict[str, str] | None = None) -> list[dict[str, Any]]:
    """Ready-to-send bodies for Make's "Airtable > Make an API call" module (10 records max
    per call). Make adds the base ID and uses its own Airtable connection for auth."""
    calls: list[dict[str, Any]] = []
    for table, w in writes.items():
        # Table IDs (tbl...) avoid URL-encoding table names, which Make can encode twice.
        path = "/" + (table_ids or {}).get(table, quote(table))
        for i in range(0, len(w["create"]), 10):
            body = {"records": [{"fields": f} for f in w["create"][i:i + 10]], "typecast": True}
            calls.append({"method": "POST", "table": table, "path": path, "body": json.dumps(body)})
        for i in range(0, len(w["update"]), 10):
            body = {"records": w["update"][i:i + 10], "typecast": True}
            calls.append({"method": "PATCH", "table": table, "path": path, "body": json.dumps(body)})
    return calls
