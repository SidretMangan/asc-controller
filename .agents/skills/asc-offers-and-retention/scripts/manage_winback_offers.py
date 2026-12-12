#!/usr/bin/env python3
"""App Store Connect Win-Back Offers declarative planner, validator, and manager.

Defaults to strictly read-only --dry-run (ASCClient(allow_mutations=False)).
Requires explicit --apply to send POST /v1/winBackOffers or PATCH /v1/winBackOffers/{id}.
Validates eligibility rules and Apple immutability constraints offline, resolves
territory price points (winBackOfferPrices), supports --only pilot scoping, and logs
idempotently with fsync to data/offers_and_retention/winback_log.csv.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
import time
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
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

from audit_offers_and_retention import (  # noqa: E402
    DEFAULT_OUTPUT_DIR,
    utc_now_iso,
)
from core.asc_client import (  # noqa: E402
    ASCClient,
    extract_apple_error,
)

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

DEFAULT_PLAN_PATH = DEFAULT_OUTPUT_DIR / "winback_plan.json"
DEFAULT_LOG_CSV = DEFAULT_OUTPUT_DIR / "winback_log.csv"

VALID_ACTIONS: tuple[str, ...] = ("create", "update")
VALID_OFFER_MODES: tuple[str, ...] = ("FREE_TRIAL", "PAY_AS_YOU_GO", "PAY_UP_FRONT")
VALID_DURATIONS: tuple[str, ...] = (
    "THREE_DAYS",
    "ONE_WEEK",
    "TWO_WEEKS",
    "ONE_MONTH",
    "TWO_MONTHS",
    "THREE_MONTHS",
    "SIX_MONTHS",
    "ONE_YEAR",
)
VALID_PRIORITIES: tuple[str, ...] = ("HIGH", "NORMAL")
VALID_PROMOTION_INTENTS: tuple[str, ...] = ("NOT_PROMOTED", "USE_AUTO_GENERATED_ASSETS")

WINBACK_LOG_HEADERS: tuple[str, ...] = (
    "timestamp_utc",
    "action",
    "reference_name",
    "subscription_id",
    "offer_id",
    "http_status",
    "result",
    "detail",
)

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
TERRITORY_RE = re.compile(r"^[A-Z]{3}$")


def _parse_optional_int(val: Any) -> int | None:
    if val is None or str(val).strip() == "":
        return None
    if isinstance(val, bool):
        raise ValueError("Boolean is not a valid integer.")
    return int(str(val).strip())


def _parse_date(val: Any) -> date | None:
    if val is None or str(val).strip() == "":
        return None
    raw = str(val).strip()
    if not DATE_RE.match(raw):
        raise ValueError(f"Date must be YYYY-MM-DD (got {raw!r}).")
    return datetime.strptime(raw, "%Y-%m-%d").date()


def _parse_csv_territories(raw: str) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    for chunk in raw.split(";"):
        token = chunk.strip()
        if not token:
            continue
        if ":" in token:
            terr, price = token.split(":", 1)
            items.append({"territory": terr.strip().upper(), "price": price.strip()})
        else:
            items.append({"territory": token.strip().upper(), "price": ""})
    return items


def load_winback_plan(plan_path: Path, only: set[str] | None = None) -> list[dict[str, Any]]:
    """Load declarative Win-Back Offer plan entries from a `.json` or `.csv` file."""
    if not plan_path.is_file():
        raise FileNotFoundError(f"Win-Back plan file not found: {plan_path}")

    entries: list[dict[str, Any]] = []
    if plan_path.suffix.lower() == ".json":
        raw_obj = json.loads(plan_path.read_text(encoding="utf-8"))
        if isinstance(raw_obj, dict) and isinstance(raw_obj.get("offers"), list):
            raw_list = raw_obj["offers"]
        elif isinstance(raw_obj, list):
            raw_list = raw_obj
        else:
            raise ValueError("JSON plan must be a list of offers or an object containing an 'offers' list.")
        entries = [dict(item) for item in raw_list]
    elif plan_path.suffix.lower() == ".csv":
        with plan_path.open("r", encoding="utf-8-sig", newline="") as fh:
            reader = csv.DictReader(fh)
            for row in reader:
                entry: dict[str, Any] = {k: (v.strip() if isinstance(v, str) else v) for k, v in row.items()}
                raw_terrs = entry.get("territories") or ""
                entry["territories"] = _parse_csv_territories(raw_terrs) if raw_terrs else []
                entries.append(entry)
    else:
        raise ValueError(f"Unsupported plan extension {plan_path.suffix!r}; use .json or .csv.")

    if only is not None:
        filtered: list[dict[str, Any]] = []
        for entry in entries:
            ref = str(entry.get("reference_name") or "").strip()
            oid = str(entry.get("offer_id") or "").strip()
            if ref in only or (oid and oid in only):
                filtered.append(entry)
        return filtered

    return entries


def validate_winback_entry(entry: dict[str, Any]) -> list[str]:
    """Validate a single Win-Back Offer plan entry against Apple eligibility and immutability rules."""
    errors: list[str] = []

    action = str(entry.get("action") or "").strip().lower()
    if action not in VALID_ACTIONS:
        errors.append(f"Invalid action {action!r}; expected one of {VALID_ACTIONS}.")

    ref_name = str(entry.get("reference_name") or "").strip()
    if not ref_name:
        errors.append("Missing required 'reference_name'.")

    # Validate dates
    start_dt: date | None = None
    end_dt: date | None = None
    try:
        start_dt = _parse_date(entry.get("start_date"))
    except ValueError as exc:
        errors.append(f"start_date: {exc}")
    try:
        end_dt = _parse_date(entry.get("end_date"))
    except ValueError as exc:
        errors.append(f"end_date: {exc}")
    if start_dt and end_dt and start_dt >= end_dt:
        errors.append(f"start_date ({start_dt}) must be earlier than end_date ({end_dt}).")

    # Validate enums when supplied
    priority = str(entry.get("priority") or "").strip().upper()
    if priority and priority not in VALID_PRIORITIES:
        errors.append(f"Invalid priority {priority!r}; expected one of {VALID_PRIORITIES}.")

    promo_intent = str(entry.get("promotion_intent") or "").strip().upper()
    if promo_intent and promo_intent not in VALID_PROMOTION_INTENTS:
        errors.append(
            f"Invalid promotion_intent {promo_intent!r}; expected one of {VALID_PROMOTION_INTENTS}."
        )

    # Validate integer eligibility bounds when supplied
    paid_months: int | None = None
    min_since: int | None = None
    max_since: int | None = None
    wait_months: int | None = None
    try:
        paid_months = _parse_optional_int(entry.get("paid_sub_duration_months"))
        if paid_months is not None and paid_months < 1:
            errors.append("paid_sub_duration_months must be >= 1.")
    except ValueError:
        errors.append("paid_sub_duration_months must be an integer.")
    try:
        min_since = _parse_optional_int(entry.get("time_since_last_subscribed_min_months"))
        if min_since is not None and min_since < 1:
            errors.append("time_since_last_subscribed_min_months must be >= 1.")
    except ValueError:
        errors.append("time_since_last_subscribed_min_months must be an integer.")
    try:
        max_since = _parse_optional_int(entry.get("time_since_last_subscribed_max_months"))
        if max_since is not None and max_since < 1:
            errors.append("time_since_last_subscribed_max_months must be >= 1.")
    except ValueError:
        errors.append("time_since_last_subscribed_max_months must be an integer.")
    if min_since is not None and max_since is not None and min_since > max_since:
        errors.append(
            f"time_since_last_subscribed_min_months ({min_since}) cannot exceed max ({max_since})."
        )
    try:
        wait_months = _parse_optional_int(entry.get("wait_between_offers_months"))
        if wait_months is not None and wait_months < 1:
            errors.append("wait_between_offers_months must be >= 1.")
    except ValueError:
        errors.append("wait_between_offers_months must be an integer.")

    if action == "create":
        if not str(entry.get("subscription_id") or "").strip():
            errors.append("create requires 'subscription_id'.")
        if not str(entry.get("offer_reference_id") or "").strip():
            errors.append("create requires 'offer_reference_id'.")

        mode = str(entry.get("offer_mode") or "").strip().upper()
        if mode not in VALID_OFFER_MODES:
            errors.append(f"create requires valid offer_mode in {VALID_OFFER_MODES} (got {mode!r}).")

        duration = str(entry.get("duration") or "").strip().upper()
        if duration not in VALID_DURATIONS:
            errors.append(f"create requires valid duration in {VALID_DURATIONS} (got {duration!r}).")

        try:
            period_count = _parse_optional_int(entry.get("period_count"))
            if period_count is None or period_count < 1:
                errors.append("create requires period_count >= 1.")
        except ValueError:
            errors.append("period_count must be an integer.")

        if not priority:
            errors.append("create requires 'priority' (HIGH or NORMAL).")
        if start_dt is None:
            errors.append("create requires 'start_date' (YYYY-MM-DD).")
        if paid_months is None:
            errors.append("create requires 'paid_sub_duration_months'.")
        if min_since is None or max_since is None:
            errors.append(
                "create requires both 'time_since_last_subscribed_min_months' and 'time_since_last_subscribed_max_months'."
            )

        territories = entry.get("territories")
        if not isinstance(territories, list) or not territories:
            errors.append("create requires non-empty 'territories' list.")
        else:
            for idx, t in enumerate(territories):
                if not isinstance(t, dict):
                    errors.append(f"territories[{idx}] must be an object with territory/price.")
                    continue
                code = str(t.get("territory") or "").strip().upper()
                if not TERRITORY_RE.match(code):
                    errors.append(f"territories[{idx}].territory must be a 3-letter ISO code (got {code!r}).")
                if mode in ("PAY_AS_YOU_GO", "PAY_UP_FRONT"):
                    raw_price = str(t.get("price") or "").strip()
                    try:
                        dec = Decimal(raw_price)
                        if dec < 0:
                            errors.append(f"territories[{idx}].price must be non-negative.")
                    except (InvalidOperation, ValueError):
                        errors.append(
                            f"territories[{idx}].price must be a valid decimal for {mode} (got {raw_price!r})."
                        )

    elif action == "update":
        if not str(entry.get("offer_id") or "").strip():
            errors.append("update requires 'offer_id'.")

        # Apple immutability enforcement: territories, offer_mode, and duration cannot be changed via PATCH.
        if entry.get("territories"):
            errors.append(
                "Apple forbids modifying 'territories' on an existing Win-Back Offer; create a new offer instead."
            )
        if str(entry.get("offer_mode") or "").strip():
            errors.append(
                "Apple forbids modifying 'offer_mode' on an existing Win-Back Offer via PATCH."
            )
        if str(entry.get("duration") or "").strip():
            errors.append(
                "Apple forbids modifying 'duration' on an existing Win-Back Offer via PATCH."
            )

        mutable_present = any(
            [
                priority,
                promo_intent,
                start_dt is not None,
                end_dt is not None,
                paid_months is not None,
                min_since is not None,
                max_since is not None,
                wait_months is not None,
            ]
        )
        if not mutable_present:
            errors.append(
                "update must specify at least one mutable field (priority, start_date, end_date, promotion_intent, or eligibility window)."
            )

    return errors


def resolve_territory_price_point(
    client: ASCClient,
    *,
    subscription_id: str,
    territory: str,
    target_price: str,
) -> str:
    """Resolve an exact Apple subscriptionPricePoint ID for a territory and customer price."""
    target_dec = Decimal(str(target_price).strip())
    points, _ = client.get_all_pages(
        f"/v1/subscriptions/{subscription_id}/pricePoints",
        params={"filter[territory]": territory.strip().upper(), "limit": 200},
    )
    for pt in points:
        attrs = pt.get("attributes") or {}
        raw_cp = str(attrs.get("customerPrice") or "").strip()
        if not raw_cp:
            continue
        try:
            if Decimal(raw_cp) == target_dec:
                return str(pt["id"])
        except InvalidOperation:
            continue
    raise ValueError(
        f"No matching subscriptionPricePoint found for subscription={subscription_id}, "
        f"territory={territory}, target_price={target_price}."
    )


def build_create_winback_payload(
    entry: dict[str, Any],
    resolved_prices: list[dict[str, str]],
) -> dict[str, Any]:
    """Build Apple JSON:API payload for POST /v1/winBackOffers with inline winBackOfferPrices."""
    attrs: dict[str, Any] = {
        "referenceName": str(entry["reference_name"]).strip(),
        "offerId": str(entry["offer_reference_id"]).strip(),
        "duration": str(entry["duration"]).strip().upper(),
        "offerMode": str(entry["offer_mode"]).strip().upper(),
        "periodCount": int(str(entry["period_count"]).strip()),
        "customerEligibilityPaidSubscriptionDurationInMonths": int(
            str(entry["paid_sub_duration_months"]).strip()
        ),
        "customerEligibilityTimeSinceLastSubscribedInMonths": {
            "minimum": int(str(entry["time_since_last_subscribed_min_months"]).strip()),
            "maximum": int(str(entry["time_since_last_subscribed_max_months"]).strip()),
        },
        "startDate": str(entry["start_date"]).strip(),
        "priority": str(entry["priority"]).strip().upper(),
    }
    if str(entry.get("end_date") or "").strip():
        attrs["endDate"] = str(entry["end_date"]).strip()
    if str(entry.get("promotion_intent") or "").strip():
        attrs["promotionIntent"] = str(entry["promotion_intent"]).strip().upper()
    wait_m = _parse_optional_int(entry.get("wait_between_offers_months"))
    if wait_m is not None:
        attrs["customerEligibilityWaitBetweenOffersInMonths"] = wait_m

    price_refs: list[dict[str, str]] = []
    included_prices: list[dict[str, Any]] = []
    for idx, rp in enumerate(resolved_prices):
        placeholder_id = f"${{price-{idx}}}"
        price_refs.append({"type": "winBackOfferPrices", "id": placeholder_id})
        price_rel: dict[str, Any] = {
            "territory": {"data": {"type": "territories", "id": rp["territory"]}},
        }
        if rp.get("price_point_id"):
            price_rel["subscriptionPricePoint"] = {
                "data": {"type": "subscriptionPricePoints", "id": rp["price_point_id"]}
            }
        included_prices.append(
            {
                "type": "winBackOfferPrices",
                "id": placeholder_id,
                "relationships": price_rel,
            }
        )

    return {
        "data": {
            "type": "winBackOffers",
            "attributes": attrs,
            "relationships": {
                "subscription": {
                    "data": {
                        "type": "subscriptions",
                        "id": str(entry["subscription_id"]).strip(),
                    }
                },
                "prices": {"data": price_refs},
            },
        },
        "included": included_prices,
    }


def build_update_winback_payload(entry: dict[str, Any]) -> dict[str, Any]:
    """Build Apple JSON:API payload for PATCH /v1/winBackOffers/{id} (mutable fields only)."""
    attrs: dict[str, Any] = {}
    if str(entry.get("priority") or "").strip():
        attrs["priority"] = str(entry["priority"]).strip().upper()
    if str(entry.get("promotion_intent") or "").strip():
        attrs["promotionIntent"] = str(entry["promotion_intent"]).strip().upper()
    if str(entry.get("start_date") or "").strip():
        attrs["startDate"] = str(entry["start_date"]).strip()
    if str(entry.get("end_date") or "").strip():
        attrs["endDate"] = str(entry["end_date"]).strip()

    paid_m = _parse_optional_int(entry.get("paid_sub_duration_months"))
    if paid_m is not None:
        attrs["customerEligibilityPaidSubscriptionDurationInMonths"] = paid_m

    min_s = _parse_optional_int(entry.get("time_since_last_subscribed_min_months"))
    max_s = _parse_optional_int(entry.get("time_since_last_subscribed_max_months"))
    if min_s is not None or max_s is not None:
        window: dict[str, int] = {}
        if min_s is not None:
            window["minimum"] = min_s
        if max_s is not None:
            window["maximum"] = max_s
        attrs["customerEligibilityTimeSinceLastSubscribedInMonths"] = window

    wait_m = _parse_optional_int(entry.get("wait_between_offers_months"))
    if wait_m is not None:
        attrs["customerEligibilityWaitBetweenOffersInMonths"] = wait_m

    return {
        "data": {
            "type": "winBackOffers",
            "id": str(entry["offer_id"]).strip(),
            "attributes": attrs,
        }
    }


def load_completed_winback_ops(log_csv: Path) -> set[tuple[str, str]]:
    """Return `(action, reference_name)` tuples already recorded as CREATED or UPDATED."""
    completed: set[tuple[str, str]] = set()
    if not log_csv.is_file():
        return completed
    with log_csv.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            if (row.get("result") or "").strip().upper() in ("CREATED", "UPDATED"):
                completed.add(
                    (
                        (row.get("action") or "").strip().lower(),
                        (row.get("reference_name") or "").strip(),
                    )
                )
    return completed


def _sanitize_detail(detail: str) -> str:
    return " ".join(str(detail).splitlines()).strip()


def run_winback_plan(
    client: ASCClient,
    *,
    entries: list[dict[str, Any]],
    log_csv: Path = DEFAULT_LOG_CSV,
    apply: bool = False,
    delay: float = 0.2,
) -> tuple[int, dict[str, int]]:
    """Validate declarative Win-Back Offer plan, resolve price points, and dry-run or apply."""
    stats: dict[str, int] = {
        "CREATED": 0,
        "UPDATED": 0,
        "WOULD_CREATE": 0,
        "WOULD_UPDATE": 0,
        "SKIPPED_IDEMPOTENT": 0,
        "CONFLICT_409": 0,
        "FAILED": 0,
        "VALIDATION_ERRORS": 0,
    }

    if not apply and client.allow_mutations:
        raise RuntimeError(
            "Safety violation: run_winback_plan in dry-run mode requires allow_mutations=False."
        )
    if apply and not client.allow_mutations:
        raise RuntimeError("run_winback_plan called with apply=True but client.allow_mutations is False.")

    # Step 1: Hard offline validation gate BEFORE any HTTP calls.
    validation_failures: list[tuple[str, list[str]]] = []
    for idx, entry in enumerate(entries, start=1):
        label = str(entry.get("reference_name") or f"entry#{idx}").strip()
        errs = validate_winback_entry(entry)
        if errs:
            validation_failures.append((label, errs))

    if validation_failures:
        stats["VALIDATION_ERRORS"] = sum(len(e) for _, e in validation_failures)
        print("\n[WIN-BACK PLAN VALIDATION ERRORS — ABORTING BEFORE ANY API CALL]")
        for label, errs in validation_failures:
            for err in errs:
                print(f"  ERROR [{label}]: {err}")
        print(f"HTTP Requests: {client.format_request_counts()}")
        return 1, stats

    completed_ops = load_completed_winback_ops(log_csv)

    if not apply:
        print("\n=== Win-Back Offers DRY-RUN Preview ===")
        for entry in entries:
            action = str(entry["action"]).strip().lower()
            ref_name = str(entry["reference_name"]).strip()
            if (action, ref_name) in completed_ops:
                stats["SKIPPED_IDEMPOTENT"] += 1
                print(f"  [SKIPPED_IDEMPOTENT] {action} {ref_name}")
                continue

            if action == "create":
                sub_id = str(entry["subscription_id"]).strip()
                mode = str(entry["offer_mode"]).strip().upper()
                try:
                    resolved = []
                    for t in entry.get("territories") or []:
                        terr = str(t["territory"]).strip().upper()
                        pp_id = ""
                        if mode in ("PAY_AS_YOU_GO", "PAY_UP_FRONT"):
                            pp_id = resolve_territory_price_point(
                                client,
                                subscription_id=sub_id,
                                territory=terr,
                                target_price=str(t["price"]),
                            )
                        resolved.append({"territory": terr, "price_point_id": pp_id})
                    stats["WOULD_CREATE"] += 1
                    print(
                        f"  [WOULD_CREATE] {ref_name} sub={sub_id} mode={mode} "
                        f"territories={len(resolved)}"
                    )
                except Exception as exc:
                    stats["FAILED"] += 1
                    print(f"  [FAILED_PRICE_RESOLUTION] {ref_name}: {exc}")
            else:
                offer_id = str(entry["offer_id"]).strip()
                payload = build_update_winback_payload(entry)
                fields = ",".join(sorted(payload["data"]["attributes"].keys()))
                stats["WOULD_UPDATE"] += 1
                print(f"  [WOULD_UPDATE] {ref_name} offer_id={offer_id} fields=[{fields}]")

        print(
            f"\n[SAFE MODE] DRY-RUN complete. WOULD_CREATE={stats['WOULD_CREATE']} | "
            f"WOULD_UPDATE={stats['WOULD_UPDATE']} | SKIPPED_IDEMPOTENT={stats['SKIPPED_IDEMPOTENT']} | "
            f"FAILED={stats['FAILED']} | HTTP Requests: {client.format_request_counts()}"
        )
        return (0 if stats["FAILED"] == 0 else 1), stats

    # Apply mode: immediate fsync logging.
    log_csv.parent.mkdir(parents=True, exist_ok=True)
    write_header = (not log_csv.exists()) or (log_csv.stat().st_size == 0)
    effective_delay = max(0.0, float(delay))

    with log_csv.open("a", encoding="utf-8", newline="") as log_fh:
        writer = csv.DictWriter(log_fh, fieldnames=WINBACK_LOG_HEADERS, lineterminator="\n")
        if write_header:
            writer.writeheader()
            log_fh.flush()
            os.fsync(log_fh.fileno())

        def record_log(
            *,
            action: str,
            reference_name: str,
            subscription_id: str,
            offer_id: str,
            http_status: int | str,
            result: str,
            detail: str,
        ) -> None:
            writer.writerow(
                {
                    "timestamp_utc": utc_now_iso(),
                    "action": action,
                    "reference_name": reference_name,
                    "subscription_id": subscription_id,
                    "offer_id": offer_id,
                    "http_status": str(http_status),
                    "result": result,
                    "detail": _sanitize_detail(detail),
                }
            )
            log_fh.flush()
            os.fsync(log_fh.fileno())

        mutations_sent = 0
        for entry in entries:
            action = str(entry["action"]).strip().lower()
            ref_name = str(entry["reference_name"]).strip()
            sub_id = str(entry.get("subscription_id") or "").strip()
            offer_id = str(entry.get("offer_id") or "").strip()

            if (action, ref_name) in completed_ops:
                stats["SKIPPED_IDEMPOTENT"] += 1
                print(f"  [SKIPPED_IDEMPOTENT] {action} {ref_name}")
                continue

            if action == "create":
                mode = str(entry["offer_mode"]).strip().upper()
                try:
                    resolved_prices: list[dict[str, str]] = []
                    for t in entry.get("territories") or []:
                        terr = str(t["territory"]).strip().upper()
                        pp_id = ""
                        if mode in ("PAY_AS_YOU_GO", "PAY_UP_FRONT"):
                            pp_id = resolve_territory_price_point(
                                client,
                                subscription_id=sub_id,
                                territory=terr,
                                target_price=str(t["price"]),
                            )
                        resolved_prices.append({"territory": terr, "price_point_id": pp_id})
                    payload = build_create_winback_payload(entry, resolved_prices)
                except Exception as exc:
                    stats["FAILED"] += 1
                    record_log(
                        action="create",
                        reference_name=ref_name,
                        subscription_id=sub_id,
                        offer_id="",
                        http_status="",
                        result="FAILED",
                        detail=str(exc),
                    )
                    print(f"  [FAILED] create {ref_name}: {exc}")
                    continue

                if mutations_sent > 0 and effective_delay > 0:
                    time.sleep(effective_delay)

                try:
                    resp = client.post("/v1/winBackOffers", payload)
                    mutations_sent += 1
                except Exception as exc:
                    stats["FAILED"] += 1
                    record_log(
                        action="create",
                        reference_name=ref_name,
                        subscription_id=sub_id,
                        offer_id="",
                        http_status="",
                        result="FAILED",
                        detail=str(exc),
                    )
                    print(f"  [FAILED] POST {ref_name}: {exc}")
                    continue

                if 200 <= resp.status_code < 300:
                    created_id = ""
                    try:
                        created_id = str((resp.json().get("data") or {}).get("id") or "")
                    except Exception:
                        created_id = ""
                    stats["CREATED"] += 1
                    completed_ops.add((action, ref_name))
                    record_log(
                        action="create",
                        reference_name=ref_name,
                        subscription_id=sub_id,
                        offer_id=created_id,
                        http_status=resp.status_code,
                        result="CREATED",
                        detail="OK",
                    )
                    print(f"  [CREATED] {ref_name} -> offer_id={created_id} HTTP {resp.status_code}")
                elif resp.status_code == 409:
                    err_msg = extract_apple_error(resp)
                    stats["CONFLICT_409"] += 1
                    record_log(
                        action="create",
                        reference_name=ref_name,
                        subscription_id=sub_id,
                        offer_id="",
                        http_status=409,
                        result="CONFLICT_409",
                        detail=err_msg,
                    )
                    print(f"  [CONFLICT_409] create {ref_name}: {err_msg}")
                else:
                    err_msg = extract_apple_error(resp)
                    stats["FAILED"] += 1
                    record_log(
                        action="create",
                        reference_name=ref_name,
                        subscription_id=sub_id,
                        offer_id="",
                        http_status=resp.status_code,
                        result="FAILED",
                        detail=err_msg,
                    )
                    print(f"  [FAILED] POST {ref_name} HTTP {resp.status_code}: {err_msg}")
            else:
                payload = build_update_winback_payload(entry)
                if mutations_sent > 0 and effective_delay > 0:
                    time.sleep(effective_delay)

                try:
                    resp = client.patch(f"/v1/winBackOffers/{offer_id}", payload)
                    mutations_sent += 1
                except Exception as exc:
                    stats["FAILED"] += 1
                    record_log(
                        action="update",
                        reference_name=ref_name,
                        subscription_id=sub_id,
                        offer_id=offer_id,
                        http_status="",
                        result="FAILED",
                        detail=str(exc),
                    )
                    print(f"  [FAILED] PATCH {ref_name}: {exc}")
                    continue

                if 200 <= resp.status_code < 300:
                    stats["UPDATED"] += 1
                    completed_ops.add((action, ref_name))
                    record_log(
                        action="update",
                        reference_name=ref_name,
                        subscription_id=sub_id,
                        offer_id=offer_id,
                        http_status=resp.status_code,
                        result="UPDATED",
                        detail="OK",
                    )
                    print(f"  [UPDATED] {ref_name} offer_id={offer_id} HTTP {resp.status_code}")
                elif resp.status_code == 409:
                    err_msg = extract_apple_error(resp)
                    stats["CONFLICT_409"] += 1
                    record_log(
                        action="update",
                        reference_name=ref_name,
                        subscription_id=sub_id,
                        offer_id=offer_id,
                        http_status=409,
                        result="CONFLICT_409",
                        detail=err_msg,
                    )
                    print(f"  [CONFLICT_409] update {ref_name}: {err_msg}")
                else:
                    err_msg = extract_apple_error(resp)
                    stats["FAILED"] += 1
                    record_log(
                        action="update",
                        reference_name=ref_name,
                        subscription_id=sub_id,
                        offer_id=offer_id,
                        http_status=resp.status_code,
                        result="FAILED",
                        detail=err_msg,
                    )
                    print(f"  [FAILED] PATCH {ref_name} HTTP {resp.status_code}: {err_msg}")

    print(
        f"\n=== Win-Back Offers Apply Summary ===\n"
        f"CREATED={stats['CREATED']} | UPDATED={stats['UPDATED']} | "
        f"SKIPPED_IDEMPOTENT={stats['SKIPPED_IDEMPOTENT']} | "
        f"CONFLICT_409={stats['CONFLICT_409']} | FAILED={stats['FAILED']}\n"
        f"HTTP Requests: {client.format_request_counts()}"
    )
    return (0 if stats["FAILED"] == 0 else 1), stats


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "App Store Connect Win-Back Offers declarative manager. "
            "Defaults to strictly read-only --dry-run unless --apply is passed."
        )
    )
    parser.add_argument(
        "--plan",
        default=str(DEFAULT_PLAN_PATH),
        help="Path to declarative .json or .csv Win-Back Offer plan (default: data/offers_and_retention/winback_plan.json).",
    )
    parser.add_argument(
        "--log-csv",
        default=str(DEFAULT_LOG_CSV),
        help="Path to idempotent fsync log CSV (default: data/offers_and_retention/winback_log.csv).",
    )
    parser.add_argument(
        "--only",
        default=None,
        help="Optional comma-separated reference_name or offer_id filter for pilot runs.",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=0.2,
        help="Throttle delay in seconds between POST/PATCH requests (default: 0.2).",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Send live POST/PATCH mutations after validation passes (default: dry-run).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    only_set: set[str] | None = None
    if args.only:
        only_set = {tok.strip() for tok in args.only.split(",") if tok.strip()}

    entries = load_winback_plan(Path(args.plan), only=only_set)
    if not entries:
        print("No matching Win-Back Offer plan entries found; nothing to process.")
        return 0

    client = ASCClient.from_env(allow_mutations=bool(args.apply))
    code, _ = run_winback_plan(
        client,
        entries=entries,
        log_csv=Path(args.log_csv),
        apply=bool(args.apply),
        delay=args.delay,
    )
    return code


if __name__ == "__main__":
    raise SystemExit(main())
