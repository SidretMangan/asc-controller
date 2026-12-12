#!/usr/bin/env python3
"""Analyze and normalize subscription prices CSV for App Store Connect."""

from __future__ import annotations

import argparse
import csv
import re
import sys
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import pycountry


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

from core.asc_client import REPO_ROOT as CORE_REPO_ROOT  # noqa: E402

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

DEFAULT_DATA_DIR = CORE_REPO_ROOT / "data" / "pricing"
REQUIRED_COLUMNS = ("country_code", "currency", "monthly", "three_month", "annual")
PRICE_COLUMNS = ("monthly", "three_month", "annual")

# App Store Connect uses user-assigned ISO-like territory codes not in pycountry.
APPLE_SPECIAL_TERRITORIES: dict[str, str] = {
    "XK": "XKS",
    "XKS": "XKS",
}

NON_NUMERIC_SYMBOL_RE = re.compile(r"[^\d,.\-]")


def detect_encoding_and_read(path: Path) -> tuple[str, str, bool]:
    """Read raw bytes and detect encoding and UTF-8 BOM presence."""
    raw = path.read_bytes()
    has_bom = raw.startswith(b"\xef\xbb\xbf")
    if has_bom:
        return raw.decode("utf-8-sig"), "utf-8-sig", True

    for enc in ("utf-8", "cp1252", "latin-1"):
        try:
            return raw.decode(enc), enc, False
        except UnicodeDecodeError:
            continue
    raise UnicodeDecodeError("unknown", raw, 0, len(raw), "Could not decode CSV file")


def normalize_country_code(raw: str) -> tuple[str, bool]:
    """Normalize a 2-letter (ISO-2) or 3-letter (ISO-3) country code to Apple ISO-3.

    Returns (iso3_code, was_converted_from_iso2).
    """
    code = raw.strip().upper()
    if len(code) == 2:
        if code in APPLE_SPECIAL_TERRITORIES:
            return APPLE_SPECIAL_TERRITORIES[code], True
        country = pycountry.countries.get(alpha_2=code)
        if country is None:
            raise ValueError(f"Unknown ISO-2 country code: {raw!r}")
        return country.alpha_3, True

    if len(code) == 3:
        if code in APPLE_SPECIAL_TERRITORIES:
            return APPLE_SPECIAL_TERRITORIES[code], False
        country = pycountry.countries.get(alpha_3=code)
        if country is None:
            raise ValueError(f"Unknown ISO-3 country code: {raw!r}")
        return code, False

    raise ValueError(f"Invalid country code length (expected 2 or 3): {raw!r}")


def clean_price(raw: str) -> tuple[str, list[str], str]:
    """Clean currency symbols/formatting from a price string and return normalized decimal.

    Returns (normalized_price_str, stripped_symbols, decimal_format_kind).
    """
    text = raw.strip()
    if not text:
        raise ValueError("Empty price value")

    symbols_found = sorted(set(NON_NUMERIC_SYMBOL_RE.findall(text.replace(" ", ""))))
    cleaned = NON_NUMERIC_SYMBOL_RE.sub("", text)
    if not cleaned:
        raise ValueError(f"No numeric digits found in price: {raw!r}")

    has_comma = "," in cleaned
    has_dot = "." in cleaned

    if has_comma and has_dot:
        last_comma = cleaned.rfind(",")
        last_dot = cleaned.rfind(".")
        if last_comma > last_dot:
            # European format like 1.234,56
            decimal_kind = "comma_decimal_with_dot_thousands"
            cleaned = cleaned.replace(".", "").replace(",", ".")
        else:
            # US/UK format like 1,234.56
            decimal_kind = "dot_decimal_with_comma_thousands"
            cleaned = cleaned.replace(",", "")
    elif has_comma:
        parts = cleaned.split(",")
        if len(parts) == 2 and 1 <= len(parts[1]) <= 2:
            decimal_kind = "comma_decimal"
            cleaned = cleaned.replace(",", ".")
        else:
            decimal_kind = "comma_thousands_integer"
            cleaned = cleaned.replace(",", "")
    elif has_dot:
        decimal_kind = "dot_decimal"
    else:
        decimal_kind = "integer"

    try:
        value = Decimal(cleaned)
    except InvalidOperation as exc:
        raise ValueError(f"Invalid numeric price {raw!r} -> {cleaned!r}") from exc

    if value <= 0:
        raise ValueError(f"Price must be > 0, got {raw!r}")

    # Preserve clean fixed-point string without scientific notation.
    normalized = format(value, "f")
    return normalized, symbols_found, decimal_kind


