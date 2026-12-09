"""Draft path, holds, approval binding, duplicates and brand isolation."""
import unittest
from pathlib import Path

from helpers import DEST, FMT, ROOT, asset_count, draft_ready, fixture, make_engine, with_caption

from content_engine.brand import load_brand
from content_engine.engine import Blocked
from content_engine.fakes import FakeContentModel, StagingOutbox
from content_engine.models import JobStatus, VersionStatus


class DraftPath(unittest.TestCase):
    def test_approved_fixture_produces_one_reviewable_draft_and_one_outbox_item(self):
        outbox = StagingOutbox()
        eng = make_engine(outbox=outbox)
        asset, res = draft_ready(eng)
        self.assertEqual((asset.source.drive_id, asset.source.file_id), ("drive-jdd-staff", "f-001"))
        self.assertEqual(res.status, VersionStatus.IN_REVIEW, res.reasons)
        v = res.version
        self.assertEqual(v.sources[0].file_id, "f-001")  # source ID preserved end to end
        self.assertEqual(v.cta_text, "Book a session: https://booking.moego.pet/ol/landing?name=JogDatDog")  # CTA text from config
        self.assertEqual([x.version_id for x in eng.review_queue("jdd")], [v.version_id])

        appr = eng.approve("jdd", v.version_id, "vernon", v.content_hash)
        out = eng.deliver("jdd", appr.approval_id)
        self.assertEqual(out.job.status, JobStatus.DELIVERED)
        self.assertEqual(len(outbox.items), 1)
        pkg = next(iter(outbox.items.values()))
        self.assertFalse(pkg["publish"])
        self.assertIn("not a rendered video", pkg["label"])
        self.assertEqual(pkg["source_media"], [{"drive_id": "drive-jdd-staff", "file_id": "f-001"}])
        self.assertEqual(pkg["content_hash"], v.content_hash)

    def test_previously_published_with_reuse_evidence_can_draft(self):
        eng = make_engine()
        _, res = draft_ready(eng, "04_prev_published_with_evidence")
        self.assertEqual(res.status, VersionStatus.IN_REVIEW, res.reasons)
        self.assertNotIn("Biscuit", res.version.caption)  # no name supplied, none invented

    def test_model_receives_text_context_only(self):
        model = FakeContentModel()
        eng = make_engine(model=model)
        draft_ready(eng)
        req = model.requests[0]
        self.assertNotIn("drive_id", str(req))
        self.assertNotIn("evidence", req)
        self.assertNotIn("submitted_by", req)


