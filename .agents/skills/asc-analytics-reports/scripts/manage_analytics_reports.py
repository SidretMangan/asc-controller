#!/usr/bin/env python3
"""App Store Connect Analytics Reports manager and segment archiver.

Supports:
- --list-requests   : Strictly read-only listing of existing analyticsReportRequests.
- --create-request  : Initialize ONGOING or ONE_TIME_SNAPSHOT (dry-run unless --apply).
- --download        : Strictly read-only traversal of requests -> reports -> instances ->
                      segments, downloading pre-signed .txt.gz URLs WITHOUT Authorization
                      headers, enforcing gzip-bomb and path-traversal guards, and archiving
                      decompressed TSV files idempotently under data/analytics_reports/.
"""

from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import io
import os
import re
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
    REPO_ROOT as CORE_REPO_ROOT,
    extract_apple_error,
)

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

DEFAULT_OUTPUT_DIR = CORE_REPO_ROOT / "data" / "analytics_reports"
DEFAULT_MAX_DECOMPRESSED_MB = 100

ACCESS_TYPES: tuple[str, ...] = ("ONGOING", "ONE_TIME_SNAPSHOT")
REPORT_CATEGORIES: tuple[str, ...] = (
    "APP_STORE_ENGAGEMENT",
    "APP_STORE_COMMERCE",
    "APP_USAGE",
    "FRAMEWORKS_USAGE",
    "PERFORMANCE",
)
GRANULARITIES: tuple[str, ...] = ("DAILY", "WEEKLY", "MONTHLY")

SEGMENT_LOG_HEADERS: tuple[str, ...] = (
    "timestamp_utc",
    "segment_id",
    "instance_id",
    "report_id",
    "category",
    "granularity",
    "processing_date",
    "compressed_bytes",
    "decompressed_bytes",
    "output_file",
    "status",
)

SAFE_COMPONENT_RE = re.compile(r"[^A-Za-z0-9._-]+")
DATE_YYYY_MM_DD_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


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


def sanitize_path_component(raw: str | None, fallback: str = "unknown") -> str:
    """Sanitize an untrusted path segment to block path traversal and illegal characters."""
    text = str(raw or "").replace("\x00", "").strip()
    # Replace directory separators and parent traversal markers first.
    text = text.replace("/", "_").replace("\\", "_").replace("..", "_")
    cleaned = SAFE_COMPONENT_RE.sub("_", text).strip("._-")
    if not cleaned:
        return fallback
    return cleaned[:120]


def resolve_safe_output_path(base_dir: Path, *parts: str) -> Path:
    """Join sanitized path components under `base_dir` and assert containment."""
    base_resolved = base_dir.resolve()
    safe_parts = [sanitize_path_component(p) for p in parts]
    candidate = (base_resolved.joinpath(*safe_parts)).resolve()
    try:
        candidate.relative_to(base_resolved)
    except ValueError as exc:
        raise ValueError(f"Refused path escaping output directory: {candidate}") from exc
    return candidate


def safe_gzip_decompress(
    compressed_bytes: bytes,
    *,
    max_bytes: int = DEFAULT_MAX_DECOMPRESSED_MB * 1024 * 1024,
) -> bytes:
    """Decompress gzip bytes using bounded chunked reads to guard against gzip bombs."""
    if max_bytes <= 0:
        raise ValueError("max_bytes must be positive.")
    out = bytearray()
    chunk_size = 65536
    with gzip.GzipFile(fileobj=io.BytesIO(compressed_bytes), mode="rb") as gz:
        while True:
            chunk = gz.read(chunk_size)
            if not chunk:
                break
            if len(out) + len(chunk) > max_bytes:
                raise ValueError(
                    f"Decompressed payload exceeds safety limit ({max_bytes} bytes); aborted."
                )
            out.extend(chunk)
    return bytes(out)


def verify_segment_checksum(raw_bytes: bytes, expected_checksum: str | None) -> bool:
    """Verify MD5 (32 hex) or SHA-256 (64 hex) checksum when supplied by Apple."""
    expected = str(expected_checksum or "").strip().lower()
    if not expected:
        return True
    if len(expected) == 32 and all(c in "0123456789abcdef" for c in expected):
        return hashlib.md5(raw_bytes).hexdigest() == expected
    if len(expected) == 64 and all(c in "0123456789abcdef" for c in expected):
        return hashlib.sha256(raw_bytes).hexdigest() == expected
    return True


def load_downloaded_segment_ids(log_csv: Path) -> set[str]:
    """Return segment IDs already recorded with status == DOWNLOADED."""
    downloaded: set[str] = set()
    if not log_csv.is_file():
        return downloaded
    with log_csv.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            if (row.get("status") or "").strip().upper() == "DOWNLOADED":
                seg_id = (row.get("segment_id") or "").strip()
                if seg_id:
                    downloaded.add(seg_id)
    return downloaded


