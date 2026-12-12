#!/usr/bin/env python3
"""App Store Connect ASO metadata linter, diff previewer, and bulk updater.

Defaults to strictly read-only --dry-run (ASCClient(allow_mutations=False)).
Requires explicit --apply to send PATCH requests. Enforces Apple character limits,
keyword hygiene warnings, live vs. draft version state locks, field-level diffs,
and crash-safe idempotent logging to data/aso_metadata/aso_update_log.csv.
"""

from __future__ import annotations

import argparse
import csv
import os
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any


def _resolve_repo_root() -> Path:
    script_dir = Path(__file__).resolve().parent
    for candidate in (script_dir, *script_dir.parents):
        if (candidate / "core" / "asc_client.py").is_file():
            return candidate
    return script_dir.parents[3]


SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = _resolve_repo_root()
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from core.asc_client import (  # noqa: E402
    ASCClient,
    REPO_ROOT as CORE_REPO_ROOT,
    extract_apple_error,
)
from export_aso_metadata import (  # noqa: E402
    DEFAULT_OUTPUT_DIR,
    EDITABLE_APP_INFO_STATES,
    EDITABLE_VERSION_STATES,
    SUPPORTED_PLATFORMS,
    _state_of,
    index_localizations_by_locale,
    resolve_app_id,
    select_app_infos,
    select_versions,
    utc_now_iso,
)

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

DEFAULT_CSV_PATH = DEFAULT_OUTPUT_DIR / "aso_metadata.csv"
DEFAULT_LOG_CSV = DEFAULT_OUTPUT_DIR / "aso_update_log.csv"

MODES: tuple[str, ...] = ("promo-only", "draft-version", "all")

FIELD_LIMITS: dict[str, int] = {
    "name": 30,
    "subtitle": 30,
    "keywords": 100,
    "promotional_text": 170,
    "description": 4000,
    "whats_new": 4000,
}

APP_INFO_CSV_TO_API: dict[str, str] = {
    "name": "name",
    "subtitle": "subtitle",
}

VERSION_LOC_CSV_TO_API: dict[str, str] = {
    "keywords": "keywords",
    "promotional_text": "promotionalText",
    "description": "description",
    "whats_new": "whatsNew",
    "support_url": "supportUrl",
    "marketing_url": "marketingUrl",
}

PROMO_ONLY_CSV_TO_API: dict[str, str] = {
    "promotional_text": "promotionalText",
}

LOCKED_VERSION_NON_PROMO_CSV_TO_API: dict[str, str] = {
    k: v for k, v in VERSION_LOC_CSV_TO_API.items() if k != "promotional_text"
}

UPDATE_LOG_HEADERS: tuple[str, ...] = (
    "timestamp_utc",
    "locale",
    "target_type",
    "resource_id",
    "version_state",
    "fields_changed",
    "http_status",
    "result",
    "detail",
)

WORD_TOKEN_RE = re.compile(r"[^\W_]+", flags=re.UNICODE)
COMMA_SPACE_RE = re.compile(r",\s+|\s+,")


@dataclass(frozen=True)
class PlannedPatch:
    """Single planned PATCH operation or skipped/refused record for a locale resource."""

    locale: str
    target_type: str  # "appInfoLocalizations" | "appStoreVersionLocalizations"
    resource_id: str
    version_state: str
    changed_attributes: dict[str, Any]
    status: str  # "PATCH" | "SKIPPED_UNCHANGED" | "SKIPPED_LOCKED_VERSION" | "SKIPPED_MISSING_LOCALE"
    detail: str = ""


def _normalize_text(val: Any) -> str:
    if val is None:
        return ""
    return str(val).replace("\r\n", "\n").replace("\r", "\n")


def _extract_word_tokens(text: str) -> list[str]:
    return [tok.casefold() for tok in WORD_TOKEN_RE.findall(text)]