class Holds(unittest.TestCase):
    def assert_held_without_draft(self, name, reason):
        outbox = StagingOutbox()
        eng = make_engine(outbox=outbox)
        asset, res = draft_ready(eng, name)
        self.assertIsNone(res.version)
        self.assertIn(reason, res.reasons)
        self.assertEqual(eng.review_queue("jdd"), [])
        self.assertEqual(outbox.items, {})
        self.assertIsNotNone(eng.store.get_asset(asset.asset_id))  # still cataloged as a restricted record

    def test_unknown_permission(self):
        self.assert_held_without_draft("02_unknown_permission", "permission_unknown")

    def test_do_not_publish(self):
        self.assert_held_without_draft("03_do_not_publish", "permission_do_not_publish")

    def test_previously_published_without_reuse_evidence(self):
        self.assert_held_without_draft("05_prev_published_no_evidence", "previously_published_without_reuse_evidence")

    def test_privacy_flag(self):
        self.assert_held_without_draft("06_privacy_flag", "human:privacy_flag")

    def test_injury_note_routes_to_human(self):
        self.assert_held_without_draft("07_injury_note", "human:injury")

    def test_confirmed_without_evidence(self):
        eng = make_engine()
        sub = fixture("01_approved")
        sub["evidence"] = []
        asset = eng.intake(sub)
        res = eng.generate_draft("jdd", asset.asset_id, DEST, FMT)
        self.assertIsNone(res.version)
        self.assertIn("confirmed_without_evidence", res.reasons)

    def _held_content(self, extra, reason):
        outbox = StagingOutbox()
        eng = make_engine(model=FakeContentModel(override=with_caption(extra)), outbox=outbox)
        _, res = draft_ready(eng)
        self.assertEqual(res.status, VersionStatus.HELD)
        self.assertIn(reason, res.reasons)
        self.assertEqual(eng.review_queue("jdd"), [])
        self.assertEqual([v.version_id for v, _ in eng.hold_queue("jdd")], [res.version.version_id])
        with self.assertRaises(Blocked):
            eng.approve("jdd", res.version.version_id, "vernon", res.version.content_hash)
        self.assertEqual(outbox.items, {})

    def test_price_is_held(self):
        self._held_content("Sessions start at $45.", "pricing_or_offer_blocked")

    def test_twenty_percent_offer_is_held(self):
        self._held_content("Get 20% off your first run!", "pricing_or_offer_blocked")

    def test_health_claim_is_held(self):
        self._held_content("Helps dogs lose weight fast.", "unapproved_claim")

    def test_narrower_geography_is_held(self):
        self._held_content("Now in Overland Park.", "brand_blocked_phrase:overland park")

    def test_unapproved_link_is_held(self):
        self._held_content("See https://bit.ly/xyz", "unapproved_link")

    def test_unapproved_phone_is_held(self):
        self._held_content("Call 555-123-4567.", "unapproved_phone")

    def test_complaint_language_routes_to_human(self):
        self._held_content("Sorry about the refund delay.", "human:refund")

    def test_invented_dog_name_is_rejected_as_invalid_output(self):
        def invent(out):
            out = dict(out, dog_name_used="Rex", hook="Rex on the slatmill today.")
            return out
        eng = make_engine(model=FakeContentModel(override=invent))
        _, res = draft_ready(eng, "04_prev_published_with_evidence")
        self.assertIsNone(res.version)
        self.assertEqual(res.reasons, ["model_output_invalid"])
        self.assertEqual(eng.store.events()[-1].error_class.value, "retryable")

    def test_model_cannot_choose_unlisted_cta(self):
        eng = make_engine(model=FakeContentModel(override=lambda o: dict(o, cta_id="dm_for_price")))
        _, res = draft_ready(eng)
        self.assertEqual(res.reasons, ["model_output_invalid"])


class ApprovalBinding(unittest.TestCase):
    def test_hash_mismatch_blocks_approval(self):
        eng = make_engine()
        _, res = draft_ready(eng)
        with self.assertRaises(Blocked) as cm:
            eng.approve("jdd", res.version.version_id, "vernon", "not-the-hash")
        self.assertEqual(cm.exception.reasons, ["hash_mismatch"])

    def test_unauthorized_reviewer_blocked(self):
        eng = make_engine()
        _, res = draft_ready(eng)
        with self.assertRaises(Blocked):
            eng.approve("jdd", res.version.version_id, "staff-a", res.version.content_hash)

    def test_edit_after_approval_makes_old_approval_stale(self):
        outbox = StagingOutbox()
        eng = make_engine(outbox=outbox)
        _, res = draft_ready(eng)
        old = res.version
        appr = eng.approve("jdd", old.version_id, "vernon", old.content_hash)
        new = eng.edit("jdd", old.version_id, "vernon", caption=old.caption + " See you next week.")
        self.assertNotEqual(new.version.content_hash, old.content_hash)
        with self.assertRaises(Blocked) as cm:
            eng.deliver("jdd", appr.approval_id)
        self.assertIn("version_superseded", cm.exception.reasons)
        self.assertEqual(outbox.items, {})
        # Approving the new exact version works and yields exactly one item.
        appr2 = eng.approve("jdd", new.version.version_id, "vernon", new.version.content_hash)
        eng.deliver("jdd", appr2.approval_id)
        self.assertEqual(len(outbox.items), 1)

    def test_destination_change_needs_new_approval(self):
        eng = make_engine()
        _, res = draft_ready(eng)
        new = eng.edit("jdd", res.version.version_id, "vernon", destination_id="staging_facebook_reel")
        self.assertNotEqual(new.version.content_hash, res.version.content_hash)
        with self.assertRaises(Blocked):
            eng.approve("jdd", res.version.version_id, "vernon", res.version.content_hash)

    def test_edit_that_adds_a_price_is_held(self):
        eng = make_engine()
        _, res = draft_ready(eng)
        new = eng.edit("jdd", res.version.version_id, "vernon", caption="Only $30 today!")
        self.assertEqual(new.status, VersionStatus.HELD)

    def test_rejected_draft_produces_nothing(self):
        outbox = StagingOutbox()
        eng = make_engine(outbox=outbox)
        _, res = draft_ready(eng)
        rej = eng.reject("jdd", res.version.version_id, "vernon", "wrong vibe")
        with self.assertRaises(Blocked):
            eng.deliver("jdd", rej.approval_id)
        with self.assertRaises(Blocked):
            eng.approve("jdd", res.version.version_id, "vernon", res.version.content_hash)
        self.assertEqual(outbox.items, {})

    def test_permission_revoked_after_approval_blocks_delivery(self):
        outbox = StagingOutbox()
        eng = make_engine(outbox=outbox)
        asset, res = draft_ready(eng)
        appr = eng.approve("jdd", res.version.version_id, "vernon", res.version.content_hash)
        eng.revoke_permission("jdd", asset.asset_id, "vernon")
        with self.assertRaises(Blocked) as cm:
            eng.deliver("jdd", appr.approval_id)
        self.assertIn("permission_do_not_publish", cm.exception.reasons)
        self.assertEqual(outbox.items, {})


