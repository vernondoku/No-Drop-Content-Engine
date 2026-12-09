"""The first draft path: intake -> permission gate -> draft -> review -> approval -> staging outbox.

All gates are deterministic and fail closed. Brand-neutral: brand facts come from BrandConfig.
"""
from __future__ import annotations

import itertools
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, Callable

from . import keys, policy
from .brand import BrandConfig
from .models import (Approval, Asset, AssetStatus, ContentVersion, DeliveryJob, ErrorClass,
                     JobStatus, Permission, RunEvent, SourceRef, VersionState, VersionStatus)
from .ports import ContentModel, DriveSource, Outbox, ProviderTimeout, WorkStore
from .schema import ValidationError, validate_draft_output, validate_intake


def _changed_details(asset: "Asset", sub: dict[str, Any]) -> list[str]:
    """Which staff-supplied details differ between a cataloged asset and a new submission."""
    changed = []
    if asset.permission.value != sub["permission"]:
        changed.append("permission")
    if list(asset.evidence) != list(sub["evidence"]):
        changed.append("evidence")
    if bool(asset.privacy_flag) != bool(sub["privacy_flag"]):
        changed.append("privacy_flag")
    if dict(asset.known_context) != dict(sub["known_context"]):
        changed.append("known_context")
    return changed


class Blocked(Exception):
    """A fail-closed refusal. `reasons` are reason codes shown to the operator."""

    def __init__(self, stage: str, reasons: list[str]):
        super().__init__(f"{stage} blocked: {', '.join(reasons)}")
        self.stage = stage
        self.reasons = reasons


@dataclass
class DraftResult:
    version: ContentVersion | None
    status: VersionStatus | None
    reasons: list[str]


