# App Store Connect Asset Library API Rules & Classification Reference

This reference documents the official Apple App Store Connect API 4.5+ App Asset Library endpoints, verified live response schemas, `AppAssetLibraryAssetState` values, the 7-bucket fail-closed safety classification matrix, and dual duplicate detection rules used by the `asc-asset-library` workspace skill.

## 1. Official Apple App Store Connect API 4.5+ Endpoints

| Endpoint | HTTP Method | Stage | Purpose & Verified Behavior |
| :--- | :--- | :--- | :--- |
| `/v1/apps/{id}/assetLibrary` | `GET` | Stage 1 (Read-Only) | Resolves the `appAssetLibraries` resource ID for an app. |
| `/v1/appAssetLibraries/{id}/images` | `GET` | Stage 1 (Read-Only) | Lists image assets (`limit=200`, follow `links.next`). Supports `filter[state]` and `filter[category]`. |
| `/v1/appAssetLibraries/{id}/videos` | `GET` | Stage 1 (Read-Only) | Lists video assets (`limit=200`, follow `links.next`). Supports `filter[state]` and `filter[category]`. |
| `/v1/appAssetLibraryImages/{id}/placements` | `GET` | Stage 1 (Read-Only) | Lists placement objects referencing an image asset (`limit=200`, follow `links.next`). |
| `/v1/appAssetLibraryVideos/{id}/placements` | `GET` | Stage 1 (Read-Only) | Lists placement objects referencing a video asset (`limit=200`, follow `links.next`). |
| `/v1/appAssetLibraryRefData` | `GET` | Stage 1 (Read-Only, Optional) | Returns `imageSpecs`, `videoSpecs`, `placementTypes`, `placementProfileGroups`, `displayClasses`, and `features` used to map `specId` to readable `spec_name`. |
| `/v1/appAssetLibraryImages/{id}` | `DELETE` | Stages 2–3 (`--apply`) | Permanently deletes an unused, unreviewed image asset (`204 No Content`). Returns `409 STATE_ERROR.ASSET_HAS_PLACEMENTS` if any placement exists. |
| `/v1/appAssetLibraryVideos/{id}` | `DELETE` | Stages 2–3 (`--apply`) | Permanently deletes an unused, unreviewed video asset (`204 No Content`). Returns `409 STATE_ERROR.ASSET_HAS_PLACEMENTS` if any placement exists. |
| `/v1/appAssetLibraryImages/{id}` | `PATCH` | Future Stages 2–3 | Updates image metadata (`referenceName`, etc.) or archives previously `APPROVED`/`ACCEPTED` unused assets. |
| `/v1/appAssetLibraryVideos/{id}` | `PATCH` | Future Stages 2–3 | Updates video metadata (`referenceName`, etc.) or archives previously `APPROVED`/`ACCEPTED` unused assets. |

### Verified Live Schema Notes (API 4.5+)

- **Video Dimensions (`previewFrameImage.image`)**: On `appAssetLibraryVideos`, `attributes.videoAsset` is an HLS `.m3u8` URL string (not a dict). Pixel dimensions (`width`, `height`) live inside `attributes.previewFrameImage.image`.
- **Placement Records (`appAssetLibraryPlacements`)**: Placement objects expose `attributes` (`mediaType`, `placementType`, `placementGroup`, `createdDate`, `lastModifiedDate`, `state`, `stateDetails`) and `links.self`, with **no `relationships`** pointing back to specific version IDs, Custom Product Page IDs, or locales.
- **Historical Version & Replaced CPP Placement Retention**: Apple retains `placement.attributes.state == "ACTIVE"` on historical released App Store versions (which stay downloadable as `READY_FOR_SALE` / `READY_FOR_DISTRIBUTION`) and on `REPLACED_WITH_NEW_VERSION` Custom Product Page versions. As a result, assets used only on older versions/CPPs still report `active_placement_count > 0` and will fail `DELETE` with HTTP `409 STATE_ERROR.ASSET_HAS_PLACEMENTS`. Use `--cross-check-surfaces` to compare live active slots against total Asset Library `ACTIVE` placements.
- **Duplicate Copies Across Surfaces & Display Profiles**: Uploading the same file independently to the Default Product Page and multiple Custom Product Pages—or to separate device profiles (e.g., `IPHONE_DYNAMIC_ISLAND_MEDIUM_PROFILE` vs. `IPHONE_DUO_PROFILE`)—creates distinct Asset Library resources that each carry legitimate `ACTIVE` placements.

