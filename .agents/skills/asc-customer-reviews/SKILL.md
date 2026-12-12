---
name: asc-customer-reviews
description: Fetches, filters, summarizes, and triages App Store Connect customer reviews by rating, territory, date, and unanswered status, and safely dry-runs, posts, overwrites, or deletes localized developer responses with 5,970-character validation and fail-closed existing-response protection. Use when auditing App Store reviews, prioritizing unanswered or negative feedback, or publishing developer responses. Do NOT trigger for subscription pricing updates, Asset Library images or videos, ASO metadata or store listing text edits, sales/analytics reports, or In-App Events.
---

# App Store Connect Customer Reviews (`asc-customer-reviews`)

This skill governs strictly read-only App Store customer review fetching, rating/territory triage, and gated developer response publishing or deletion via `core/asc_client.py`.

## Safety Guarantees

- **Strict Read-Only Default**: `fetch_reviews.py` always instantiates `ASCClient(allow_mutations=False)` (`POST=0, PATCH=0, DELETE=0`). `respond_reviews.py` defaults to read-only `--dry-run` (`allow_mutations=False`) unless `--apply` is explicitly passed.
- **Hard Pre-Flight Validation Gate**: Before any mutation, `validate_response_draft()` enforces non-empty `review_id`, non-empty `response_body` (except `--delete-existing`), and Apple's **5,970-character** limit. Any invalid draft aborts immediately (exit code `1`, `POST=0, DELETE=0`).
- **Fail-Closed Existing-Response Guard**: Before every `POST` or `DELETE`, `respond_reviews.py` runs `GET /v1/customerReviews/{review_id}?include=response`. Failed lookups abort as `SKIPPED_SAFETY_GUARD`. Reviews with an existing response (`PUBLISHED` or `PENDING_PUBLISH`) are strictly skipped (`SKIPPED_EXISTING_RESPONSE`) unless `--overwrite` is explicitly passed.
- **Crash-Safe Idempotent Logging & Zero Secret Exposure**: Every action is immediately `fsync`-logged to `data/customer_reviews/responses_log.csv` and skipped on resumed runs. Never modify `.env` or `*.p8`, and never print key contents or JWTs.
- **Reference Documentation**: Read `references/customer_reviews_rules.md` for endpoints, response publication delay, overwrite rules, and CSV schemas.

## Prerequisites

1. Repository root `.env` contains `ASC_ISSUER_ID`, `ASC_KEY_ID`, `ASC_KEY_PATH`, and `ASC_BUNDLE_ID` (unless `--app-id` is supplied).
2. Workspace `.venv` is installed from `requirements.txt`.
3. Runtime backups, reports, draft CSVs, and logs default to gitignored `data/customer_reviews/`.

## Mandatory 3-Stage Safety Workflow

Execute all three stages in strict order from the workspace root. Never run `--apply` before reviewing Stage 1 triage output and Stage 2 dry-run results.

### Stage 1: Strictly Read-Only Fetch & Triage

Paginates all reviews with `include=response` (`POST=0, PATCH=0, DELETE=0`), writing `reviews_backup.json` and `reviews_report.csv` under `data/customer_reviews/` and printing rating and territory breakdowns:

```powershell
# Full read-only fetch and summary
.\.venv\Scripts\python.exe .agents/skills/asc-customer-reviews/scripts/fetch_reviews.py

# Triage unanswered 1-to-3 star reviews since a date
.\.venv\Scripts\python.exe .agents/skills/asc-customer-reviews/scripts/fetch_reviews.py --unanswered-only --max-rating 3 --since 2026-01-01
```

### Stage 2: Draft Responses CSV, Dry-Run & Single-Review Pilot

1. Prepare `data/customer_reviews/responses_draft.csv` with columns `review_id,response_body`.
2. Run strictly read-only `--dry-run` (`POST=0, DELETE=0`) to validate lengths and check for existing responses:

```powershell
.\.venv\Scripts\python.exe .agents/skills/asc-customer-reviews/scripts/respond_reviews.py --csv data/customer_reviews/responses_draft.csv
```

3. After user approval, run a 1-review pilot with `--apply --only <REVIEW_ID>`:

```powershell
.\.venv\Scripts\python.exe .agents/skills/asc-customer-reviews/scripts/respond_reviews.py --csv data/customer_reviews/responses_draft.csv --only <REVIEW_ID> --apply
```

**Mandatory Manual Gate**: Inspect `data/customer_reviews/responses_log.csv` (confirm `RESPONDED`) and verify the response appears in App Store Connect UI (note: newly posted responses show `PENDING_PUBLISH` before becoming `PUBLISHED`).

### Stage 3: Approved Full Apply & Post-Apply Read-Only Audit

1. Publish all remaining approved drafts (pilot reviews already marked `RESPONDED` in `responses_log.csv` are skipped idempotently):

```powershell
.\.venv\Scripts\python.exe .agents/skills/asc-customer-reviews/scripts/respond_reviews.py --csv data/customer_reviews/responses_draft.csv --apply
```

2. Run a read-only post-apply fetch to verify updated response coverage (`POST=0, PATCH=0, DELETE=0`):

```powershell
.\.venv\Scripts\python.exe .agents/skills/asc-customer-reviews/scripts/fetch_reviews.py --unanswered-only
```

## CLI Options

| Script / Flag | Default | Purpose |
| :--- | :--- | :--- |
| `fetch_reviews.py --app-id <ID>` | Auto-resolved via `ASC_BUNDLE_ID` | Target App Store Connect numeric app ID. |
| `fetch_reviews.py --output-dir <DIR>` | `data/customer_reviews` | Output directory for `reviews_backup.json` and `reviews_report.csv`. |
| `fetch_reviews.py --unanswered-only` | `False` | Keep only reviews with no developer response. |
| `fetch_reviews.py --max-rating <1-5>` | `None` | Keep only reviews with `rating <= max-rating` (e.g., `3`). |
| `fetch_reviews.py --territory <CODES>` | `None` | Filter by ISO-3 territory code(s), e.g., `USA` or `USA,TUR`. |
| `fetch_reviews.py --since <ISO_DATE>` | `None` | Keep only reviews created on or after `YYYY-MM-DD` (UTC). |
| `respond_reviews.py --csv <PATH>` | `data/customer_reviews/responses_draft.csv` | Input draft CSV (`review_id,response_body`). |
| `respond_reviews.py --log-csv <PATH>` | `data/customer_reviews/responses_log.csv` | Idempotent `fsync` response log CSV. |
| `respond_reviews.py --only <ID1,ID2>` | `None` | Comma-separated review IDs for pilot runs. |
| `respond_reviews.py --overwrite` | `False` | Explicitly allow replacing an existing developer response. |
| `respond_reviews.py --delete-existing` | `False` | Delete existing responses via `DELETE` instead of posting. |
| `respond_reviews.py --apply` | `False` (read-only dry-run by default) | Enable `POST` / `DELETE` execution after validation and pre-checks. |
| `respond_reviews.py --delay <FLOAT>` | `0.2` | Throttle delay in seconds between mutating requests. |
