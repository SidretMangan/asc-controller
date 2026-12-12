#!/usr/bin/env python3
"""Safe, idempotent App Store Connect Asset Library cleanup script.

Default mode is strictly read-only --dry-run (ASCClient allow_mutations=False).
Scoped EXCLUSIVELY to rows classified as UNUSED_DELETABLE_CANDIDATE in
asset_audit_report.csv. Even when --apply is passed, every candidate undergoes a
mandatory fail-closed live pre-delete safety gate (live asset GET + live /placements GET)
before DELETE is sent.
"""

from __future__ import annotations

import argparse
import csv
import os
import sys
import time
from collections import Counter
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

from audit_asset_library import (  # noqa: E402
    BUCKET_UNUSED_DELETABLE_CANDIDATE,
    DEFAULT_OUTPUT_DIR,
    UNUSED_DELETABLE_STATES,
    format_ascii_table,
    utc_now_iso,
)
from core.asc_client import (  # noqa: E402
    ASCClient,
    ASCHTTPStatusError,
    extract_apple_error,
)

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ALLOWED_DELETABLE_STATES: frozenset[str] = UNUSED_DELETABLE_STATES
VALID_MEDIA_TYPES: frozenset[str] = frozenset({"IMAGE", "VIDEO"})
IDEMPOTENT_DONE_RESULTS: frozenset[str] = frozenset(
    {"DELETED", "ALREADY_DELETED_404", "UNDELETABLE_PREVIOUSLY_SUBMITTED"}
)
PREVIOUSLY_SUBMITTED_CODE = "STATE_ERROR.ASSET_PREVIOUSLY_SUBMITTED_FOR_REVIEW"

CLEANUP_LOG_HEADERS: list[str] = [
    "timestamp_utc",
    "id",
    "media_type",
    "fileName",
    "audit_state",
    "live_state",
    "live_placement_count",
    "http_status",
    "result",
    "detail",
]


def parse_only_ids(raw_only: str | None) -> list[str] | None:
    """Parse a comma-separated --only list into deduplicated asset IDs preserving order."""
    if not raw_only:
        return None
    seen: set[str] = set()
    ids: list[str] = []
    for part in raw_only.split(","):
        token = part.strip()
        if token and token not in seen:
            seen.add(token)
            ids.append(token)
    if not ids:
        raise ValueError("--only was provided but contained no valid asset IDs")
    return ids