def normalize_csv(input_path: Path, output_path: Path) -> dict[str, Any]:
    """Inspect, validate, and normalize prices CSV to Apple ISO-3 format."""
    content, detected_encoding, has_bom = detect_encoding_and_read(input_path)
    lines = content.splitlines()
    if not lines:
        raise ValueError(f"CSV file is empty: {input_path}")

    reader = csv.DictReader(lines)
    if reader.fieldnames is None:
        raise ValueError("CSV file has no header row")

    original_headers = list(reader.fieldnames)
    header_map = {h.strip().lower(): h for h in original_headers}
    missing_cols = [col for col in REQUIRED_COLUMNS if col not in header_map]
    if missing_cols:
        raise ValueError(
            f"Missing required CSV columns: {missing_cols}. Found: {original_headers}"
        )

    normalized_rows: list[dict[str, str]] = []
    seen_codes: set[str] = set()
    iso2_conversions: list[tuple[str, str]] = []
    special_territories: list[str] = []
    currency_symbols_in_prices: set[str] = set()
    decimal_formats: set[str] = set()
    currencies: set[str] = set()

    for line_no, row in enumerate(reader, start=2):
        raw_country = (row.get(header_map["country_code"]) or "").strip()
        raw_currency = (row.get(header_map["currency"]) or "").strip().upper()

        if not raw_country and not raw_currency:
            continue  # Skip empty trailing lines if any

        iso3, was_iso2 = normalize_country_code(raw_country)
        if was_iso2:
            iso2_conversions.append((raw_country.upper(), iso3))
        if iso3 in APPLE_SPECIAL_TERRITORIES.values() and pycountry.countries.get(alpha_3=iso3) is None:
            special_territories.append(iso3)

        if iso3 in seen_codes:
            raise ValueError(f"Duplicate territory code {iso3!r} at CSV line {line_no}")
        seen_codes.add(iso3)

        if not re.fullmatch(r"[A-Z]{3}", raw_currency):
            raise ValueError(
                f"Invalid 3-letter currency code {raw_currency!r} for {iso3} at line {line_no}"
            )
        currencies.add(raw_currency)

        cleaned_row: dict[str, str] = {
            "country_code": iso3,
            "currency": raw_currency,
        }
        for col in PRICE_COLUMNS:
            raw_val = row.get(header_map[col]) or ""
            norm_val, symbols, dec_kind = clean_price(raw_val)
            currency_symbols_in_prices.update(symbols)
            decimal_formats.add(dec_kind)
            cleaned_row[col] = norm_val

        normalized_rows.append(cleaned_row)

    # Write clean UTF-8 (no BOM), LF line endings
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8", newline="\n") as f:
        writer = csv.DictWriter(f, fieldnames=list(REQUIRED_COLUMNS), lineterminator="\n")
        writer.writeheader()
        writer.writerows(normalized_rows)

    summary: dict[str, Any] = {
        "input_path": str(input_path),
        "output_path": str(output_path),
        "detected_encoding": detected_encoding,
        "has_bom": has_bom,
        "original_headers": original_headers,
        "total_countries": len(normalized_rows),
        "distinct_currencies": sorted(currencies),
        "currency_symbols_in_prices": sorted(currency_symbols_in_prices),
        "decimal_formats": sorted(decimal_formats),
        "iso2_conversions_count": len(iso2_conversions),
        "iso2_conversions_sample": iso2_conversions[:10],
        "special_apple_territories": sorted(set(special_territories)),
        "first_5_rows": normalized_rows[:5],
    }
    return summary


def print_summary(summary: dict[str, Any]) -> None:
    print("=== CSV ANALYSIS & NORMALIZATION ===")
    print(f"Input file            : {summary['input_path']}")
    print(f"Output file           : {summary['output_path']}")
    print(f"Detected encoding     : {summary['detected_encoding']} (BOM: {summary['has_bom']})")
    print(f"Columns               : {', '.join(summary['original_headers'])}")
    print(f"Currency symbols found: {summary['currency_symbols_in_prices'] or 'None (clean numeric cells)'}")
    print(f"Decimal formats found : {', '.join(summary['decimal_formats'])}")
    print(f"Distinct currencies   : {len(summary['distinct_currencies'])} ({', '.join(summary['distinct_currencies'])})")
    print(f"ISO-2 -> ISO-3 conv.  : {summary['iso2_conversions_count']}")
    if summary["special_apple_territories"]:
        print(f"Apple special codes   : {', '.join(summary['special_apple_territories'])} (preserved)")
    print(f"Total countries       : {summary['total_countries']}")
    print("\nFirst 5 rows of prices_normalized.csv:")
    print(",".join(REQUIRED_COLUMNS))
    for r in summary["first_5_rows"]:
        print(",".join(r[c] for c in REQUIRED_COLUMNS))


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Normalize prices CSV for App Store Connect.")
    parser.add_argument(
        "--input",
        type=Path,
        default=DEFAULT_DATA_DIR / "prices.csv",
        help="Input CSV path (default: data/pricing/prices.csv)",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_DATA_DIR / "prices_normalized.csv",
        help="Output normalized CSV path (default: data/pricing/prices_normalized.csv)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    summary = normalize_csv(args.input, args.output)
    print_summary(summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
