---
name: asc-asset-library
description: Audits, lists, deduplicates, and plans safe deletion or archiving of unused App Store Connect Asset Library images and videos using Apple API 4.5+ active-vs-inactive placement verification, live store-surface cross-checks, and 7-bucket fail-closed safety classification. Use when inspecting App Asset Library inventory, detecting exact or filename-variant duplicate screenshots/previews, checking active vs. historical placements, or executing approved cleanup of unused Asset Library media. Do NOT trigger for subscription pricing updates, app metadata or ASO text localization edits, customer review management, or sales/analytics reports.
---

# App Store Connect Asset Library (`asc-asset-library`)

This skill governs safe App Store Connect Asset Library (API 4.5+) discovery, exhaustive active-vs-inactive placement verification, duplicate detection, live store-surface cross-checking, and fail-closed cleanup via `core/asc_client.py`.

## Safety Guarantees

- **Strict Read-Only Default**: Both `audit_asset_library.py` (always) and `cleanup_asset_library.py` (default `--dry-run` unless `--apply` is passed) instantiate `core.asc_client.ASCClient` with `allow_mutations=False`, guaranteeing `POST=0, PATCH=0, DELETE=0`.
- **Fail-Closed Placement Verification**: Every image and video is checked against its `/placements` endpoint, splitting `active_placement_count` (`state == "ACTIVE"`) from `inactive_placement_count` (non-`ACTIVE`). Failed lookups or unrecognized states land in `PROTECTED_UNKNOWN` and are **never** touched.
- **Exclusive Candidate Scope & Live Pre-Delete Safety Gate**: `cleanup_asset_library.py` accepts **only** `UNUSED_DELETABLE_CANDIDATE` rows (refusing any other bucket even if passed via `--only`). Before every `DELETE`, it performs a live `GET` on the asset AND a live `GET` on `/placements?limit=200`, aborting with `SKIPPED_SAFETY_GUARD` if live `placement_count > 0` or live `state` is no longer in `{"AWAITING_UPLOAD", "UPLOAD_COMPLETE", "PREPARE_FOR_SUBMISSION", "READY_FOR_REVIEW", "REJECTED", "FAILED"}`.
- **Active Placement Protection**: Any asset with `active_placement_count > 0` is classified `IN_USE` regardless of state and is strictly untouched. Apple retains `state == "ACTIVE"` placements on older released versions and replaced CPP versions (rejecting `DELETE` with `409 STATE_ERROR.ASSET_HAS_PLACEMENTS`); use `--cross-check-surfaces` to reconcile live store slots against Asset Library totals.
- **Zero Secret Exposure**: Never modify `.env` or `*.p8`, and never print `.p8` contents or JWT tokens.
- **Reference Documentation**: Read `references/asset_library_rules.md` for all API 4.5+ endpoints, verified schemas, 7-bucket classification rules, live pre-delete safety gate, and `cleanup_log.csv` schema.

## Prerequisites

1. Repository root `.env` contains `ASC_ISSUER_ID`, `ASC_KEY_ID`, `ASC_KEY_PATH`, and `ASC_BUNDLE_ID` (unless `--app-id` is supplied explicitly).
2. Workspace virtual environment `.venv` is installed from `requirements.txt`.
3. Output artifacts default to `data/asset_library/` (gitignored).

## Mandatory 3-Stage Safety Workflow

Execute all three stages in strict order from the workspace root. Never run `--apply` without completing Stage 1 and receiving explicit user approval.

### Stage 1: Strictly Read-Only Discovery, Placement Audit & Surface Cross-Check

Runs exclusively with `ASCClient(allow_mutations=False)` (`POST=0, PATCH=0, DELETE=0`), writing `asset_library_backup.json`, `asset_audit_report.csv`, and `asset_duplicates_report.csv` under `data/asset_library/`.

```powershell
# Standard read-only audit (resolves app automatically from ASC_BUNDLE_ID in .env)
.\.venv\Scripts\python.exe .agents/skills/asc-asset-library/scripts/audit_asset_library.py

# Recommended: include read-only live store-surface cross-check and concurrent GET workers
.\.venv\Scripts\python.exe .agents/skills/asc-asset-library/scripts/audit_asset_library.py --cross-check-surfaces --workers 6
```

