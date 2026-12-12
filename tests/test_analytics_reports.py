"""Offline unit tests for the asc-analytics-reports workspace skill.

All tests execute 100% offline with zero live App Store Connect API calls.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parent.parent
ANALYTICS_SCRIPTS_DIR = REPO_ROOT / ".agents" / "skills" / "asc-analytics-reports" / "scripts"
for p in (REPO_ROOT, ANALYTICS_SCRIPTS_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import download_sales_reports as dsr  # noqa: E402
import manage_analytics_reports as mar  # noqa: E402
from core.asc_client import ASCClient  # noqa: E402


class DummyTokenManager:
    """Offline token manager stub for unit tests."""

    def get_token(self) -> str:
        return "offline.dummy.token"

    def force_refresh(self) -> str:
        return "offline.dummy.token.refreshed"


def make_mock_response(
    status_code: int = 200,
    json_data: dict | None = None,
    content: bytes = b"",
    text: str = "",
) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.headers = {}
    resp.content = content
    resp.text = text
    resp.json.return_value = json_data if json_data is not None else {}
    return resp


class TestReadOnlyLocksAndPresignedSecurity(unittest.TestCase):
    """Verify read-only locks, pre-signed Authorization stripping, gzip-bomb and path-traversal guards."""

    def test_read_only_functions_refuse_mutating_client(self) -> None:
        mut_client = ASCClient(DummyTokenManager(), allow_mutations=True)
        with self.assertRaises(RuntimeError):
            mar.list_analytics_requests(mut_client, app_id="1234567890")
        with self.assertRaises(RuntimeError):
            mar.create_analytics_request(mut_client, app_id="1234567890", access_type="ONGOING", apply=False)
        with tempfile.TemporaryDirectory() as tmpdir:
            with self.assertRaises(RuntimeError):
                mar.download_analytics_reports(mut_client, app_id="1234567890", output_dir=Path(tmpdir))
            with self.assertRaises(RuntimeError):
                dsr.download_sales_reports(
                    mut_client,
                    vendor_number="00000000",
                    dates=["2026-03-01"],
                    output_dir=Path(tmpdir),
                )

    def test_download_presigned_strips_authorization_header_and_enforces_https_and_size(self) -> None:
        client = ASCClient(DummyTokenManager(), allow_mutations=False)

        with self.assertRaises(ValueError):
            client.download_presigned("http://insecure.example.com/seg.gz")
        with self.assertRaises(ValueError):
            client.download_presigned("file:///etc/passwd")

        payload = b"hello-segment"
        with patch.object(
            client._session(),
            "request",
            return_value=make_mock_response(200, content=payload),
        ) as mock_req:
            out = client.download_presigned("https://cdn.example.com/segment.txt.gz", max_bytes=1024)

        self.assertEqual(out, payload)
        self.assertEqual(mock_req.call_count, 1)
        sent_headers = mock_req.call_args.kwargs["headers"]
        self.assertNotIn("Authorization", sent_headers)
        self.assertNotIn("authorization", {k.lower() for k in sent_headers})

        with patch.object(
            client._session(),
            "request",
            return_value=make_mock_response(200, content=b"x" * 200),
        ):
            with self.assertRaises(ValueError):
                client.download_presigned("https://cdn.example.com/big.gz", max_bytes=100)

    def test_safe_gzip_decompress_valid_and_gzip_bomb_blocked(self) -> None:
        sample_tsv = b"Date\tImpressions\n2026-03-01\t120\n"
        gz_valid = gzip.compress(sample_tsv)
        self.assertEqual(mar.safe_gzip_decompress(gz_valid, max_bytes=1024), sample_tsv)

        # High-compression payload expanding well beyond cap triggers ValueError cleanly.
        bomb_gz = gzip.compress(b"A" * 200_000)
        with self.assertRaises(ValueError):
            mar.safe_gzip_decompress(bomb_gz, max_bytes=1024)

    def test_path_sanitization_blocks_traversal(self) -> None:
        self.assertEqual(mar.sanitize_path_component("../../etc/passwd"), "etc_passwd")
        self.assertEqual(mar.sanitize_path_component("..\\win\\system32\x00"), "win_system32")
        self.assertEqual(mar.sanitize_path_component("..."), "unknown")

        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            safe_path = mar.resolve_safe_output_path(base, "../../evil", "..\\sub", "seg-1.tsv")
            self.assertTrue(str(safe_path).startswith(str(base.resolve())))
            self.assertEqual(safe_path.name, "seg-1.tsv")


class TestAnalyticsReportsWorkflow(unittest.TestCase):
    """Verify create request dry-run/apply and end-to-end segment download with idempotent resume."""

    def test_create_analytics_request_dry_run_and_apply(self) -> None:
        ro_client = ASCClient(DummyTokenManager(), allow_mutations=False)
        with patch.object(ro_client._session(), "request") as mock_ro:
            buf = io.StringIO()
            with redirect_stdout(buf):
                code, info = mar.create_analytics_request(
                    ro_client, app_id="1234567890", access_type="ONGOING", apply=False
                )
        self.assertEqual(code, 0)
        self.assertEqual(info["status"], "DRY_RUN")
        mock_ro.assert_not_called()

        rw_client = ASCClient(DummyTokenManager(), allow_mutations=True)
        with patch.object(
            rw_client._session(),
            "request",
            return_value=make_mock_response(201, json_data={"data": {"id": "req-new-1"}}),
        ) as mock_rw:
            buf = io.StringIO()
            with redirect_stdout(buf):
                code, info = mar.create_analytics_request(
                    rw_client, app_id="1234567890", access_type="ONGOING", apply=True
                )
        self.assertEqual(code, 0)
        self.assertEqual(info["id"], "req-new-1")
        self.assertEqual(mock_rw.call_args.kwargs["method"], "POST")
        self.assertEqual(
            mock_rw.call_args.kwargs["json"]["data"]["attributes"]["accessType"],
            "ONGOING",
        )

    def test_download_analytics_reports_and_idempotent_segment_skip(self) -> None:
        tsv_data = b"Date\tApp Name\tSessions\n2026-03-01\tDemo\t42\n"
        gz_data = gzip.compress(tsv_data)
        md5_hex = hashlib.md5(gz_data).hexdigest()

        def _route(*args, **kwargs):
            method = kwargs["method"]
            url = kwargs["url"]
            headers = kwargs.get("headers") or {}
            self.assertEqual(method, "GET")
            if url.endswith("/v1/apps/1234567890/analyticsReportRequests"):
                return make_mock_response(
                    200,
                    json_data={"data": [{"id": "req-1", "attributes": {"accessType": "ONGOING"}}]},
                )
            if url.endswith("/v1/analyticsReportRequests/req-1/reports"):
                return make_mock_response(
                    200,
                    json_data={
                        "data": [
                            {
                                "id": "rep-1",
                                "attributes": {
                                    "category": "APP_STORE_ENGAGEMENT",
                                    "name": "App Store Discovery",
                                },
                            },
                            {
                                "id": "rep-skip",
                                "attributes": {
                                    "category": "PERFORMANCE",
                                    "name": "Crashes",
                                },
                            },
                        ]
                    },
                )
            if url.endswith("/v1/analyticsReports/rep-1/instances"):
                return make_mock_response(
                    200,
                    json_data={
                        "data": [
                            {
                                "id": "inst-1",
                                "attributes": {
                                    "granularity": "DAILY",
                                    "processingDate": "2026-03-01",
                                },
                            },
                            {
                                "id": "inst-old",
                                "attributes": {
                                    "granularity": "DAILY",
                                    "processingDate": "2026-01-01",
                                },
                            },
                        ]
                    },
                )
            if url.endswith("/v1/analyticsReportInstances/inst-1/segments"):
                return make_mock_response(
                    200,
                    json_data={
                        "data": [
                            {
                                "id": "seg-1",
                                "attributes": {
                                    "url": "https://cdn.example.com/segments/seg-1.txt.gz",
                                    "checksum": md5_hex,
                                    "sizeInBytes": len(gz_data),
                                },
                            }
                        ]
                    },
                )
            if url == "https://cdn.example.com/segments/seg-1.txt.gz":
                # Verify pre-signed CDN request NEVER receives Authorization header!
                self.assertNotIn("Authorization", headers)
                return make_mock_response(200, content=gz_data)
            raise AssertionError(f"Unexpected GET URL: {url}")

        with tempfile.TemporaryDirectory() as tmpdir:
            out_dir = Path(tmpdir)
            client1 = ASCClient(DummyTokenManager(), allow_mutations=False)
            with patch.object(client1._session(), "request", side_effect=_route):
                buf1 = io.StringIO()
                with redirect_stdout(buf1):
                    code1, stats1 = mar.download_analytics_reports(
                        client1,
                        app_id="1234567890",
                        output_dir=out_dir,
                        categories={"APP_STORE_ENGAGEMENT"},
                        granularity="DAILY",
                        since="2026-02-01",
                    )

            self.assertEqual(code1, 0)
            self.assertEqual(stats1["DOWNLOADED"], 1)
            self.assertEqual(stats1["FAILED"], 0)
            self.assertEqual(client1.get_request_counts()["POST"], 0)

            tsv_files = list((out_dir / "segments").rglob("*.tsv"))
            self.assertEqual(len(tsv_files), 1)
            self.assertEqual(tsv_files[0].read_bytes(), tsv_data)

            # Second run skips seg-1 idempotently (0 pre-signed CDN calls).
            client2 = ASCClient(DummyTokenManager(), allow_mutations=False)
            with patch.object(client2._session(), "request", side_effect=_route) as mock_req2:
                buf2 = io.StringIO()
                with redirect_stdout(buf2):
                    code2, stats2 = mar.download_analytics_reports(
                        client2,
                        app_id="1234567890",
                        output_dir=out_dir,
                        categories={"APP_STORE_ENGAGEMENT"},
                        granularity="DAILY",
                        since="2026-02-01",
                    )
            self.assertEqual(code2, 0)
            self.assertEqual(stats2["DOWNLOADED"], 0)
            self.assertEqual(stats2["SKIPPED_IDEMPOTENT"], 1)
            cdn_calls = [
                c for c in mock_req2.call_args_list if c.kwargs["url"].startswith("https://cdn.example.com/")
            ]
            self.assertEqual(len(cdn_calls), 0)


class TestSalesReportsValidationAndDownload(unittest.TestCase):
    """Verify vendor number checks, date format validation, gzip download, 404 handling, and skip."""

    def test_vendor_number_and_date_validation(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            with tempfile.TemporaryDirectory() as tmpdir:
                with self.assertRaises(ValueError):
                    dsr.resolve_vendor_number(None, env_path=Path(tmpdir) / ".env")
        with self.assertRaises(ValueError):
            dsr.resolve_vendor_number("abc123")
        self.assertEqual(dsr.resolve_vendor_number("00001234"), "00001234")

        self.assertEqual(dsr.validate_report_date("2026-03-01", "DAILY"), "2026-03-01")
        self.assertEqual(dsr.validate_report_date("2026-03", "MONTHLY"), "2026-03")
        self.assertEqual(dsr.validate_report_date("2026", "YEARLY"), "2026")
        with self.assertRaises(ValueError):
            dsr.validate_report_date("2026-03", "DAILY")
        with self.assertRaises(ValueError):
            dsr.validate_report_date("2026-03-01", "MONTHLY")

        self.assertEqual(
            dsr.expand_date_range("2026-03-01", "2026-03-03", "DAILY"),
            ["2026-03-01", "2026-03-02", "2026-03-03"],
        )
        self.assertEqual(
            dsr.expand_date_range("2025-11", "2026-01", "MONTHLY"),
            ["2025-11", "2025-12", "2026-01"],
        )
        with self.assertRaises(ValueError):
            dsr.expand_date_range("2026-03-05", "2026-03-01", "DAILY")

    def test_download_sales_reports_gzip_404_and_idempotent_skip(self) -> None:
        tsv_sales = b"Provider\tUnits\nAPPLE\t15\n"
        gz_sales = gzip.compress(tsv_sales)

        def _route(*args, **kwargs):
            self.assertEqual(kwargs["method"], "GET")
            self.assertEqual(kwargs["headers"]["Accept"], "application/a-gzip")
            params = kwargs["params"]
            if params["filter[reportDate]"] == "2026-03-01":
                return make_mock_response(200, content=gz_sales)
            return make_mock_response(404, text="No data")

        with tempfile.TemporaryDirectory() as tmpdir:
            out_dir = Path(tmpdir)
            client1 = ASCClient(DummyTokenManager(), allow_mutations=False)
            with patch.object(client1._session(), "request", side_effect=_route):
                buf1 = io.StringIO()
                with redirect_stdout(buf1):
                    code1, stats1 = dsr.download_sales_reports(
                        client1,
                        vendor_number="00000000",
                        report_type="SALES",
                        frequency="DAILY",
                        dates=["2026-03-01", "2026-03-02"],
                        output_dir=out_dir,
                    )
            self.assertEqual(code1, 0)
            self.assertEqual(stats1["DOWNLOADED"], 1)
            self.assertEqual(stats1["NO_DATA_404"], 1)
            self.assertEqual(client1.get_request_counts()["POST"], 0)

            saved = out_dir / "sales" / "daily" / "SALES_SUMMARY_DAILY_2026-03-01.tsv"
            self.assertTrue(saved.is_file())
            self.assertEqual(saved.read_bytes(), tsv_sales)

            # Second run skips existing file without HTTP call.
            client2 = ASCClient(DummyTokenManager(), allow_mutations=False)
            with patch.object(client2._session(), "request", side_effect=_route) as mock_req2:
                buf2 = io.StringIO()
                with redirect_stdout(buf2):
                    code2, stats2 = dsr.download_sales_reports(
                        client2,
                        vendor_number="00000000",
                        report_type="SALES",
                        frequency="DAILY",
                        dates=["2026-03-01"],
                        output_dir=out_dir,
                    )
            self.assertEqual(code2, 0)
            self.assertEqual(stats2["SKIPPED_EXISTS"], 1)
            mock_req2.assert_not_called()


if __name__ == "__main__":
    unittest.main()
