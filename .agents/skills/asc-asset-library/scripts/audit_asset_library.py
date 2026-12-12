#!/usr/bin/env python3
"""Strictly read-only App Store Connect Asset Library audit and duplicate detector.

Uses core.asc_client.ASCClient with allow_mutations=False (POST=0, PATCH=0, DELETE=0).
Discovers all Asset Library images and videos, verifies placements per asset with
fail-closed error handling, separates ACTIVE vs. non-ACTIVE placements, maps specId
via appAssetLibraryRefData, detects exact and filename-agnostic duplicates, classifies
every asset into 7 safety buckets, optionally cross-checks active App Store surfaces,
and writes JSON backup + CSV audit/duplicate reports.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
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

DEFAULT_OUTPUT_DIR = CORE_REPO_ROOT / "data" / "asset_library"

# 7-bucket fail-closed safety classification constants (ordered by precedence).
BUCKET_PROTECTED_UNKNOWN = "PROTECTED_UNKNOWN"
BUCKET_IN_USE = "IN_USE"
BUCKET_INACTIVE_PLACEMENTS_ONLY = "INACTIVE_PLACEMENTS_ONLY"
BUCKET_PROTECTED_ACTIVE_OR_RECENT = "PROTECTED_ACTIVE_OR_RECENT"
BUCKET_ALREADY_ARCHIVED = "ALREADY_ARCHIVED"
BUCKET_UNUSED_DELETABLE_CANDIDATE = "UNUSED_DELETABLE_CANDIDATE"
BUCKET_UNUSED_REVIEWED_CANDIDATE = "UNUSED_REVIEWED_CANDIDATE"

ALL_BUCKETS: tuple[str, ...] = (
    BUCKET_PROTECTED_UNKNOWN,
    BUCKET_IN_USE,
    BUCKET_INACTIVE_PLACEMENTS_ONLY,
    BUCKET_PROTECTED_ACTIVE_OR_RECENT,
    BUCKET_ALREADY_ARCHIVED,
    BUCKET_UNUSED_DELETABLE_CANDIDATE,
    BUCKET_UNUSED_REVIEWED_CANDIDATE,
)

UNUSED_CANDIDATE_BUCKETS: frozenset[str] = frozenset(
    {
        BUCKET_UNUSED_DELETABLE_CANDIDATE,
        BUCKET_UNUSED_REVIEWED_CANDIDATE,
    }
)

# Official Apple AppAssetLibraryAssetState enum values (API 4.5+).
ACTIVE_REVIEW_STATES: frozenset[str] = frozenset(
    {
        "WAITING_FOR_REVIEW",
        "IN_REVIEW",
    }
)
ARCHIVED_STATES: frozenset[str] = frozenset(
    {
        "ARCHIVED",
    }
)
UNUSED_DELETABLE_STATES: frozenset[str] = frozenset(
    {
        "AWAITING_UPLOAD",
        "UPLOAD_COMPLETE",
        "PREPARE_FOR_SUBMISSION",
        "READY_FOR_REVIEW",
        "REJECTED",
        "FAILED",
    }
)
UNUSED_REVIEWED_STATES: frozenset[str] = frozenset(
    {
        "APPROVED",
        "ACCEPTED",
    }
)
KNOWN_ASSET_STATES: frozenset[str] = (
    ACTIVE_REVIEW_STATES
    | ARCHIVED_STATES
    | UNUSED_DELETABLE_STATES
    | UNUSED_REVIEWED_STATES
)

LIVE_VERSION_STATES: frozenset[str] = frozenset({"READY_FOR_SALE", "READY_FOR_DISTRIBUTION"})
DRAFT_VERSION_STATES: frozenset[str] = frozenset(
    {
        "PREPARE_FOR_SUBMISSION",
        "WAITING_FOR_REVIEW",
        "IN_REVIEW",
        "PENDING_DEVELOPER_RELEASE",
        "WAITING_FOR_EXPORT_COMPLIANCE",
        "DEVELOPER_REJECTED",
        "REJECTED",
        "METADATA_REJECTED",
    }
)
ACTIVE_CPP_VERSION_STATES: frozenset[str] = frozenset(
    {
        "APPROVED",
        "PREPARE_FOR_SUBMISSION",
        "WAITING_FOR_REVIEW",
        "IN_REVIEW",
        "READY_FOR_REVIEW",
    }
)
ACTIVE_EVENT_STATES: frozenset[str] = frozenset(
    {
        "PUBLISHED",
        "APPROVED",
        "DRAFT",
        "READY_FOR_REVIEW",
        "WAITING_FOR_REVIEW",
        "IN_REVIEW",
    }
)
ACTIVE_EXPERIMENT_STATES: frozenset[str] = frozenset(
    {
        "RUNNING",
        "PREPARE_FOR_SUBMISSION",
        "READY_FOR_REVIEW",
        "WAITING_FOR_REVIEW",
        "IN_REVIEW",
        "APPROVED",
    }
)

AUDIT_CSV_HEADERS: list[str] = [
    "id",
    "media_type",
    "bucket",
    "live_status",
    "is_on_live_surface",
    "live_surfaces",
    "state",
    "placement_lookup_ok",
    "placement_count",
    "active_placement_count",
    "inactive_placement_count",
    "latest_placement_date",
    "placement_summary",
    "category",
    "specId",
    "spec_name",
    "fileName",
    "referenceName",
    "fileSize",
    "width",
    "height",
    "createdDate",
    "created_batch_date",
    "lastModifiedDate",
    "exact_dup_group",
    "content_dup_group",
    "dup_group_count",
]

DUPLICATES_CSV_HEADERS: list[str] = [
    "dup_group_id",
    "match_type",
    "media_type",
    "fileName_sample",
    "fileSize",
    "specId",
    "width",
    "height",
    "total_copies",
    "in_use_copies",
    "unused_copies",
    "in_use_ids",
    "unused_ids",
]


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso_datetime_utc(raw: str | None) -> datetime | None:
    """Parse an ISO-8601 timestamp string into a timezone-aware UTC datetime."""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    normalized = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def is_within_recent_window(
    created_date: str | None,
    *,
    now_utc: datetime | None = None,
    recent_hours: float = 1.0,
) -> bool:
    """Return True if created_date is within recent_hours of now_utc (fail-closed on bad format)."""
    if recent_hours <= 0:
        return False
    if created_date is None or not str(created_date).strip():
        return False
    try:
        created_dt = parse_iso_datetime_utc(created_date)
    except ValueError:
        # Fail-closed: protect assets with unparseable non-empty creation timestamps.
        return True
    if created_dt is None:
        return False
    ref_now = now_utc if now_utc is not None else datetime.now(timezone.utc)
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)
    else:
        ref_now = ref_now.astimezone(timezone.utc)
    age_seconds = (ref_now - created_dt).total_seconds()
    return age_seconds <= (recent_hours * 3600.0)


def classify_asset(
    *,
    state: str | None,
    placement_lookup_ok: bool,
    placement_count: int | None = None,
    active_placement_count: int | None = None,
    inactive_placement_count: int | None = None,
    created_date: str | None = None,
    now_utc: datetime | None = None,
    recent_hours: float = 1.0,
) -> str:
    """Classify an Asset Library item into one of 7 fail-closed safety buckets.

    Strict precedence order:
    1. PROTECTED_UNKNOWN: placement lookup failed, invalid/negative count, or missing/unrecognized state.
    2. IN_USE: active_placement_count > 0 (strictly protected regardless of valid state).
    3. INACTIVE_PLACEMENTS_ONLY: active_placement_count == 0 and inactive_placement_count > 0.
    4. PROTECTED_ACTIVE_OR_RECENT: zero placements and (WAITING_FOR_REVIEW/IN_REVIEW or recent).
    5. ALREADY_ARCHIVED: zero placements and state == ARCHIVED.
    6. UNUSED_DELETABLE_CANDIDATE: zero placements and unreviewed/failed/rejected state.
    7. UNUSED_REVIEWED_CANDIDATE: zero placements and APPROVED/ACCEPTED state.
    """
    norm_state = (state or "").strip().upper()

    if active_placement_count is None and inactive_placement_count is None:
        eff_active = placement_count
        eff_inactive = 0 if placement_count is not None else None
    else:
        eff_active = active_placement_count
        eff_inactive = 0 if inactive_placement_count is None else inactive_placement_count

    if (
        not placement_lookup_ok
        or eff_active is None
        or eff_inactive is None
        or eff_active < 0
        or eff_inactive < 0
        or norm_state not in KNOWN_ASSET_STATES
    ):
        return BUCKET_PROTECTED_UNKNOWN

    if eff_active > 0:
        return BUCKET_IN_USE

    if eff_inactive > 0:
        return BUCKET_INACTIVE_PLACEMENTS_ONLY

    if norm_state in ACTIVE_REVIEW_STATES or is_within_recent_window(
        created_date, now_utc=now_utc, recent_hours=recent_hours
    ):
        return BUCKET_PROTECTED_ACTIVE_OR_RECENT

    if norm_state in ARCHIVED_STATES:
        return BUCKET_ALREADY_ARCHIVED

    if norm_state in UNUSED_DELETABLE_STATES:
        return BUCKET_UNUSED_DELETABLE_CANDIDATE

    if norm_state in UNUSED_REVIEWED_STATES:
        return BUCKET_UNUSED_REVIEWED_CANDIDATE

    return BUCKET_PROTECTED_UNKNOWN


def _coerce_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _extract_dimensions(attrs: dict[str, Any], media_type: str) -> tuple[int | None, int | None]:
    """Extract (width, height) from imageAsset or video previewFrameImage.image."""
    candidates: list[dict[str, Any]] = []
    preview_obj = attrs.get("previewFrameImage")
    preview_nested_image = preview_obj.get("image") if isinstance(preview_obj, dict) else None

    if media_type == "IMAGE":
        for obj in (attrs.get("imageAsset"), preview_nested_image, preview_obj):
            if isinstance(obj, dict):
                candidates.append(obj)
    else:
        # In live Apple API 4.5+, videoAsset is an HLS .m3u8 URL string while
        # pixel dimensions live inside previewFrameImage.image.{width, height}.
        for obj in (preview_nested_image, preview_obj, attrs.get("videoAsset"), attrs.get("imageAsset")):
            if isinstance(obj, dict):
                candidates.append(obj)
    candidates.append(attrs)

    for obj in candidates:
        w = _coerce_int(obj.get("width"))
        h = _coerce_int(obj.get("height"))
        if w is not None or h is not None:
            return w, h
    return None, None


def extract_asset_metadata(
    item: dict[str, Any],
    media_type: str,
    spec_lookup: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Extract normalized audit fields from a raw App Asset Library image or video resource."""
    norm_media_type = media_type.strip().upper()
    attrs = item.get("attributes") or {}
    rels = item.get("relationships") or {}

    spec_id = attrs.get("specId")
    if not spec_id:
        spec_id = ((rels.get("spec") or {}).get("data") or {}).get("id")
    spec_id_str = str(spec_id or "")
    spec_name = (spec_lookup or {}).get(spec_id_str, "")

    state = attrs.get("state")
    state_details = attrs.get("stateDetails")
    if not state and isinstance(state_details, dict):
        state = state_details.get("state")

    created_date = str(attrs.get("createdDate") or "")
    created_batch_date = created_date[:10] if len(created_date) >= 10 else "UNKNOWN"
    width, height = _extract_dimensions(attrs, norm_media_type)

    return {
        "id": str(item.get("id") or ""),
        "media_type": norm_media_type,
        "category": str(attrs.get("category") or ""),
        "fileName": str(attrs.get("fileName") or ""),
        "fileSize": _coerce_int(attrs.get("fileSize")),
        "referenceName": str(attrs.get("referenceName") or ""),
        "specId": spec_id_str,
        "spec_name": spec_name,
        "state": str(state or ""),
        "stateDetails": state_details,
        "createdDate": created_date,
        "created_batch_date": created_batch_date,
        "lastModifiedDate": str(attrs.get("lastModifiedDate") or ""),
        "width": width,
        "height": height,
    }