**Gate**: Verify `POST=0, PATCH=0, DELETE=0`, inspect `PROTECTED_UNKNOWN` (investigate if `> 0`), review `INACTIVE_PLACEMENTS_ONLY` and duplicate groups, and confirm the exact `UNUSED_DELETABLE_CANDIDATE` list before Stage 2.

#### Live-Surface Reconciliation (`--cross-check-surfaces`)

Apple keeps `ACTIVE` placements on superseded app versions and replaced CPP versions, so `bucket == IN_USE` does not mean an asset is on a live store page. With `--cross-check-surfaces`, the audit reads `/placements?limit=200&include=image,video` from every localization of the latest live version, any draft version, visible CPPs (non-replaced versions only), active experiments, and active In-App Events. It builds the exact set of live Asset Library IDs and adds `live_status`, `is_on_live_surface`, and `live_surfaces` columns:

| `live_status` | Meaning |
| :--- | :--- |
| `IN_USE_LIVE` | `IN_USE` and present on a live surface. |
| `HISTORICAL_ONLY_UNUSED` | `IN_USE` per Apple, but on no live surface (only superseded versions, replaced CPP versions, or past events). |
| `NOT_IN_USE` | Not `IN_USE` and not on a live surface. |
| `LIVE_ANOMALY` | Not `IN_USE` but found on a live surface. Investigate. |
| `UNKNOWN` | Reconciliation incomplete (any surface lookup failed) or `PROTECTED_UNKNOWN` bucket. Fail-closed. |
| `NOT_CHECKED` | Flag not used. |

`HISTORICAL_ONLY_UNUSED` assets keep `bucket=IN_USE`; `cleanup_asset_library.py` never touches them. Any archive action on them is a separate, approval-gated pilot.

### Stage 2: Dry-Run & Small 2-Asset Pilot Cleanup + Manual UI Verification

1. Run read-only `--dry-run` first (`DELETE=0`) to verify exact candidate counts:

```powershell
.\.venv\Scripts\python.exe .agents/skills/asc-asset-library/scripts/cleanup_asset_library.py
```

2. After explicit user approval of **1–2 confirmed `UNUSED_DELETABLE_CANDIDATE` asset IDs** (ideally 1 image + 1 video), run the pilot with `--apply --only`:

```powershell
.\.venv\Scripts\python.exe .agents/skills/asc-asset-library/scripts/cleanup_asset_library.py --apply --only <IMAGE_ASSET_ID>,<VIDEO_ASSET_ID>
```

**Mandatory Manual Gate**: Inspect `data/asset_library/cleanup_log.csv` (confirm `HTTP 204`, `DELETED`, `POST=0, PATCH=0`) and verify in the **App Store Connect Asset Library UI** that the pilot assets were deleted cleanly and all active app screenshots/previews remain intact before proceeding to Stage 3.

### Stage 3: Approved Bulk Cleanup + Post-Cleanup Read-Only Audit

Only after Stage 2 manual UI verification succeeds and the user approves full deletion of remaining `UNUSED_DELETABLE_CANDIDATE` assets:

1. Run full idempotent cleanup (pilot IDs already marked `DELETED` or `ALREADY_DELETED_404` in `data/asset_library/cleanup_log.csv` are skipped automatically):

```powershell
.\.venv\Scripts\python.exe .agents/skills/asc-asset-library/scripts/cleanup_asset_library.py --apply
```

2. Re-run Stage 1's strictly read-only audit immediately afterward to verify `UNUSED_DELETABLE_CANDIDATE=0` and that all `IN_USE` assets and active placements remain 100% untouched:

```powershell
.\.venv\Scripts\python.exe .agents/skills/asc-asset-library/scripts/audit_asset_library.py --cross-check-surfaces --workers 6
```

### Stage 4: Archive Unused, Non-Live Assets (`archive_asset_library.py`)

Some unused assets cannot be deleted: `DELETE` returns `409 STATE_ERROR.ASSET_PREVIOUSLY_SUBMITTED_FOR_REVIEW` even for `PREPARE_FOR_SUBMISSION` assets with 0 placements (`cleanup_asset_library.py` records this as the terminal result `UNDELETABLE_PREVIOUSLY_SUBMITTED` and never retries it). Assets only attached to superseded versions or replaced CPP versions cannot be deleted either (placements exist). Both groups can be archived with `PATCH {"attributes": {"archived": true}}`, which keeps historical placements intact and moves the asset to `ARCHIVED`.