class Duplicates(unittest.TestCase):
    def test_intake_replay_returns_same_record(self):
        eng = make_engine()
        a1 = eng.intake(fixture("01_approved"))
        a2 = eng.intake(fixture("01_approved"))
        self.assertEqual(a1.asset_id, a2.asset_id)
        self.assertEqual(asset_count(eng), 1)
        self.assertEqual(eng.store.events()[-1].outcome, "duplicate_suppressed")

    def test_resubmitted_file_with_new_notes_is_held_not_merged(self):
        eng = make_engine()
        a1 = eng.intake(fixture("01_approved"))
        sub = fixture("01_approved")
        sub["known_context"] = dict(sub["known_context"], notes="Different notes this time.")
        with self.assertRaises(Blocked) as cm:
            eng.intake(sub)
        self.assertIn("resubmitted_with_changes", cm.exception.reasons)
        self.assertIn("changed: known_context", cm.exception.reasons)
        self.assertEqual(asset_count(eng), 1)
        self.assertEqual(eng.store.get_asset(a1.asset_id).known_context, fixture("01_approved")["known_context"])

    def test_resubmitted_file_with_new_permission_is_held(self):
        eng = make_engine()
        eng.intake(fixture("01_approved"))
        sub = fixture("01_approved")
        sub["permission"] = "unknown"
        with self.assertRaises(Blocked) as cm:
            eng.intake(sub)
        self.assertIn("changed: permission", cm.exception.reasons)

    def test_invalid_intake_says_why(self):
        eng = make_engine()
        sub = fixture("01_approved")
        sub["drive_id"] = None
        with self.assertRaises(Blocked) as cm:
            eng.intake(sub)
        self.assertEqual(cm.exception.reasons[0], "invalid_intake")
        self.assertIn("drive_id", cm.exception.reasons[1])

    def test_delivery_replay_creates_one_outbox_item(self):
        outbox = StagingOutbox()
        eng = make_engine(outbox=outbox)
        _, res = draft_ready(eng)
        appr = eng.approve("jdd", res.version.version_id, "vernon", res.version.content_hash)
        first = eng.deliver("jdd", appr.approval_id)
        for _ in range(3):
            again = eng.deliver("jdd", appr.approval_id)
            self.assertTrue(again.duplicate_suppressed)
            self.assertEqual(again.job.job_id, first.job.job_id)
        self.assertEqual(len(outbox.items), 1)
        self.assertEqual(outbox.put_calls, 1)

    def test_timeout_after_write_reconciles_instead_of_resending(self):
        outbox = StagingOutbox(fail_mode="timeout_after_write")
        eng = make_engine(outbox=outbox)
        _, res = draft_ready(eng)
        appr = eng.approve("jdd", res.version.version_id, "vernon", res.version.content_hash)
        first = eng.deliver("jdd", appr.approval_id)
        self.assertEqual(first.job.status, JobStatus.UNKNOWN_OUTCOME)
        replay = eng.deliver("jdd", appr.approval_id)
        self.assertEqual(replay.job.status, JobStatus.DELIVERED)
        self.assertTrue(replay.duplicate_suppressed)
        self.assertEqual(outbox.put_calls, 1)
        self.assertEqual(len(outbox.items), 1)

    def test_timeout_before_write_resends_once(self):
        outbox = StagingOutbox(fail_mode="timeout_before_write")
        eng = make_engine(outbox=outbox)
        _, res = draft_ready(eng)
        appr = eng.approve("jdd", res.version.version_id, "vernon", res.version.content_hash)
        self.assertEqual(eng.deliver("jdd", appr.approval_id).job.status, JobStatus.UNKNOWN_OUTCOME)
        self.assertEqual(eng.deliver("jdd", appr.approval_id).job.status, JobStatus.DELIVERED)
        eng.deliver("jdd", appr.approval_id)
        self.assertEqual(len(outbox.items), 1)
        self.assertEqual(outbox.put_calls, 2)


