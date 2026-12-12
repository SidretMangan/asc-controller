---
name: asc-offers-and-retention
description: Audits App Store Connect subscription groups, subscription localizations, Introductory Offers, Win-Back Offers, Offer Codes, and API 4.6+ Retention Messages (read-only), and safely validates, dry-runs, creates, or updates Win-Back Offers via declarative JSON/CSV plans with territory price-point resolution and idempotent logging. Use when inspecting subscription offer coverage, auditing churn-defense retention messages, or launching/updating Win-Back Offers. Do NOT trigger for base subscription pricing schedules, Asset Library media, ASO app metadata, customer reviews, or analytics/sales reports.
---

# App Store Connect Offers & Retention (`asc-offers-and-retention`)

This skill governs read-only auditing of subscription growth & churn-defense configurations (Introductory Offers, Win-Back Offers, Offer Codes, Subscription Localizations, and API 4.6+ Retention Messaging) and gated Win-Back Offer creation/updates via `core/asc_client.py`.

## Safety Guarantees

- **Strict Read-Only Default**: `audit_offers_and_retention.py` always runs with `ASCClient(allow_mutations=False)` (`POST=0, PATCH=0, DELETE=0`). `manage_winback_offers.py` defaults to read-only `--dry-run` (`allow_mutations=False`) unless `--apply` is explicitly passed.
- **Graceful Degradation for API 4.6+ Retention Messaging**: If `GET /v1/apps/{id}/retentionMessages` returns HTTP `403` or `404` on older accounts/keys, the audit records `UNAVAILABLE_HTTP_403` / `UNAVAILABLE_HTTP_404` and completes cleanly.
- **Hard Offline Validation Gate**: Before any API call, `validate_winback_entry()` enforces valid Apple enums, eligibility bounds (`min <= max`, durations `>= 1`), date order (`start_date < end_date`), and Apple's immutability rule (forbidding `territories`, `offer_mode`, or `duration` changes on `update`). Any violation aborts immediately (exit code `1`, `POST=0, PATCH=0`).
- **Pilot Scoping & Idempotent `fsync` Logging**: Use `--only <REFERENCE_NAME>` for a single-offer / single-territory pilot. Completed mutations are `fsync`-logged to `data/offers_and_retention/winback_log.csv` and skipped on resume. Never modify `.env` or `*.p8`, and never print key contents or JWTs.
- **Reference Documentation**: Read `references/offers_and_retention_rules.md` for endpoints, roles, Win-Back immutability rules, and JSON/CSV plan schemas.

## Prerequisites

1. Repository root `.env` contains `ASC_ISSUER_ID`, `ASC_KEY_ID`, `ASC_KEY_PATH`, and `ASC_BUNDLE_ID` (unless `--app-id` is supplied).
2. API key role: **Admin**, **App Manager**, or **Marketing**.
3. Runtime backups, plans, summaries, and logs default to gitignored `data/offers_and_retention/`.

## Mandatory 4-Stage Safety Workflow

Execute all four stages in strict order from the workspace root. Never run `--apply` without completing Stages 1–2 and obtaining explicit user approval.

### Stage 1: Full Read-Only Offers & Retention Audit

Inspects all subscription groups, subscriptions, localizations, Introductory Offers, Win-Back Offers, Offer Codes, and Retention Messages (`POST=0, PATCH=0, DELETE=0`), writing `offers_and_retention_backup.json`, `offers_summary.csv`, and `offers_and_retention_summary.md` under `data/offers_and_retention/`:

```powershell
.\.venv\Scripts\python.exe .agents/skills/asc-offers-and-retention/scripts/audit_offers_and_retention.py
```

### Stage 2: Declarative Win-Back Plan Dry-Run & Validation

Validates eligibility rules offline and resolves target territory price points via read-only `GET` (`POST=0, PATCH=0`):

```powershell
.\.venv\Scripts\python.exe .agents/skills/asc-offers-and-retention/scripts/manage_winback_offers.py --plan data/offers_and_retention/winback_plan.json
```

### Stage 3: Single-Offer / Single-Territory Pilot + Manual UI Verification

Apply a single pilot entry first via `--only` and verify it in App Store Connect UI:

```powershell
.\.venv\Scripts\python.exe .agents/skills/asc-offers-and-retention/scripts/manage_winback_offers.py --plan data/offers_and_retention/winback_plan.json --only <REFERENCE_NAME> --apply
```

**Mandatory Manual Gate**: Inspect `data/offers_and_retention/winback_log.csv` and confirm eligibility rules, dates, priority, and pricing in App Store Connect UI before full rollout.

### Stage 4: Full Approved Apply + Post-Apply Read-Only Audit

```powershell
# Apply remaining plan entries (pilot entry skipped idempotently)
.\.venv\Scripts\python.exe .agents/skills/asc-offers-and-retention/scripts/manage_winback_offers.py --plan data/offers_and_retention/winback_plan.json --apply

# Read-only post-apply verification audit
.\.venv\Scripts\python.exe .agents/skills/asc-offers-and-retention/scripts/audit_offers_and_retention.py --output-dir data/offers_and_retention/post_apply_audit
```

## CLI Options

| Script / Flag | Default | Purpose |
| :--- | :--- | :--- |
| `audit_offers_and_retention.py --app-id <ID>` | Auto-resolved via `ASC_BUNDLE_ID` | Target App Store Connect numeric app ID. |
| `audit_offers_and_retention.py --output-dir <DIR>` | `data/offers_and_retention` | Output directory for JSON backup, CSV, and Markdown summary. |
| `manage_winback_offers.py --plan <PATH>` | `data/offers_and_retention/winback_plan.json` | Declarative `.json` or `.csv` Win-Back Offer plan. |
| `manage_winback_offers.py --log-csv <PATH>` | `data/offers_and_retention/winback_log.csv` | Append-only `fsync` log used for idempotent resume. |
| `manage_winback_offers.py --only <REF1,REF2>` | `None` | Comma-separated `reference_name` or `offer_id` pilot filter. |
| `manage_winback_offers.py --apply` | `False` (read-only dry-run by default) | Enable `POST` / `PATCH` execution after validation passes. |
| `manage_winback_offers.py --delay <FLOAT>` | `0.2` | Throttle delay in seconds between mutating requests. |
