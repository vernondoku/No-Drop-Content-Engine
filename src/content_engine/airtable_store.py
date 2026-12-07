"""WorkStore backed by Airtable. Field names match airtable/schema.json.

The adapter talks to Airtable through `AirtableClient`, a tiny interface. Tests use
FakeAirtableClient. A real client (REST, or calls relayed from Make) plugs in later; no token
is read or stored by this module.

Airtable has no unique constraints, so idempotency relies on look-up-before-create by key.
Concurrent writers for the same key must be serialized upstream (one Make scenario run per
key at a time). Content versions are written once; only Status fields are ever updated.
"""
from __future__ import annotations

import itertools
import json
from typing import Any, Protocol

from .models import (Approval, Asset, AssetStatus, ContentVersion, DeliveryJob, ErrorClass,
                     JobStatus, Permission, RunEvent, SourceRef, VersionState, VersionStatus)

ASSETS, VERSIONS, APPROVALS, JOBS, EVENTS = "Assets", "Content Versions", "Approvals", "Delivery Jobs", "Run Events"


class AirtableClient(Protocol):
    def list_records(self, table: str, match: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """Records as {"id": rec_id, "fields": {...}}; `match` = exact field equality filter."""
    def create_record(self, table: str, fields: dict[str, Any]) -> dict[str, Any]: ...
    def update_record(self, table: str, record_id: str, fields: dict[str, Any]) -> dict[str, Any]: ...


class FakeAirtableClient:
    """In-memory Airtable. Mimics Airtable by omitting empty fields from returned records."""

    def __init__(self) -> None:
        self.tables: dict[str, dict[str, dict[str, Any]]] = {}
        self._ids = itertools.count(1)
        self.calls: list[tuple[str, str]] = []

    def list_records(self, table, match=None):
        self.calls.append(("list", table))
        rows = self.tables.get(table, {})
        out = []
        for rid, fields in rows.items():
            if match and any(fields.get(k) != v for k, v in match.items()):
                continue
            out.append({"id": rid, "fields": {k: v for k, v in fields.items() if v not in (None, "", False)}})
        return out

    def create_record(self, table, fields):
        self.calls.append(("create", table))
        rid = f"rec{next(self._ids):06d}"
        self.tables.setdefault(table, {})[rid] = dict(fields)
        return {"id": rid, "fields": dict(fields)}

    def update_record(self, table, record_id, fields):
        self.calls.append(("update", table))
        self.tables[table][record_id].update(fields)
        return {"id": record_id, "fields": dict(self.tables[table][record_id])}


def _j(value: Any) -> str:
    return json.dumps(value, sort_keys=True)


class AirtableWorkStore:
    def __init__(self, client: AirtableClient):
        self.c = client
        self._seq = itertools.count(1)

    # ----- helpers -----
    def _one(self, table: str, field: str, value: str) -> dict[str, Any] | None:
        rows = self.c.list_records(table, {field: value})
        if len(rows) > 1:
            raise RuntimeError(f"duplicate {field}={value} in {table}; refusing to guess")
        return rows[0] if rows else None

    def _upsert(self, table: str, key_field: str, fields: dict[str, Any]) -> None:
        row = self._one(table, key_field, fields[key_field])
        if row is None:
            self.c.create_record(table, fields)
        else:
            self.c.update_record(table, row["id"], fields)

    # ----- assets -----
    @staticmethod
    def _asset_fields(a: Asset) -> dict[str, Any]:
        return {
            "Asset ID": a.asset_id, "Brand ID": a.brand_id, "Drive ID": a.source.drive_id,
            "Drive File ID": a.source.file_id, "Intake Key": a.intake_key, "Permission": a.permission.value,
            "Evidence JSON": _j(a.evidence), "Privacy Flag": a.privacy_flag,
            "Known Context JSON": _j(a.known_context), "Submitted By": a.submitted_by,
            "Status": a.status.value, "Hold Reasons": "\n".join(a.hold_reasons),
        }

    @staticmethod
    def _asset(f: dict[str, Any]) -> Asset:
        return Asset(
            asset_id=f["Asset ID"], brand_id=f["Brand ID"], source=SourceRef(f["Drive ID"], f["Drive File ID"]),
            permission=Permission(f["Permission"]), evidence=json.loads(f.get("Evidence JSON") or "[]"),
            privacy_flag=bool(f.get("Privacy Flag", False)),
            known_context=json.loads(f.get("Known Context JSON") or "{}"), intake_key=f["Intake Key"],
            submitted_by=f.get("Submitted By", ""), status=AssetStatus(f["Status"]),
            hold_reasons=[r for r in (f.get("Hold Reasons") or "").split("\n") if r],
        )

    def get_asset_by_intake_key(self, key):
        row = self._one(ASSETS, "Intake Key", key)
        return self._asset(row["fields"]) if row else None

    def put_asset(self, asset):
        self._upsert(ASSETS, "Asset ID", self._asset_fields(asset))

    def get_asset(self, asset_id):
        row = self._one(ASSETS, "Asset ID", asset_id)
        return self._asset(row["fields"]) if row else None

    # ----- versions -----
    def put_version(self, version, state):
        if self._one(VERSIONS, "Version ID", version.version_id):
            raise ValueError("versions are immutable; create a new version instead")
        v = version
        self.c.create_record(VERSIONS, {
            "Version ID": v.version_id, "Brand ID": v.brand_id, "Status": state.status.value,
            "Status Reasons": "\n".join(state.reasons), "Hook": v.hook, "Caption": v.caption,
            "CTA ID": v.cta_id, "CTA Text": v.cta_text, "Destination ID": v.destination_id,
            "Format ID": v.format_id, "Asset IDs": ",".join(v.asset_ids),
            "Sources JSON": _j([[s.drive_id, s.file_id] for s in v.sources]),
            "Edit Brief JSON": _j(v.edit_brief), "Content Hash": v.content_hash,
            "Parent Version ID": v.parent_version_id or "", "Prompt Version": v.prompt_version,
            "Template Version": v.template_version, "Config Version": v.config_version,
            "Created By": v.created_by, "Created At": v.created_at,
        })

    @staticmethod
    def _version(f: dict[str, Any]) -> tuple[ContentVersion, VersionState]:
        v = ContentVersion(
            version_id=f["Version ID"], brand_id=f["Brand ID"],
            asset_ids=tuple(x for x in (f.get("Asset IDs") or "").split(",") if x),
            sources=tuple(SourceRef(d, fid) for d, fid in json.loads(f["Sources JSON"])),
            destination_id=f["Destination ID"], format_id=f["Format ID"], hook=f["Hook"],
            caption=f["Caption"], cta_id=f["CTA ID"], cta_text=f["CTA Text"],
            edit_brief=json.loads(f["Edit Brief JSON"]), prompt_version=f.get("Prompt Version", ""),
            template_version=f.get("Template Version", ""), config_version=f.get("Config Version", ""),
            created_by=f.get("Created By", ""), created_at=f.get("Created At", ""),
            parent_version_id=f.get("Parent Version ID") or None, content_hash=f["Content Hash"],
        )
        s = VersionState(v.version_id, VersionStatus(f["Status"]),
                         [r for r in (f.get("Status Reasons") or "").split("\n") if r])
        return v, s

    def get_version(self, version_id):
        row = self._one(VERSIONS, "Version ID", version_id)
        return self._version(row["fields"]) if row else None

    def set_version_state(self, state):
        row = self._one(VERSIONS, "Version ID", state.version_id)
        if row is None:
            raise KeyError(state.version_id)
        self.c.update_record(VERSIONS, row["id"], {"Status": state.status.value,
                                                   "Status Reasons": "\n".join(state.reasons)})

    def list_versions(self, brand_id):
        return [self._version(r["fields"]) for r in self.c.list_records(VERSIONS, {"Brand ID": brand_id})]

    # ----- approvals -----
    def put_approval(self, a):
        self._upsert(APPROVALS, "Approval ID", {
            "Approval ID": a.approval_id, "Brand ID": a.brand_id, "Version ID": a.version_id,
            "Content Hash": a.content_hash, "Destination ID": a.destination_id, "Decision": a.decision,
            "Reviewer": a.reviewer, "Timestamp": a.timestamp, "Note": a.note,
        })

    def get_approval(self, approval_id):
        row = self._one(APPROVALS, "Approval ID", approval_id)
        if not row:
            return None
        f = row["fields"]
        return Approval(f["Approval ID"], f["Brand ID"], f["Version ID"], f["Content Hash"],
                        f["Destination ID"], f["Decision"], f["Reviewer"], f["Timestamp"], f.get("Note", ""))

    # ----- delivery jobs -----
    def get_job_by_key(self, key):
        row = self._one(JOBS, "Idempotency Key", key)
        if not row:
            return None
        f = row["fields"]
        return DeliveryJob(f["Job ID"], f["Brand ID"], f["Version ID"], f["Destination ID"],
                           f["Idempotency Key"], JobStatus(f["Status"]), f.get("Provider Ref") or None,
                           int(f.get("Attempts", 0)))

    def put_job(self, job):
        self._upsert(JOBS, "Idempotency Key", {
            "Idempotency Key": job.idempotency_key, "Job ID": job.job_id, "Brand ID": job.brand_id,
            "Version ID": job.version_id, "Destination ID": job.destination_id,
            "Status": job.status.value, "Provider Ref": job.provider_ref or "", "Attempts": job.attempts,
        })

    # ----- run events -----
    def add_event(self, e):
        seq = next(self._seq)
        self.c.create_record(EVENTS, {
            "Event": f"{e.run_id}#{seq}", "Seq": seq, "Run ID": e.run_id, "Stage": e.stage,
            "Outcome": e.outcome, "Brand ID": e.brand_id or "", "Ref": e.ref or "",
            "Error Class": e.error_class.value if e.error_class else "", "Detail": e.detail,
        })

    def events(self):
        rows = sorted(self.c.list_records(EVENTS), key=lambda r: r["fields"].get("Seq", 0))
        out = []
        for r in rows:
            f = r["fields"]
            out.append(RunEvent(f["Run ID"], f["Stage"], f["Outcome"], f.get("Brand ID") or None,
                                f.get("Ref") or None,
                                ErrorClass(f["Error Class"]) if f.get("Error Class") else None,
                                f.get("Detail", "")))
        return out
