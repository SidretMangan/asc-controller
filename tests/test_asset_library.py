"""Offline unit tests for the asc-asset-library workspace skill.

All tests execute 100% offline with zero live App Store Connect API calls.
"""

from __future__ import annotations

import csv
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parent.parent
ASSET_SCRIPTS_DIR = REPO_ROOT / ".agents" / "skills" / "asc-asset-library" / "scripts"
for p in (REPO_ROOT, ASSET_SCRIPTS_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import audit_asset_library as aal  # noqa: E402
import archive_asset_library as arch  # noqa: E402
import cleanup_asset_library as cal  # noqa: E402
from core.asc_client import ASCClient  # noqa: E402


class DummyTokenManager:
    """Offline token manager stub for unit tests."""

    def get_token(self) -> str:
        return "offline.dummy.token"

    def force_refresh(self) -> str:
        return "offline.dummy.token.refreshed"


def make_mock_response(status_code: int = 200, json_data: dict | None = None, text: str = "") -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.headers = {}
    resp.text = text
    resp.json.return_value = json_data if json_data is not None else {}
    return resp


class TestMetadataAndRefDataParsing(unittest.TestCase):
    """Verify video previewFrameImage.image dimensions and appAssetLibraryRefData spec mapping."""

    def test_video_dimensions_parsed_from_preview_frame_image_nested_image(self) -> None:
        video_item = {
            "id": "vid-preview-1",
            "type": "appAssetLibraryVideos",
            "attributes": {
                "category": "APP_SCREENSHOTS_AND_PREVIEWS",
                "fileName": "demo_886x1920.mp4",
                "fileSize": 6250370,
                "referenceName": "Demo Video",
                "specId": "spec-vid-1",
                "state": "APPROVED",
                "createdDate": "2026-11-01T21:43:39Z",
                "lastModifiedDate": "2026-11-01T21:44:00Z",
                "videoAsset": "https://example.com/demo/default.m3u8",
                "previewFrameImage": {
                    "image": {
                        "templateUrl": "https://example.com/thumb/{w}x{h}bb.{f}",
                        "width": 886,
                        "height": 1920,
                    },
                    "state": {"state": "COMPLETE"},
                },
            },
        }
        spec_lookup = {"spec-vid-1": "v886x1920f23~30t15~30u1 (IPHONE_DYNAMIC_ISLAND_MEDIUM_PROFILE)"}
        meta = aal.extract_asset_metadata(video_item, "VIDEO", spec_lookup=spec_lookup)
        self.assertEqual(meta["width"], 886)
        self.assertEqual(meta["height"], 1920)
        self.assertEqual(meta["spec_name"], spec_lookup["spec-vid-1"])
        self.assertEqual(meta["created_batch_date"], "2026-11-01")

    def test_build_spec_lookup_maps_image_and_video_specs_from_ref_data(self) -> None:
        ref_items = [
            {
                "type": "appAssetLibraryRefData",
                "id": "ref-1",
                "attributes": {
                    "placementProfileGroups": [
                        {
                            "placementProfileGroupId": "IPHONE_DYNAMIC_ISLAND_MEDIUM_PROFILE",
                            "platform": "IOS",
                            "displayClassId": "IPHONE_61",
                        },
                        {
                            "placementProfileGroupId": "DEFAULT_PROFILE",
                            "platform": "IOS",
                            "displayClassId": "DEFAULT",
                        },
                    ],
                    "placementTypes": [
                        {
                            "placementTypeId": "APP_SCREENSHOT",
                            "specMappings": [
                                {
                                    "placementGroupId": "IPHONE_DYNAMIC_ISLAND_MEDIUM_PROFILE",
                                    "specs": ["spec-img-iphone"],
                                }
                            ],
                        },
                        {
                            "placementTypeId": "IMESSAGE_APP_SCREENSHOT",
                            "specMappings": [
                                {
                                    "placementGroupId": "IMESSAGE_IPHONE_PROFILE",
                                    "specs": ["spec-img-iphone"],
                                }
                            ],
                        },
                        {
                            "placementTypeId": "PRODUCT_PAGE_HEADER_ASSET",
                            "specMappings": [
                                {
                                    "placementGroupId": "DEFAULT_PROFILE",
                                    "specs": ["spec-img-header"],
                                }
                            ],
                        },
                        {
                            "placementTypeId": "APP_PREVIEW",
                            "specMappings": [
                                {
                                    "placementGroupId": "IPHONE_DYNAMIC_ISLAND_MEDIUM_PROFILE",
                                    "specs": ["spec-vid-iphone"],
                                }
                            ],
                        },
                    ],
                    "imageSpecs": [
                        {"specId": "spec-img-iphone", "shortName": "i1206x2622a0"},
                        {"specId": "spec-img-header", "shortName": "i5244x2950a0"},
                    ],
                    "videoSpecs": [
                        {"specId": "spec-vid-iphone", "shortName": "v886x1920f23~30t15~30u1"},
                    ],
                },
            }
        ]
        lookup = aal.build_spec_lookup(ref_items)
        self.assertIn("i1206x2622a0", lookup["spec-img-iphone"])
        self.assertIn("IPHONE_DYNAMIC_ISLAND_MEDIUM_PROFILE", lookup["spec-img-iphone"])
        self.assertNotIn("IMESSAGE_", lookup["spec-img-iphone"])
        self.assertEqual(lookup["spec-img-header"], "i5244x2950a0 (PRODUCT_PAGE_HEADER_ASSET)")
        self.assertIn("v886x1920f23~30t15~30u1", lookup["spec-vid-iphone"])


class TestClassifyAssetSevenBuckets(unittest.TestCase):
    """Verify strict 7-bucket fail-closed safety classification including active vs. inactive placements."""

    NOW_UTC = datetime(2026, 12, 11, 12, 0, 0, tzinfo=timezone.utc)
    OLD_DATE = "2026-12-01T10:00:00Z"
    RECENT_DATE = "2026-12-11T11:30:00Z"  # 30 minutes before NOW_UTC

    def test_in_use_strictly_overrides_any_valid_state(self) -> None:
        for state in (
            "PREPARE_FOR_SUBMISSION",
            "FAILED",
            "APPROVED",
            "ACCEPTED",
            "ARCHIVED",
            "REJECTED",
            "AWAITING_UPLOAD",
            "UPLOAD_COMPLETE",
            "READY_FOR_REVIEW",
            "WAITING_FOR_REVIEW",
            "IN_REVIEW",
        ):
            with self.subTest(state=state):
                bucket = aal.classify_asset(
                    state=state,
                    placement_lookup_ok=True,
                    active_placement_count=1,
                    inactive_placement_count=2,
                    created_date=self.OLD_DATE,
                    now_utc=self.NOW_UTC,
                    recent_hours=1.0,
                )
                self.assertEqual(bucket, aal.BUCKET_IN_USE)

    def test_inactive_placements_only_classified_separately_from_in_use(self) -> None:
        for state in ("APPROVED", "PREPARE_FOR_SUBMISSION", "FAILED"):
            with self.subTest(state=state):
                bucket = aal.classify_asset(
                    state=state,
                    placement_lookup_ok=True,
                    active_placement_count=0,
                    inactive_placement_count=3,
                    created_date=self.OLD_DATE,
                    now_utc=self.NOW_UTC,
                    recent_hours=1.0,
                )
                self.assertEqual(bucket, aal.BUCKET_INACTIVE_PLACEMENTS_ONLY)

    def test_backward_compatible_placement_count_argument(self) -> None:
        self.assertEqual(
            aal.classify_asset(
                state="APPROVED",
                placement_lookup_ok=True,
                placement_count=1,
                created_date=self.OLD_DATE,
                now_utc=self.NOW_UTC,
            ),
            aal.BUCKET_IN_USE,
        )
        self.assertEqual(
            aal.classify_asset(
                state="PREPARE_FOR_SUBMISSION",
                placement_lookup_ok=True,
                placement_count=0,
                created_date=self.OLD_DATE,
                now_utc=self.NOW_UTC,
            ),
            aal.BUCKET_UNUSED_DELETABLE_CANDIDATE,
        )

    def test_fail_closed_protected_unknown_on_lookup_failure_or_bad_state(self) -> None:
        self.assertEqual(
            aal.classify_asset(
                state="PREPARE_FOR_SUBMISSION",
                placement_lookup_ok=False,
                active_placement_count=0,
                inactive_placement_count=0,
                created_date=self.OLD_DATE,
                now_utc=self.NOW_UTC,
            ),
            aal.BUCKET_PROTECTED_UNKNOWN,
        )
        self.assertEqual(
            aal.classify_asset(
                state="FAILED",
                placement_lookup_ok=False,
                placement_count=None,
                created_date=self.OLD_DATE,
                now_utc=self.NOW_UTC,
            ),
            aal.BUCKET_PROTECTED_UNKNOWN,
        )
        for bad_state in (None, "", "   ", "NEW_UNRECOGNIZED_STATE"):
            with self.subTest(bad_state=bad_state):
                self.assertEqual(
                    aal.classify_asset(
                        state=bad_state,
                        placement_lookup_ok=True,
                        active_placement_count=0,
                        inactive_placement_count=0,
                        created_date=self.OLD_DATE,
                        now_utc=self.NOW_UTC,
                    ),
                    aal.BUCKET_PROTECTED_UNKNOWN,
                )

    def test_protected_active_or_recent_triggers_on_review_states_and_recent_timestamp(self) -> None:
        for active_state in ("WAITING_FOR_REVIEW", "IN_REVIEW"):
            with self.subTest(active_state=active_state):
                self.assertEqual(
                    aal.classify_asset(
                        state=active_state,
                        placement_lookup_ok=True,
                        active_placement_count=0,
                        inactive_placement_count=0,
                        created_date=self.OLD_DATE,
                        now_utc=self.NOW_UTC,
                        recent_hours=1.0,
                    ),
                    aal.BUCKET_PROTECTED_ACTIVE_OR_RECENT,
                )

        for state in ("PREPARE_FOR_SUBMISSION", "FAILED", "APPROVED", "ARCHIVED"):
            with self.subTest(recent_state=state):
                self.assertEqual(
                    aal.classify_asset(
                        state=state,
                        placement_lookup_ok=True,
                        active_placement_count=0,
                        inactive_placement_count=0,
                        created_date=self.RECENT_DATE,
                        now_utc=self.NOW_UTC,
                        recent_hours=1.0,
                    ),
                    aal.BUCKET_PROTECTED_ACTIVE_OR_RECENT,
                )

        self.assertEqual(
            aal.classify_asset(
                state="PREPARE_FOR_SUBMISSION",
                placement_lookup_ok=True,
                active_placement_count=0,
                inactive_placement_count=0,
                created_date="not-a-timestamp",
                now_utc=self.NOW_UTC,
                recent_hours=1.0,
            ),
            aal.BUCKET_PROTECTED_ACTIVE_OR_RECENT,
        )

    def test_already_archived(self) -> None:
        self.assertEqual(
            aal.classify_asset(
                state="ARCHIVED",
                placement_lookup_ok=True,
                active_placement_count=0,
                inactive_placement_count=0,
                created_date=self.OLD_DATE,
                now_utc=self.NOW_UTC,
                recent_hours=1.0,
            ),
            aal.BUCKET_ALREADY_ARCHIVED,
        )

    def test_unused_deletable_candidate_states(self) -> None:
        for state in (
            "AWAITING_UPLOAD",
            "UPLOAD_COMPLETE",
            "PREPARE_FOR_SUBMISSION",
            "READY_FOR_REVIEW",
            "REJECTED",
            "FAILED",
        ):
            with self.subTest(state=state):
                self.assertEqual(
                    aal.classify_asset(
                        state=state,
                        placement_lookup_ok=True,
                        active_placement_count=0,
                        inactive_placement_count=0,
                        created_date=self.OLD_DATE,
                        now_utc=self.NOW_UTC,
                        recent_hours=1.0,
                    ),
                    aal.BUCKET_UNUSED_DELETABLE_CANDIDATE,
                )

    def test_unused_reviewed_candidate_states(self) -> None:
        for state in ("APPROVED", "ACCEPTED"):
            with self.subTest(state=state):
                self.assertEqual(
                    aal.classify_asset(
                        state=state,
                        placement_lookup_ok=True,
                        active_placement_count=0,
                        inactive_placement_count=0,
                        created_date=self.OLD_DATE,
                        now_utc=self.NOW_UTC,
                        recent_hours=1.0,
                    ),
                    aal.BUCKET_UNUSED_REVIEWED_CANDIDATE,
                )


class TestDualDuplicateDetection(unittest.TestCase):
    """Verify exact and filename-agnostic content duplicate detection."""

    def test_exact_and_filename_variant_duplicates_split_in_use_and_unused(self) -> None:
        records = [
            {
                "id": "img-exact-1",
                "media_type": "IMAGE",
                "fileName": "hero.png",
                "fileSize": 500000,
                "specId": "IPHONE_67",
                "width": 1290,
                "height": 2796,
                "bucket": aal.BUCKET_IN_USE,
            },
            {
                "id": "img-exact-2",
                "media_type": "IMAGE",
                "fileName": "hero.png",
                "fileSize": 500000,
                "specId": "IPHONE_67",
                "width": 1290,
                "height": 2796,
                "bucket": aal.BUCKET_UNUSED_DELETABLE_CANDIDATE,
            },
            {
                "id": "img-var-1",
                "media_type": "IMAGE",
                "fileName": "shot.png",
                "fileSize": 612345,
                "specId": "IPHONE_67",
                "width": 1290,
                "height": 2796,
                "bucket": aal.BUCKET_IN_USE,
            },
            {
                "id": "img-var-2",
                "media_type": "IMAGE",
                "fileName": "shot (1).png",
                "fileSize": 612345,
                "specId": "IPHONE_67",
                "width": 1290,
                "height": 2796,
                "bucket": aal.BUCKET_UNUSED_REVIEWED_CANDIDATE,
            },
            {
                "id": "img-var-3",
                "media_type": "IMAGE",
                "fileName": "shot copy.png",
                "fileSize": 612345,
                "specId": "IPHONE_67",
                "width": 1290,
                "height": 2796,
                "bucket": aal.BUCKET_INACTIVE_PLACEMENTS_ONLY,
            },
            {
                "id": "img-unique-1",
                "media_type": "IMAGE",
                "fileName": "unique.png",
                "fileSize": 999999,
                "specId": "IPHONE_67",
                "width": 1290,
                "height": 2796,
                "bucket": aal.BUCKET_IN_USE,
            },
        ]

        dup_rows, annotations = aal.detect_duplicates(records)

        exact_rows = [r for r in dup_rows if r["match_type"] == "EXACT"]
        content_rows = [r for r in dup_rows if r["match_type"] == "CONTENT"]

        self.assertEqual(len(exact_rows), 1)
        exact = exact_rows[0]
        self.assertEqual(exact["fileName_sample"], "hero.png")
        self.assertEqual(exact["total_copies"], 2)
        self.assertEqual(exact["in_use_copies"], 1)
        self.assertEqual(exact["unused_copies"], 1)
        self.assertEqual(exact["in_use_ids"], "img-exact-1")
        self.assertEqual(exact["unused_ids"], "img-exact-2")

        self.assertEqual(len(content_rows), 2)
        variant_group = next(r for r in content_rows if r["fileSize"] == 612345)
        self.assertEqual(variant_group["total_copies"], 3)
        self.assertEqual(variant_group["in_use_copies"], 1)
        self.assertEqual(variant_group["unused_copies"], 1)
        self.assertEqual(variant_group["in_use_ids"], "img-var-1")
        # img-var-3 is INACTIVE_PLACEMENTS_ONLY and MUST NOT appear in unused_ids!
        self.assertEqual(variant_group["unused_ids"], "img-var-2")
        self.assertIn("shot.png", variant_group["fileName_sample"])
        self.assertIn("shot (1).png", variant_group["fileName_sample"])

        self.assertTrue(annotations["img-exact-1"]["exact_dup_group"].startswith("EXACT-"))
        self.assertTrue(annotations["img-exact-1"]["content_dup_group"].startswith("CONTENT-"))
        self.assertEqual(annotations["img-exact-1"]["dup_group_count"], 2)
        self.assertEqual(annotations["img-unique-1"]["dup_group_count"], 1)


class TestReadOnlyClientAndOfflinePipeline(unittest.TestCase):
    """Verify audit_asset_library strictly enforces ASCClient(allow_mutations=False)."""

    def test_create_read_only_client_passes_allow_mutations_false(self) -> None:
        fake_client = ASCClient(DummyTokenManager(), allow_mutations=False)  # type: ignore[arg-type]
        with patch.object(aal.ASCClient, "from_env", return_value=fake_client) as mock_from_env:
            client = aal.create_read_only_client()

        mock_from_env.assert_called_once_with(env_path=None, allow_mutations=False, max_retries=3)
        self.assertFalse(client.allow_mutations)
        with self.assertRaises(RuntimeError):
            client.delete("/v1/appAssetLibraryImages/123")
        with self.assertRaises(RuntimeError):
            client.patch("/v1/appAssetLibraryImages/123", {"data": {}})

    def test_run_audit_rejects_mutating_client(self) -> None:
        unsafe_client = ASCClient(DummyTokenManager(), allow_mutations=True)  # type: ignore[arg-type]
        with tempfile.TemporaryDirectory() as tmpdir:
            with self.assertRaises(RuntimeError):
                aal.run_audit(
                    unsafe_client,
                    app_id="1234567890",
                    output_dir=Path(tmpdir),
                )

    def test_end_to_end_offline_audit_with_cross_check_and_inactive_placements(self) -> None:
        client = ASCClient(DummyTokenManager(), allow_mutations=False, max_retries=0)  # type: ignore[arg-type]

        def fake_session_request(method: str, url: str, **kwargs):
            self.assertEqual(method, "GET")
            if url.endswith("/v1/apps/1234567890/assetLibrary"):
                return make_mock_response(200, {"data": {"type": "appAssetLibraries", "id": "lib-1"}})
            if url.endswith("/v1/appAssetLibraries/lib-1/images"):
                return make_mock_response(
                    200,
                    {
                        "data": [
                            {
                                "type": "appAssetLibraryImages",
                                "id": "img-1",
                                "attributes": {
                                    "category": "APP_SCREENSHOTS_AND_PREVIEWS",
                                    "fileName": "shot.png",
                                    "fileSize": 1000,
                                    "referenceName": "Shot 1",
                                    "specId": "SPEC_67",
                                    "state": "APPROVED",
                                    "createdDate": "2026-11-01T00:00:00Z",
                                    "lastModifiedDate": "2026-11-01T00:00:00Z",
                                    "imageAsset": {"width": 1290, "height": 2796},
                                },
                            },
                            {
                                "type": "appAssetLibraryImages",
                                "id": "img-2",
                                "attributes": {
                                    "category": "APP_SCREENSHOTS_AND_PREVIEWS",
                                    "fileName": "shot (1).png",
                                    "fileSize": 1000,
                                    "referenceName": "Shot 1 dup",
                                    "specId": "SPEC_67",
                                    "state": "PREPARE_FOR_SUBMISSION",
                                    "createdDate": "2026-11-02T00:00:00Z",
                                    "lastModifiedDate": "2026-11-02T00:00:00Z",
                                    "imageAsset": {"width": 1290, "height": 2796},
                                },
                            },
                            {
                                "type": "appAssetLibraryImages",
                                "id": "img-3",
                                "attributes": {
                                    "category": "APP_SCREENSHOTS_AND_PREVIEWS",
                                    "fileName": "legacy.png",
                                    "fileSize": 2222,
                                    "referenceName": "Legacy",
                                    "specId": "SPEC_67",
                                    "state": "APPROVED",
                                    "createdDate": "2026-10-15T00:00:00Z",
                                    "lastModifiedDate": "2026-10-15T00:00:00Z",
                                    "imageAsset": {"width": 1290, "height": 2796},
                                },
                            },
                            {
                                "type": "appAssetLibraryImages",
                                "id": "img-4",
                                "attributes": {
                                    "category": "APP_SCREENSHOTS_AND_PREVIEWS",
                                    "fileName": "old_release.png",
                                    "fileSize": 3333,
                                    "referenceName": "Old release",
                                    "specId": "SPEC_67",
                                    "state": "APPROVED",
                                    "createdDate": "2026-10-16T00:00:00Z",
                                    "lastModifiedDate": "2026-10-16T00:00:00Z",
                                    "imageAsset": {"width": 1290, "height": 2796},
                                },
                            },
                        ],
                        "links": {},
                    },
                )
            if url.endswith("/v1/appAssetLibraries/lib-1/videos"):
                return make_mock_response(
                    200,
                    {
                        "data": [
                            {
                                "type": "appAssetLibraryVideos",
                                "id": "vid-1",
                                "attributes": {
                                    "category": "APP_SCREENSHOTS_AND_PREVIEWS",
                                    "fileName": "preview.mp4",
                                    "fileSize": 5000000,
                                    "referenceName": "Preview",
                                    "specId": "SPEC_VID_67",
                                    "state": "PREPARE_FOR_SUBMISSION",
                                    "createdDate": "2026-11-03T00:00:00Z",
                                    "lastModifiedDate": "2026-11-03T00:00:00Z",
                                    "videoAsset": "https://example.com/preview.m3u8",
                                    "previewFrameImage": {
                                        "image": {"width": 886, "height": 1920},
                                        "state": {"state": "COMPLETE"},
                                    },
                                },
                            }
                        ],
                        "links": {},
                    },
                )
            if url.endswith("/v1/appAssetLibraryRefData"):
                return make_mock_response(
                    200,
                    {
                        "data": [
                            {
                                "type": "appAssetLibraryRefData",
                                "id": "ref",
                                "attributes": {
                                    "placementProfileGroups": [],
                                    "placementTypes": [
                                        {
                                            "placementTypeId": "APP_SCREENSHOT",
                                            "specMappings": [
                                                {"placementGroupId": "IPHONE_PROFILE", "specs": ["SPEC_67"]}
                                            ],
                                        }
                                    ],
                                    "imageSpecs": [{"specId": "SPEC_67", "shortName": "i1290x2796a0"}],
                                    "videoSpecs": [{"specId": "SPEC_VID_67", "shortName": "v886x1920"}],
                                },
                            }
                        ],
                        "links": {},
                    },
                )
            if url.endswith("/v1/appAssetLibraryImages/img-1/placements"):
                return make_mock_response(
                    200,
                    {
                        "data": [
                            {
                                "type": "appAssetLibraryPlacements",
                                "id": "plc-1",
                                "attributes": {
                                    "placementType": "APP_SCREENSHOT",
                                    "placementGroup": "IPHONE_PROFILE",
                                    "createdDate": "2026-11-29T00:00:00Z",
                                    "state": "ACTIVE",
                                },
                            }
                        ],
                        "links": {},
                    },
                )
            if url.endswith("/v1/appAssetLibraryImages/img-2/placements"):
                return make_mock_response(200, {"data": [], "links": {}})
            if url.endswith("/v1/appAssetLibraryImages/img-3/placements"):
                return make_mock_response(
                    200,
                    {
                        "data": [
                            {
                                "type": "appAssetLibraryPlacements",
                                "id": "plc-inactive",
                                "attributes": {
                                    "placementType": "APP_SCREENSHOT",
                                    "placementGroup": "IPHONE_PROFILE",
                                    "createdDate": "2026-10-15T00:00:00Z",
                                    "state": "INACTIVE",
                                },
                            }
                        ],
                        "links": {},
                    },
                )
            if url.endswith("/v1/appAssetLibraryVideos/vid-1/placements"):
                return make_mock_response(500, {"errors": [{"code": "SERVER_ERROR", "detail": "Boom"}]})
            # Cross-check surface endpoints
            if url.endswith("/v1/apps/1234567890/appStoreVersions"):
                return make_mock_response(
                    200,
                    {
                        "data": [
                            {
                                "id": "ver-2",
                                "attributes": {
                                    "versionString": "1.0.2",
                                    "appStoreState": "READY_FOR_SALE",
                                    "appVersionState": "READY_FOR_DISTRIBUTION",
                                    "createdDate": "2026-11-29T00:00:00Z",
                                },
                            },
                            {
                                "id": "ver-1",
                                "attributes": {
                                    "versionString": "1.0.1",
                                    "appStoreState": "READY_FOR_SALE",
                                    "appVersionState": "READY_FOR_DISTRIBUTION",
                                    "createdDate": "2026-11-01T00:00:00Z",
                                },
                            },
                        ],
                        "links": {},
                    },
                )
            if url.endswith("/v1/appStoreVersions/ver-2/appStoreVersionLocalizations"):
                return make_mock_response(200, {"data": [{"id": "loc-1", "attributes": {"locale": "en-US"}}], "links": {}})
            if url.endswith("/v1/appStoreVersionLocalizations/loc-1/appScreenshotSets"):
                return make_mock_response(
                    200,
                    {"data": [], "included": [{"type": "appScreenshots", "id": "ss-1"}], "links": {}},
                )
            if url.endswith("/v1/appStoreVersionLocalizations/loc-1/appPreviewSets"):
                return make_mock_response(200, {"data": [], "included": [], "links": {}})
            if url.endswith("/v1/apps/1234567890/appCustomProductPages"):
                return make_mock_response(
                    200,
                    {"data": [{"id": "cpp-1", "attributes": {"name": "Sample CPP", "visible": True}}], "links": {}},
                )
            if url.endswith("/v1/appCustomProductPages/cpp-1/appCustomProductPageVersions"):
                return make_mock_response(
                    200,
                    {
                        "data": [
                            {"id": "cppv-1", "attributes": {"version": "1", "state": "REPLACED_WITH_NEW_VERSION"}},
                            {"id": "cppv-2", "attributes": {"version": "2", "state": "APPROVED"}},
                        ],
                        "links": {},
                    },
                )
            if url.endswith("/v1/appCustomProductPageVersions/cppv-2/appCustomProductPageLocalizations"):
                return make_mock_response(200, {"data": [{"id": "cloc-1"}], "links": {}})
            if url.endswith("/v1/appCustomProductPageLocalizations/cloc-1/appScreenshotSets"):
                return make_mock_response(
                    200,
                    {"data": [], "included": [{"type": "appScreenshots", "id": "css-1"}], "links": {}},
                )
            if url.endswith("/v1/appCustomProductPageLocalizations/cloc-1/appPreviewSets"):
                return make_mock_response(
                    200,
                    {"data": [], "included": [{"type": "appPreviews", "id": "cpv-1"}], "links": {}},
                )
            if url.endswith("/v1/apps/1234567890/appStoreVersionExperimentsV2"):
                return make_mock_response(200, {"data": [], "links": {}})
            if url.endswith("/v1/appAssetLibraryImages/img-4/placements"):
                return make_mock_response(
                    200,
                    {
                        "data": [
                            {
                                "type": "appAssetLibraryPlacements",
                                "id": "plc-old",
                                "attributes": {
                                    "placementType": "APP_SCREENSHOT",
                                    "placementGroup": "IPHONE_PROFILE",
                                    "createdDate": "2026-10-16T00:00:00Z",
                                    "state": "ACTIVE",
                                },
                            }
                        ],
                        "links": {},
                    },
                )
            if url.endswith("/v1/appStoreVersionLocalizations/loc-1/placements"):
                return make_mock_response(
                    200,
                    {
                        "data": [
                            {
                                "type": "appAssetLibraryPlacements",
                                "id": "plc-1",
                                "attributes": {"state": "ACTIVE"},
                                "relationships": {"image": {"data": {"type": "appAssetLibraryImages", "id": "img-1"}}},
                            }
                        ],
                        "links": {},
                    },
                )
            if url.endswith("/v1/appCustomProductPageLocalizations/cloc-1/placements"):
                return make_mock_response(200, {"data": [], "links": {}})
            if url.endswith("/v1/apps/1234567890/appEvents"):
                return make_mock_response(200, {"data": [], "links": {}})
            raise AssertionError(f"Unexpected URL requested: {url}")

        mock_session = MagicMock()
        mock_session.request.side_effect = fake_session_request

        with tempfile.TemporaryDirectory() as tmpdir:
            out_dir = Path(tmpdir)
            stdout_buf = io.StringIO()
            with (
                patch.object(aal, "create_read_only_client", return_value=client),
                patch.object(client, "_session", return_value=mock_session),
                redirect_stdout(stdout_buf),
            ):
                rc = aal.main(
                    [
                        "--app-id",
                        "1234567890",
                        "--output-dir",
                        str(out_dir),
                        "--cross-check-surfaces",
                        "--workers",
                        "1",
                    ]
                )

            self.assertEqual(rc, 0)
            counts = client.get_request_counts()
            self.assertGreater(counts["GET"], 0)
            self.assertEqual(counts["POST"], 0)
            self.assertEqual(counts["PATCH"], 0)
            self.assertEqual(counts["PUT"], 0)
            self.assertEqual(counts["DELETE"], 0)

            backup_data = json.loads((out_dir / "asset_library_backup.json").read_text(encoding="utf-8"))
            xc = backup_data["surface_cross_check"]
            self.assertEqual(xc["versions_total"], 2)
            self.assertEqual(xc["superseded_versions_count"], 1)
            self.assertEqual(xc["latest_live_version"]["versionString"], "1.0.2")
            self.assertEqual(xc["replaced_cpp_versions_count"], 1)
            self.assertEqual(xc["total_active_slots_excluding_creative_headers"], 3)
            self.assertTrue(xc["live_reconciliation"]["complete"])
            self.assertEqual(xc["live_reconciliation"]["live_asset_ids_count"], 1)
            self.assertEqual(xc["live_reconciliation"]["live_placement_ids"], ["plc-1"])

            with (out_dir / "asset_audit_report.csv").open("r", encoding="utf-8", newline="") as f:
                reader = csv.DictReader(f)
                self.assertEqual(reader.fieldnames, aal.AUDIT_CSV_HEADERS)
                rows_by_id = {r["id"]: r for r in reader}

            self.assertEqual(rows_by_id["img-1"]["bucket"], aal.BUCKET_IN_USE)
            self.assertEqual(rows_by_id["img-1"]["active_placement_count"], "1")
            self.assertEqual(rows_by_id["img-1"]["inactive_placement_count"], "0")
            self.assertEqual(rows_by_id["img-1"]["spec_name"], "i1290x2796a0 (IPHONE_PROFILE)")

            self.assertEqual(rows_by_id["img-2"]["bucket"], aal.BUCKET_UNUSED_DELETABLE_CANDIDATE)
            self.assertEqual(rows_by_id["img-3"]["bucket"], aal.BUCKET_INACTIVE_PLACEMENTS_ONLY)
            self.assertEqual(rows_by_id["img-3"]["active_placement_count"], "0")
            self.assertEqual(rows_by_id["img-3"]["inactive_placement_count"], "1")

            self.assertEqual(rows_by_id["vid-1"]["bucket"], aal.BUCKET_PROTECTED_UNKNOWN)
            self.assertEqual(rows_by_id["vid-1"]["width"], "886")
            self.assertEqual(rows_by_id["vid-1"]["height"], "1920")
            self.assertEqual(rows_by_id["vid-1"]["spec_name"], "v886x1920")

            # Live-surface reconciliation columns
            self.assertEqual(rows_by_id["img-1"]["live_status"], aal.LIVE_STATUS_IN_USE_LIVE)
            self.assertEqual(rows_by_id["img-1"]["is_on_live_surface"], "true")
            self.assertIn("VERSION 1.0.2 (READY_FOR_SALE) [1 locales]", rows_by_id["img-1"]["live_surfaces"])
            self.assertEqual(rows_by_id["img-4"]["bucket"], aal.BUCKET_IN_USE)
            self.assertEqual(rows_by_id["img-4"]["live_status"], aal.LIVE_STATUS_HISTORICAL_ONLY_UNUSED)
            self.assertEqual(rows_by_id["img-4"]["is_on_live_surface"], "false")
            self.assertEqual(rows_by_id["img-2"]["live_status"], aal.LIVE_STATUS_NOT_IN_USE)
            self.assertEqual(rows_by_id["vid-1"]["live_status"], aal.LIVE_STATUS_UNKNOWN)


class TestLiveSurfaceReconciliation(unittest.TestCase):
    """Verify exact live-surface reconciliation logic and its fail-closed behavior."""

    def test_compute_live_status_decision_table(self) -> None:
        recon_ok = {"complete": True, "asset_surfaces": {"live-1": [["VERSION 1.0.2 (READY_FOR_SALE)", "en-US"]]}}
        recon_bad = {"complete": False, "asset_surfaces": {"live-1": []}}
        f = aal.compute_live_status
        self.assertEqual(f(aal.BUCKET_IN_USE, "live-1", None), (aal.LIVE_STATUS_NOT_CHECKED, ""))
        self.assertEqual(f(aal.BUCKET_IN_USE, "live-1", recon_ok), (aal.LIVE_STATUS_IN_USE_LIVE, "true"))
        self.assertEqual(
            f(aal.BUCKET_IN_USE, "old-1", recon_ok), (aal.LIVE_STATUS_HISTORICAL_ONLY_UNUSED, "false")
        )
        self.assertEqual(
            f(aal.BUCKET_UNUSED_DELETABLE_CANDIDATE, "x", recon_ok), (aal.LIVE_STATUS_NOT_IN_USE, "false")
        )
        self.assertEqual(
            f(aal.BUCKET_UNUSED_DELETABLE_CANDIDATE, "live-1", recon_ok), (aal.LIVE_STATUS_LIVE_ANOMALY, "true")
        )
        # Fail-closed: incomplete reconciliation or unknown bucket never yields HISTORICAL_ONLY_UNUSED.
        self.assertEqual(f(aal.BUCKET_IN_USE, "old-1", recon_bad), (aal.LIVE_STATUS_UNKNOWN, ""))
        self.assertEqual(f(aal.BUCKET_PROTECTED_UNKNOWN, "old-1", recon_ok), (aal.LIVE_STATUS_UNKNOWN, ""))

    def test_summarize_live_surfaces_groups_locales(self) -> None:
        pairs = [["CPP Sample CPP v2 (APPROVED)", "en-US"], ["CPP Sample CPP v2 (APPROVED)", "fr-FR"],
                 ["VERSION 1.0.2 (READY_FOR_SALE)", "en-US"], ["VERSION 1.0.2 (READY_FOR_SALE)", "en-US"]]
        self.assertEqual(
            aal.summarize_live_surfaces(pairs),
            "CPP Sample CPP v2 (APPROVED) [2 locales]; VERSION 1.0.2 (READY_FOR_SALE) [1 locales]",
        )
        self.assertEqual(aal.summarize_live_surfaces([]), "")

    def test_live_reconciliation_fail_closed_on_surface_error(self) -> None:
        client = ASCClient(DummyTokenManager(), allow_mutations=False, max_retries=0)  # type: ignore[arg-type]

        def fake_session_request(method: str, url: str, **kwargs):
            self.assertEqual(method, "GET")
            if url.endswith("/v1/appStoreVersions/ver-1/appStoreVersionLocalizations"):
                return make_mock_response(
                    200, {"data": [{"id": "loc-1", "attributes": {"locale": "en-US"}}], "links": {}}
                )
            if url.endswith("/v1/appStoreVersionLocalizations/loc-1/placements"):
                return make_mock_response(500, {"errors": [{"code": "SERVER_ERROR", "detail": "Boom"}]})
            raise AssertionError(f"Unexpected URL requested: {url}")

        mock_session = MagicMock()
        mock_session.request.side_effect = fake_session_request
        live_version = {"id": "ver-1", "attributes": {"versionString": "1.0.1", "appStoreState": "READY_FOR_SALE"}}
        with patch.object(client, "_session", return_value=mock_session):
            recon = aal.reconcile_live_surfaces(
                client, live_version=live_version, draft_versions=[], cpps=[], experiments=[], events=[]
            )
        self.assertFalse(recon["complete"])
        self.assertTrue(recon["errors"])
        status, _ = aal.compute_live_status(aal.BUCKET_IN_USE, "any-asset", recon)
        self.assertEqual(status, aal.LIVE_STATUS_UNKNOWN)
        self.assertNotEqual(status, aal.LIVE_STATUS_HISTORICAL_ONLY_UNUSED)


class TestCleanupAssetLibrary(unittest.TestCase):
    """Offline tests for cleanup_asset_library.py safety gates, responses, and idempotency."""

    def _write_sample_audit_csv(self, path: Path, rows: list[dict[str, str]]) -> None:
        with path.open("w", encoding="utf-8", newline="\n") as f:
            writer = csv.DictWriter(f, fieldnames=aal.AUDIT_CSV_HEADERS, lineterminator="\n")
            writer.writeheader()
            for r in rows:
                full = {h: "" for h in aal.AUDIT_CSV_HEADERS}
                full.update(r)
                writer.writerow(full)

    def test_dry_run_default_blocks_all_deletes_with_read_only_client(self) -> None:
        fake_ro_client = ASCClient(DummyTokenManager(), allow_mutations=False)  # type: ignore[arg-type]
        with patch.object(cal.ASCClient, "from_env", return_value=fake_ro_client) as mock_from_env:
            created = cal.create_client(apply=False)
        mock_from_env.assert_called_once_with(env_path=None, allow_mutations=False, max_retries=3)
        self.assertFalse(created.allow_mutations)
        with self.assertRaises(RuntimeError):
            created.delete("/v1/appAssetLibraryImages/img-del-1")

        with tempfile.TemporaryDirectory() as tmpdir:
            audit_csv = Path(tmpdir) / "asset_audit_report.csv"
            log_csv = Path(tmpdir) / "cleanup_log.csv"
            self._write_sample_audit_csv(
                audit_csv,
                [
                    {
                        "id": "img-in-use",
                        "media_type": "IMAGE",
                        "bucket": aal.BUCKET_IN_USE,
                        "state": "APPROVED",
                        "fileName": "live.png",
                    },
                    {
                        "id": "img-del-1",
                        "media_type": "IMAGE",
                        "bucket": aal.BUCKET_UNUSED_DELETABLE_CANDIDATE,
                        "state": "FAILED",
                        "fileName": "bad.png",
                    },
                    {
                        "id": "vid-del-1",
                        "media_type": "VIDEO",
                        "bucket": aal.BUCKET_UNUSED_DELETABLE_CANDIDATE,
                        "state": "PREPARE_FOR_SUBMISSION",
                        "fileName": "dup.mp4",
                    },
                ],
            )
            stdout_buf = io.StringIO()
            with (
                patch.object(cal, "create_client", return_value=fake_ro_client),
                redirect_stdout(stdout_buf),
            ):
                rc = cal.main(["--audit-csv", str(audit_csv), "--log-csv", str(log_csv)])

            self.assertEqual(rc, 0)
            self.assertEqual(fake_ro_client.get_request_counts()["DELETE"], 0)
            self.assertEqual(fake_ro_client.get_request_counts()["GET"], 0)
            self.assertFalse(log_csv.exists())
            self.assertIn("Eligible candidates     : 2 (IMAGE=1, VIDEO=1)", stdout_buf.getvalue())

    def test_refuses_non_deletable_buckets_even_when_passed_via_only(self) -> None:
        audit_rows = [
            {"id": "img-in-use", "media_type": "IMAGE", "bucket": aal.BUCKET_IN_USE, "state": "APPROVED"},
            {"id": "img-unk", "media_type": "IMAGE", "bucket": aal.BUCKET_PROTECTED_UNKNOWN, "state": "FAILED"},
            {
                "id": "img-inactive",
                "media_type": "IMAGE",
                "bucket": aal.BUCKET_INACTIVE_PLACEMENTS_ONLY,
                "state": "APPROVED",
            },
            {
                "id": "img-reviewed",
                "media_type": "IMAGE",
                "bucket": aal.BUCKET_UNUSED_REVIEWED_CANDIDATE,
                "state": "APPROVED",
            },
            {
                "id": "img-del-1",
                "media_type": "IMAGE",
                "bucket": aal.BUCKET_UNUSED_DELETABLE_CANDIDATE,
                "state": "FAILED",
            },
        ]

        # Without --only: strictly filters to UNUSED_DELETABLE_CANDIDATE only.
        selected = cal.select_candidates(audit_rows)
        self.assertEqual([r["id"] for r in selected], ["img-del-1"])

        # With --only targeting ANY non-deletable bucket or unknown ID: must raise ValueError.
        for bad_id in ("img-in-use", "img-unk", "img-inactive", "img-reviewed", "nonexistent-id"):
            with self.subTest(bad_id=bad_id):
                with self.assertRaises(ValueError):
                    cal.select_candidates(audit_rows, only_ids=[bad_id])

    def test_live_pre_delete_safety_gate_aborts_on_live_placements_or_state_change(self) -> None:
        client = ASCClient(DummyTokenManager(), allow_mutations=True, max_retries=0)  # type: ignore[arg-type]

        def fake_session_request(method: str, url: str, **kwargs):
            # Never allow DELETE to be reached in this test!
            self.assertEqual(method, "GET", f"Safety gate failed to block {method} {url}")
            if url.endswith("/v1/appAssetLibraryImages/img-now-placed"):
                return make_mock_response(
                    200,
                    {"data": {"id": "img-now-placed", "attributes": {"state": "PREPARE_FOR_SUBMISSION"}}},
                )
            if url.endswith("/v1/appAssetLibraryImages/img-now-placed/placements"):
                return make_mock_response(200, {"data": [{"id": "plc-live"}], "links": {}})
            if url.endswith("/v1/appAssetLibraryImages/img-now-approved"):
                return make_mock_response(
                    200,
                    {"data": {"id": "img-now-approved", "attributes": {"state": "APPROVED"}}},
                )
            if url.endswith("/v1/appAssetLibraryVideos/vid-plc-err"):
                return make_mock_response(
                    200,
                    {"data": {"id": "vid-plc-err", "attributes": {"state": "PREPARE_FOR_SUBMISSION"}}},
                )
            if url.endswith("/v1/appAssetLibraryVideos/vid-plc-err/placements"):
                return make_mock_response(500, {"errors": [{"code": "SERVER_ERROR", "detail": "Boom"}]})
            raise AssertionError(f"Unexpected request: {method} {url}")

        mock_session = MagicMock()
        mock_session.request.side_effect = fake_session_request

        with tempfile.TemporaryDirectory() as tmpdir:
            audit_csv = Path(tmpdir) / "asset_audit_report.csv"
            log_csv = Path(tmpdir) / "cleanup_log.csv"
            candidates = [
                {
                    "id": "img-now-placed",
                    "media_type": "IMAGE",
                    "bucket": aal.BUCKET_UNUSED_DELETABLE_CANDIDATE,
                    "state": "PREPARE_FOR_SUBMISSION",
                    "fileName": "a.png",
                },
                {
                    "id": "img-now-approved",
                    "media_type": "IMAGE",
                    "bucket": aal.BUCKET_UNUSED_DELETABLE_CANDIDATE,
                    "state": "PREPARE_FOR_SUBMISSION",
                    "fileName": "b.png",
                },
                {
                    "id": "vid-plc-err",
                    "media_type": "VIDEO",
                    "bucket": aal.BUCKET_UNUSED_DELETABLE_CANDIDATE,
                    "state": "PREPARE_FOR_SUBMISSION",
                    "fileName": "c.mp4",
                },
            ]
            stdout_buf = io.StringIO()
            with (
                patch.object(client, "_session", return_value=mock_session),
                redirect_stdout(stdout_buf),
            ):
                rc, stats = cal.run_cleanup(
                    client,
                    candidates=candidates,
                    audit_csv=audit_csv,
                    log_csv=log_csv,
                    apply=True,
                    delay=0.0,
                )

            self.assertEqual(rc, 0)
            self.assertEqual(stats["SKIPPED_SAFETY_GUARD"], 3)
            self.assertEqual(stats["DELETED"], 0)
            self.assertEqual(client.get_request_counts()["DELETE"], 0)

            with log_csv.open("r", encoding="utf-8", newline="") as f:
                reader = csv.DictReader(f)
                self.assertEqual(reader.fieldnames, cal.CLEANUP_LOG_HEADERS)
                logged = {r["id"]: r for r in reader}

            self.assertEqual(logged["img-now-placed"]["result"], "SKIPPED_SAFETY_GUARD")
            self.assertEqual(logged["img-now-placed"]["live_placement_count"], "1")
            self.assertEqual(logged["img-now-approved"]["result"], "SKIPPED_SAFETY_GUARD")
            self.assertEqual(logged["img-now-approved"]["live_state"], "APPROVED")
            self.assertEqual(logged["vid-plc-err"]["result"], "SKIPPED_SAFETY_GUARD")

    def test_delete_response_handling_204_404_409_and_idempotent_resume(self) -> None:
        client = ASCClient(DummyTokenManager(), allow_mutations=True, max_retries=0)  # type: ignore[arg-type]

        def fake_session_request(method: str, url: str, **kwargs):
            if method == "GET":
                if url.endswith("/placements"):
                    return make_mock_response(200, {"data": [], "links": {}})
                if url.endswith("/v1/appAssetLibraryImages/img-204"):
                    return make_mock_response(200, {"data": {"id": "img-204", "attributes": {"state": "FAILED"}}})
                if url.endswith("/v1/appAssetLibraryVideos/vid-404"):
                    return make_mock_response(
                        200,
                        {"data": {"id": "vid-404", "attributes": {"state": "PREPARE_FOR_SUBMISSION"}}},
                    )
                if url.endswith("/v1/appAssetLibraryImages/img-409"):
                    return make_mock_response(
                        200,
                        {"data": {"id": "img-409", "attributes": {"state": "PREPARE_FOR_SUBMISSION"}}},
                    )
            elif method == "DELETE":
                if url.endswith("/v1/appAssetLibraryImages/img-204"):
                    return make_mock_response(204)
                if url.endswith("/v1/appAssetLibraryVideos/vid-404"):
                    return make_mock_response(404, {"errors": [{"code": "NOT_FOUND", "detail": "Already gone"}]})
                if url.endswith("/v1/appAssetLibraryImages/img-409"):
                    return make_mock_response(
                        409,
                        {"errors": [{"code": "STATE_ERROR.ASSET_HAS_PLACEMENTS", "detail": "Has placements"}]},
                    )
            raise AssertionError(f"Unexpected request: {method} {url}")

        mock_session = MagicMock()
        mock_session.request.side_effect = fake_session_request

        with tempfile.TemporaryDirectory() as tmpdir:
            audit_csv = Path(tmpdir) / "asset_audit_report.csv"
            log_csv = Path(tmpdir) / "cleanup_log.csv"
            candidates = [
                {
                    "id": "img-204",
                    "media_type": "IMAGE",
                    "bucket": aal.BUCKET_UNUSED_DELETABLE_CANDIDATE,
                    "state": "FAILED",
                    "fileName": "bad.png",
                },
                {
                    "id": "vid-404",
                    "media_type": "VIDEO",
                    "bucket": aal.BUCKET_UNUSED_DELETABLE_CANDIDATE,
                    "state": "PREPARE_FOR_SUBMISSION",
                    "fileName": "gone.mp4",
                },
                {
                    "id": "img-409",
                    "media_type": "IMAGE",
                    "bucket": aal.BUCKET_UNUSED_DELETABLE_CANDIDATE,
                    "state": "PREPARE_FOR_SUBMISSION",
                    "fileName": "conflict.png",
                },
            ]
            stdout_buf = io.StringIO()
            with (
                patch.object(client, "_session", return_value=mock_session),
                redirect_stdout(stdout_buf),
            ):
                rc1, stats1 = cal.run_cleanup(
                    client,
                    candidates=candidates,
                    audit_csv=audit_csv,
                    log_csv=log_csv,
                    apply=True,
                    delay=0.0,
                )

            self.assertEqual(rc1, 0)
            self.assertEqual(stats1["DELETED"], 1)
            self.assertEqual(stats1["ALREADY_DELETED_404"], 1)
            self.assertEqual(stats1["SKIPPED_CONFLICT"], 1)
            self.assertEqual(client.get_request_counts()["DELETE"], 3)

            # Second run: img-204 and vid-404 must be skipped idempotently; only img-409 is retried.
            client2 = ASCClient(DummyTokenManager(), allow_mutations=True, max_retries=0)  # type: ignore[arg-type]
            with (
                patch.object(client2, "_session", return_value=mock_session),
                redirect_stdout(io.StringIO()),
            ):
                rc2, stats2 = cal.run_cleanup(
                    client2,
                    candidates=candidates,
                    audit_csv=audit_csv,
                    log_csv=log_csv,
                    apply=True,
                    delay=0.0,
                )

            self.assertEqual(rc2, 0)
            self.assertEqual(stats2["SKIPPED_IDEMPOTENT"], 2)
            self.assertEqual(stats2["SKIPPED_CONFLICT"], 1)
            self.assertEqual(client2.get_request_counts()["DELETE"], 1)


class TestCleanupTerminalPreviouslySubmitted(unittest.TestCase):
    """409 STATE_ERROR.ASSET_PREVIOUSLY_SUBMITTED_FOR_REVIEW is terminal for cleanup."""

    def test_terminal_result_and_idempotent_skip(self) -> None:
        client = ASCClient(DummyTokenManager(), allow_mutations=True, max_retries=0)  # type: ignore[arg-type]

        def fake(method: str, url: str, **kwargs):
            if method == "GET":
                if url.endswith("/placements"):
                    return make_mock_response(200, {"data": [], "links": {}})
                return make_mock_response(
                    200, {"data": {"id": "img-sub", "attributes": {"state": "PREPARE_FOR_SUBMISSION"}}}
                )
            if method == "DELETE":
                return make_mock_response(
                    409,
                    {"errors": [{"code": "STATE_ERROR.ASSET_PREVIOUSLY_SUBMITTED_FOR_REVIEW", "detail": "No"}]},
                )
            raise AssertionError(method)

        session = MagicMock()
        session.request.side_effect = fake
        cand = [
            {
                "id": "img-sub",
                "media_type": "IMAGE",
                "bucket": aal.BUCKET_UNUSED_DELETABLE_CANDIDATE,
                "state": "PREPARE_FOR_SUBMISSION",
                "fileName": "x.png",
            }
        ]
        with tempfile.TemporaryDirectory() as tmp:
            log_csv = Path(tmp) / "cleanup_log.csv"
            with patch.object(client, "_session", return_value=session), redirect_stdout(io.StringIO()):
                _, s1 = cal.run_cleanup(
                    client, candidates=cand, audit_csv=Path(tmp) / "a.csv", log_csv=log_csv, apply=True, delay=0.0
                )
            self.assertEqual(s1["UNDELETABLE_PREVIOUSLY_SUBMITTED"], 1)
            self.assertEqual(s1["SKIPPED_CONFLICT"], 0)
            client2 = ASCClient(DummyTokenManager(), allow_mutations=True, max_retries=0)  # type: ignore[arg-type]
            with patch.object(client2, "_session", return_value=session), redirect_stdout(io.StringIO()):
                _, s2 = cal.run_cleanup(
                    client2, candidates=cand, audit_csv=Path(tmp) / "a.csv", log_csv=log_csv, apply=True, delay=0.0
                )
            self.assertEqual(s2["SKIPPED_IDEMPOTENT"], 1)
            self.assertEqual(client2.get_request_counts()["DELETE"], 0)

    def test_legacy_skipped_conflict_rows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_csv = Path(tmp) / "cleanup_log.csv"
            with log_csv.open("w", encoding="utf-8", newline="\n") as f:
                w = csv.DictWriter(f, fieldnames=cal.CLEANUP_LOG_HEADERS, lineterminator="\n")
                w.writeheader()
                for aid, detail in (
                    ("legacy-sub", "STATE_ERROR.ASSET_PREVIOUSLY_SUBMITTED_FOR_REVIEW: x"),
                    ("legacy-plc", "STATE_ERROR.ASSET_HAS_PLACEMENTS: y"),
                ):
                    row = {h: "" for h in cal.CLEANUP_LOG_HEADERS}
                    row.update({"id": aid, "result": "SKIPPED_CONFLICT", "detail": detail})
                    w.writerow(row)
            done = cal.load_completed_cleanup_ids(log_csv)
            self.assertIn("legacy-sub", done)
            self.assertNotIn("legacy-plc", done)


class TestArchiveAssetLibrary(unittest.TestCase):
    """Offline tests for archive_asset_library.py."""

    @staticmethod
    def _row(aid: str, media: str, **kw: str) -> dict[str, str]:
        base = {h: "" for h in aal.AUDIT_CSV_HEADERS}
        base.update({"id": aid, "media_type": media, "fileName": f"{aid}.bin", "state": "APPROVED"})
        base.update(kw)
        return base

    def _rows(self) -> list[dict[str, str]]:
        return [
            self._row("img-h1", "IMAGE", bucket=aal.BUCKET_IN_USE, live_status="HISTORICAL_ONLY_UNUSED", is_on_live_surface="false", placement_count="1"),
            self._row("img-h2", "IMAGE", bucket=aal.BUCKET_IN_USE, live_status="HISTORICAL_ONLY_UNUSED", is_on_live_surface="false", placement_count="1"),
            self._row("vid-h1", "VIDEO", bucket=aal.BUCKET_IN_USE, live_status="HISTORICAL_ONLY_UNUSED", is_on_live_surface="false", placement_count="1"),
            self._row("img-live", "IMAGE", bucket=aal.BUCKET_IN_USE, live_status="IN_USE_LIVE", is_on_live_surface="true", placement_count="3"),
            self._row("img-unp", "IMAGE", bucket=aal.BUCKET_UNUSED_DELETABLE_CANDIDATE, live_status="NOT_IN_USE", is_on_live_surface="false", placement_count="0", state="PREPARE_FOR_SUBMISSION"),
            self._row("img-gone", "IMAGE", bucket=aal.BUCKET_UNUSED_DELETABLE_CANDIDATE, live_status="NOT_IN_USE", is_on_live_surface="false", placement_count="0", state="PREPARE_FOR_SUBMISSION"),
        ]

    def test_select_targets_scopes_and_refusals(self) -> None:
        rows = self._rows()
        deleted = {"img-gone"}
        hist = arch.select_targets(rows, deleted_ids=deleted, scope="historical-only")
        self.assertEqual({r["id"] for r in hist}, {"img-h1", "img-h2", "vid-h1"})
        unp = arch.select_targets(rows, deleted_ids=deleted, scope="undeletable-unplaced")
        self.assertEqual({r["id"] for r in unp}, {"img-unp"})
        both = arch.select_targets(rows, deleted_ids=deleted, scope="all-unused")
        self.assertEqual({r["id"] for r in both}, {"img-h1", "img-h2", "vid-h1", "img-unp"})
        for bad in ("img-live", "img-gone", "nope"):
            with self.assertRaises(ValueError):
                arch.select_targets(rows, deleted_ids=deleted, scope="all-unused", only_ids=[bad])
        with self.assertRaises(ValueError):
            arch.select_targets(rows, deleted_ids=deleted, scope="historical-only", only_ids=["img-unp"])

    def test_dry_run_makes_no_api_calls(self) -> None:
        ro = ASCClient(DummyTokenManager(), allow_mutations=False)  # type: ignore[arg-type]
        with tempfile.TemporaryDirectory() as tmp:
            audit = Path(tmp) / "a.csv"
            with audit.open("w", encoding="utf-8", newline="\n") as f:
                w = csv.DictWriter(f, fieldnames=aal.AUDIT_CSV_HEADERS, lineterminator="\n")
                w.writeheader()
                w.writerows(self._rows())
            log_csv = Path(tmp) / "archive_log.csv"
            with (
                patch.object(arch, "create_client", return_value=ro),
                redirect_stdout(io.StringIO()),
            ):
                rc = arch.main(["--audit-csv", str(audit), "--cleanup-log", str(Path(tmp) / "none.csv"), "--log-csv", str(log_csv)])
            self.assertEqual(rc, 0)
            self.assertEqual(ro.get_request_counts()["GET"], 0)
            self.assertEqual(ro.get_request_counts()["PATCH"], 0)
            self.assertFalse(log_csv.exists())
            with self.assertRaises(RuntimeError):
                ro.patch("/v1/appAssetLibraryImages/x", {})

    def _targets(self, ids: list[str], scope: str = "historical-only") -> list[dict[str, str]]:
        by_id = {r["id"]: r for r in self._rows()}
        out = []
        for i in ids:
            r = dict(by_id[i])
            r["_scope"] = scope
            out.append(r)
        return out

    def test_fail_closed_when_reconciliation_incomplete(self) -> None:
        client = ASCClient(DummyTokenManager(), allow_mutations=True, max_retries=0)  # type: ignore[arg-type]
        session = MagicMock()
        session.request.side_effect = AssertionError("no request expected")
        with tempfile.TemporaryDirectory() as tmp:
            log_csv = Path(tmp) / "archive_log.csv"
            with (
                patch.object(arch, "build_live_reconciliation", return_value={"complete": False, "errors": ["boom"]}),
                patch.object(client, "_session", return_value=session),
                redirect_stdout(io.StringIO()),
            ):
                rc, _ = arch.run_archive(client, targets=self._targets(["img-h1"]), log_csv=log_csv, app_id="1234567890", apply=True, delay=0.0)
            self.assertEqual(rc, 1)
            self.assertEqual(client.get_request_counts()["PATCH"], 0)
            self.assertFalse(log_csv.exists())

    def test_apply_payloads_live_refusal_409_and_resume(self) -> None:
        client = ASCClient(DummyTokenManager(), allow_mutations=True, max_retries=0)  # type: ignore[arg-type]
        states = {"img-h2": "APPROVED", "vid-h1": "APPROVED", "img-h3": "APPROVED", "img-arch": "ARCHIVED", "img-rev": "IN_REVIEW"}

        def fake(method: str, url: str, **kwargs):
            aid = url.rstrip("/").split("/")[-1]
            if method == "GET":
                return make_mock_response(200, {"data": {"id": aid, "attributes": {"state": states[aid]}}})
            if method == "PATCH":
                if aid == "img-h3":
                    return make_mock_response(409, {"errors": [{"code": "STATE_ERROR.NOPE", "detail": "no"}]})
                return make_mock_response(200, {"data": {"id": aid, "attributes": {"state": "ARCHIVED"}}})
            raise AssertionError(method)

        session = MagicMock()
        session.request.side_effect = fake
        rows = {r["id"]: r for r in self._rows()}
        extra = {}
        for aid in ("img-h3", "img-arch", "img-rev"):
            extra[aid] = self._row(aid, "IMAGE", bucket=aal.BUCKET_IN_USE, live_status="HISTORICAL_ONLY_UNUSED", is_on_live_surface="false")
        rows.update(extra)
        targets = []
        for aid in ("img-h1", "img-h2", "vid-h1", "img-h3", "img-arch", "img-rev"):
            r = dict(rows[aid])
            r["_scope"] = "historical-only"
            targets.append(r)
        recon = {"complete": True, "asset_surfaces": {"img-h1": [["VERSION x", "en-US"]]}, "live_placement_ids_count": 1}
        with tempfile.TemporaryDirectory() as tmp:
            log_csv = Path(tmp) / "archive_log.csv"
            with (
                patch.object(arch, "build_live_reconciliation", return_value=recon),
                patch.object(client, "_session", return_value=session),
                redirect_stdout(io.StringIO()),
            ):
                rc, s1 = arch.run_archive(client, targets=targets, log_csv=log_csv, app_id="1234567890", apply=True, delay=0.0)
            self.assertEqual(rc, 0)
            self.assertEqual(s1["ARCHIVED"], 2)
            self.assertEqual(s1["UNARCHIVABLE_CONFLICT"], 1)
            self.assertEqual(s1["SKIPPED_SAFETY_GUARD"], 3)  # live-set asset, ARCHIVED, IN_REVIEW
            self.assertEqual(client.get_request_counts()["PATCH"], 3)
            patches = [c for c in session.request.call_args_list if c.kwargs.get("method") == "PATCH"]
            bodies = {c.kwargs["url"].rsplit("/", 1)[-1]: (c.kwargs["url"], c.kwargs["json"]) for c in patches}
            url_i, body_i = bodies["img-h2"]
            self.assertTrue(url_i.endswith("/v1/appAssetLibraryImages/img-h2"))
            self.assertEqual(body_i["data"]["type"], "appAssetLibraryImages")
            self.assertEqual(body_i["data"]["attributes"], {"archived": True})
            url_v, body_v = bodies["vid-h1"]
            self.assertTrue(url_v.endswith("/v1/appAssetLibraryVideos/vid-h1"))
            self.assertEqual(body_v["data"]["type"], "appAssetLibraryVideos")
            self.assertNotIn("img-h1", bodies)

            client2 = ASCClient(DummyTokenManager(), allow_mutations=True, max_retries=0)  # type: ignore[arg-type]
            with (
                patch.object(arch, "build_live_reconciliation", return_value=recon),
                patch.object(client2, "_session", return_value=session),
                redirect_stdout(io.StringIO()),
            ):
                _, s2 = arch.run_archive(client2, targets=targets, log_csv=log_csv, app_id="1234567890", apply=True, delay=0.0)
            self.assertEqual(s2["SKIPPED_IDEMPOTENT"], 3)  # 2 ARCHIVED + 1 UNARCHIVABLE_CONFLICT
            self.assertEqual(client2.get_request_counts()["PATCH"], 0)


if __name__ == "__main__":
    unittest.main()
