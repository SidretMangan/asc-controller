---
name: asc-aso-metadata
description: Exports, lints, diffs, and safely bulk-updates multi-language App Store Connect ASO and Store Listing metadata (app name, subtitle, keywords, promotional text, description, what's new, support URL, marketing URL) with strict Apple character-limit validation, keyword hygiene checks, live vs. draft version state locking, and field-level PATCH diffing. Use when auditing store listing localizations, checking keyword optimization, updating live promotional text, or pushing localized metadata to an editable App Store draft version. Do NOT trigger for subscription pricing updates, Asset Library images or videos, customer review triage or responses, sales/analytics reports, or In-App Events.
---

# App Store Connect ASO Metadata (`asc-aso-metadata`)

This skill governs safe multi-language App Store Connect ASO metadata export, offline linting, field-level diff previews, and gated bulk `PATCH` updates via `core/asc_client.py`.

## Safety Guarantees

- **Strict Read-Only Default**: `export_aso_metadata.py` always runs with `ASCClient(allow_mutations=False)` (`POST=0, PATCH=0, DELETE=0`). `update_aso_metadata.py` defaults to read-only `--dry-run` (`allow_mutations=False`) unless `--apply` is explicitly passed.
- **Hard Offline Validation Gate**: Before any API mutation, `validate_metadata_row()` enforces Apple's character limits (`name<=30`, `subtitle<=30`, `keywords<=100`, `promotional_text<=170`, `description<=4000`, `whats_new<=4000`) and URL schemes, plus warns on spaces after commas and duplicate tokens already in `name`/`subtitle`. Any hard error aborts immediately (exit code `1`, `PATCH=0`).
- **Locked-Version Protection**: `promotionalText` may update live on `READY_FOR_SALE` / `READY_FOR_DISTRIBUTION` without App Review. All other fields (`name`, `subtitle`, `keywords`, `description`, `whatsNew`, `supportUrl`, `marketingUrl`) are **strictly refused** (`SKIPPED_LOCKED_VERSION`) unless an editable version/appInfo exists (`PREPARE_FOR_SUBMISSION`, `DEVELOPER_REJECTED`, `REJECTED`, `METADATA_REJECTED`, `INVALID_BINARY`).
- **Field-Level Diff & Blank-Cell Safety**: Only changed attributes are sent in `PATCH` payloads; unchanged locales are skipped (`SKIPPED_UNCHANGED`). Empty CSV cells do not wipe non-empty remote values unless `--allow-clear` is passed.
- **Idempotent Logging & Zero Secret Exposure**: Applied rows are `fsync`-logged to `data/aso_metadata/aso_update_log.csv` and skipped on resume. Never modify `.env` or `*.p8`, and never print key contents or JWTs.
- **Reference Documentation**: Read `references/aso_metadata_rules.md` for endpoints, limits, review locking rules, CSV schema, and keyword hygiene details.

## Prerequisites

1. Repository root `.env` contains `ASC_ISSUER_ID`, `ASC_KEY_ID`, `ASC_KEY_PATH`, and `ASC_BUNDLE_ID` (unless `--app-id` is supplied).
2. Workspace `.venv` is installed from `requirements.txt`.
3. Runtime exports, CSVs, and logs default to gitignored `data/aso_metadata/`.

## Mandatory 4-Stage Safety Workflow

Execute all four stages in strict order from the workspace root. Never run `--apply` before reviewing Stage 2 lint and diff output.

### Stage 1: Strictly Read-Only Export & Full Backup

Fetches live and editable `appInfos` + `appStoreVersions` localizations (`POST=0, PATCH=0, DELETE=0`), writing `aso_metadata_backup.json` and `aso_metadata_snapshot.csv` under `data/aso_metadata/`:

```powershell
.\.venv\Scripts\python.exe .agents/skills/asc-aso-metadata/scripts/export_aso_metadata.py
```

### Stage 2: Offline Lint & Field-Level Diff Dry-Run

Edit a working copy (e.g., `data/aso_metadata/aso_metadata.csv`), then run read-only lint + diff preview (`PATCH=0`):

```powershell
# Default safest mode: promotionalText only (updates live without App Review)
.\.venv\Scripts\python.exe .agents/skills/asc-aso-metadata/scripts/update_aso_metadata.py --csv data/aso_metadata/aso_metadata.csv --mode promo-only

# Draft-version mode: full metadata against an editable draft version/appInfo
.\.venv\Scripts\python.exe .agents/skills/asc-aso-metadata/scripts/update_aso_metadata.py --csv data/aso_metadata/aso_metadata.csv --mode draft-version
```

**Gate**: Resolve all hard errors, review keyword hygiene warnings, confirm `PATCH=0`, and verify exact planned field diffs per locale.

### Stage 3: 2-Locale Pilot Apply + Manual UI Verification

Apply to 2 representative locales first (e.g., `en-US,tr`) and verify in App Store Connect UI before bulk rollout:

```powershell
.\.venv\Scripts\python.exe .agents/skills/asc-aso-metadata/scripts/update_aso_metadata.py --csv data/aso_metadata/aso_metadata.csv --mode promo-only --only en-US,tr --apply
```

**Mandatory Manual Gate**: Inspect `data/aso_metadata/aso_update_log.csv` (confirm `HTTP 200`, `UPDATED`) and verify both locales in App Store Connect UI.

### Stage 4: Full Idempotent Apply + Post-Apply Read-Only Audit

1. Apply all remaining locales (pilot locales already logged as `UPDATED` are skipped idempotently):

```powershell
.\.venv\Scripts\python.exe .agents/skills/asc-aso-metadata/scripts/update_aso_metadata.py --csv data/aso_metadata/aso_metadata.csv --mode promo-only --apply
```

2. Run a read-only post-apply export to verify final live/draft state (`POST=0, PATCH=0, DELETE=0`):

```powershell
.\.venv\Scripts\python.exe .agents/skills/asc-aso-metadata/scripts/export_aso_metadata.py --output-dir data/aso_metadata/post_apply_audit
```

## CLI Options

| Script / Flag | Default | Purpose |
| :--- | :--- | :--- |
| `export_aso_metadata.py --app-id <ID>` | Auto-resolved via `ASC_BUNDLE_ID` | Target App Store Connect numeric app ID. |
| `export_aso_metadata.py --platform <P>` | `IOS` | Platform filter: `IOS`, `MAC_OS`, `TV_OS`, or `VISION_OS`. |
| `export_aso_metadata.py --output-dir <DIR>` | `data/aso_metadata` | Directory for `aso_metadata_backup.json` and `aso_metadata_snapshot.csv`. |
| `update_aso_metadata.py --csv <PATH>` | `data/aso_metadata/aso_metadata.csv` | Input metadata CSV (`locale,name,subtitle,keywords,promotional_text,description,whats_new,support_url,marketing_url`). |
| `update_aso_metadata.py --mode <M>` | `promo-only` | `promo-only`, `draft-version`, or `all`. |
| `update_aso_metadata.py --only <L1,L2>` | `None` | Comma-separated locale filter for pilot runs (e.g., `en-US,tr`). |
| `update_aso_metadata.py --log-csv <PATH>` | `data/aso_metadata/aso_update_log.csv` | Append-only `fsync` log used for idempotent resume. |
| `update_aso_metadata.py --apply` | `False` (read-only dry-run by default) | Enable `PATCH` execution after lint and lock checks pass. |
| `update_aso_metadata.py --allow-clear` | `False` | Allow empty CSV cells to clear non-empty remote values. |
| `update_aso_metadata.py --delay <FLOAT>` | `0.2` | Throttle delay in seconds between `PATCH` calls. |