## 2. Official `AppAssetLibraryAssetState` Values

All 11 official Apple `AppAssetLibraryAssetState` enum values and their default classification when `active_placement_count == 0`, `inactive_placement_count == 0`, and outside `--recent-hours`:

| `AppAssetLibraryAssetState` | Meaning | Default Bucket (Zero Placements, Not Recent) |
| :--- | :--- | :--- |
| `AWAITING_UPLOAD` | Asset reservation created; binary upload incomplete or abandoned. | `UNUSED_DELETABLE_CANDIDATE` |
| `UPLOAD_COMPLETE` | Binary upload completed; awaiting processing/submission. | `UNUSED_DELETABLE_CANDIDATE` |
| `PREPARE_FOR_SUBMISSION` | Asset prepared for a draft version/event, not yet submitted for review. | `UNUSED_DELETABLE_CANDIDATE` |
| `READY_FOR_REVIEW` | Asset ready for App Review submission, currently unplaced. | `UNUSED_DELETABLE_CANDIDATE` |
| `WAITING_FOR_REVIEW` | Asset queued for App Review. | `PROTECTED_ACTIVE_OR_RECENT` |
| `IN_REVIEW` | Asset currently under active App Review. | `PROTECTED_ACTIVE_OR_RECENT` |
| `ACCEPTED` | Asset accepted by App Review (historical reviewed asset). | `UNUSED_REVIEWED_CANDIDATE` |
| `APPROVED` | Asset approved by App Review (historical reviewed asset). | `UNUSED_REVIEWED_CANDIDATE` |
| `REJECTED` | Asset rejected by App Review, currently unplaced. | `UNUSED_DELETABLE_CANDIDATE` |
| `FAILED` | Asset failed processing or validation (e.g., `INVALID_ASSET_FILE_FORMAT`). | `UNUSED_DELETABLE_CANDIDATE` |
| `ARCHIVED` | Asset already archived in App Store Connect. | `ALREADY_ARCHIVED` |

> **Fail-Closed Rule**: Any asset whose `state` is missing or not in the 11 recognized values above is immediately placed in `PROTECTED_UNKNOWN` and must **never** be modified.

## 3. Strict 7-Bucket Fail-Closed Safety Classification

`classify_asset()` evaluates every asset in strict top-to-bottom precedence order (1 → 7), separating `active_placement_count` (`placement.attributes.state == "ACTIVE"`) from `inactive_placement_count` (non-`ACTIVE` placements):

| Priority | Bucket | Exact Condition | Mutation Policy |
| :---: | :--- | :--- | :--- |
| 1 | `PROTECTED_UNKNOWN` | `placement_lookup_ok == False` OR invalid/negative counts OR missing/unrecognized `state`. | **FAIL-CLOSED — NEVER TOUCH** |
| 2 | `IN_USE` | `active_placement_count > 0` (regardless of valid `state`). | **STRICTLY PROTECTED — NEVER TOUCH** |
| 3 | `INACTIVE_PLACEMENTS_ONLY` | `active_placement_count == 0` AND `inactive_placement_count > 0` (only non-`ACTIVE` historical placements exist). | **REVIEW CAREFULLY** — verify Apple `DELETE` vs. `PATCH` archive eligibility before touching. |
| 4 | `PROTECTED_ACTIVE_OR_RECENT` | Zero placements AND (`state` in `{"WAITING_FOR_REVIEW", "IN_REVIEW"}` OR `createdDate` within `--recent-hours` of UTC now, or non-empty `createdDate` is unparseable). | **PROTECTED — DO NOT TOUCH** |
| 5 | `ALREADY_ARCHIVED` | Zero placements AND `state == "ARCHIVED"`. | **SKIP — ALREADY ARCHIVED** |
| 6 | `UNUSED_DELETABLE_CANDIDATE` | Zero placements AND `state` in `{"AWAITING_UPLOAD", "UPLOAD_COMPLETE", "PREPARE_FOR_SUBMISSION", "READY_FOR_REVIEW", "REJECTED", "FAILED"}`. | Primary candidate for approved `DELETE` in future Stages 2–3. |
| 7 | `UNUSED_REVIEWED_CANDIDATE` | Zero placements AND `state` in `{"APPROVED", "ACCEPTED"}`. | Candidate for approved `PATCH` archive (or verified handling) in future Stages 2–3. |

