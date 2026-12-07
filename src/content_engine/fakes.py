"""Fakes for every outside tool. No network, no credentials, no live accounts."""
from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, Callable

from .models import Approval, Asset, ContentVersion, DeliveryJob, RunEvent, VersionState
from .ports import ProviderTimeout


class FakeDrive:
    def __init__(self, manifest_path: str | Path):
        data = json.loads(Path(manifest_path).read_text())
        self._files = {(f["drive_id"], f["file_id"]): f for f in data["files"]}
        self.write_calls = 0  # stays 0: the interface has no write methods

    def get_metadata(self, drive_id: str, file_id: str) -> dict[str, Any] | None:
        f = self._files.get((drive_id, file_id))
        return copy.deepcopy(f) if f else None


class InMemoryWorkStore:
    def __init__(self) -> None:
        self.assets: dict[str, Asset] = {}
        self.versions: dict[str, ContentVersion] = {}
        self.states: dict[str, VersionState] = {}
        self.approvals: dict[str, Approval] = {}
        self.jobs: dict[str, DeliveryJob] = {}
        self._events: list[RunEvent] = []

    def get_asset_by_intake_key(self, key):
        return next((a for a in self.assets.values() if a.intake_key == key), None)

    def put_asset(self, asset):
        self.assets[asset.asset_id] = asset

    def get_asset(self, asset_id):
        return self.assets.get(asset_id)

    def put_version(self, version, state):
        if version.version_id in self.versions:
            raise ValueError("versions are immutable; create a new version instead")
        self.versions[version.version_id] = version
        self.states[version.version_id] = state

    def get_version(self, version_id):
        if version_id not in self.versions:
            return None
        return self.versions[version_id], self.states[version_id]

    def set_version_state(self, state):
        self.states[state.version_id] = state

    def list_versions(self, brand_id):
        return [(v, self.states[v.version_id]) for v in self.versions.values() if v.brand_id == brand_id]

    def put_approval(self, approval):
        self.approvals[approval.approval_id] = approval

    def get_approval(self, approval_id):
        return self.approvals.get(approval_id)

    def get_job_by_key(self, key):
        return self.jobs.get(key)

    def put_job(self, job):
        self.jobs[job.idempotency_key] = job

    def add_event(self, event):
        self._events.append(event)

    def events(self):
        return list(self._events)


class FakeContentModel:
    """Deterministic stand-in for the Content Producer. `override` lets tests simulate a
    model that misbehaves (adds a price, invents a name, returns bad JSON)."""

    def __init__(self, override: Callable[[dict[str, Any]], dict[str, Any]] | None = None):
        self.override = override
        self.requests: list[dict[str, Any]] = []

    def draft(self, request: dict[str, Any]) -> dict[str, Any]:
        self.requests.append(copy.deepcopy(request))
        ctx = request["known_context"]
        facts = request["approved_facts"]
        name = ctx.get("dog_name")
        subject = name or "This pup"
        session = ctx.get("session_type") or "session"
        if ctx.get("weather") == "rainy":
            hook = f"Rainy day? {subject} still got the miles in."
        else:
            hook = f"{subject} on the slatmill today."
        notes = (ctx.get("notes") or "").strip()
        caption = f"{subject} showed up for a {session} today. "
        if notes:
            caption += notes + " "
        caption += f"We bring the {facts['service']} to you across {facts['service_area']}."
        duration = max(request["format"]["min_sec"], min(request["source_duration_sec"], request["format"]["max_sec"]))
        out = {
            "hook": hook,
            "caption": caption,
            "cta_id": "book_online" if "book_online" in request["allowed_cta_ids"] else request["allowed_cta_ids"][0],
            "edit_brief": {
                "shots": [
                    "0-3s: dog steps onto the slatmill (hook overlay)",
                    f"3-{duration - 4}s: steady pace, side angle",
                    f"{duration - 4}-{duration}s: end card with CTA",
                ],
                "text_overlays": [hook, "Book online"],
                "duration_sec": duration,
            },
            "dog_name_used": name,
        }
        return self.override(out) if self.override else out


class StagingOutbox:
    """Local outbox. Writes one JSON file per idempotency key when `directory` is set.

    fail_mode simulates provider trouble:
      "timeout_after_write"  - item is stored, then the call times out (outcome unknown)
      "timeout_before_write" - call times out and nothing is stored
    """

    def __init__(self, directory: str | Path | None = None, fail_mode: str | None = None):
        self.items: dict[str, dict[str, Any]] = {}
        self.put_calls = 0
        self.directory = Path(directory) if directory else None
        self.fail_mode = fail_mode
        if self.directory:
            self.directory.mkdir(parents=True, exist_ok=True)

    def put(self, idempotency_key: str, package: dict[str, Any]) -> str:
        self.put_calls += 1
        mode, self.fail_mode = self.fail_mode, None  # fail once, then behave
        if mode == "timeout_before_write":
            raise ProviderTimeout("simulated timeout before write")
        if idempotency_key not in self.items:  # the outbox itself is also idempotent
            self.items[idempotency_key] = package
            if self.directory:
                (self.directory / f"{idempotency_key}.json").write_text(json.dumps(package, indent=2))
        if mode == "timeout_after_write":
            raise ProviderTimeout("simulated timeout after write")
        return f"staging:{idempotency_key}"

    def lookup(self, idempotency_key: str) -> str | None:
        return f"staging:{idempotency_key}" if idempotency_key in self.items else None
