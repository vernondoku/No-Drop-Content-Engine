"""Brand configuration loading. Every brand is a JSON file; core code holds no brand facts."""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class BrandConfig:
    brand_id: str
    display_name: str
    config_version: str
    allowed_drive_ids: frozenset[str]
    approved_facts: dict[str, str]
    allowed_ctas: dict[str, str]
    destinations: dict[str, dict[str, Any]]
    formats: dict[str, dict[str, Any]]
    reviewers: frozenset[str]
    blocked_phrases: tuple[str, ...]
    prompt_version: str
    template_version: str

    def approved_strings(self) -> set[str]:
        return set(self.approved_facts.values()) | set(self.allowed_ctas.values())


REQUIRED = [
    "brand_id", "display_name", "config_version", "allowed_sources", "approved_facts",
    "allowed_ctas", "destinations", "formats", "reviewers", "prompt_version", "template_version",
]


def load_brand(path: str | Path) -> BrandConfig:
    return brand_from_dict(json.loads(Path(path).read_text()), source=str(path))


def brand_from_dict(raw: dict[str, Any], source: str = "<dict>") -> BrandConfig:
    path = source
    missing = [k for k in REQUIRED if k not in raw]
    if missing:
        raise ValueError(f"brand config {path} missing keys: {missing}")
    for dest_id, dest in raw["destinations"].items():
        if dest.get("mode") != "staging_outbox":
            # No live publishing destinations exist in this slice.
            raise ValueError(f"destination {dest_id} must use mode 'staging_outbox' in this build")
    return BrandConfig(
        brand_id=raw["brand_id"],
        display_name=raw["display_name"],
        config_version=raw["config_version"],
        allowed_drive_ids=frozenset(s["drive_id"] for s in raw["allowed_sources"]),
        approved_facts=dict(raw["approved_facts"]),
        allowed_ctas=dict(raw["allowed_ctas"]),
        destinations=dict(raw["destinations"]),
        formats=dict(raw["formats"]),
        reviewers=frozenset(raw["reviewers"]),
        blocked_phrases=tuple(p.lower() for p in raw.get("blocked_phrases", [])),
        prompt_version=raw["prompt_version"],
        template_version=raw["template_version"],
    )
