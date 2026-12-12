# App Store Connect ASO Metadata Rules & Reference (`asc-aso-metadata`)

This reference documents the official App Store Connect API endpoints, character limits, App Review state-locking rules, CSV schemas, and keyword hygiene rules enforced by the `asc-aso-metadata` skill.

---

## 1. Official Apple App Store Connect API Endpoints

### App Info Localizations (`name`, `subtitle`)

| Operation | Endpoint | Notes |
| :--- | :--- | :--- |
| List App Infos | `GET /v1/apps/{id}/appInfos?limit=50` | Returns live (`READY_FOR_SALE` / `READY_FOR_DISTRIBUTION`) and editable (`PREPARE_FOR_SUBMISSION`, etc.) `appInfos`. |
| List App Info Localizations | `GET /v1/appInfos/{id}/appInfoLocalizations?limit=200` | Paginated per-locale `name` and `subtitle`. |
| Update App Info Localization | `PATCH /v1/appInfoLocalizations/{id}` | Only permitted on an **editable** `appInfo`. Requires `data.type == "appInfoLocalizations"`. |

### App Store Version Localizations (`keywords`, `promotionalText`, `description`, `whatsNew`, URLs)

| Operation | Endpoint | Notes |
| :--- | :--- | :--- |
| List App Store Versions | `GET /v1/apps/{id}/appStoreVersions?filter[platform]=IOS&limit=50` | Supports platforms `IOS`, `MAC_OS`, `TV_OS`, `VISION_OS`. |
| List Version Localizations | `GET /v1/appStoreVersions/{id}/appStoreVersionLocalizations?limit=200` | Paginated per-locale store listing text fields. |
| Update Version Localization | `PATCH /v1/appStoreVersionLocalizations/{id}` | Requires `data.type == "appStoreVersionLocalizations"`. |

### PATCH Payload Format

Only modified attributes are included in `data.attributes`:

```json
{
  "data": {
    "type": "appStoreVersionLocalizations",
    "id": "<localization_id>",
    "attributes": {
      "promotionalText": "New seasonal offer available now."
    }
  }
}
```

---

## 2. Apple App Review & State-Locking Rules

| Field | Resource | Max Length | Live Without App Review? | Editable Version Required? |
| :--- | :--- | :---: | :---: | :---: |
| `name` | `appInfoLocalizations` | 30 chars | No | Yes |
| `subtitle` | `appInfoLocalizations` | 30 chars | No | Yes |
| `keywords` | `appStoreVersionLocalizations` | 100 chars | No | Yes |
| `promotionalText` | `appStoreVersionLocalizations` | 170 chars | **Yes** | No (updates live immediately) |
| `description` | `appStoreVersionLocalizations` | 4,000 chars | No | Yes |
| `whatsNew` | `appStoreVersionLocalizations` | 4,000 chars | No | Yes |
| `supportUrl` | `appStoreVersionLocalizations` | Valid URL | Refused on locked versions | Yes (fail-closed) |
| `marketingUrl` | `appStoreVersionLocalizations` | Valid URL | Refused on locked versions | Yes (fail-closed) |

### Editable vs. Locked States

- **Editable States** (full metadata edits permitted):
  - `PREPARE_FOR_SUBMISSION`
  - `DEVELOPER_REJECTED`
  - `REJECTED`
  - `METADATA_REJECTED`
  - `INVALID_BINARY`
- **Live / Locked States**:
  - `READY_FOR_SALE`, `READY_FOR_DISTRIBUTION` — **ONLY `promotionalText`** may be patched. All other fields are strictly refused (`SKIPPED_LOCKED_VERSION`).
  - `WAITING_FOR_REVIEW`, `IN_REVIEW`, `PENDING_DEVELOPER_RELEASE`, `REPLACED_WITH_NEW_VERSION`, etc. — locked; non-editable fields are never modified.

---

## 3. CSV Schema & Blank-Cell Protection

Both `aso_metadata_snapshot.csv` (output of `export_aso_metadata.py`) and the input CSV for `update_aso_metadata.py` use the exact 9-column schema:

