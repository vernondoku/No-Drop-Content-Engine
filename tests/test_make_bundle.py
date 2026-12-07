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
                                    "Run Events", "Staging Outbox")}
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
                if call["method"] == "POST":
                    self.db[table][f"rec{next(self.ids):014d}"] = dict(rec["fields"])
                else:
                    self.db[table][rec["id"]].update(rec["fields"])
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
        text = BUNDLE.read_text().lower()
        for word in ("api_key", "token=", "bearer ", "urllib.request", "import requests", "http.client"):
            self.assertNotIn(word, text)


if __name__ == "__main__":
    unittest.main()
