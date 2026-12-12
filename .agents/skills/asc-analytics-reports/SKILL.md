---
name: asc-analytics-reports
description: Inspects and initializes App Store Connect Analytics Report requests (ONGOING or ONE_TIME_SNAPSHOT), polls report instances, safely downloads and decompresses .txt.gz Analytics TSV segments before Apple's 35-day expiration, and exports Sales & Trends and Subscription reports via GET /v1/salesReports. Use when archiving App Store Analytics data, downloading daily/weekly/monthly sales or subscription reports, or setting up ongoing analytics exports. Do NOT trigger for subscription pricing schedules, Asset Library media, ASO metadata edits, customer reviews, or offers/retention management.
---

# App Store Connect Analytics & Sales Reports (`asc-analytics-reports`)

This skill automates local archiving of Apple's **Analytics Reports API** (preventing Apple's 35-day instance expiration data loss) and **Sales & Trends / Subscription Reports** (`GET /v1/salesReports`) via `core/asc_client.py`.

## Safety Guarantees

- **Strict Read-Only Default**: Listing requests (`--list-requests`), downloading Analytics segments (`--download`), and downloading Sales reports (`download_sales_reports.py`) ALWAYS run with `ASCClient(allow_mutations=False)` (`POST=0, PATCH=0, DELETE=0`). Only `--create-request ... --apply` enables `POST /v1/analyticsReportRequests`.
- **Pre-Signed URL Auth Isolation**: `ASCClient.download_presigned()` enforces `https://` and strips the `Authorization` Bearer header completely so ASC JWTs are never sent to CDN/object-storage URLs.
- **Gzip Bomb & Path-Traversal Guards**: All `.txt.gz` segments and Sales gzip payloads are decompressed through a streaming byte cap (`--max-decompressed-mb`, default `100` MB) and written only to sanitized paths verified inside `--output-dir`.
- **Idempotent Local Archiving & Zero Secret Exposure**: Downloaded segment IDs are `fsync`-logged to `data/analytics_reports/downloaded_segments_log.csv` and skipped on resume. Never modify `.env` or `*.p8`, and never print key contents or JWTs.
- **Reference Documentation**: Read `references/analytics_and_sales_rules.md` for endpoints, 35-day retention, 24–48h initial delay, Sales report filter combinations, and TSV column-name rules.

## Prerequisites

1. Repository root `.env` contains `ASC_ISSUER_ID`, `ASC_KEY_ID`, `ASC_KEY_PATH`, and `ASC_BUNDLE_ID` (unless `--app-id` is supplied).
2. For Sales & Trends reports (`download_sales_reports.py`), `.env` must also include `ASC_VENDOR_NUMBER` (or pass `--vendor-number`).
3. Runtime archives and logs default to gitignored `data/analytics_reports/`.

## Workflow

### Step 1: Inspect Existing Analytics Report Requests (Strictly Read-Only)

Check whether an `ONGOING` or `ONE_TIME_SNAPSHOT` request already exists (`POST=0`):

```powershell
.\.venv\Scripts\python.exe .agents/skills/asc-analytics-reports/scripts/manage_analytics_reports.py --list-requests
```

### Step 2: Initialize Analytics Report Request (One-Time Admin Opt-In)

Only required once if no active `ONGOING` request exists (requires **Admin** role; Apple takes 24–48h to generate initial instances):

```powershell
# Dry-run preview (POST=0)
.\.venv\Scripts\python.exe .agents/skills/asc-analytics-reports/scripts/manage_analytics_reports.py --create-request ONGOING

# Apply after confirmation (POST=1)
.\.venv\Scripts\python.exe .agents/skills/asc-analytics-reports/scripts/manage_analytics_reports.py --create-request ONGOING --apply
```

### Step 3: Poll Instances & Archive `.txt.gz` Segments (Strictly Read-Only)

Run periodically (before Apple's 35-day expiration) to archive decompressed `.tsv` files under `data/analytics_reports/segments/`:

```powershell
.\.venv\Scripts\python.exe .agents/skills/asc-analytics-reports/scripts/manage_analytics_reports.py --download --category APP_STORE_ENGAGEMENT,APP_STORE_COMMERCE --granularity DAILY --since 2026-01-01
```

### Step 4: Download Sales & Trends / Subscription Reports (Strictly Read-Only)

Exports decompressed TSV reports into `data/analytics_reports/sales/` (`POST=0, PATCH=0, DELETE=0`):

```powershell
# Single daily sales report
.\.venv\Scripts\python.exe .agents/skills/asc-analytics-reports/scripts/download_sales_reports.py --report-type SALES --frequency DAILY --date 2026-03-01

# Date-range export for daily subscription events
.\.venv\Scripts\python.exe .agents/skills/asc-analytics-reports/scripts/download_sales_reports.py --report-type SUBSCRIPTION_EVENT --frequency DAILY --date-range 2026-03-01 2026-03-07
```

## CLI Options

| Script / Flag | Default | Purpose |
| :--- | :--- | :--- |
| `manage_analytics_reports.py --list-requests` | Default action | List existing `analyticsReportRequests` (read-only). |
| `manage_analytics_reports.py --create-request <T>` | `None` | Initialize `ONGOING` or `ONE_TIME_SNAPSHOT` (dry-run unless `--apply`). |
| `manage_analytics_reports.py --download` | `False` | Read-only poll and decompress `.txt.gz` segments into `data/analytics_reports/`. |
| `manage_analytics_reports.py --category <C1,C2>` | All categories | Filter by `APP_STORE_ENGAGEMENT`, `APP_STORE_COMMERCE`, `APP_USAGE`, `FRAMEWORKS_USAGE`, `PERFORMANCE`. |
| `manage_analytics_reports.py --granularity <G>` | All | Filter instances by `DAILY`, `WEEKLY`, or `MONTHLY`. |
| `manage_analytics_reports.py --since <YYYY-MM-DD>` | `None` | Keep only instances with `processingDate >= YYYY-MM-DD`. |
| `manage_analytics_reports.py --max-decompressed-mb <N>` | `100` | Gzip bomb protection cap per segment (MB). |
| `download_sales_reports.py --vendor-number <N>` | `ASC_VENDOR_NUMBER` | Numeric Apple Vendor Number. |
| `download_sales_reports.py --report-type <T>` | `SALES` | `SALES`, `SUBSCRIPTION`, `SUBSCRIPTION_EVENT`, `SUBSCRIBER`, etc. |
| `download_sales_reports.py --frequency <F>` | `DAILY` | `DAILY`, `WEEKLY`, `MONTHLY`, or `YEARLY`. |
| `download_sales_reports.py --date <D>` / `--date-range <S> <E>` | Required | Single date or inclusive date range matching frequency format. |
| `download_sales_reports.py --overwrite` | `False` | Re-download and overwrite existing local `.tsv` files. |
