#!/usr/bin/env python3
"""Strictly read-only App Store Connect customer reviews fetcher and triage reporter.

Uses core.asc_client.ASCClient with allow_mutations=False (POST=0, PATCH=0, DELETE=0).
Paginates all customer reviews with included developer responses, filters by unanswered
status, max rating, territory, and creation date, writes raw JSON backup + CSV report,
and prints rating and territory summary tables.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
from collections import Counter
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

DEFAULT_OUTPUT_DIR = CORE_REPO_ROOT / "data" / "customer_reviews"

REVIEWS_REPORT_HEADERS: tuple[str, ...] = (
    "review_id",
    "created_date",
    "rating",
    "territory",
    "reviewer_nickname",
    "title",
    "body",
    "has_response",
    "response_id",
    "response_state",
    "response_last_modified",
    "response_body",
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


def parse_since_utc(since_str: str) -> datetime:
    """Parse an ISO date (`YYYY-MM-DD`) or ISO-8601 datetime into a timezone-aware UTC datetime."""
    raw = since_str.strip()
    if not raw:
        raise ValueError("Empty --since date value.")
    if len(raw) == 10 and raw[4] == "-" and raw[7] == "-":
        dt = datetime.strptime(raw, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        return dt
    normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def parse_iso_utc(ts: str | None) -> datetime | None:
    if not ts or not str(ts).strip():
        return None
    raw = str(ts).strip()
    try:
        normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def flatten_reviews(
    raw_reviews: list[dict[str, Any]],
    included: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Join raw customerReviews items with included customerReviewResponses."""
    responses_by_id: dict[str, dict[str, Any]] = {}
    for inc in included:
        if inc.get("type") == "customerReviewResponses" and inc.get("id"):
            responses_by_id[str(inc["id"])] = inc

    rows: list[dict[str, Any]] = []
    for review in raw_reviews:
        review_id = str(review.get("id") or "").strip()
        attrs = review.get("attributes") or {}
        rel_response = ((review.get("relationships") or {}).get("response") or {}).get("data")
        response_id = str(rel_response.get("id") or "").strip() if isinstance(rel_response, dict) else ""
        response_obj = responses_by_id.get(response_id) if response_id else None
        resp_attrs = (response_obj or {}).get("attributes") or {}

        has_response = bool(response_id)
        rating_raw = attrs.get("rating")
        try:
            rating = int(rating_raw) if rating_raw is not None else 0
        except (TypeError, ValueError):
            rating = 0

        rows.append(
            {
                "review_id": review_id,
                "created_date": str(attrs.get("createdDate") or ""),
                "rating": rating,
                "territory": str(attrs.get("territory") or "").strip().upper(),
                "reviewer_nickname": str(attrs.get("reviewerNickname") or ""),
                "title": str(attrs.get("title") or ""),
                "body": str(attrs.get("body") or ""),
                "has_response": has_response,
                "response_id": response_id,
                "response_state": str(resp_attrs.get("state") or ""),
                "response_last_modified": str(resp_attrs.get("lastModifiedDate") or ""),
                "response_body": str(resp_attrs.get("responseBody") or ""),
            }
        )
    return rows


def filter_reviews(
    rows: list[dict[str, Any]],
    *,
    unanswered_only: bool = False,
    max_rating: int | None = None,
    territories: set[str] | None = None,
    since_dt: datetime | None = None,
) -> list[dict[str, Any]]:
    """Filter flattened review rows by answered status, rating ceiling, territory, and UTC date."""
    norm_territories = {t.strip().upper() for t in territories if t.strip()} if territories else None
    filtered: list[dict[str, Any]] = []
    for row in rows:
        if unanswered_only and bool(row.get("has_response")):
            continue
        if max_rating is not None and int(row.get("rating") or 0) > max_rating:
            continue
        if norm_territories is not None:
            row_terr = str(row.get("territory") or "").strip().upper()
            if row_terr not in norm_territories:
                continue
        if since_dt is not None:
            created_dt = parse_iso_utc(row.get("created_date"))
            if created_dt is None or created_dt < since_dt:
                continue
        filtered.append(row)
    return filtered