class BrandIsolation(unittest.TestCase):
    def test_source_from_another_brands_drive_is_refused(self):
        eng = make_engine()
        with self.assertRaises(Blocked) as cm:
            eng.intake(fixture("08_wrong_brand_source"))
        self.assertEqual(cm.exception.reasons, ["source_not_allowed_for_brand"])
        self.assertEqual(asset_count(eng), 0)

    def test_unknown_brand_is_refused(self):
        eng = make_engine()
        sub = fixture("01_approved")
        sub["brand_id"] = "nope"
        with self.assertRaises(Blocked):
            eng.intake(sub)

    def test_both_configured_drives_are_accepted(self):
        eng = make_engine()
        a = eng.intake(fixture("01_approved"))
        b = eng.intake(fixture("04_prev_published_with_evidence"))
        self.assertEqual({a.source.drive_id, b.source.drive_id}, {"drive-jdd-staff", "drive-nodrop-jdd"})

    def test_other_brand_cannot_read_review_or_deliver(self):
        outbox = StagingOutbox()
        eng = make_engine(outbox=outbox)
        _, res = draft_ready(eng)
        v = res.version
        self.assertEqual(eng.review_queue("brand_b"), [])
        with self.assertRaises(Blocked):
            eng.approve("brand_b", v.version_id, "reviewer_b", v.content_hash)
        appr = eng.approve("jdd", v.version_id, "vernon", v.content_hash)
        with self.assertRaises(Blocked):
            eng.deliver("brand_b", appr.approval_id)
        other = eng.generate_draft("brand_b", v.asset_ids[0], DEST, FMT)
        self.assertEqual(other.reasons, ["asset_not_found_for_brand"])
        self.assertEqual(outbox.items, {})

    def test_destination_not_in_allowlist_is_refused(self):
        eng = make_engine()
        asset = eng.intake(fixture("01_approved"))
        res = eng.generate_draft("jdd", asset.asset_id, "live_instagram", FMT)
        self.assertEqual(res.reasons, ["invalid_destination_or_format"])


class Guardrails(unittest.TestCase):
    def test_core_code_has_no_brand_names(self):
        core = ROOT / "src" / "content_engine"
        for path in core.glob("*.py"):
            if path.name == "__main__.py":  # demo wiring picks the pilot config by ID
                continue
            text = path.read_text().lower()
            for word in ("jdd", "jog dat", "jogdatdog", "biscuit"):
                self.assertNotIn(word, text, f"{word!r} found in {path.name}")

    def test_live_destination_mode_is_rejected_by_config_loader(self):
        import json
        import tempfile
        raw = json.loads((ROOT / "brands" / "jdd.json").read_text())
        raw["destinations"]["staging_instagram_reel"]["mode"] = "publish"
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(raw, f)
        with self.assertRaises(ValueError):
            load_brand(Path(f.name))

    def test_drive_adapter_is_read_only(self):
        from content_engine.ports import DriveSource
        methods = {m for m in dir(DriveSource) if not m.startswith("_")}
        self.assertEqual(methods, {"get_metadata"})


if __name__ == "__main__":
    unittest.main()