## 4. Dual Duplicate Detection Rules

`audit_asset_library.py` identifies duplicate asset groups (`total_copies >= 2`) using two complementary keys:

1. **Exact Duplicate Key (`EXACT-001`, ...)**: `(media_type, fileName, fileSize, specId, width, height)` (requires non-empty `fileName` and positive `fileSize`).
2. **Content-Based / Filename-Agnostic Duplicate Key (`CONTENT-001`, ...)**: `(media_type, fileSize, specId, width, height)` (requires positive `fileSize`; catches renamed re-uploads like `shot.png` vs. `shot (1).png`).

Within each group, `in_use_ids` includes only `IN_USE` assets and `unused_ids` includes only `UNUSED_DELETABLE_CANDIDATE` and `UNUSED_REVIEWED_CANDIDATE` assets—never `PROTECTED_*`, `INACTIVE_PLACEMENTS_ONLY`, or `ALREADY_ARCHIVED`.

## 5. Stage 1 & Cleanup Output Artifacts (`data/asset_library/`)

1. **`asset_library_backup.json`**: Complete raw JSON backup of the `assetLibrary`, `ref_data`, `spec_lookup`, raw images/videos, per-asset placements (with `active_count` & `inactive_count`), optional `surface_cross_check`, and HTTP request counts.
2. **`asset_audit_report.csv`**:
   `id,media_type,bucket,state,placement_lookup_ok,placement_count,active_placement_count,inactive_placement_count,latest_placement_date,placement_summary,category,specId,spec_name,fileName,referenceName,fileSize,width,height,createdDate,created_batch_date,lastModifiedDate,exact_dup_group,content_dup_group,dup_group_count`
3. **`asset_duplicates_report.csv`** (groups with `>= 2` copies only):
   `dup_group_id,match_type,media_type,fileName_sample,fileSize,specId,width,height,total_copies,in_use_copies,unused_copies,in_use_ids,unused_ids`
4. **`cleanup_log.csv`** (written by `cleanup_asset_library.py --apply`, flushed and `fsync`ed per row):
   `timestamp_utc,id,media_type,fileName,audit_state,live_state,live_placement_count,http_status,result,detail`

## 5a. Live-Surface Reconciliation (Verified Endpoints)

Placement objects carry no link to a surface unless `include` is used. These read-only endpoints return the exact asset IDs on each surface (`include=image,video` populates `relationships.image` / `relationships.video` and `included`):

| Surface | Endpoint |
| :--- | :--- |
| App Store version localization | `GET /v1/appStoreVersionLocalizations/{id}/placements?limit=200&include=image,video` |
| Custom Product Page localization | `GET /v1/appCustomProductPageLocalizations/{id}/placements?limit=200&include=image,video` |
| In-App Event localization | `GET /v1/appEventLocalizations/{id}/placements?limit=200&include=image,video` |
| PPO treatment localization | `GET /v1/appStoreVersionExperimentTreatmentLocalizations/{id}/placements?...` (unverified; failure marks the reconciliation incomplete) |
| Single placement | `GET /v1/appAssetLibraryPlacements/{id}?include=appStoreVersionLocalization,appCustomProductPageLocalization,appEventLocalization,appStoreVersionExperimentTreatmentLocalization` returns the linked localization ID (other relationships are `null`). |

Only live or editable surfaces are queried: the latest `READY_FOR_SALE` version, draft/in-review versions, visible CPPs with non-`REPLACED_WITH_NEW_VERSION` versions, active experiments, and active events. `filter[state]=ARCHIVED` on images and videos was observed to return empty lists.

`live_status` decision table (fail-closed): reconciliation missing -> `NOT_CHECKED`; reconciliation incomplete or bucket `PROTECTED_UNKNOWN` -> `UNKNOWN`; on a live surface -> `IN_USE_LIVE` (bucket `IN_USE`) or `LIVE_ANOMALY` (any other bucket); not on a live surface -> `HISTORICAL_ONLY_UNUSED` (bucket `IN_USE`) or `NOT_IN_USE`.

`asset_audit_report.csv` gains `live_status`, `is_on_live_surface`, `live_surfaces` right after `bucket`.

