from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from content_engine.brand import load_brand  # noqa: E402
from content_engine.engine import Engine  # noqa: E402
from content_engine.fakes import FakeContentModel, FakeDrive, InMemoryWorkStore, StagingOutbox  # noqa: E402

DEST = "staging_instagram_reel"
FMT = "vertical_9x16"


def fixture(name: str) -> dict:
    return json.loads((ROOT / "fixtures" / "intake" / f"{name}.json").read_text())


def make_engine(model=None, outbox=None) -> Engine:
    jdd = load_brand(ROOT / "brands" / "jdd.json")
    b = load_brand(ROOT / "tests" / "fixtures" / "brand_b.json")
    return Engine(
        brands={jdd.brand_id: jdd, b.brand_id: b},
        drive=FakeDrive(ROOT / "fixtures" / "drive_manifest.json"),
        store=InMemoryWorkStore(),
        model=model or FakeContentModel(),
        outbox=outbox or StagingOutbox(),
        clock=lambda: "2026-12-07T00:00:00+00:00",
    )


def with_caption(extra: str):
    def override(out):
        out = copy.deepcopy(out)
        out["caption"] += " " + extra
        return out
    return override


def draft_ready(eng: Engine, name: str = "01_approved"):
    asset = eng.intake(fixture(name))
    res = eng.generate_draft("jdd", asset.asset_id, DEST, FMT)
    return asset, res
