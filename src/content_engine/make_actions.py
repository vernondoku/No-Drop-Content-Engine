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
        for table, rows in (records or {}).items():
            if table not in TABLES:
                raise ValueError(f"unknown table in records: {table}")
            for row in rows:
                self.tables.setdefault(table, {})[row["id"]] = dict(row.get("fields") or {})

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
            updates = [{"id": rid, "fields": _clean(self.tables[table][rid])}
                       for rid in sorted(self.updated.get(table, set()))]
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
    def __init__(self, existing_ref: str | None):
        self.existing_ref = existing_ref
        self.created: list[dict[str, Any]] = []

    def put(self, key, package):
        if self.existing_ref:
            return self.existing_ref
        self.created.append({"Idempotency Key": key, "Package JSON": json.dumps(package, indent=2),
                             "Version ID": package["version_id"], "Brand ID": package["brand_id"]})
        return f"staging:{key}"

    def lookup(self, key):
        return self.existing_ref


def _maybe_json(value: Any) -> Any:
    if isinstance(value, str) and value.strip()[:1] in ("{", "["):
        return json.loads(value)
    return value


def run(inp: dict[str, Any], brands: dict[str, dict[str, Any]]) -> dict[str, Any]:
    inp = {k: _maybe_json(v) for k, v in dict(inp).items()}
    action = inp.get("action")
    brand_configs: dict[str, BrandConfig] = {bid: brand_from_dict(raw, source=bid) for bid, raw in brands.items()}
    client = _RecordingClient(inp.get("records") or {})
    outbox = _StagingOutbox(inp.get("outbox_ref"))
    eng = Engine(
        brands=brand_configs,
        drive=_DriveFromInput(inp.get("drive_file")),
        store=AirtableWorkStore(client),
        model=_ModelFromInput(inp.get("model_output")),
        outbox=outbox,
        run_id=str(inp.get("run_id") or f"make-{uuid.uuid4().hex[:8]}"),
        new_id=lambda prefix: f"{prefix}_{uuid.uuid4().hex[:12]}",
    )

    brand_id = inp.get("brand_id")
    ok, reasons, result = True, [], {}
    try:
        if action == "intake":
            asset = eng.intake(inp["submission"])
            result = {"asset_id": asset.asset_id, "status": asset.status.value,
                      "hold_reasons": asset.hold_reasons, "intake_key": asset.intake_key}
        elif action == "draft":
            res = eng.generate_draft(brand_id, inp["asset_id"], inp["destination_id"], inp["format_id"])
            ok, reasons = res.version is not None and not res.reasons, res.reasons
            result = {"version_id": res.version.version_id if res.version else None,
                      "status": res.status.value if res.status else "not_generated",
                      "content_hash": res.version.content_hash if res.version else None}
        elif action == "edit":
            ch = inp.get("changes") or {}
            res = eng.edit(brand_id, inp["version_id"], inp["reviewer"], hook=ch.get("hook"),
                           caption=ch.get("caption"), cta_id=ch.get("cta_id"),
                           destination_id=ch.get("destination_id"))
            ok, reasons = not res.reasons, res.reasons
            result = {"version_id": res.version.version_id, "status": res.status.value,
                      "content_hash": res.version.content_hash}
        elif action == "approve":
            a = eng.approve(brand_id, inp["version_id"], inp["reviewer"], inp["seen_content_hash"])
            result = {"approval_id": a.approval_id}
        elif action == "reject":
            a = eng.reject(brand_id, inp["version_id"], inp["reviewer"], inp.get("note", ""))
            result = {"approval_id": a.approval_id}
        elif action == "deliver":
            d = eng.deliver(brand_id, inp["approval_id"])
            result = {"job_status": d.job.status.value, "idempotency_key": d.job.idempotency_key,
                      "duplicate_suppressed": d.duplicate_suppressed}
        else:
            ok, reasons = False, [f"unknown_action:{action}"]
    except Blocked as b:
        ok, reasons = False, b.reasons
    except (KeyError, TypeError, ValueError) as e:
        ok, reasons = False, [f"bad_input:{type(e).__name__}:{e}"]

    writes = client.writes()
    writes[OUTBOX] = {"create": outbox.created, "update": []}
    return {"ok": ok, "action": action, "reasons": reasons, "result": result, "writes": writes,
            "api_calls": api_calls(writes)}


def api_calls(writes: dict[str, dict[str, list]]) -> list[dict[str, Any]]:
    """Ready-to-send bodies for Make's "Airtable > Make an API call" module (10 records max
    per call). Make adds the base ID and uses its own Airtable connection for auth."""
    calls: list[dict[str, Any]] = []
    for table, w in writes.items():
        path = "/" + quote(table)
        for i in range(0, len(w["create"]), 10):
            body = {"records": [{"fields": f} for f in w["create"][i:i + 10]], "typecast": True}
            calls.append({"method": "POST", "table": table, "path": path, "body": json.dumps(body)})
        for i in range(0, len(w["update"]), 10):
            body = {"records": w["update"][i:i + 10], "typecast": True}
            calls.append({"method": "PATCH", "table": table, "path": path, "body": json.dumps(body)})
    return calls
