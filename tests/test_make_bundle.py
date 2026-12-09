"""Runs the generated Make Code module body exactly as Make would, against a simulated Airtable.

The simulation plays Make's part: search Airtable, pass the rows in, apply the returned writes.
"""
import itertools
import json
import subprocess
import sys
import textwrap
import unittest

from helpers import ROOT, fixture

BUNDLE = ROOT / "dist" / "make_code_module.py"
DRIVE_FILE = {"drive_id": "drive-jdd-staff", "file_id": "f-001", "duration_sec": 22}


def load_bundle():
    subprocess.run([sys.executable, str(ROOT / "tools" / "build_make_bundle.py")], check=True,
                   capture_output=True)
    body = BUNDLE.read_text()
    ns = {}
    exec("def make_code(input):\n" + textwrap.indent(body, "    "), ns)
    return ns["make_code"]


class MakeSide:
    """A pretend Airtable base plus the searches a scenario would do."""

    def __init__(self, code):
        self.code = code
        self.db = {t: {} for t in ("Assets", "Content Versions", "Approvals", "Delivery Jobs",
                                    "Run Events", "Staging Outbox", "Intake Requests")}
        self.computed = {"Content Versions": "Review Updated", "Intake Requests": "Created"}
        self.ids = itertools.count(1)

    def rows(self, table, **match):
        return [{"id": rid, "fields": f} for rid, f in self.db[table].items()
                if all(f.get(k) == v for k, v in match.items())]

    def call(self, **inp):
        # Values travel as JSON text through Make, so round-trip them the same way.
        out = self.code(json.loads(json.dumps(inp)))
        json.dumps(out)  # output must be plain JSON for Make
        # Apply exactly what the scenario's "Make an API call" step would send.
        for call in out["api_calls"]:
            body = json.loads(call["body"])
            self.assertLessEqual(len(body["records"]), 10)
            table = call["table"]
            for rec in body["records"]:
                # Airtable refuses writes to computed fields.
                assert self.computed.get(table) not in rec["fields"], rec
                if call["method"] == "POST":
                    rid = f"rec{next(self.ids):014d}"
                    self.db[table][rid] = dict(rec["fields"])
                else:
                    rid = rec["id"]
                    self.db[table][rid].update(rec["fields"])
                if table in self.computed:
                    self.db[table][rid][self.computed[table]] = "2026-12-07T00:00:00.000Z"
        return out

    def assertLessEqual(self, a, b):
        assert a <= b, (a, b)