def analyze_placements(
    placements_data: list[dict[str, Any]],
) -> tuple[int, int, str, tuple[str, ...]]:
    """Split placement records into (active_count, inactive_count, latest_date, placement_types)."""
    active_count = 0
    inactive_count = 0
    latest_date = ""
    ptypes: set[str] = set()

    for placement in placements_data:
        attrs = placement.get("attributes") or {}
        st = str(attrs.get("state") or "").strip().upper()
        if st == "ACTIVE":
            active_count += 1
        else:
            inactive_count += 1

        cd = str(attrs.get("createdDate") or "").strip()
        if len(cd) >= 10:
            day = cd[:10]
            if day > latest_date:
                latest_date = day

        pt = str(attrs.get("placementType") or "").strip()
        if pt:
            ptypes.add(pt)

    return active_count, inactive_count, latest_date, tuple(sorted(ptypes))


def summarize_placements(
    placements_data: list[dict[str, Any]],
    placements_included: list[dict[str, Any]] | None = None,
) -> str:
    """Build a concise summary of placement types, platforms, groups, locales, and states."""
    if not placements_data:
        return ""

    included_map: dict[tuple[str, str], dict[str, Any]] = {}
    for inc in placements_included or []:
        itype = inc.get("type")
        iid = inc.get("id")
        if itype and iid:
            included_map[(str(itype), str(iid))] = inc

    label_counts: Counter[str] = Counter()
    for placement in placements_data:
        attrs = placement.get("attributes") or {}
        rels = placement.get("relationships") or {}
        parts: list[str] = []

        for key in (
            "placementType",
            "type",
            "location",
            "placement",
            "displayType",
            "platform",
            "group",
            "placementGroup",
            "locale",
            "state",
            "status",
        ):
            val = attrs.get(key)
            if val is not None and str(val).strip():
                text = str(val).strip()
                if text not in parts:
                    parts.append(text)

        if not parts:
            for rel_name, rel_obj in sorted(rels.items()):
                rel_data = (rel_obj or {}).get("data")
                if isinstance(rel_data, dict) and rel_data.get("type"):
                    rtype = str(rel_data["type"])
                    rid = str(rel_data.get("id") or "")
                    inc = included_map.get((rtype, rid))
                    inc_name = ((inc or {}).get("attributes") or {}).get("name") or (
                        (inc or {}).get("attributes") or {}
                    ).get("locale")
                    parts.append(f"{rel_name}:{inc_name or rtype}")
            if not parts:
                parts.append(str(placement.get("type") or "placement"))

        label_counts["|".join(parts)] += 1

    tokens: list[str] = []
    for label, count in sorted(label_counts.items(), key=lambda kv: (-kv[1], kv[0])):
        tokens.append(f"{count}x {label}" if count > 1 else label)
    return "; ".join(tokens)