```text
locale,name,subtitle,keywords,promotional_text,description,whats_new,support_url,marketing_url
```

### Column-to-API Mapping

| CSV Column | Apple Resource | Apple Attribute | Hard Validation Rule |
| :--- | :--- | :--- | :--- |
| `locale` | Both | `locale` | Required, non-empty (e.g., `en-US`, `tr`, `de-DE`, `ja`). |
| `name` | `appInfoLocalizations` | `name` | `len <= 30` |
| `subtitle` | `appInfoLocalizations` | `subtitle` | `len <= 30` |
| `keywords` | `appStoreVersionLocalizations` | `keywords` | `len <= 100` |
| `promotional_text` | `appStoreVersionLocalizations` | `promotionalText` | `len <= 170` |
| `description` | `appStoreVersionLocalizations` | `description` | `len <= 4000` |
| `whats_new` | `appStoreVersionLocalizations` | `whatsNew` | `len <= 4000` |
| `support_url` | `appStoreVersionLocalizations` | `supportUrl` | If non-empty, must start with `http://` or `https://`. |
| `marketing_url` | `appStoreVersionLocalizations` | `marketingUrl` | If non-empty, must start with `http://` or `https://`. |

### Blank-Cell Protection

By default, an empty CSV cell (`""`) does **not** clear a non-empty remote Apple field. This protects against accidentally wiping `description`, `name`, or `keywords` when working from sparse CSVs. Pass `--allow-clear` only if you intentionally want empty cells to clear remote values. Line endings are normalized (`\r\n` -> `\n`) before diffing.

---

## 4. Offline Lint & Keyword Hygiene Rules

`validate_metadata_row()` runs across every targeted CSV row **before** any network mutation:

1. **Hard Errors (Abort Before Any `PATCH`, Exit Code 1)**:
   - Missing or blank `locale`.
   - Any text field exceeding Apple's hard character limit (`30` / `30` / `100` / `170` / `4000` / `4000`).
   - Non-empty `support_url` or `marketing_url` missing an `http://` or `https://` scheme.
2. **Non-Blocking Keyword Hygiene Warnings (Printed in Lint Output)**:
   - **Spaces around commas** in `keywords` (e.g., `"learn, language, study"` wastes characters; use `"learn,language,study"`).
   - **Words duplicated from `name` or `subtitle`**: Apple Search automatically indexes tokens from `name` and `subtitle`; repeating those words in `keywords` wastes the 100-character budget.
   - **Duplicate words repeated inside `keywords`**: flagged for removal to reclaim character budget.

---

## 5. Execution Modes (`--mode`)

| Mode | Allowed Targets | Behavior When Only a Locked Live Version Exists |
| :--- | :--- | :--- |
| `promo-only` *(default)* | `promotionalText` only (live version preferred; falls back to editable draft if no live version exists). | Patches `promotionalText` safely without App Review. Ignores all other columns. |
| `draft-version` | Editable `appInfo` (`name`, `subtitle`) and editable `appStoreVersion` (`keywords`, `promotionalText`, `description`, `whatsNew`, `supportUrl`, `marketingUrl`). | Strictly refuses all edits with `SKIPPED_LOCKED_VERSION` (`PATCH=0`). |
| `all` | Live `promotionalText` + editable `appInfo` + editable `appStoreVersion`. | Patches `promotionalText` on live version if changed; strictly refuses any non-`promotionalText` changes with `SKIPPED_LOCKED_VERSION`. |

---

## 6. Idempotent Update Log (`data/aso_metadata/aso_update_log.csv`)

Each applied update is immediately `fsync`-appended with columns:

```text
timestamp_utc,locale,target_type,resource_id,version_state,fields_changed,http_status,result,detail
```

- Entries with `result == "UPDATED"` for `(locale, target_type, resource_id)` are skipped automatically as `SKIPPED_IDEMPOTENT` on resumed runs.
- Unchanged locales are automatically skipped as `SKIPPED_UNCHANGED`.
- Locales present in CSV but absent from Apple's remote version/appInfo are logged as `SKIPPED_MISSING_LOCALE` (fail-closed; no silent locale creation).
