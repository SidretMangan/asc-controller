#!/usr/bin/env python3
"""App Store Connect customer review developer response manager.

Defaults to strictly read-only --dry-run (ASCClient(allow_mutations=False)).
Requires explicit --apply to send POST /v1/customerReviewResponses or
DELETE /v1/customerReviewResponses/{id}. Enforces Apple's 5,970-character limit,
fail-closed live existing-response protection (never overwrites without --overwrite),
pilot filtering via --only, and fsync-flushed idempotent logging.
"""

from __future__ import annotations

import argparse
import csv
import os
import sys
import time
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
    extract_apple_error,
)
from fetch_reviews import (  # noqa: E402
    DEFAULT_OUTPUT_DIR,
    utc_now_iso,
)

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

DEFAULT_DRAFT_CSV = DEFAULT_OUTPUT_DIR / "responses_draft.csv"
DEFAULT_LOG_CSV = DEFAULT_OUTPUT_DIR / "responses_log.csv"

MAX_RESPONSE_BODY_LENGTH = 5970

RESPONSES_LOG_HEADERS: tuple[str, ...] = (
    "timestamp_utc",
    "review_id",
    "action",
    "existing_response_id",
    "response_id",
    "http_status",
    "result",
    "detail",
)


def validate_response_draft(
    review_id: str,
    response_body: str,
    *,
    delete_mode: bool = False,
) -> list[str]:
    """Validate a single customer review response draft against Apple's limits."""
    errors: list[str] = []
    if not str(review_id or "").strip():
        errors.append("Missing required 'review_id'.")
    if not delete_mode:
        body = str(response_body or "")
        if not body.strip():
            errors.append("Response body cannot be empty or whitespace-only.")
        elif len(body) > MAX_RESPONSE_BODY_LENGTH:
            errors.append(
                f"Response body exceeds Apple limit ({len(body)}/{MAX_RESPONSE_BODY_LENGTH} chars)."
            )
    return errors


def build_response_payload(review_id: str, response_body: str) -> dict[str, Any]:
    """Build the official Apple JSON:API payload for POST /v1/customerReviewResponses."""
    return {
        "data": {
            "type": "customerReviewResponses",
            "attributes": {
                "responseBody": response_body,
            },
            "relationships": {
                "review": {
                    "data": {
                        "type": "customerReviews",
                        "id": review_id,
                    }
                }
            },
        }
    }


def extract_existing_response(review_json: dict[str, Any]) -> dict[str, Any] | None:
    """Extract an existing customerReviewResponse object from GET /v1/customerReviews/{id}?include=response."""
    data = review_json.get("data") or {}
    rel_data = ((data.get("relationships") or {}).get("response") or {}).get("data")
    if not isinstance(rel_data, dict):
        return None
    resp_id = str(rel_data.get("id") or "").strip()
    if not resp_id:
        return None

    for inc in review_json.get("included") or []:
        if inc.get("type") == "customerReviewResponses" and str(inc.get("id") or "") == resp_id:
            return inc

    return {
        "type": "customerReviewResponses",
        "id": resp_id,
        "attributes": {},
    }


def load_drafts_csv(csv_path: Path, only_ids: set[str] | None = None) -> list[dict[str, str]]:
    if not csv_path.is_file():
        raise FileNotFoundError(f"Response drafts CSV not found: {csv_path}")
    drafts: list[dict[str, str]] = []
    with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            rid = str(row.get("review_id") or "").strip()
            if only_ids is not None and rid not in only_ids:
                continue
            drafts.append(
                {
                    "review_id": rid,
                    "response_body": str(row.get("response_body") or ""),
                }
            )
    return drafts


def load_completed_reviews(log_csv: Path, *, delete_mode: bool = False) -> set[str]:
    """Return review IDs already completed in responses_log.csv for idempotent resume."""
    completed: set[str] = set()
    if not log_csv.is_file():
        return completed
    terminal_results = {"DELETED", "ALREADY_DELETED_404"} if delete_mode else {"RESPONDED"}
    with log_csv.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            if (row.get("result") or "").strip().upper() in terminal_results:
                rid = (row.get("review_id") or "").strip()
                if rid:
                    completed.add(rid)
    return completed


