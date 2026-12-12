# AI Agent Instructions (`AGENTS.md`)

This file defines mandatory operating rules for any AI coding agent (Antigravity CLI, Claude Code, OpenAI Codex, Cursor, etc.) working inside **`asc-controller`**. For full setup details see [README.md](README.md), for Apple role minimums see [SECURITY.md](SECURITY.md), and for adding new skills see [CONTRIBUTING.md](CONTRIBUTING.md).

---

## 1. Repository Architecture

- `core/asc_client.py`: Single shared App Store Connect API client (`ES256` JWT auth, default read-only lock `allow_mutations=False`, HTTP method audit counters, pagination, retry/backoff, binary/gzip & unauthenticated pre-signed downloads).
- `.agents/skills/<skill-name>/`: Self-contained Agent Skills (`SKILL.md`, `references/`, `scripts/`). Always read a skill's `SKILL.md` before invoking its scripts.
- `data/`: Gitignored local runtime inputs, raw JSON backups, CSV reports, and idempotent mutation logs.
- `tests/`: 100% offline `unittest` suite including `tests/test_repo_security.py` (zero live API calls).

---

## 2. Non-Negotiable Safety Rules

1. **Read-Only First**: Always start every operational workflow with strictly read-only discovery, export, audit, or dry-run (`POST=0, PATCH=0, DELETE=0`). Report exact HTTP method counters to the user. *(Note: `update_asc_prices.py` accepts `--dry-run`; all other mutating scripts default to read-only dry-run automatically when `--apply` is omitted.)*
2. **Explicit Human Confirmation Before Any Mutation**: NEVER pass `--apply`, `--overwrite`, or `--delete-existing` without explicit user approval after the user reviews the read-only audit / dry-run report.
3. **Small Pilot Before Bulk Apply**: Before any bulk mutation, run a small `--only` pilot (1–2 territories, assets, locales, reviews, or offers) and STOP for manual verification in the App Store Connect web UI.
4. **Zero Secret Access or Exposure**:
   - NEVER modify, delete, or commit `.env`, `*.p8`, or private files under `data/`.
   - NEVER print `.p8` key contents, raw JWT tokens, Issuer IDs, or private credentials to stdout, logs, or tracked files.
5. **Open-Source Privacy Hygiene**: Keep all tracked files strictly in **English** with generic placeholders only (`1234567890`, `com.example.myapp`, `00000000`, `AuthKey_XXXXXXXXXX.p8`). Never embed real App IDs, Bundle IDs, app names, Key IDs, or local filesystem paths.
6. **Mandatory Offline Test Verification**: After any code or documentation edit, run the full offline test suite (which includes `tests/test_repo_security.py`) and confirm zero failures:
   - Windows: `.\.venv\Scripts\python.exe -m unittest discover -s tests -v`
   - macOS / Linux: `./.venv/bin/python -m unittest discover -s tests -v`

---

## 3. Installed Skills Quick Index

Always read a skill's `SKILL.md` for full flags, gates, and Apple API rules before running its scripts.

| Skill | Spec | Read-Only Entry Script | Gated Mutating Script (`--apply`) |
| :--- | :--- | :--- | :--- |
| `asc-subscription-pricing` | [SKILL.md](.agents/skills/asc-subscription-pricing/SKILL.md) | `normalize_csv.py`, `update_asc_prices.py --dry-run`, `audit_post_apply.py` | `update_asc_prices.py --apply` |
| `asc-asset-library` | [SKILL.md](.agents/skills/asc-asset-library/SKILL.md) | `audit_asset_library.py --cross-check-surfaces`, `cleanup_asset_library.py`, `archive_asset_library.py` | `cleanup_asset_library.py --apply`, `archive_asset_library.py --apply` |
| `asc-aso-metadata` | [SKILL.md](.agents/skills/asc-aso-metadata/SKILL.md) | `export_aso_metadata.py`, `update_aso_metadata.py` (dry-run by default) | `update_aso_metadata.py --apply` |
| `asc-customer-reviews` | [SKILL.md](.agents/skills/asc-customer-reviews/SKILL.md) | `fetch_reviews.py`, `respond_reviews.py` (dry-run by default) | `respond_reviews.py --apply` |
| `asc-analytics-reports` | [SKILL.md](.agents/skills/asc-analytics-reports/SKILL.md) | `manage_analytics_reports.py --list-requests / --download`, `download_sales_reports.py` | `manage_analytics_reports.py --create-request <TYPE> --apply` |
| `asc-offers-and-retention` | [SKILL.md](.agents/skills/asc-offers-and-retention/SKILL.md) | `audit_offers_and_retention.py`, `manage_winback_offers.py` (dry-run by default) | `manage_winback_offers.py --apply` |
