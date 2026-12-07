"""Deterministic hashing for idempotency keys and version-bound approval."""
from __future__ import annotations

import hashlib
import json
from typing import Any


def _h(payload: Any) -> str:
    data = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def intake_key(brand_id: str, drive_id: str, file_id: str) -> str:
    """One record per brand + source file, however often the clip is submitted."""
    return "in_" + _h(["intake", brand_id, drive_id, file_id])[:32]


def delivery_key(brand_id: str, version_id: str, destination_id: str) -> str:
    """One outbox item per brand + content version + destination."""
    return "dl_" + _h(["delivery", brand_id, version_id, destination_id])[:32]


def content_hash(*, brand_id: str, sources: list[tuple[str, str]], destination_id: str,
                 format_id: str, hook: str, caption: str, cta_text: str,
                 edit_brief: dict[str, Any]) -> str:
    """What the reviewer approves. Any change to caption, media or destination changes it."""
    return _h({
        "brand_id": brand_id,
        "sources": sorted(list(s) for s in sources),
        "destination_id": destination_id,
        "format_id": format_id,
        "hook": hook,
        "caption": caption,
        "cta_text": cta_text,
        "edit_brief": edit_brief,
    })
