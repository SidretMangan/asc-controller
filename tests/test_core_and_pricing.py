"""Offline unit tests for core.asc_client and asc-subscription-pricing helpers.

All tests run 100% offline with zero network traffic and ephemeral in-memory keys.
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock, patch

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

REPO_ROOT = Path(__file__).resolve().parent.parent
PRICING_SCRIPTS_DIR = REPO_ROOT / ".agents" / "skills" / "asc-subscription-pricing" / "scripts"
for p in (REPO_ROOT, PRICING_SCRIPTS_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from core.asc_client import ASCClient, ASCTokenManager  # noqa: E402
from normalize_csv import normalize_country_code  # noqa: E402
from update_asc_prices import resolve_price_direction_and_preserve  # noqa: E402


class DummyTokenManager:
    """Minimal offline token manager stub for client unit tests."""

    def __init__(self, token: str = "dummy.jwt.token") -> None:
        self._token = token
        self.refresh_count = 0

    def get_token(self) -> str:
        return self._token

    def force_refresh(self) -> str:
        self.refresh_count += 1
        return f"{self._token}.refreshed.{self.refresh_count}"


def make_mock_response(
    status_code: int = 200,
    json_data: dict | None = None,
    headers: dict[str, str] | None = None,
    text: str = "",
) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.headers = headers or {}
    resp.text = text
    resp.json.return_value = json_data if json_data is not None else {}
    return resp


class TestASCClientReadOnlyLock(unittest.TestCase):
    """Verify the default allow_mutations=False read-only safety lock."""

    def test_default_read_only_blocks_all_mutating_methods(self) -> None:
        client = ASCClient(DummyTokenManager())  # type: ignore[arg-type]
        self.assertFalse(client.allow_mutations)

        with self.assertRaises(RuntimeError):
            client.post("/v1/subscriptionPrices", {"data": {}})
        with self.assertRaises(RuntimeError):
            client.patch("/v1/appInfoLocalizations/123", {"data": {}})
        with self.assertRaises(RuntimeError):
            client.put("/v1/resource/123", {"data": {}})
        with self.assertRaises(RuntimeError):
            client.delete("/v1/subscriptionPrices/123")

        for method in ("POST", "PATCH", "PUT", "DELETE", "post", "patch", "put", "delete"):
            with self.subTest(method=method):
                with self.assertRaises(RuntimeError):
                    client.request(method, "/v1/subscriptionPrices")

        self.assertEqual(
            client.get_request_counts(),
            {"GET": 0, "POST": 0, "PATCH": 0, "PUT": 0, "DELETE": 0, "OTHER": 0},
        )
        self.assertEqual(client.format_request_counts(), "GET=0, POST=0, PATCH=0, DELETE=0")

    def test_mutations_allowed_only_when_explicitly_enabled(self) -> None:
        client = ASCClient(DummyTokenManager(), allow_mutations=True)  # type: ignore[arg-type]
        mock_session = MagicMock()
        mock_session.request.return_value = make_mock_response(status_code=200, json_data={"data": {}})

        with patch.object(client, "_session", return_value=mock_session):
            client.get("/v1/apps")
            client.post("/v1/subscriptionPrices", {"data": {}})
            client.patch("/v1/appInfoLocalizations/1", {"data": {}})
            client.put("/v1/custom/1", {"data": {}})
            client.delete("/v1/subscriptionPrices/1")

        self.assertEqual(
            client.get_request_counts(),
            {"GET": 1, "POST": 1, "PATCH": 1, "PUT": 1, "DELETE": 1, "OTHER": 0},
        )
        self.assertEqual(
            client.format_request_counts(),
            "GET=1, POST=1, PATCH=1, DELETE=1, PUT=1",
        )


class TestASCClientPaginationAndRetry(unittest.TestCase):
    """Verify full links.next pagination and 429/5xx exponential backoff retry."""

    def test_get_all_pages_follows_links_next_and_deduplicates_included(self) -> None:
        client = ASCClient(DummyTokenManager())  # type: ignore[arg-type]
        page1 = make_mock_response(
            200,
            json_data={
                "data": [{"id": "1", "type": "items"}],
                "included": [{"type": "territories", "id": "USA", "attributes": {"currency": "USD"}}],
                "links": {"next": "https://api.appstoreconnect.apple.com/v1/items?cursor=page2"},
            },
        )
        page2 = make_mock_response(
            200,
            json_data={
                "data": [{"id": "2", "type": "items"}],
                "included": [
                    {"type": "territories", "id": "USA", "attributes": {"currency": "USD"}},
                    {"type": "territories", "id": "TUR", "attributes": {"currency": "TRY"}},
                ],
                "links": {},
            },
        )
        mock_session = MagicMock()
        mock_session.request.side_effect = [page1, page2]

        with patch.object(client, "_session", return_value=mock_session):
            data, included = client.get_all_pages("/v1/items", params={"limit": 200})

        self.assertEqual([d["id"] for d in data], ["1", "2"])
        self.assertEqual(sorted(i["id"] for i in included), ["TUR", "USA"])
        self.assertEqual(client.get_request_counts()["GET"], 2)
        # Params sent on page 1 only; page 2 uses full links.next URL with params=None.
        first_call = mock_session.request.call_args_list[0].kwargs
        second_call = mock_session.request.call_args_list[1].kwargs
        self.assertEqual(first_call["params"], {"limit": 200})
        self.assertIsNone(second_call["params"])

    def test_retries_on_429_and_503_with_backoff(self) -> None:
        client = ASCClient(DummyTokenManager(), max_retries=3)  # type: ignore[arg-type]
        resp_429 = make_mock_response(429, headers={"Retry-After": "1"})
        resp_503 = make_mock_response(503)
        resp_ok = make_mock_response(200, json_data={"data": {"id": "ok"}})

        mock_session = MagicMock()
        mock_session.request.side_effect = [resp_429, resp_503, resp_ok]

        with (
            patch.object(client, "_session", return_value=mock_session),
            patch("core.asc_client.time.sleep") as mock_sleep,
            patch.object(client, "_wait_for_cooldown"),
        ):
            body = client.get_json("/v1/apps/123")

        self.assertEqual(body, {"data": {"id": "ok"}})
        self.assertEqual(client.get_request_counts()["GET"], 3)
        self.assertEqual(mock_sleep.call_count, 2)


class TestASCTokenManager(unittest.TestCase):
    """Verify ES256 JWT signing, 15m TTL, 12m auto-refresh, and secret hygiene."""

    def test_jwt_generation_claims_and_12min_refresh(self) -> None:
        private_key = ec.generate_private_key(ec.SECP256R1())
        public_key = private_key.public_key()
        pem_bytes = private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            key_path = Path(tmpdir) / "AuthKey_TESTKEY123.p8"
            key_path.write_bytes(pem_bytes)
            tm = ASCTokenManager("issuer-test-uuid", "TESTKEY123", key_path)

        with patch("core.asc_client.time.time", return_value=1_700_000_000.0):
            token1 = tm.get_token()

        header = jwt.get_unverified_header(token1)
        claims = jwt.decode(
            token1,
            public_key,
            algorithms=["ES256"],
            audience="appstoreconnect-v1",
            options={"verify_exp": False},
        )
        self.assertEqual(header["alg"], "ES256")
        self.assertEqual(header["kid"], "TESTKEY123")
        self.assertEqual(header["typ"], "JWT")
        self.assertEqual(claims["iss"], "issuer-test-uuid")
        self.assertEqual(claims["aud"], "appstoreconnect-v1")
        self.assertEqual(claims["exp"] - claims["iat"], 900)

        # Before 12 minutes (719s): cached token is reused.
        with patch("core.asc_client.time.time", return_value=1_700_000_719.0):
            self.assertEqual(tm.get_token(), token1)

        # At 12 minutes (720s): token refreshes automatically.
        with patch("core.asc_client.time.time", return_value=1_700_000_720.0):
            token2 = tm.get_token()
        self.assertNotEqual(token1, token2)

        # repr() must never leak key bytes or tokens.
        safe_repr = repr(tm)
        self.assertIn("TESTKEY123", safe_repr)
        self.assertNotIn(token1, safe_repr)
        self.assertNotIn("PRIVATE KEY", safe_repr)


class TestPricingLogic(unittest.TestCase):
    """Verify row-level preserveCurrentPrice direction logic and territory normalization."""

    def test_resolve_price_direction_and_preserve(self) -> None:
        self.assertEqual(
            resolve_price_direction_and_preserve("99.99", Decimal("169.99"), True),
            ("INCREASE", True),
        )
        self.assertEqual(
            resolve_price_direction_and_preserve("99.99", Decimal("169.99"), False),
            ("INCREASE", False),
        )
        # Critical rule: price decreases MUST always set preserveCurrentPrice=False.
        self.assertEqual(
            resolve_price_direction_and_preserve("129000", Decimal("79000"), True),
            ("DECREASE", False),
        )
        self.assertEqual(
            resolve_price_direction_and_preserve("129000", Decimal("79000"), False),
            ("DECREASE", False),
        )
        self.assertEqual(
            resolve_price_direction_and_preserve("4.99", Decimal("4.99"), True),
            ("UNCHANGED", False),
        )
        self.assertEqual(
            resolve_price_direction_and_preserve(None, Decimal("4.99"), True),
            ("UNKNOWN", False),
        )
        self.assertEqual(
            resolve_price_direction_and_preserve("4.99", None, True),
            ("UNKNOWN", False),
        )

    def test_normalize_country_code_iso2_iso3_and_kosovo(self) -> None:
        self.assertEqual(normalize_country_code("TR"), ("TUR", True))
        self.assertEqual(normalize_country_code("vn"), ("VNM", True))
        self.assertEqual(normalize_country_code("USA"), ("USA", False))
        self.assertEqual(normalize_country_code("XK"), ("XKS", True))
        self.assertEqual(normalize_country_code("XKS"), ("XKS", False))


if __name__ == "__main__":
    unittest.main()
