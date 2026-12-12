---
name: asc-subscription-pricing
description: Automates safe, idempotent bulk subscription pricing updates, CSV territory normalization, price-point snapping, baseline price backups, and 175-territory post-apply audits in App Store Connect via the shared core client. Use when updating regional/PPP subscription prices, normalizing pricing CSVs (including Apple's custom Kosovo code XKS), generating dry-run snapping reports, running 2-territory pricing pilots, or auditing live subscription prices. Do NOT trigger for Asset Library uploads (screenshots/app previews), ASO metadata or localization text edits, customer review management, sales/analytics reports, or non-subscription one-time in-app purchases.
---

# App Store Connect Subscription Pricing (`asc-subscription-pricing`)

This skill manages end-to-end bulk auto-renewable subscription pricing rollouts (`ONE_MONTH`, `THREE_MONTHS`, `ONE_YEAR`) using the shared hardened client in `core/asc_client.py`.

## Safety Guarantees

- **Read-only by default**: `core.asc_client.ASCClient` enforces `allow_mutations=False` unless `--apply` is explicitly passed. Any `POST`, `PATCH`, `PUT`, or `DELETE` call raises `RuntimeError` outside `--apply`.
- **Zero secret exposure**: Never modify `.env` or `*.p8`, and never print `.p8` contents or JWT tokens to stdout, stderr, or logs.
- **Data isolation**: All CSVs, backups, caches, dry-run reports, and apply logs default to `data/pricing/` (gitignored).
- **Schema & rules reference**: Read `references/csv_format_and_rules.md` before changing CSV structure, `START_DATE`, or conflict handling.

## Prerequisites

1. Repository root `.env` contains `ASC_ISSUER_ID`, `ASC_KEY_ID`, `ASC_KEY_PATH`, `ASC_BUNDLE_ID`, `START_DATE` (`today_utc + 2 days` minimum), and `PRESERVE_CURRENT_PRICE` (`true` or `false`).
2. Workspace virtual environment `.venv` is installed from `requirements.txt`.
3. Source pricing CSV is placed at `data/pricing/prices.csv` with columns `country_code,currency,monthly,three_month,annual`.

## Mandatory 4-Stage Safety Protocol

Always execute all four stages in strict order from the workspace root. Do not skip stages.

### Stage 1: CSV Normalization (Offline)

Normalize country codes (ISO-2 to Apple ISO-3, preserving Apple's custom Kosovo code `XK` -> `XKS`), strip currency symbols, validate positive numeric prices and 3-letter currency codes, and write `data/pricing/prices_normalized.csv`.

```powershell
.\.venv\Scripts\python.exe .agents/skills/asc-subscription-pricing/scripts/normalize_csv.py
```

**Gate**: Confirm zero duplicate territories, expected total territory count, and clean numeric output in `data/pricing/prices_normalized.csv`.

### Stage 2: Read-Only Dry-Run & 175-Territory Baseline Backup

Runs strictly read-only (`POST=0, PATCH=0, DELETE=0`). Discovers the app and target subscriptions, backs up all 175 territories to `data/pricing/backup_prices.json`, fetches/caches Apple price points in `data/pricing/price_points_cache.json`, snaps target prices (`0.00%` exact-match target), checks for scheduled conflicts, and writes `data/pricing/dry_run_report.csv`.

```powershell
.\.venv\Scripts\python.exe .agents/skills/asc-subscription-pricing/scripts/update_asc_prices.py --dry-run
```

Before moving to Stage 3, preserve a frozen pre-apply baseline copy for Stage 4 auditing:

```powershell
Copy-Item data\pricing\backup_prices.json data\pricing\backup_prices_baseline.json
```

**Gate**: Verify in the dry-run summary and `data/pricing/dry_run_report.csv`:
- `HTTP requests sent: GET=..., POST=0, PATCH=0, DELETE=0`
- `Scheduled conflict : 0` (or every conflict intentionally understood and skipped)
- `Currency mismatch : 0`, `No price points : 0`, and acceptable `diff_pct` (`0.00%` target)
- `preserveCurrentPrice=true` applies ONLY to price increases and `false` to price decreases.

### Stage 3: 2-Territory Pilot Test + Manual UI Verification

Select exactly **two** contrasting target territories from `dry_run_report.csv`: one **price increase** territory and one **price decrease** territory (for example, `TUR,VNM`). Run `--apply` restricted with `--only`:

```powershell
.\.venv\Scripts\python.exe .agents/skills/asc-subscription-pricing/scripts/update_asc_prices.py --apply --only <INCREASE_TERRITORY>,<DECREASE_TERRITORY>
```

**Mandatory Manual Gate**: Open App Store Connect in a browser and verify both pilot territories across `ONE_MONTH`, `THREE_MONTHS`, and `ONE_YEAR` before proceeding:
- Scheduled effective date matches `START_DATE`.
- Scheduled customer prices match `prices_normalized.csv`.
- Increase territory preserves existing subscriber prices (`preserveCurrentPrice=true` when enabled in `.env`).
- Decrease territory does **not** preserve the higher legacy price (`preserveCurrentPrice=false`).

### Stage 4: Full Apply & 175-Territory Read-Only Post-Apply Audit

1. **Full Apply**: Applies remaining territories with row-level `preserveCurrentPrice` (`true` only on price increases when `PRESERVE_CURRENT_PRICE=true`; `false` on decreases). Idempotent and resumable via `data/pricing/apply_log.csv`—pilot rows and any previously completed `SUCCESS` rows are skipped automatically.

```powershell
.\.venv\Scripts\python.exe .agents/skills/asc-subscription-pricing/scripts/update_asc_prices.py --apply
```

2. **175-Territory Read-Only Post-Apply Audit**: Runs with `allow_mutations=False` (`POST=0, PATCH=0, DELETE=0`). Compares live App Store Connect prices across all 175 territories against `data/pricing/backup_prices_baseline.json`, `data/pricing/prices_normalized.csv`, and `data/pricing/apply_log.csv`.

```powershell
.\.venv\Scripts\python.exe .agents/skills/asc-subscription-pricing/scripts/audit_post_apply.py
```

**Gate**: Confirm `[ALL CHECKS PASSED]` with:
- Check A: Every changing target row matches `START_DATE` and target `customerPrice`; unchanged rows have zero scheduled changes.
- Check B: Live Apple `preserved` flags and `apply_log.csv` match the row-level increase/decrease direction rule.
- Check C: All non-target territories remain completely untouched (zero scheduled changes, identical `customerPrice` and `pricePointId`, `preserved=False`).
- Audit HTTP counts show `POST=0, PATCH=0, DELETE=0`.

## Useful CLI Flags & Artifacts

| Script / Flag | Default / Purpose |
| :--- | :--- |
| `normalize_csv.py --input <path> --output <path>` | Override input/output CSV paths (defaults to `data/pricing/prices.csv` and `data/pricing/prices_normalized.csv`). |
| `update_asc_prices.py --backup` | Strictly read-only discovery + 175-territory backup only (`data/pricing/backup_prices.json`). |
| `update_asc_prices.py --data-dir <dir>` | Override artifact directory (default: `data/pricing`). |
| `update_asc_prices.py --workers N --batch-size M` | Tune read-only price-point fetch concurrency and territory batch size (defaults: `1` and `8`). |
| `update_asc_prices.py --refresh-cache` | Bypass `data/pricing/price_points_cache.json` and re-fetch price points from Apple. |
| `update_asc_prices.py --skip-large-diff` | In `--apply` mode, automatically skip rows where snapped price differs from target by `> 3%`. |
| `audit_post_apply.py --baseline --csv --apply-log --start-date` | Override audit input file paths or expected `startDate`. |
