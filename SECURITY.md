# Security Policy & Architecture

`asc-controller` is engineered with a **local-first, fail-closed security model** so developers and AI coding agents can safely automate App Store Connect operations without uploading private API keys to third-party SaaS platforms.

---

## 1. Security Model

- **100% Local Execution & Zero Telemetry**: All scripts run strictly on your local machine and talk directly to Apple's official App Store Connect API (`https://api.appstoreconnect.apple.com`) and Apple's HTTPS pre-signed CDN segment URLs. No credentials, analytics, or app data are ever sent to any third-party service.
- **In-Memory Short-Lived ES256 JWTs**: `core.asc_client.ASCTokenManager` loads your `.p8` key directly into memory, signs ES256 JWTs (`aud: appstoreconnect-v1`) with a **15-minute TTL** (auto-refreshing at minute 12), and never prints or logs key bytes or JWT strings.
- **Fail-Closed Read-Only Lock by Default**: `core.asc_client.ASCClient` defaults to `allow_mutations=False`. Any `POST`, `PATCH`, `PUT`, or `DELETE` call raises `RuntimeError` before touching the network unless an operator explicitly opts in (`--apply`).
- **Pre-Signed Download Auth Isolation**: `ASCClient.download_presigned()` enforces `https://` and completely omits the `Authorization` header so App Store Connect JWTs are never transmitted to CDN/object-storage URLs.
- **Decompression & Filesystem Guards**: Analytics and Sales report exporters enforce bounded streaming gzip decompression (gzip-bomb guard) and strict path-component sanitization + directory containment checks.
- **Automated Repository Security Tests**: `tests/test_repo_security.py` runs in CI on every push and pull request to verify `.gitignore` coverage, absence of private keys/JWTs/local paths/non-placeholder IDs, valid `SKILL.md` specifications, and default `allow_mutations=False` invariants.

---

## 2. App Store Connect Least-Privilege Role Matrix

Always generate an API key with the **minimum Apple role** required for the skills you plan to run (*App Store Connect → Users and Access → Integrations → App Store Connect API*):

| Skill | Minimum Role (Read-Only) | Minimum Role (Mutating `--apply`) | Notes |
| :--- | :--- | :--- | :--- |
| `asc-subscription-pricing` | App Manager | App Manager *(or Admin)* | Manages subscription price schedules across 175 territories. |
| `asc-asset-library` | App Manager | App Manager *(or Admin)* | Audits placements, deletes unplaced drafts, archives historical assets. |
| `asc-aso-metadata` | App Manager *(or Marketing)* | App Manager *(or Admin)* | `promotionalText` updates live without App Review; other fields require an editable version. |
| `asc-customer-reviews` | Customer Support *(or App Manager)* | Customer Support *(or App Manager / Admin)* | Reads reviews and publishes/deletes developer responses. |
| `asc-analytics-reports` | Finance / Sales *(Sales API)*; App Manager *(Analytics download)* | **Admin** *(one-time `--create-request` only)* | Ongoing segment downloads and Sales & Trends exports are 100% read-only. |
| `asc-offers-and-retention` | App Manager / Marketing | App Manager / Marketing *(or Admin)* | Audits offers & API 4.6+ Retention Messages; creates/updates Win-Back Offers. |

---

## 3. API Key Hygiene & Rotation Checklist

1. **Keep `.env` and `*.p8` strictly local**: Never copy `.p8` keys into tracked directories, shared cloud chat logs, or CI logs. `.gitignore` excludes `.env`, `.env.*` (except `.env.example`), `*.p8`, `*.pem`, `*.key`, `*.p12`, `*.cer`, `*.mobileprovision`, and `data/`.
2. **Use short-lived, task-scoped keys for bulk rollouts**: For one-off bulk operations (such as a 175-territory pricing migration or Asset Library cleanup), create a dedicated App Store Connect API key, execute the operation, verify in App Store Connect UI, and **revoke the key** immediately afterward.
3. **Restrict local file permissions**:
   - **macOS / Linux**: `chmod 600 AuthKey_XXXXXXXXXX.p8 .env`
   - **Windows**: Keep `.p8` and `.env` inside a user-private directory with NTFS permissions restricted to your account.
4. **If a `.p8` key or `.env` is ever accidentally exposed**:
   1. **Immediately revoke** the exposed Key ID in *App Store Connect → Users and Access → Integrations → App Store Connect API*.
   2. **Generate a replacement key** and update your local `.env` and `ASC_KEY_PATH`.
   3. **Scrub Git history** (if committed to a repository) using `git filter-repo` or BFG Repo-Cleaner, force-push cleaned branches, and treat the old key as permanently compromised.

---

## 4. Reporting a Vulnerability

If you discover a security vulnerability in `asc-controller` (such as a read-only lock bypass, credential leak, or path-traversal bug):

1. **Do NOT open a public GitHub issue** containing exploit details or credentials.
2. Report the issue privately via **GitHub Security Advisories** (*Repository → Security → Advisories → Report a vulnerability*) or contact the repository maintainers directly.
3. Include clear reproduction steps, affected file paths, and proposed remediation if available. We aim to acknowledge reports within 72 hours and coordinate a timely fix before public disclosure.
