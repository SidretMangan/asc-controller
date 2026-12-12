#!/usr/bin/env python3
"""Strictly read-only App Store Connect ASO metadata exporter and backup tool.

Uses core.asc_client.ASCClient with allow_mutations=False (POST=0, PATCH=0, DELETE=0).
Exports current appInfos and appStoreVersions localizations (both latest live and
editable draft versions when available) into a raw JSON backup and a clean CSV snapshot.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from dotenv import load_dotenv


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
)

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

DEFAULT_OUTPUT_DIR = CORE_REPO_ROOT / "data" / "aso_metadata"
SUPPORTED_PLATFORMS: tuple[str, ...] = ("IOS", "MAC_OS", "TV_OS", "VISION_OS")

CSV_HEADERS: tuple[str, ...] = (
    "locale",
    "name",
    "subtitle",
    "keywords",
    "promotional_text",
    "description",
    "whats_new",
    "support_url",
    "marketing_url",
)

EDITABLE_VERSION_STATES: frozenset[str] = frozenset(
    {
        "PREPARE_FOR_SUBMISSION",
        "DEVELOPER_REJECTED",
        "REJECTED",
        "METADATA_REJECTED",
        "INVALID_BINARY",
    }
)
LIVE_VERSION_STATES: frozenset[str] = frozenset(
    {
        "READY_FOR_SALE",
        "READY_FOR_DISTRIBUTION",
    }
)

EDITABLE_APP_INFO_STATES: frozenset[str] = frozenset(
    {
        "PREPARE_FOR_SUBMISSION",
        "DEVELOPER_REJECTED",
        "REJECTED",
        "METADATA_REJECTED",
        "INVALID_BINARY",
    }
)
LIVE_APP_INFO_STATES: frozenset[str] = frozenset(
    {
        "READY_FOR_SALE",
        "READY_FOR_DISTRIBUTION",
    }
)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with tmp_path.open("w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
    os.replace(tmp_path, path)


def resolve_app_id(client: ASCClient, explicit_app_id: str | None) -> str:
    """Return explicit app ID or resolve it via ASC_BUNDLE_ID from repository `.env`."""
    if explicit_app_id and explicit_app_id.strip():
        return explicit_app_id.strip()

    dotenv_path = CORE_REPO_ROOT / ".env"
    if dotenv_path.exists():
        load_dotenv(dotenv_path=dotenv_path, override=False)

    bundle_id = (os.getenv("ASC_BUNDLE_ID") or "").strip()
    if not bundle_id:
        raise ValueError("No --app-id provided and ASC_BUNDLE_ID is missing from environment/.env.")

    apps, _ = client.get_all_pages("/v1/apps", params={"filter[bundleId]": bundle_id, "limit": 5})
    for app in apps:
        attrs = app.get("attributes") or {}
        if (attrs.get("bundleId") or "").strip() == bundle_id:
            return str(app["id"])
    if apps:
        return str(apps[0]["id"])
    raise RuntimeError(f"Could not find an App Store Connect app matching bundleId={bundle_id!r}.")


def _state_of(item: dict[str, Any]) -> str:
    attrs = item.get("attributes") or {}
    return str(attrs.get("appStoreState") or attrs.get("state") or "").strip().upper()


def _sort_key_newest_first(item: dict[str, Any]) -> tuple[str, str]:
    attrs = item.get("attributes") or {}
    created = str(attrs.get("createdDate") or "")
    item_id = str(item.get("id") or "")
    return (created, item_id)


def select_app_infos(
    app_infos: list[dict[str, Any]],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Select `(live_app_info, editable_app_info)` deterministically."""
    ordered = sorted(app_infos, key=_sort_key_newest_first, reverse=True)
    live_info: dict[str, Any] | None = None
    editable_info: dict[str, Any] | None = None
    for info in ordered:
        state = _state_of(info)
        if live_info is None and state in LIVE_APP_INFO_STATES:
            live_info = info
        if editable_info is None and state in EDITABLE_APP_INFO_STATES:
            editable_info = info
    return live_info, editable_info


