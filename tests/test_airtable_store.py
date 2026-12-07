"""Airtable adapter: field mapping matches airtable/schema.json, round trips, and fails closed."""
import json
import unittest

from helpers import DEST, FMT, ROOT, fixture

from content_engine.airtable_store import AirtableWorkStore, FakeAirtableClient
from content_engine.brand import load_brand
from content_engine.engine import Engine
from content_engine.fakes import FakeContentModel, FakeDrive, StagingOutbox


def engine_with(client):
    jdd = load_brand(ROOT / "brands" / "jdd.json")
    return Engine({jdd.brand_id: jdd}, FakeDrive(ROOT / "fixtures" / "drive_manifest.json"),
                  AirtableWorkStore(client), FakeContentModel(), StagingOutbox(),
                  clock=lambda: "2026-12-07T00:00:00+00:00")


class AirtableAdapter(unittest.TestCase):
    def setUp(self):
        self.client = FakeAirtableClient()
        self.eng = engine_with(self.client)
        asset = self.eng.intake(fixture("01_approved"))
        self.res = self.eng.generate_draft("jdd", asset.asset_id, DEST, FMT)
        appr = self.eng.approve("jdd", self.res.version.version_id, "vernon", self.res.version.content_hash)
        self.eng.deliver("jdd", appr.approval_id)
        self.eng.intake(fixture("02_unknown_permission"))

    def test_every_written_field_exists_in_schema(self):
        schema = json.loads((ROOT / "airtable" / "schema.json").read_text())
        declared = {t["name"]: {f["name"] for f in t["fields"]} for t in schema["tables"]}
        self.assertEqual(set(self.client.tables) - set(declared), set())
        for table, rows in self.client.tables.items():
            for fields in rows.values():
                self.assertEqual(set(fields) - declared[table], set(), table)

    def test_version_round_trip_keeps_hash(self):
        v, s = self.eng.store.get_version(self.res.version.version_id)
        self.assertEqual(v, self.res.version)
        self.assertEqual(s.status.value, "approved")

    def test_one_row_per_key(self):
        self.assertEqual(len(self.client.tables["Delivery Jobs"]), 1)
        self.eng.intake(fixture("01_approved"))
        self.assertEqual(len(self.client.tables["Assets"]), 2)

    def test_hand_made_duplicate_row_fails_closed(self):
        row = next(iter(self.client.tables["Assets"].values()))
        self.client.create_record("Assets", dict(row))
        with self.assertRaises(RuntimeError):
            self.eng.intake(fixture("01_approved"))

    def test_versions_are_never_rewritten(self):
        with self.assertRaises(ValueError):
            self.eng.store.put_version(self.res.version, self.eng.store.get_version(self.res.version.version_id)[1])


if __name__ == "__main__":
    unittest.main()