def summarize_reviews(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute rating distribution, average rating, answered counts, and territory counts."""
    total = len(rows)
    answered = sum(1 for r in rows if bool(r.get("has_response")))
    unanswered = total - answered
    rating_counts: dict[int, int] = {star: 0 for star in (5, 4, 3, 2, 1)}
    territory_counter: Counter[str] = Counter()
    rating_sum = 0
    rated_count = 0

    for row in rows:
        rating = int(row.get("rating") or 0)
        if 1 <= rating <= 5:
            rating_counts[rating] += 1
            rating_sum += rating
            rated_count += 1
        terr = str(row.get("territory") or "UNKNOWN").strip().upper() or "UNKNOWN"
        territory_counter[terr] += 1

    avg_rating = round(rating_sum / rated_count, 2) if rated_count > 0 else 0.0
    return {
        "total": total,
        "answered": answered,
        "unanswered": unanswered,
        "average_rating": avg_rating,
        "rating_distribution": rating_counts,
        "territory_counts": dict(territory_counter.most_common()),
    }


def write_reviews_csv(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=REVIEWS_REPORT_HEADERS, lineterminator="\n")
        writer.writeheader()
        for row in rows:
            out = {k: row.get(k, "") for k in REVIEWS_REPORT_HEADERS}
            out["has_response"] = "true" if row.get("has_response") else "false"
            writer.writerow(out)


def fetch_reviews(
    client: ASCClient,
    *,
    app_id: str,
    output_dir: Path = DEFAULT_OUTPUT_DIR,
    unanswered_only: bool = False,
    max_rating: int | None = None,
    territories: set[str] | None = None,
    since_dt: datetime | None = None,
    sort: str = "-createdDate",
) -> dict[str, Any]:
    """Fetch all customer reviews (read-only), filter, backup JSON, write CSV, and summarize."""
    if client.allow_mutations:
        raise RuntimeError(
            "Safety violation: fetch_reviews requires a read-only ASCClient (allow_mutations=False)."
        )

    params: dict[str, Any] = {
        "include": "response",
        "limit": 200,
        "sort": sort,
    }
    if territories:
        params["filter[territory]"] = ",".join(sorted(t.strip().upper() for t in territories if t.strip()))

    raw_reviews, included = client.get_all_pages(
        f"/v1/apps/{app_id}/customerReviews",
        params=params,
    )

    all_rows = flatten_reviews(raw_reviews, included)
    filtered_rows = filter_reviews(
        all_rows,
        unanswered_only=unanswered_only,
        max_rating=max_rating,
        territories=territories,
        since_dt=since_dt,
    )
    summary = summarize_reviews(filtered_rows)

    output_dir.mkdir(parents=True, exist_ok=True)
    backup_path = output_dir / "reviews_backup.json"
    csv_path = output_dir / "reviews_report.csv"

    backup_payload = {
        "fetched_at_utc": utc_now_iso(),
        "app_id": app_id,
        "filters": {
            "unanswered_only": unanswered_only,
            "max_rating": max_rating,
            "territories": sorted(territories) if territories else [],
            "since_utc": since_dt.isoformat().replace("+00:00", "Z") if since_dt else None,
            "sort": sort,
        },
        "total_fetched": len(raw_reviews),
        "total_filtered": len(filtered_rows),
        "reviews": raw_reviews,
        "included": included,
    }
    atomic_write_json(backup_path, backup_payload)
    write_reviews_csv(csv_path, filtered_rows)

    print("\n=== Customer Reviews Read-Only Summary ===")
    print(f"App ID          : {app_id}")
    print(f"Fetched Reviews : {len(all_rows)}")
    print(f"Matched Filter  : {summary['total']} (Answered={summary['answered']}, Unanswered={summary['unanswered']})")
    print(f"Average Rating  : {summary['average_rating']:.2f} / 5.00")
    print("Rating Distribution:")
    for star in (5, 4, 3, 2, 1):
        count = summary["rating_distribution"][star]
        print(f"  {star} star : {count}")
    if summary["territory_counts"]:
        print("Top Territories:")
        for terr, count in list(summary["territory_counts"].items())[:10]:
            print(f"  {terr:<6} : {count}")
    print(f"JSON Backup     : {backup_path}")
    print(f"CSV Report      : {csv_path}")
    print(f"HTTP Requests   : {client.format_request_counts()}")

    return {
        "app_id": app_id,
        "all_rows": all_rows,
        "filtered_rows": filtered_rows,
        "summary": summary,
        "backup_path": backup_path,
        "csv_path": csv_path,
    }


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Strictly read-only App Store Connect customer reviews fetcher and triage tool. "
            "Saves full raw JSON backup and filtered CSV report under data/customer_reviews/."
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
        help="Output directory for reviews_backup.json and reviews_report.csv (default: data/customer_reviews).",
    )
    parser.add_argument(
        "--unanswered-only",
        action="store_true",
        help="Keep only reviews that do not yet have a developer response.",
    )
    parser.add_argument(
        "--max-rating",
        type=int,
        choices=(1, 2, 3, 4, 5),
        default=None,
        help="Keep only reviews with rating <= N (e.g., 3 for negative/neutral reviews).",
    )
    parser.add_argument(
        "--territory",
        default=None,
        help="Optional ISO-3 territory code or comma-separated list (e.g., USA or USA,TUR).",
    )
    parser.add_argument(
        "--since",
        default=None,
        help="Optional ISO date/datetime filter (YYYY-MM-DD or ISO-8601 UTC).",
    )
    parser.add_argument(
        "--sort",
        default="-createdDate",
        help="App Store Connect API sort order (default: -createdDate).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    territories: set[str] | None = None
    if args.territory:
        territories = {tok.strip().upper() for tok in args.territory.split(",") if tok.strip()}

    since_dt = parse_since_utc(args.since) if args.since else None

    client = ASCClient.from_env(allow_mutations=False)
    app_id = resolve_app_id(client, args.app_id)
    fetch_reviews(
        client,
        app_id=app_id,
        output_dir=Path(args.output_dir),
        unanswered_only=bool(args.unanswered_only),
        max_rating=args.max_rating,
        territories=territories,
        since_dt=since_dt,
        sort=args.sort,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