def load_audit_rows(audit_csv: Path) -> list[dict[str, str]]:
    if not audit_csv.is_file():
        raise FileNotFoundError(f"Audit CSV file not found: {audit_csv}")
    with audit_csv.open("r", encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def select_candidates(
    audit_rows: list[dict[str, str]],
    *,
    only_ids: list[str] | None = None,
    media_type: str = "ALL",
) -> list[dict[str, str]]:
    """Strictly select ONLY UNUSED_DELETABLE_CANDIDATE rows (refusing any other bucket in --only)."""
    norm_media = media_type.strip().upper()
    if norm_media not in ("ALL", "IMAGE", "VIDEO"):
        raise ValueError(f"Invalid --media-type: {media_type!r} (expected ALL, IMAGE, or VIDEO)")

    rows_by_id = {(r.get("id") or "").strip(): r for r in audit_rows if (r.get("id") or "").strip()}

    if only_ids is not None:
        refused: list[str] = []
        selected: list[dict[str, str]] = []
        for aid in only_ids:
            row = rows_by_id.get(aid)
            if row is None:
                refused.append(f"{aid} (not found in audit CSV)")
                continue
            bucket = (row.get("bucket") or "").strip()
            if bucket != BUCKET_UNUSED_DELETABLE_CANDIDATE:
                refused.append(f"{aid} (bucket={bucket!r})")
                continue
            selected.append(row)
        if refused:
            raise ValueError(
                f"Refused --only asset ID(s) outside {BUCKET_UNUSED_DELETABLE_CANDIDATE}: "
                + "; ".join(refused)
            )
    else:
        selected = [
            r
            for r in audit_rows
            if (r.get("bucket") or "").strip() == BUCKET_UNUSED_DELETABLE_CANDIDATE
        ]

    if norm_media != "ALL":
        selected = [r for r in selected if (r.get("media_type") or "").strip().upper() == norm_media]

    return selected


def load_completed_cleanup_ids(log_csv: Path) -> set[str]:
    """Load asset IDs already completed from cleanup_log.csv.

    Terminal results: DELETED, ALREADY_DELETED_404, UNDELETABLE_PREVIOUSLY_SUBMITTED.
    Legacy SKIPPED_CONFLICT rows whose detail carries the previously-submitted error code
    are also treated as terminal.
    """
    if not log_csv.is_file():
        return set()
    completed: set[str] = set()
    with log_csv.open("r", encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            result = (row.get("result") or "").strip().upper()
            aid = (row.get("id") or "").strip()
            if not aid:
                continue
            if result in IDEMPOTENT_DONE_RESULTS:
                completed.add(aid)
            elif result == "SKIPPED_CONFLICT" and PREVIOUSLY_SUBMITTED_CODE in (row.get("detail") or ""):
                completed.add(aid)
    return completed


def create_client(*, apply: bool, env_path: Path | None = None) -> ASCClient:
    """Create ASCClient with allow_mutations=False by default (--dry-run) and True only for --apply."""
    client = ASCClient.from_env(env_path=env_path, allow_mutations=bool(apply), max_retries=3)
    if not apply and client.allow_mutations:
        raise RuntimeError("Safety violation: --dry-run client must have allow_mutations=False")
    return client


def _asset_endpoint(asset_id: str, media_type: str) -> str:
    if media_type == "IMAGE":
        return f"/v1/appAssetLibraryImages/{asset_id}"
    if media_type == "VIDEO":
        return f"/v1/appAssetLibraryVideos/{asset_id}"
    raise ValueError(f"Unsupported media_type: {media_type!r}")


def print_dry_run_summary(
    *,
    candidates: list[dict[str, str]],
    completed_ids: set[str],
    audit_csv: Path,
    log_csv: Path,
    client: ASCClient,
) -> None:
    pending = [r for r in candidates if (r.get("id") or "").strip() not in completed_ids]
    already_done = len(candidates) - len(pending)

    by_media = Counter((r.get("media_type") or "").strip().upper() for r in candidates)
    pending_by_media = Counter((r.get("media_type") or "").strip().upper() for r in pending)
    by_state = Counter((r.get("state") or "").strip().upper() for r in candidates)

    print("\n================ ASSET CLEANUP DRY-RUN SUMMARY ================")
    print(f"Audit CSV               : {audit_csv}")
    print(f"Cleanup log CSV         : {log_csv}")
    print(f"Eligible candidates     : {len(candidates)} (IMAGE={by_media['IMAGE']}, VIDEO={by_media['VIDEO']})")
    print(f"Already completed (log) : {already_done}")
    print(
        f"Pending for deletion    : {len(pending)} "
        f"(IMAGE={pending_by_media['IMAGE']}, VIDEO={pending_by_media['VIDEO']})"
    )
    print(f"HTTP requests sent      : {client.format_request_counts()}")

    if by_state:
        print("\nCandidate Audit State Breakdown:")
        state_rows = [[st, str(cnt)] for st, cnt in sorted(by_state.items(), key=lambda kv: (-kv[1], kv[0]))]
        print(format_ascii_table(["audit_state", "count"], state_rows))

    if pending:
        print(f"\nSample pending candidates ({min(len(pending), 10)} of {len(pending)}):")
        sample_rows = [
            [
                (r.get("id") or "").strip(),
                (r.get("media_type") or "").strip().upper(),
                (r.get("state") or "").strip(),
                (r.get("fileName") or "")[:36],
                (r.get("fileSize") or ""),
            ]
            for r in pending[:10]
        ]
        print(format_ascii_table(["id", "type", "audit_state", "fileName", "fileSize"], sample_rows))

    print("\n[SAFE MODE] DRY-RUN complete. ZERO mutations were sent (POST=0, PATCH=0, DELETE=0).")


def run_cleanup(
    client: ASCClient,
    *,
    candidates: list[dict[str, str]],
    audit_csv: Path,
    log_csv: Path,
    apply: bool = False,
    delay: float = 0.2,
) -> tuple[int, dict[str, int]]:
    """Execute dry-run summary or fail-closed live pre-delete gated cleanup."""
    completed_ids = load_completed_cleanup_ids(log_csv)

    if not apply:
        if client.allow_mutations:
            raise RuntimeError("Safety violation: run_cleanup in dry-run mode requires allow_mutations=False")
        print_dry_run_summary(
            candidates=candidates,
            completed_ids=completed_ids,
            audit_csv=audit_csv,
            log_csv=log_csv,
            client=client,
        )
        return 0, {
            "DELETED": 0,
            "ALREADY_DELETED_404": 0,
            "SKIPPED_IDEMPOTENT": sum(1 for r in candidates if (r.get("id") or "").strip() in completed_ids),
            "SKIPPED_SAFETY_GUARD": 0,
            "SKIPPED_CONFLICT": 0,
            "UNDELETABLE_PREVIOUSLY_SUBMITTED": 0,
            "FAILED": 0,
        }

    if not client.allow_mutations:
        raise RuntimeError("run_cleanup called with apply=True but client.allow_mutations is False")

    stats: dict[str, int] = {
        "DELETED": 0,
        "ALREADY_DELETED_404": 0,
        "SKIPPED_IDEMPOTENT": 0,
        "SKIPPED_SAFETY_GUARD": 0,
        "SKIPPED_CONFLICT": 0,
        "UNDELETABLE_PREVIOUSLY_SUBMITTED": 0,
        "FAILED": 0,
    }

    print(
        f"\n[APPLY MODE] Starting fail-closed cleanup for {len(candidates)} candidate(s) | "
        f"Previously completed in {log_csv.name}: {len(completed_ids)}",
        flush=True,
    )

    log_csv.parent.mkdir(parents=True, exist_ok=True)
    write_header = (not log_csv.exists()) or (log_csv.stat().st_size == 0)
    effective_delay = max(0.0, float(delay))

    with log_csv.open("a", encoding="utf-8", newline="\n") as log_file:
        writer = csv.DictWriter(log_file, fieldnames=CLEANUP_LOG_HEADERS, lineterminator="\n")
        if write_header:
            writer.writeheader()
            log_file.flush()
            os.fsync(log_file.fileno())

        def record_log(
            *,
            asset_id: str,
            media_type: str,
            file_name: str,
            audit_state: str,
            live_state: str,
            live_placement_count: int | None,
            http_status: str | int,
            result: str,
            detail: str,
        ) -> None:
            writer.writerow(
                {
                    "timestamp_utc": utc_now_iso(),
                    "id": asset_id,
                    "media_type": media_type,
                    "fileName": file_name,
                    "audit_state": audit_state,
                    "live_state": live_state,
                    "live_placement_count": "" if live_placement_count is None else str(live_placement_count),
                    "http_status": str(http_status),
                    "result": result,
                    "detail": detail,
                }
            )
            log_file.flush()
            os.fsync(log_file.fileno())

        for idx, row in enumerate(candidates, start=1):
            asset_id = (row.get("id") or "").strip()
            media_type = (row.get("media_type") or "").strip().upper()
            file_name = (row.get("fileName") or "").strip()
            audit_state = (row.get("state") or "").strip().upper()
            bucket = (row.get("bucket") or "").strip()

            if asset_id in completed_ids:
                stats["SKIPPED_IDEMPOTENT"] += 1
                print(f"  [{idx}/{len(candidates)}] SKIP (idempotent): {media_type} {asset_id} ({file_name})", flush=True)
                continue

            # Defense-in-depth: strictly enforce UNUSED_DELETABLE_CANDIDATE bucket & valid media_type.
            if bucket != BUCKET_UNUSED_DELETABLE_CANDIDATE or media_type not in VALID_MEDIA_TYPES:
                stats["SKIPPED_SAFETY_GUARD"] += 1
                detail = f"Invalid bucket ({bucket!r}) or media_type ({media_type!r})"
                print(f"  [{idx}/{len(candidates)}] SKIPPED_SAFETY_GUARD {asset_id}: {detail}", flush=True)
                record_log(
                    asset_id=asset_id,
                    media_type=media_type,
                    file_name=file_name,
                    audit_state=audit_state,
                    live_state="",
                    live_placement_count=None,
                    http_status="",
                    result="SKIPPED_SAFETY_GUARD",
                    detail=detail,
                )
                continue

            endpoint = _asset_endpoint(asset_id, media_type)

            # Mandatory Live Pre-Delete Safety Gate 1: GET asset itself
            try:
                asset_resp = client.get(endpoint)
            except Exception as exc:
                stats["SKIPPED_SAFETY_GUARD"] += 1
                detail = f"Live asset GET exception: {exc}"
                print(f"  [{idx}/{len(candidates)}] SKIPPED_SAFETY_GUARD {media_type} {asset_id}: {detail}", flush=True)
                record_log(
                    asset_id=asset_id,
                    media_type=media_type,
                    file_name=file_name,
                    audit_state=audit_state,
                    live_state="",
                    live_placement_count=None,
                    http_status="ERR",
                    result="SKIPPED_SAFETY_GUARD",
                    detail=detail,
                )
                continue

            if asset_resp.status_code == 404:
                stats["ALREADY_DELETED_404"] += 1
                completed_ids.add(asset_id)
                detail = "Asset not found (404) during live pre-delete GET"
                print(f"  [{idx}/{len(candidates)}] ALREADY_DELETED_404 {media_type} {asset_id} ({file_name})", flush=True)
                record_log(
                    asset_id=asset_id,
                    media_type=media_type,
                    file_name=file_name,
                    audit_state=audit_state,
                    live_state="",
                    live_placement_count=None,
                    http_status=404,
                    result="ALREADY_DELETED_404",
                    detail=detail,
                )
                continue

            if not (200 <= asset_resp.status_code < 300):
                stats["SKIPPED_SAFETY_GUARD"] += 1
                detail = f"Live asset GET failed (HTTP {asset_resp.status_code}): {extract_apple_error(asset_resp)}"
                print(f"  [{idx}/{len(candidates)}] SKIPPED_SAFETY_GUARD {media_type} {asset_id}: {detail}", flush=True)
                record_log(
                    asset_id=asset_id,
                    media_type=media_type,
                    file_name=file_name,
                    audit_state=audit_state,
                    live_state="",
                    live_placement_count=None,
                    http_status=asset_resp.status_code,
                    result="SKIPPED_SAFETY_GUARD",
                    detail=detail,
                )
                continue

            try:
                asset_body = asset_resp.json()
            except Exception as exc:
                stats["SKIPPED_SAFETY_GUARD"] += 1
                detail = f"Failed parsing live asset JSON: {exc}"
                print(f"  [{idx}/{len(candidates)}] SKIPPED_SAFETY_GUARD {media_type} {asset_id}: {detail}", flush=True)
                record_log(
                    asset_id=asset_id,
                    media_type=media_type,
                    file_name=file_name,
                    audit_state=audit_state,
                    live_state="",
                    live_placement_count=None,
                    http_status=asset_resp.status_code,
                    result="SKIPPED_SAFETY_GUARD",
                    detail=detail,
                )
                continue

            live_attrs = (asset_body.get("data") or {}).get("attributes") or {}
            live_state = str(live_attrs.get("state") or "").strip().upper()
            if live_state not in ALLOWED_DELETABLE_STATES:
                stats["SKIPPED_SAFETY_GUARD"] += 1
                detail = f"Live state {live_state or '<MISSING>'!r} is not in ALLOWED_DELETABLE_STATES"
                print(f"  [{idx}/{len(candidates)}] SKIPPED_SAFETY_GUARD {media_type} {asset_id}: {detail}", flush=True)
                record_log(
                    asset_id=asset_id,
                    media_type=media_type,
                    file_name=file_name,
                    audit_state=audit_state,
                    live_state=live_state or "<MISSING>",
                    live_placement_count=None,
                    http_status=asset_resp.status_code,
                    result="SKIPPED_SAFETY_GUARD",
                    detail=detail,
                )
                continue

            # Mandatory Live Pre-Delete Safety Gate 2: GET /placements?limit=200 (all pages)
            try:
                placements_data, _ = client.get_all_pages(
                    f"{endpoint}/placements",
                    params={"limit": 200},
                )
            except ASCHTTPStatusError as exc:
                if exc.status_code == 404:
                    stats["ALREADY_DELETED_404"] += 1
                    completed_ids.add(asset_id)
                    detail = "Asset placements returned 404 during live pre-delete check"
                    print(f"  [{idx}/{len(candidates)}] ALREADY_DELETED_404 {media_type} {asset_id}", flush=True)
                    record_log(
                        asset_id=asset_id,
                        media_type=media_type,
                        file_name=file_name,
                        audit_state=audit_state,
                        live_state=live_state,
                        live_placement_count=None,
                        http_status=404,
                        result="ALREADY_DELETED_404",
                        detail=detail,
                    )
                else:
                    stats["SKIPPED_SAFETY_GUARD"] += 1
                    detail = f"Live placements GET failed (HTTP {exc.status_code}): {exc}"
                    print(f"  [{idx}/{len(candidates)}] SKIPPED_SAFETY_GUARD {media_type} {asset_id}: {detail}", flush=True)
                    record_log(
                        asset_id=asset_id,
                        media_type=media_type,
                        file_name=file_name,
                        audit_state=audit_state,
                        live_state=live_state,
                        live_placement_count=None,
                        http_status=exc.status_code,
                        result="SKIPPED_SAFETY_GUARD",
                        detail=detail,
                    )
                continue
            except Exception as exc:
                stats["SKIPPED_SAFETY_GUARD"] += 1
                detail = f"Live placements GET exception: {exc}"
                print(f"  [{idx}/{len(candidates)}] SKIPPED_SAFETY_GUARD {media_type} {asset_id}: {detail}", flush=True)
                record_log(
                    asset_id=asset_id,
                    media_type=media_type,
                    file_name=file_name,
                    audit_state=audit_state,
                    live_state=live_state,
                    live_placement_count=None,
                    http_status="ERR",
                    result="SKIPPED_SAFETY_GUARD",
                    detail=detail,
                )
                continue

            live_placement_count = len(placements_data)
            if live_placement_count > 0:
                stats["SKIPPED_SAFETY_GUARD"] += 1
                detail = f"Live placement_count={live_placement_count} > 0 (asset now in use)"
                print(f"  [{idx}/{len(candidates)}] SKIPPED_SAFETY_GUARD {media_type} {asset_id}: {detail}", flush=True)
                record_log(
                    asset_id=asset_id,
                    media_type=media_type,
                    file_name=file_name,
                    audit_state=audit_state,
                    live_state=live_state,
                    live_placement_count=live_placement_count,
                    http_status=200,
                    result="SKIPPED_SAFETY_GUARD",
                    detail=detail,
                )
                continue

            # Both live safety gates passed (live_placement_count == 0 and live_state deletable): send DELETE.
            try:
                del_resp = client.delete(endpoint)
            except Exception as exc:
                stats["FAILED"] += 1
                detail = f"DELETE exception: {exc}"
                print(f"  [{idx}/{len(candidates)}] FAILED {media_type} {asset_id}: {detail}", flush=True)
                record_log(
                    asset_id=asset_id,
                    media_type=media_type,
                    file_name=file_name,
                    audit_state=audit_state,
                    live_state=live_state,
                    live_placement_count=live_placement_count,
                    http_status="ERR",
                    result="FAILED",
                    detail=detail,
                )
                if effective_delay > 0 and idx < len(candidates):
                    time.sleep(effective_delay)
                continue

            if del_resp.status_code in (200, 204):
                stats["DELETED"] += 1
                completed_ids.add(asset_id)
                print(
                    f"  [{idx}/{len(candidates)}] DELETED {media_type} {asset_id} ({file_name}) "
                    f"[HTTP {del_resp.status_code} | live_state={live_state} | live_plc=0]",
                    flush=True,
                )
                record_log(
                    asset_id=asset_id,
                    media_type=media_type,
                    file_name=file_name,
                    audit_state=audit_state,
                    live_state=live_state,
                    live_placement_count=live_placement_count,
                    http_status=del_resp.status_code,
                    result="DELETED",
                    detail="Deleted cleanly",
                )
            elif del_resp.status_code == 404:
                stats["ALREADY_DELETED_404"] += 1
                completed_ids.add(asset_id)
                err_detail = extract_apple_error(del_resp)
                print(
                    f"  [{idx}/{len(candidates)}] ALREADY_DELETED_404 {media_type} {asset_id} ({file_name})",
                    flush=True,
                )
                record_log(
                    asset_id=asset_id,
                    media_type=media_type,
                    file_name=file_name,
                    audit_state=audit_state,
                    live_state=live_state,
                    live_placement_count=live_placement_count,
                    http_status=404,
                    result="ALREADY_DELETED_404",
                    detail=err_detail,
                )
            elif del_resp.status_code == 409:
                err_detail = extract_apple_error(del_resp)
                if PREVIOUSLY_SUBMITTED_CODE in err_detail:
                    # Terminal: Apple will never allow deleting a previously submitted asset.
                    stats["UNDELETABLE_PREVIOUSLY_SUBMITTED"] += 1
                    completed_ids.add(asset_id)
                    conflict_result = "UNDELETABLE_PREVIOUSLY_SUBMITTED"
                else:
                    stats["SKIPPED_CONFLICT"] += 1
                    conflict_result = "SKIPPED_CONFLICT"
                print(
                    f"  [{idx}/{len(candidates)}] {conflict_result} {media_type} {asset_id} (HTTP 409): {err_detail}",
                    flush=True,
                )
                record_log(
                    asset_id=asset_id,
                    media_type=media_type,
                    file_name=file_name,
                    audit_state=audit_state,
                    live_state=live_state,
                    live_placement_count=live_placement_count,
                    http_status=409,
                    result=conflict_result,
                    detail=err_detail,
                )
            else:
                stats["FAILED"] += 1
                err_detail = extract_apple_error(del_resp)
                print(
                    f"  [{idx}/{len(candidates)}] FAILED {media_type} {asset_id} "
                    f"(HTTP {del_resp.status_code}): {err_detail}",
                    flush=True,
                )
                record_log(
                    asset_id=asset_id,
                    media_type=media_type,
                    file_name=file_name,
                    audit_state=audit_state,
                    live_state=live_state,
                    live_placement_count=live_placement_count,
                    http_status=del_resp.status_code,
                    result="FAILED",
                    detail=err_detail,
                )

            if effective_delay > 0 and idx < len(candidates):
                time.sleep(effective_delay)

    print("\n================ ASSET CLEANUP SUMMARY ================")
    summary_rows = [[k, str(v)] for k, v in stats.items()]
    print(format_ascii_table(["result", "count"], summary_rows))
    print(f"HTTP requests sent : {client.format_request_counts()}")
    print(f"Cleanup log CSV    : {log_csv}")
    print("=======================================================")
    return (0 if stats["FAILED"] == 0 else 2), stats


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Safe, idempotent App Store Connect Asset Library cleanup script scoped exclusively "
            "to UNUSED_DELETABLE_CANDIDATE assets. Defaults to read-only --dry-run unless --apply is passed."
        )
    )
    parser.add_argument(
        "--audit-csv",
        type=Path,
        default=DEFAULT_OUTPUT_DIR / "asset_audit_report.csv",
        help="Path to Stage 1 audit CSV (default: data/asset_library/asset_audit_report.csv).",
    )
    parser.add_argument(
        "--log-csv",
        type=Path,
        default=DEFAULT_OUTPUT_DIR / "cleanup_log.csv",
        help="Path to idempotent cleanup log CSV (default: data/asset_library/cleanup_log.csv).",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Execute live pre-delete safety checks and send DELETE requests (default: read-only dry-run).",
    )
    parser.add_argument(
        "--only",
        type=str,
        default=None,
        help="Optional comma-separated list of UNUSED_DELETABLE_CANDIDATE asset IDs for pilot runs.",
    )
    parser.add_argument(
        "--media-type",
        type=str.upper,
        choices=("ALL", "IMAGE", "VIDEO"),
        default="ALL",
        help="Optional media type filter: IMAGE, VIDEO, or ALL (default: ALL).",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=0.2,
        help="Throttle delay in seconds between DELETE requests (default: 0.2).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    only_ids = parse_only_ids(args.only)
    audit_rows = load_audit_rows(args.audit_csv)
    candidates = select_candidates(audit_rows, only_ids=only_ids, media_type=args.media_type)
    client = create_client(apply=args.apply)

    rc, _ = run_cleanup(
        client,
        candidates=candidates,
        audit_csv=args.audit_csv,
        log_csv=args.log_csv,
        apply=args.apply,
        delay=args.delay,
    )
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
