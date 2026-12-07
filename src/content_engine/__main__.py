"""Local demo: python -m content_engine demo [--out out]

Runs every intake fixture through the mocked path, approves the eligible draft, delivers it to
the local staging outbox, replays intake and delivery, and writes a review report.
"""
from __future__ import annotations

import argparse
import json
import shutil
from dataclasses import asdict
from pathlib import Path

from .brand import load_brand
from .engine import Blocked, Engine
from .fakes import FakeContentModel, FakeDrive, InMemoryWorkStore, StagingOutbox

ROOT = Path(__file__).resolve().parents[2]


def build_engine(out_dir: Path | None = None) -> Engine:
    brand = load_brand(ROOT / "brands" / "jdd.json")
    return Engine(
        brands={brand.brand_id: brand},
        drive=FakeDrive(ROOT / "fixtures" / "drive_manifest.json"),
        store=InMemoryWorkStore(),
        model=FakeContentModel(),
        outbox=StagingOutbox(out_dir / "outbox" if out_dir else None),
        clock=lambda: "2026-12-07T00:00:00+00:00",
    )


def demo(out_dir: Path) -> int:
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True)
    eng = build_engine(out_dir)
    lines = ["# Review report (synthetic fixtures, staging only)", ""]

    lines += ["## Intake and drafting", "", "| Fixture | Result | Reasons |", "|---|---|---|"]
    approved_version = None
    for path in sorted((ROOT / "fixtures" / "intake").glob("*.json")):
        sub = json.loads(path.read_text())
        try:
            asset = eng.intake(sub)
        except Blocked as b:
            lines.append(f"| {path.stem} | refused at intake | {', '.join(b.reasons)} |")
            continue
        res = eng.generate_draft("jdd", asset.asset_id, "staging_instagram_reel", "vertical_9x16")
        if res.version is None:
            lines.append(f"| {path.stem} | held, no draft generated | {', '.join(res.reasons)} |")
        else:
            lines.append(f"| {path.stem} | draft {res.version.version_id} {res.status.value} | {', '.join(res.reasons) or '-'} |")
            if res.status.value == "in_review" and approved_version is None:
                approved_version = res.version

    lines += ["", "## Review queue", ""]
    for v in eng.review_queue("jdd"):
        lines += [f"### {v.version_id} -> {v.destination_id}", "",
                  f"- Source: `{v.sources[0].drive_id}/{v.sources[0].file_id}`",
                  f"- Hook: {v.hook}", f"- Caption: {v.caption}", f"- CTA: {v.cta_text}",
                  f"- Edit brief ({v.edit_brief['duration_sec']}s): " + "; ".join(v.edit_brief["shots"]),
                  f"- Content hash: `{v.content_hash[:16]}...`", ""]

    lines += ["## Approval and delivery", ""]
    if approved_version:
        appr = eng.approve("jdd", approved_version.version_id, "vernon", approved_version.content_hash)
        first = eng.deliver("jdd", appr.approval_id)
        replay = eng.deliver("jdd", appr.approval_id)
        again = eng.intake(json.loads((ROOT / "fixtures" / "intake" / "01_approved.json").read_text()))
        lines += [f"- Approved {approved_version.version_id} by vernon.",
                  f"- First delivery: {first.job.status.value}, key `{first.job.idempotency_key}`.",
                  f"- Replayed delivery: duplicate suppressed = {replay.duplicate_suppressed}.",
                  f"- Replayed intake returned existing asset {again.asset_id}.",
                  f"- Staging outbox items: {len(list((out_dir / 'outbox').glob('*.json')))}", ""]

    (out_dir / "review_report.md").write_text("\n".join(lines) + "\n")
    with (out_dir / "run_events.jsonl").open("w") as f:
        for e in eng.store.events():
            f.write(json.dumps(asdict(e), default=str) + "\n")
    print("\n".join(lines))
    print(f"Wrote {out_dir}/review_report.md, run_events.jsonl and outbox/")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(prog="content_engine")
    sub = p.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("demo", help="run fixtures through the mocked path")
    d.add_argument("--out", default="out")
    args = p.parse_args()
    if args.cmd == "demo":
        return demo(Path(args.out))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
