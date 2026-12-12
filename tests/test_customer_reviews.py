"""Offline unit tests for the asc-customer-reviews workspace skill.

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
REVIEWS_SCRIPTS_DIR = REPO_ROOT / ".agents" / "skills" / "asc-customer-reviews" / "scripts"
for p in (REPO_ROOT, REVIEWS_SCRIPTS_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import fetch_reviews as fr  # noqa: E402
import respond_reviews as rr  # noqa: E402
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


def _sample_reviews_and_included():
    raw_reviews = [
        {
            "type": "customerReviews",
            "id": "rev-1",
            "attributes": {
                "rating": 2,
                "title": "Crash on launch",
                "body": "App crashes after update.",
                "reviewerNickname": "user_one",
                "createdDate": "2026-03-15T10:00:00Z",
                "territory": "USA",
            },
            "relationships": {"response": {"data": None}},
        },
        {
            "type": "customerReviews",
            "id": "rev-2",
            "attributes": {
                "rating": 5,
                "title": "Great app",
                "body": "Works smoothly!",
                "reviewerNickname": "user_two",
                "createdDate": "2026-03-10T12:00:00Z",
                "territory": "TUR",
            },
            "relationships": {
                "response": {"data": {"type": "customerReviewResponses", "id": "resp-2"}}
            },
        },
        {
            "type": "customerReviews",
            "id": "rev-3",
            "attributes": {
                "rating": 3,
                "title": "Needs dark mode",
                "body": "Please add dark mode.",
                "reviewerNickname": "user_three",
                "createdDate": "2026-01-20T08:30:00Z",
                "territory": "USA",
            },
            "relationships": {"response": {"data": None}},
        },
    ]
    included = [
        {
            "type": "customerReviewResponses",
            "id": "resp-2",
            "attributes": {
                "responseBody": "Thank you so much!",
                "lastModifiedDate": "2026-03-11T09:00:00Z",
                "state": "PUBLISHED",
            },
        }
    ]
    return raw_reviews, included


class TestReadOnlyDefaultLocks(unittest.TestCase):
    """Verify read-only default locks on fetch_reviews and respond_reviews dry-run."""

    def test_fetch_reviews_refuses_mutating_client(self) -> None:
        client = ASCClient(DummyTokenManager(), allow_mutations=True)
        with tempfile.TemporaryDirectory() as tmpdir:
            with self.assertRaises(RuntimeError):
                fr.fetch_reviews(client, app_id="1234567890", output_dir=Path(tmpdir))

    def test_respond_dry_run_refuses_mutating_client(self) -> None:
        client = ASCClient(DummyTokenManager(), allow_mutations=True)
        with tempfile.TemporaryDirectory() as tmpdir:
            with self.assertRaises(RuntimeError):
                rr.run_respond(
                    client,
                    drafts=[{"review_id": "rev-1", "response_body": "Thanks!"}],
                    log_csv=Path(tmpdir) / "responses_log.csv",
                    apply=False,
                )

    def test_respond_dry_run_executes_zero_mutations(self) -> None:
        client = ASCClient(DummyTokenManager(), allow_mutations=False)

        def _route(*args, **kwargs):
            self.assertEqual(kwargs["method"], "GET")
            if kwargs["url"].endswith("/v1/customerReviews/rev-1"):
                return make_mock_response(
                    200,
                    {"data": {"id": "rev-1", "relationships": {"response": {"data": None}}}, "included": []},
                )
            return make_mock_response(
                200,
                {
                    "data": {
                        "id": "rev-2",
                        "relationships": {"response": {"data": {"type": "customerReviewResponses", "id": "resp-2"}}},
                    },
                    "included": [
                        {"type": "customerReviewResponses", "id": "resp-2", "attributes": {"state": "PUBLISHED"}}
                    ],
                },
            )

        drafts = [
            {"review_id": "rev-1", "response_body": "We fixed this in v1.1!"},
            {"review_id": "rev-2", "response_body": "Duplicate reply attempt"},
        ]
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.object(client._session(), "request", side_effect=_route):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    code, stats = rr.run_respond(
                        client,
                        drafts=drafts,
                        log_csv=Path(tmpdir) / "responses_log.csv",
                        apply=False,
                        overwrite=False,
                    )
        self.assertEqual(code, 0)
        self.assertEqual(stats["WOULD_POST"], 1)
        self.assertEqual(stats["SKIPPED_EXISTING_RESPONSE"], 1)
        self.assertEqual(client.get_request_counts()["POST"], 0)
        self.assertEqual(client.get_request_counts()["DELETE"], 0)


class TestReviewFlatteningFilteringAndSummary(unittest.TestCase):
    """Verify flattening, filtering (unanswered, max-rating, territory, since), and summaries."""

    def test_flatten_and_filters(self) -> None:
        raw, inc = _sample_reviews_and_included()
        rows = fr.flatten_reviews(raw, inc)
        self.assertEqual(len(rows), 3)
        self.assertFalse(rows[0]["has_response"])
        self.assertTrue(rows[1]["has_response"])
        self.assertEqual(rows[1]["response_id"], "resp-2")
        self.assertEqual(rows[1]["response_state"], "PUBLISHED")
        self.assertEqual(rows[1]["response_body"], "Thank you so much!")

        unanswered = fr.filter_reviews(rows, unanswered_only=True)
        self.assertEqual([r["review_id"] for r in unanswered], ["rev-1", "rev-3"])

        low_rating = fr.filter_reviews(rows, max_rating=3)
        self.assertEqual([r["review_id"] for r in low_rating], ["rev-1", "rev-3"])

        tur_only = fr.filter_reviews(rows, territories={"tur"})
        self.assertEqual([r["review_id"] for r in tur_only], ["rev-2"])

        since_dt = fr.parse_since_utc("2026-03-01")
        recent_unanswered_usa = fr.filter_reviews(
            rows,
            unanswered_only=True,
            max_rating=3,
            territories={"USA"},
            since_dt=since_dt,
        )
        self.assertEqual([r["review_id"] for r in recent_unanswered_usa], ["rev-1"])

    def test_summarize_reviews(self) -> None:
        raw, inc = _sample_reviews_and_included()
        rows = fr.flatten_reviews(raw, inc)
        summary = fr.summarize_reviews(rows)
        self.assertEqual(summary["total"], 3)
        self.assertEqual(summary["answered"], 1)
        self.assertEqual(summary["unanswered"], 2)
        self.assertEqual(summary["average_rating"], 3.33)
        self.assertEqual(summary["rating_distribution"], {5: 1, 4: 0, 3: 1, 2: 1, 1: 0})
        self.assertEqual(summary["territory_counts"], {"USA": 2, "TUR": 1})


class TestResponseValidationAndGuards(unittest.TestCase):
    """Verify length limits, existing-response protection, fail-closed pre-check, delete, and resume."""

    def test_validate_response_draft_boundaries(self) -> None:
        self.assertEqual(rr.validate_response_draft("rev-1", "A" * 5970), [])
        self.assertEqual(len(rr.validate_response_draft("rev-1", "A" * 5971)), 1)
        self.assertEqual(len(rr.validate_response_draft("rev-1", "   ")), 1)
        self.assertEqual(len(rr.validate_response_draft("", "Valid")), 1)
        self.assertEqual(rr.validate_response_draft("rev-1", "", delete_mode=True), [])

    def test_validation_error_aborts_before_any_http_call(self) -> None:
        client = ASCClient(DummyTokenManager(), allow_mutations=True)
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.object(client._session(), "request") as mock_req:
                buf = io.StringIO()
                with redirect_stdout(buf):
                    code, stats = rr.run_respond(
                        client,
                        drafts=[{"review_id": "rev-1", "response_body": "X" * 5971}],
                        log_csv=Path(tmpdir) / "log.csv",
                        apply=True,
                    )
        self.assertEqual(code, 1)
        self.assertEqual(stats["VALIDATION_ERRORS"], 1)
        mock_req.assert_not_called()

    def test_existing_response_protected_unless_overwrite_and_fail_closed_on_get_error(self) -> None:
        client = ASCClient(DummyTokenManager(), allow_mutations=True)

        def _route(*args, **kwargs):
            method = kwargs["method"]
            url = kwargs["url"]
            if method == "GET" and url.endswith("/v1/customerReviews/rev-has-resp"):
                return make_mock_response(
                    200,
                    {
                        "data": {
                            "id": "rev-has-resp",
                            "relationships": {
                                "response": {"data": {"type": "customerReviewResponses", "id": "resp-old"}}
                            },
                        },
                        "included": [
                            {"type": "customerReviewResponses", "id": "resp-old", "attributes": {"state": "PUBLISHED"}}
                        ],
                    },
                )
            if method == "GET" and url.endswith("/v1/customerReviews/rev-err"):
                return make_mock_response(404, {"errors": [{"code": "NOT_FOUND", "detail": "Missing review"}]})
            if method == "POST" and url.endswith("/v1/customerReviewResponses"):
                return make_mock_response(201, {"data": {"id": "resp-new-1"}})
            raise AssertionError(f"Unexpected call: {method} {url}")

        drafts = [
            {"review_id": "rev-has-resp", "response_body": "Updated reply"},
            {"review_id": "rev-err", "response_body": "Should fail closed"},
        ]

        # Without --overwrite: 0 POST calls.
        with tempfile.TemporaryDirectory() as tmpdir:
            log_path = Path(tmpdir) / "responses_log.csv"
            with patch.object(client._session(), "request", side_effect=_route) as mock_req:
                buf = io.StringIO()
                with redirect_stdout(buf):
                    code, stats = rr.run_respond(
                        client,
                        drafts=drafts,
                        log_csv=log_path,
                        apply=True,
                        overwrite=False,
                        delay=0.0,
                    )
        self.assertEqual(code, 0)
        self.assertEqual(stats["SKIPPED_EXISTING_RESPONSE"], 1)
        self.assertEqual(stats["SKIPPED_SAFETY_GUARD"], 1)
        self.assertEqual(client.get_request_counts()["POST"], 0)
        self.assertFalse(any(c.kwargs["method"] == "POST" for c in mock_req.call_args_list))

        # With --overwrite: POST succeeds with exact JSON:API payload.
        client_ow = ASCClient(DummyTokenManager(), allow_mutations=True)
        with tempfile.TemporaryDirectory() as tmpdir:
            log_path = Path(tmpdir) / "responses_log.csv"
            with patch.object(client_ow._session(), "request", side_effect=_route) as mock_req_ow:
                buf = io.StringIO()
                with redirect_stdout(buf):
                    code_ow, stats_ow = rr.run_respond(
                        client_ow,
                        drafts=[{"review_id": "rev-has-resp", "response_body": "Updated reply"}],
                        log_csv=log_path,
                        apply=True,
                        overwrite=True,
                        delay=0.0,
                    )
        self.assertEqual(code_ow, 0)
        self.assertEqual(stats_ow["RESPONDED"], 1)
        post_calls = [c for c in mock_req_ow.call_args_list if c.kwargs["method"] == "POST"]
        self.assertEqual(len(post_calls), 1)
        self.assertEqual(
            post_calls[0].kwargs["json"],
            {
                "data": {
                    "type": "customerReviewResponses",
                    "attributes": {"responseBody": "Updated reply"},
                    "relationships": {
                        "review": {"data": {"type": "customerReviews", "id": "rev-has-resp"}}
                    },
                }
            },
        )

    def test_delete_existing_mode_and_idempotent_resume(self) -> None:
        client = ASCClient(DummyTokenManager(), allow_mutations=True)

        def _route(*args, **kwargs):
            method = kwargs["method"]
            url = kwargs["url"]
            if method == "GET" and url.endswith("/v1/customerReviews/rev-with-resp"):
                return make_mock_response(
                    200,
                    {
                        "data": {
                            "id": "rev-with-resp",
                            "relationships": {
                                "response": {"data": {"type": "customerReviewResponses", "id": "resp-99"}}
                            },
                        },
                        "included": [],
                    },
                )
            if method == "GET" and url.endswith("/v1/customerReviews/rev-no-resp"):
                return make_mock_response(
                    200,
                    {"data": {"id": "rev-no-resp", "relationships": {"response": {"data": None}}}, "included": []},
                )
            if method == "DELETE" and url.endswith("/v1/customerReviewResponses/resp-99"):
                return make_mock_response(204)
            raise AssertionError(f"Unexpected call: {method} {url}")

        with tempfile.TemporaryDirectory() as tmpdir:
            csv_path = Path(tmpdir) / "drafts.csv"
            log_path = Path(tmpdir) / "responses_log.csv"
            with csv_path.open("w", encoding="utf-8", newline="") as fh:
                writer = csv.DictWriter(fh, fieldnames=("review_id", "response_body"))
                writer.writeheader()
                writer.writerow({"review_id": "rev-with-resp", "response_body": ""})
                writer.writerow({"review_id": "rev-no-resp", "response_body": ""})

            # Verify --only filter
            pilot = rr.load_drafts_csv(csv_path, only_ids={"rev-with-resp"})
            self.assertEqual([d["review_id"] for d in pilot], ["rev-with-resp"])

            all_drafts = rr.load_drafts_csv(csv_path)
            with patch.object(client._session(), "request", side_effect=_route) as mock_req:
                buf = io.StringIO()
                with redirect_stdout(buf):
                    code, stats = rr.run_respond(
                        client,
                        drafts=all_drafts,
                        log_csv=log_path,
                        apply=True,
                        delete_existing=True,
                        delay=0.0,
                    )
            self.assertEqual(code, 0)
            self.assertEqual(stats["DELETED"], 1)
            self.assertEqual(stats["SKIPPED_NO_EXISTING_RESPONSE"], 1)
            del_calls = [c for c in mock_req.call_args_list if c.kwargs["method"] == "DELETE"]
            self.assertEqual(len(del_calls), 1)
            self.assertTrue(del_calls[0].kwargs["url"].endswith("/v1/customerReviewResponses/resp-99"))

            # Resumed delete skips rev-with-resp idempotently (0 DELETEs).
            client2 = ASCClient(DummyTokenManager(), allow_mutations=True)
            with patch.object(client2._session(), "request", side_effect=_route) as mock_req2:
                buf2 = io.StringIO()
                with redirect_stdout(buf2):
                    code2, stats2 = rr.run_respond(
                        client2,
                        drafts=all_drafts,
                        log_csv=log_path,
                        apply=True,
                        delete_existing=True,
                        delay=0.0,
                    )
            self.assertEqual(code2, 0)
            self.assertEqual(stats2["SKIPPED_IDEMPOTENT"], 1)
            self.assertEqual(stats2["DELETED"], 0)
            self.assertFalse(any(c.kwargs["method"] == "DELETE" for c in mock_req2.call_args_list))

    def test_post_idempotent_resume(self) -> None:
        client1 = ASCClient(DummyTokenManager(), allow_mutations=True)

        def _route(*args, **kwargs):
            if kwargs["method"] == "GET":
                return make_mock_response(
                    200,
                    {"data": {"id": "rev-1", "relationships": {"response": {"data": None}}}, "included": []},
                )
            if kwargs["method"] == "POST":
                return make_mock_response(201, {"data": {"id": "resp-created-1"}})
            raise AssertionError("Unexpected method")

        drafts = [{"review_id": "rev-1", "response_body": "Thanks for reporting!"}]
        with tempfile.TemporaryDirectory() as tmpdir:
            log_path = Path(tmpdir) / "responses_log.csv"
            with patch.object(client1._session(), "request", side_effect=_route):
                buf1 = io.StringIO()
                with redirect_stdout(buf1):
                    code1, stats1 = rr.run_respond(
                        client1, drafts=drafts, log_csv=log_path, apply=True, delay=0.0
                    )
            self.assertEqual(code1, 0)
            self.assertEqual(stats1["RESPONDED"], 1)

            client2 = ASCClient(DummyTokenManager(), allow_mutations=True)
            with patch.object(client2._session(), "request", side_effect=_route) as mock_req2:
                buf2 = io.StringIO()
                with redirect_stdout(buf2):
                    code2, stats2 = rr.run_respond(
                        client2, drafts=drafts, log_csv=log_path, apply=True, delay=0.0
                    )
            self.assertEqual(code2, 0)
            self.assertEqual(stats2["SKIPPED_IDEMPOTENT"], 1)
            self.assertEqual(stats2["RESPONDED"], 0)
            mock_req2.assert_not_called()


class TestFetchReviewsEndToEndPagination(unittest.TestCase):
    """Verify paginated read-only fetch_reviews writes JSON backup and filtered CSV."""

    def test_paginated_fetch_writes_backup_and_csv(self) -> None:
        raw, inc = _sample_reviews_and_included()
        page1 = {
            "data": [raw[0], raw[1]],
            "included": inc,
            "links": {"next": "https://api.appstoreconnect.apple.com/v1/apps/1234567890/customerReviews?cursor=p2"},
        }
        page2 = {
            "data": [raw[2]],
            "included": [],
            "links": {},
        }

        client = ASCClient(DummyTokenManager(), allow_mutations=False)

        def _route(*args, **kwargs):
            self.assertEqual(kwargs["method"], "GET")
            if "cursor=p2" in kwargs["url"]:
                return make_mock_response(200, page2)
            return make_mock_response(200, page1)

        with tempfile.TemporaryDirectory() as tmpdir:
            out_dir = Path(tmpdir)
            with patch.object(client._session(), "request", side_effect=_route):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    res = fr.fetch_reviews(
                        client,
                        app_id="1234567890",
                        output_dir=out_dir,
                        unanswered_only=True,
                        max_rating=3,
                    )

            self.assertEqual(client.get_request_counts()["GET"], 2)
            self.assertEqual(client.get_request_counts()["POST"], 0)
            self.assertEqual(client.get_request_counts()["PATCH"], 0)
            self.assertEqual(client.get_request_counts()["DELETE"], 0)
            self.assertTrue(res["backup_path"].is_file())
            self.assertTrue(res["csv_path"].is_file())

            backup = json.loads(res["backup_path"].read_text(encoding="utf-8"))
            self.assertEqual(backup["total_fetched"], 3)
            self.assertEqual(backup["total_filtered"], 2)

            with res["csv_path"].open("r", encoding="utf-8", newline="") as fh:
                csv_rows = list(csv.DictReader(fh))
            self.assertEqual([r["review_id"] for r in csv_rows], ["rev-1", "rev-3"])
            self.assertTrue(all(r["has_response"] == "false" for r in csv_rows))


if __name__ == "__main__":
    unittest.main()