`archive_asset_library.py` is dry-run by default. With `--apply` it first runs a fresh read-only live-surface reconciliation and aborts (exit code 1, no `PATCH`) if any surface lookup fails. It hard-refuses any asset on a live surface or in state `WAITING_FOR_REVIEW`, `IN_REVIEW`, or `ARCHIVED`, and treats `409`/`422` as terminal `UNARCHIVABLE_CONFLICT`.

```powershell
# Dry-run (no API calls)
.\.venv\Scripts\python.exe .agents/skills/asc-asset-library/scripts/archive_asset_library.py

# Micro-probe on specific assets, then full scopes
.\.venv\Scripts\python.exe .agents/skills/asc-asset-library/scripts/archive_asset_library.py --apply --only <ASSET_ID_1>,<ASSET_ID_2>
.\.venv\Scripts\python.exe .agents/skills/asc-asset-library/scripts/archive_asset_library.py --apply --scope historical-only
.\.venv\Scripts\python.exe .agents/skills/asc-asset-library/scripts/archive_asset_library.py --apply --scope undeletable-unplaced
```

Always re-verify read-only afterwards (live placements unchanged, `filter[state]=ARCHIVED` counts).

> Only `APPROVED` assets can be archived: `PREPARE_FOR_SUBMISSION` assets return `409 STATE_ERROR.INVALID_ASSET_STATE`. Use `--scope historical-only` for bulk runs; the `undeletable-unplaced` scope is expected to be rejected by Apple. Archived assets remain in default listings with `state == "ARCHIVED"`.

## CLI Options

| Script / Flag | Default | Purpose |
| :--- | :--- | :--- |
| `audit_asset_library.py --app-id <ID>` | Auto-resolved via `ASC_BUNDLE_ID` | Target App Store Connect numeric app ID. |
| `audit_asset_library.py --output-dir <PATH>` | `data/asset_library` | Output directory for raw JSON backup and audit/duplicate CSV reports. |
| `audit_asset_library.py --recent-hours <FLOAT>` | `1.0` | Protects unused assets created within this many hours of UTC now. |
| `audit_asset_library.py --workers <INT>` | `4` | Concurrent read-only workers (`1`–`8`) for per-asset `/placements` lookups. |
| `audit_asset_library.py --skip-ref-data` | `False` | Skip optional `GET /v1/appAssetLibraryRefData` spec lookup. |
| `audit_asset_library.py --cross-check-surfaces` | `False` | Read-only cross-check of active versions, CPPs, PPOs, and In-App Events. |
| `cleanup_asset_library.py --audit-csv <PATH>` | `data/asset_library/asset_audit_report.csv` | Input Stage 1 audit CSV (filtered strictly to `UNUSED_DELETABLE_CANDIDATE`). |
| `cleanup_asset_library.py --log-csv <PATH>` | `data/asset_library/cleanup_log.csv` | Idempotent per-asset cleanup log (`fsync`ed after every row). |
| `cleanup_asset_library.py --apply` | `False` (read-only dry-run by default) | Enable live pre-delete safety gate and `DELETE` execution. |
| `cleanup_asset_library.py --only <ID1,ID2>` | `None` | Restrict cleanup to specific `UNUSED_DELETABLE_CANDIDATE` IDs (refuses other buckets). |
| `cleanup_asset_library.py --media-type <TYPE>` | `ALL` | Filter candidates by `IMAGE`, `VIDEO`, or `ALL`. |
| `cleanup_asset_library.py --delay <FLOAT>` | `0.2` | Throttle delay in seconds between `DELETE` requests. |
| `archive_asset_library.py --scope <S>` | `all-unused` | `undeletable-unplaced`, `historical-only`, or `all-unused`. |
| `archive_asset_library.py --only <IDs>` | `None` | Restrict to specific in-scope IDs (refuses others). |
| `archive_asset_library.py --apply` | `False` | Send `PATCH` archive requests (default dry-run). |
| `archive_asset_library.py --delay <FLOAT>` | `0.15` | Delay between `PATCH` calls. |