def list_analytics_requests(client: ASCClient, *, app_id: str) -> list[dict[str, Any]]:
    """List existing Analytics Report requests (strictly read-only)."""
    if client.allow_mutations:
        raise RuntimeError(
            "Safety violation: list_analytics_requests requires a read-only ASCClient (allow_mutations=False)."
        )
    requests_data, _ = client.get_all_pages(
        f"/v1/apps/{app_id}/analyticsReportRequests",
        params={"limit": 50},
    )
    print("\n=== Analytics Report Requests ===")
    print(f"App ID        : {app_id}")
    print(f"Request Count : {len(requests_data)}")
    for req in requests_data:
        attrs = req.get("attributes") or {}
        print(
            f"  - id={req.get('id')} | accessType={attrs.get('accessType')} | "
            f"stoppedDueToInactivity={attrs.get('stoppedDueToInactivity')}"
        )
    print(f"HTTP Requests : {client.format_request_counts()}")
    return requests_data


def build_create_request_payload(app_id: str, access_type: str) -> dict[str, Any]:
    if access_type not in ACCESS_TYPES:
        raise ValueError(f"Invalid access_type {access_type!r}; expected one of {ACCESS_TYPES}.")
    return {
        "data": {
            "type": "analyticsReportRequests",
            "attributes": {
                "accessType": access_type,
            },
            "relationships": {
                "app": {
                    "data": {
                        "type": "apps",
                        "id": app_id,
                    }
                }
            },
        }
    }


def create_analytics_request(
    client: ASCClient,
    *,
    app_id: str,
    access_type: str,
    apply: bool = False,
) -> tuple[int, dict[str, Any]]:
    """Initialize an ONGOING or ONE_TIME_SNAPSHOT Analytics Report request (gated by --apply)."""
    payload = build_create_request_payload(app_id, access_type)
    if not apply:
        if client.allow_mutations:
            raise RuntimeError(
                "Safety violation: create_analytics_request in dry-run mode requires allow_mutations=False."
            )
        print("\n=== Analytics Report Request DRY-RUN ===")
        print(f"Would POST /v1/analyticsReportRequests for app_id={app_id}, accessType={access_type}")
        print(f"HTTP Requests: {client.format_request_counts()}")
        return 0, {"status": "DRY_RUN", "payload": payload}

    if not client.allow_mutations:
        raise RuntimeError(
            "create_analytics_request called with apply=True but client.allow_mutations is False."
        )

    resp = client.post("/v1/analyticsReportRequests", payload)
    if 200 <= resp.status_code < 300:
        body = resp.json()
        req_id = str((body.get("data") or {}).get("id") or "")
        print(
            f"[CREATED] analyticsReportRequest id={req_id} accessType={access_type} "
            f"HTTP {resp.status_code}"
        )
        print("Note: Apple typically takes 24-48 hours to generate initial report instances.")
        print(f"HTTP Requests: {client.format_request_counts()}")
        return 0, {"status": "CREATED", "id": req_id, "http_status": resp.status_code}

    err_msg = extract_apple_error(resp)
    print(f"[FAILED] POST /v1/analyticsReportRequests HTTP {resp.status_code}: {err_msg}")
    print(f"HTTP Requests: {client.format_request_counts()}")
    return 1, {"status": "FAILED", "http_status": resp.status_code, "detail": err_msg}


def _validate_since_date(since: str | None) -> str | None:
    if since is None:
        return None
    val = since.strip()
    if not DATE_YYYY_MM_DD_RE.match(val):
        raise ValueError(f"--since must be YYYY-MM-DD (got {since!r}).")
    datetime.strptime(val, "%Y-%m-%d")
    return val


