# App Store Connect Analytics & Sales Reports Reference (`asc-analytics-reports`)

This reference documents Apple's **Analytics Reports API** and **Sales & Trends Reports API** (`salesReports`), operational constraints, decompression/path-safety rules, and local archive formats.

---

## 1. Analytics Reports API Flow

| Step | Method & Endpoint | Role / Auth | Purpose |
| :--- | :--- | :--- | :--- |
| 1. List Requests | `GET /v1/apps/{id}/analyticsReportRequests?limit=50` | Read-only Bearer JWT | Inspect existing `ONGOING` and `ONE_TIME_SNAPSHOT` report requests. |
| 2. Create Request | `POST /v1/analyticsReportRequests` | **Admin** role (`--apply`) | One-time initialization of `ONGOING` or `ONE_TIME_SNAPSHOT` data generation. |
| 3. List Reports | `GET /v1/analyticsReportRequests/{id}/reports?limit=200` | Read-only Bearer JWT | Discover reports by category (`APP_STORE_ENGAGEMENT`, `APP_STORE_COMMERCE`, `APP_USAGE`, `FRAMEWORKS_USAGE`, `PERFORMANCE`). |
| 4. Poll Instances | `GET /v1/analyticsReports/{id}/instances?limit=200` | Read-only Bearer JWT | List generated report instances by granularity (`DAILY`, `WEEKLY`, `MONTHLY`) and `processingDate`. |
| 5. List Segments | `GET /v1/analyticsReportInstances/{id}/segments?limit=200` | Read-only Bearer JWT | Retrieve pre-signed segment download `url`, `checksum`, and `sizeInBytes`. |
| 6. Download Segment | `GET <segment.url>` | **NO `Authorization` header** | Download gzipped tab-delimited TSV (`.txt.gz`). |

### Critical Pre-Signed URL Security Rule

Apple's segment `url` values point to pre-signed CDN / object-storage endpoints. You **MUST NOT** send the App Store Connect `Authorization: Bearer <JWT>` header to those URLs:
1. Sending Bearer auth to a pre-signed URL breaks the signature (`HTTP 400`).
2. Sending an App Store Connect JWT to a non-API host leaks credentials.

`ASCClient.download_presigned()` validates `https://` and sends an unauthenticated `GET` with `Accept: */*` only.

### Operational Rules

- **35-Day Retention Window**: Apple expires Analytics Report instances approximately **35 days** after generation. Schedule periodic read-only exports (`--download`) to archive TSV segments locally before they expire.
- **24–48 Hour Initial Generation Delay**: After creating a new `ONGOING` or `ONE_TIME_SNAPSHOT` request, Apple typically takes **24 to 48 hours** before the first report instances appear.
- **Parse by Column Name, Never Position**: Apple may add or reorder columns in Analytics TSV outputs; always read columns by header name.

### Decompression & Path Safety Guards

- **Gzip Bomb Protection**: `safe_gzip_decompress()` streams compressed bytes in 64 KB chunks and aborts immediately if decompressed output exceeds `--max-decompressed-mb` (default `100` MB).
- **Checksum Verification**: When Apple provides a 32-char MD5 or 64-char SHA-256 hex `checksum`, the downloaded compressed payload is verified before writing.
- **Path-Traversal Protection**: Every remote path segment (`category`, report name, `granularity`, `processingDate`, `segment_id`) is sanitized via `sanitize_path_component()` and verified via `Path.relative_to(base_dir)`.
- **Idempotent Tracking**: Completed segment IDs are `fsync`-logged to `data/analytics_reports/downloaded_segments_log.csv` and skipped on subsequent runs (`SKIPPED_IDEMPOTENT`).

---

## 2. Sales & Trends Reports API (`GET /v1/salesReports`)

Requires `ASC_VENDOR_NUMBER` in `.env` (or `--vendor-number`) and an API key with **Admin**, **Finance**, or **Sales** role. Sends `Accept: application/a-gzip` and returns gzipped tab-delimited TSV.

### Query Parameters

| Parameter | Values / Format | Notes |
| :--- | :--- | :--- |
| `filter[vendorNumber]` | Digits only (e.g., `00000000`) | Found in App Store Connect → Payments and Financial Reports. |
| `filter[reportType]` | `SALES`, `SUBSCRIPTION`, `SUBSCRIPTION_EVENT`, `SUBSCRIBER`, `PRE_ORDER`, `NEWSSTAND`, `SUBSCRIPTION_OFFER_CODE_REDEMPTION` | Primary report family. |
| `filter[reportSubType]` | `SUMMARY`, `DETAILED`, `SUMMARY_INSTALL_TYPE`, `SUMMARY_TERRITORY`, `SUMMARY_CHANNEL` | Defaults to `DETAILED` for `SUBSCRIBER` and `SUMMARY` for all others. |
| `filter[frequency]` | `DAILY`, `WEEKLY`, `MONTHLY`, `YEARLY` | Controls required `filter[reportDate]` format. |
| `filter[reportDate]` | `DAILY`/`WEEKLY`: `YYYY-MM-DD`, `MONTHLY`: `YYYY-MM`, `YEARLY`: `YYYY` | Weekly reports use the Sunday ending date. |
| `filter[version]` | Optional (e.g., `1_0`, `1_1`, `1_3`) | Omit to let Apple serve the default version, or specify explicitly. |

### `HTTP 404` Behavior

Apple returns `HTTP 404` when a report date has zero transactions or has not finished processing yet. `download_sales_reports.py` records this cleanly as `NO_DATA_404` and continues through date ranges without crashing.
