"""Offline unit tests for the asc-aso-metadata workspace skill.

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
from pathlib import Path
from unittest.mock import MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parent.parent
ASO_SCRIPTS_DIR = REPO_ROOT / ".agents" / "skills" / "asc-aso-metadata" / "scripts"
for p in (REPO_ROOT, ASO_SCRIPTS_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import export_aso_metadata as exp  # noqa: E402
import update_aso_metadata as upd  # noqa: E402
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


def _sample_remote_fixtures(*, include_editable: bool = True) -> dict:
    """Return realistic mock App Store Connect payloads using generic placeholders."""
    app_infos = [
        {
            "type": "appInfos",
            "id": "info-live-1",
            "attributes": {
                "appStoreState": "READY_FOR_SALE",
                "createdDate": "2026-01-01T00:00:00Z",
            },
        }
    ]
    if include_editable:
        app_infos.append(
            {
                "type": "appInfos",
                "id": "info-edit-1",
                "attributes": {
                    "appStoreState": "PREPARE_FOR_SUBMISSION",
                    "createdDate": "2026-02-01T00:00:00Z",
                },
            }
        )

    versions = [
        {
            "type": "appStoreVersions",
            "id": "ver-live-1",
            "attributes": {
                "platform": "IOS",
                "versionString": "1.0.0",
                "appStoreState": "READY_FOR_SALE",
                "createdDate": "2026-01-01T00:00:00Z",
            },
        }
    ]
    if include_editable:
        versions.append(
            {
                "type": "appStoreVersions",
                "id": "ver-edit-1",
                "attributes": {
                    "platform": "IOS",
                    "versionString": "1.1.0",
                    "appStoreState": "PREPARE_FOR_SUBMISSION",
                    "createdDate": "2026-02-01T00:00:00Z",
                },
            }
        )

    info_locs_live = [
        {
            "type": "appInfoLocalizations",
            "id": "ail-live-en",
            "attributes": {"locale": "en-US", "name": "Demo App", "subtitle": "Fast Helper"},
        },
        {
            "type": "appInfoLocalizations",
            "id": "ail-live-tr",
            "attributes": {"locale": "tr", "name": "Demo Uygulama", "subtitle": "Hizli Yardimci"},
        },
    ]
    info_locs_edit = [
        {
            "type": "appInfoLocalizations",
            "id": "ail-edit-en",
            "attributes": {"locale": "en-US", "name": "Demo App", "subtitle": "Fast Helper"},
        },
        {
            "type": "appInfoLocalizations",
            "id": "ail-edit-tr",
            "attributes": {"locale": "tr", "name": "Demo Uygulama", "subtitle": "Hizli Yardimci"},
        },
    ]

    ver_locs_live = [
        {
            "type": "appStoreVersionLocalizations",
            "id": "avl-live-en",
            "attributes": {
                "locale": "en-US",
                "keywords": "notes,tasks,planner",
                "promotionalText": "Old promo EN",
                "description": "Original EN description",
                "whatsNew": "Initial release",
                "supportUrl": "https://example.com/support",
                "marketingUrl": "https://example.com",
            },
        },
        {
            "type": "appStoreVersionLocalizations",
            "id": "avl-live-tr",
            "attributes": {
                "locale": "tr",
                "keywords": "not,gorev,plan",
                "promotionalText": "Old promo TR",
                "description": "Original TR description",
                "whatsNew": "Ilk surum",
                "supportUrl": "https://example.com/tr/support",
                "marketingUrl": "https://example.com/tr",
            },
        },
    ]
    ver_locs_edit = [
        {
            "type": "appStoreVersionLocalizations",
            "id": "avl-edit-en",
            "attributes": {
                "locale": "en-US",
                "keywords": "notes,tasks,planner",
                "promotionalText": "Old promo EN",
                "description": "Original EN description",
                "whatsNew": "Draft notes",
                "supportUrl": "https://example.com/support",
                "marketingUrl": "https://example.com",
            },
        },
        {
            "type": "appStoreVersionLocalizations",
            "id": "avl-edit-tr",
            "attributes": {
                "locale": "tr",
                "keywords": "not,gorev,plan",
                "promotionalText": "Old promo TR",
                "description": "Original TR description",
                "whatsNew": "Taslak notlar",
                "supportUrl": "https://example.com/tr/support",
                "marketingUrl": "https://example.com/tr",
            },
        },
    ]

    return {
        "app_infos": app_infos,
        "versions": versions,
        "info_locs_live": info_locs_live,
        "info_locs_edit": info_locs_edit,
        "ver_locs_live": ver_locs_live,
        "ver_locs_edit": ver_locs_edit,
    }


def _make_router(fixtures: dict, patch_status: int = 200):
    def _route(*args, **kwargs):
        method = kwargs["method"]
        url = kwargs["url"]
        if method == "GET":
            if url.endswith("/v1/apps/1234567890/appInfos"):
                return make_mock_response(200, {"data": fixtures["app_infos"]})
            if url.endswith("/v1/appInfos/info-live-1/appInfoLocalizations"):
                return make_mock_response(200, {"data": fixtures["info_locs_live"]})
            if url.endswith("/v1/appInfos/info-edit-1/appInfoLocalizations"):
                return make_mock_response(200, {"data": fixtures["info_locs_edit"]})
            if url.endswith("/v1/apps/1234567890/appStoreVersions"):
                return make_mock_response(200, {"data": fixtures["versions"]})
            if url.endswith("/v1/appStoreVersions/ver-live-1/appStoreVersionLocalizations"):
                return make_mock_response(200, {"data": fixtures["ver_locs_live"]})
            if url.endswith("/v1/appStoreVersions/ver-edit-1/appStoreVersionLocalizations"):
                return make_mock_response(200, {"data": fixtures["ver_locs_edit"]})
            raise AssertionError(f"Unexpected GET URL: {url}")
        if method == "PATCH":
            return make_mock_response(patch_status, {"data": {"id": url.rsplit("/", 1)[-1]}})
        raise AssertionError(f"Unexpected HTTP method: {method} {url}")

    return _route


class TestReadOnlyDefaultLocks(unittest.TestCase):
    """Verify read-only safety locks on export and dry-run update."""

    def test_export_refuses_mutating_client(self) -> None:
        client = ASCClient(DummyTokenManager(), allow_mutations=True)
        with tempfile.TemporaryDirectory() as tmpdir:
            with self.assertRaises(RuntimeError):
                exp.export_aso_metadata(client, app_id="1234567890", output_dir=Path(tmpdir))

    def test_dry_run_refuses_mutating_client(self) -> None:
        client = ASCClient(DummyTokenManager(), allow_mutations=True)
        with tempfile.TemporaryDirectory() as tmpdir:
            with self.assertRaises(RuntimeError):
                upd.run_update(
                    client,
                    rows=[{"locale": "en-US", "promotional_text": "Hello"}],
                    app_id="1234567890",
                    mode="promo-only",
                    log_csv=Path(tmpdir) / "log.csv",
                    apply=False,
                )

    def test_dry_run_sends_zero_patches(self) -> None:
        fixtures = _sample_remote_fixtures(include_editable=True)
        client = ASCClient(DummyTokenManager(), allow_mutations=False)
        rows = [{"locale": "en-US", "promotional_text": "New promo EN"}]
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.object(client._session(), "request", side_effect=_make_router(fixtures)) as mock_req:
                buf = io.StringIO()
                with redirect_stdout(buf):
                    code, stats = upd.run_update(
                        client,
                        rows=rows,
                        app_id="1234567890",
                        mode="promo-only",
                        log_csv=Path(tmpdir) / "log.csv",
                        apply=False,
                    )
        self.assertEqual(code, 0)
        self.assertEqual(stats["WOULD_UPDATE"], 1)
        self.assertEqual(client.get_request_counts()["PATCH"], 0)
        self.assertTrue(all(c.kwargs["method"] == "GET" for c in mock_req.call_args_list))


class TestMetadataValidationAndLint(unittest.TestCase):
    """Verify exact Apple character limit boundaries and keyword hygiene warnings."""

    def test_exact_limit_boundaries_pass(self) -> None:
        row = {
            "locale": "en-US",
            "name": "A" * 30,
            "subtitle": "B" * 30,
            "keywords": "k" * 100,
            "promotional_text": "P" * 170,
            "description": "D" * 4000,
            "whats_new": "W" * 4000,
            "support_url": "https://example.com/support",
            "marketing_url": "http://example.com",
        }
        errors, warnings = upd.validate_metadata_row(row)
        self.assertEqual(errors, [])
        self.assertEqual(warnings, [])

    def test_over_limit_boundaries_and_invalid_urls_fail(self) -> None:
        row = {
            "locale": "",
            "name": "A" * 31,
            "subtitle": "B" * 31,
            "keywords": "k" * 101,
            "promotional_text": "P" * 171,
            "description": "D" * 4001,
            "whats_new": "W" * 4001,
            "support_url": "example.com/no-scheme",
            "marketing_url": "ftp://example.com",
        }
        errors, _ = upd.validate_metadata_row(row)
        self.assertEqual(len(errors), 9)

    def test_keyword_hygiene_warnings_detected(self) -> None:
        row = {
            "locale": "en-US",
            "name": "Focus Timer",
            "subtitle": "Daily Habit Tracker",
            "keywords": "focus, habit, study, study",
        }
        errors, warnings = upd.validate_metadata_row(row)
        self.assertEqual(errors, [])
        joined = "\n".join(warnings)
        self.assertIn("spaces around commas", joined)
        self.assertIn("focus", joined)
        self.assertIn("habit", joined)
        self.assertIn("repeated word(s): study", joined)

    def test_hard_validation_error_aborts_before_any_http_call(self) -> None:
        client = ASCClient(DummyTokenManager(), allow_mutations=True)
        bad_rows = [{"locale": "en-US", "promotional_text": "X" * 171}]
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.object(client._session(), "request") as mock_req:
                buf = io.StringIO()
                with redirect_stdout(buf):
                    code, stats = upd.run_update(
                        client,
                        rows=bad_rows,
                        app_id="1234567890",
                        mode="promo-only",
                        log_csv=Path(tmpdir) / "log.csv",
                        apply=True,
                    )
        self.assertEqual(code, 1)
        self.assertEqual(stats["VALIDATION_ERRORS"], 1)
        mock_req.assert_not_called()
        self.assertEqual(client.get_request_counts()["GET"], 0)
        self.assertEqual(client.get_request_counts()["PATCH"], 0)


class TestModesLockingDiffAndIdempotency(unittest.TestCase):
    """Verify promo-only, locked-version refusal, field-level diff, blank-cell safety, and resume."""

    def test_promo_only_sends_only_promotional_text_on_live_version(self) -> None:
        fixtures = _sample_remote_fixtures(include_editable=False)
        client = ASCClient(DummyTokenManager(), allow_mutations=True)
        rows = [
            {
                "locale": "en-US",
                "name": "Changed Name Ignored",
                "subtitle": "Changed Sub Ignored",
                "keywords": "changed,ignored",
                "promotional_text": "Fresh live promo!",
                "description": "Changed desc ignored",
            }
        ]
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.object(client._session(), "request", side_effect=_make_router(fixtures)) as mock_req:
                buf = io.StringIO()
                with redirect_stdout(buf):
                    code, stats = upd.run_update(
                        client,
                        rows=rows,
                        app_id="1234567890",
                        mode="promo-only",
                        log_csv=Path(tmpdir) / "log.csv",
                        apply=True,
                        delay=0.0,
                    )
        self.assertEqual(code, 0)
        self.assertEqual(stats["UPDATED"], 1)
        patch_calls = [c for c in mock_req.call_args_list if c.kwargs["method"] == "PATCH"]
        self.assertEqual(len(patch_calls), 1)
        self.assertTrue(patch_calls[0].kwargs["url"].endswith("/v1/appStoreVersionLocalizations/avl-live-en"))
        self.assertEqual(
            patch_calls[0].kwargs["json"],
            {
                "data": {
                    "type": "appStoreVersionLocalizations",
                    "id": "avl-live-en",
                    "attributes": {"promotionalText": "Fresh live promo!"},
                }
            },
        )

    def test_locked_version_refuses_non_promo_fields_in_draft_and_all_modes(self) -> None:
        fixtures = _sample_remote_fixtures(include_editable=False)
        rows = [
            {
                "locale": "en-US",
                "name": "New Name",
                "keywords": "new,kw",
                "promotional_text": "Live Promo OK",
            }
        ]

        # 1) draft-version mode: zero PATCHes allowed when only READY_FOR_SALE exists.
        client_draft = ASCClient(DummyTokenManager(), allow_mutations=True)
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.object(client_draft._session(), "request", side_effect=_make_router(fixtures)) as mock_req:
                buf = io.StringIO()
                with redirect_stdout(buf):
                    code, stats = upd.run_update(
                        client_draft,
                        rows=rows,
                        app_id="1234567890",
                        mode="draft-version",
                        log_csv=Path(tmpdir) / "log.csv",
                        apply=True,
                        delay=0.0,
                    )
        self.assertEqual(code, 0)
        self.assertEqual(stats["UPDATED"], 0)
        self.assertEqual(stats["SKIPPED_LOCKED_VERSION"], 2)
        self.assertEqual(client_draft.get_request_counts()["PATCH"], 0)
        self.assertFalse(any(c.kwargs["method"] == "PATCH" for c in mock_req.call_args_list))

        # 2) all mode: patches ONLY promotionalText on READY_FOR_SALE, refuses name & keywords.
        client_all = ASCClient(DummyTokenManager(), allow_mutations=True)
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.object(client_all._session(), "request", side_effect=_make_router(fixtures)) as mock_req:
                buf = io.StringIO()
                with redirect_stdout(buf):
                    code, stats = upd.run_update(
                        client_all,
                        rows=rows,
                        app_id="1234567890",
                        mode="all",
                        log_csv=Path(tmpdir) / "log.csv",
                        apply=True,
                        delay=0.0,
                    )
        self.assertEqual(code, 0)
        self.assertEqual(stats["UPDATED"], 1)
        self.assertEqual(stats["SKIPPED_LOCKED_VERSION"], 2)
        patch_calls = [c for c in mock_req.call_args_list if c.kwargs["method"] == "PATCH"]
        self.assertEqual(len(patch_calls), 1)
        self.assertEqual(
            patch_calls[0].kwargs["json"]["data"]["attributes"],
            {"promotionalText": "Live Promo OK"},
        )

    def test_field_level_diff_and_blank_cell_protection(self) -> None:
        remote = {
            "keywords": "alpha,beta",
            "promotionalText": "Keep me",
            "description": "Line 1\nLine 2",
        }
        row = {
            "locale": "en-US",
            "keywords": "alpha,gamma",
            "promotional_text": "",
            "description": "Line 1\r\nLine 2",
        }
        diff_safe = upd.compute_localization_diff(remote, row, upd.VERSION_LOC_CSV_TO_API, allow_clear=False)
        self.assertEqual(diff_safe, {"keywords": "alpha,gamma"})

        diff_clear = upd.compute_localization_diff(remote, row, upd.VERSION_LOC_CSV_TO_API, allow_clear=True)
        self.assertEqual(diff_clear, {"keywords": "alpha,gamma", "promotionalText": ""})

    def test_unchanged_skipped_only_filter_and_idempotent_resume(self) -> None:
        fixtures = _sample_remote_fixtures(include_editable=True)
        with tempfile.TemporaryDirectory() as tmpdir:
            csv_path = Path(tmpdir) / "meta.csv"
            log_path = Path(tmpdir) / "aso_update_log.csv"
            with csv_path.open("w", encoding="utf-8", newline="") as fh:
                writer = csv.DictWriter(fh, fieldnames=exp.CSV_HEADERS)
                writer.writeheader()
                # en-US unchanged on promotional_text
                writer.writerow({"locale": "en-US", "promotional_text": "Old promo EN"})
                # tr changed on promotional_text
                writer.writerow({"locale": "tr", "promotional_text": "Yeni promo TR"})

            # Test --only filtering via load_metadata_csv
            only_tr = upd.load_metadata_csv(csv_path, only_locales={"tr"})
            self.assertEqual([r["locale"] for r in only_tr], ["tr"])

            all_rows = upd.load_metadata_csv(csv_path)
            client1 = ASCClient(DummyTokenManager(), allow_mutations=True)
            with patch.object(client1._session(), "request", side_effect=_make_router(fixtures)):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    code1, stats1 = upd.run_update(
                        client1,
                        rows=all_rows,
                        app_id="1234567890",
                        mode="promo-only",
                        log_csv=log_path,
                        apply=True,
                        delay=0.0,
                    )
            self.assertEqual(code1, 0)
            self.assertEqual(stats1["UPDATED"], 1)
            self.assertEqual(stats1["SKIPPED_UNCHANGED"], 1)

            # Second run with same log skips tr idempotently -> 0 PATCH calls.
            client2 = ASCClient(DummyTokenManager(), allow_mutations=True)
            with patch.object(client2._session(), "request", side_effect=_make_router(fixtures)) as mock_req2:
                buf2 = io.StringIO()
                with redirect_stdout(buf2):
                    code2, stats2 = upd.run_update(
                        client2,
                        rows=all_rows,
                        app_id="1234567890",
                        mode="promo-only",
                        log_csv=log_path,
                        apply=True,
                        delay=0.0,
                    )
            self.assertEqual(code2, 0)
            self.assertEqual(stats2["UPDATED"], 0)
            self.assertEqual(stats2["SKIPPED_IDEMPOTENT"], 1)
            self.assertEqual(stats2["SKIPPED_UNCHANGED"], 1)
            self.assertEqual(client2.get_request_counts()["PATCH"], 0)
            self.assertFalse(any(c.kwargs["method"] == "PATCH" for c in mock_req2.call_args_list))


class TestExportAsoMetadataEndToEnd(unittest.TestCase):
    """Verify read-only export_aso_metadata writes backup JSON and CSV snapshot cleanly."""

    def test_export_writes_json_backup_and_csv_snapshot(self) -> None:
        fixtures = _sample_remote_fixtures(include_editable=True)
        client = ASCClient(DummyTokenManager(), allow_mutations=False)
        with tempfile.TemporaryDirectory() as tmpdir:
            out_dir = Path(tmpdir)
            with patch.object(client._session(), "request", side_effect=_make_router(fixtures)):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    res = exp.export_aso_metadata(client, app_id="1234567890", output_dir=out_dir)

            self.assertEqual(client.get_request_counts()["POST"], 0)
            self.assertEqual(client.get_request_counts()["PATCH"], 0)
            self.assertEqual(client.get_request_counts()["DELETE"], 0)
            self.assertTrue(res["backup_path"].is_file())
            self.assertTrue(res["csv_path"].is_file())

            backup = json.loads(res["backup_path"].read_text(encoding="utf-8"))
            self.assertEqual(backup["app_id"], "1234567890")
            self.assertEqual(backup["editable_version"]["id"], "ver-edit-1")

            with res["csv_path"].open("r", encoding="utf-8", newline="") as fh:
                csv_rows = list(csv.DictReader(fh))
            self.assertEqual([r["locale"] for r in csv_rows], ["en-US", "tr"])
            self.assertEqual(csv_rows[0]["name"], "Demo App")
            self.assertEqual(csv_rows[0]["whats_new"], "Draft notes")


if __name__ == "__main__":
    unittest.main()
