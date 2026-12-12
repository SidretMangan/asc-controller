#!/usr/bin/env python3
"""Safe, idempotent App Store Connect bulk subscription price updater.

Default mode is --dry-run (strictly read-only GET requests).
Mutating POST/PATCH/PUT/DELETE requests are blocked inside core.asc_client.ASCClient
unless --apply is explicitly passed.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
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
    ASCTokenManager,
    REPO_ROOT as CORE_REPO_ROOT,
    extract_apple_error,
    load_asc_credentials,
)
from normalize_csv import normalize_country_code  # noqa: E402

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

DEFAULT_DATA_DIR = CORE_REPO_ROOT / "data" / "pricing"

PERIOD_TO_CSV_COL: dict[str, str] = {
    "ONE_MONTH": "monthly",
    "THREE_MONTHS": "three_month",
    "ONE_YEAR": "annual",
}
TARGET_PERIODS: tuple[str, ...] = ("ONE_MONTH", "THREE_MONTHS", "ONE_YEAR")

PREFERRED_ACTIVE_STATES: tuple[str, ...] = (
    "APPROVED",
    "READY_TO_SUBMIT",
    "WAITING_FOR_REVIEW",
    "IN_REVIEW",
    "MISSING_METADATA",
    "DEVELOPER_ACTION_NEEDED",
)
REMOVED_STATES: set[str] = {"DEVELOPER_REMOVED_FROM_SALE", "REMOVED_FROM_SALE"}

DRY_RUN_HEADERS: list[str] = [
    "territory",
    "currency",
    "period",
    "current_price",
    "csv_target",
    "matched_apple_price",
    "diff_pct",
    "has_scheduled_conflict",
    "status",
]

APPLY_LOG_HEADERS: list[str] = [
    "timestamp_utc",
    "territory",
    "period",
    "subscription_id",
    "price_point_id",
    "currency",
    "csv_target",
    "matched_apple_price",
    "start_date",
    "preserve_current_price",
    "http_status",
    "result",
    "detail",
]


@dataclass(frozen=True)
class AppConfig:
    issuer_id: str
    key_id: str
    key_path: Path
    bundle_id: str
    start_date: str
    preserve_current_price: bool


@dataclass(frozen=True)
class SubscriptionInfo:
    subscription_id: str
    period: str
    product_id: str
    name: str
    state: str
    group_id: str
    group_name: str


@dataclass(frozen=True)
class PlanRow:
    territory: str
    csv_currency: str
    apple_currency: str | None
    period: str
    subscription_id: str
    current_price: str | None
    csv_target: Decimal
    csv_target_str: str
    matched_price_point_id: str | None
    matched_apple_price: Decimal | None
    matched_apple_price_str: str
    diff_pct: Decimal | None
    diff_pct_str: str
    has_scheduled_conflict: bool
    currency_mismatch: bool
    diff_gt_3pct: bool
    no_price_points: bool
    already_at_target: bool
    price_direction: str
    effective_preserve: bool
    status: str


def resolve_price_direction_and_preserve(
    current_price: str | None,
    matched_apple_price: Decimal | None,
    config_preserve: bool,
) -> tuple[str, bool]:
    """Determine price change direction and row-level preserveCurrentPrice flag.

    - Price increase (matched > current) and PRESERVE_CURRENT_PRICE=True -> True
    - Price decrease (matched < current) -> False
    - Unchanged or unknown -> False
    """
    if current_price is None or matched_apple_price is None:
        return "UNKNOWN", False
    curr_dec = Decimal(current_price)
    if matched_apple_price > curr_dec:
        return "INCREASE", bool(config_preserve)
    if matched_apple_price < curr_dec:
        return "DECREASE", False
    return "UNCHANGED", False


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_bool_strict(value: str, env_name: str) -> bool:
    norm = value.strip().lower()
    if norm == "true":
        return True
    if norm == "false":
        return False
    raise ValueError(f"Invalid boolean value for {env_name}: {value!r} (expected 'true' or 'false')")


def load_config(env_path: Path | None = None) -> AppConfig:
    dotenv_file = env_path or (CORE_REPO_ROOT / ".env")
    if dotenv_file.exists():
        load_dotenv(dotenv_path=dotenv_file, override=False)

    creds = load_asc_credentials(env_path=dotenv_file)

    def require_env(name: str) -> str:
        val = (os.getenv(name) or "").strip()
        if not val:
            raise ValueError(f"Missing required environment variable: {name}")
        return val

    bundle_id = require_env("ASC_BUNDLE_ID")
    start_date = require_env("START_DATE")
    preserve_raw = require_env("PRESERVE_CURRENT_PRICE")

    # Validate START_DATE format YYYY-MM-DD
    try:
        date.fromisoformat(start_date)
    except ValueError as exc:
        raise ValueError(f"Invalid START_DATE (expected YYYY-MM-DD): {start_date!r}") from exc

    preserve_current_price = parse_bool_strict(preserve_raw, "PRESERVE_CURRENT_PRICE")

    return AppConfig(
        issuer_id=creds.issuer_id,
        key_id=creds.key_id,
        key_path=creds.key_path,
        bundle_id=bundle_id,
        start_date=start_date,
        preserve_current_price=preserve_current_price,
    )


def atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with tmp_path.open("w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp_path, path)


def format_ascii_table(headers: list[str], rows: list[list[str]]) -> str:
    widths = [len(h) for h in headers]
    for row in rows:
        for idx, cell in enumerate(row):
            widths[idx] = max(widths[idx], len(cell))

    sep = "+" + "+".join("-" * (w + 2) for w in widths) + "+"
    lines = [sep]
    lines.append("|" + "|".join(f" {h.ljust(widths[i])} " for i, h in enumerate(headers)) + "|")
    lines.append(sep)
    for row in rows:
        lines.append(
            "|" + "|".join(f" {row[i].ljust(widths[i])} " for i in range(len(headers))) + "|"
        )
    lines.append(sep)
    return "\n".join(lines)


def discover_app_and_subscriptions(
    client: ASCClient, bundle_id: str
) -> tuple[dict[str, str], dict[str, SubscriptionInfo]]:
    print(f"\n[1/4] Discovering app and subscriptions for bundleId={bundle_id} ...")
    apps_data, _ = client.get_all_pages("/v1/apps", params={"filter[bundleId]": bundle_id, "limit": 200})

    matched_apps = [
        a for a in apps_data if (a.get("attributes") or {}).get("bundleId") == bundle_id
    ]
    if not matched_apps:
        raise RuntimeError(f"No app found in App Store Connect for bundleId={bundle_id!r}")
    if len(matched_apps) > 1:
        ids = [a["id"] for a in matched_apps]
        raise RuntimeError(f"Multiple apps matched bundleId={bundle_id!r}: {ids}")

    app_obj = matched_apps[0]
    app_info = {
        "app_id": app_obj["id"],
        "bundle_id": (app_obj.get("attributes") or {}).get("bundleId", bundle_id),
        "app_name": (app_obj.get("attributes") or {}).get("name", ""),
    }
    print(f"  App found: {app_info['app_name']} | ID={app_info['app_id']} | Bundle={app_info['bundle_id']}")

    groups_data, _ = client.get_all_pages(
        f"/v1/apps/{app_info['app_id']}/subscriptionGroups", params={"limit": 200}
    )
    if not groups_data:
        raise RuntimeError(f"No subscriptionGroups found for app ID={app_info['app_id']}")

    all_subs: list[SubscriptionInfo] = []
    for grp in groups_data:
        grp_id = grp["id"]
        grp_name = (grp.get("attributes") or {}).get("referenceName", "")
        subs_data, _ = client.get_all_pages(
            f"/v1/subscriptionGroups/{grp_id}/subscriptions", params={"limit": 200}
        )
        for sub in subs_data:
            attrs = sub.get("attributes") or {}
            all_subs.append(
                SubscriptionInfo(
                    subscription_id=sub["id"],
                    period=attrs.get("subscriptionPeriod", "UNKNOWN"),
                    product_id=attrs.get("productId", ""),
                    name=attrs.get("name", ""),
                    state=attrs.get("state", "UNKNOWN"),
                    group_id=grp_id,
                    group_name=grp_name,
                )
            )

    print("  Discovered subscriptions:")
    sub_rows = [
        [s.period, s.subscription_id, s.product_id, s.name, s.state, s.group_name]
        for s in all_subs
    ]
    print(
        format_ascii_table(
            ["period", "subscription_id", "product_id", "name", "state", "group"],
            sub_rows,
        )
    )

    selected: dict[str, SubscriptionInfo] = {}
    for target_period in TARGET_PERIODS:
        candidates = [s for s in all_subs if s.period == target_period]
        if not candidates:
            raise RuntimeError(f"Missing required subscription period: {target_period}")
        if len(candidates) > 1:
            non_removed = [s for s in candidates if s.state not in REMOVED_STATES]
            if len(non_removed) == 1:
                candidates = non_removed
            else:
                preferred = [s for s in non_removed if s.state in PREFERRED_ACTIVE_STATES]
                if len(preferred) == 1:
                    candidates = preferred
                else:
                    cand_desc = ", ".join(
                        f"{c.subscription_id}({c.product_id}, {c.state})" for c in candidates
                    )
                    raise RuntimeError(
                        f"Ambiguous subscriptions for period {target_period}: {cand_desc}"
                    )
        selected[target_period] = candidates[0]

    print("  Selected target subscriptions:")
    for period in TARGET_PERIODS:
        s = selected[period]
        print(f"    {period:<13} -> ID={s.subscription_id} ({s.product_id} | {s.state})")

    return app_info, selected


def fetch_territories_map(client: ASCClient) -> dict[str, str]:
    data, _ = client.get_all_pages("/v1/territories", params={"limit": 200})
    territories: dict[str, str] = {}
    for item in data:
        tid = item.get("id")
        currency = (item.get("attributes") or {}).get("currency")
        if tid and currency:
            territories[tid] = currency
    return territories


def backup_current_prices(
    client: ASCClient,
    app_info: dict[str, str],
    subscriptions: dict[str, SubscriptionInfo],
    territories_map: dict[str, str],
    backup_path: Path,
) -> dict[str, Any]:
    print(f"\n[2/4] Backing up current subscription prices to {backup_path} ...")
    today_utc = datetime.now(timezone.utc).date()

    backup_doc: dict[str, Any] = {
        "backed_up_at": utc_now_iso(),
        "today_utc": today_utc.isoformat(),
        "bundle_id": app_info["bundle_id"],
        "app_id": app_info["app_id"],
        "app_name": app_info["app_name"],
        "subscriptions": {},
    }

    total_conflicts = 0
    for period in TARGET_PERIODS:
        sub = subscriptions[period]
        prices_data, included = client.get_all_pages(
            f"/v1/subscriptions/{sub.subscription_id}/prices",
            params={"include": "subscriptionPricePoint,territory", "limit": 200},
        )

        pp_by_id: dict[str, dict[str, Any]] = {}
        terr_by_id: dict[str, str] = dict(territories_map)
        for inc in included:
            inc_type = inc.get("type")
            inc_id = inc.get("id")
            attrs = inc.get("attributes") or {}
            if inc_type == "subscriptionPricePoints" and inc_id:
                pp_by_id[inc_id] = {
                    "customerPrice": attrs.get("customerPrice"),
                    "proceeds": attrs.get("proceeds"),
                    "proceedsYear2": attrs.get("proceedsYear2"),
                }
            elif inc_type == "territories" and inc_id:
                curr = attrs.get("currency")
                if curr:
                    terr_by_id[inc_id] = curr

        raw_records: list[dict[str, Any]] = []
        by_territory: dict[str, list[dict[str, Any]]] = {}

        for item in prices_data:
            attrs = item.get("attributes") or {}
            rels = item.get("relationships") or {}
            terr_id = ((rels.get("territory") or {}).get("data") or {}).get("id")
            pp_id = ((rels.get("subscriptionPricePoint") or {}).get("data") or {}).get("id")
            pp_info = pp_by_id.get(pp_id or "", {})

            rec = {
                "price_id": item.get("id"),
                "territory": terr_id,
                "currency": terr_by_id.get(terr_id or ""),
                "price_point_id": pp_id,
                "customer_price": pp_info.get("customerPrice"),
                "proceeds": pp_info.get("proceeds"),
                "proceeds_year2": pp_info.get("proceedsYear2"),
                "start_date": attrs.get("startDate"),
                "preserved": bool(attrs.get("preserved", False)),
            }
            raw_records.append(rec)
            if terr_id:
                by_territory.setdefault(terr_id, []).append(rec)

        current_prices: dict[str, dict[str, Any]] = {}
        scheduled_conflicts: dict[str, list[dict[str, Any]]] = {}

        for terr_id, recs in sorted(by_territory.items()):
            has_null_start = any(r["start_date"] is None for r in recs)
            scheduled: list[dict[str, Any]] = []
            active_candidates: list[dict[str, Any]] = []

            for r in recs:
                sd = r["start_date"]
                if sd is None:
                    active_candidates.append(r)
                else:
                    sd_date = date.fromisoformat(sd)
                    if sd_date > today_utc or (sd_date == today_utc and has_null_start):
                        scheduled.append(r)
                    else:
                        active_candidates.append(r)

            if scheduled:
                scheduled_conflicts[terr_id] = scheduled

            # Select active price for new subscribers: prefer preserved=False, latest start_date <= today, else None.
            chosen: dict[str, Any] | None = None
            non_preserved = [r for r in active_candidates if not r["preserved"]]
            pool = non_preserved if non_preserved else active_candidates
            if pool:
                dated = [r for r in pool if r["start_date"] is not None]
                if dated:
                    dated.sort(key=lambda r: r["start_date"], reverse=True)
                    chosen = dated[0]
                else:
                    chosen = pool[0]

            if chosen is not None:
                current_prices[terr_id] = chosen

        total_conflicts += len(scheduled_conflicts)
        backup_doc["subscriptions"][period] = {
            "subscription_id": sub.subscription_id,
            "product_id": sub.product_id,
            "name": sub.name,
            "state": sub.state,
            "total_price_records": len(raw_records),
            "territories_count": len(by_territory),
            "scheduled_conflicts_count": len(scheduled_conflicts),
            "scheduled_conflicts": scheduled_conflicts,
            "current_prices": current_prices,
            "raw_records": raw_records,
        }
        print(
            f"  {period:<13}: {len(raw_records)} records across {len(by_territory)} territories | "
            f"scheduled conflicts: {len(scheduled_conflicts)}"
        )

    atomic_write_json(backup_path, backup_doc)
    print(f"  Saved backup -> {backup_path} (total scheduled conflicts: {total_conflicts})")
    return backup_doc


def load_csv_rows(csv_path: Path, only_territories: set[str] | None) -> list[dict[str, str]]:
    if not csv_path.is_file():
        raise FileNotFoundError(f"CSV file not found: {csv_path}")
    with csv_path.open("r", encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))

    if only_territories is not None:
        available = {r["country_code"].strip().upper() for r in rows}
        missing = sorted(only_territories - available)
        if missing:
            raise ValueError(f"--only territories not found in {csv_path.name}: {', '.join(missing)}")
        rows = [r for r in rows if r["country_code"].strip().upper() in only_territories]
    return rows


def load_price_points_cache(cache_path: Path, refresh: bool) -> dict[str, Any]:
    if refresh or not cache_path.is_file():
        return {}
    try:
        with cache_path.open("r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except Exception as exc:
        print(f"[WARN] Could not read cache {cache_path.name} ({exc}); rebuilding cache.", flush=True)
    return {}


def fetch_price_points_for_targets(
    client: ASCClient,
    subscriptions: dict[str, SubscriptionInfo],
    territories: list[str],
    cache_path: Path,
    *,
    refresh_cache: bool,
    workers: int,
    batch_size: int = 8,
    page_limit: int = 8000,
) -> dict[str, Any]:
    total_pairs = len(territories) * len(TARGET_PERIODS)
    print(
        f"\n[3/4] Fetching Apple subscription price points "
        f"({len(territories)} territories x {len(TARGET_PERIODS)} periods = {total_pairs} pairs) ..."
    )
    cache = load_price_points_cache(cache_path, refresh=refresh_cache)

    effective_batch_size = max(1, batch_size)
    effective_page_limit = max(1, page_limit)
    batches: list[tuple[str, str, list[str]]] = []
    uncached_pairs = 0

    for period in TARGET_PERIODS:
        sub_id = subscriptions[period].subscription_id
        missing_terrs = [t for t in territories if f"{sub_id}:{t}" not in cache]
        uncached_pairs += len(missing_terrs)
        for i in range(0, len(missing_terrs), effective_batch_size):
            batches.append((period, sub_id, missing_terrs[i : i + effective_batch_size]))

    cached_count = total_pairs - uncached_pairs
    print(
        f"  Using cache: {cached_count} pairs | Need to fetch from Apple: {uncached_pairs} pairs "
        f"in {len(batches)} batch(es) (batch_size={effective_batch_size}, limit={effective_page_limit}, workers={max(1, workers)})"
    )

    if not batches:
        return cache

    abort_event = threading.Event()

    def fetch_batch(period: str, sub_id: str, batch_terrs: list[str]) -> dict[str, dict[str, Any]]:
        if abort_event.is_set():
            raise RuntimeError("Aborted due to earlier error")

        try:
            data, included = client.get_all_pages(
                f"/v1/subscriptions/{sub_id}/pricePoints",
                params={
                    "filter[territory]": ",".join(batch_terrs),
                    "include": "territory",
                    "limit": effective_page_limit,
                },
            )
        except ASCHTTPStatusError as exc:
            if len(batch_terrs) > 1 and exc.status_code in (400, 404):
                print(
                    f"  [FALLBACK] Batch {period} ({','.join(batch_terrs)}) returned HTTP {exc.status_code}; "
                    "retrying territories individually.",
                    flush=True,
                )
                combined: dict[str, dict[str, Any]] = {}
                for single_terr in batch_terrs:
                    combined.update(fetch_batch(period, sub_id, [single_terr]))
                    time.sleep(0.2)
                return combined
            raise

        currencies_by_terr: dict[str, str] = {}
        for inc in included:
            if inc.get("type") == "territories" and inc.get("id"):
                curr = (inc.get("attributes") or {}).get("currency")
                if curr:
                    currencies_by_terr[inc["id"]] = curr

        grouped: dict[str, list[dict[str, str]]] = {t: [] for t in batch_terrs}
        for item in data:
            attrs = item.get("attributes") or {}
            cp = attrs.get("customerPrice")
            if cp is None:
                continue
            tid = ((item.get("relationships") or {}).get("territory") or {}).get("data", {}).get("id")
            if not tid and len(batch_terrs) == 1:
                tid = batch_terrs[0]
            if tid in grouped:
                grouped[tid].append(
                    {
                        "id": item["id"],
                        "customerPrice": str(cp),
                        "proceeds": str(attrs.get("proceeds", "")),
                    }
                )

        fetched_at = utc_now_iso()
        results: dict[str, dict[str, Any]] = {}
        for terr in batch_terrs:
            results[f"{sub_id}:{terr}"] = {
                "subscription_id": sub_id,
                "period": period,
                "territory": terr,
                "currency": currencies_by_terr.get(terr),
                "fetched_at": fetched_at,
                "price_points": grouped[terr],
            }
        return results

    completed_batches = 0
    completed_pairs = 0
    total_batches = len(batches)

    try:
        if workers <= 1:
            for idx, (period, sub_id, batch_terrs) in enumerate(batches, start=1):
                batch_entries = fetch_batch(period, sub_id, batch_terrs)
                cache.update(batch_entries)
                completed_batches += 1
                completed_pairs += len(batch_entries)
                print(
                    f"  Progress: batch {completed_batches}/{total_batches} "
                    f"({completed_pairs}/{uncached_pairs} pairs fetched | {period}: {','.join(batch_terrs)})",
                    flush=True,
                )
                if completed_batches % 4 == 0:
                    atomic_write_json(cache_path, cache)
                if idx < total_batches:
                    time.sleep(0.2)
        else:
            pool = ThreadPoolExecutor(max_workers=workers)
            try:
                futures = {
                    pool.submit(fetch_batch, p, sid, b): (p, b)
                    for p, sid, b in batches
                }
                for fut in as_completed(futures):
                    period, batch_terrs = futures[fut]
                    try:
                        batch_entries = fut.result()
                    except Exception:
                        abort_event.set()
                        pool.shutdown(wait=False, cancel_futures=True)
                        raise
                    cache.update(batch_entries)
                    completed_batches += 1
                    completed_pairs += len(batch_entries)
                    print(
                        f"  Progress: batch {completed_batches}/{total_batches} "
                        f"({completed_pairs}/{uncached_pairs} pairs fetched | {period}: {','.join(batch_terrs)})",
                        flush=True,
                    )
                    if completed_batches % 4 == 0:
                        atomic_write_json(cache_path, cache)
            finally:
                pool.shutdown(wait=not abort_event.is_set(), cancel_futures=abort_event.is_set())
    finally:
        atomic_write_json(cache_path, cache)

    print(f"  Cached price points saved -> {cache_path}")
    return cache


def format_diff_pct(diff_pct: Decimal) -> str:
    rounded = diff_pct.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if rounded == Decimal("0.00"):
        return "0.00%"
    sign = "+" if rounded > 0 else ""
    return f"{sign}{rounded}%"


def build_plan_rows(
    csv_rows: list[dict[str, str]],
    subscriptions: dict[str, SubscriptionInfo],
    backup_doc: dict[str, Any],
    territories_map: dict[str, str],
    pp_cache: dict[str, Any],
    config_preserve: bool,
) -> list[PlanRow]:
    plan_rows: list[PlanRow] = []

    for row in csv_rows:
        territory = row["country_code"].strip().upper()
        csv_currency = row["currency"].strip().upper()

        for period in TARGET_PERIODS:
            csv_col = PERIOD_TO_CSV_COL[period]
            sub = subscriptions[period]
            target_str = row[csv_col].strip()
            csv_target = Decimal(target_str)

            sub_backup = backup_doc["subscriptions"][period]
            curr_entry = sub_backup["current_prices"].get(territory)
            current_price = curr_entry.get("customer_price") if curr_entry else None
            has_conflict = territory in sub_backup["scheduled_conflicts"]

            cache_entry = pp_cache.get(f"{sub.subscription_id}:{territory}") or {}
            price_points = cache_entry.get("price_points") or []
            apple_currency = (
                cache_entry.get("currency")
                or territories_map.get(territory)
                or (curr_entry.get("currency") if curr_entry else None)
            )

            currency_mismatch = apple_currency is not None and apple_currency != csv_currency

            if not price_points:
                tags = []
                if has_conflict:
                    tags.append("CONFLICT")
                if currency_mismatch:
                    tags.append(f"WARNING:CURRENCY_MISMATCH(csv={csv_currency},apple={apple_currency})")
                tags.append("WARNING:NO_PRICE_POINTS")
                plan_rows.append(
                    PlanRow(
                        territory=territory,
                        csv_currency=csv_currency,
                        apple_currency=apple_currency,
                        period=period,
                        subscription_id=sub.subscription_id,
                        current_price=current_price,
                        csv_target=csv_target,
                        csv_target_str=target_str,
                        matched_price_point_id=None,
                        matched_apple_price=None,
                        matched_apple_price_str="N/A",
                        diff_pct=None,
                        diff_pct_str="N/A",
                        has_scheduled_conflict=has_conflict,
                        currency_mismatch=currency_mismatch,
                        diff_gt_3pct=False,
                        no_price_points=True,
                        already_at_target=False,
                        price_direction="UNKNOWN",
                        effective_preserve=False,
                        status=" | ".join(tags),
                    )
                )
                continue

            # Snap: exact match first, otherwise closest price (tie-break lower price).
            exact_match: tuple[str, Decimal, str] | None = None
            best_match: tuple[Decimal, Decimal, str, str] | None = None  # (abs_diff, price, pp_id, raw_str)

            for pp in price_points:
                raw_cp = pp["customerPrice"]
                pp_price = Decimal(raw_cp)
                if pp_price == csv_target:
                    exact_match = (pp["id"], pp_price, raw_cp)
                    break
                abs_diff = abs(pp_price - csv_target)
                cand = (abs_diff, pp_price, pp["id"], raw_cp)
                if best_match is None or (cand[0], cand[1]) < (best_match[0], best_match[1]):
                    best_match = cand

            if exact_match is not None:
                matched_id, matched_price, matched_str = exact_match
            else:
                assert best_match is not None
                _, matched_price, matched_id, matched_str = best_match

            diff_pct = ((matched_price - csv_target) / csv_target) * Decimal("100")
            diff_pct_str = format_diff_pct(diff_pct)
            diff_gt_3pct = abs(diff_pct) > Decimal("3")
            already_at_target = current_price is not None and Decimal(current_price) == matched_price

            tags = []
            if has_conflict:
                tags.append("CONFLICT")
            if currency_mismatch:
                tags.append(f"WARNING:CURRENCY_MISMATCH(csv={csv_currency},apple={apple_currency})")
            if diff_gt_3pct:
                tags.append("WARNING:DIFF>3%")

            if tags:
                status = " | ".join(tags)
            elif already_at_target:
                status = "UNCHANGED"
            else:
                status = "OK"

            price_direction, effective_preserve = resolve_price_direction_and_preserve(
                current_price, matched_price, config_preserve
            )

            plan_rows.append(
                PlanRow(
                    territory=territory,
                    csv_currency=csv_currency,
                    apple_currency=apple_currency,
                    period=period,
                    subscription_id=sub.subscription_id,
                    current_price=current_price,
                    csv_target=csv_target,
                    csv_target_str=target_str,
                    matched_price_point_id=matched_id,
                    matched_apple_price=matched_price,
                    matched_apple_price_str=matched_str,
                    diff_pct=diff_pct,
                    diff_pct_str=diff_pct_str,
                    has_scheduled_conflict=has_conflict,
                    currency_mismatch=currency_mismatch,
                    diff_gt_3pct=diff_gt_3pct,
                    no_price_points=False,
                    already_at_target=already_at_target,
                    price_direction=price_direction,
                    effective_preserve=effective_preserve,
                    status=status,
                )
            )

    return plan_rows


def write_dry_run_report(plan_rows: list[PlanRow], report_path: Path) -> None:
    report_path.parent.mkdir(parents=True, exist_ok=True)
    with report_path.open("w", encoding="utf-8", newline="\n") as f:
        writer = csv.DictWriter(f, fieldnames=DRY_RUN_HEADERS, lineterminator="\n")
        writer.writeheader()
        for r in plan_rows:
            writer.writerow(
                {
                    "territory": r.territory,
                    "currency": r.csv_currency,
                    "period": r.period,
                    "current_price": r.current_price if r.current_price is not None else "N/A",
                    "csv_target": r.csv_target_str,
                    "matched_apple_price": r.matched_apple_price_str,
                    "diff_pct": r.diff_pct_str,
                    "has_scheduled_conflict": "true" if r.has_scheduled_conflict else "false",
                    "status": r.status,
                }
            )


def print_dry_run_summary(
    config: AppConfig, plan_rows: list[PlanRow], report_path: Path, client: ASCClient
) -> None:
    total = len(plan_rows)
    ok_rows = [r for r in plan_rows if r.status == "OK"]
    ok_exact = [r for r in ok_rows if r.diff_pct == Decimal("0")]
    ok_snapped = [r for r in ok_rows if r.diff_pct != Decimal("0")]
    unchanged_rows = [r for r in plan_rows if r.status == "UNCHANGED"]
    alert_rows = [r for r in plan_rows if "WARNING" in r.status or "CONFLICT" in r.status]

    conflict_count = sum(1 for r in plan_rows if r.has_scheduled_conflict)
    currency_mismatch_count = sum(1 for r in plan_rows if r.currency_mismatch)
    diff_gt_3pct_count = sum(1 for r in plan_rows if r.diff_gt_3pct)
    no_pp_count = sum(1 for r in plan_rows if r.no_price_points)

    preserve_true_rows = [r for r in ok_rows if r.effective_preserve]
    preserve_false_rows = [r for r in ok_rows if not r.effective_preserve]
    increase_territories = sorted({r.territory for r in preserve_true_rows})

    print(f"\n[4/4] Dry-run report generated -> {report_path}")
    print("\n================ DRY-RUN SUMMARY ================")
    print(f"Bundle ID              : {config.bundle_id}")
    print(f"Configured START_DATE  : {config.start_date}")
    print(f"PRESERVE_CURRENT_PRICE : {config.preserve_current_price} (row-level direction enabled)")
    print(f"Total rows evaluated   : {total}")
    print(f"  OK (exact match)     : {len(ok_exact)}")
    print(f"  OK (snapped <= 3%)   : {len(ok_snapped)}")
    print(
        f"    -> preserveCurrentPrice=true  (price increase) : {len(preserve_true_rows)}"
        f" | territories: {', '.join(increase_territories) if increase_territories else 'None'}"
    )
    print(
        f"    -> preserveCurrentPrice=false (price decrease) : {len(preserve_false_rows)}"
    )
    print(f"  UNCHANGED (already=) : {len(unchanged_rows)}")
    print(f"  WARNING / CONFLICT   : {len(alert_rows)}")
    print(f"    - Scheduled conflict : {conflict_count}")
    print(f"    - Currency mismatch  : {currency_mismatch_count}")
    print(f"    - Price diff > 3%    : {diff_gt_3pct_count}")
    print(f"    - No price points    : {no_pp_count}")
    print(f"HTTP requests sent     : {client.format_request_counts()}")
    print("=================================================")

    if alert_rows:
        print(f"\nALL WARNING / CONFLICT ROWS ({len(alert_rows)}):")
        table_rows = [
            [
                r.territory,
                r.csv_currency,
                r.period,
                r.current_price if r.current_price is not None else "N/A",
                r.csv_target_str,
                r.matched_apple_price_str,
                r.diff_pct_str,
                "true" if r.has_scheduled_conflict else "false",
                r.status,
            ]
            for r in alert_rows
        ]
        print(
            format_ascii_table(
                [
                    "territory",
                    "currency",
                    "period",
                    "current_price",
                    "csv_target",
                    "matched_apple_price",
                    "diff_pct",
                    "conflict",
                    "status",
                ],
                table_rows,
            )
        )
    else:
        print("\nNo WARNING or CONFLICT rows detected.")

    print("\n[SAFE MODE] DRY-RUN complete. ZERO POST/PATCH/PUT/DELETE requests were sent to App Store Connect.")


def load_completed_apply_keys(log_path: Path) -> set[tuple[str, str]]:
    if not log_path.is_file():
        return set()
    completed: set[tuple[str, str]] = set()
    with log_path.open("r", encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            if (row.get("result") or "").strip().upper() == "SUCCESS":
                completed.add((row["territory"].strip().upper(), row["period"].strip().upper()))
    return completed


def run_apply(
    client: ASCClient,
    config: AppConfig,
    plan_rows: list[PlanRow],
    log_path: Path,
    *,
    skip_large_diff: bool,
) -> int:
    if not client.allow_mutations:
        raise RuntimeError("run_apply called without allow_mutations=True")

    today_utc = datetime.now(timezone.utc).date()
    if date.fromisoformat(config.start_date) <= today_utc:
        print(
            f"[WARN] START_DATE ({config.start_date}) is not after today UTC ({today_utc.isoformat()}). "
            "Apple usually requires a future startDate for live subscription price changes.",
            flush=True,
        )

    completed_keys = load_completed_apply_keys(log_path)
    print(f"\n[4/4] APPLY MODE starting | Previously SUCCESS rows in {log_path.name}: {len(completed_keys)}")

    log_path.parent.mkdir(parents=True, exist_ok=True)
    write_header = (not log_path.exists()) or (log_path.stat().st_size == 0)
    stats = {"SUCCESS": 0, "FAILED": 0, "SKIPPED_IDEMPOTENT": 0, "SKIPPED_GUARD": 0}

    with log_path.open("a", encoding="utf-8", newline="\n") as log_file:
        writer = csv.DictWriter(log_file, fieldnames=APPLY_LOG_HEADERS, lineterminator="\n")
        if write_header:
            writer.writeheader()
            log_file.flush()
            os.fsync(log_file.fileno())

        def record_log(row: PlanRow, http_status: str | int, result: str, detail: str) -> None:
            writer.writerow(
                {
                    "timestamp_utc": utc_now_iso(),
                    "territory": row.territory,
                    "period": row.period,
                    "subscription_id": row.subscription_id,
                    "price_point_id": row.matched_price_point_id or "",
                    "currency": row.apple_currency or row.csv_currency,
                    "csv_target": row.csv_target_str,
                    "matched_apple_price": row.matched_apple_price_str,
                    "start_date": config.start_date,
                    "preserve_current_price": "true" if row.effective_preserve else "false",
                    "http_status": str(http_status),
                    "result": result,
                    "detail": detail,
                }
            )
            log_file.flush()
            os.fsync(log_file.fileno())

        for idx, row in enumerate(plan_rows, start=1):
            key = (row.territory, row.period)
            if key in completed_keys:
                stats["SKIPPED_IDEMPOTENT"] += 1
                print(f"  [{idx}/{len(plan_rows)}] SKIP (already SUCCESS): {row.territory} {row.period}")
                continue

            if row.no_price_points:
                stats["SKIPPED_GUARD"] += 1
                print(f"  [{idx}/{len(plan_rows)}] SKIP (no price points): {row.territory} {row.period}")
                record_log(row, "", "SKIPPED_NO_PRICE_POINTS", row.status)
                continue

            if row.currency_mismatch:
                stats["SKIPPED_GUARD"] += 1
                print(f"  [{idx}/{len(plan_rows)}] SKIP (currency mismatch): {row.territory} {row.period} -> {row.status}")
                record_log(row, "", "SKIPPED_CURRENCY_MISMATCH", row.status)
                continue

            if row.has_scheduled_conflict:
                stats["SKIPPED_GUARD"] += 1
                print(f"  [{idx}/{len(plan_rows)}] SKIP (scheduled conflict): {row.territory} {row.period}")
                record_log(row, "", "SKIPPED_CONFLICT", "Existing future scheduled price change")
                continue

            if row.already_at_target:
                stats["SKIPPED_GUARD"] += 1
                print(f"  [{idx}/{len(plan_rows)}] SKIP (already at target {row.matched_apple_price_str}): {row.territory} {row.period}")
                record_log(row, "", "SKIPPED_UNCHANGED", "Current price already equals matched price")
                continue

            if row.diff_gt_3pct:
                if skip_large_diff:
                    stats["SKIPPED_GUARD"] += 1
                    print(f"  [{idx}/{len(plan_rows)}] SKIP (>3% diff): {row.territory} {row.period} ({row.diff_pct_str})")
                    record_log(row, "", "SKIPPED_LARGE_DIFF", f"diff_pct={row.diff_pct_str}")
                    continue
                print(
                    f"  [WARN] Applying row with >3% diff: {row.territory} {row.period} "
                    f"(csv={row.csv_target_str}, apple={row.matched_apple_price_str}, diff={row.diff_pct_str})"
                )

            assert row.matched_price_point_id is not None
            payload = {
                "data": {
                    "type": "subscriptionPrices",
                    "attributes": {
                        "startDate": config.start_date,
                        "preserveCurrentPrice": row.effective_preserve,
                    },
                    "relationships": {
                        "subscription": {
                            "data": {
                                "type": "subscriptions",
                                "id": row.subscription_id,
                            }
                        },
                        "territory": {
                            "data": {
                                "type": "territories",
                                "id": row.territory,
                            }
                        },
                        "subscriptionPricePoint": {
                            "data": {
                                "type": "subscriptionPricePoints",
                                "id": row.matched_price_point_id,
                            }
                        },
                    },
                }
            }

            try:
                resp = client.post("/v1/subscriptionPrices", payload)
            except Exception as exc:
                stats["FAILED"] += 1
                detail = f"Exception: {exc}"
                print(f"  [{idx}/{len(plan_rows)}] FAILED {row.territory} {row.period}: {detail}")
                record_log(row, "ERR", "FAILED", detail)
                time.sleep(0.2)
                continue

            if resp.status_code in (200, 201):
                stats["SUCCESS"] += 1
                completed_keys.add(key)
                created_id = ""
                try:
                    created_id = (resp.json().get("data") or {}).get("id", "")
                except Exception:
                    pass
                print(
                    f"  [{idx}/{len(plan_rows)}] SUCCESS {row.territory} {row.period} -> "
                    f"{row.matched_apple_price_str} {row.apple_currency or row.csv_currency} "
                    f"(HTTP {resp.status_code} | preserveCurrentPrice={row.effective_preserve} | id={created_id})"
                )
                record_log(row, resp.status_code, "SUCCESS", f"created_id={created_id}")
            else:
                stats["FAILED"] += 1
                err_detail = extract_apple_error(resp)
                print(
                    f"  [{idx}/{len(plan_rows)}] FAILED {row.territory} {row.period} "
                    f"(HTTP {resp.status_code}): {err_detail}"
                )
                record_log(row, resp.status_code, "FAILED", err_detail)

            time.sleep(0.2)

    print("\n================= APPLY SUMMARY =================")
    print(f"SUCCESS            : {stats['SUCCESS']}")
    print(f"FAILED             : {stats['FAILED']}")
    print(f"SKIPPED (idemp.)   : {stats['SKIPPED_IDEMPOTENT']}")
    print(f"SKIPPED (guards)   : {stats['SKIPPED_GUARD']}")
    print(f"HTTP requests sent : {client.format_request_counts()}")
    print(f"Log file           : {log_path}")
    print("=================================================")
    return 0 if stats["FAILED"] == 0 else 2


def parse_only_arg(raw_only: str | None) -> set[str] | None:
    if not raw_only:
        return None
    codes: set[str] = set()
    for part in raw_only.split(","):
        token = part.strip()
        if not token:
            continue
        iso3, _ = normalize_country_code(token)
        codes.add(iso3)
    if not codes:
        raise ValueError("--only was provided but contained no valid territory codes")
    return codes


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Safe, idempotent App Store Connect bulk subscription price updater."
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--dry-run",
        action="store_true",
        help="Run discovery, backup, and price snapping without sending any POST/PATCH/PUT/DELETE (default).",
    )
    mode_group.add_argument(
        "--backup",
        action="store_true",
        help="Run discovery and save current prices/scheduled conflicts to backup_prices.json only.",
    )
    mode_group.add_argument(
        "--apply",
        action="store_true",
        help="Send POST /v1/subscriptionPrices changes to App Store Connect (writes apply_log.csv).",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=DEFAULT_DATA_DIR,
        help="Directory for pricing CSVs, backups, cache, reports, and logs (default: data/pricing).",
    )
    parser.add_argument(
        "--csv",
        type=Path,
        default=None,
        help="Normalized prices CSV path (default: <data-dir>/prices_normalized.csv).",
    )
    parser.add_argument(
        "--only",
        type=str,
        default=None,
        help="Optional comma-separated territory filter, e.g. TUR,VNM (accepts ISO-2 or ISO-3).",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=1,
        help="Concurrent workers for read-only price point fetching (default: 1).",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=8,
        help="Number of territories per filter[territory] pricePoints query (default: 8).",
    )
    parser.add_argument(
        "--page-limit",
        type=int,
        default=8000,
        help="Page size limit for pricePoints queries; links.next is always followed (default: 8000).",
    )
    parser.add_argument(
        "--refresh-cache",
        action="store_true",
        help="Ignore cached price_points_cache.json and re-fetch all price points from Apple.",
    )
    parser.add_argument(
        "--skip-large-diff",
        action="store_true",
        help="In --apply mode, skip rows where snapped price differs from CSV target by >3%%.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    mode = "apply" if args.apply else ("backup" if args.backup else "dry-run")
    only_territories = parse_only_arg(args.only)
    data_dir: Path = args.data_dir
    csv_path: Path = args.csv if args.csv is not None else (data_dir / "prices_normalized.csv")

    config = load_config()
    print(f"Mode                   : {mode.upper()}")
    print(f"Bundle ID              : {config.bundle_id}")
    print(f"Issuer ID              : {config.issuer_id}")
    print(f"Key ID                 : {config.key_id}")
    print(f"Key Path               : {config.key_path.name} (loaded securely, contents hidden)")
    print(f"START_DATE             : {config.start_date}")
    print(f"PRESERVE_CURRENT_PRICE : {config.preserve_current_price}")
    print(f"Data directory         : {data_dir}")
    if only_territories:
        print(f"Territory filter       : {', '.join(sorted(only_territories))}")

    token_manager = ASCTokenManager(config.issuer_id, config.key_id, config.key_path)
    client = ASCClient(token_manager, allow_mutations=(mode == "apply"), max_retries=3)

    app_info, subscriptions = discover_app_and_subscriptions(client, config.bundle_id)
    territories_map = fetch_territories_map(client)
    backup_path = data_dir / "backup_prices.json"
    backup_doc = backup_current_prices(client, app_info, subscriptions, territories_map, backup_path)

    if mode == "backup":
        print(f"HTTP requests sent     : {client.format_request_counts()}")
        print("\n[SAFE MODE] Backup complete. ZERO POST/PATCH/PUT/DELETE requests were sent.")
        return 0

    csv_rows = load_csv_rows(csv_path, only_territories)
    territories = [r["country_code"].strip().upper() for r in csv_rows]
    cache_path = data_dir / "price_points_cache.json"
    pp_cache = fetch_price_points_for_targets(
        client,
        subscriptions,
        territories,
        cache_path,
        refresh_cache=args.refresh_cache,
        workers=args.workers,
        batch_size=args.batch_size,
        page_limit=args.page_limit,
    )

    plan_rows = build_plan_rows(
        csv_rows,
        subscriptions,
        backup_doc,
        territories_map,
        pp_cache,
        config.preserve_current_price,
    )

    if mode == "dry-run":
        report_path = data_dir / "dry_run_report.csv"
        write_dry_run_report(plan_rows, report_path)
        print_dry_run_summary(config, plan_rows, report_path, client)
        return 0

    log_path = data_dir / "apply_log.csv"
    return run_apply(
        client,
        config,
        plan_rows,
        log_path,
        skip_large_diff=args.skip_large_diff,
    )


if __name__ == "__main__":
    raise SystemExit(main())
