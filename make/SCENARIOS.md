# Make scenarios (test stack)

Make orchestrates; the engine decides. Every scenario follows the same pattern:

1. **Trigger** (Airtable watch).
2. **Search** the Airtable rows the step needs (Airtable > Search records).
3. **Code > Run code (Python)** with the body from `dist/make_code_module.py` and the inputs below.
4. **Iterator** over `api_calls` → **Airtable > Make an API call**: method `{{method}}`,
   URL `/v0/<TEST BASE ID>{{path}}`, body `{{body}}`. Auth is Make's own Airtable connection.
5. Write `ok` / `reasons` back to the triggering row so failures are visible, never silent.

No scenario has a publish step. The last stop is the **Staging Outbox** table.

Build the module body with `python3 tools/build_make_bundle.py` after any code or brand change.
Requires a paid Make plan (Code app: Core or higher). Cost is about 2 credits per second of
code run time.

## Scenario A — Intake and draft

Trigger: Airtable > Watch records, table **Intake Requests**, where `Processed` is unchecked.

| # | Module | Settings |
|---|---|---|
| 1 | Airtable > Search records | Assets where `{Drive ID}` = request Drive ID AND `{Drive File ID}` = request Drive File ID |
| 2 | Code > Run code | `action`=`intake`, `brand_id`, `submission` = JSON of the request fields (brand_id, drive_id, file_id, submitted_by, permission, evidence, privacy_flag, known_context), `drive_file` = `{drive_id, file_id, duration_sec}`, `records` = `{"Assets": <rows from 1>}` |
| 3 | Iterator + Make an API call | over `api_calls` from 2 |
| 4 | Router | continue only if `ok` and `result.status` = `cataloged` |
| 5 | Airtable > Search records | Assets where `{Asset ID}` = `result.asset_id` |
| 6 | Code > Run code | `action`=`draft`, `brand_id`, `asset_id`, `destination_id`=`staging_instagram_reel`, `format_id`=`vertical_9x16`, `drive_file`, `records`=`{"Assets": <rows from 5>}` |
| 7 | Iterator + Make an API call | over `api_calls` from 6 |
| 8 | Airtable > Update record | Intake Requests: `Processed` = true, `Result` = ok/reasons from 2 and 6 |

Test stand-in: `Duration Sec` on the request replaces the Google Drive "Get a file" step.
Swapping in the real Drive module later changes only where `drive_file` comes from.

`model_output` is left empty, so the engine uses its fixed template. Adding an AI step later
means passing its JSON as `model_output`; the engine still validates it and runs every check.

## Scenario B — Review decision and staging delivery

The reviewer sets `Review Action` (approve / reject / edit) and `Reviewer` on a
**Content Versions** row. For an edit they fill `Edit Hook` and/or `Edit Caption` first.
Editing `Hook` or `Caption` cells directly is caught: approval fails with
`content_changed_outside_engine`.

Trigger: Airtable > Watch records, table **Content Versions**, where `Review Action` is not empty
and `Review Result` is empty.

| # | Module | Settings |
|---|---|---|
| 1 | Code > Run code | `action` = Review Action, `brand_id`, `version_id`, `reviewer`, `seen_content_hash` = the row's `Content Hash`, `note`, `changes` = `{hook: Edit Hook, caption: Edit Caption}`, `records` = `{"Content Versions": [this row]}` |
| 2 | Iterator + Make an API call | over `api_calls` |
| 3 | Airtable > Update record | this row: `Review Result` = ok/reasons |
| 4 | Router | continue only if action = approve and `ok` |
| 5 | Airtable > Search records ×4 | Approvals by Approval ID; Assets by each ID in `Asset IDs`; Delivery Jobs by Version ID; Staging Outbox by Version ID |
| 6 | Code > Run code | `action`=`deliver`, `brand_id`, `approval_id`, `outbox_ref` = `staging:` + outbox Idempotency Key if a row was found, `records` = rows from 5 plus this version |
| 7 | Iterator + Make an API call | over `api_calls` from 6 |

Re-running B on the same approval writes nothing new: the engine returns
`duplicate_suppressed` and no API calls for Delivery Jobs or Staging Outbox.

## Concurrency

Airtable can't enforce unique keys. Set both scenarios to **sequential processing** (Scenario
settings > Sequential processing = on), so two runs never write the same key at once.

## Not wired yet

- Google Drive "Get a file" for real metadata (needs your go-ahead on which drives).
- An AI step for drafts.
- Any provider draft or publishing step. Not planned for the pilot without separate approval.

## Built in Make (2026-12-07)

Folder "No Drop Content Engine (TEST)", both **inactive**, sequential processing on:
- `NDCE TEST - A: Intake request to draft` (blueprint `make/blueprints/scenario_a.json`)
- `NDCE TEST - B: Review decision to staging outbox` (blueprint `make/blueprints/scenario_b.json`)

Each uses one Code module with the combined actions `intake_and_draft` / `review`. The code is
fetched at run time from this repo's `dist/make_code_module.py` **pinned to a commit SHA**, so
it can't change underneath the scenario. After a code change: rebuild, push, then point the
HTTP module's URL at the new SHA.

## Drive folder pickup (scenario C, added 2026-12-07)

- Scenario C (7343480, on-demand, inactive): watches the Google Drive folder
  "No Drop Content Engine TEST - intake" (`1QFPSvqcREGK7Fsy-A6MRXQqwd5JM5x-m`), skips non-video files,
  reads the clip's duration, and creates an Intake Requests row with Source = `drive_folder`,
  Drive ID = folder ID, Drive File ID, Duration Sec and Share Link. Permission is left empty.
- Staff then fill Permission, Evidence Type/Reference, Dog Name and Notes on that row and tick **Ready**.
- Scenario A now triggers on the `Updated` field with
  `AND(NOT({Processed}), OR({Drive File ID}, {Share Link}), {Permission}, OR({Source} != 'drive_folder', {Ready}))`,
  so form rows run straight away and folder rows wait for Ready.
- Form rows may paste a **Share Link** instead of a file ID; the engine pulls the ID out of `/d/<id>`
  or `?id=<id>` and defaults Drive ID to the brand's `default_drive_id` (the TEST folder). It writes the
  resolved IDs back to the request row.
- The Drive connection (12725796) is read-only (`drive.readonly`).
