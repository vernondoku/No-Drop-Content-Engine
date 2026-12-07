"""Validation for the intake contract and for model output. Plain code, no dependencies."""
from __future__ import annotations

from typing import Any

from .models import Permission


class ValidationError(ValueError):
    pass


INTAKE_FIELDS = {
    "brand_id": str, "drive_id": str, "file_id": str, "submitted_by": str,
    "permission": str, "evidence": list, "privacy_flag": bool, "known_context": dict,
}


def validate_intake(sub: dict[str, Any]) -> None:
    for name, typ in INTAKE_FIELDS.items():
        if name not in sub:
            raise ValidationError(f"intake missing field: {name}")
        if not isinstance(sub[name], typ):
            raise ValidationError(f"intake field {name} must be {typ.__name__}")
    extra = set(sub) - set(INTAKE_FIELDS)
    if extra:
        raise ValidationError(f"intake has unexpected fields: {sorted(extra)}")
    if sub["permission"] not in {p.value for p in Permission}:
        raise ValidationError(f"intake permission not recognized: {sub['permission']}")
    for ev in sub["evidence"]:
        if not (isinstance(ev, dict) and isinstance(ev.get("kind"), str) and isinstance(ev.get("ref"), str)):
            raise ValidationError("each evidence item needs string 'kind' and 'ref'")


# What the Content Producer role must return. The CTA text is NOT taken from the model:
# the model picks a cta_id and the engine inserts the approved text from brand config.
DRAFT_FIELDS = {"hook": str, "caption": str, "cta_id": str, "edit_brief": dict, "dog_name_used": (str, type(None))}
BRIEF_FIELDS = {"shots": list, "text_overlays": list, "duration_sec": int}


def validate_draft_output(out: Any, *, allowed_cta_ids: set[str], known_dog_name: str | None,
                          min_sec: int, max_sec: int) -> None:
    if not isinstance(out, dict):
        raise ValidationError("model output must be an object")
    if set(out) != set(DRAFT_FIELDS):
        raise ValidationError(f"model output fields must be exactly {sorted(DRAFT_FIELDS)}")
    for name, typ in DRAFT_FIELDS.items():
        if not isinstance(out[name], typ):
            raise ValidationError(f"model output field {name} has wrong type")
    if not 1 <= len(out["hook"]) <= 80:
        raise ValidationError("hook must be 1-80 characters")
    if not 1 <= len(out["caption"]) <= 2000:
        raise ValidationError("caption must be 1-2000 characters")
    if out["cta_id"] not in allowed_cta_ids:
        raise ValidationError(f"cta_id not allowed: {out['cta_id']}")
    brief = out["edit_brief"]
    if set(brief) != set(BRIEF_FIELDS) or not all(isinstance(brief[k], t) for k, t in BRIEF_FIELDS.items()):
        raise ValidationError("edit_brief must have shots (list), text_overlays (list), duration_sec (int)")
    if not min_sec <= brief["duration_sec"] <= max_sec:
        raise ValidationError(f"duration_sec must be {min_sec}-{max_sec} for this format")
    # AI cannot infer a dog's identity: a name may only be used if staff supplied it.
    if out["dog_name_used"] is not None and out["dog_name_used"] != known_dog_name:
        raise ValidationError("model used a dog name that was not supplied at intake")
    if known_dog_name is None:
        return
    if out["dog_name_used"] is None and known_dog_name.lower() in (out["hook"] + out["caption"]).lower():
        raise ValidationError("dog_name_used must be declared when the name appears")
