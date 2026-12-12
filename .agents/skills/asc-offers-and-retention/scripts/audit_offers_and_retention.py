#!/usr/bin/env python3
"""Strictly read-only App Store Connect subscription offers & retention auditor.

Uses core.asc_client.ASCClient(allow_mutations=False) (POST=0, PATCH=0, DELETE=0).
Inspects subscription groups, subscriptions, localizations, Introductory Offers,
Win-Back Offers, Offer Codes, and API 4.6+ Retention Messages (degrading gracefully
if Retention Messaging returns HTTP 403/404), writing JSON backup + CSV + Markdown
summary into data/offers_and_retention/.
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
    ASCHTTPStatusError,
    REPO_ROOT as CORE_REPO_ROOT,
)

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

DEFAULT_OUTPUT_DIR = CORE_REPO_ROOT / "data" / "offers_and_retention"

OFFERS_SUMMARY_HEADERS: tuple[str, ...] = (
    "group_id",
    "group_name",
    "subscription_id",
    "product_id",
    "subscription_name",
    "state",
    "localizations_count",
    "intro_offers_count",
    "winback_offers_count",
    "offer_codes_count",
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


def _safe_get_pages(
    client: ASCClient,
    path: str,
    *,
    params: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """Fetch paginated endpoint, degrading gracefully on HTTP 403/404."""
    try:
        items, _ = client.get_all_pages(path, params=params)
        return items, "AVAILABLE"
    except ASCHTTPStatusError as exc:
        if exc.status_code in (403, 404):
            return [], f"UNAVAILABLE_HTTP_{exc.status_code}"
        raise


def build_markdown_summary(
    *,
    app_id: str,
    audited_at_utc: str,
    summary_rows: list[dict[str, Any]],
    retention_status: str,
    retention_messages: list[dict[str, Any]],
    http_counts: str,
) -> str:
    lines: list[str] = [
        "# App Store Connect Offers & Retention Audit Summary",
        "",
        f"- **App ID**: `{app_id}`",
        f"- **Audited At (UTC)**: `{audited_at_utc}`",
        f"- **Subscriptions Audited**: `{len(summary_rows)}`",
        f"- **Retention Messaging (API 4.6+)**: `{retention_status}` (`{len(retention_messages)}` message(s))",
        f"- **HTTP Audit Counts**: `{http_counts}`",
        "",
        "## Subscriptions & Offer Coverage",
        "",
        "| Group | Subscription | Product ID | State | Localizations | Intro Offers | Win-Back Offers | Offer Codes |",
        "| :--- | :--- | :--- | :--- | :---: | :---: | :---: | :---: |",
    ]
    if summary_rows:
        for r in summary_rows:
            lines.append(
                f"| {r['group_name']} | {r['subscription_name']} | `{r['product_id']}` | "
                f"`{r['state']}` | {r['localizations_count']} | {r['intro_offers_count']} | "
                f"{r['winback_offers_count']} | {r['offer_codes_count']} |"
            )
    else:
        lines.append("| *(none)* | — | — | — | 0 | 0 | 0 | 0 |")

    lines.extend(["", "## Retention Messages (API 4.6+)", ""])
    if retention_status != "AVAILABLE":
        lines.append(
            f"Retention Messaging endpoint returned `{retention_status}` (gracefully skipped)."
        )
    elif not retention_messages:
        lines.append("No retention messages configured for this app.")
    else:
        for msg in retention_messages:
            attrs = msg.get("attributes") or {}
            lines.append(
                f"- `{msg.get('id')}` — name=`{attrs.get('name', '')}`, "
                f"state=`{attrs.get('state', '')}`"
            )
    lines.append("")
    return "\n".join(lines)


def audit_offers_and_retention(
    client: ASCClient,
    *,
    app_id: str,
    output_dir: Path = DEFAULT_OUTPUT_DIR,
) -> dict[str, Any]:
    """Run strictly read-only audit across all subscription offers and retention messages."""
    if client.allow_mutations:
        raise RuntimeError(
            "Safety violation: audit_offers_and_retention requires a read-only ASCClient (allow_mutations=False)."
        )

    audited_at = utc_now_iso()
    groups, _ = client.get_all_pages(
        f"/v1/apps/{app_id}/subscriptionGroups",
        params={"limit": 200},
    )

    detailed_groups: list[dict[str, Any]] = []
    summary_rows: list[dict[str, Any]] = []

    for group in groups:
        group_id = str(group.get("id") or "")
        group_name = str((group.get("attributes") or {}).get("referenceName") or group_id)
        subs, _ = client.get_all_pages(
            f"/v1/subscriptionGroups/{group_id}/subscriptions",
            params={"limit": 200},
        )
        sub_records: list[dict[str, Any]] = []
        for sub in subs:
            sub_id = str(sub.get("id") or "")
            sub_attrs = sub.get("attributes") or {}
            product_id = str(sub_attrs.get("productId") or "")
            sub_name = str(sub_attrs.get("name") or sub_id)
            sub_state = str(sub_attrs.get("state") or "")

            locs, locs_status = _safe_get_pages(
                client,
                f"/v1/subscriptions/{sub_id}/subscriptionLocalizations",
                params={"limit": 200},
            )
            intros, intros_status = _safe_get_pages(
                client,
                f"/v1/subscriptions/{sub_id}/introductoryOffers",
                params={"limit": 200},
            )
            winbacks, winbacks_status = _safe_get_pages(
                client,
                f"/v1/subscriptions/{sub_id}/winBackOffers",
                params={"limit": 200},
            )
            offer_codes, codes_status = _safe_get_pages(
                client,
                f"/v1/subscriptions/{sub_id}/offerCodes",
                params={"limit": 200},
            )

            sub_records.append(
                {
                    "subscription": sub,
                    "localizations_status": locs_status,
                    "localizations": locs,
                    "introductory_offers_status": intros_status,
                    "introductory_offers": intros,
                    "winback_offers_status": winbacks_status,
                    "winback_offers": winbacks,
                    "offer_codes_status": codes_status,
                    "offer_codes": offer_codes,
                }
            )
            summary_rows.append(
                {
                    "group_id": group_id,
                    "group_name": group_name,
                    "subscription_id": sub_id,
                    "product_id": product_id,
                    "subscription_name": sub_name,
                    "state": sub_state,
                    "localizations_count": len(locs),
                    "intro_offers_count": len(intros),
                    "winback_offers_count": len(winbacks),
                    "offer_codes_count": len(offer_codes),
                }
            )

        detailed_groups.append(
            {
                "group": group,
                "subscriptions": sub_records,
            }
        )

    retention_messages, retention_status = _safe_get_pages(
        client,
        f"/v1/apps/{app_id}/retentionMessages",
        params={"limit": 200},
    )

    output_dir.mkdir(parents=True, exist_ok=True)
    backup_path = output_dir / "offers_and_retention_backup.json"
    csv_path = output_dir / "offers_summary.csv"
    md_path = output_dir / "offers_and_retention_summary.md"

    backup_payload = {
        "audited_at_utc": audited_at,
        "app_id": app_id,
        "subscription_groups": detailed_groups,
        "retention_messaging_status": retention_status,
        "retention_messages": retention_messages,
    }
    atomic_write_json(backup_path, backup_payload)

    with csv_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=OFFERS_SUMMARY_HEADERS, lineterminator="\n")
        writer.writeheader()
        for row in summary_rows:
            writer.writerow(row)

    http_counts = client.format_request_counts()
    md_content = build_markdown_summary(
        app_id=app_id,
        audited_at_utc=audited_at,
        summary_rows=summary_rows,
        retention_status=retention_status,
        retention_messages=retention_messages,
        http_counts=http_counts,
    )
    md_path.write_text(md_content, encoding="utf-8")

    print("\n=== Offers & Retention Read-Only Audit Summary ===")
    print(f"App ID                : {app_id}")
    print(f"Subscription Groups   : {len(groups)}")
    print(f"Subscriptions Audited : {len(summary_rows)}")
    print(f"Retention Messaging   : {retention_status} ({len(retention_messages)} message(s))")
    print(f"JSON Backup           : {backup_path}")
    print(f"CSV Summary           : {csv_path}")
    print(f"Markdown Summary      : {md_path}")
    print(f"HTTP Requests         : {http_counts}")

    return {
        "app_id": app_id,
        "summary_rows": summary_rows,
        "retention_messaging_status": retention_status,
        "retention_messages": retention_messages,
        "backup_path": backup_path,
        "csv_path": csv_path,
        "md_path": md_path,
    }


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Strictly read-only App Store Connect subscription offers & retention auditor. "
            "Saves raw JSON backup, CSV summary, and Markdown report under data/offers_and_retention/."
        )
    )
    parser.add_argument(
        "--app-id",
        default=None,
        help="Target App Store Connect numeric app ID (defaults to resolving ASC_BUNDLE_ID from .env).",
    )
    parser.add_argument(
        "--output-dir",
        default=str(DEFAULT_OUTPUT_DIR),
        help="Output directory for audit artifacts (default: data/offers_and_retention).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    client = ASCClient.from_env(allow_mutations=False)
    app_id = resolve_app_id(client, args.app_id)
    audit_offers_and_retention(
        client,
        app_id=app_id,
        output_dir=Path(args.output_dir),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