> **Verified**: `PATCH /v1/appAssetLibraryImages/{id}` with `{"data": {"type": "appAssetLibraryImages", "id": "<id>", "attributes": {"archived": true}}}` returns HTTP 200 with `attributes.state == "ARCHIVED"`. Existing (historical) placements are preserved, and the asset is returned by `filter[state]=ARCHIVED`. The same payload shape (`appAssetLibraryVideos`) is used for videos. Un-archiving with `archived: false` is expected to work but has NOT been verified.
>
> **Verified**: `DELETE` can return `409 STATE_ERROR.ASSET_PREVIOUSLY_SUBMITTED_FOR_REVIEW` even for `PREPARE_FOR_SUBMISSION` assets with 0 placements. Such assets can never be deleted; `cleanup_asset_library.py` records them as the terminal result `UNDELETABLE_PREVIOUSLY_SUBMITTED`.

> **Verified**: `PATCH` with `archived: true` on a `PREPARE_FOR_SUBMISSION` asset returns `409 STATE_ERROR.INVALID_ASSET_STATE: Only an approved asset can be archived.` Only `APPROVED` assets can be archived. An unplaced asset that was previously submitted for review is therefore neither deletable (`409 ASSET_PREVIOUSLY_SUBMITTED_FOR_REVIEW`) nor archivable, so it cannot be removed through the API (`archive_asset_library.py` records it as `UNARCHIVABLE_CONFLICT`; do not bulk-attempt the `undeletable-unplaced` scope).
>
> **Verified**: archived assets still appear in the default image/video listings (with `state == "ARCHIVED"`), so the listing total does not shrink after archiving. Count active assets by excluding `ARCHIVED`, or use `filter[state]=ARCHIVED` to count archived ones.

### Archive log (`archive_log.csv`, written by `archive_asset_library.py --apply`)

`timestamp_utc,id,media_type,fileName,scope,audit_state,live_state,in_live_set,http_status,result,detail`

Results: `ARCHIVED` (HTTP 200 with state `ARCHIVED`), `NOT_FOUND_404`, `UNARCHIVABLE_CONFLICT` (HTTP 409/422, terminal, never retried), `SKIPPED_SAFETY_GUARD` (asset on a live surface, blocked live state, or lookup failure), `FAILED`. `ARCHIVED`, `UNARCHIVABLE_CONFLICT`, and `NOT_FOUND_404` are skipped idempotently on re-runs. In `--apply` mode a fresh live-surface reconciliation runs first; if it is incomplete the script exits with code 1 before sending any `PATCH`.

## 6. Mandatory Live Pre-Delete Safety Gate & Response Handling (`cleanup_asset_library.py`)

Even when `--apply` is explicitly passed, `cleanup_asset_library.py` enforces three fail-closed layers before issuing `DELETE`:

1. **Bucket Enforcement**: Only rows with `bucket == "UNUSED_DELETABLE_CANDIDATE"` are accepted. Passing any ID outside `UNUSED_DELETABLE_CANDIDATE` (or absent from the audit CSV) via `--only` raises `ValueError` immediately.
2. **Live Asset `GET`**: Queries `GET /v1/appAssetLibraryImages/{id}` (or `/videos/{id}`). If `404`, logs `ALREADY_DELETED_404`. If any non-`2xx` error occurs OR live `attributes.state` is not in `{"AWAITING_UPLOAD", "UPLOAD_COMPLETE", "PREPARE_FOR_SUBMISSION", "READY_FOR_REVIEW", "REJECTED", "FAILED"}`, aborts and logs `SKIPPED_SAFETY_GUARD`.
3. **Live Placements `GET`**: Queries `GET /v1/appAssetLibraryImages/{id}/placements?limit=200` (or `/videos/{id}/placements`, all pages). If lookup fails OR live `placement_count > 0`, aborts and logs `SKIPPED_SAFETY_GUARD`.

### `DELETE` Response Handling & Idempotency
- **`204` / `200`** → `DELETED` (marked complete; skipped as `SKIPPED_IDEMPOTENT` on re-runs).
- **`404`** → `ALREADY_DELETED_404` (marked complete; skipped as `SKIPPED_IDEMPOTENT` on re-runs).
- **`409`** → `SKIPPED_CONFLICT` (logs Apple error detail cleanly without crashing; eligible for retry after manual resolution).
- **Other `4xx`/`5xx` or exception** → `FAILED` (logged cleanly without halting remaining items).