def validate_metadata_row(row: dict[str, Any]) -> tuple[list[str], list[str]]:
    """Validate a single ASO metadata CSV row against Apple character limits and keyword hygiene.

    Returns `(errors, warnings)`:
    - `errors` are hard violations that must abort before any PATCH is sent.
    - `warnings` are non-blocking keyword hygiene advisories.
    """
    errors: list[str] = []
    warnings: list[str] = []

    locale = _normalize_text(row.get("locale")).strip()
    if not locale:
        errors.append("Missing required 'locale' value.")

    for field, limit in FIELD_LIMITS.items():
        if field not in row or row[field] is None:
            continue
        val = _normalize_text(row[field])
        if len(val) > limit:
            errors.append(f"{field} exceeds Apple limit ({len(val)}/{limit} chars).")

    for url_field in ("support_url", "marketing_url"):
        if url_field not in row or row[url_field] is None:
            continue
        url_val = _normalize_text(row[url_field]).strip()
        if url_val and not (url_val.startswith("http://") or url_val.startswith("https://")):
            errors.append(f"{url_field} must start with 'http://' or 'https://' (got {url_val!r}).")

    keywords = _normalize_text(row.get("keywords"))
    if keywords.strip():
        if COMMA_SPACE_RE.search(keywords):
            warnings.append(
                "keywords contain spaces around commas; remove spaces after commas to save character budget."
            )

        name_subtitle_tokens = set(_extract_word_tokens(_normalize_text(row.get("name")))) | set(
            _extract_word_tokens(_normalize_text(row.get("subtitle")))
        )
        kw_tokens = _extract_word_tokens(keywords)

        dup_with_title = sorted({tok for tok in kw_tokens if tok in name_subtitle_tokens})
        if dup_with_title:
            warnings.append(
                "keywords duplicate word(s) already present in name/subtitle: "
                + ", ".join(dup_with_title)
            )

        seen_kw: set[str] = set()
        internal_dups: set[str] = set()
        for tok in kw_tokens:
            if tok in seen_kw:
                internal_dups.add(tok)
            seen_kw.add(tok)
        if internal_dups:
            warnings.append(
                "keywords contain repeated word(s): " + ", ".join(sorted(internal_dups))
            )

    return errors, warnings


def validate_metadata_rows(
    rows: list[dict[str, Any]],
) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """Validate all targeted metadata rows, returning `(errors_by_locale, warnings_by_locale)`."""
    errors_by_locale: dict[str, list[str]] = {}
    warnings_by_locale: dict[str, list[str]] = {}
    for idx, row in enumerate(rows, start=1):
        label = _normalize_text(row.get("locale")).strip() or f"row#{idx}"
        errs, warns = validate_metadata_row(row)
        if errs:
            errors_by_locale[label] = errs
        if warns:
            warnings_by_locale[label] = warns
    return errors_by_locale, warnings_by_locale


def compute_localization_diff(
    remote_attrs: dict[str, Any],
    row: dict[str, Any],
    field_map: dict[str, str],
    *,
    allow_clear: bool = False,
) -> dict[str, Any]:
    """Compute minimal Apple PATCH attribute diff for a localization resource."""
    changed: dict[str, Any] = {}
    for csv_col, api_attr in field_map.items():
        if csv_col not in row or row[csv_col] is None:
            continue
        desired = _normalize_text(row[csv_col])
        remote = _normalize_text(remote_attrs.get(api_attr))
        if desired == "" and remote != "" and not allow_clear:
            continue
        if desired != remote:
            changed[api_attr] = desired
    return changed


def load_metadata_csv(csv_path: Path, only_locales: set[str] | None = None) -> list[dict[str, str]]:
    if not csv_path.is_file():
        raise FileNotFoundError(f"Metadata CSV not found: {csv_path}")
    rows: list[dict[str, str]] = []
    with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            locale = _normalize_text(row.get("locale")).strip()
            if only_locales is not None and locale not in only_locales:
                continue
            rows.append(dict(row))
    return rows


def load_completed_updates(log_csv: Path) -> set[tuple[str, str, str]]:
    """Return `(locale, target_type, resource_id)` tuples already logged as UPDATED."""
    completed: set[tuple[str, str, str]] = set()
    if not log_csv.is_file():
        return completed
    with log_csv.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            if (row.get("result") or "").strip().upper() == "UPDATED":
                completed.add(
                    (
                        (row.get("locale") or "").strip(),
                        (row.get("target_type") or "").strip(),
                        (row.get("resource_id") or "").strip(),
                    )
                )
    return completed


