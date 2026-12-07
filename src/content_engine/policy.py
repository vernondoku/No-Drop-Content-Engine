"""Deterministic policy checks. No model output decides permission, approval or claims.

Each check returns a list of reason codes. An empty list means the check passed.
Reason codes starting with "human:" route to human handling (complaint, injury, etc.).
"""
from __future__ import annotations

import re

from .brand import BrandConfig
from .models import Asset, Permission

# Core rules that apply to every brand. Brands can add phrases, never remove these.
CONSENT_EVIDENCE_KINDS = {"signed_release", "written_consent"}
REUSE_EVIDENCE_KINDS = {"reuse_consent"}  # ASSUMPTION: stands in for D-019 until confirmed

PRICE_PATTERNS = [
    r"\$\s?\d",                    # $45, $ 45
    r"\b\d{1,3}\s?%",              # 20%, 20 %
    r"\b(discount|promo|coupon|deal|sale|special offer)\b",
    r"\b(free|half[- ]off)\b",
    r"\b\d+\s?(dollars|bucks)\b",
]
CLAIM_PATTERNS = [
    r"\b(lose|losing|lost)\s+(weight|pounds|lbs)\b",
    r"\bweight[- ]loss\b",
    r"\b(cure|cures|heal|heals|healing|treat|treats|therapy|therapeutic)\b",
    r"\b(guarantee|guaranteed|proven|clinically)\b",
    r"\b(vet|veterinarian)[- ]?(approved|recommended)\b",
    r"\b(reduce|reduces|eliminate|eliminates|fix|fixes)\s+(anxiety|aggression|reactivity|arthritis|obesity)\b",
    r"\b(100%|completely|totally)\s+safe\b",
    r"\bsafe(st)?\b",
    r"\bburns?\s+\d+",
    r"\b(healthier|live longer|longer life)\b",
]
HUMAN_ROUTE_PATTERNS = {
    "complaint": r"\b(complain|complaint|unhappy|disappointed)\b",
    "injury": r"\b(injur\w*|hurt|limp\w*|bleed\w*|bite|bitten|wound\w*|sick|died|death)\b",
    "refund": r"\b(refund\w*|chargeback|money back)\b",
    "legal": r"\b(legal|lawyer|attorney|lawsuit|sue|liabilit\w*)\b",
    "privacy": r"\b(privacy|address|license plate|home number|house number)\b",
}
URL_PATTERN = r"(https?://\S+|\b[\w-]+\.(?:com|net|org|pet|example|co)\b\S*)"
PHONE_PATTERN = r"\(?\b\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}\b"


def check_asset_permission(asset: Asset, brand: BrandConfig) -> list[str]:
    """Gate before generation and again before delivery. Fails closed."""
    reasons: list[str] = []
    if asset.brand_id != brand.brand_id:
        reasons.append("brand_mismatch")
    if asset.source.drive_id not in brand.allowed_drive_ids:
        reasons.append("source_not_allowed_for_brand")
    kinds = {e.get("kind") for e in asset.evidence}
    if asset.permission is Permission.UNKNOWN:
        reasons.append("permission_unknown")
    elif asset.permission is Permission.DO_NOT_PUBLISH:
        reasons.append("permission_do_not_publish")
    elif asset.permission is Permission.CONFIRMED:
        if not kinds & CONSENT_EVIDENCE_KINDS:
            reasons.append("confirmed_without_evidence")
    elif asset.permission is Permission.PREVIOUSLY_PUBLISHED:
        if not kinds & REUSE_EVIDENCE_KINDS:
            reasons.append("previously_published_without_reuse_evidence")
    else:  # unreachable with the enum, but fail closed anyway
        reasons.append("permission_unrecognized")
    if asset.privacy_flag:
        reasons.append("human:privacy_flag")
    return reasons


def human_route_reasons(text: str) -> list[str]:
    lowered = text.lower()
    return [f"human:{topic}" for topic, pat in HUMAN_ROUTE_PATTERNS.items()
            if re.search(pat, lowered)]


def check_content(text: str, brand: BrandConfig) -> list[str]:
    """Checks the full draft text (hook + caption + CTA) against core and brand rules."""
    lowered = text.lower()
    reasons: list[str] = []
    if any(re.search(p, lowered) for p in PRICE_PATTERNS):
        reasons.append("pricing_or_offer_blocked")
    if any(re.search(p, lowered) for p in CLAIM_PATTERNS):
        reasons.append("unapproved_claim")
    for phrase in brand.blocked_phrases:
        if phrase in lowered:
            reasons.append(f"brand_blocked_phrase:{phrase}")
    reasons.extend(human_route_reasons(text))

    approved = " ".join(brand.approved_strings()).lower()
    for url in re.findall(URL_PATTERN, lowered):
        if url.rstrip(".,!?)") not in approved:
            reasons.append("unapproved_link")
            break
    for phone in re.findall(PHONE_PATTERN, text):
        if phone not in " ".join(brand.approved_strings()):
            reasons.append("unapproved_phone")
            break
    return reasons