def select_versions(
    versions: list[dict[str, Any]],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Select `(live_version, editable_version)` choosing newest createdDate in each group."""
    ordered = sorted(versions, key=_sort_key_newest_first, reverse=True)
    live_ver: dict[str, Any] | None = None
    editable_ver: dict[str, Any] | None = None
    for ver in ordered:
        state = _state_of(ver)
        if live_ver is None and state in LIVE_VERSION_STATES:
            live_ver = ver
        if editable_ver is None and state in EDITABLE_VERSION_STATES:
            editable_ver = ver
    return live_ver, editable_ver


def index_localizations_by_locale(items: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Map localization objects by their locale code."""
    by_locale: dict[str, dict[str, Any]] = {}
    for item in items:
        attrs = item.get("attributes") or {}
        locale = str(attrs.get("locale") or "").strip()
        if locale:
            by_locale[locale] = item
    return by_locale


def build_snapshot_rows(
    app_info_locs: list[dict[str, Any]],
    version_locs: list[dict[str, Any]],
) -> list[dict[str, str]]:
    """Merge appInfo and appStoreVersion localizations into sorted CSV snapshot rows."""
    info_by_locale = index_localizations_by_locale(app_info_locs)
    ver_by_locale = index_localizations_by_locale(version_locs)
    all_locales = sorted(set(info_by_locale.keys()) | set(ver_by_locale.keys()))

    rows: list[dict[str, str]] = []
    for locale in all_locales:
        info_attrs = (info_by_locale.get(locale) or {}).get("attributes") or {}
        ver_attrs = (ver_by_locale.get(locale) or {}).get("attributes") or {}
        rows.append(
            {
                "locale": locale,
                "name": str(info_attrs.get("name") or ""),
                "subtitle": str(info_attrs.get("subtitle") or ""),
                "keywords": str(ver_attrs.get("keywords") or ""),
                "promotional_text": str(ver_attrs.get("promotionalText") or ""),
                "description": str(ver_attrs.get("description") or ""),
                "whats_new": str(ver_attrs.get("whatsNew") or ""),
                "support_url": str(ver_attrs.get("supportUrl") or ""),
                "marketing_url": str(ver_attrs.get("marketingUrl") or ""),
            }
        )
    return rows


def write_snapshot_csv(path: Path, rows: list[dict[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_HEADERS, lineterminator="\n")
        writer.writeheader()
        for row in rows:
            writer.writerow({k: row.get(k, "") for k in CSV_HEADERS})


def export_aso_metadata(
    client: ASCClient,
    *,
    app_id: str,
    platform: str = "IOS",
    output_dir: Path = DEFAULT_OUTPUT_DIR,
) -> dict[str, Any]:
    """Fetch appInfo and appStoreVersion localizations (read-only) and write backup + CSV."""
    if client.allow_mutations:
        raise RuntimeError(
            "Safety violation: export_aso_metadata requires a read-only ASCClient (allow_mutations=False)."
        )

    app_infos, _ = client.get_all_pages(f"/v1/apps/{app_id}/appInfos", params={"limit": 50})
    live_app_info, editable_app_info = select_app_infos(app_infos)

    app_info_locs_by_id: dict[str, list[dict[str, Any]]] = {}
    selected_info_ids: list[str] = []
    for info in (live_app_info, editable_app_info):
        if info and str(info.get("id") or "") not in selected_info_ids:
            selected_info_ids.append(str(info["id"]))
    if not selected_info_ids and app_infos:
        selected_info_ids.append(str(app_infos[0]["id"]))

    for info_id in selected_info_ids:
        locs, _ = client.get_all_pages(
            f"/v1/appInfos/{info_id}/appInfoLocalizations",
            params={"limit": 200},
        )
        app_info_locs_by_id[info_id] = locs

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

    primary_info = editable_app_info or live_app_info or (app_infos[0] if app_infos else None)
    primary_info_locs = app_info_locs_by_id.get(str(primary_info["id"]), []) if primary_info else []
    primary_ver_locs = editable_version_locs if editable_version else live_version_locs
    snapshot_rows = build_snapshot_rows(primary_info_locs, primary_ver_locs)

    output_dir.mkdir(parents=True, exist_ok=True)
    backup_path = output_dir / "aso_metadata_backup.json"
    csv_path = output_dir / "aso_metadata_snapshot.csv"

    backup_payload = {
        "exported_at_utc": utc_now_iso(),
        "app_id": app_id,
        "platform": platform,
        "app_infos": app_infos,
        "live_app_info_id": live_app_info["id"] if live_app_info else None,
        "editable_app_info_id": editable_app_info["id"] if editable_app_info else None,
        "app_info_localizations_by_id": app_info_locs_by_id,
        "live_version": live_version,
        "editable_version": editable_version,
        "live_version_localizations": live_version_locs,
        "editable_version_localizations": editable_version_locs,
    }
    atomic_write_json(backup_path, backup_payload)
    write_snapshot_csv(csv_path, snapshot_rows)

    live_ver_desc = (
        f"{(live_version.get('attributes') or {}).get('versionString', '?')} ({_state_of(live_version)})"
        if live_version
        else "NONE"
    )
    edit_ver_desc = (
        f"{(editable_version.get('attributes') or {}).get('versionString', '?')} ({_state_of(editable_version)})"
        if editable_version
        else "NONE"
    )

    print("\n=== ASO Metadata Read-Only Export Summary ===")
    print(f"App ID           : {app_id}")
    print(f"Platform         : {platform}")
    print(f"Live Version     : {live_ver_desc}")
    print(f"Editable Version : {edit_ver_desc}")
    print(f"Locales Exported : {len(snapshot_rows)}")
    print(f"JSON Backup      : {backup_path}")
    print(f"CSV Snapshot     : {csv_path}")
    print(f"HTTP Requests    : {client.format_request_counts()}")

    return {
        "app_id": app_id,
        "platform": platform,
        "live_version": live_version,
        "editable_version": editable_version,
        "snapshot_rows": snapshot_rows,
        "backup_path": backup_path,
        "csv_path": csv_path,
    }


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Strictly read-only App Store Connect ASO metadata exporter. "
            "Saves full raw JSON backup and clean CSV snapshot under data/aso_metadata/."
        )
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
        "--output-dir",
        default=str(DEFAULT_OUTPUT_DIR),
        help="Output directory for JSON backup and CSV snapshot (default: data/aso_metadata).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    client = ASCClient.from_env(allow_mutations=False)
    app_id = resolve_app_id(client, args.app_id)
    export_aso_metadata(
        client,
        app_id=app_id,
        platform=args.platform,
        output_dir=Path(args.output_dir),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