def _plan_single_resource(
    *,
    locale: str,
    target_type: str,
    version_state: str,
    locs_by_locale: dict[str, dict[str, Any]],
    row: dict[str, Any],
    field_map: dict[str, str],
    allow_clear: bool,
) -> PlannedPatch:
    loc_obj = locs_by_locale.get(locale)
    if loc_obj is None:
        return PlannedPatch(
            locale=locale,
            target_type=target_type,
            resource_id="",
            version_state=version_state,
            changed_attributes={},
            status="SKIPPED_MISSING_LOCALE",
            detail=f"Locale {locale!r} not found on {target_type} ({version_state}).",
        )
    resource_id = str(loc_obj["id"])
    diff = compute_localization_diff(
        loc_obj.get("attributes") or {},
        row,
        field_map,
        allow_clear=allow_clear,
    )
    if not diff:
        return PlannedPatch(
            locale=locale,
            target_type=target_type,
            resource_id=resource_id,
            version_state=version_state,
            changed_attributes={},
            status="SKIPPED_UNCHANGED",
            detail="All fields match remote values.",
        )
    return PlannedPatch(
        locale=locale,
        target_type=target_type,
        resource_id=resource_id,
        version_state=version_state,
        changed_attributes=diff,
        status="PATCH",
    )


def plan_updates(
    *,
    rows: list[dict[str, Any]],
    mode: str,
    live_app_info: dict[str, Any] | None,
    editable_app_info: dict[str, Any] | None,
    live_app_info_locs: list[dict[str, Any]],
    editable_app_info_locs: list[dict[str, Any]],
    live_version: dict[str, Any] | None,
    editable_version: dict[str, Any] | None,
    live_version_locs: list[dict[str, Any]],
    editable_version_locs: list[dict[str, Any]],
    allow_clear: bool = False,
) -> list[PlannedPatch]:
    """Build deterministic update plan enforcing mode and Apple version state locks."""
    if mode not in MODES:
        raise ValueError(f"Unsupported mode {mode!r}; expected one of {MODES}.")

    live_info_by_loc = index_localizations_by_locale(live_app_info_locs)
    edit_info_by_loc = index_localizations_by_locale(editable_app_info_locs)
    live_ver_by_loc = index_localizations_by_locale(live_version_locs)
    edit_ver_by_loc = index_localizations_by_locale(editable_version_locs)

    live_ver_state = _state_of(live_version) if live_version else "NONE"
    edit_ver_state = _state_of(editable_version) if editable_version else "NONE"
    live_info_state = _state_of(live_app_info) if live_app_info else "NONE"
    edit_info_state = _state_of(editable_app_info) if editable_app_info else "NONE"

    has_editable_version = editable_version is not None and edit_ver_state in EDITABLE_VERSION_STATES
    has_editable_app_info = editable_app_info is not None and edit_info_state in EDITABLE_APP_INFO_STATES

    plans: list[PlannedPatch] = []

    for row in rows:
        locale = _normalize_text(row.get("locale")).strip()

        if mode == "promo-only":
            target_ver = live_version or editable_version
            target_locs = live_ver_by_loc if live_version else edit_ver_by_loc
            target_state = live_ver_state if live_version else edit_ver_state
            if target_ver is None:
                plans.append(
                    PlannedPatch(
                        locale=locale,
                        target_type="appStoreVersionLocalizations",
                        resource_id="",
                        version_state="NONE",
                        changed_attributes={},
                        status="SKIPPED_MISSING_LOCALE",
                        detail="No live or editable appStoreVersion found.",
                    )
                )
            else:
                plans.append(
                    _plan_single_resource(
                        locale=locale,
                        target_type="appStoreVersionLocalizations",
                        version_state=target_state,
                        locs_by_locale=target_locs,
                        row=row,
                        field_map=PROMO_ONLY_CSV_TO_API,
                        allow_clear=allow_clear,
                    )
                )
            continue

        # Modes 'draft-version' and 'all': evaluate App Info (name/subtitle)
        if has_editable_app_info:
            plans.append(
                _plan_single_resource(
                    locale=locale,
                    target_type="appInfoLocalizations",
                    version_state=edit_info_state,
                    locs_by_locale=edit_info_by_loc,
                    row=row,
                    field_map=APP_INFO_CSV_TO_API,
                    allow_clear=allow_clear,
                )
            )
        else:
            live_info_loc = live_info_by_loc.get(locale)
            remote_info_attrs = (live_info_loc or {}).get("attributes") or {}
            attempted_info_diff = compute_localization_diff(
                remote_info_attrs, row, APP_INFO_CSV_TO_API, allow_clear=allow_clear
            )
            if attempted_info_diff:
                plans.append(
                    PlannedPatch(
                        locale=locale,
                        target_type="appInfoLocalizations",
                        resource_id=str(live_info_loc["id"]) if live_info_loc else "",
                        version_state=live_info_state,
                        changed_attributes=attempted_info_diff,
                        status="SKIPPED_LOCKED_VERSION",
                        detail=(
                            f"Refused appInfo edit ({','.join(sorted(attempted_info_diff))}): "
                            f"no editable appInfo exists (live state={live_info_state})."
                        ),
                    )
                )

        # Evaluate App Store Version Localizations
        if mode == "draft-version":
            if has_editable_version:
                plans.append(
                    _plan_single_resource(
                        locale=locale,
                        target_type="appStoreVersionLocalizations",
                        version_state=edit_ver_state,
                        locs_by_locale=edit_ver_by_loc,
                        row=row,
                        field_map=VERSION_LOC_CSV_TO_API,
                        allow_clear=allow_clear,
                    )
                )
            else:
                live_ver_loc = live_ver_by_loc.get(locale)
                remote_ver_attrs = (live_ver_loc or {}).get("attributes") or {}
                attempted_ver_diff = compute_localization_diff(
                    remote_ver_attrs, row, VERSION_LOC_CSV_TO_API, allow_clear=allow_clear
                )
                plans.append(
                    PlannedPatch(
                        locale=locale,
                        target_type="appStoreVersionLocalizations",
                        resource_id=str(live_ver_loc["id"]) if live_ver_loc else "",
                        version_state=live_ver_state,
                        changed_attributes=attempted_ver_diff,
                        status="SKIPPED_LOCKED_VERSION" if attempted_ver_diff else "SKIPPED_UNCHANGED",
                        detail=(
                            f"Refused draft-version edit ({','.join(sorted(attempted_ver_diff))}): "
                            f"no editable appStoreVersion exists (live state={live_ver_state})."
                            if attempted_ver_diff
                            else "No changes and no editable version."
                        ),
                    )
                )
            continue

        # Mode == "all":
        # 1) Live promotionalText is allowed on READY_FOR_SALE / READY_FOR_DISTRIBUTION.
        if live_version is not None:
            live_promo_plan = _plan_single_resource(
                locale=locale,
                target_type="appStoreVersionLocalizations",
                version_state=live_ver_state,
                locs_by_locale=live_ver_by_loc,
                row=row,
                field_map=PROMO_ONLY_CSV_TO_API,
                allow_clear=allow_clear,
            )
            if live_promo_plan.status == "PATCH" or not has_editable_version:
                plans.append(live_promo_plan)

        # 2) Non-promo version fields (and draft promoText) require an editable version.
        if has_editable_version:
            plans.append(
                _plan_single_resource(
                    locale=locale,
                    target_type="appStoreVersionLocalizations",
                    version_state=edit_ver_state,
                    locs_by_locale=edit_ver_by_loc,
                    row=row,
                    field_map=VERSION_LOC_CSV_TO_API,
                    allow_clear=allow_clear,
                )
            )
        else:
            live_ver_loc = live_ver_by_loc.get(locale)
            remote_ver_attrs = (live_ver_loc or {}).get("attributes") or {}
            attempted_locked = compute_localization_diff(
                remote_ver_attrs,
                row,
                LOCKED_VERSION_NON_PROMO_CSV_TO_API,
                allow_clear=allow_clear,
            )
            if attempted_locked:
                plans.append(
                    PlannedPatch(
                        locale=locale,
                        target_type="appStoreVersionLocalizations",
                        resource_id=str(live_ver_loc["id"]) if live_ver_loc else "",
                        version_state=live_ver_state,
                        changed_attributes=attempted_locked,
                        status="SKIPPED_LOCKED_VERSION",
                        detail=(
                            f"Refused locked-version fields ({','.join(sorted(attempted_locked))}): "
                            f"only promotionalText may be patched on {live_ver_state}."
                        ),
                    )
                )

    return plans