def detect_duplicates(
    records: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Run dual duplicate detection (exact + filename-agnostic content matching).

    Returns (duplicate_group_rows, per_asset_annotations_by_id).
    """
    exact_buckets: dict[tuple[Any, ...], list[dict[str, Any]]] = defaultdict(list)
    content_buckets: dict[tuple[Any, ...], list[dict[str, Any]]] = defaultdict(list)

    for rec in records:
        media_type = rec["media_type"]
        file_name = (rec.get("fileName") or "").strip()
        file_size = rec.get("fileSize")
        spec_id = (rec.get("specId") or "").strip()
        width = rec.get("width")
        height = rec.get("height")

        if file_size is None or file_size <= 0:
            continue

        content_key = (media_type, file_size, spec_id, width, height)
        content_buckets[content_key].append(rec)

        if file_name:
            exact_key = (media_type, file_name, file_size, spec_id, width, height)
            exact_buckets[exact_key].append(rec)

    annotations: dict[str, dict[str, Any]] = {
        rec["id"]: {
            "exact_dup_group": "",
            "content_dup_group": "",
            "dup_group_count": 1,
        }
        for rec in records
    }

    duplicate_rows: list[dict[str, Any]] = []

    def build_group_row(
        group_id: str,
        match_type: str,
        members: list[dict[str, Any]],
    ) -> dict[str, Any]:
        sorted_members = sorted(members, key=lambda r: r["id"])
        sample_names = sorted(
            {(r.get("fileName") or "").strip() for r in sorted_members if (r.get("fileName") or "").strip()}
        )
        if len(sample_names) <= 3:
            file_name_sample = " | ".join(sample_names)
        else:
            file_name_sample = f"{' | '.join(sample_names[:3])} (+{len(sample_names) - 3} more)"

        in_use_ids = [r["id"] for r in sorted_members if r.get("bucket") == BUCKET_IN_USE]
        unused_ids = [r["id"] for r in sorted_members if r.get("bucket") in UNUSED_CANDIDATE_BUCKETS]
        first = sorted_members[0]

        return {
            "dup_group_id": group_id,
            "match_type": match_type,
            "media_type": first["media_type"],
            "fileName_sample": file_name_sample,
            "fileSize": first.get("fileSize"),
            "specId": first.get("specId") or "",
            "width": first.get("width") if first.get("width") is not None else "",
            "height": first.get("height") if first.get("height") is not None else "",
            "total_copies": len(sorted_members),
            "in_use_copies": len(in_use_ids),
            "unused_copies": len(unused_ids),
            "in_use_ids": ";".join(in_use_ids),
            "unused_ids": ";".join(unused_ids),
        }

    exact_groups = [members for members in exact_buckets.values() if len(members) >= 2]
    exact_groups.sort(
        key=lambda m: (
            -len(m),
            m[0]["media_type"],
            (m[0].get("fileName") or "").lower(),
            m[0].get("fileSize") or 0,
            m[0].get("specId") or "",
            min(r["id"] for r in m),
        )
    )
    for idx, members in enumerate(exact_groups, start=1):
        group_id = f"EXACT-{idx:03d}"
        duplicate_rows.append(build_group_row(group_id, "EXACT", members))
        for rec in members:
            ann = annotations[rec["id"]]
            ann["exact_dup_group"] = group_id
            ann["dup_group_count"] = max(ann["dup_group_count"], len(members))

    content_groups = [members for members in content_buckets.values() if len(members) >= 2]
    content_groups.sort(
        key=lambda m: (
            -len(m),
            m[0]["media_type"],
            m[0].get("fileSize") or 0,
            m[0].get("specId") or "",
            min((r.get("fileName") or "").lower() for r in m),
            min(r["id"] for r in m),
        )
    )
    for idx, members in enumerate(content_groups, start=1):
        group_id = f"CONTENT-{idx:03d}"
        duplicate_rows.append(build_group_row(group_id, "CONTENT", members))
        for rec in members:
            ann = annotations[rec["id"]]
            ann["content_dup_group"] = group_id
            ann["dup_group_count"] = max(ann["dup_group_count"], len(members))

    return duplicate_rows, annotations


def create_read_only_client(env_path: Path | None = None) -> ASCClient:
    """Create a strictly read-only ASCClient (allow_mutations=False)."""
    client = ASCClient.from_env(env_path=env_path, allow_mutations=False, max_retries=3)
    if client.allow_mutations:
        raise RuntimeError("Safety violation: audit_asset_library requires allow_mutations=False")
    return client


def resolve_app_id(
    client: ASCClient,
    app_id: str | None,
    env_path: Path | None = None,
) -> tuple[str, str | None]:
    """Return (app_id, bundle_id). Resolves app_id from ASC_BUNDLE_ID in .env if omitted."""
    if app_id and app_id.strip():
        return app_id.strip(), None

    dotenv_file = env_path or (CORE_REPO_ROOT / ".env")
    if dotenv_file.exists():
        load_dotenv(dotenv_path=dotenv_file, override=False)

    bundle_id = (os.getenv("ASC_BUNDLE_ID") or "").strip()
    if not bundle_id:
        raise ValueError("Missing --app-id and ASC_BUNDLE_ID is not set in .env")

    apps_data, _ = client.get_all_pages(
        "/v1/apps",
        params={"filter[bundleId]": bundle_id, "limit": 200},
    )
    matched = [a for a in apps_data if (a.get("attributes") or {}).get("bundleId") == bundle_id]
    if not matched:
        raise RuntimeError(f"No app found in App Store Connect for bundleId={bundle_id!r}")
    if len(matched) > 1:
        ids = [a.get("id") for a in matched]
        raise RuntimeError(f"Multiple apps matched bundleId={bundle_id!r}: {ids}")

    return str(matched[0]["id"]), bundle_id


def fetch_asset_library(client: ASCClient, app_id: str) -> dict[str, Any]:
    """Resolve the app's assetLibrary resource via GET /v1/apps/{app_id}/assetLibrary."""
    body = client.get_json(f"/v1/apps/{app_id}/assetLibrary")
    data = body.get("data")
    if isinstance(data, dict) and data.get("id"):
        return data
    if isinstance(data, list) and len(data) == 1 and isinstance(data[0], dict) and data[0].get("id"):
        return data[0]
    raise RuntimeError(
        f"Could not resolve assetLibrary for app_id={app_id!r}: unexpected response data={data!r}"
    )


def fetch_ref_data_optional(client: ASCClient, *, skip: bool) -> tuple[list[dict[str, Any]], str]:
    """Optionally fetch GET /v1/appAssetLibraryRefData, degrading gracefully if unavailable."""
    if skip:
        return [], "SKIPPED"
    try:
        data, included = client.get_all_pages("/v1/appAssetLibraryRefData")
        return (data + included), "OK"
    except Exception as exc:
        print(
            f"[WARN] Optional GET /v1/appAssetLibraryRefData unavailable ({exc}); continuing without ref data.",
            flush=True,
        )
        return [], f"UNAVAILABLE: {exc}"


def build_spec_lookup(ref_items: list[dict[str, Any]]) -> dict[str, str]:
    """Map specId -> human-readable spec name & display class from appAssetLibraryRefData."""
    lookup: dict[str, str] = {}
    pg_display_class: dict[str, str] = {}
    spec_to_groups: dict[str, list[tuple[str, str]]] = defaultdict(list)

    for item in ref_items:
        attrs = item.get("attributes") or {}

        for pg in attrs.get("placementProfileGroups") or []:
            if isinstance(pg, dict) and pg.get("placementProfileGroupId"):
                gid = str(pg["placementProfileGroupId"])
                dc = str(pg.get("displayClassId") or "")
                pg_display_class[gid] = dc

        for pt in attrs.get("placementTypes") or []:
            if not isinstance(pt, dict):
                continue
            ptid = str(pt.get("placementTypeId") or "")
            for sm in pt.get("specMappings") or []:
                if not isinstance(sm, dict):
                    continue
                gid = str(sm.get("placementGroupId") or "")
                for sid in sm.get("specs") or []:
                    if sid:
                        spec_to_groups[str(sid)].append((ptid, gid))

    for item in ref_items:
        attrs = item.get("attributes") or {}
        item_id = str(item.get("id") or "")
        item_name = attrs.get("shortName") or attrs.get("name") or attrs.get("displayName")
        if item_id and item_name:
            lookup[item_id] = str(item_name)

        for spec_key in ("imageSpecs", "videoSpecs", "specs", "assetSpecs"):
            specs = attrs.get(spec_key)
            if not isinstance(specs, list):
                continue
            for spec in specs:
                if not isinstance(spec, dict):
                    continue
                sid = str(spec.get("specId") or spec.get("id") or "")
                if not sid:
                    continue
                short_name = str(
                    spec.get("shortName") or spec.get("name") or spec.get("displayName") or sid
                )
                mappings = spec_to_groups.get(sid) or []
                # Prefer primary App Store placement types over iMessage duplicates when naming.
                non_imsg = [(pt, g) for pt, g in mappings if not pt.startswith("IMESSAGE_")]
                chosen_pool = non_imsg if non_imsg else mappings
                if chosen_pool:
                    pt, gid = sorted(set(chosen_pool))[0]
                    dc = pg_display_class.get(gid, "")
                    context = gid if gid and gid != "DEFAULT_PROFILE" else pt
                    if dc and dc != "DEFAULT" and dc not in context:
                        label = f"{short_name} ({context} / {dc})"
                    elif context:
                        label = f"{short_name} ({context})"
                    else:
                        label = short_name
                else:
                    label = short_name
                lookup[sid] = label

    return lookup


def cross_check_active_surfaces(client: ASCClient, app_id: str) -> dict[str, Any]:
    """Query active App Store versions, CPPs, PPOs, and In-App Events (read-only GET only)."""
    if client.allow_mutations:
        raise RuntimeError("Safety violation: cross_check_active_surfaces requires allow_mutations=False")

    print("[Step C] Cross-checking active App Store surfaces (read-only GET) ...", flush=True)

    # 1. App Store Versions
    versions, _ = client.get_all_pages(f"/v1/apps/{app_id}/appStoreVersions", params={"limit": 50})
    versions_sorted = sorted(
        versions,
        key=lambda v: str((v.get("attributes") or {}).get("createdDate") or ""),
        reverse=True,
    )

    latest_live_version: dict[str, Any] | None = None
    active_draft_versions: list[dict[str, Any]] = []
    superseded_versions_count = 0

    for v in versions_sorted:
        attrs = v.get("attributes") or {}
        app_store_state = str(attrs.get("appStoreState") or "").upper()
        app_ver_state = str(attrs.get("appVersionState") or "").upper()
        if app_store_state in LIVE_VERSION_STATES or app_ver_state in LIVE_VERSION_STATES:
            if latest_live_version is None:
                latest_live_version = v
            else:
                superseded_versions_count += 1
        elif app_store_state in DRAFT_VERSION_STATES or app_ver_state in DRAFT_VERSION_STATES:
            active_draft_versions.append(v)
        else:
            superseded_versions_count += 1

    def count_version_media(version_obj: dict[str, Any]) -> dict[str, Any]:
        vid = str(version_obj["id"])
        vattrs = version_obj.get("attributes") or {}
        locs, _ = client.get_all_pages(
            f"/v1/appStoreVersions/{vid}/appStoreVersionLocalizations",
            params={"limit": 200},
        )
        ss_total = 0
        pv_total = 0
        for loc in locs:
            lid = str(loc["id"])
            _, ss_inc = client.get_all_pages(
                f"/v1/appStoreVersionLocalizations/{lid}/appScreenshotSets",
                params={"include": "appScreenshots", "limit": 50},
            )
            ss_total += sum(1 for item in ss_inc if item.get("type") == "appScreenshots")
            _, pv_inc = client.get_all_pages(
                f"/v1/appStoreVersionLocalizations/{lid}/appPreviewSets",
                params={"include": "appPreviews", "limit": 50},
            )
            pv_total += sum(1 for item in pv_inc if item.get("type") == "appPreviews")
        return {
            "id": vid,
            "versionString": str(vattrs.get("versionString") or ""),
            "appStoreState": str(vattrs.get("appStoreState") or ""),
            "appVersionState": str(vattrs.get("appVersionState") or ""),
            "createdDate": str(vattrs.get("createdDate") or ""),
            "locales": len(locs),
            "screenshots": ss_total,
            "previews": pv_total,
        }

    live_version_summary = count_version_media(latest_live_version) if latest_live_version else None
    draft_version_summaries = [count_version_media(dv) for dv in active_draft_versions]

    # 2. Custom Product Pages
    cpps, _ = client.get_all_pages(f"/v1/apps/{app_id}/appCustomProductPages", params={"limit": 50})
    cpp_summaries: list[dict[str, Any]] = []
    active_cpp_screenshots = 0
    active_cpp_previews = 0
    replaced_cpp_versions_count = 0

    for cpp in cpps:
        cpp_id = str(cpp["id"])
        cattrs = cpp.get("attributes") or {}
        visible = bool(cattrs.get("visible", False))
        cvers, _ = client.get_all_pages(
            f"/v1/appCustomProductPages/{cpp_id}/appCustomProductPageVersions",
            params={"limit": 50},
        )
        active_ver_info: list[dict[str, Any]] = []
        inactive_ver_count = 0
        for cv in cvers:
            cvid = str(cv["id"])
            cvattrs = cv.get("attributes") or {}
            cv_state = str(cvattrs.get("state") or "").upper()
            if visible and cv_state in ACTIVE_CPP_VERSION_STATES:
                clocs, _ = client.get_all_pages(
                    f"/v1/appCustomProductPageVersions/{cvid}/appCustomProductPageLocalizations",
                    params={"limit": 200},
                )
                ss_cnt = 0
                pv_cnt = 0
                for cloc in clocs:
                    clid = str(cloc["id"])
                    _, s_inc = client.get_all_pages(
                        f"/v1/appCustomProductPageLocalizations/{clid}/appScreenshotSets",
                        params={"include": "appScreenshots", "limit": 50},
                    )
                    ss_cnt += sum(1 for item in s_inc if item.get("type") == "appScreenshots")
                    _, p_inc = client.get_all_pages(
                        f"/v1/appCustomProductPageLocalizations/{clid}/appPreviewSets",
                        params={"include": "appPreviews", "limit": 50},
                    )
                    pv_cnt += sum(1 for item in p_inc if item.get("type") == "appPreviews")
                active_cpp_screenshots += ss_cnt
                active_cpp_previews += pv_cnt
                active_ver_info.append(
                    {
                        "id": cvid,
                        "version": cvattrs.get("version"),
                        "state": cv_state,
                        "locales": len(clocs),
                        "screenshots": ss_cnt,
                        "previews": pv_cnt,
                    }
                )
            else:
                inactive_ver_count += 1
                replaced_cpp_versions_count += 1

        cpp_summaries.append(
            {
                "id": cpp_id,
                "name": str(cattrs.get("name") or ""),
                "visible": visible,
                "total_versions": len(cvers),
                "active_versions": active_ver_info,
                "inactive_versions_count": inactive_ver_count,
            }
        )

    # 3. PPO Experiments V2
    exps, _ = client.get_all_pages(
        f"/v1/apps/{app_id}/appStoreVersionExperimentsV2",
        params={"limit": 50},
    )
    active_exps = 0
    inactive_exps = 0
    for exp in exps:
        st = str((exp.get("attributes") or {}).get("state") or "").upper()
        if st in ACTIVE_EXPERIMENT_STATES:
            active_exps += 1
        else:
            inactive_exps += 1

    # 4. In-App Events
    events, _ = client.get_all_pages(f"/v1/apps/{app_id}/appEvents", params={"limit": 50})
    active_event_screenshots = 0
    active_event_videos = 0
    active_events_count = 0
    inactive_events_count = 0
    event_summaries: list[dict[str, Any]] = []

    for ev in events:
        ev_id = str(ev["id"])
        eattrs = ev.get("attributes") or {}
        ev_state = str(eattrs.get("eventState") or "").upper()
        if ev_state in ACTIVE_EVENT_STATES:
            active_events_count += 1
            elocs, _ = client.get_all_pages(
                f"/v1/appEvents/{ev_id}/localizations",
                params={"limit": 200},
            )
            ev_ss = 0
            ev_pv = 0
            for eloc in elocs:
                elid = str(eloc["id"])
                ss, _ = client.get_all_pages(
                    f"/v1/appEventLocalizations/{elid}/appEventScreenshots",
                    params={"limit": 50},
                )
                pv, _ = client.get_all_pages(
                    f"/v1/appEventLocalizations/{elid}/appEventVideoClips",
                    params={"limit": 50},
                )
                ev_ss += len(ss)
                ev_pv += len(pv)
            active_event_screenshots += ev_ss
            active_event_videos += ev_pv
            event_summaries.append(
                {
                    "id": ev_id,
                    "referenceName": str(eattrs.get("referenceName") or ""),
                    "eventState": ev_state,
                    "locales": len(elocs),
                    "screenshots": ev_ss,
                    "videos": ev_pv,
                }
            )
        else:
            inactive_events_count += 1

    live_ss_total = (
        (live_version_summary["screenshots"] if live_version_summary else 0)
        + sum(d["screenshots"] for d in draft_version_summaries)
        + active_cpp_screenshots
        + active_event_screenshots
    )
    live_pv_total = (
        (live_version_summary["previews"] if live_version_summary else 0)
        + sum(d["previews"] for d in draft_version_summaries)
        + active_cpp_previews
        + active_event_videos
    )

    live_reconciliation = reconcile_live_surfaces(
        client,
        live_version=latest_live_version,
        draft_versions=active_draft_versions,
        cpps=cpps,
        experiments=exps,
        events=events,
    )

    return {
        "live_reconciliation": live_reconciliation,
        "versions_total": len(versions),
        "superseded_versions_count": superseded_versions_count,
        "latest_live_version": live_version_summary,
        "active_draft_versions": draft_version_summaries,
        "cpps_total": len(cpps),
        "cpps_visible_count": sum(1 for c in cpp_summaries if c["visible"]),
        "replaced_cpp_versions_count": replaced_cpp_versions_count,
        "cpps": cpp_summaries,
        "ppo_experiments_total": len(exps),
        "ppo_experiments_active": active_exps,
        "ppo_experiments_inactive": inactive_exps,
        "in_app_events_total": len(events),
        "in_app_events_active": active_events_count,
        "in_app_events_inactive": inactive_events_count,
        "events": event_summaries,
        "total_active_screenshot_and_event_image_slots": live_ss_total,
        "total_active_preview_and_event_video_slots": live_pv_total,
        "total_active_slots_excluding_creative_headers": live_ss_total + live_pv_total,
    }


LIVE_STATUS_NOT_CHECKED = "NOT_CHECKED"
LIVE_STATUS_UNKNOWN = "UNKNOWN"
LIVE_STATUS_IN_USE_LIVE = "IN_USE_LIVE"
LIVE_STATUS_HISTORICAL_ONLY_UNUSED = "HISTORICAL_ONLY_UNUSED"
LIVE_STATUS_LIVE_ANOMALY = "LIVE_ANOMALY"
LIVE_STATUS_NOT_IN_USE = "NOT_IN_USE"
ALL_LIVE_STATUSES: tuple[str, ...] = (
    LIVE_STATUS_IN_USE_LIVE,
    LIVE_STATUS_HISTORICAL_ONLY_UNUSED,
    LIVE_STATUS_NOT_IN_USE,
    LIVE_STATUS_LIVE_ANOMALY,
    LIVE_STATUS_UNKNOWN,
    LIVE_STATUS_NOT_CHECKED,
)


def new_live_accumulator() -> dict[str, Any]:
    return {
        "asset_surfaces": defaultdict(set),
        "live_placement_ids": set(),
        "orphan_live_placements": 0,
        "errors": [],
    }


def collect_localization_placements(
    client: ASCClient,
    path: str,
    surface_label: str,
    locale: str,
    acc: dict[str, Any],
) -> None:
    """Read one localization's placements with include=image,video (read-only, fail-soft).

    Any failure is recorded in acc["errors"] so the reconciliation is marked incomplete.
    """
    try:
        data, _ = client.get_all_pages(path, params={"limit": 200, "include": "image,video"})
    except Exception as exc:
        acc["errors"].append(f"{surface_label}/{locale}: {exc}")
        return
    for placement in data:
        rels = placement.get("relationships") or {}
        asset_id = ((rels.get("image") or {}).get("data") or {}).get("id") or (
            (rels.get("video") or {}).get("data") or {}
        ).get("id")
        pid = placement.get("id")
        if pid:
            acc["live_placement_ids"].add(str(pid))
        if asset_id:
            acc["asset_surfaces"][str(asset_id)].add((surface_label, locale))
        else:
            acc["orphan_live_placements"] += 1


def reconcile_live_surfaces(
    client: ASCClient,
    *,
    live_version: dict[str, Any] | None,
    draft_versions: list[dict[str, Any]],
    cpps: list[dict[str, Any]],
    experiments: list[dict[str, Any]],
    events: list[dict[str, Any]],
) -> dict[str, Any]:
    """Exact set of Asset Library IDs on currently live/editable surfaces (read-only GET)."""
    acc = new_live_accumulator()

    try:
        for ver in ([live_version] if live_version else []) + list(draft_versions):
            vattrs = ver.get("attributes") or {}
            label = f"VERSION {vattrs.get('versionString')} ({vattrs.get('appStoreState')})"
            locs, _ = client.get_all_pages(
                f"/v1/appStoreVersions/{ver['id']}/appStoreVersionLocalizations",
                params={"limit": 200},
            )
            for loc in locs:
                locale = str((loc.get("attributes") or {}).get("locale") or loc["id"])
                collect_localization_placements(
                    client, f"/v1/appStoreVersionLocalizations/{loc['id']}/placements", label, locale, acc
                )

        for cpp in cpps:
            cattrs = cpp.get("attributes") or {}
            if not cattrs.get("visible", False):
                continue
            cvers, _ = client.get_all_pages(
                f"/v1/appCustomProductPages/{cpp['id']}/appCustomProductPageVersions",
                params={"limit": 50},
            )
            for cv in cvers:
                cvattrs = cv.get("attributes") or {}
                cv_state = str(cvattrs.get("state") or "").upper()
                if cv_state not in ACTIVE_CPP_VERSION_STATES:
                    continue
                label = f"CPP {cattrs.get('name')} v{cvattrs.get('version')} ({cv_state})"
                clocs, _ = client.get_all_pages(
                    f"/v1/appCustomProductPageVersions/{cv['id']}/appCustomProductPageLocalizations",
                    params={"limit": 200},
                )
                for cloc in clocs:
                    locale = str((cloc.get("attributes") or {}).get("locale") or cloc["id"])
                    collect_localization_placements(
                        client,
                        f"/v1/appCustomProductPageLocalizations/{cloc['id']}/placements",
                        label,
                        locale,
                        acc,
                    )

        for exp in experiments:
            eattrs = exp.get("attributes") or {}
            if str(eattrs.get("state") or "").upper() not in ACTIVE_EXPERIMENT_STATES:
                continue
            treatments, _ = client.get_all_pages(
                f"/v1/appStoreVersionExperiments/{exp['id']}/appStoreVersionExperimentTreatments",
                params={"limit": 50},
            )
            for tr in treatments:
                label = f"PPO {eattrs.get('name')} treatment {(tr.get('attributes') or {}).get('name')}"
                tlocs, _ = client.get_all_pages(
                    f"/v1/appStoreVersionExperimentTreatments/{tr['id']}/appStoreVersionExperimentTreatmentLocalizations",
                    params={"limit": 200},
                )
                for tloc in tlocs:
                    locale = str((tloc.get("attributes") or {}).get("locale") or tloc["id"])
                    collect_localization_placements(
                        client,
                        f"/v1/appStoreVersionExperimentTreatmentLocalizations/{tloc['id']}/placements",
                        label,
                        locale,
                        acc,
                    )

        for ev in events:
            evattrs = ev.get("attributes") or {}
            ev_state = str(evattrs.get("eventState") or "").upper()
            if ev_state not in ACTIVE_EVENT_STATES:
                continue
            label = f"EVENT {evattrs.get('referenceName')} ({ev_state})"
            elocs, _ = client.get_all_pages(f"/v1/appEvents/{ev['id']}/localizations", params={"limit": 200})
            for eloc in elocs:
                locale = str((eloc.get("attributes") or {}).get("locale") or eloc["id"])
                collect_localization_placements(
                    client, f"/v1/appEventLocalizations/{eloc['id']}/placements", label, locale, acc
                )
    except Exception as exc:
        acc["errors"].append(f"reconciliation aborted: {exc}")

    return {
        "complete": not acc["errors"],
        "errors": list(acc["errors"]),
        "live_asset_ids_count": len(acc["asset_surfaces"]),
        "live_placement_ids_count": len(acc["live_placement_ids"]),
        "orphan_live_placements": acc["orphan_live_placements"],
        "asset_surfaces": {
            aid: sorted([list(pair) for pair in pairs]) for aid, pairs in acc["asset_surfaces"].items()
        },
        "live_placement_ids": sorted(acc["live_placement_ids"]),
    }


def build_live_reconciliation(client: ASCClient, app_id: str) -> dict[str, Any]:
    """Fresh read-only live-surface reconciliation (fail-closed: returns complete=False on any error)."""
    try:
        versions, _ = client.get_all_pages(f"/v1/apps/{app_id}/appStoreVersions", params={"limit": 50})
        versions.sort(key=lambda v: str((v.get("attributes") or {}).get("createdDate") or ""), reverse=True)
        live_version: dict[str, Any] | None = None
        drafts: list[dict[str, Any]] = []
        for v in versions:
            at = v.get("attributes") or {}
            st = str(at.get("appStoreState") or "").upper()
            vs = str(at.get("appVersionState") or "").upper()
            if st in LIVE_VERSION_STATES or vs in LIVE_VERSION_STATES:
                if live_version is None:
                    live_version = v
            elif st in DRAFT_VERSION_STATES or vs in DRAFT_VERSION_STATES:
                drafts.append(v)
        cpps, _ = client.get_all_pages(f"/v1/apps/{app_id}/appCustomProductPages", params={"limit": 50})
        exps, _ = client.get_all_pages(
            f"/v1/apps/{app_id}/appStoreVersionExperimentsV2", params={"limit": 50}
        )
        events, _ = client.get_all_pages(f"/v1/apps/{app_id}/appEvents", params={"limit": 50})
        return reconcile_live_surfaces(
            client,
            live_version=live_version,
            draft_versions=drafts,
            cpps=cpps,
            experiments=exps,
            events=events,
        )
    except Exception as exc:
        return {
            "complete": False,
            "errors": [str(exc)],
            "asset_surfaces": {},
            "live_placement_ids": [],
            "live_asset_ids_count": 0,
            "live_placement_ids_count": 0,
            "orphan_live_placements": 0,
        }


def summarize_live_surfaces(pairs: Any) -> str:
    """Group (surface_label, locale) pairs by label and count locales."""
    per_label: dict[str, set[str]] = defaultdict(set)
    for pair in pairs or []:
        label, locale = pair[0], pair[1]
        per_label[str(label)].add(str(locale))
    return "; ".join(f"{label} [{len(locales)} locales]" for label, locales in sorted(per_label.items()))


def compute_live_status(
    bucket: str,
    asset_id: str,
    reconciliation: dict[str, Any] | None,
) -> tuple[str, str]:
    """Return (live_status, is_on_live_surface). Fail-closed when reconciliation is incomplete."""
    if reconciliation is None:
        return LIVE_STATUS_NOT_CHECKED, ""
    if not reconciliation.get("complete") or bucket == BUCKET_PROTECTED_UNKNOWN:
        return LIVE_STATUS_UNKNOWN, ""
    on_live = asset_id in (reconciliation.get("asset_surfaces") or {})
    if on_live:
        if bucket == BUCKET_IN_USE:
            return LIVE_STATUS_IN_USE_LIVE, "true"
        return LIVE_STATUS_LIVE_ANOMALY, "true"
    if bucket == BUCKET_IN_USE:
        return LIVE_STATUS_HISTORICAL_ONLY_UNUSED, "false"
    return LIVE_STATUS_NOT_IN_USE, "false"


def atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with tmp_path.open("w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp_path, path)


def write_audit_csv(records: list[dict[str, Any]], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as f:
        writer = csv.DictWriter(f, fieldnames=AUDIT_CSV_HEADERS, lineterminator="\n")
        writer.writeheader()
        for rec in records:
            writer.writerow(
                {
                    "id": rec["id"],
                    "media_type": rec["media_type"],
                    "bucket": rec["bucket"],
                    "live_status": rec.get("live_status", LIVE_STATUS_NOT_CHECKED),
                    "is_on_live_surface": rec.get("is_on_live_surface", ""),
                    "live_surfaces": rec.get("live_surfaces", ""),
                    "state": rec["state"],
                    "placement_lookup_ok": "true" if rec["placement_lookup_ok"] else "false",
                    "placement_count": "" if rec["placement_count"] is None else str(rec["placement_count"]),
                    "active_placement_count": ""
                    if rec["active_placement_count"] is None
                    else str(rec["active_placement_count"]),
                    "inactive_placement_count": ""
                    if rec["inactive_placement_count"] is None
                    else str(rec["inactive_placement_count"]),
                    "latest_placement_date": rec["latest_placement_date"],
                    "placement_summary": rec["placement_summary"],
                    "category": rec["category"],
                    "specId": rec["specId"],
                    "spec_name": rec["spec_name"],
                    "fileName": rec["fileName"],
                    "referenceName": rec["referenceName"],
                    "fileSize": "" if rec["fileSize"] is None else str(rec["fileSize"]),
                    "width": "" if rec["width"] is None else str(rec["width"]),
                    "height": "" if rec["height"] is None else str(rec["height"]),
                    "createdDate": rec["createdDate"],
                    "created_batch_date": rec["created_batch_date"],
                    "lastModifiedDate": rec["lastModifiedDate"],
                    "exact_dup_group": rec["exact_dup_group"],
                    "content_dup_group": rec["content_dup_group"],
                    "dup_group_count": str(rec["dup_group_count"]),
                }
            )


def write_duplicates_csv(dup_rows: list[dict[str, Any]], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as f:
        writer = csv.DictWriter(f, fieldnames=DUPLICATES_CSV_HEADERS, lineterminator="\n")
        writer.writeheader()
        for row in dup_rows:
            writer.writerow(row)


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
        lines.append("|" + "|".join(f" {row[i].ljust(widths[i])} " for i in range(len(headers))) + "|")
    lines.append(sep)
    return "\n".join(lines)


def print_console_summary(
    *,
    app_id: str,
    library_id: str,
    client: ASCClient,
    records: list[dict[str, Any]],
    dup_rows: list[dict[str, Any]],
    backup_path: Path,
    audit_csv_path: Path,
    dup_csv_path: Path,
    ref_data_status: str,
    surface_cross_check: dict[str, Any] | None = None,
) -> None:
    total_active_plcs = sum(r["active_placement_count"] or 0 for r in records)
    total_inactive_plcs = sum(r["inactive_placement_count"] or 0 for r in records)

    print("\n================ ASSET LIBRARY AUDIT SUMMARY ================")
    print(f"App ID                 : {app_id}")
    print(f"assetLibrary ID        : {library_id}")
    print(f"Ref Data lookup        : {ref_data_status}")
    print(f"Total assets audited   : {len(records)}")
    print(f"Total placements found : ACTIVE={total_active_plcs}, NON_ACTIVE={total_inactive_plcs}")
    print(f"HTTP requests sent     : {client.format_request_counts()}")
    print(f"Backup JSON            : {backup_path}")
    print(f"Audit CSV              : {audit_csv_path}")
    print(f"Duplicates CSV         : {dup_csv_path}")

    # 7-bucket breakdown by IMAGE vs VIDEO
    bucket_counts: dict[str, dict[str, int]] = {
        b: {"IMAGE": 0, "VIDEO": 0, "TOTAL": 0} for b in ALL_BUCKETS
    }
    state_counts: Counter[str] = Counter()
    batch_counts: dict[str, Counter[str]] = defaultdict(Counter)
    surface_groups: dict[tuple[str, str, str], dict[str, int]] = defaultdict(
        lambda: {"assets": 0, "active_plcs": 0, "inactive_plcs": 0}
    )

    for rec in records:
        b = rec["bucket"]
        mt = rec["media_type"]
        bucket_counts[b][mt] = bucket_counts[b].get(mt, 0) + 1
        bucket_counts[b]["TOTAL"] += 1
        state_counts[rec["state"] or "<MISSING>"] += 1

        day = rec["created_batch_date"]
        batch_counts[day]["TOTAL"] += 1
        batch_counts[day][b] += 1

        pt_label = ",".join(rec.get("_placement_types") or ()) or "<NO_PLACEMENTS>"
        sg = surface_groups[(mt, rec["category"] or "<NONE>", pt_label)]
        sg["assets"] += 1
        sg["active_plcs"] += rec["active_placement_count"] or 0
        sg["inactive_plcs"] += rec["inactive_placement_count"] or 0

    print("\n7-Bucket Safety Classification (IMAGE vs VIDEO):")
    bucket_table_rows = [
        [
            b,
            str(bucket_counts[b]["IMAGE"]),
            str(bucket_counts[b]["VIDEO"]),
            str(bucket_counts[b]["TOTAL"]),
        ]
        for b in ALL_BUCKETS
    ]
    print(format_ascii_table(["bucket", "IMAGE", "VIDEO", "TOTAL"], bucket_table_rows))

    print("\nExact AppAssetLibraryAssetState Distribution:")
    if state_counts:
        state_rows = [
            [st, str(cnt)] for st, cnt in sorted(state_counts.items(), key=lambda kv: (-kv[1], kv[0]))
        ]
        print(format_ascii_table(["state", "count"], state_rows))
    else:
        print("  (No assets found)")

    print("\nAsset Creation Date Batches (created_batch_date):")
    if batch_counts:
        batch_rows = [
            [
                day,
                str(batch_counts[day]["TOTAL"]),
                str(batch_counts[day][BUCKET_IN_USE]),
                str(batch_counts[day][BUCKET_INACTIVE_PLACEMENTS_ONLY]),
                str(batch_counts[day][BUCKET_UNUSED_DELETABLE_CANDIDATE]),
                str(batch_counts[day][BUCKET_UNUSED_REVIEWED_CANDIDATE]),
            ]
            for day in sorted(batch_counts.keys())
        ]
        print(
            format_ascii_table(
                ["date_batch", "total", "IN_USE", "INACTIVE_ONLY", "UNUSED_DEL", "UNUSED_REV"],
                batch_rows,
            )
        )

    print("\nAsset Library Surface Summary (by media_type, category, placementTypes):")
    if surface_groups:
        surf_rows = [
            [
                mt,
                cat,
                pt_label,
                str(vals["assets"]),
                str(vals["active_plcs"]),
                str(vals["inactive_plcs"]),
            ]
            for (mt, cat, pt_label), vals in sorted(
                surface_groups.items(), key=lambda kv: (-kv[1]["assets"], kv[0])
            )
        ]
        print(
            format_ascii_table(
                ["type", "category", "placementTypes", "assets", "active_plcs", "inactive_plcs"],
                surf_rows,
            )
        )

    if surface_cross_check is not None:
        print("\nActive Store Surfaces Cross-Check (Read-Only Live Comparison):")
        xc_rows: list[list[str]] = []
        lv = surface_cross_check.get("latest_live_version")
        if lv:
            xc_rows.append(
                [
                    f"Latest Live Version ({lv['versionString']})",
                    str(lv["locales"]),
                    str(lv["screenshots"]),
                    str(lv["previews"]),
                    str(lv["screenshots"] + lv["previews"]),
                ]
            )
        for dv in surface_cross_check.get("active_draft_versions") or []:
            xc_rows.append(
                [
                    f"Draft Version ({dv['versionString']} / {dv['appStoreState']})",
                    str(dv["locales"]),
                    str(dv["screenshots"]),
                    str(dv["previews"]),
                    str(dv["screenshots"] + dv["previews"]),
                ]
            )
        for cpp in surface_cross_check.get("cpps") or []:
            for av in cpp.get("active_versions") or []:
                xc_rows.append(
                    [
                        f"CPP {cpp['name']} (v{av['version']} / {av['state']})",
                        str(av["locales"]),
                        str(av["screenshots"]),
                        str(av["previews"]),
                        str(av["screenshots"] + av["previews"]),
                    ]
                )
        for ev in surface_cross_check.get("events") or []:
            xc_rows.append(
                [
                    f"In-App Event ({ev['eventState']})",
                    str(ev["locales"]),
                    str(ev["screenshots"]),
                    str(ev["videos"]),
                    str(ev["screenshots"] + ev["videos"]),
                ]
            )
        xc_rows.append(
            [
                "TOTAL ACTIVE SLOTS (excl. creative headers)",
                "-",
                str(surface_cross_check["total_active_screenshot_and_event_image_slots"]),
                str(surface_cross_check["total_active_preview_and_event_video_slots"]),
                str(surface_cross_check["total_active_slots_excluding_creative_headers"]),
            ]
        )
        print(
            format_ascii_table(
                ["surface", "locales", "images/ss", "videos/pv", "total_slots"],
                xc_rows,
            )
        )
        print(
            f"  Historical versions retained by Apple : {surface_cross_check['superseded_versions_count']} older version(s), "
            f"{surface_cross_check['replaced_cpp_versions_count']} replaced CPP version(s), "
            f"{surface_cross_check['ppo_experiments_total']} PPO experiment(s) ({surface_cross_check['ppo_experiments_active']} active)"
        )

    if surface_cross_check is not None and surface_cross_check.get("live_reconciliation"):
        recon = surface_cross_check["live_reconciliation"]
        print("\nLive Surface Reconciliation (exact placements?include=image,video):")
        print(f"  Complete                : {recon['complete']}")
        for err in recon.get("errors") or []:
            print(f"  [ERROR] {err}")
        print(f"  Live asset IDs          : {recon['live_asset_ids_count']}")
        print(f"  Live placement IDs      : {recon['live_placement_ids_count']}")
        print(f"  Orphan live placements  : {recon['orphan_live_placements']}")
        library_ids = {r["id"] for r in records}
        missing = sorted(set(recon.get("asset_surfaces") or {}) - library_ids)
        print(f"  Live IDs not in library : {len(missing)}")
        all_known_placement_ids: set[str] = set()
        ls_counts: dict[str, dict[str, int]] = {s: {"IMAGE": 0, "VIDEO": 0, "TOTAL": 0} for s in ALL_LIVE_STATUSES}
        for r in records:
            ls = r.get("live_status", LIVE_STATUS_NOT_CHECKED)
            ls_counts[ls][r["media_type"]] += 1
            ls_counts[ls]["TOTAL"] += 1
        print(
            format_ascii_table(
                ["live_status", "IMAGE", "VIDEO", "TOTAL"],
                [
                    [s, str(ls_counts[s]["IMAGE"]), str(ls_counts[s]["VIDEO"]), str(ls_counts[s]["TOTAL"])]
                    for s in ALL_LIVE_STATUSES
                    if ls_counts[s]["TOTAL"]
                ],
            )
        )
        hist = [r for r in records if r.get("live_status") == LIVE_STATUS_HISTORICAL_ONLY_UNUSED]
        if hist:
            by_group: Counter[tuple[str, str, str]] = Counter(
                (r["media_type"], r["category"], ",".join(r.get("_placement_types") or ())) for r in hist
            )
            print(f"\nHISTORICAL_ONLY_UNUSED by (type, category, placementTypes) [{len(hist)} assets]:")
            print(
                format_ascii_table(
                    ["type", "category", "placementTypes", "assets"],
                    [[a, b, c, str(n)] for (a, b, c), n in sorted(by_group.items(), key=lambda kv: -kv[1])],
                )
            )
            by_day = Counter(r["created_batch_date"] for r in hist)
            print("\nHISTORICAL_ONLY_UNUSED by created_batch_date:")
            print(format_ascii_table(["date", "assets"], [[d, str(n)] for d, n in sorted(by_day.items())]))
        anomalies = [r for r in records if r.get("live_status") == LIVE_STATUS_LIVE_ANOMALY]
        for r in anomalies:
            print(f"  [LIVE_ANOMALY] {r['id']} bucket={r['bucket']} state={r['state']}")

    # Top 15 duplicate groups (prioritizing unused_copies > 0, then total_copies)
    print("\nTop 15 Duplicate Groups (2+ copies, sorted by unused_copies desc):")
    if dup_rows:
        content_only = [r for r in dup_rows if r["match_type"] == "CONTENT"]
        display_pool = content_only if content_only else dup_rows
        top_dups = sorted(
            display_pool,
            key=lambda r: (-int(r["unused_copies"]), -int(r["total_copies"]), r["dup_group_id"]),
        )[:15]
        dup_table_rows = [
            [
                str(r["dup_group_id"]),
                str(r["match_type"]),
                str(r["media_type"]),
                str(r["fileName_sample"])[:40],
                str(r["fileSize"]),
                f"{r['width']}x{r['height']}" if r["width"] and r["height"] else "N/A",
                str(r["total_copies"]),
                str(r["in_use_copies"]),
                str(r["unused_copies"]),
            ]
            for r in top_dups
        ]
        print(
            format_ascii_table(
                ["group_id", "match", "type", "fileName_sample", "fileSize", "dims", "total", "in_use", "unused"],
                dup_table_rows,
            )
        )
    else:
        print("  No duplicate groups detected.")

    for bucket_name in (
        BUCKET_INACTIVE_PLACEMENTS_ONLY,
        BUCKET_UNUSED_DELETABLE_CANDIDATE,
        BUCKET_UNUSED_REVIEWED_CANDIDATE,
    ):
        candidates = [r for r in records if r["bucket"] == bucket_name]
        if bucket_name == BUCKET_INACTIVE_PLACEMENTS_ONLY and not candidates:
            continue
        print(f"\nSample {bucket_name} rows ({min(len(candidates), 10)} of {len(candidates)}):")
        if candidates:
            sample_rows = [
                [
                    r["id"],
                    r["media_type"],
                    r["state"],
                    (r["fileName"] or "")[:34],
                    str(r["fileSize"] if r["fileSize"] is not None else "N/A"),
                    f"{r['width']}x{r['height']}" if r["width"] and r["height"] else "N/A",
                    r["exact_dup_group"] or r["content_dup_group"] or "-",
                    r["created_batch_date"],
                ]
                for r in candidates[:10]
            ]
            print(
                format_ascii_table(
                    ["id", "type", "state", "fileName", "fileSize", "dims", "dup_group", "batch_date"],
                    sample_rows,
                )
            )
        else:
            print("  None.")

    print(
        "\n[SAFE MODE] Read-only Asset Library audit complete. ZERO mutations were sent (POST=0, PATCH=0, DELETE=0)."
    )


def run_audit(
    client: ASCClient,
    *,
    app_id: str | None,
    output_dir: Path,
    recent_hours: float = 1.0,
    skip_ref_data: bool = False,
    cross_check_surfaces: bool = False,
    workers: int = 4,
    now_utc: datetime | None = None,
    env_path: Path | None = None,
) -> dict[str, Any]:
    """Execute the complete strictly read-only Asset Library audit pipeline."""
    if client.allow_mutations:
        raise RuntimeError("Safety violation: run_audit requires a read-only ASCClient (allow_mutations=False)")

    resolved_app_id, resolved_bundle_id = resolve_app_id(client, app_id, env_path=env_path)
    print(f"[Step A] Resolving assetLibrary for app_id={resolved_app_id} ...", flush=True)
    library_obj = fetch_asset_library(client, resolved_app_id)
    library_id = str(library_obj["id"])
    print(f"  Resolved assetLibrary ID: {library_id}", flush=True)

    images_raw, images_included = client.get_all_pages(
        f"/v1/appAssetLibraries/{library_id}/images",
        params={"limit": 200},
    )
    videos_raw, videos_included = client.get_all_pages(
        f"/v1/appAssetLibraries/{library_id}/videos",
        params={"limit": 200},
    )
    print(f"  Discovered {len(images_raw)} image(s) and {len(videos_raw)} video(s).", flush=True)

    ref_data_raw, ref_data_status = fetch_ref_data_optional(client, skip=skip_ref_data)
    spec_lookup = build_spec_lookup(ref_data_raw)

    # Step B: Exhaustive per-asset placement verification (fail-closed)
    total_assets = len(images_raw) + len(videos_raw)
    effective_workers = max(1, min(8, int(workers)))
    print(
        f"[Step B] Verifying placements for {total_assets} asset(s) (fail-closed, workers={effective_workers}) ...",
        flush=True,
    )

    eval_now = now_utc if now_utc is not None else datetime.now(timezone.utc)
    raw_items: list[tuple[str, dict[str, Any]]] = [
        ("IMAGE", item) for item in images_raw
    ] + [
        ("VIDEO", item) for item in videos_raw
    ]

    def inspect_one(media_type: str, item: dict[str, Any]) -> tuple[str, dict[str, Any], dict[str, Any]]:
        meta = extract_asset_metadata(item, media_type, spec_lookup=spec_lookup)
        asset_id = meta["id"]
        endpoint = (
            f"/v1/appAssetLibraryImages/{asset_id}/placements"
            if media_type == "IMAGE"
            else f"/v1/appAssetLibraryVideos/{asset_id}/placements"
        )

        placement_lookup_ok = False
        placement_count: int | None = None
        active_placement_count: int | None = None
        inactive_placement_count: int | None = None
        latest_placement_date = ""
        placement_types: tuple[str, ...] = ()
        placement_summary = ""
        placement_data: list[dict[str, Any]] = []
        placement_included: list[dict[str, Any]] = []
        placement_error: str | None = None

        try:
            placement_data, placement_included = client.get_all_pages(endpoint, params={"limit": 200})
            placement_lookup_ok = True
            active_placement_count, inactive_placement_count, latest_placement_date, placement_types = (
                analyze_placements(placement_data)
            )
            placement_count = active_placement_count + inactive_placement_count
            placement_summary = summarize_placements(placement_data, placement_included)
        except Exception as exc:
            # FAIL-CLOSED: never assume placement_count == 0 on lookup error.
            placement_lookup_ok = False
            placement_count = None
            active_placement_count = None
            inactive_placement_count = None
            placement_error = str(exc)
            placement_summary = f"LOOKUP_ERROR: {placement_error}"
            print(
                f"  [WARN] Placement lookup failed for {media_type} {asset_id} -> marking PROTECTED_UNKNOWN ({exc})",
                flush=True,
            )

        backup_entry = {
            "id": asset_id,
            "media_type": media_type,
            "lookup_ok": placement_lookup_ok,
            "count": placement_count,
            "active_count": active_placement_count,
            "inactive_count": inactive_placement_count,
            "error": placement_error,
            "data": placement_data,
            "included": placement_included,
        }

        bucket = classify_asset(
            state=meta["state"],
            placement_lookup_ok=placement_lookup_ok,
            placement_count=placement_count,
            active_placement_count=active_placement_count,
            inactive_placement_count=inactive_placement_count,
            created_date=meta["createdDate"],
            now_utc=eval_now,
            recent_hours=recent_hours,
        )

        record = {
            **meta,
            "placement_lookup_ok": placement_lookup_ok,
            "placement_count": placement_count,
            "active_placement_count": active_placement_count,
            "inactive_placement_count": inactive_placement_count,
            "latest_placement_date": latest_placement_date,
            "placement_summary": placement_summary,
            "bucket": bucket,
            "exact_dup_group": "",
            "content_dup_group": "",
            "dup_group_count": 1,
            "_placement_types": placement_types,
        }
        return f"{media_type}:{asset_id}", backup_entry, record

    placements_backup: dict[str, dict[str, Any]] = {}
    records: list[dict[str, Any]] = []

    if effective_workers <= 1 or total_assets <= 1:
        for idx, (media_type, item) in enumerate(raw_items, start=1):
            pkey, b_entry, rec = inspect_one(media_type, item)
            placements_backup[pkey] = b_entry
            records.append(rec)
            if idx % 100 == 0 or idx == total_assets:
                print(f"  Placement verification progress: {idx}/{total_assets}", flush=True)
    else:
        completed = 0
        with ThreadPoolExecutor(max_workers=effective_workers) as pool:
            futures = [pool.submit(inspect_one, mt, item) for mt, item in raw_items]
            for fut in as_completed(futures):
                pkey, b_entry, rec = fut.result()
                placements_backup[pkey] = b_entry
                records.append(rec)
                completed += 1
                if completed % 100 == 0 or completed == total_assets:
                    print(f"  Placement verification progress: {completed}/{total_assets}", flush=True)

    # Optional Step C: Cross-check active App Store surfaces
    surface_cross_check: dict[str, Any] | None = None
    if cross_check_surfaces:
        surface_cross_check = cross_check_active_surfaces(client, resolved_app_id)

    # Live-surface reconciliation status per asset (bucket itself is never changed)
    live_recon = (surface_cross_check or {}).get("live_reconciliation")
    for rec in records:
        status, on_live = compute_live_status(rec["bucket"], rec["id"], live_recon)
        rec["live_status"] = status
        rec["is_on_live_surface"] = on_live
        pairs = ((live_recon or {}).get("asset_surfaces") or {}).get(rec["id"]) or []
        rec["live_surfaces"] = summarize_live_surfaces(pairs)

    # Dual duplicate detection
    dup_rows, dup_annotations = detect_duplicates(records)
    for rec in records:
        ann = dup_annotations[rec["id"]]
        rec["exact_dup_group"] = ann["exact_dup_group"]
        rec["content_dup_group"] = ann["content_dup_group"]
        rec["dup_group_count"] = ann["dup_group_count"]

    # Deterministic output order in CSV
    bucket_order = {b: i for i, b in enumerate(ALL_BUCKETS)}
    records.sort(key=lambda r: (bucket_order.get(r["bucket"], 99), r["media_type"], r["fileName"], r["id"]))

    output_dir.mkdir(parents=True, exist_ok=True)
    backup_path = output_dir / "asset_library_backup.json"
    audit_csv_path = output_dir / "asset_audit_report.csv"
    dup_csv_path = output_dir / "asset_duplicates_report.csv"

    backup_doc = {
        "backed_up_at": utc_now_iso(),
        "app_id": resolved_app_id,
        "bundle_id": resolved_bundle_id,
        "recent_hours": recent_hours,
        "asset_library": library_obj,
        "ref_data_status": ref_data_status,
        "spec_lookup": spec_lookup,
        "ref_data": ref_data_raw,
        "images": images_raw,
        "images_included": images_included,
        "videos": videos_raw,
        "videos_included": videos_included,
        "placements": placements_backup,
        "surface_cross_check": surface_cross_check,
        "http_request_counts": client.get_request_counts(),
    }

    atomic_write_json(backup_path, backup_doc)
    write_audit_csv(records, audit_csv_path)
    write_duplicates_csv(dup_rows, dup_csv_path)

    print_console_summary(
        app_id=resolved_app_id,
        library_id=library_id,
        client=client,
        records=records,
        dup_rows=dup_rows,
        backup_path=backup_path,
        audit_csv_path=audit_csv_path,
        dup_csv_path=dup_csv_path,
        ref_data_status=ref_data_status,
        surface_cross_check=surface_cross_check,
    )

    return {
        "app_id": resolved_app_id,
        "library_id": library_id,
        "records": records,
        "duplicate_groups": dup_rows,
        "surface_cross_check": surface_cross_check,
        "backup_path": backup_path,
        "audit_csv_path": audit_csv_path,
        "dup_csv_path": dup_csv_path,
        "http_request_counts": client.get_request_counts(),
    }


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Strictly read-only App Store Connect Asset Library discovery, active-vs-inactive "
            "placement audit, dual duplicate detection, 7-bucket fail-closed safety classification, "
            "and optional live store-surface cross-check."
        )
    )
    parser.add_argument(
        "--app-id",
        type=str,
        default=None,
        help="Optional App Store Connect numeric app ID (if omitted, resolved via ASC_BUNDLE_ID in .env).",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help="Directory for JSON backup and CSV reports (default: data/asset_library).",
    )
    parser.add_argument(
        "--recent-hours",
        type=float,
        default=1.0,
        help="Protect unused assets created within this many hours of UTC now (default: 1.0).",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=4,
        help="Concurrent read-only workers for per-asset /placements queries, 1-8 (default: 4).",
    )
    parser.add_argument(
        "--skip-ref-data",
        action="store_true",
        help="Skip optional GET /v1/appAssetLibraryRefData specification lookup.",
    )
    parser.add_argument(
        "--cross-check-surfaces",
        action="store_true",
        help="Read-only cross-check of active App Store versions, CPPs, PPO experiments, and In-App Events.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    client = create_read_only_client()
    run_audit(
        client,
        app_id=args.app_id,
        output_dir=args.output_dir,
        recent_hours=args.recent_hours,
        skip_ref_data=args.skip_ref_data,
        cross_check_surfaces=args.cross_check_surfaces,
        workers=args.workers,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
