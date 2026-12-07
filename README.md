# No Drop Content Engine — first isolated slice

Checkpoint build for handoff section 5, steps 1–2. Synthetic fixtures and mocked adapters only:
no network calls, no credentials, no live accounts, no publishing, no changes to Drive.

## Run it

Needs Python 3.11+ and nothing else (standard library only).

```bash
python3 -m unittest discover -s tests -v                 # 48 tests, in-memory store
STORE=airtable python3 -m unittest discover -s tests     # same tests through the Airtable adapter (fake Airtable)
python3 tools/build_make_bundle.py                       # writes dist/make_code_module.py for Make's Code module
PYTHONPATH=src python3 -m content_engine demo --out out  # writes out/review_report.md, out/run_events.jsonl, out/outbox/
```

## What exists vs. what is speculative

| Piece | State |
|---|---|
| Brand config (`brands/jdd.json`) | Built. September baseline facts and CTAs, confirmed by Vern 2026-12-07. Staging destinations only. |
| Intake contract, permission gate, claim/CTA/link/phone checks, human routing | Built, deterministic, tested |
| Draft schema validation, review queue, edit, reject, version-bound approval | Built, tested |
| Staging outbox, idempotent delivery, timeout reconciliation | Built, tested |
| Airtable adapter (`airtable_store.py`, `airtable/schema.json`) | Built and tested against a fake Airtable. Not yet pointed at a real base |
| Drive, model, outbox adapters | **Fakes only** (`fakes.py`). Real adapters not started |
| Make Code module bundle (`dist/make_code_module.py`, `make_actions.py`) | Built. Tested by running the generated body the way Make does, against a simulated Airtable |
| Make scenarios | Layout written (`make/SCENARIOS.md`). Not yet built in Make |
| Renderer, provider drafts | Not started |
| Content Producer prompt | Not written. Fake model returns a deterministic template |

## Implementation boundary

```
intake JSON ──► Engine.intake ──► permission gate ──► ContentModel.draft ──► schema + policy check
 (from Make)        │ (dedupe key: brand/drive/file)                               │
                    └─► restricted record (held)                        in_review │ held
                                                                                  ▼
          staging outbox ◄── Engine.deliver ◄── Engine.approve(hash) ◄── review queue / edit / reject
          (dedupe key: brand/version/destination; recheck permission, hash, brand, destination)
```

- **Code owns:** policy, permission, brand checks, schema validation, versioning, approval hash, idempotency keys, adapters.
- **Make keeps (later):** receiving intake, notifications, routing to the reviewer, calling these checks, handoffs.
- **Airtable:** `AirtableWorkStore` implements `WorkStore` over a small `AirtableClient` interface. Five tables (Assets, Content Versions, Approvals, Delivery Jobs, Run Events) are defined in `airtable/schema.json`. Brand facts stay in Git, not Airtable. Airtable has no unique constraints, so the adapter looks up by key before creating, refuses to guess if it finds two rows for one key, and needs one writer per key at a time (serialize in Make).

## Layout

```
brands/jdd.json            pilot brand config (the only place brand facts live)
fixtures/                  synthetic Drive manifest + 8 intake submissions
src/content_engine/
  models.py                BrandConfig-adjacent records: Asset, ContentVersion, Approval, DeliveryJob, RunEvent
  brand.py                 config loader; refuses any destination that is not staging_outbox
  keys.py                  intake key, delivery key, content hash
  policy.py                permission gate, pricing/claim/link/phone checks, human routing
  schema.py                intake contract and model-output validation
  ports.py                 one interface per outside tool
  fakes.py                 fake Drive (read-only), in-memory store, fake model, staging outbox
  engine.py                the draft path
tests/                     unittest suite + a second synthetic brand for isolation tests
```

## Rules the tests pin

- `unknown`, `do_not_publish`, `confirmed` without a release, `previously_published` without reuse evidence, a privacy flag, or injury/complaint/refund/legal/privacy notes: cataloged as restricted, no draft, no outbox item.
- Prices, `%` offers, "free/discount", health/outcome/safety claims, brand-blocked geography, unapproved links or phones: draft is **held** and cannot be approved.
- The model picks a CTA by ID; the text always comes from config. It cannot use a dog name staff didn't supply.
- Approval binds to the content hash (hook, caption, CTA, edit brief, source media, destination). Any edit supersedes the old version and its approval.
- Permission is rechecked at delivery, so a revocation after approval blocks delivery.
- Replayed intake returns the same record. Replayed delivery returns the same job and writes nothing new. A timeout is reconciled against the outbox before any resend.
- A source from a drive the brand doesn't list, an unknown brand, or another brand's ID is refused. Core code contains no brand names (tested).

## Known limits / assumptions

- `reuse_consent` evidence stands in for D-019 until its exact rule is confirmed.
- Keyword checks over-block on purpose (e.g. "safe", "free"). Held drafts go to a human, they are not lost.
- The output is an **edit brief**, not a rendered video.
- State is in memory; the demo writes files to `out/` only.