def _sanitize_log_detail(detail: str) -> str:
    return " ".join(str(detail).splitlines()).strip()


def _patch_endpoint(target_type: str, resource_id: str) -> str:
    if target_type == "appInfoLocalizations":
        return f"/v1/appInfoLocalizations/{resource_id}"
    if target_type == "appStoreVersionLocalizations":
        return f"/v1/appStoreVersionLocalizations/{resource_id}"
    raise ValueError(f"Unsupported target_type: {target_type!r}")


def run_update(
    client: ASCClient,
    *,
    rows: list[dict[str, Any]],
    app_id: str,
    platform: str = "IOS",
    mode: str = "promo-only",
    log_csv: Path = DEFAULT_LOG_CSV,
    apply: bool = False,
    delay: float = 0.2,
    allow_clear: bool = False,
) -> tuple[int, dict[str, int]]:
    """Run offline validation, remote read-only diff, and optional gated PATCH apply."""
    stats: dict[str, int] = {
        "UPDATED": 0,
        "WOULD_UPDATE": 0,
        "SKIPPED_IDEMPOTENT": 0,
        "SKIPPED_UNCHANGED": 0,
        "SKIPPED_LOCKED_VERSION": 0,
        "SKIPPED_MISSING_LOCALE": 0,
        "CONFLICT_409": 0,
        "FAILED": 0,
        "VALIDATION_ERRORS": 0,
        "VALIDATION_WARNINGS": 0,
    }

    if not apply and client.allow_mutations:
        raise RuntimeError(
            "Safety violation: run_update in dry-run mode requires allow_mutations=False."
        )
    if apply and not client.allow_mutations:
        raise RuntimeError("run_update called with apply=True but client.allow_mutations is False.")

    # Step 1: Hard offline lint gate BEFORE any API calls or PATCH mutations.
    errors_by_locale, warnings_by_locale = validate_metadata_rows(rows)
    stats["VALIDATION_ERRORS"] = sum(len(v) for v in errors_by_locale.values())
    stats["VALIDATION_WARNINGS"] = sum(len(v) for v in warnings_by_locale.values())

    if warnings_by_locale:
        print("\n[LINT WARNINGS]")
        for loc, warns in warnings_by_locale.items():
            for w in warns:
                print(f"  WARN [{loc}]: {w}")

    if errors_by_locale:
        print("\n[LINT ERRORS — ABORTING BEFORE ANY API MUTATION]")
        for loc, errs in errors_by_locale.items():
            for err in errs:
                print(f"  ERROR [{loc}]: {err}")
        print(f"HTTP Requests: {client.format_request_counts()}")
        return 1, stats

    # Step 2: Fetch remote live & editable state (read-only GETs).
    app_infos, _ = client.get_all_pages(f"/v1/apps/{app_id}/appInfos", params={"limit": 50})
    live_app_info, editable_app_info = select_app_infos(app_infos)

    live_app_info_locs: list[dict[str, Any]] = []
    editable_app_info_locs: list[dict[str, Any]] = []
    if live_app_info:
        live_app_info_locs, _ = client.get_all_pages(
            f"/v1/appInfos/{live_app_info['id']}/appInfoLocalizations",
            params={"limit": 200},
        )
    if editable_app_info:
        if live_app_info and editable_app_info["id"] == live_app_info["id"]:
            editable_app_info_locs = live_app_info_locs
        else:
            editable_app_info_locs, _ = client.get_all_pages(
                f"/v1/appInfos/{editable_app_info['id']}/appInfoLocalizations",
                params={"limit": 200},
            )

    versions, _ = client.get_all_pages(
        f"/v1/apps/{app_id}/appStoreVersions",
        params={"filter[platform]": platform, "limit": 50},
    )
    live_version, editable_version = select_versions(versions)

    live_version_locs: list[dict[str, Any]] = []
    editable_version_locs: list[dict[str, Any]] = []
    if live_version:
        live_version_locs, _ = client.get_all_pages(
            f"/v1/appStoreVersions/{live_version['id']}/appStoreVersionLocalizations",
            params={"limit": 200},
        )
    if editable_version:
        if live_version and editable_version["id"] == live_version["id"]:
            editable_version_locs = live_version_locs
        else:
            editable_version_locs, _ = client.get_all_pages(
                f"/v1/appStoreVersions/{editable_version['id']}/appStoreVersionLocalizations",
                params={"limit": 200},
            )

    # Step 3: Build plan & load idempotent resume log.
    plans = plan_updates(
        rows=rows,
        mode=mode,
        live_app_info=live_app_info,
        editable_app_info=editable_app_info,
        live_app_info_locs=live_app_info_locs,
        editable_app_info_locs=editable_app_info_locs,
        live_version=live_version,
        editable_version=editable_version,
        live_version_locs=live_version_locs,
        editable_version_locs=editable_version_locs,
        allow_clear=allow_clear,
    )
    completed = load_completed_updates(log_csv)

    if not apply:
        print(f"\n=== ASO Metadata DRY-RUN Diff Preview (mode={mode}) ===")
        for item in plans:
            key = (item.locale, item.target_type, item.resource_id)
            if item.status == "PATCH" and key in completed:
                stats["SKIPPED_IDEMPOTENT"] += 1
                print(
                    f"  [SKIP_IDEMPOTENT] {item.locale} {item.target_type}/{item.resource_id}"
                )
            elif item.status == "PATCH":
                stats["WOULD_UPDATE"] += 1
                fields = ",".join(sorted(item.changed_attributes.keys()))
                print(
                    f"  [WOULD_PATCH] {item.locale} {item.target_type}/{item.resource_id} "
                    f"({item.version_state}) fields=[{fields}]"
                )
            else:
                stats[item.status] += 1
                print(f"  [{item.status}] {item.locale} {item.target_type}: {item.detail}")
        print(
            f"\n[SAFE MODE] DRY-RUN complete. WOULD_UPDATE={stats['WOULD_UPDATE']} | "
            f"HTTP Requests: {client.format_request_counts()}"
        )
        return 0, stats

    # Step 4: Apply PATCH operations with immediate fsync logging.
    log_csv.parent.mkdir(parents=True, exist_ok=True)
    write_header = (not log_csv.exists()) or (log_csv.stat().st_size == 0)
    effective_delay = max(0.0, float(delay))

    with log_csv.open("a", encoding="utf-8", newline="") as log_fh:
        writer = csv.DictWriter(log_fh, fieldnames=UPDATE_LOG_HEADERS, lineterminator="\n")
        if write_header:
            writer.writeheader()
            log_fh.flush()
            os.fsync(log_fh.fileno())

        def record_log(
            *,
            item: PlannedPatch,
            http_status: int | str,
            result: str,
            detail: str,
        ) -> None:
            writer.writerow(
                {
                    "timestamp_utc": utc_now_iso(),
                    "locale": item.locale,
                    "target_type": item.target_type,
                    "resource_id": item.resource_id,
                    "version_state": item.version_state,
                    "fields_changed": ",".join(sorted(item.changed_attributes.keys())),
                    "http_status": str(http_status),
                    "result": result,
                    "detail": _sanitize_log_detail(detail),
                }
            )
            log_fh.flush()
            os.fsync(log_fh.fileno())

        patch_sent = 0
        for item in plans:
            key = (item.locale, item.target_type, item.resource_id)
            if item.status != "PATCH":
                stats[item.status] += 1
                if item.status == "SKIPPED_LOCKED_VERSION":
                    record_log(item=item, http_status="", result=item.status, detail=item.detail)
                print(f"  [{item.status}] {item.locale} {item.target_type}: {item.detail}")
                continue

            if key in completed:
                stats["SKIPPED_IDEMPOTENT"] += 1
                print(f"  [SKIPPED_IDEMPOTENT] {item.locale} {item.target_type}/{item.resource_id}")
                continue

            endpoint = _patch_endpoint(item.target_type, item.resource_id)
            payload = {
                "data": {
                    "type": item.target_type,
                    "id": item.resource_id,
                    "attributes": dict(item.changed_attributes),
                }
            }

            if patch_sent > 0 and effective_delay > 0:
                time.sleep(effective_delay)

            try:
                resp = client.patch(endpoint, payload)
                patch_sent += 1
            except Exception as exc:
                stats["FAILED"] += 1
                record_log(item=item, http_status="", result="FAILED", detail=str(exc))
                print(f"  [FAILED] {item.locale} {item.target_type}/{item.resource_id}: {exc}")
                continue

            if 200 <= resp.status_code < 300:
                stats["UPDATED"] += 1
                completed.add(key)
                record_log(item=item, http_status=resp.status_code, result="UPDATED", detail="OK")
                print(
                    f"  [UPDATED] {item.locale} {item.target_type}/{item.resource_id} "
                    f"fields=[{','.join(sorted(item.changed_attributes.keys()))}] HTTP {resp.status_code}"
                )
            elif resp.status_code == 409:
                err_msg = extract_apple_error(resp)
                stats["CONFLICT_409"] += 1
                record_log(
                    item=item,
                    http_status=resp.status_code,
                    result="CONFLICT_409",
                    detail=err_msg,
                )
                print(
                    f"  [CONFLICT_409] {item.locale} {item.target_type}/{item.resource_id}: {err_msg}"
                )
            else:
                err_msg = extract_apple_error(resp)
                stats["FAILED"] += 1
                record_log(
                    item=item,
                    http_status=resp.status_code,
                    result="FAILED",
                    detail=err_msg,
                )
                print(
                    f"  [FAILED] {item.locale} {item.target_type}/{item.resource_id} "
                    f"HTTP {resp.status_code}: {err_msg}"
                )

    print(
        f"\n=== ASO Metadata Apply Summary ===\n"
        f"UPDATED={stats['UPDATED']} | SKIPPED_IDEMPOTENT={stats['SKIPPED_IDEMPOTENT']} | "
        f"SKIPPED_UNCHANGED={stats['SKIPPED_UNCHANGED']} | "
        f"SKIPPED_LOCKED_VERSION={stats['SKIPPED_LOCKED_VERSION']} | "
        f"SKIPPED_MISSING_LOCALE={stats['SKIPPED_MISSING_LOCALE']} | "
        f"CONFLICT_409={stats['CONFLICT_409']} | FAILED={stats['FAILED']}\n"
        f"HTTP Requests: {client.format_request_counts()}"
    )
    exit_code = 0 if stats["FAILED"] == 0 else 1
    return exit_code, stats


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "App Store Connect ASO metadata validator, diff previewer, and bulk updater. "
            "Defaults to strictly read-only --dry-run unless --apply is passed."
        )
    )
    parser.add_argument(
        "--csv",
        default=str(DEFAULT_CSV_PATH),
        help="Path to input ASO metadata CSV (default: data/aso_metadata/aso_metadata.csv).",
    )
    parser.add_argument(
        "--mode",
        default="promo-only",
        choices=MODES,
        help="Update scope: promo-only (default), draft-version, or all.",
    )
    parser.add_argument(
        "--only",
        default=None,
        help="Optional comma-separated locale filter for pilot runs (e.g., en-US,tr).",
    )
    parser.add_argument(
        "--log-csv",
        default=str(DEFAULT_LOG_CSV),
        help="Path to idempotent append-only update log CSV (default: data/aso_metadata/aso_update_log.csv).",
    )
    parser.add_argument(
        "--app-id",
        default=None,
        help="Target App Store Connect numeric app ID (defaults to resolving ASC_BUNDLE_ID from .env).",
    )
    parser.add_argument(
        "--platform",
        default="IOS",
        choices=SUPPORTED_PLATFORMS,
        help="App Store platform filter (default: IOS).",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=0.2,
        help="Throttle delay in seconds between PATCH requests (default: 0.2).",
    )
    parser.add_argument(
        "--allow-clear",
        action="store_true",
        help="Allow blank CSV cells to clear non-empty remote values (default: disabled).",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Send live PATCH mutations after lint and state-lock checks pass (default: dry-run).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    only_locales: set[str] | None = None
    if args.only:
        only_locales = {tok.strip() for tok in args.only.split(",") if tok.strip()}

    rows = load_metadata_csv(Path(args.csv), only_locales=only_locales)
    if not rows:
        print("No matching metadata rows found in CSV; nothing to process.")
        return 0

    client = ASCClient.from_env(allow_mutations=bool(args.apply))
    app_id = resolve_app_id(client, args.app_id)
    exit_code, _ = run_update(
        client,
        rows=rows,
        app_id=app_id,
        platform=args.platform,
        mode=args.mode,
        log_csv=Path(args.log_csv),
        apply=bool(args.apply),
        delay=args.delay,
        allow_clear=bool(args.allow_clear),
    )
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
