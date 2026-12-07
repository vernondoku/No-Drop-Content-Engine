"""Minimum records from the handoff (section 4). Brand-neutral: no brand names here."""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class Permission(str, Enum):
    CONFIRMED = "confirmed"
    PREVIOUSLY_PUBLISHED = "previously_published"
    UNKNOWN = "unknown"
    DO_NOT_PUBLISH = "do_not_publish"


class AssetStatus(str, Enum):
    CATALOGED = "cataloged"      # eligible for drafting
    RESTRICTED = "restricted"    # cataloged, but generation/delivery is stopped


class VersionStatus(str, Enum):
    IN_REVIEW = "in_review"
    HELD = "held"                # failed a policy check; needs a human
    APPROVED = "approved"
    REJECTED = "rejected"
    SUPERSEDED = "superseded"    # an edit created a newer version


class JobStatus(str, Enum):
    DELIVERED = "delivered"
    UNKNOWN_OUTCOME = "unknown_outcome"  # timeout: reconcile before replay
    FAILED_RETRYABLE = "failed_retryable"


class ErrorClass(str, Enum):
    BLOCKED = "blocked"        # do not retry; needs a human decision
    RETRYABLE = "retryable"    # safe to retry


@dataclass(frozen=True)
class SourceRef:
    drive_id: str
    file_id: str


@dataclass
class Asset:
    asset_id: str
    brand_id: str
    source: SourceRef
    permission: Permission
    evidence: list[dict[str, str]]
    privacy_flag: bool
    known_context: dict[str, Any]
    intake_key: str
    submitted_by: str
    status: AssetStatus = AssetStatus.CATALOGED
    hold_reasons: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class ContentVersion:
    """Immutable. An edit makes a new version; it never mutates this one."""
    version_id: str
    brand_id: str
    asset_ids: tuple[str, ...]
    sources: tuple[SourceRef, ...]
    destination_id: str
    format_id: str
    hook: str
    caption: str
    cta_id: str
    cta_text: str
    edit_brief: dict[str, Any]
    prompt_version: str
    template_version: str
    config_version: str
    created_by: str
    created_at: str
    parent_version_id: str | None
    content_hash: str


@dataclass
class VersionState:
    """Mutable workflow state kept beside the immutable version."""
    version_id: str
    status: VersionStatus
    reasons: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Approval:
    approval_id: str
    brand_id: str
    version_id: str
    content_hash: str
    destination_id: str
    decision: str  # "approved" | "rejected"
    reviewer: str
    timestamp: str
    note: str = ""


@dataclass
class DeliveryJob:
    job_id: str
    brand_id: str
    version_id: str
    destination_id: str
    idempotency_key: str
    status: JobStatus
    provider_ref: str | None = None
    attempts: int = 0


@dataclass(frozen=True)
class RunEvent:
    run_id: str
    stage: str
    outcome: str
    brand_id: str | None = None
    ref: str | None = None
    error_class: ErrorClass | None = None
    detail: str = ""  # never put secrets, tokens or client details here
