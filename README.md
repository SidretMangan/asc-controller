# asc-controller

[![CI](https://github.com/SidretMangan/asc-controller/actions/workflows/ci.yml/badge.svg)](https://github.com/SidretMangan/asc-controller/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB.svg)](requirements.txt)
[![App Store Connect API 4.x](https://img.shields.io/badge/App%20Store%20Connect%20API-4.x-0D96F6.svg)](https://developer.apple.com/documentation/appstoreconnectapi)
[![Agent Skills Compatible](https://img.shields.io/badge/Agent%20Skills-Compatible-2EA44F.svg)](AGENTS.md)

## What is `asc-controller`?

**`asc-controller`** is an open-source, local-first **AI Agent & CLI Controller for Apple App Store Connect**. Instead of clicking through slow web dashboards, maintaining brittle one-off scripts, or uploading your private `.p8` API keys to third-party SaaS tools, you run modular **Agent Skills** backed by one hardened, read-only-by-default Python client (`core/asc_client.py`) directly on your own machine.

Use it naturally through an AI coding agent (**Antigravity CLI**, **Claude Code**, **Cursor**, **OpenAI Codex**) or invoke every script directly from your terminal.

| Skill | What It Automates | Spec |
| :--- | :--- | :--- |
| `asc-subscription-pricing` | Bulk subscription pricing across 175 territories (`ONE_MONTH`, `THREE_MONTHS`, `ONE_YEAR`), Kosovo `XKS` normalization, row-level `preserveCurrentPrice`, and post-apply audits. | [SKILL.md](.agents/skills/asc-subscription-pricing/SKILL.md) |
| `asc-asset-library` | Asset Library (API 4.5+) audit, live-surface reconciliation, duplicate detection, fail-closed deletion of unplaced drafts, and archiving of historical-only `APPROVED` media. | [SKILL.md](.agents/skills/asc-asset-library/SKILL.md) |
| `asc-aso-metadata` | Multi-language ASO & Store Listing export, Apple character-limit & keyword-hygiene linting, locked-version protection, field-level diff previews, and bulk `PATCH`. | [SKILL.md](.agents/skills/asc-aso-metadata/SKILL.md) |
| `asc-customer-reviews` | Paginated App Store review triage (unanswered, low-rating, territory, date filters) and localized developer responses with 5,970-char & overwrite guards. | [SKILL.md](.agents/skills/asc-customer-reviews/SKILL.md) |
| `asc-analytics-reports` | Automated `.txt.gz` Analytics Reports archiving (preventing Apple's 35-day instance expiry) and Sales & Trends / Subscription TSV exports. | [SKILL.md](.agents/skills/asc-analytics-reports/SKILL.md) |
| `asc-offers-and-retention` | Read-only audit of Introductory Offers, Win-Back Offers, Offer Codes, Subscription Localizations & API 4.6+ Retention Messages, plus declarative Win-Back Offer management. | [SKILL.md](.agents/skills/asc-offers-and-retention/SKILL.md) |

---

## Why `asc-controller`? Architecture & Safety Guarantees

- **100% Local Execution & Zero Telemetry**: Your `.p8` private key never leaves your computer. `core.asc_client.ASCTokenManager` signs short-lived 15-minute `ES256` JWTs (`aud: appstoreconnect-v1`, auto-refreshing at minute 12) strictly in memory and never prints keys or tokens.
- **Hard Fail-Closed Read-Only Lock by Default**: `core.asc_client.ASCClient` defaults to `allow_mutations=False`. Any `POST`, `PATCH`, `PUT`, or `DELETE` call raises `RuntimeError` before touching the network unless you explicitly opt in with `--apply`.
- **Explicit HTTP Audit Counters**: Every command prints exact per-method totals (`GET=N, POST=0, PATCH=0, DELETE=0`) proving read-only compliance.
- **Crash-Safe Idempotent Logs**: Every mutating operation is immediately flushed (`fsync`) to gitignored CSV logs under `data/`, so interrupted runs resume cleanly without duplicate edits.
- **Automated Security & Privacy CI Gate**: `tests/test_repo_security.py` runs in CI across Ubuntu and Windows (Python 3.11–3.13) to enforce `.gitignore` coverage, zero leaked keys/JWTs/local paths, valid `SKILL.md` specs, and `allow_mutations=False` defaults.

### Repository Architecture

```text
asc-controller/
├── .agents/
│   └── skills/
│       ├── asc-subscription-pricing/   # 175-territory bulk subscription pricing
│       ├── asc-asset-library/          # API 4.5+ Asset Library audit, delete & archive
│       ├── asc-aso-metadata/           # Multi-language ASO lint, diff & PATCH
│       ├── asc-customer-reviews/       # Review triage & localized developer replies
│       ├── asc-analytics-reports/      # Analytics .txt.gz archiver & Sales/Trends TSVs
│       └── asc-offers-and-retention/   # Offers, API 4.6+ Retention audit & Win-Back Offers
├── .github/
│   └── workflows/
│       └── ci.yml                      # Cross-OS Python 3.11–3.13 offline test & security CI
├── core/
│   ├── __init__.py
│   └── asc_client.py                   # Shared JWT auth, read-only lock, pagination, binary/pre-signed helpers
├── data/                               # Gitignored local inputs, backups, reports & idempotent logs
├── tests/                              # 100% offline unit tests + automated repo security suite
├── AGENTS.md                           # Universal instructions for AI coding agents
├── CONTRIBUTING.md                     # Guide for contributing new skills
├── LICENSE                             # MIT License
├── SECURITY.md                         # Security model, least-privilege role matrix & key hygiene
├── .env.example                        # Placeholder-only configuration template
├── .gitignore
├── requirements.txt
└── README.md
```

---

## Zero-to-Hero Quick Start

Follow these 4 steps from scratch (takes ~3 minutes, zero mutations to your App Store):

### Step 1: Create an Apple App Store Connect API Key

1. Sign in to App Store Connect and navigate to:
   **App Store Connect → Users and Access → Integrations → App Store Connect API → Team Keys → `+`**.
2. Give the key a clear name (e.g., `asc-controller-local`) and choose the **minimum role** needed for the skills you plan to use (see the Least-Privilege Role Matrix in [SECURITY.md](SECURITY.md) — **App Manager** covers most workflows; **Admin** is only required once to initialize Analytics Reports).
3. Click **Generate**, then immediately click **Download API Key** to save the `.p8` file (e.g., `AuthKey_XXXXXXXXXX.p8`).
   > **Important:** Apple only allows downloading a `.p8` file **once**. Keep it strictly local and never commit it to Git.
4. Copy two values from the same page:
   - **Issuer ID** (shown at the top of the Team Keys table)
   - **Key ID** (the 10-character ID next to your new key)
   - *(Optional)* **Vendor Number** — only needed for Sales & Trends reports; found under **Payments and Financial Reports**.

### Step 2: Clone & Install Python Environment

Requires **Python 3.10+** (CI-verified on Python 3.11, 3.12, and 3.13).

**Windows (PowerShell):**

```powershell
git clone https://github.com/SidretMangan/asc-controller.git
cd asc-controller
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

**macOS / Linux (bash/zsh):**

```bash
git clone https://github.com/SidretMangan/asc-controller.git
cd asc-controller
python3 -m venv .venv
./.venv/bin/python -m pip install --upgrade pip
./.venv/bin/python -m pip install -r requirements.txt
```

### Step 3: Configure `.env` & Place Your `.p8` Key

1. Copy `.env.example` to `.env` and place your downloaded `.p8` file inside the repository root (both `.env` and `*.p8` are strictly excluded by `.gitignore`):

```powershell
# Windows (PowerShell)
Copy-Item .env.example .env
```

```bash
# macOS / Linux
cp .env.example .env
chmod 600 .env AuthKey_XXXXXXXXXX.p8
```

2. Open `.env` in your editor and fill in your local values:

```dotenv
ASC_ISSUER_ID=00000000-0000-0000-0000-000000000000
ASC_KEY_ID=XXXXXXXXXX
ASC_KEY_PATH=./AuthKey_XXXXXXXXXX.p8
ASC_BUNDLE_ID=com.example.myapp
ASC_VENDOR_NUMBER=00000000
START_DATE=YYYY-MM-DD
PRESERVE_CURRENT_PRICE=true
```

### Step 4: Run Your First 100% Read-Only Connection Check

Verify your `.p8` key, JWT signing, and `ASC_BUNDLE_ID` work with a single strictly read-only `GET` (`POST=0, PATCH=0, DELETE=0`):

**Windows (PowerShell):**

```powershell
@'
import os
from dotenv import load_dotenv
from core.asc_client import ASCClient

load_dotenv()
client = ASCClient.from_env()  # allow_mutations=False by default
apps, _ = client.get_all_pages("/v1/apps", params={"filter[bundleId]": os.environ["ASC_BUNDLE_ID"], "limit": 5})
print("Connected:", apps[0]["id"], apps[0]["attributes"]["name"], "|", client.format_request_counts())
'@ | .\.venv\Scripts\python.exe -
```

**macOS / Linux (bash/zsh):**

```bash
./.venv/bin/python - <<'EOF'
import os
from dotenv import load_dotenv
from core.asc_client import ASCClient

load_dotenv()
client = ASCClient.from_env()  # allow_mutations=False by default
apps, _ = client.get_all_pages("/v1/apps", params={"filter[bundleId]": os.environ["ASC_BUNDLE_ID"], "limit": 5})
print("Connected:", apps[0]["id"], apps[0]["attributes"]["name"], "|", client.format_request_counts())
EOF
```

Expected output: `Connected: <APP_ID> <Your App Name> | GET=1, POST=0, PATCH=0, DELETE=0`.

---

## How to Use with an AI Agent (Recommended)

### Antigravity CLI (`agy`)

1. Launch Antigravity CLI (`agy`) inside your `asc-controller` folder.
2. Load all 6 workspace skills under `.agents/skills/`:
   ```text
   /skills reload
   ```
3. Type a plain-English request (see copy-paste prompts below).

### Claude Code, Cursor & OpenAI Codex

Open the `asc-controller` workspace in your agent of choice. Root [AGENTS.md](AGENTS.md) is read automatically and instructs the agent on the repository architecture, all 6 skills, and the mandatory safety rules.

### Built-In 4-Stage Safety Protocol (Why You Can Trust Your Agent)

Every mutating skill enforces four gated stages so an AI agent will **never** blindly modify your live App Store:

1. **Stage 1 — Strictly Read-Only Audit & Backup (`POST=0, PATCH=0, DELETE=0`)**: Exports current Apple state and saves a raw JSON backup into gitignored `data/`.
2. **Stage 2 — Offline Validation & Dry-Run Preview**: Validates limits, rules, and diffs locally and shows you the exact planned changes—still zero mutations.
3. **Stage 3 — Small Pilot (`--only`) + Manual App Store Connect UI Verification**: Only after you explicitly approve, applies to 1–2 items (territories, assets, locales, reviews, or offers) and stops so you can inspect the result in App Store Connect UI.
4. **Stage 4 — Full Idempotent Apply + Read-Only Post-Audit**: Applies the remaining items (skipping completed pilot items automatically) and runs a final read-only audit to confirm integrity.

### Copy-Paste Beginner Prompts (One Per Skill)

- **`asc-subscription-pricing`**: *"Normalize `data/pricing/prices.csv` and run a strictly read-only dry-run subscription pricing check across all 175 territories. Do not apply anything yet."*
- **`asc-asset-library`**: *"Run a read-only Asset Library audit with `--cross-check-surfaces` so I can see which images and videos are truly live versus unplaced or historical-only."*
- **`asc-aso-metadata`**: *"Export our current App Store listing localizations (read-only) and lint `data/aso_metadata/aso_metadata.csv` for character limits and duplicate keywords."*
- **`asc-customer-reviews`**: *"Fetch all unanswered 1-to-3 star App Store reviews since `2026-01-01` (read-only) and summarize the top issues by territory."*
- **`asc-analytics-reports`**: *"List our App Store Connect Analytics Report requests and download any new daily `APP_STORE_ENGAGEMENT` and `APP_STORE_COMMERCE` segments locally."*
- **`asc-offers-and-retention`**: *"Run a read-only audit of our subscription groups, Introductory Offers, Win-Back Offers, Offer Codes, and API 4.6+ Retention Messages."*

---

## How to Use Without an AI Agent (Direct CLI Reference)

> All commands below work identically on **Windows** (`.\.venv\Scripts\python.exe ...`) and **macOS / Linux** (`./.venv/bin/python ...`), whether invoked from the repository root or from each skill's `scripts/` folder. Mutating scripts default to read-only dry-run unless `--apply` is explicitly passed (`update_asc_prices.py` also accepts `--dry-run`).

### 1. `asc-subscription-pricing` — Bulk 175-Territory Subscription Pricing

Spec: [.agents/skills/asc-subscription-pricing/SKILL.md](.agents/skills/asc-subscription-pricing/SKILL.md)

```powershell
# Stage 1: Normalize CSV (ISO-2 -> Apple ISO-3 + Kosovo XKS)
.\.venv\Scripts\python.exe .agents/skills/asc-subscription-pricing/scripts/normalize_csv.py

# Stage 2: Strictly read-only dry-run + 175-territory baseline backup
.\.venv\Scripts\python.exe .agents/skills/asc-subscription-pricing/scripts/update_asc_prices.py --dry-run

# Stage 3: 2-territory pilot (one increase + one decrease) + manual UI check
.\.venv\Scripts\python.exe .agents/skills/asc-subscription-pricing/scripts/update_asc_prices.py --apply --only USA,TUR

# Stage 4: Full idempotent apply + 175-territory read-only post-apply audit
.\.venv\Scripts\python.exe .agents/skills/asc-subscription-pricing/scripts/update_asc_prices.py --apply
.\.venv\Scripts\python.exe .agents/skills/asc-subscription-pricing/scripts/audit_post_apply.py
```

- **Apple quirks handled**: `START_DATE` must be at least **UTC + 2 days**; Kosovo maps to Apple's custom code `XKS`; row-level `preserveCurrentPrice` sets `true` only on price increases (when enabled) and `false` on decreases.

### 2. `asc-asset-library` — Asset Library Audit, Deduplication, Delete & Archive (API 4.5+)

Spec: [.agents/skills/asc-asset-library/SKILL.md](.agents/skills/asc-asset-library/SKILL.md)

```powershell
# Stage 1: Read-only audit + exact live-surface reconciliation
.\.venv\Scripts\python.exe .agents/skills/asc-asset-library/scripts/audit_asset_library.py --cross-check-surfaces --workers 6

# Stage 2: Delete unplaced drafts (read-only dry-run by default, then 2-asset pilot, then full)
.\.venv\Scripts\python.exe .agents/skills/asc-asset-library/scripts/cleanup_asset_library.py
.\.venv\Scripts\python.exe .agents/skills/asc-asset-library/scripts/cleanup_asset_library.py --apply --only <IMAGE_ID>,<VIDEO_ID>
.\.venv\Scripts\python.exe .agents/skills/asc-asset-library/scripts/cleanup_asset_library.py --apply

# Stage 3: Archive historical-only APPROVED assets (dry-run by default, then --apply)
.\.venv\Scripts\python.exe .agents/skills/asc-asset-library/scripts/archive_asset_library.py
.\.venv\Scripts\python.exe .agents/skills/asc-asset-library/scripts/archive_asset_library.py --apply --scope historical-only
```

- **Verified Apple quirks**:
  - Unplaced `PREPARE_FOR_SUBMISSION` assets ever submitted for App Review return `409 STATE_ERROR.ASSET_PREVIOUSLY_SUBMITTED_FOR_REVIEW` on `DELETE` (logged as terminal `UNDELETABLE_PREVIOUSLY_SUBMITTED`).
  - Only `APPROVED` assets accept `PATCH {"attributes": {"archived": true}}`; `PREPARE_FOR_SUBMISSION` returns `409 STATE_ERROR.INVALID_ASSET_STATE`. Archiving preserves historical version placements cleanly.

### 3. `asc-aso-metadata` — Multi-Language ASO & Store Listing Updater

Spec: [.agents/skills/asc-aso-metadata/SKILL.md](.agents/skills/asc-aso-metadata/SKILL.md)

```powershell
# Stage 1: Read-only export & JSON/CSV backup
.\.venv\Scripts\python.exe .agents/skills/asc-aso-metadata/scripts/export_aso_metadata.py

# Stage 2: Offline lint + field-level diff preview (dry-run by default, PATCH=0)
.\.venv\Scripts\python.exe .agents/skills/asc-aso-metadata/scripts/update_aso_metadata.py --csv data/aso_metadata/aso_metadata.csv --mode promo-only

# Stage 3: 2-locale pilot + manual UI verification
.\.venv\Scripts\python.exe .agents/skills/asc-aso-metadata/scripts/update_aso_metadata.py --csv data/aso_metadata/aso_metadata.csv --mode promo-only --only en-US,tr --apply

# Stage 4: Full idempotent apply + read-only post-apply export
.\.venv\Scripts\python.exe .agents/skills/asc-aso-metadata/scripts/update_aso_metadata.py --csv data/aso_metadata/aso_metadata.csv --mode promo-only --apply
.\.venv\Scripts\python.exe .agents/skills/asc-aso-metadata/scripts/export_aso_metadata.py --output-dir data/aso_metadata/post_apply_audit
```

- **Apple quirks handled**: `promotionalText` (`<= 170` chars) updates **live without App Review** on `READY_FOR_SALE`. All other fields (`name<=30`, `subtitle<=30`, `keywords<=100`, `description<=4000`, `whatsNew<=4000`, URLs) are strictly refused on locked versions and require an editable draft (`--mode draft-version` or `--mode all`).

### 4. `asc-customer-reviews` — Customer Reviews Triage & Developer Responses

Spec: [.agents/skills/asc-customer-reviews/SKILL.md](.agents/skills/asc-customer-reviews/SKILL.md)

```powershell
# Stage 1: Read-only fetch & triage (unanswered 1-to-3 star reviews since a date)
.\.venv\Scripts\python.exe .agents/skills/asc-customer-reviews/scripts/fetch_reviews.py --unanswered-only --max-rating 3 --since 2026-01-01

# Stage 2: Read-only dry-run (default, POST=0) + 1-review pilot apply
.\.venv\Scripts\python.exe .agents/skills/asc-customer-reviews/scripts/respond_reviews.py --csv data/customer_reviews/responses_draft.csv
.\.venv\Scripts\python.exe .agents/skills/asc-customer-reviews/scripts/respond_reviews.py --csv data/customer_reviews/responses_draft.csv --only <REVIEW_ID> --apply

# Stage 3: Full idempotent apply + read-only audit
.\.venv\Scripts\python.exe .agents/skills/asc-customer-reviews/scripts/respond_reviews.py --csv data/customer_reviews/responses_draft.csv --apply
.\.venv\Scripts\python.exe .agents/skills/asc-customer-reviews/scripts/fetch_reviews.py --unanswered-only
```

- **Apple quirks handled**: Enforces `5,970`-char limit; fail-closed live pre-check refuses overwriting existing responses (`PUBLISHED` / `PENDING_PUBLISH`) unless `--overwrite` is explicitly passed. Supports `--delete-existing --apply` for response removal.

### 5. `asc-analytics-reports` — Analytics Reports Archiver & Sales/Trends Exporter

Spec: [.agents/skills/asc-analytics-reports/SKILL.md](.agents/skills/asc-analytics-reports/SKILL.md)

```powershell
# List existing Analytics Report requests (read-only)
.\.venv\Scripts\python.exe .agents/skills/asc-analytics-reports/scripts/manage_analytics_reports.py --list-requests

# One-time Admin initialization (dry-run by default, then --apply)
.\.venv\Scripts\python.exe .agents/skills/asc-analytics-reports/scripts/manage_analytics_reports.py --create-request ONGOING
.\.venv\Scripts\python.exe .agents/skills/asc-analytics-reports/scripts/manage_analytics_reports.py --create-request ONGOING --apply

# Poll instances & archive decompressed .tsv segments (strictly read-only)
.\.venv\Scripts\python.exe .agents/skills/asc-analytics-reports/scripts/manage_analytics_reports.py --download --category APP_STORE_ENGAGEMENT,APP_STORE_COMMERCE --granularity DAILY

# Download Sales & Trends / Subscription TSV reports (strictly read-only)
.\.venv\Scripts\python.exe .agents/skills/asc-analytics-reports/scripts/download_sales_reports.py --report-type SALES --frequency DAILY --date 2026-03-01
.\.venv\Scripts\python.exe .agents/skills/asc-analytics-reports/scripts/download_sales_reports.py --report-type SUBSCRIPTION_EVENT --frequency DAILY --date-range 2026-03-01 2026-03-07
```

- **Apple quirks handled**: Strips `Authorization` Bearer header on pre-signed CDN segment URLs; enforces gzip-bomb and path-traversal guards; protects against Apple's **35-day instance expiration**; notes 24–48h initial report generation delay; treats Sales API `HTTP 404` (zero-activity date) cleanly as `NO_DATA_404`.

### 6. `asc-offers-and-retention` — Offers Audit, API 4.6+ Retention & Win-Back Offers

Spec: [.agents/skills/asc-offers-and-retention/SKILL.md](.agents/skills/asc-offers-and-retention/SKILL.md)

```powershell
# Stage 1: Strictly read-only audit of all subscription offers & API 4.6+ retention messages
.\.venv\Scripts\python.exe .agents/skills/asc-offers-and-retention/scripts/audit_offers_and_retention.py

# Stage 2: Declarative Win-Back plan validation & preview (dry-run by default, POST=0, PATCH=0)
.\.venv\Scripts\python.exe .agents/skills/asc-offers-and-retention/scripts/manage_winback_offers.py --plan data/offers_and_retention/winback_plan.json

# Stage 3: Single-offer pilot + manual UI verification
.\.venv\Scripts\python.exe .agents/skills/asc-offers-and-retention/scripts/manage_winback_offers.py --plan data/offers_and_retention/winback_plan.json --only <REFERENCE_NAME> --apply

# Stage 4: Full idempotent apply + post-apply read-only audit
.\.venv\Scripts\python.exe .agents/skills/asc-offers-and-retention/scripts/manage_winback_offers.py --plan data/offers_and_retention/winback_plan.json --apply
.\.venv\Scripts\python.exe .agents/skills/asc-offers-and-retention/scripts/audit_offers_and_retention.py --output-dir data/offers_and_retention/post_apply_audit
```

- **Apple quirks handled**: Gracefully degrades on HTTP `403`/`404` when API 4.6+ Retention Messaging isn't enabled on older keys/accounts; strictly rejects modifying immutable Win-Back fields (`territories`, `offer_mode`, `duration`) on `update` plans.

---

## Open-Source Roadmap (v1.1+)

| Planned Skill | Planned Scope |
| :--- | :--- |
| `asc-custom-product-pages` | Audit, localize, clone, and manage Custom Product Pages (CPPs) and deep-link campaigns. |
| `asc-in-app-events` | Validate, schedule, localize, and audit App Store In-App Events and event media cards. |
| `asc-testflight-and-webhooks` | Manage TestFlight beta groups, build notes, external testers, and App Store Connect Webhooks. |
| `asc-release-preflight` | Read-only pre-submission checklist verifying builds, pricing, metadata limits, screenshots, and compliance before hitting Submit for Review. |

---

## Documentation & Governance

- [AGENTS.md](AGENTS.md) — Universal safety rules & skill routing table for AI coding agents
- [SECURITY.md](SECURITY.md) — Local-first security architecture, least-privilege API role matrix & key hygiene
- [CONTRIBUTING.md](CONTRIBUTING.md) — Step-by-step guide to adding new skills and passing CI
- [LICENSE](LICENSE) — MIT License

---

## Troubleshooting & FAQ

- **`HTTP 401 NOT_AUTHORIZED` / JWT rejected**: Confirm your system clock is NTP-synced (Apple rejects JWTs with clock skew), `ASC_ISSUER_ID` matches your team Issuer ID, `ASC_KEY_ID` matches your `.p8` file, and the key has not been revoked.
- **`HTTP 403 FORBIDDEN`**: Your API key lacks the required role for that endpoint (e.g., `POST /v1/analyticsReportRequests` requires **Admin**; Sales reports require **Finance**/**Sales**/**Admin**). See the Least-Privilege Role Matrix in [SECURITY.md](SECURITY.md).
- **`HTTP 409 CONFLICT` during subscription pricing or metadata edits**: Check for an existing scheduled price change on that territory (`has_scheduled_conflict`) or verify the target version is in an editable state (`PREPARE_FOR_SUBMISSION`, etc.).
- **`HTTP 409` on Asset Library cleanup/archive**: Assets previously submitted for App Review cannot be deleted via API (`ASSET_PREVIOUSLY_SUBMITTED_FOR_REVIEW`), and only `APPROVED` assets can be archived (`PREPARE_FOR_SUBMISSION` returns `INVALID_ASSET_STATE`).
- **Empty Analytics Reports after `--create-request`**: Apple requires **24–48 hours** to populate initial instances for new `ONGOING` or `ONE_TIME_SNAPSHOT` requests. Schedule `--download` regularly so segments are archived locally before Apple's **35-day** retention expiry.
- **Run the complete offline test & repository security suite**:
  ```powershell
  # Windows (PowerShell)
  .\.venv\Scripts\python.exe -m unittest discover -s tests -v
  ```
  ```bash
  # macOS / Linux
  ./.venv/bin/python -m unittest discover -s tests -v
  ```