@dataclass
class DeliveryResult:
    job: DeliveryJob
    duplicate_suppressed: bool


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Engine:
    def __init__(self, brands: dict[str, BrandConfig], drive: DriveSource, store: WorkStore,
                 model: ContentModel, outbox: Outbox, clock: Callable[[], str] = _utc_now,
                 run_id: str = "run-local", new_id: Callable[[str], str] | None = None):
        self.brands = brands
        self.drive = drive
        self.store = store
        self.model = model
        self.outbox = outbox
        self.clock = clock
        self.run_id = run_id
        self._ids = itertools.count(1)
        self._new_id = new_id

    # ---------- helpers ----------
    def _id(self, prefix: str) -> str:
        if self._new_id is not None:  # stateless callers (Make) need globally unique IDs
            return self._new_id(prefix)
        return f"{prefix}_{next(self._ids):04d}"

    def _event(self, stage: str, outcome: str, brand_id: str | None = None, ref: str | None = None,
               error_class: ErrorClass | None = None, detail: str = "") -> None:
        self.store.add_event(RunEvent(self.run_id, stage, outcome, brand_id, ref, error_class, detail))

    def _brand(self, brand_id: str) -> BrandConfig:
        brand = self.brands.get(brand_id)
        if brand is None:
            self._event("brand", "blocked", brand_id, None, ErrorClass.BLOCKED, "unknown_brand")
            raise Blocked("brand", ["unknown_brand"])
        return brand

    def _version_for_brand(self, version_id: str, brand_id: str) -> tuple[ContentVersion, VersionState]:
        got = self.store.get_version(version_id)
        if got is None or got[0].brand_id != brand_id:
            # Same answer for "missing" and "other brand": no cross-brand reads.
            self._event("review", "blocked", brand_id, version_id, ErrorClass.BLOCKED, "version_not_found_for_brand")
            raise Blocked("review", ["version_not_found_for_brand"])
        return got

    # ---------- 1. intake ----------
    def intake(self, submission: dict[str, Any]) -> Asset:
        try:
            validate_intake(submission)
        except ValidationError as e:
            self._event("intake", "blocked", submission.get("brand_id"), None, ErrorClass.BLOCKED, str(e))
            raise Blocked("intake", ["invalid_intake", f"detail: {e}"]) from e
        brand = self._brand(submission["brand_id"])
        src = SourceRef(submission["drive_id"], submission["file_id"])
        if src.drive_id not in brand.allowed_drive_ids:
            self._event("intake", "blocked", brand.brand_id, f"{src.drive_id}/{src.file_id}",
                        ErrorClass.BLOCKED, "source_not_allowed_for_brand")
            raise Blocked("intake", ["source_not_allowed_for_brand"])

        key = keys.intake_key(brand.brand_id, src.drive_id, src.file_id)
        existing = self.store.get_asset_by_intake_key(key)
        if existing is not None:
            changed = _changed_details(existing, submission)
            if changed:
                # Same file sent again with different permission, proof or notes. Never overwrite
                # the cataloged record silently: hold it so a person decides which details stand.
                detail = "resubmitted_with_changes:" + ",".join(changed)
                self._event("intake", "blocked", brand.brand_id, existing.asset_id, ErrorClass.BLOCKED, detail)
                raise Blocked("intake", ["resubmitted_with_changes", f"changed: {', '.join(changed)}",
                                         f"existing_asset: {existing.asset_id}"])
            self._event("intake", "duplicate_suppressed", brand.brand_id, existing.asset_id)
            return existing

        if self.drive.get_metadata(src.drive_id, src.file_id) is None:
            self._event("intake", "blocked", brand.brand_id, f"{src.drive_id}/{src.file_id}",
                        ErrorClass.BLOCKED, "source_file_not_found")
            raise Blocked("intake", ["source_file_not_found"])

        asset = Asset(
            asset_id=self._id("ast"), brand_id=brand.brand_id, source=src,
            permission=Permission(submission["permission"]), evidence=list(submission["evidence"]),
            privacy_flag=submission["privacy_flag"], known_context=dict(submission["known_context"]),
            intake_key=key, submitted_by=submission["submitted_by"],
        )
        # Staff can always catalog; restricted records just cannot be drafted or delivered.
        reasons = policy.check_asset_permission(asset, brand)
        reasons += policy.human_route_reasons(str(asset.known_context.get("notes") or ""))
        if reasons:
            asset.status = AssetStatus.RESTRICTED
            asset.hold_reasons = sorted(set(reasons))
        self.store.put_asset(asset)
        self._event("intake", "restricted" if reasons else "cataloged", brand.brand_id, asset.asset_id,
                    ErrorClass.BLOCKED if reasons else None, ",".join(asset.hold_reasons))
        return asset

    # ---------- 2. draft ----------
    def generate_draft(self, brand_id: str, asset_id: str, destination_id: str, format_id: str) -> DraftResult:
        brand = self._brand(brand_id)
        asset = self.store.get_asset(asset_id)
        if asset is None or asset.brand_id != brand.brand_id:
            self._event("draft", "blocked", brand_id, asset_id, ErrorClass.BLOCKED, "asset_not_found_for_brand")
            return DraftResult(None, None, ["asset_not_found_for_brand"])
        dest = brand.destinations.get(destination_id)
        if dest is None or format_id not in dest["formats"] or format_id not in brand.formats:
            self._event("draft", "blocked", brand_id, asset_id, ErrorClass.BLOCKED, "invalid_destination_or_format")
            return DraftResult(None, None, ["invalid_destination_or_format"])

        gate = policy.check_asset_permission(asset, brand) + list(asset.hold_reasons)
        if gate:
            reasons = sorted(set(gate))
            self._event("draft", "held_no_generation", brand_id, asset_id, ErrorClass.BLOCKED, ",".join(reasons))
            return DraftResult(None, None, reasons)

        meta = self.drive.get_metadata(asset.source.drive_id, asset.source.file_id) or {}
        fmt = brand.formats[format_id]
        request = {
            "brand_id": brand.brand_id,
            "prompt_version": brand.prompt_version,
            "approved_facts": brand.approved_facts,
            "allowed_cta_ids": sorted(brand.allowed_ctas),
            "known_context": asset.known_context,
            "format": fmt,
            "source_duration_sec": int(meta.get("duration_sec", fmt["min_sec"])),
        }
        try:
            out = self.model.draft(request)
            validate_draft_output(out, allowed_cta_ids=set(brand.allowed_ctas),
                                  known_dog_name=asset.known_context.get("dog_name"),
                                  min_sec=fmt["min_sec"], max_sec=fmt["max_sec"])
        except ValidationError as e:
            self._event("draft", "model_output_invalid", brand_id, asset_id, ErrorClass.RETRYABLE, str(e))
            return DraftResult(None, None, ["model_output_invalid"])

        version = self._make_version(brand, asset_ids=(asset.asset_id,), sources=(asset.source,),
                                     destination_id=destination_id, format_id=format_id,
                                     hook=out["hook"], caption=out["caption"], cta_id=out["cta_id"],
                                     edit_brief=out["edit_brief"], created_by="model:producer", parent=None)
        return self._file_version(brand, version, stage="draft")

    def _make_version(self, brand: BrandConfig, *, asset_ids, sources, destination_id, format_id, hook,
                      caption, cta_id, edit_brief, created_by, parent) -> ContentVersion:
        cta_text = brand.allowed_ctas[cta_id]
        h = keys.content_hash(brand_id=brand.brand_id, sources=[(s.drive_id, s.file_id) for s in sources],
                              destination_id=destination_id, format_id=format_id, hook=hook,
                              caption=caption, cta_text=cta_text, edit_brief=edit_brief)
        return ContentVersion(
            version_id=self._id("ver"), brand_id=brand.brand_id, asset_ids=tuple(asset_ids),
            sources=tuple(sources), destination_id=destination_id, format_id=format_id, hook=hook,
            caption=caption, cta_id=cta_id, cta_text=cta_text, edit_brief=edit_brief,
            prompt_version=brand.prompt_version, template_version=brand.template_version,
            config_version=brand.config_version, created_by=created_by, created_at=self.clock(),
            parent_version_id=parent, content_hash=h,
        )

    def _file_version(self, brand: BrandConfig, version: ContentVersion, stage: str) -> DraftResult:
        text = "\n".join([version.hook, version.caption, version.cta_text, *version.edit_brief["text_overlays"]])
        reasons = sorted(set(policy.check_content(text, brand)))
        status = VersionStatus.HELD if reasons else VersionStatus.IN_REVIEW
        self.store.put_version(version, VersionState(version.version_id, status, reasons))
        self._event(stage, status.value, brand.brand_id, version.version_id,
                    ErrorClass.BLOCKED if reasons else None, ",".join(reasons))
        return DraftResult(version, status, reasons)

    # ---------- 3. review ----------
    def review_queue(self, brand_id: str) -> list[ContentVersion]:
        self._brand(brand_id)
        return [v for v, s in self.store.list_versions(brand_id) if s.status is VersionStatus.IN_REVIEW]

    def hold_queue(self, brand_id: str) -> list[tuple[ContentVersion, VersionState]]:
        self._brand(brand_id)
        return [(v, s) for v, s in self.store.list_versions(brand_id) if s.status is VersionStatus.HELD]

    def edit(self, brand_id: str, version_id: str, reviewer: str, *, hook: str | None = None,
             caption: str | None = None, cta_id: str | None = None, destination_id: str | None = None) -> DraftResult:
        brand = self._brand(brand_id)
        self._check_reviewer(brand, reviewer)
        old, state = self._version_for_brand(version_id, brand_id)
        if state.status not in (VersionStatus.IN_REVIEW, VersionStatus.HELD, VersionStatus.APPROVED):
            raise Blocked("edit", [f"cannot_edit_{state.status.value}"])
        cta_id = cta_id or old.cta_id
        destination_id = destination_id or old.destination_id
        if cta_id not in brand.allowed_ctas:
            raise Blocked("edit", ["cta_not_allowed"])
        if destination_id not in brand.destinations:
            raise Blocked("edit", ["invalid_destination_or_format"])
        new = self._make_version(brand, asset_ids=old.asset_ids, sources=old.sources,
                                 destination_id=destination_id, format_id=old.format_id,
                                 hook=hook if hook is not None else old.hook,
                                 caption=caption if caption is not None else old.caption,
                                 cta_id=cta_id, edit_brief=old.edit_brief,
                                 created_by=f"reviewer:{reviewer}", parent=old.version_id)
        # The old version (and any approval of it) is dead once edited.
        self.store.set_version_state(VersionState(old.version_id, VersionStatus.SUPERSEDED, [f"edited_into:{new.version_id}"]))
        return self._file_version(brand, new, stage="edit")

    def reject(self, brand_id: str, version_id: str, reviewer: str, note: str = "") -> Approval:
        brand = self._brand(brand_id)
        self._check_reviewer(brand, reviewer)
        v, state = self._version_for_brand(version_id, brand_id)
        if state.status not in (VersionStatus.IN_REVIEW, VersionStatus.HELD):
            raise Blocked("reject", [f"cannot_reject_{state.status.value}"])
        decision = Approval(self._id("apr"), brand_id, v.version_id, v.content_hash, v.destination_id,
                            "rejected", reviewer, self.clock(), note)
        self.store.put_approval(decision)
        self.store.set_version_state(VersionState(v.version_id, VersionStatus.REJECTED, [note] if note else []))
        self._event("review", "rejected", brand_id, v.version_id)
        return decision

    def approve(self, brand_id: str, version_id: str, reviewer: str, seen_content_hash: str) -> Approval:
        """`seen_content_hash` is the hash shown to the reviewer: approval binds to exactly that."""
        brand = self._brand(brand_id)
        self._check_reviewer(brand, reviewer)
        v, state = self._version_for_brand(version_id, brand_id)
        if state.status is not VersionStatus.IN_REVIEW:
            self._event("review", "blocked", brand_id, version_id, ErrorClass.BLOCKED, f"not_in_review:{state.status.value}")
            raise Blocked("approve", [f"not_in_review:{state.status.value}"])
        if self._recompute_hash(v) != v.content_hash:
            # Someone changed the stored text outside the engine (e.g. typed in Airtable).
            self._event("review", "blocked", brand_id, version_id, ErrorClass.BLOCKED, "content_changed_outside_engine")
            raise Blocked("approve", ["content_changed_outside_engine"])
        if seen_content_hash != v.content_hash:
            self._event("review", "blocked", brand_id, version_id, ErrorClass.BLOCKED, "hash_mismatch")
            raise Blocked("approve", ["hash_mismatch"])
        approval = Approval(self._id("apr"), brand_id, v.version_id, v.content_hash, v.destination_id,
                            "approved", reviewer, self.clock())
        self.store.put_approval(approval)
        self.store.set_version_state(VersionState(v.version_id, VersionStatus.APPROVED))
        self._event("review", "approved", brand_id, v.version_id)
        return approval

    @staticmethod
    def _recompute_hash(v: ContentVersion) -> str:
        return keys.content_hash(brand_id=v.brand_id, sources=[(s.drive_id, s.file_id) for s in v.sources],
                                 destination_id=v.destination_id, format_id=v.format_id, hook=v.hook,
                                 caption=v.caption, cta_text=v.cta_text, edit_brief=v.edit_brief)

    def _check_reviewer(self, brand: BrandConfig, reviewer: str) -> None:
        if reviewer not in brand.reviewers:
            self._event("review", "blocked", brand.brand_id, None, ErrorClass.BLOCKED, "reviewer_not_authorized")
            raise Blocked("review", ["reviewer_not_authorized"])

    # ---------- 4. deliver to staging outbox ----------
    def deliver(self, brand_id: str, approval_id: str) -> DeliveryResult:
        brand = self._brand(brand_id)
        approval = self.store.get_approval(approval_id)
        reasons: list[str] = []
        if approval is None or approval.brand_id != brand_id:
            raise self._deliver_blocked(brand_id, approval_id, ["approval_not_found_for_brand"])
        if approval.decision != "approved":
            raise self._deliver_blocked(brand_id, approval_id, ["not_approved"])
        v, state = self._version_for_brand(approval.version_id, brand_id)
        if state.status is not VersionStatus.APPROVED:
            reasons.append(f"version_{state.status.value}")  # e.g. superseded by an edit = stale
        recomputed = self._recompute_hash(v)
        if recomputed != approval.content_hash or v.content_hash != approval.content_hash:
            reasons.append("content_changed_since_approval")
        if v.destination_id != approval.destination_id or v.destination_id not in brand.destinations:
            reasons.append("invalid_destination")
        for aid in v.asset_ids:  # re-check permission at the point of use (revocation)
            asset = self.store.get_asset(aid)
            if asset is None:
                reasons.append("asset_missing")
                continue
            reasons += policy.check_asset_permission(asset, brand)
        if reasons:
            raise self._deliver_blocked(brand_id, v.version_id, sorted(set(reasons)))

        key = keys.delivery_key(brand_id, v.version_id, v.destination_id)
        job = self.store.get_job_by_key(key)
        if job is not None and job.status is JobStatus.DELIVERED:
            self._event("deliver", "duplicate_suppressed", brand_id, key)
            return DeliveryResult(job, duplicate_suppressed=True)
        if job is not None and job.status is JobStatus.UNKNOWN_OUTCOME:
            ref = self.outbox.lookup(key)  # reconcile before any replay
            if ref is not None:
                job.status, job.provider_ref = JobStatus.DELIVERED, ref
                self.store.put_job(job)
                self._event("deliver", "reconciled_already_delivered", brand_id, key)
                return DeliveryResult(job, duplicate_suppressed=True)
            self._event("deliver", "reconciled_not_found_resending", brand_id, key)
        if job is None:
            job = DeliveryJob(self._id("job"), brand_id, v.version_id, v.destination_id, key, JobStatus.FAILED_RETRYABLE)

        package = self._package(brand, v, approval)
        job.attempts += 1
        try:
            job.provider_ref = self.outbox.put(key, package)
            job.status = JobStatus.DELIVERED
            self._event("deliver", "delivered_to_staging", brand_id, key)
        except ProviderTimeout:
            job.status = JobStatus.UNKNOWN_OUTCOME
            self._event("deliver", "unknown_outcome", brand_id, key, ErrorClass.RETRYABLE,
                        "timeout; will reconcile before replay")
        self.store.put_job(job)
        return DeliveryResult(job, duplicate_suppressed=False)

    def _deliver_blocked(self, brand_id: str, ref: str, reasons: list[str]) -> Blocked:
        self._event("deliver", "blocked", brand_id, ref, ErrorClass.BLOCKED, ",".join(reasons))
        return Blocked("deliver", reasons)

    def _package(self, brand: BrandConfig, v: ContentVersion, a: Approval) -> dict[str, Any]:
        return {
            "kind": "draft_package",
            "label": "EDIT BRIEF, not a rendered video",
            "brand_id": v.brand_id,
            "destination_id": v.destination_id,
            "channel": brand.destinations[v.destination_id]["channel"],
            "format_id": v.format_id,
            "version_id": v.version_id,
            "content_hash": v.content_hash,
            "source_media": [{"drive_id": s.drive_id, "file_id": s.file_id} for s in v.sources],
            "hook": v.hook,
            "caption": v.caption + "\n\n" + v.cta_text,
            "edit_brief": v.edit_brief,
            "approved_by": a.reviewer,
            "approved_at": a.timestamp,
            "versions": {"prompt": v.prompt_version, "template": v.template_version, "config": v.config_version},
            "publish": False,
        }

    # ---------- admin ----------
    def revoke_permission(self, brand_id: str, asset_id: str, actor: str) -> None:
        asset = self.store.get_asset(asset_id)
        if asset is None or asset.brand_id != brand_id:
            raise Blocked("revoke", ["asset_not_found_for_brand"])
        self.store.put_asset(replace(asset, permission=Permission.DO_NOT_PUBLISH, status=AssetStatus.RESTRICTED,
                                     hold_reasons=sorted(set(asset.hold_reasons + ["permission_revoked"]))))
        self._event("permission", "revoked", brand_id, asset_id, detail=f"by:{actor}")