def download_analytics_reports(
    client: ASCClient,
    *,
    app_id: str,
    output_dir: Path = DEFAULT_OUTPUT_DIR,
    request_id: str | None = None,
    categories: set[str] | None = None,
    granularity: str | None = None,
    since: str | None = None,
    max_decompressed_bytes: int = DEFAULT_MAX_DECOMPRESSED_MB * 1024 * 1024,
) -> tuple[int, dict[str, int]]:
    """Poll report instances and archive decompressed .tsv segments (strictly read-only)."""
    if client.allow_mutations:
        raise RuntimeError(
            "Safety violation: download_analytics_reports requires a read-only ASCClient (allow_mutations=False)."
        )

    since_norm = _validate_since_date(since)
    norm_categories = {c.strip().upper() for c in categories if c.strip()} if categories else None
    if norm_categories:
        unknown = norm_categories - set(REPORT_CATEGORIES)
        if unknown:
            raise ValueError(f"Unsupported report category(ies): {sorted(unknown)}")
    norm_gran = granularity.strip().upper() if granularity else None
    if norm_gran and norm_gran not in GRANULARITIES:
        raise ValueError(f"Unsupported granularity {granularity!r}; expected one of {GRANULARITIES}.")

    stats: dict[str, int] = {
        "DOWNLOADED": 0,
        "SKIPPED_IDEMPOTENT": 0,
        "FAILED": 0,
    }

    output_dir.mkdir(parents=True, exist_ok=True)
    segments_root = output_dir / "segments"
    segments_root.mkdir(parents=True, exist_ok=True)
    log_csv = output_dir / "downloaded_segments_log.csv"
    downloaded_ids = load_downloaded_segment_ids(log_csv)

    if request_id:
        target_request_ids = [request_id.strip()]
    else:
        reqs, _ = client.get_all_pages(
            f"/v1/apps/{app_id}/analyticsReportRequests",
            params={"limit": 50},
        )
        target_request_ids = [str(r["id"]) for r in reqs if r.get("id")]

    write_header = (not log_csv.exists()) or (log_csv.stat().st_size == 0)
    with log_csv.open("a", encoding="utf-8", newline="") as log_fh:
        writer = csv.DictWriter(log_fh, fieldnames=SEGMENT_LOG_HEADERS, lineterminator="\n")
        if write_header:
            writer.writeheader()
            log_fh.flush()
            os.fsync(log_fh.fileno())

        def record_segment(row: dict[str, Any]) -> None:
            writer.writerow(row)
            log_fh.flush()
            os.fsync(log_fh.fileno())

        for req_id in target_request_ids:
            reports, _ = client.get_all_pages(
                f"/v1/analyticsReportRequests/{req_id}/reports",
                params={"limit": 200},
            )
            for report in reports:
                report_id = str(report.get("id") or "")
                rep_attrs = report.get("attributes") or {}
                rep_category = str(rep_attrs.get("category") or "UNKNOWN").strip().upper()
                rep_name = str(rep_attrs.get("name") or report_id)
                if norm_categories and rep_category not in norm_categories:
                    continue

                inst_params: dict[str, Any] = {"limit": 200}
                if norm_gran:
                    inst_params["filter[granularity]"] = norm_gran
                instances, _ = client.get_all_pages(
                    f"/v1/analyticsReports/{report_id}/instances",
                    params=inst_params,
                )
                for instance in instances:
                    instance_id = str(instance.get("id") or "")
                    inst_attrs = instance.get("attributes") or {}
                    inst_gran = str(inst_attrs.get("granularity") or "UNKNOWN").strip().upper()
                    proc_date = str(inst_attrs.get("processingDate") or "unknown").strip()
                    if norm_gran and inst_gran != norm_gran:
                        continue
                    if since_norm and proc_date < since_norm:
                        continue

                    segments, _ = client.get_all_pages(
                        f"/v1/analyticsReportInstances/{instance_id}/segments",
                        params={"limit": 200},
                    )
                    for seg in segments:
                        seg_id = str(seg.get("id") or "").strip()
                        seg_attrs = seg.get("attributes") or {}
                        seg_url = str(seg_attrs.get("url") or "").strip()
                        checksum = seg_attrs.get("checksum")

                        if seg_id in downloaded_ids:
                            stats["SKIPPED_IDEMPOTENT"] += 1
                            continue

                        if not seg_url:
                            stats["FAILED"] += 1
                            record_segment(
                                {
                                    "timestamp_utc": utc_now_iso(),
                                    "segment_id": seg_id,
                                    "instance_id": instance_id,
                                    "report_id": report_id,
                                    "category": rep_category,
                                    "granularity": inst_gran,
                                    "processing_date": proc_date,
                                    "compressed_bytes": 0,
                                    "decompressed_bytes": 0,
                                    "output_file": "",
                                    "status": "FAILED_MISSING_URL",
                                }
                            )
                            continue

                        try:
                            gz_bytes = client.download_presigned(
                                seg_url,
                                max_bytes=max_decompressed_bytes,
                            )
                            if not verify_segment_checksum(gz_bytes, checksum):
                                raise ValueError(f"Checksum mismatch for segment {seg_id}")
                            tsv_bytes = safe_gzip_decompress(
                                gz_bytes,
                                max_bytes=max_decompressed_bytes,
                            )
                            out_path = resolve_safe_output_path(
                                segments_root,
                                rep_category,
                                rep_name,
                                inst_gran,
                                proc_date,
                                f"{sanitize_path_component(seg_id)}.tsv",
                            )
                            out_path.parent.mkdir(parents=True, exist_ok=True)
                            tmp_path = out_path.with_suffix(".tsv.tmp")
                            tmp_path.write_bytes(tsv_bytes)
                            os.replace(tmp_path, out_path)

                            stats["DOWNLOADED"] += 1
                            downloaded_ids.add(seg_id)
                            record_segment(
                                {
                                    "timestamp_utc": utc_now_iso(),
                                    "segment_id": seg_id,
                                    "instance_id": instance_id,
                                    "report_id": report_id,
                                    "category": rep_category,
                                    "granularity": inst_gran,
                                    "processing_date": proc_date,
                                    "compressed_bytes": len(gz_bytes),
                                    "decompressed_bytes": len(tsv_bytes),
                                    "output_file": str(out_path.relative_to(output_dir.resolve())),
                                    "status": "DOWNLOADED",
                                }
                            )
                        except Exception as exc:
                            stats["FAILED"] += 1
                            record_segment(
                                {
                                    "timestamp_utc": utc_now_iso(),
                                    "segment_id": seg_id,
                                    "instance_id": instance_id,
                                    "report_id": report_id,
                                    "category": rep_category,
                                    "granularity": inst_gran,
                                    "processing_date": proc_date,
                                    "compressed_bytes": 0,
                                    "decompressed_bytes": 0,
                                    "output_file": "",
                                    "status": f"FAILED: {' '.join(str(exc).splitlines())[:180]}",
                                }
                            )

    print("\n=== Analytics Reports Download Summary ===")
    print(
        f"DOWNLOADED={stats['DOWNLOADED']} | SKIPPED_IDEMPOTENT={stats['SKIPPED_IDEMPOTENT']} | "
        f"FAILED={stats['FAILED']}"
    )
    print(f"Archive Root  : {segments_root}")
    print(f"Segment Log   : {log_csv}")
    print(f"HTTP Requests : {client.format_request_counts()}")
    return (0 if stats["FAILED"] == 0 else 1), stats


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "App Store Connect Analytics Reports manager & local segment archiver. "
            "Read-only by default; --create-request requires --apply to send POST."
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
        help="Output archive directory (default: data/analytics_reports).",
    )
    parser.add_argument(
        "--list-requests",
        action="store_true",
        help="List existing analyticsReportRequests (strictly read-only).",
    )
    parser.add_argument(
        "--create-request",
        choices=ACCESS_TYPES,
        default=None,
        help="Initialize ONGOING or ONE_TIME_SNAPSHOT request (dry-run unless --apply).",
    )
    parser.add_argument(
        "--download",
        action="store_true",
        help="Poll instances and download/decompress .txt.gz segments (strictly read-only).",
    )
    parser.add_argument(
        "--request-id",
        default=None,
        help="Optional specific analyticsReportRequest ID when using --download.",
    )
    parser.add_argument(
        "--category",
        default=None,
        help="Optional comma-separated categories (APP_STORE_ENGAGEMENT,APP_STORE_COMMERCE,APP_USAGE,FRAMEWORKS_USAGE,PERFORMANCE).",
    )
    parser.add_argument(
        "--granularity",
        choices=GRANULARITIES,
        default=None,
        help="Optional instance granularity filter (DAILY, WEEKLY, MONTHLY).",
    )
    parser.add_argument(
        "--since",
        default=None,
        help="Optional processingDate lower bound (YYYY-MM-DD).",
    )
    parser.add_argument(
        "--max-decompressed-mb",
        type=int,
        default=DEFAULT_MAX_DECOMPRESSED_MB,
        help="Maximum decompressed size per segment in MB (gzip bomb guard, default: 100).",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Enable POST /v1/analyticsReportRequests when used with --create-request.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.create_request:
        client = ASCClient.from_env(allow_mutations=bool(args.apply))
        app_id = resolve_app_id(client, args.app_id)
        code, _ = create_analytics_request(
            client,
            app_id=app_id,
            access_type=args.create_request,
            apply=bool(args.apply),
        )
        return code

    client = ASCClient.from_env(allow_mutations=False)
    app_id = resolve_app_id(client, args.app_id)

    if args.download:
        categories = (
            {tok.strip().upper() for tok in args.category.split(",") if tok.strip()}
            if args.category
            else None
        )
        code, _ = download_analytics_reports(
            client,
            app_id=app_id,
            output_dir=Path(args.output_dir),
            request_id=args.request_id,
            categories=categories,
            granularity=args.granularity,
            since=args.since,
            max_decompressed_bytes=max(1, int(args.max_decompressed_mb)) * 1024 * 1024,
        )
        return code

    list_analytics_requests(client, app_id=app_id)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
