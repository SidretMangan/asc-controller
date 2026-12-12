#!/usr/bin/env python3
"""Strictly read-only App Store Connect Sales & Trends / Subscription Reports exporter.

Uses core.asc_client.ASCClient(allow_mutations=False) (POST=0, PATCH=0, DELETE=0).
Downloads gzipped reports from GET /v1/salesReports (Accept: application/a-gzip),
decompresses safely with a byte-size guard, and saves TSV files idempotently under
data/analytics_reports/sales/.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from datetime import date, datetime, timedelta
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
from manage_analytics_reports import (  # noqa: E402
    DEFAULT_MAX_DECOMPRESSED_MB,
    resolve_safe_output_path,
    safe_gzip_decompress,
)

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

DEFAULT_SALES_OUTPUT_DIR = CORE_REPO_ROOT / "data" / "analytics_reports" / "sales"
MAX_DATE_RANGE_ITEMS = 366

REPORT_TYPES: tuple[str, ...] = (
    "SALES",
    "SUBSCRIPTION",
    "SUBSCRIPTION_EVENT",
    "SUBSCRIBER",
    "PRE_ORDER",
    "NEWSSTAND",
    "SUBSCRIPTION_OFFER_CODE_REDEMPTION",
)
REPORT_SUBTYPES: tuple[str, ...] = (
    "SUMMARY",
    "DETAILED",
    "SUMMARY_INSTALL_TYPE",
    "SUMMARY_TERRITORY",
    "SUMMARY_CHANNEL",
)
FREQUENCIES: tuple[str, ...] = ("DAILY", "WEEKLY", "MONTHLY", "YEARLY")
DEFAULT_SUBTYPE_BY_TYPE: dict[str, str] = {
    "SUBSCRIBER": "DETAILED",
}

DIGITS_RE = re.compile(r"^\d+$")
YYYY_MM_DD_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
YYYY_MM_RE = re.compile(r"^\d{4}-\d{2}$")
YYYY_RE = re.compile(r"^\d{4}$")


def resolve_vendor_number(explicit_vendor: str | None = None, *, env_path: Path | None = None) -> str:
    """Resolve numeric Apple Vendor Number from CLI argument or ASC_VENDOR_NUMBER in `.env`."""
    if explicit_vendor is not None and explicit_vendor.strip():
        vendor = explicit_vendor.strip()
    else:
        dotenv_file = env_path or (CORE_REPO_ROOT / ".env")
        if dotenv_file.exists():
            load_dotenv(dotenv_path=dotenv_file, override=False)
        vendor = (os.getenv("ASC_VENDOR_NUMBER") or "").strip()

    if not vendor:
        raise ValueError(
            "Missing Apple Vendor Number: pass --vendor-number or set ASC_VENDOR_NUMBER in .env."
        )
    if not DIGITS_RE.match(vendor):
        raise ValueError(f"Vendor number must contain digits only (got {vendor!r}).")
    return vendor


def validate_report_date(date_str: str, frequency: str) -> str:
    """Validate Apple Sales reportDate format against frequency."""
    freq = frequency.strip().upper()
    if freq not in FREQUENCIES:
        raise ValueError(f"Unsupported frequency {frequency!r}; expected one of {FREQUENCIES}.")
    val = str(date_str or "").strip()
    if freq in ("DAILY", "WEEKLY"):
        if not YYYY_MM_DD_RE.match(val):
            raise ValueError(f"{freq} reportDate must be YYYY-MM-DD (got {date_str!r}).")
        datetime.strptime(val, "%Y-%m-%d")
        return val
    if freq == "MONTHLY":
        if not YYYY_MM_RE.match(val):
            raise ValueError(f"MONTHLY reportDate must be YYYY-MM (got {date_str!r}).")
        datetime.strptime(val + "-01", "%Y-%m-%d")
        return val
    if not YYYY_RE.match(val):
        raise ValueError(f"YEARLY reportDate must be YYYY (got {date_str!r}).")
    year = int(val)
    if year < 2008 or year > 2100:
        raise ValueError(f"YEARLY reportDate out of expected range: {year}")
    return val


def expand_date_range(start_str: str, end_str: str, frequency: str) -> list[str]:
    """Expand an inclusive reportDate range matching the given frequency."""
    freq = frequency.strip().upper()
    start_val = validate_report_date(start_str, freq)
    end_val = validate_report_date(end_str, freq)

    dates: list[str] = []
    if freq in ("DAILY", "WEEKLY"):
        step_days = 1 if freq == "DAILY" else 7
        cur = date.fromisoformat(start_val)
        end = date.fromisoformat(end_val)
        if cur > end:
            raise ValueError(f"Start date {start_val} is after end date {end_val}.")
        while cur <= end:
            dates.append(cur.isoformat())
            if len(dates) > MAX_DATE_RANGE_ITEMS:
                raise ValueError(f"Date range exceeds safety cap of {MAX_DATE_RANGE_ITEMS} reports.")
            cur += timedelta(days=step_days)
        return dates

    if freq == "MONTHLY":
        sy, sm = (int(x) for x in start_val.split("-"))
        ey, em = (int(x) for x in end_val.split("-"))
        if (sy, sm) > (ey, em):
            raise ValueError(f"Start month {start_val} is after end month {end_val}.")
        y, m = sy, sm
        while (y, m) <= (ey, em):
            dates.append(f"{y:04d}-{m:02d}")
            if len(dates) > MAX_DATE_RANGE_ITEMS:
                raise ValueError(f"Date range exceeds safety cap of {MAX_DATE_RANGE_ITEMS} reports.")
            m += 1
            if m > 12:
                m = 1
                y += 1
        return dates

    sy_int = int(start_val)
    ey_int = int(end_val)
    if sy_int > ey_int:
        raise ValueError(f"Start year {start_val} is after end year {end_val}.")
    for y in range(sy_int, ey_int + 1):
        dates.append(f"{y:04d}")
    return dates


def build_sales_report_params(
    *,
    vendor_number: str,
    report_type: str,
    report_subtype: str | None,
    frequency: str,
    report_date: str,
    version: str | None = None,
) -> dict[str, str]:
    """Construct validated query parameters for GET /v1/salesReports."""
    rtype = report_type.strip().upper()
    if rtype not in REPORT_TYPES:
        raise ValueError(f"Unsupported reportType {report_type!r}; expected one of {REPORT_TYPES}.")
    subtype = (report_subtype or DEFAULT_SUBTYPE_BY_TYPE.get(rtype, "SUMMARY")).strip().upper()
    if subtype not in REPORT_SUBTYPES:
        raise ValueError(f"Unsupported reportSubType {subtype!r}; expected one of {REPORT_SUBTYPES}.")
    freq = frequency.strip().upper()
    valid_date = validate_report_date(report_date, freq)

    params = {
        "filter[vendorNumber]": resolve_vendor_number(vendor_number),
        "filter[reportType]": rtype,
        "filter[reportSubType]": subtype,
        "filter[frequency]": freq,
        "filter[reportDate]": valid_date,
    }
    if version and version.strip():
        params["filter[version]"] = version.strip()
    return params


def download_sales_reports(
    client: ASCClient,
    *,
    vendor_number: str,
    report_type: str = "SALES",
    report_subtype: str | None = None,
    frequency: str = "DAILY",
    dates: list[str],
    output_dir: Path = DEFAULT_SALES_OUTPUT_DIR,
    version: str | None = None,
    max_decompressed_bytes: int = DEFAULT_MAX_DECOMPRESSED_MB * 1024 * 1024,
    overwrite: bool = False,
) -> tuple[int, dict[str, int]]:
    """Download and decompress Sales & Trends reports (strictly read-only)."""
    if client.allow_mutations:
        raise RuntimeError(
            "Safety violation: download_sales_reports requires a read-only ASCClient (allow_mutations=False)."
        )
    if not dates:
        raise ValueError("At least one report date is required.")

    valid_vendor = resolve_vendor_number(vendor_number)
    rtype = report_type.strip().upper()
    subtype = (report_subtype or DEFAULT_SUBTYPE_BY_TYPE.get(rtype, "SUMMARY")).strip().upper()
    freq = frequency.strip().upper()

    # Validate all dates before making any HTTP calls.
    validated_dates = [validate_report_date(d, freq) for d in dates]

    stats: dict[str, int] = {
        "DOWNLOADED": 0,
        "SKIPPED_EXISTS": 0,
        "NO_DATA_404": 0,
        "FAILED": 0,
    }

    output_dir.mkdir(parents=True, exist_ok=True)

    for rep_date in validated_dates:
        out_path = resolve_safe_output_path(
            output_dir,
            rtype.lower(),
            freq.lower(),
            f"{rtype}_{subtype}_{freq}_{rep_date}.tsv",
        )
        if out_path.is_file() and not overwrite:
            stats["SKIPPED_EXISTS"] += 1
            print(f"  [SKIPPED_EXISTS] {rep_date} -> {out_path}")
            continue

        params = build_sales_report_params(
            vendor_number=valid_vendor,
            report_type=rtype,
            report_subtype=subtype,
            frequency=freq,
            report_date=rep_date,
            version=version,
        )

        try:
            gz_bytes = client.get_binary(
                "/v1/salesReports",
                params=params,
                accept="application/a-gzip",
            )
            tsv_bytes = safe_gzip_decompress(gz_bytes, max_bytes=max_decompressed_bytes)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = out_path.with_suffix(".tsv.tmp")
            tmp_path.write_bytes(tsv_bytes)
            os.replace(tmp_path, out_path)
            stats["DOWNLOADED"] += 1
            print(f"  [DOWNLOADED] {rep_date} ({len(tsv_bytes)} bytes) -> {out_path}")
        except ASCHTTPStatusError as exc:
            if exc.status_code == 404:
                stats["NO_DATA_404"] += 1
                print(f"  [NO_DATA_404] {rep_date}: no report data available for this period.")
            else:
                stats["FAILED"] += 1
                print(f"  [FAILED] {rep_date}: {exc}")
        except Exception as exc:
            stats["FAILED"] += 1
            print(f"  [FAILED] {rep_date}: {exc}")

    print("\n=== Sales & Trends Reports Summary ===")
    print(
        f"DOWNLOADED={stats['DOWNLOADED']} | SKIPPED_EXISTS={stats['SKIPPED_EXISTS']} | "
        f"NO_DATA_404={stats['NO_DATA_404']} | FAILED={stats['FAILED']}"
    )
    print(f"HTTP Requests: {client.format_request_counts()}")
    return (0 if stats["FAILED"] == 0 else 1), stats


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Strictly read-only App Store Connect Sales & Trends / Subscription Reports downloader. "
            "Decompresses gzip TSV reports into data/analytics_reports/sales/."
        )
    )
    parser.add_argument(
        "--vendor-number",
        default=None,
        help="Numeric Apple Vendor Number (defaults to ASC_VENDOR_NUMBER from .env).",
    )
    parser.add_argument(
        "--report-type",
        default="SALES",
        choices=REPORT_TYPES,
        help="Report type (default: SALES).",
    )
    parser.add_argument(
        "--report-subtype",
        default=None,
        choices=REPORT_SUBTYPES,
        help="Optional reportSubType (defaults to DETAILED for SUBSCRIBER, SUMMARY otherwise).",
    )
    parser.add_argument(
        "--frequency",
        default="DAILY",
        choices=FREQUENCIES,
        help="Report frequency (default: DAILY).",
    )
    parser.add_argument(
        "--version",
        default=None,
        help="Optional Apple report version string (e.g., 1_0 or 1_3).",
    )
    date_group = parser.add_mutually_exclusive_group(required=True)
    date_group.add_argument(
        "--date",
        default=None,
        help="Single reportDate (YYYY-MM-DD for DAILY/WEEKLY, YYYY-MM for MONTHLY, YYYY for YEARLY).",
    )
    date_group.add_argument(
        "--date-range",
        nargs=2,
        metavar=("START", "END"),
        default=None,
        help="Inclusive reportDate range matching --frequency format.",
    )
    parser.add_argument(
        "--output-dir",
        default=str(DEFAULT_SALES_OUTPUT_DIR),
        help="Output directory for decompressed TSV files (default: data/analytics_reports/sales).",
    )
    parser.add_argument(
        "--max-decompressed-mb",
        type=int,
        default=DEFAULT_MAX_DECOMPRESSED_MB,
        help="Maximum decompressed size per report in MB (gzip bomb guard, default: 100).",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Overwrite existing local TSV files (default: skip existing idempotently).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    vendor = resolve_vendor_number(args.vendor_number)
    if args.date:
        dates = [validate_report_date(args.date, args.frequency)]
    else:
        dates = expand_date_range(args.date_range[0], args.date_range[1], args.frequency)

    client = ASCClient.from_env(allow_mutations=False)
    code, _ = download_sales_reports(
        client,
        vendor_number=vendor,
        report_type=args.report_type,
        report_subtype=args.report_subtype,
        frequency=args.frequency,
        dates=dates,
        output_dir=Path(args.output_dir),
        version=args.version,
        max_decompressed_bytes=max(1, int(args.max_decompressed_mb)) * 1024 * 1024,
        overwrite=bool(args.overwrite),
    )
    return code


if __name__ == "__main__":
    raise SystemExit(main())