def _sanitize_detail(detail: str) -> str:
    return " ".join(str(detail).splitlines()).strip()


def run_respond(
    client: ASCClient,
    *,
    drafts: list[dict[str, str]],
    log_csv: Path = DEFAULT_LOG_CSV,
    apply: bool = False,
    overwrite: bool = False,
    delete_existing: bool = False,
    delay: float = 0.2,
) -> tuple[int, dict[str, int]]:
    """Validate drafts, perform fail-closed live pre-checks, and dry-run or apply mutations."""
    stats: dict[str, int] = {
        "RESPONDED": 0,
        "DELETED": 0,
        "ALREADY_DELETED_404": 0,
        "WOULD_POST": 0,
        "WOULD_OVERWRITE": 0,
        "WOULD_DELETE": 0,
        "SKIPPED_IDEMPOTENT": 0,
        "SKIPPED_EXISTING_RESPONSE": 0,
        "SKIPPED_NO_EXISTING_RESPONSE": 0,
        "SKIPPED_SAFETY_GUARD": 0,
        "CONFLICT_409": 0,
        "FAILED": 0,
        "VALIDATION_ERRORS": 0,
    }

    if not apply and client.allow_mutations:
        raise RuntimeError(
            "Safety violation: run_respond in dry-run mode requires allow_mutations=False."
        )
    if apply and not client.allow_mutations:
        raise RuntimeError("run_respond called with apply=True but client.allow_mutations is False.")

    # Step 1: Hard offline draft validation BEFORE any API call or mutation.
    all_errors: list[tuple[str, list[str]]] = []
    for idx, draft in enumerate(drafts, start=1):
        rid = str(draft.get("review_id") or "").strip()
        body = str(draft.get("response_body") or "")
        errs = validate_response_draft(rid, body, delete_mode=delete_existing)
        if errs:
            all_errors.append((rid or f"row#{idx}", errs))

    if all_errors:
        stats["VALIDATION_ERRORS"] = sum(len(e) for _, e in all_errors)
        print("\n[VALIDATION ERRORS — ABORTING BEFORE ANY API MUTATION]")
        for label, errs in all_errors:
            for err in errs:
                print(f"  ERROR [{label}]: {err}")
        print(f"HTTP Requests: {client.format_request_counts()}")
        return 1, stats

    completed_ids = (
        set()
        if (overwrite and not delete_existing)
        else load_completed_reviews(log_csv, delete_mode=delete_existing)
    )

    action_label = "DELETE" if delete_existing else ("OVERWRITE_POST" if overwrite else "POST")

    if not apply:
        print(f"\n=== Customer Reviews DRY-RUN Preview (action={action_label}) ===")
        for draft in drafts:
            review_id = draft["review_id"]
            if review_id in completed_ids:
                stats["SKIPPED_IDEMPOTENT"] += 1
                print(f"  [SKIPPED_IDEMPOTENT] {review_id}")
                continue

            try:
                check_resp = client.get(
                    f"/v1/customerReviews/{review_id}",
                    params={"include": "response"},
                )
            except Exception as exc:
                stats["SKIPPED_SAFETY_GUARD"] += 1
                print(f"  [SKIPPED_SAFETY_GUARD] {review_id}: live GET exception: {exc}")
                continue

            if not (200 <= check_resp.status_code < 300):
                stats["SKIPPED_SAFETY_GUARD"] += 1
                err_msg = extract_apple_error(check_resp)
                print(
                    f"  [SKIPPED_SAFETY_GUARD] {review_id}: live GET HTTP {check_resp.status_code}: {err_msg}"
                )
                continue

            existing = extract_existing_response(check_resp.json())
            existing_id = str(existing["id"]) if existing else ""

            if delete_existing:
                if not existing:
                    stats["SKIPPED_NO_EXISTING_RESPONSE"] += 1
                    print(f"  [SKIPPED_NO_EXISTING_RESPONSE] {review_id}")
                else:
                    stats["WOULD_DELETE"] += 1
                    print(f"  [WOULD_DELETE] {review_id} -> response {existing_id}")
            else:
                if existing and not overwrite:
                    stats["SKIPPED_EXISTING_RESPONSE"] += 1
                    state = str((existing.get("attributes") or {}).get("state") or "")
                    print(
                        f"  [SKIPPED_EXISTING_RESPONSE] {review_id} "
                        f"(existing={existing_id}, state={state})"
                    )
                elif existing and overwrite:
                    stats["WOULD_OVERWRITE"] += 1
                    print(
                        f"  [WOULD_OVERWRITE] {review_id} (existing={existing_id}, "
                        f"len={len(draft['response_body'])})"
                    )
                else:
                    stats["WOULD_POST"] += 1
                    print(f"  [WOULD_POST] {review_id} (len={len(draft['response_body'])})")

        print(
            f"\n[SAFE MODE] DRY-RUN complete. WOULD_POST={stats['WOULD_POST']} | "
            f"WOULD_OVERWRITE={stats['WOULD_OVERWRITE']} | WOULD_DELETE={stats['WOULD_DELETE']} | "
            f"SKIPPED_EXISTING_RESPONSE={stats['SKIPPED_EXISTING_RESPONSE']} | "
            f"HTTP Requests: {client.format_request_counts()}"
        )
        return 0, stats

    # Apply mode: immediate fsync logging per processed review.
    log_csv.parent.mkdir(parents=True, exist_ok=True)
    write_header = (not log_csv.exists()) or (log_csv.stat().st_size == 0)
    effective_delay = max(0.0, float(delay))

    with log_csv.open("a", encoding="utf-8", newline="") as log_fh:
        writer = csv.DictWriter(log_fh, fieldnames=RESPONSES_LOG_HEADERS, lineterminator="\n")
        if write_header:
            writer.writeheader()
            log_fh.flush()
            os.fsync(log_fh.fileno())

        def record_log(
            *,
            review_id: str,
            action: str,
            existing_response_id: str,
            response_id: str,
            http_status: int | str,
            result: str,
            detail: str,
        ) -> None:
            writer.writerow(
                {
                    "timestamp_utc": utc_now_iso(),
                    "review_id": review_id,
                    "action": action,
                    "existing_response_id": existing_response_id,
                    "response_id": response_id,
                    "http_status": str(http_status),
                    "result": result,
                    "detail": _sanitize_detail(detail),
                }
            )
            log_fh.flush()
            os.fsync(log_fh.fileno())

        mutations_sent = 0
        for draft in drafts:
            review_id = draft["review_id"]
            response_body = draft["response_body"]

            if review_id in completed_ids:
                stats["SKIPPED_IDEMPOTENT"] += 1
                print(f"  [SKIPPED_IDEMPOTENT] {review_id}")
                continue

            # Fail-closed live pre-check before any POST/DELETE.
            try:
                check_resp = client.get(
                    f"/v1/customerReviews/{review_id}",
                    params={"include": "response"},
                )
            except Exception as exc:
                stats["SKIPPED_SAFETY_GUARD"] += 1
                detail = f"Live review GET exception: {exc}"
                record_log(
                    review_id=review_id,
                    action=action_label,
                    existing_response_id="",
                    response_id="",
                    http_status="",
                    result="SKIPPED_SAFETY_GUARD",
                    detail=detail,
                )
                print(f"  [SKIPPED_SAFETY_GUARD] {review_id}: {detail}")
                continue

            if not (200 <= check_resp.status_code < 300):
                stats["SKIPPED_SAFETY_GUARD"] += 1
                err_msg = extract_apple_error(check_resp)
                record_log(
                    review_id=review_id,
                    action=action_label,
                    existing_response_id="",
                    response_id="",
                    http_status=check_resp.status_code,
                    result="SKIPPED_SAFETY_GUARD",
                    detail=f"Live review GET failed: {err_msg}",
                )
                print(
                    f"  [SKIPPED_SAFETY_GUARD] {review_id}: HTTP {check_resp.status_code}: {err_msg}"
                )
                continue

            existing = extract_existing_response(check_resp.json())
            existing_id = str(existing["id"]) if existing else ""

            if delete_existing:
                if not existing:
                    stats["SKIPPED_NO_EXISTING_RESPONSE"] += 1
                    record_log(
                        review_id=review_id,
                        action="DELETE",
                        existing_response_id="",
                        response_id="",
                        http_status="",
                        result="SKIPPED_NO_EXISTING_RESPONSE",
                        detail="Review has no existing response.",
                    )
                    print(f"  [SKIPPED_NO_EXISTING_RESPONSE] {review_id}")
                    continue

                if mutations_sent > 0 and effective_delay > 0:
                    time.sleep(effective_delay)

                try:
                    del_resp = client.delete(f"/v1/customerReviewResponses/{existing_id}")
                    mutations_sent += 1
                except Exception as exc:
                    stats["FAILED"] += 1
                    record_log(
                        review_id=review_id,
                        action="DELETE",
                        existing_response_id=existing_id,
                        response_id="",
                        http_status="",
                        result="FAILED",
                        detail=str(exc),
                    )
                    print(f"  [FAILED] DELETE {review_id}: {exc}")
                    continue

                if del_resp.status_code == 204 or 200 <= del_resp.status_code < 300:
                    stats["DELETED"] += 1
                    completed_ids.add(review_id)
                    record_log(
                        review_id=review_id,
                        action="DELETE",
                        existing_response_id=existing_id,
                        response_id="",
                        http_status=del_resp.status_code,
                        result="DELETED",
                        detail="OK",
                    )
                    print(f"  [DELETED] {review_id} (response {existing_id}) HTTP {del_resp.status_code}")
                elif del_resp.status_code == 404:
                    stats["ALREADY_DELETED_404"] += 1
                    completed_ids.add(review_id)
                    record_log(
                        review_id=review_id,
                        action="DELETE",
                        existing_response_id=existing_id,
                        response_id="",
                        http_status=404,
                        result="ALREADY_DELETED_404",
                        detail="Response already absent.",
                    )
                    print(f"  [ALREADY_DELETED_404] {review_id} (response {existing_id})")
                else:
                    err_msg = extract_apple_error(del_resp)
                    stats["FAILED"] += 1
                    record_log(
                        review_id=review_id,
                        action="DELETE",
                        existing_response_id=existing_id,
                        response_id="",
                        http_status=del_resp.status_code,
                        result="FAILED",
                        detail=err_msg,
                    )
                    print(f"  [FAILED] DELETE {review_id} HTTP {del_resp.status_code}: {err_msg}")
                continue

            # Normal POST / overwrite POST mode:
            if existing and not overwrite:
                stats["SKIPPED_EXISTING_RESPONSE"] += 1
                state = str((existing.get("attributes") or {}).get("state") or "")
                record_log(
                    review_id=review_id,
                    action="POST",
                    existing_response_id=existing_id,
                    response_id="",
                    http_status="",
                    result="SKIPPED_EXISTING_RESPONSE",
                    detail=f"Existing response {existing_id} (state={state}); pass --overwrite to replace.",
                )
                print(
                    f"  [SKIPPED_EXISTING_RESPONSE] {review_id} (existing={existing_id}, state={state})"
                )
                continue

            if mutations_sent > 0 and effective_delay > 0:
                time.sleep(effective_delay)

            payload = build_response_payload(review_id, response_body)
            post_action = "OVERWRITE_POST" if existing else "POST"
            try:
                post_resp = client.post("/v1/customerReviewResponses", payload)
                mutations_sent += 1
            except Exception as exc:
                stats["FAILED"] += 1
                record_log(
                    review_id=review_id,
                    action=post_action,
                    existing_response_id=existing_id,
                    response_id="",
                    http_status="",
                    result="FAILED",
                    detail=str(exc),
                )
                print(f"  [FAILED] POST {review_id}: {exc}")
                continue

            if 200 <= post_resp.status_code < 300:
                new_id = ""
                try:
                    new_id = str((post_resp.json().get("data") or {}).get("id") or "")
                except Exception:
                    new_id = ""
                stats["RESPONDED"] += 1
                completed_ids.add(review_id)
                record_log(
                    review_id=review_id,
                    action=post_action,
                    existing_response_id=existing_id,
                    response_id=new_id,
                    http_status=post_resp.status_code,
                    result="RESPONDED",
                    detail="OK",
                )
                print(f"  [RESPONDED] {review_id} -> response {new_id} HTTP {post_resp.status_code}")
            elif post_resp.status_code == 409:
                err_msg = extract_apple_error(post_resp)
                stats["CONFLICT_409"] += 1
                record_log(
                    review_id=review_id,
                    action=post_action,
                    existing_response_id=existing_id,
                    response_id="",
                    http_status=409,
                    result="CONFLICT_409",
                    detail=err_msg,
                )
                print(f"  [CONFLICT_409] {review_id}: {err_msg}")
            else:
                err_msg = extract_apple_error(post_resp)
                stats["FAILED"] += 1
                record_log(
                    review_id=review_id,
                    action=post_action,
                    existing_response_id=existing_id,
                    response_id="",
                    http_status=post_resp.status_code,
                    result="FAILED",
                    detail=err_msg,
                )
                print(f"  [FAILED] POST {review_id} HTTP {post_resp.status_code}: {err_msg}")

    print(
        f"\n=== Customer Reviews Apply Summary ===\n"
        f"RESPONDED={stats['RESPONDED']} | DELETED={stats['DELETED']} | "
        f"SKIPPED_IDEMPOTENT={stats['SKIPPED_IDEMPOTENT']} | "
        f"SKIPPED_EXISTING_RESPONSE={stats['SKIPPED_EXISTING_RESPONSE']} | "
        f"SKIPPED_NO_EXISTING_RESPONSE={stats['SKIPPED_NO_EXISTING_RESPONSE']} | "
        f"SKIPPED_SAFETY_GUARD={stats['SKIPPED_SAFETY_GUARD']} | "
        f"CONFLICT_409={stats['CONFLICT_409']} | FAILED={stats['FAILED']}\n"
        f"HTTP Requests: {client.format_request_counts()}"
    )
    exit_code = 0 if stats["FAILED"] == 0 else 1
    return exit_code, stats


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "App Store Connect customer review response publisher/deleter. "
            "Defaults to strictly read-only --dry-run unless --apply is passed."
        )
    )
    parser.add_argument(
        "--csv",
        default=str(DEFAULT_DRAFT_CSV),
        help="Path to response drafts CSV with columns review_id,response_body (default: data/customer_reviews/responses_draft.csv).",
    )
    parser.add_argument(
        "--log-csv",
        default=str(DEFAULT_LOG_CSV),
        help="Path to idempotent fsync response log CSV (default: data/customer_reviews/responses_log.csv).",
    )
    parser.add_argument(
        "--only",
        default=None,
        help="Optional comma-separated review IDs for pilot runs.",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Explicitly allow overwriting an existing developer response (default: False).",
    )
    parser.add_argument(
        "--delete-existing",
        action="store_true",
        help="Delete existing developer responses for listed review_ids instead of posting.",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=0.2,
        help="Throttle delay in seconds between mutating requests (default: 0.2).",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Send live POST/DELETE mutations after validation and live pre-checks (default: dry-run).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    only_ids: set[str] | None = None
    if args.only:
        only_ids = {tok.strip() for tok in args.only.split(",") if tok.strip()}

    drafts = load_drafts_csv(Path(args.csv), only_ids=only_ids)
    if not drafts:
        print("No matching draft rows found in CSV; nothing to process.")
        return 0

    client = ASCClient.from_env(allow_mutations=bool(args.apply))
    exit_code, _ = run_respond(
        client,
        drafts=drafts,
        log_csv=Path(args.log_csv),
        apply=bool(args.apply),
        overwrite=bool(args.overwrite),
        delete_existing=bool(args.delete_existing),
        delay=args.delay,
    )
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
