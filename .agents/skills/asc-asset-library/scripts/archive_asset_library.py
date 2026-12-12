#!/usr/bin/env python3
"""Safe, idempotent App Store Connect Asset Library archive script.

Archives unused, non-live Asset Library images and videos via
PATCH {"attributes": {"archived": true}}. Defaults to a strictly read-only --dry-run
(ASCClient allow_mutations=False, zero API calls). In --apply mode a fresh live-surface
reconciliation runs first (fail-closed) and any asset present on a live or editable
surface is hard-refused, as is any asset whose live state is WAITING_FOR_REVIEW,
IN_REVIEW, or ARCHIVED.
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
    LIVE_STATUS_HISTORICAL_ONLY_UNUSED,
    LIVE_STATUS_IN_USE_LIVE,
    UNUSED_DELETABLE_STATES,
    build_live_reconciliation,
    format_ascii_table,
    resolve_app_id,
    utc_now_iso,
)
from core.asc_client import ASCClient, extract_apple_error  # noqa: E402

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

SCOPE_UNDELETABLE_UNPLACED = "undeletable-unplaced"
SCOPE_HISTORICAL_ONLY = "historical-only"
SCOPE_ALL_UNUSED = "all-unused"

RESULT_ARCHIVED = "ARCHIVED"
RESULT_NOT_FOUND = "NOT_FOUND_404"
RESULT_UNARCHIVABLE = "UNARCHIVABLE_CONFLICT"
RESULT_GUARD = "SKIPPED_SAFETY_GUARD"
RESULT_FAILED = "FAILED"

IDEMPOTENT_DONE_RESULTS: frozenset[str] = frozenset({RESULT_ARCHIVED, RESULT_UNARCHIVABLE, RESULT_NOT_FOUND})
BLOCKED_LIVE_STATES: frozenset[str] = frozenset({"WAITING_FOR_REVIEW", "IN_REVIEW", "ARCHIVED"})
SCOPE_ALLOWED_LIVE_STATES: dict[str, frozenset[str]] = {
    SCOPE_UNDELETABLE_UNPLACED: UNUSED_DELETABLE_STATES,
    SCOPE_HISTORICAL_ONLY: frozenset({"APPROVED", "ACCEPTED"}),
}

ARCHIVE_LOG_HEADERS: list[str] = [
    "timestamp_utc",
    "id",
    "media_type",
    "fileName",
    "scope",
    "audit_state",
    "live_state",
    "in_live_set",
    "http_status",
    "result",
    "detail",
]


def parse_only_ids(raw_only: str | None) -> list[str] | None:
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


def load_csv_rows(path: Path) -> list[dict[str, str]]:
    if not path.is_file():
        raise FileNotFoundError(f"CSV file not found: {path}")
    with path.open("r", encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def load_deleted_ids(cleanup_log: Path) -> set[str]:
    """IDs already deleted according to cleanup_log.csv (DELETED or ALREADY_DELETED_404)."""
    if not cleanup_log.is_file():
        return set()
    ids: set[str] = set()
    with cleanup_log.open("r", encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            if (row.get("result") or "").strip().upper() in ("DELETED", "ALREADY_DELETED_404"):
                aid = (row.get("id") or "").strip()
                if aid:
                    ids.add(aid)
    return ids


def load_done_ids(log_csv: Path) -> set[str]:
    if not log_csv.is_file():
        return set()
    done: set[str] = set()
    with log_csv.open("r", encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            if (row.get("result") or "").strip().upper() in IDEMPOTENT_DONE_RESULTS:
                aid = (row.get("id") or "").strip()
                if aid:
                    done.add(aid)
    return done


def select_targets(
    audit_rows: list[dict[str, str]],
    *,
    deleted_ids: set[str],
    scope: str,
    only_ids: list[str] | None = None,
) -> list[dict[str, str]]:
    """Select archive targets for the chosen scope; each returned row carries its own `_scope`."""
    if scope not in (SCOPE_UNDELETABLE_UNPLACED, SCOPE_HISTORICAL_ONLY, SCOPE_ALL_UNUSED):
        raise ValueError(f"Invalid scope: {scope!r}")

    selected: dict[str, dict[str, str]] = {}
    for row in audit_rows:
        aid = (row.get("id") or "").strip()
        if not aid:
            continue
        # Defense-in-depth: never target anything the audit flagged as live.
        if (row.get("live_status") or "").strip() == LIVE_STATUS_IN_USE_LIVE:
            continue
        if (row.get("is_on_live_surface") or "").strip().lower() == "true":
            continue

        row_scope = None
        if (
            scope in (SCOPE_UNDELETABLE_UNPLACED, SCOPE_ALL_UNUSED)
            and (row.get("bucket") or "").strip() == BUCKET_UNUSED_DELETABLE_CANDIDATE
            and (row.get("placement_count") or "").strip() == "0"
            and aid not in deleted_ids
        ):
            row_scope = SCOPE_UNDELETABLE_UNPLACED
        elif (
            scope in (SCOPE_HISTORICAL_ONLY, SCOPE_ALL_UNUSED)
            and (row.get("live_status") or "").strip() == LIVE_STATUS_HISTORICAL_ONLY_UNUSED
            and (row.get("is_on_live_surface") or "").strip().lower() == "false"
        ):
            row_scope = SCOPE_HISTORICAL_ONLY
        if row_scope:
            tagged = dict(row)
            tagged["_scope"] = row_scope
            selected[aid] = tagged

    if only_ids is not None:
        refused = [aid for aid in only_ids if aid not in selected]
        if refused:
            raise ValueError(
                f"Refused --only asset ID(s) outside scope {scope!r} or on a live surface: " + ", ".join(refused)
            )
        return [selected[aid] for aid in only_ids]

    return list(selected.values())


def create_client(*, apply: bool, env_path: Path | None = None) -> ASCClient:
    client = ASCClient.from_env(env_path=env_path, allow_mutations=bool(apply), max_retries=3)
    if not apply and client.allow_mutations:
        raise RuntimeError("Safety violation: --dry-run client must have allow_mutations=False")
    return client


def _asset_endpoint(asset_id: str, media_type: str) -> tuple[str, str]:
    if media_type == "IMAGE":
        return f"/v1/appAssetLibraryImages/{asset_id}", "appAssetLibraryImages"
    if media_type == "VIDEO":
        return f"/v1/appAssetLibraryVideos/{asset_id}", "appAssetLibraryVideos"
    raise ValueError(f"Unsupported media_type: {media_type!r}")


def print_dry_run_summary(targets: list[dict[str, str]], done_ids: set[str], client: ASCClient) -> None:
    pending = [r for r in targets if (r.get("id") or "").strip() not in done_ids]
    by = Counter((r["_scope"], (r.get("media_type") or "").upper()) for r in pending)
    print("\n================ ASSET ARCHIVE DRY-RUN SUMMARY ================")
    print(f"Targets in scope        : {len(targets)}")
    print(f"Already done (log)      : {len(targets) - len(pending)}")
    print(f"Pending                 : {len(pending)}")
    print(f"HTTP requests sent      : {client.format_request_counts()}")
    rows = [[s, m, str(n)] for (s, m), n in sorted(by.items())]
    if rows:
        print(format_ascii_table(["scope", "type", "pending"], rows))
    print("\n[SAFE MODE] DRY-RUN complete. ZERO mutations were sent (POST=0, PATCH=0, DELETE=0).")


def run_archive(
    client: ASCClient,
    *,
    targets: list[dict[str, str]],
    log_csv: Path,
    app_id: str | None,
    apply: bool = False,
    delay: float = 0.15,
) -> tuple[int, dict[str, int]]:
    done_ids = load_done_ids(log_csv)
    stats: dict[str, int] = {
        RESULT_ARCHIVED: 0,
        RESULT_NOT_FOUND: 0,
        RESULT_UNARCHIVABLE: 0,
        RESULT_GUARD: 0,
        "SKIPPED_IDEMPOTENT": 0,
        RESULT_FAILED: 0,
    }

    if not apply:
        if client.allow_mutations:
            raise RuntimeError("Safety violation: dry-run requires allow_mutations=False")
        print_dry_run_summary(targets, done_ids, client)
        stats["SKIPPED_IDEMPOTENT"] = sum(1 for r in targets if (r.get("id") or "").strip() in done_ids)
        return 0, stats

    if not client.allow_mutations:
        raise RuntimeError("run_archive called with apply=True but client.allow_mutations is False")

    # Fail-closed: fresh live-surface reconciliation BEFORE any PATCH.
    resolved_app_id = app_id or resolve_app_id(client, None)[0]
    recon = build_live_reconciliation(client, resolved_app_id)
    if not recon.get("complete"):
        print("[ABORT] Live-surface reconciliation incomplete; no PATCH was sent.", flush=True)
        for err in recon.get("errors") or []:
            print(f"  [ERROR] {err}", flush=True)
        return 1, stats
    live_ids = set(recon.get("asset_surfaces") or {})
    print(
        f"[LIVE SET] {len(live_ids)} live asset(s), {recon.get('live_placement_ids_count', 0)} live placement(s). "
        f"Targets: {len(targets)} | already done: {len(done_ids)}",
        flush=True,
    )

    log_csv.parent.mkdir(parents=True, exist_ok=True)
    write_header = (not log_csv.exists()) or (log_csv.stat().st_size == 0)
    effective_delay = max(0.0, float(delay))

    with log_csv.open("a", encoding="utf-8", newline="\n") as log_file:
        writer = csv.DictWriter(log_file, fieldnames=ARCHIVE_LOG_HEADERS, lineterminator="\n")
        if write_header:
            writer.writeheader()
            log_file.flush()
            os.fsync(log_file.fileno())

        def log(row: dict[str, str], *, live_state: str, in_live: bool, http: Any, result: str, detail: str) -> None:
            writer.writerow(
                {
                    "timestamp_utc": utc_now_iso(),
                    "id": (row.get("id") or "").strip(),
                    "media_type": (row.get("media_type") or "").strip().upper(),
                    "fileName": (row.get("fileName") or "").strip(),
                    "scope": row.get("_scope", ""),
                    "audit_state": (row.get("state") or "").strip().upper(),
                    "live_state": live_state,
                    "in_live_set": "true" if in_live else "false",
                    "http_status": str(http),
                    "result": result,
                    "detail": detail,
                }
            )
            log_file.flush()
            os.fsync(log_file.fileno())

        for idx, row in enumerate(targets, start=1):
            aid = (row.get("id") or "").strip()
            media = (row.get("media_type") or "").strip().upper()
            scope = row.get("_scope", "")
            tag = f"[{idx}/{len(targets)}] {media} {aid}"

            if aid in done_ids:
                stats["SKIPPED_IDEMPOTENT"] += 1
                continue

            if aid in live_ids:
                stats[RESULT_GUARD] += 1
                print(f"  {tag} SKIPPED_SAFETY_GUARD: present on live surface", flush=True)
                log(row, live_state="", in_live=True, http="", result=RESULT_GUARD, detail="present on live surface")
                continue

            if media not in ("IMAGE", "VIDEO") or scope not in SCOPE_ALLOWED_LIVE_STATES:
                stats[RESULT_GUARD] += 1
                detail = f"invalid media_type {media!r} or scope {scope!r}"
                print(f"  {tag} SKIPPED_SAFETY_GUARD: {detail}", flush=True)
                log(row, live_state="", in_live=False, http="", result=RESULT_GUARD, detail=detail)
                continue

            endpoint, resource_type = _asset_endpoint(aid, media)

            try:
                get_resp = client.get(endpoint)
            except Exception as exc:
                stats[RESULT_GUARD] += 1
                print(f"  {tag} SKIPPED_SAFETY_GUARD: live GET exception: {exc}", flush=True)
                log(row, live_state="", in_live=False, http="ERR", result=RESULT_GUARD, detail=f"live GET exception: {exc}")
                continue

            if get_resp.status_code == 404:
                stats[RESULT_NOT_FOUND] += 1
                done_ids.add(aid)
                print(f"  {tag} NOT_FOUND_404", flush=True)
                log(row, live_state="", in_live=False, http=404, result=RESULT_NOT_FOUND, detail="not found during live GET")
                continue
            if not (200 <= get_resp.status_code < 300):
                stats[RESULT_GUARD] += 1
                detail = f"live GET failed (HTTP {get_resp.status_code}): {extract_apple_error(get_resp)}"
                print(f"  {tag} SKIPPED_SAFETY_GUARD: {detail}", flush=True)
                log(row, live_state="", in_live=False, http=get_resp.status_code, result=RESULT_GUARD, detail=detail)
                continue

            try:
                live_state = str(
                    (((get_resp.json().get("data") or {}).get("attributes")) or {}).get("state") or ""
                ).strip().upper()
            except Exception as exc:
                stats[RESULT_GUARD] += 1
                log(row, live_state="", in_live=False, http=get_resp.status_code, result=RESULT_GUARD, detail=f"bad JSON: {exc}")
                continue

            if live_state in BLOCKED_LIVE_STATES or live_state not in SCOPE_ALLOWED_LIVE_STATES[scope]:
                stats[RESULT_GUARD] += 1
                detail = f"live state {live_state or '<MISSING>'!r} not archivable for scope {scope}"
                print(f"  {tag} SKIPPED_SAFETY_GUARD: {detail}", flush=True)
                log(row, live_state=live_state, in_live=False, http=get_resp.status_code, result=RESULT_GUARD, detail=detail)
                continue

            body = {"data": {"type": resource_type, "id": aid, "attributes": {"archived": True}}}
            try:
                resp = client.patch(endpoint, body)
            except Exception as exc:
                stats[RESULT_FAILED] += 1
                print(f"  {tag} FAILED: PATCH exception: {exc}", flush=True)
                log(row, live_state=live_state, in_live=False, http="ERR", result=RESULT_FAILED, detail=f"PATCH exception: {exc}")
                if effective_delay > 0:
                    time.sleep(effective_delay)
                continue

            if resp.status_code == 200:
                try:
                    new_state = str(
                        (((resp.json().get("data") or {}).get("attributes")) or {}).get("state") or ""
                    ).upper()
                except Exception:
                    new_state = ""
                if new_state == "ARCHIVED":
                    stats[RESULT_ARCHIVED] += 1
                    done_ids.add(aid)
                    print(f"  {tag} ARCHIVED ({row.get('fileName', '')})", flush=True)
                    log(row, live_state=live_state, in_live=False, http=200, result=RESULT_ARCHIVED, detail="archived")
                else:
                    stats[RESULT_FAILED] += 1
                    detail = f"HTTP 200 but returned state {new_state or '<MISSING>'!r}"
                    print(f"  {tag} FAILED: {detail}", flush=True)
                    log(row, live_state=live_state, in_live=False, http=200, result=RESULT_FAILED, detail=detail)
            elif resp.status_code == 404:
                stats[RESULT_NOT_FOUND] += 1
                done_ids.add(aid)
                log(row, live_state=live_state, in_live=False, http=404, result=RESULT_NOT_FOUND, detail=extract_apple_error(resp))
            elif resp.status_code in (409, 422):
                stats[RESULT_UNARCHIVABLE] += 1
                done_ids.add(aid)
                detail = extract_apple_error(resp)
                print(f"  {tag} UNARCHIVABLE_CONFLICT (HTTP {resp.status_code}): {detail}", flush=True)
                log(row, live_state=live_state, in_live=False, http=resp.status_code, result=RESULT_UNARCHIVABLE, detail=detail)
            else:
                stats[RESULT_FAILED] += 1
                detail = extract_apple_error(resp)
                print(f"  {tag} FAILED (HTTP {resp.status_code}): {detail}", flush=True)
                log(row, live_state=live_state, in_live=False, http=resp.status_code, result=RESULT_FAILED, detail=detail)

            if effective_delay > 0:
                time.sleep(effective_delay)

    print("\n================ ASSET ARCHIVE SUMMARY ================")
    print(format_ascii_table(["result", "count"], [[k, str(v)] for k, v in stats.items()]))
    print(f"HTTP requests sent : {client.format_request_counts()}")
    print(f"Archive log CSV    : {log_csv}")
    print("=======================================================")
    return (0 if stats[RESULT_FAILED] == 0 else 2), stats


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Safe, idempotent Asset Library archive script for unused, non-live assets. "
            "Defaults to read-only --dry-run unless --apply is passed."
        )
    )
    parser.add_argument("--audit-csv", type=Path, default=DEFAULT_OUTPUT_DIR / "asset_audit_report.csv")
    parser.add_argument("--cleanup-log", type=Path, default=DEFAULT_OUTPUT_DIR / "cleanup_log.csv")
    parser.add_argument("--log-csv", type=Path, default=DEFAULT_OUTPUT_DIR / "archive_log.csv")
    parser.add_argument(
        "--scope",
        choices=(SCOPE_UNDELETABLE_UNPLACED, SCOPE_HISTORICAL_ONLY, SCOPE_ALL_UNUSED),
        default=SCOPE_ALL_UNUSED,
        help="Which unused, non-live assets to archive (default: all-unused).",
    )
    parser.add_argument("--only", type=str, default=None, help="Optional comma-separated asset IDs (must be in scope).")
    parser.add_argument("--app-id", type=str, default=None, help="Optional app ID (default: resolved from ASC_BUNDLE_ID).")
    parser.add_argument("--apply", action="store_true", help="Send PATCH archive requests (default: read-only dry-run).")
    parser.add_argument("--delay", type=float, default=0.15, help="Delay in seconds between PATCH calls (default: 0.15).")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    only_ids = parse_only_ids(args.only)
    audit_rows = load_csv_rows(args.audit_csv)
    deleted_ids = load_deleted_ids(args.cleanup_log)
    targets = select_targets(audit_rows, deleted_ids=deleted_ids, scope=args.scope, only_ids=only_ids)
    client = create_client(apply=args.apply)
    rc, _ = run_archive(
        client,
        targets=targets,
        log_csv=args.log_csv,
        app_id=args.app_id,
        apply=args.apply,
        delay=args.delay,
    )
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