class MakeBundle(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.code = staticmethod(load_bundle())

    def setUp(self):
        self.m = MakeSide(self.code)

    def intake(self, name="01_approved", drive_file=DRIVE_FILE):
        sub = fixture(name)
        existing = self.m.rows("Assets", **{"Drive ID": sub["drive_id"], "Drive File ID": sub["file_id"]})
        return self.m.call(action="intake", brand_id=sub["brand_id"], submission=json.dumps(sub),
                           drive_file=drive_file, records={"Assets": existing})

    def draft(self, asset_id, drive_file=DRIVE_FILE):
        return self.m.call(action="draft", brand_id="jdd", asset_id=asset_id,
                           destination_id="staging_instagram_reel", format_id="vertical_9x16",
                           drive_file=drive_file, records={"Assets": self.m.rows("Assets", **{"Asset ID": asset_id})})

    def approve(self, version_id, seen_hash):
        return self.m.call(action="approve", brand_id="jdd", version_id=version_id, reviewer="vernon",
                           seen_content_hash=seen_hash,
                           records={"Content Versions": self.m.rows("Content Versions", **{"Version ID": version_id})})

    def deliver(self, approval_id):
        appr = self.m.rows("Approvals", **{"Approval ID": approval_id})
        vid = appr[0]["fields"]["Version ID"]
        version = self.m.rows("Content Versions", **{"Version ID": vid})
        asset_ids = version[0]["fields"]["Asset IDs"].split(",")
        assets = [r for a in asset_ids for r in self.m.rows("Assets", **{"Asset ID": a})]
        jobs = self.m.rows("Delivery Jobs", **{"Version ID": vid})
        outbox = self.m.rows("Staging Outbox", **{"Version ID": vid})
        return self.m.call(action="deliver", brand_id="jdd", approval_id=approval_id,
                           outbox_ref=("staging:" + outbox[0]["fields"]["Idempotency Key"]) if outbox else None,
                           records={"Approvals": appr, "Content Versions": version, "Assets": assets,
                                    "Delivery Jobs": jobs})

    def test_full_path_and_replays(self):
        first = self.intake()
        self.assertTrue(first["ok"], first)
        self.assertEqual(len(self.m.db["Assets"]), 1)
        again = self.intake()
        self.assertEqual(again["result"]["asset_id"], first["result"]["asset_id"])
        self.assertEqual(len(self.m.db["Assets"]), 1)

        d = self.draft(first["result"]["asset_id"])
        self.assertTrue(d["ok"], d)
        self.assertEqual(d["result"]["status"], "in_review")
        vid, h = d["result"]["version_id"], d["result"]["content_hash"]

        a = self.approve(vid, h)
        self.assertTrue(a["ok"], a)
        status = self.m.rows("Content Versions", **{"Version ID": vid})[0]["fields"]["Status"]
        self.assertEqual(status, "approved")

        out1 = self.deliver(a["result"]["approval_id"])
        self.assertTrue(out1["ok"], out1)
        out2 = self.deliver(a["result"]["approval_id"])
        self.assertTrue(out2["result"]["duplicate_suppressed"])
        self.assertEqual(len(self.m.db["Delivery Jobs"]), 1)
        self.assertEqual(len(self.m.db["Staging Outbox"]), 1)
        pkg = json.loads(next(iter(self.m.db["Staging Outbox"].values()))["Package JSON"])
        self.assertFalse(pkg["publish"])

    def test_unknown_permission_is_held_with_no_version(self):
        r = self.intake("02_unknown_permission", {"drive_id": "drive-jdd-staff", "file_id": "f-002", "duration_sec": 18})
        self.assertEqual(r["result"]["status"], "restricted")
        d = self.draft(r["result"]["asset_id"], {"drive_id": "drive-jdd-staff", "file_id": "f-002", "duration_sec": 18})
        self.assertFalse(d["ok"])
        self.assertIn("permission_unknown", d["reasons"])
        self.assertEqual(self.m.db["Content Versions"], {})
        self.assertTrue(any(f.get("Error Class") == "blocked" for f in self.m.db["Run Events"].values()))

    def test_caption_typed_into_airtable_blocks_approval(self):
        asset = self.intake()["result"]["asset_id"]
        d = self.draft(asset)
        rec = self.m.rows("Content Versions", **{"Version ID": d["result"]["version_id"]})[0]
        rec["fields"]["Caption"] += " Only $30!"
        a = self.approve(d["result"]["version_id"], d["result"]["content_hash"])
        self.assertFalse(a["ok"])
        self.assertEqual(a["reasons"], ["content_changed_outside_engine"])
        self.assertEqual(self.m.db["Approvals"], {})

    def test_missing_drive_file_is_refused(self):
        r = self.intake(drive_file=None)
        self.assertFalse(r["ok"])
        self.assertEqual(r["reasons"], ["source_file_not_found"])
        self.assertEqual(self.m.db["Assets"], {})

    def test_unknown_brand_and_bad_action_fail_closed(self):
        self.assertFalse(self.m.call(action="draft", brand_id="brand_x", asset_id="a", destination_id="d",
                                     format_id="f")["ok"])
        self.assertEqual(self.m.call(action="publish")["reasons"], ["unknown_action:publish"])

    def test_bundle_has_no_secrets_or_network(self):
        import base64, re, zlib
        raw = BUNDLE.read_text()
        packed = re.search(r'_PACKED = """(.*?)"""', raw, re.S).group(1)
        text = (raw + zlib.decompress(base64.b64decode("".join(packed.split()))).decode()).lower()
        self.assertIn("def run(", text)  # the check really sees the unpacked engine
        for word in ("api_key", "token=", "bearer ", "urllib.request", "import requests", "http.client"):
            self.assertNotIn(word, text)


class CombinedActions(unittest.TestCase):
    """The two calls the Make scenarios actually use: intake_and_draft and review."""

    @classmethod
    def setUpClass(cls):
        cls.code = staticmethod(load_bundle())

    def setUp(self):
        self.m = MakeSide(self.code)

    def add_request(self, name="01_approved", duration=22):
        sub = fixture(name)
        fields = {"Request": name, "Brand ID": sub["brand_id"], "Drive ID": sub["drive_id"],
                  "Drive File ID": sub["file_id"], "Permission": sub["permission"],
                  "Evidence JSON": json.dumps(sub["evidence"]), "Privacy Flag": sub["privacy_flag"],
                  "Known Context JSON": json.dumps(sub["known_context"]),
                  "Submitted By": sub["submitted_by"], "Created": "2026-12-07T00:00:00.000Z"}
        if duration is not None:
            fields["Duration Sec"] = duration
        rid = f"rec{next(self.m.ids):014d}"
        self.m.db["Intake Requests"][rid] = fields
        return rid

    def scenario_a(self, rid):
        req = {"id": rid, "createdTime": "2026-12-07T00:00:00.000Z", "fields": self.m.db["Intake Requests"][rid]}
        f = req["fields"]
        assets = self.m.rows("Assets", **{"Drive ID": f.get("Drive ID"), "Drive File ID": f.get("Drive File ID")})
        return self.m.call(action="intake_and_draft", request=req, assets=assets)

    def scenario_b(self, version_rec_id):
        f = self.m.db["Content Versions"][version_rec_id]
        row = {"id": version_rec_id, "fields": dict(f)}
        assets = [r for a in f["Asset IDs"].split(",") for r in self.m.rows("Assets", **{"Asset ID": a})]
        jobs = self.m.rows("Delivery Jobs", **{"Version ID": f["Version ID"]})
        outbox = self.m.rows("Staging Outbox", **{"Version ID": f["Version ID"]})
        return self.m.call(action="review", version=row, assets=assets, jobs=jobs, outbox=outbox)

    def version_rec(self, version_id):
        return self.m.rows("Content Versions", **{"Version ID": version_id})[0]["id"]

    def test_request_to_staging_outbox(self):
        rid = self.add_request()
        a = self.scenario_a(rid)
        self.assertTrue(a["ok"], a)
        req = self.m.db["Intake Requests"][rid]
        self.assertTrue(req["Processed"])
        self.assertTrue(json.loads(req["Result"])["ok"])
        vrec = self.version_rec(a["result"]["version_id"])

        self.m.db["Content Versions"][vrec].update({"Review Action": "approve", "Reviewer": "vernon"})
        b = self.scenario_b(vrec)
        self.assertTrue(b["ok"], b)
        self.assertEqual(self.m.db["Content Versions"][vrec]["Status"], "approved")
        self.assertTrue(json.loads(self.m.db["Content Versions"][vrec]["Review Result"])["ok"])
        self.assertEqual(len(self.m.db["Staging Outbox"]), 1)
        self.assertEqual(len(self.m.db["Approvals"]), 1)

        # A replayed review run (same row) must not stage a second package.
        again = self.scenario_b(vrec)
        self.assertEqual(len(self.m.db["Staging Outbox"]), 1)
        self.assertEqual(len(self.m.db["Delivery Jobs"]), 1)
        self.assertFalse(again["ok"] and not again["result"].get("duplicate_suppressed"))

    def test_replayed_request_makes_no_duplicate_asset(self):
        rid = self.add_request()
        self.scenario_a(rid)
        self.scenario_a(rid)
        self.assertEqual(len(self.m.db["Assets"]), 1)

    def test_held_request_is_marked_with_reasons(self):
        rid = self.add_request("02_unknown_permission", 18)
        a = self.scenario_a(rid)
        self.assertFalse(a["ok"])
        self.assertEqual(self.m.db["Content Versions"], {})
        result = json.loads(self.m.db["Intake Requests"][rid]["Result"])
        self.assertIn("permission_unknown", result["reasons"])
        self.assertTrue(self.m.db["Intake Requests"][rid]["Processed"])

    def test_missing_duration_means_file_not_found(self):
        rid = self.add_request(duration=None)
        a = self.scenario_a(rid)
        self.assertEqual(a["reasons"], ["source_file_not_found"])
        self.assertTrue(self.m.db["Intake Requests"][rid]["Processed"])

    def test_table_ids_replace_names_in_paths(self):
        ids = {"Assets": "tblAAAAAAAAAAAAAA", "Intake Requests": "tblIIIIIIIIIIIIII"}
        rid = self.add_request()
        req = {"id": rid, "fields": self.m.db["Intake Requests"][rid]}
        out = self.code({"action": "intake_and_draft", "request": req, "assets": [],
                         "table_ids": json.dumps(ids)})
        paths = {c["table"]: c["path"] for c in out["api_calls"]}
        self.assertEqual(paths["Assets"], "/tblAAAAAAAAAAAAAA")
        self.assertEqual(paths["Intake Requests"], "/tblIIIIIIIIIIIIII")
        self.assertEqual(paths["Run Events"], "/Run%20Events")

    def form_request(self, **extra):
        fields = {"Request": "form", "Brand ID": "jdd", "Drive ID": "drive-jdd-staff",
                  "Drive File ID": "f-001", "Duration Sec": 22, "Permission": "confirmed",
                  "Submitted By": "staff-a", "Dog Name": "Juniper", "Notes": "Steady pace.", **extra}
        rid = f"rec{next(self.m.ids):014d}"
        self.m.db["Intake Requests"][rid] = fields
        return rid

    def test_form_fields_build_evidence_and_context(self):
        rid = self.form_request(**{"Evidence Type": "signed_release", "Evidence Reference": "release-77"})
        a = self.scenario_a(rid)
        self.assertTrue(a["ok"], a)
        version = self.m.db["Content Versions"][self.version_rec(a["result"]["version_id"])]
        self.assertIn("Juniper", version["Hook"] + version["Caption"])

    def test_form_without_evidence_reference_is_held(self):
        rid = self.form_request(**{"Evidence Type": "signed_release"})
        a = self.scenario_a(rid)
        self.assertFalse(a["ok"])
        self.assertEqual(self.m.db["Content Versions"], {})

    def test_share_link_fills_file_id_and_default_folder(self):
        folder = "1QFPSvqcREGK7Fsy-A6MRXQqwd5JM5x-m"
        fid = "1AbCdEfGhIjKlMnOpQrStUvWxYz012345"
        for link in (f"https://drive.google.com/file/d/{fid}/view?usp=sharing",
                     f"https://drive.google.com/open?id={fid}"):
            with self.subTest(link=link):
                self.m = MakeSide(self.code)
                rid = self.form_request(**{"Drive ID": "", "Drive File ID": "", "Share Link": link,
                                           "Evidence Type": "signed_release", "Evidence Reference": "r-1"})
                a = self.scenario_a(rid)
                self.assertTrue(a["ok"], a)
                req = self.m.db["Intake Requests"][rid]
                self.assertEqual(req["Drive File ID"], fid)
                self.assertEqual(req["Drive ID"], folder)
                asset = next(iter(self.m.db["Assets"].values()))
                self.assertEqual(asset["Drive File ID"], fid)

    def test_brand_id_is_case_insensitive_and_long_source_still_drafts(self):
        rid = self.form_request(**{"Brand ID": " JDD ", "Duration Sec": 153,
                                   "Evidence Type": "signed_release", "Evidence Reference": "r-1"})
        a = self.scenario_a(rid)
        self.assertTrue(a["ok"], a)

    def test_length_in_minutes_and_seconds(self):
        for length in ("2:33", 153, "0:02:33"):
            with self.subTest(length=length):
                self.m = MakeSide(self.code)
                rid = self.form_request(**{"Duration Sec": None, "Length": length,
                                           "Evidence Type": "signed_release", "Evidence Reference": "r-1"})
                a = self.scenario_a(rid)
                self.assertTrue(a["ok"], a)
                version = next(iter(self.m.db["Content Versions"].values()))
                self.assertIn('"duration_sec": 153', json.dumps(version).replace('\\"', '"'))

    def test_resubmitted_known_file_with_new_notes_is_held(self):
        rid1 = self.form_request(**{"Evidence Type": "signed_release", "Evidence Reference": "r-1"})
        self.assertTrue(self.scenario_a(rid1)["ok"])
        rid2 = self.form_request(**{"Evidence Type": "signed_release", "Evidence Reference": "r-1",
                                    "Notes": "New notes for the same clip."})
        a = self.scenario_a(rid2)
        self.assertFalse(a["ok"])
        self.assertIn("resubmitted_with_changes", a["reasons"])
        self.assertEqual(len(self.m.db["Assets"]), 1)
        self.assertEqual(len(self.m.db["Content Versions"]), 1)
        self.assertIn("resubmitted_with_changes", self.m.db["Intake Requests"][rid2]["Result"])

    def test_unreadable_share_link_is_held(self):
        rid = self.form_request(**{"Drive ID": "", "Drive File ID": "", "Share Link": "https://example.com/x",
                                   "Evidence Type": "signed_release", "Evidence Reference": "r-1"})
        a = self.scenario_a(rid)
        self.assertFalse(a["ok"])
        self.assertTrue(self.m.db["Intake Requests"][rid]["Processed"])
        self.assertEqual(self.m.db["Content Versions"], {})

    def test_edit_then_reject(self):
        a = self.scenario_a(self.add_request())
        vrec = self.version_rec(a["result"]["version_id"])
        self.m.db["Content Versions"][vrec].update({"Review Action": "edit", "Reviewer": "vernon",
                                                    "Edit Hook": "Rain day, still running"})
        e = self.scenario_b(vrec)
        self.assertTrue(e["ok"], e)
        self.assertEqual(self.m.db["Content Versions"][vrec]["Status"], "superseded")
        new_rec = self.version_rec(e["result"]["version_id"])
        self.assertEqual(self.m.db["Content Versions"][new_rec]["Hook"], "Rain day, still running")
        self.m.db["Content Versions"][new_rec].update({"Review Action": "reject", "Reviewer": "vernon",
                                                       "Review Note": "not this week"})
        r = self.scenario_b(new_rec)
        self.assertTrue(r["ok"], r)
        self.assertEqual(self.m.db["Content Versions"][new_rec]["Status"], "rejected")
        self.assertEqual(self.m.db["Staging Outbox"], {})

    def test_unlisted_reviewer_and_typed_caption_are_refused(self):
        a = self.scenario_a(self.add_request())
        vrec = self.version_rec(a["result"]["version_id"])
        self.m.db["Content Versions"][vrec].update({"Review Action": "approve", "Reviewer": "someone"})
        self.assertFalse(self.scenario_b(vrec)["ok"])
        self.m.db["Content Versions"][vrec]["Caption"] += " Only $30!"
        self.m.db["Content Versions"][vrec]["Reviewer"] = "vernon"
        b = self.scenario_b(vrec)
        self.assertEqual(b["reasons"], ["content_changed_outside_engine"])
        self.assertEqual(self.m.db["Staging Outbox"], {})


if __name__ == "__main__":
    unittest.main()
