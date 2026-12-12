#!/usr/bin/env python3
"""Read-only post-apply 175-territory audit against the live App Store Connect API.

Strictly read-only (ASCClient allow_mutations=False -> 0 POST/PATCH/PUT/DELETE possible).
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from decimal import Decimal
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

from core.asc_client import ASCClient, ASCTokenManager  # noqa: E402
from update_asc_prices import (  # noqa: E402
    DEFAULT_DATA_DIR,
    PERIOD_TO_CSV_COL,
    TARGET_PERIODS,
    discover_app_and_subscriptions,
    format_ascii_table,
    load_config,
)

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

PROTECTED_MAJOR_STOREFRONTS: tuple[str, ...] = (
    "USA",
    "FRA",
    "GBR",
    "DEU",
    "CAN",
    "AUS",
    "CHE",
    "SAU",
    "ARE",
    "MEX",
    "BRA",
)


def fetch_live_prices_by_period(
    client: ASCClient,
    subscriptions: dict[str, Any],
) -> dict[str, dict[str, list[dict[str, Any]]]]:
    """Fetch all live subscriptionPrices records grouped by period -> territory."""
    live_by_period: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for period in TARGET_PERIODS:
        sub = subscriptions[period]
        data, included = client.get_all_pages(
            f"/v1/subscriptions/{sub.subscription_id}/prices",
            params={"include": "subscriptionPricePoint,territory", "limit": 200},
        )
        pp_by_id: dict[str, dict[str, Any]] = {}
        terr_curr: dict[str, str] = {}
        for inc in included:
            t = inc.get("type")
            iid = inc.get("id")
            attrs = inc.get("attributes") or {}
            if t == "subscriptionPricePoints" and iid:
                pp_by_id[iid] = attrs
            elif t == "territories" and iid and attrs.get("currency"):
                terr_curr[iid] = attrs["currency"]

        by_terr: dict[str, list[dict[str, Any]]] = {}
        for item in data:
            attrs = item.get("attributes") or {}
            rels = item.get("relationships") or {}
            terr_id = ((rels.get("territory") or {}).get("data") or {}).get("id")
            pp_id = ((rels.get("subscriptionPricePoint") or {}).get("data") or {}).get("id")
            pp_attrs = pp_by_id.get(pp_id or "", {})
            rec = {
                "price_id": item.get("id"),
                "territory": terr_id,
                "currency": terr_curr.get(terr_id or ""),
                "price_point_id": pp_id,
                "customer_price": pp_attrs.get("customerPrice"),
                "start_date": attrs.get("startDate"),
                "preserved": bool(attrs.get("preserved", False)),
            }
            if terr_id:
                by_terr.setdefault(terr_id, []).append(rec)

        live_by_period[period] = by_terr
    return live_by_period


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Strictly read-only 175-territory post-apply audit comparing live App Store Connect "
            "subscription prices against the pre-apply baseline, target CSV, and apply log."
        )
    )
    parser.add_argument(
        "--baseline",
        type=Path,
        default=DEFAULT_DATA_DIR / "backup_prices_baseline.json",
        help="Path to frozen pre-apply baseline JSON (default: data/pricing/backup_prices_baseline.json).",
    )
    parser.add_argument(
        "--csv",
        type=Path,
        default=DEFAULT_DATA_DIR / "prices_normalized.csv",
        help="Path to normalized target prices CSV (default: data/pricing/prices_normalized.csv).",
    )
    parser.add_argument(
        "--apply-log",
        type=Path,
        default=DEFAULT_DATA_DIR / "apply_log.csv",
        help="Path to apply log CSV (default: data/pricing/apply_log.csv).",
    )
    parser.add_argument(
        "--start-date",
        type=str,
        default=None,
        help="Expected scheduled startDate in YYYY-MM-DD format (default: START_DATE from .env).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    config = load_config()
    baseline_path: Path = args.baseline
    csv_path: Path = args.csv
    apply_log_path: Path = args.apply_log
    expected_start_date: str = args.start_date or config.start_date

    with baseline_path.open("r", encoding="utf-8") as f:
        baseline = json.load(f)
    with csv_path.open("r", encoding="utf-8", newline="") as f:
        csv_rows = list(csv.DictReader(f))
    csv_by_terr = {r["country_code"].strip().upper(): r for r in csv_rows}
    target_territories = set(csv_by_terr.keys())

    # Map latest SUCCESS row per (territory, period) from apply_log.csv
    apply_success_map: dict[tuple[str, str], dict[str, str]] = {}
    if apply_log_path.is_file():
        with apply_log_path.open("r", encoding="utf-8", newline="") as f:
            for r in csv.DictReader(f):
                if (r.get("result") or "").strip().upper() == "SUCCESS":
                    apply_success_map[(r["territory"].strip().upper(), r["period"].strip().upper())] = r

    tm = ASCTokenManager(config.issuer_id, config.key_id, config.key_path)
    # Strictly read-only client: allow_mutations=False
    client = ASCClient(tm, allow_mutations=False, max_retries=3)

    _, subscriptions = discover_app_and_subscriptions(client, config.bundle_id)
    print("\n[AUDIT] Fetching live subscription prices across all 175 territories (GET only) ...")
    live_by_period = fetch_live_prices_by_period(client, subscriptions)

    all_baseline_territories = set(baseline["subscriptions"]["ONE_MONTH"]["current_prices"].keys())
    untouched_territories = sorted(all_baseline_territories - target_territories)

    # Check A & B: target territories
    changing_total = 0
    changing_exact_ok = 0
    unchanged_total = 0
    unchanged_ok = 0

    increase_total = 0
    increase_preserve_live_ok = 0
    increase_preserve_log_ok = 0
    increase_entries: list[str] = []

    decrease_total = 0
    decrease_preserve_live_ok = 0
    decrease_preserve_log_ok = 0

    issues_a: list[str] = []
    issues_b: list[str] = []

    for terr in sorted(target_territories):
        csv_row = csv_by_terr[terr]
        for period in TARGET_PERIODS:
            csv_col = PERIOD_TO_CSV_COL[period]
            target_dec = Decimal(csv_row[csv_col].strip())
            base_entry = baseline["subscriptions"][period]["current_prices"][terr]
            base_dec = Decimal(base_entry["customer_price"])

            live_recs = live_by_period[period].get(terr, [])
            base_recs = [r for r in live_recs if r["start_date"] is None]
            sched_recs = [r for r in live_recs if r["start_date"] is not None]

            if target_dec == base_dec:
                unchanged_total += 1
                if len(sched_recs) == 0 and len(base_recs) == 1 and Decimal(base_recs[0]["customer_price"]) == target_dec:
                    unchanged_ok += 1
                else:
                    issues_a.append(
                        f"UNCHANGED mismatch {terr} {period}: base={base_recs}, sched={sched_recs}"
                    )
                continue

            changing_total += 1
            matching_sched = [r for r in sched_recs if r["start_date"] == expected_start_date]
            if len(matching_sched) != 1:
                issues_a.append(
                    f"Missing/multiple startDate={expected_start_date} for {terr} {period}: sched={sched_recs}"
                )
            else:
                live_sched_dec = Decimal(matching_sched[0]["customer_price"])
                if live_sched_dec == target_dec:
                    changing_exact_ok += 1
                else:
                    issues_a.append(
                        f"Price mismatch {terr} {period}: live={live_sched_dec} vs csv={target_dec}"
                    )

            # Check B: preserveCurrentPrice direction
            live_base_preserved = any(r["preserved"] for r in base_recs)
            log_row = apply_success_map.get((terr, period))
            log_preserve = (log_row or {}).get("preserve_current_price", "")

            if target_dec > base_dec:
                increase_total += 1
                increase_entries.append(f"{terr}:{period}")
                expected_inc_preserve = bool(config.preserve_current_price)
                if live_base_preserved == expected_inc_preserve:
                    increase_preserve_live_ok += 1
                else:
                    issues_b.append(
                        f"INCREASE base preserved!={expected_inc_preserve} in Apple live for {terr} {period}: base_recs={base_recs}"
                    )
                expected_log_str = "true" if expected_inc_preserve else "false"
                if log_preserve == expected_log_str:
                    increase_preserve_log_ok += 1
                else:
                    issues_b.append(
                        f"INCREASE apply_log preserve_current_price!={expected_log_str} for {terr} {period}: got {log_preserve!r}"
                    )
            else:
                decrease_total += 1
                if not live_base_preserved:
                    decrease_preserve_live_ok += 1
                else:
                    issues_b.append(
                        f"DECREASE base preserved!=False in Apple live for {terr} {period}: base_recs={base_recs}"
                    )
                if log_preserve == "false":
                    decrease_preserve_log_ok += 1
                else:
                    issues_b.append(
                        f"DECREASE apply_log preserve_current_price!=false for {terr} {period}: got {log_preserve!r}"
                    )

    # Check C: untouched territories
    untouched_pairs_total = 0
    untouched_zero_sched = 0
    untouched_exact_price_ok = 0
    untouched_exact_ppid_ok = 0
    untouched_preserved_false_ok = 0
    issues_c: list[str] = []

    for terr in untouched_territories:
        for period in TARGET_PERIODS:
            untouched_pairs_total += 1
            base_entry = baseline["subscriptions"][period]["current_prices"][terr]
            live_recs = live_by_period[period].get(terr, [])
            sched_recs = [r for r in live_recs if r["start_date"] is not None]
            base_recs = [r for r in live_recs if r["start_date"] is None]

            if len(sched_recs) == 0:
                untouched_zero_sched += 1
            else:
                issues_c.append(f"UNTOUCHED {terr} {period} has scheduled change: {sched_recs}")

            if all(not r["preserved"] for r in live_recs):
                untouched_preserved_false_ok += 1
            else:
                issues_c.append(f"UNTOUCHED {terr} {period} has preserved=True: {live_recs}")

            if len(base_recs) == 1:
                live_price = base_recs[0]["customer_price"]
                live_ppid = base_recs[0]["price_point_id"]
                if Decimal(live_price) == Decimal(base_entry["customer_price"]):
                    untouched_exact_price_ok += 1
                else:
                    issues_c.append(
                        f"UNTOUCHED {terr} {period} price changed: baseline={base_entry['customer_price']} live={live_price}"
                    )
                if live_ppid == base_entry["price_point_id"]:
                    untouched_exact_ppid_ok += 1
                else:
                    issues_c.append(
                        f"UNTOUCHED {terr} {period} pricePointId changed: baseline={base_entry['price_point_id']} live={live_ppid}"
                    )
            else:
                issues_c.append(f"UNTOUCHED {terr} {period} unexpected base_recs count: {base_recs}")

    print("\n================ POST-APPLY 175-TERRITORY AUDIT ================")
    print(f"Total App Store territories : {len(all_baseline_territories)}")
    print(f"Target CSV territories      : {len(target_territories)}")
    print(f"Untouched territories       : {len(untouched_territories)}")
    print(f"Audit HTTP requests         : {client.format_request_counts()}")
    print("----------------------------------------------------------------")
    print(f"[Check A] {len(target_territories)} Target Territories (startDate={expected_start_date} & exact match):")
    print(f"  Changing rows verified    : {changing_exact_ok}/{changing_total}")
    print(f"  UNCHANGED rows verified   : {unchanged_ok}/{unchanged_total}")
    print(f"  Status A                  : {'PASS' if not issues_a else f'FAIL ({len(issues_a)} issues)'}")
    print("----------------------------------------------------------------")
    print("[Check B] preserveCurrentPrice Direction (Live Apple + apply_log.csv):")
    print(
        f"  Increases ({increase_total}) : live verified {increase_preserve_live_ok}/{increase_total} | "
        f"apply_log verified {increase_preserve_log_ok}/{increase_total}"
    )
    print(
        f"    Increase territories    : {', '.join(sorted({x.split(':')[0] for x in increase_entries})) or 'None'}"
    )
    print(
        f"  Decreases ({decrease_total}) : live preserved=False {decrease_preserve_live_ok}/{decrease_total} | "
        f"apply_log false {decrease_preserve_log_ok}/{decrease_total}"
    )
    print(f"  Status B                  : {'PASS' if not issues_b else f'FAIL ({len(issues_b)} issues)'}")
    print("----------------------------------------------------------------")
    print(f"[Check C] {len(untouched_territories)} Untouched Territories ({untouched_pairs_total} pairs):")
    print(f"  Zero scheduled changes    : {untouched_zero_sched}/{untouched_pairs_total}")
    print(f"  Preserved=False intact    : {untouched_preserved_false_ok}/{untouched_pairs_total}")
    print(f"  Identical customerPrice   : {untouched_exact_price_ok}/{untouched_pairs_total}")
    print(f"  Identical pricePointId    : {untouched_exact_ppid_ok}/{untouched_pairs_total}")
    print(f"  Status C                  : {'PASS' if not issues_c else f'FAIL ({len(issues_c)} issues)'}")
    print("================================================================")

    # Protected major storefronts summary table (for those present in untouched_territories)
    untouched_set = set(untouched_territories)
    protected_present = [t for t in PROTECTED_MAJOR_STOREFRONTS if t in untouched_set]
    if protected_present:
        prot_rows: list[list[str]] = []
        for terr in protected_present:
            curr = baseline["subscriptions"]["ONE_MONTH"]["current_prices"][terr]["currency"]
            row_cells = [terr, curr]
            total_sched_for_terr = 0
            all_match = True
            for period in TARGET_PERIODS:
                base_p = baseline["subscriptions"][period]["current_prices"][terr]["customer_price"]
                live_recs = live_by_period[period].get(terr, [])
                sched_cnt = sum(1 for r in live_recs if r["start_date"] is not None)
                total_sched_for_terr += sched_cnt
                live_base = [r for r in live_recs if r["start_date"] is None]
                live_p = live_base[0]["customer_price"] if live_base else "N/A"
                if live_p != base_p:
                    all_match = False
                row_cells.append(f"{live_p}")
            row_cells.append(str(total_sched_for_terr))
            row_cells.append("INTACT" if (all_match and total_sched_for_terr == 0) else "CHANGED!")
            prot_rows.append(row_cells)

        print(f"\nProtected Major Storefronts ({len(protected_present)}/{len(untouched_territories)} untouched territories):")
        print(
            format_ascii_table(
                ["territory", "currency", "ONE_MONTH", "THREE_MONTHS", "ONE_YEAR", "scheduled", "audit"],
                prot_rows,
            )
        )

    if issues_a or issues_b or issues_c:
        print("\nDISCREPANCIES DETECTED:")
        for tag, lst in (("A", issues_a), ("B", issues_b), ("C", issues_c)):
            for msg in lst[:30]:
                print(f"  [{tag}] {msg}")
            if len(lst) > 30:
                print(f"  [{tag}] ... and {len(lst) - 30} more")
        return 1

    print("\n[ALL CHECKS PASSED] 175-territory post-apply audit succeeded with ZERO discrepancies and ZERO mutations.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
