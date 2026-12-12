"""Offline unit tests for the asc-offers-and-retention workspace skill.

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
OFFERS_SCRIPTS_DIR = REPO_ROOT / ".agents" / "skills" / "asc-offers-and-retention" / "scripts"
for p in (REPO_ROOT, OFFERS_SCRIPTS_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import audit_offers_and_retention as aor  # noqa: E402
import manage_winback_offers as mwo  # noqa: E402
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


def _valid_create_entry() -> dict:
    return {
        "action": "create",
        "reference_name": "winback_annual_q1",
        "subscription_id": "sub-100",
        "offer_reference_id": "wb_annual_q1_2026",
        "offer_mode": "PAY_UP_FRONT",
        "duration": "ONE_YEAR",
        "period_count": 1,
        "priority": "HIGH",
        "promotion_intent": "USE_AUTO_GENERATED_ASSETS",
        "start_date": "2026-04-01",
        "end_date": "2026-06-30",
        "paid_sub_duration_months": 3,
        "time_since_last_subscribed_min_months": 1,
        "time_since_last_subscribed_max_months": 12,
        "wait_between_offers_months": 6,
        "territories": [{"territory": "USA", "price": "19.99"}],
    }


def _valid_update_entry() -> dict:
    return {
        "action": "update",
        "reference_name": "winback_extend_end_date",
        "offer_id": "wb-existing-1",
        "priority": "NORMAL",
        "end_date": "2026-09-30",
    }


class TestReadOnlyLocks(unittest.TestCase):
    """Verify default read-only locks on audit and win-back dry-run."""

    def test_audit_refuses_mutating_client(self) -> None:
        client = ASCClient(DummyTokenManager(), allow_mutations=True)
        with tempfile.TemporaryDirectory() as tmpdir:
            with self.assertRaises(RuntimeError):
                aor.audit_offers_and_retention(client, app_id="1234567890", output_dir=Path(tmpdir))

    def test_winback_dry_run_refuses_mutating_client_and_sends_zero_mutations(self) -> None:
        mut_client = ASCClient(DummyTokenManager(), allow_mutations=True)
        with tempfile.TemporaryDirectory() as tmpdir:
            with self.assertRaises(RuntimeError):
                mwo.run_winback_plan(
                    mut_client,
                    entries=[_valid_update_entry()],
                    log_csv=Path(tmpdir) / "winback_log.csv",
                    apply=False,
                )

        ro_client = ASCClient(DummyTokenManager(), allow_mutations=False)
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.object(
                ro_client._session(),
                "request",
                return_value=make_mock_response(
                    200,
                    {"data": [{"id": "pp-usa-1999", "attributes": {"customerPrice": "19.99"}}]},
                ),
            ) as mock_req:
                buf = io.StringIO()
                with redirect_stdout(buf):
                    code, stats = mwo.run_winback_plan(
                        ro_client,
                        entries=[_valid_create_entry(), _valid_update_entry()],
                        log_csv=Path(tmpdir) / "winback_log.csv",
                        apply=False,
                    )
        self.assertEqual(code, 0)
        self.assertEqual(stats["WOULD_CREATE"], 1)
        self.assertEqual(stats["WOULD_UPDATE"], 1)
        self.assertEqual(ro_client.get_request_counts()["POST"], 0)
        self.assertEqual(ro_client.get_request_counts()["PATCH"], 0)
        self.assertTrue(all(c.kwargs["method"] == "GET" for c in mock_req.call_args_list))


class TestAuditOffersAndRetentionGracefulDegradation(unittest.TestCase):
    """Verify full read-only audit including graceful 403/404 degradation for API 4.6+ retentionMessages."""

    def _run_mock_audit(self, retention_status_code: int) -> dict:
        def _route(*args, **kwargs):
            self.assertEqual(kwargs["method"], "GET")
            url = kwargs["url"]
            if url.endswith("/v1/apps/1234567890/subscriptionGroups"):
                return make_mock_response(
                    200,
                    {"data": [{"id": "grp-1", "attributes": {"referenceName": "Pro Plans"}}]},
                )
            if url.endswith("/v1/subscriptionGroups/grp-1/subscriptions"):
                return make_mock_response(
                    200,
                    {
                        "data": [
                            {
                                "id": "sub-100",
                                "attributes": {
                                    "productId": "com.example.myapp.annual",
                                    "name": "Annual Pro",
                                    "state": "APPROVED",
                                },
                            }
                        ]
                    },
                )
            if url.endswith("/v1/subscriptions/sub-100/subscriptionLocalizations"):
                return make_mock_response(
                    200, {"data": [{"id": "sloc-1", "attributes": {"locale": "en-US"}}]}
                )
            if url.endswith("/v1/subscriptions/sub-100/introductoryOffers"):
                return make_mock_response(200, {"data": [{"id": "intro-1"}]})
            if url.endswith("/v1/subscriptions/sub-100/winBackOffers"):
                return make_mock_response(200, {"data": [{"id": "wb-1"}, {"id": "wb-2"}]})
            if url.endswith("/v1/subscriptions/sub-100/offerCodes"):
                return make_mock_response(200, {"data": [{"id": "code-1"}]})
            if url.endswith("/v1/apps/1234567890/retentionMessages"):
                if retention_status_code == 200:
                    return make_mock_response(
                        200,
                        {
                            "data": [
                                {
                                    "id": "ret-msg-1",
                                    "attributes": {"name": "Annual Save Offer", "state": "ACTIVE"},
                                }
                            ]
                        },
                    )
                return make_mock_response(
                    retention_status_code,
                    {"errors": [{"code": "FORBIDDEN", "detail": "Not enabled on this account"}]},
                )
            raise AssertionError(f"Unexpected GET URL: {url}")

        client = ASCClient(DummyTokenManager(), allow_mutations=False)
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.object(client._session(), "request", side_effect=_route):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    res = aor.audit_offers_and_retention(
                        client, app_id="1234567890", output_dir=Path(tmpdir)
                    )
            self.assertEqual(client.get_request_counts()["POST"], 0)
            self.assertEqual(client.get_request_counts()["PATCH"], 0)
            self.assertEqual(client.get_request_counts()["DELETE"], 0)
            self.assertTrue(res["backup_path"].is_file())
            self.assertTrue(res["csv_path"].is_file())
            self.assertTrue(res["md_path"].is_file())
            backup = json.loads(res["backup_path"].read_text(encoding="utf-8"))
            md_text = res["md_path"].read_text(encoding="utf-8")
            return {"res": res, "backup": backup, "md": md_text}

    def test_audit_degrades_gracefully_on_403_retention_messages(self) -> None:
        out = self._run_mock_audit(403)
        self.assertEqual(out["res"]["retention_messaging_status"], "UNAVAILABLE_HTTP_403")
        self.assertEqual(out["res"]["retention_messages"], [])
        self.assertEqual(out["res"]["summary_rows"][0]["winback_offers_count"], 2)
        self.assertIn("UNAVAILABLE_HTTP_403", out["md"])

    def test_audit_captures_retention_messages_when_available(self) -> None:
        out = self._run_mock_audit(200)
        self.assertEqual(out["res"]["retention_messaging_status"], "AVAILABLE")
        self.assertEqual(len(out["res"]["retention_messages"]), 1)
        self.assertIn("Annual Save Offer", out["md"])


class TestWinBackValidationApplyAndIdempotency(unittest.TestCase):
    """Verify offline eligibility/immutability validation, POST/PATCH payloads, --only, and resume."""

    def test_validate_winback_entry_rules_and_immutability(self) -> None:
        self.assertEqual(mwo.validate_winback_entry(_valid_create_entry()), [])
        self.assertEqual(mwo.validate_winback_entry(_valid_update_entry()), [])

        # Invalid enums, inverted date range, inverted min/max eligibility, missing territories
        bad_create = _valid_create_entry()
        bad_create["offer_mode"] = "BOGUS"
        bad_create["duration"] = "FOREVER"
        bad_create["priority"] = "URGENT"
        bad_create["start_date"] = "2026-07-01"
        bad_create["end_date"] = "2026-06-01"
        bad_create["time_since_last_subscribed_min_months"] = 12
        bad_create["time_since_last_subscribed_max_months"] = 3
        bad_create["territories"] = []
        errs = mwo.validate_winback_entry(bad_create)
        self.assertGreaterEqual(len(errs), 6)

        # Immutable fields strictly refused on update
        bad_update = _valid_update_entry()
        bad_update["territories"] = [{"territory": "USA", "price": "9.99"}]
        bad_update["offer_mode"] = "FREE_TRIAL"
        bad_update["duration"] = "ONE_MONTH"
        upd_errs = mwo.validate_winback_entry(bad_update)
        joined = "\n".join(upd_errs)
        self.assertIn("territories", joined)
        self.assertIn("offer_mode", joined)
        self.assertIn("duration", joined)

    def test_validation_error_aborts_before_any_http_call(self) -> None:
        client = ASCClient(DummyTokenManager(), allow_mutations=True)
        bad_update = _valid_update_entry()
        bad_update["territories"] = [{"territory": "USA", "price": "9.99"}]
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.object(client._session(), "request") as mock_req:
                buf = io.StringIO()
                with redirect_stdout(buf):
                    code, stats = mwo.run_winback_plan(
                        client,
                        entries=[bad_update],
                        log_csv=Path(tmpdir) / "winback_log.csv",
                        apply=True,
                    )
        self.assertEqual(code, 1)
        self.assertGreaterEqual(stats["VALIDATION_ERRORS"], 1)
        mock_req.assert_not_called()

    def test_apply_create_update_pilot_filter_and_idempotent_resume(self) -> None:
        def _route(*args, **kwargs):
            method = kwargs["method"]
            url = kwargs["url"]
            if method == "GET" and url.endswith("/v1/subscriptions/sub-100/pricePoints"):
                return make_mock_response(
                    200,
                    {"data": [{"id": "pp-usa-1999", "attributes": {"customerPrice": "19.99"}}]},
                )
            if method == "POST" and url.endswith("/v1/winBackOffers"):
                return make_mock_response(201, {"data": {"id": "wb-created-1"}})
            if method == "PATCH" and url.endswith("/v1/winBackOffers/wb-existing-1"):
                return make_mock_response(200, {"data": {"id": "wb-existing-1"}})
            raise AssertionError(f"Unexpected call: {method} {url}")

        with tempfile.TemporaryDirectory() as tmpdir:
            plan_json = Path(tmpdir) / "winback_plan.json"
            plan_csv = Path(tmpdir) / "winback_plan.csv"
            log_csv = Path(tmpdir) / "winback_log.csv"

            plan_json.write_text(
                json.dumps({"offers": [_valid_create_entry(), _valid_update_entry()]}),
                encoding="utf-8",
            )

            # Verify --only pilot loading
            pilot_entries = mwo.load_winback_plan(plan_json, only={"winback_annual_q1"})
            self.assertEqual([e["reference_name"] for e in pilot_entries], ["winback_annual_q1"])

            # Verify CSV plan loading with territories syntax
            with plan_csv.open("w", encoding="utf-8", newline="") as fh:
                writer = csv.DictWriter(
                    fh,
                    fieldnames=[
                        "action",
                        "reference_name",
                        "subscription_id",
                        "offer_reference_id",
                        "offer_mode",
                        "duration",
                        "period_count",
                        "priority",
                        "start_date",
                        "paid_sub_duration_months",
                        "time_since_last_subscribed_min_months",
                        "time_since_last_subscribed_max_months",
                        "territories",
                    ],
                )
                writer.writeheader()
                writer.writerow(
                    {
                        "action": "create",
                        "reference_name": "csv_wb_1",
                        "subscription_id": "sub-100",
                        "offer_reference_id": "csv_wb_id_1",
                        "offer_mode": "PAY_UP_FRONT",
                        "duration": "ONE_YEAR",
                        "period_count": "1",
                        "priority": "NORMAL",
                        "start_date": "2026-05-01",
                        "paid_sub_duration_months": "2",
                        "time_since_last_subscribed_min_months": "1",
                        "time_since_last_subscribed_max_months": "6",
                        "territories": "USA:19.99;TUR:499.99",
                    }
                )
            csv_entries = mwo.load_winback_plan(plan_csv)
            self.assertEqual(len(csv_entries[0]["territories"]), 2)
            self.assertEqual(mwo.validate_winback_entry(csv_entries[0]), [])

            # Run full apply on JSON plan (1 POST + 1 PATCH)
            all_entries = mwo.load_winback_plan(plan_json)
            client1 = ASCClient(DummyTokenManager(), allow_mutations=True)
            with patch.object(client1._session(), "request", side_effect=_route) as mock_req1:
                buf1 = io.StringIO()
                with redirect_stdout(buf1):
                    code1, stats1 = mwo.run_winback_plan(
                        client1, entries=all_entries, log_csv=log_csv, apply=True, delay=0.0
                    )
            self.assertEqual(code1, 0)
            self.assertEqual(stats1["CREATED"], 1)
            self.assertEqual(stats1["UPDATED"], 1)

            post_calls = [c for c in mock_req1.call_args_list if c.kwargs["method"] == "POST"]
            patch_calls = [c for c in mock_req1.call_args_list if c.kwargs["method"] == "PATCH"]
            self.assertEqual(len(post_calls), 1)
            self.assertEqual(len(patch_calls), 1)
            self.assertEqual(
                post_calls[0].kwargs["json"]["included"][0]["relationships"]["subscriptionPricePoint"]["data"]["id"],
                "pp-usa-1999",
            )
            self.assertEqual(
                patch_calls[0].kwargs["json"]["data"]["attributes"],
                {"priority": "NORMAL", "endDate": "2026-09-30"},
            )

            # Second run skips both entries idempotently (0 HTTP calls).
            client2 = ASCClient(DummyTokenManager(), allow_mutations=True)
            with patch.object(client2._session(), "request", side_effect=_route) as mock_req2:
                buf2 = io.StringIO()
                with redirect_stdout(buf2):
                    code2, stats2 = mwo.run_winback_plan(
                        client2, entries=all_entries, log_csv=log_csv, apply=True, delay=0.0
                    )
            self.assertEqual(code2, 0)
            self.assertEqual(stats2["SKIPPED_IDEMPOTENT"], 2)
            self.assertEqual(stats2["CREATED"], 0)
            self.assertEqual(stats2["UPDATED"], 0)
            mock_req2.assert_not_called()


if __name__ == "__main__":
    unittest.main()
