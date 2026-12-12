"""Shared hardened App Store Connect API client for all asc-controller skills.

Provides:
- ES256 JWT authentication loaded from `.env` (15-minute TTL, auto-refresh at 12 minutes).
- Default hard read-only safety lock (`allow_mutations=False`) blocking POST/PATCH/PUT/DELETE.
- Per-method HTTP request counters (`GET`, `POST`, `PATCH`, `PUT`, `DELETE`, `OTHER`).
- Full pagination helper following `links.next`.
- Automatic retry with exponential backoff on HTTP 429 and 5xx responses.
"""

from __future__ import annotations

import os
import random
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import jwt
import requests
from cryptography.hazmat.primitives import serialization
from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parent.parent
API_BASE_URL = "https://api.appstoreconnect.apple.com"
RATE_LIMIT_REM_RE = re.compile(r"user-hour-rem:(\d+)")
TRACKED_HTTP_METHODS: tuple[str, ...] = ("GET", "POST", "PATCH", "PUT", "DELETE")


@dataclass(frozen=True)
class ASCCredentials:
    """App Store Connect API credentials resolved from environment variables."""

    issuer_id: str
    key_id: str
    key_path: Path

    def __repr__(self) -> str:
        return f"ASCCredentials(key_id={self.key_id!r}, key_file={self.key_path.name!r})"


def load_asc_credentials(env_path: Path | None = None) -> ASCCredentials:
    """Load App Store Connect JWT credentials from `.env` and environment variables.

    Relative `ASC_KEY_PATH` values are resolved against the directory containing the
    `.env` file (repository root by default) so callers work from any working directory.
    """
    dotenv_file = env_path or (REPO_ROOT / ".env")
    if dotenv_file.exists():
        load_dotenv(dotenv_path=dotenv_file, override=False)

    def require_env(name: str) -> str:
        val = (os.getenv(name) or "").strip()
        if not val:
            raise ValueError(f"Missing required environment variable: {name}")
        return val

    issuer_id = require_env("ASC_ISSUER_ID")
    key_id = require_env("ASC_KEY_ID")
    raw_key_path = require_env("ASC_KEY_PATH")

    key_path = Path(raw_key_path)
    if not key_path.is_absolute():
        key_path = (dotenv_file.parent / key_path).resolve()
    if not key_path.is_file():
        raise FileNotFoundError(f"Private key file not found at ASC_KEY_PATH: {key_path}")

    return ASCCredentials(
        issuer_id=issuer_id,
        key_id=key_id,
        key_path=key_path,
    )


class ASCTokenManager:
    """Thread-safe ES256 JWT manager for App Store Connect API (15m TTL, 12m auto-refresh)."""

    TOKEN_LIFETIME_SEC = 900  # 15 minutes
    REFRESH_AFTER_SEC = 720  # 12 minutes

    def __init__(self, issuer_id: str, key_id: str, key_path: Path) -> None:
        self._issuer_id = issuer_id
        self._key_id = key_id
        self._lock = threading.Lock()
        self._token: str | None = None
        self._issued_at: float = 0.0

        # Load private key directly into memory; never log or expose raw key contents.
        key_bytes = key_path.read_bytes()
        try:
            self._private_key = serialization.load_pem_private_key(key_bytes, password=None)
        finally:
            del key_bytes

    def __repr__(self) -> str:
        return f"ASCTokenManager(key_id={self._key_id!r})"

    def _generate_locked(self) -> str:
        now = int(time.time())
        payload = {
            "iss": self._issuer_id,
            "iat": now,
            "exp": now + self.TOKEN_LIFETIME_SEC,
            "aud": "appstoreconnect-v1",
        }
        headers = {
            "alg": "ES256",
            "kid": self._key_id,
            "typ": "JWT",
        }
        token = jwt.encode(payload, self._private_key, algorithm="ES256", headers=headers)
        if isinstance(token, bytes):
            token = token.decode("ascii")
        self._token = token
        self._issued_at = float(now)
        return token

    def get_token(self) -> str:
        """Return a cached JWT, regenerating automatically after 12 minutes."""
        with self._lock:
            now = time.time()
            if self._token is None or (now - self._issued_at) >= self.REFRESH_AFTER_SEC:
                return self._generate_locked()
            return self._token

    def force_refresh(self) -> str:
        """Immediately regenerate and cache a fresh JWT (e.g., after HTTP 401)."""
        with self._lock:
            return self._generate_locked()


def extract_apple_error(response: requests.Response) -> str:
    """Extract a concise, human-readable summary from an App Store Connect error response."""
    try:
        body = response.json()
        errors = body.get("errors")
        if isinstance(errors, list) and errors:
            parts = []
            for err in errors[:3]:
                code = err.get("code", "")
                title = err.get("title", "")
                detail = err.get("detail", "")
                parts.append(f"{code}: {detail or title}".strip(": "))
            return " | ".join(parts)
    except Exception:
        pass
    text = (response.text or "").strip().replace("\n", " ")
    return text[:300] if text else f"HTTP {response.status_code}"


class ASCHTTPStatusError(RuntimeError):
    """HTTP status error returned by the App Store Connect API."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code


class ASCClient:
    """Thread-safe App Store Connect HTTP client with hard read-only guard and retry/backoff."""

    def __init__(
        self,
        token_manager: ASCTokenManager,
        *,
        allow_mutations: bool = False,
        max_retries: int = 3,
        timeout_sec: float = 30.0,
        base_url: str = API_BASE_URL,
    ) -> None:
        self._token_manager = token_manager
        self.allow_mutations = bool(allow_mutations)
        self.max_retries = max_retries
        self.timeout_sec = timeout_sec
        self.base_url = base_url.rstrip("/")
        self._local = threading.local()
        self._stats_lock = threading.Lock()
        self._rate_limit_lock = threading.Lock()
        self._cooldown_until: float = 0.0
        self.request_counts: dict[str, int] = {
            "GET": 0,
            "POST": 0,
            "PATCH": 0,
            "PUT": 0,
            "DELETE": 0,
            "OTHER": 0,
        }
        self._rate_limit_warned = False

    @classmethod
    def from_env(
        cls,
        *,
        env_path: Path | None = None,
        allow_mutations: bool = False,
        max_retries: int = 3,
        timeout_sec: float = 30.0,
        base_url: str = API_BASE_URL,
    ) -> ASCClient:
        """Instantiate an `ASCClient` using credentials loaded from `.env`."""
        creds = load_asc_credentials(env_path=env_path)
        token_manager = ASCTokenManager(creds.issuer_id, creds.key_id, creds.key_path)
        return cls(
            token_manager,
            allow_mutations=allow_mutations,
            max_retries=max_retries,
            timeout_sec=timeout_sec,
            base_url=base_url,
        )

    def _session(self) -> requests.Session:
        sess = getattr(self._local, "session", None)
        if sess is None:
            sess = requests.Session()
            self._local.session = sess
        return sess

    def _record_method(self, method_upper: str) -> None:
        key = method_upper if method_upper in TRACKED_HTTP_METHODS else "OTHER"
        with self._stats_lock:
            self.request_counts[key] += 1

    def get_request_counts(self) -> dict[str, int]:
        """Return a thread-safe snapshot of HTTP request counts by method."""
        with self._stats_lock:
            return dict(self.request_counts)

    def format_request_counts(self) -> str:
        """Format HTTP request counters cleanly for audit reports."""
        counts = self.get_request_counts()
        parts = [
            f"GET={counts['GET']}",
            f"POST={counts['POST']}",
            f"PATCH={counts['PATCH']}",
            f"DELETE={counts['DELETE']}",
        ]
        if counts["PUT"]:
            parts.append(f"PUT={counts['PUT']}")
        if counts["OTHER"]:
            parts.append(f"OTHER={counts['OTHER']}")
        return ", ".join(parts)

    def _assert_mutation_allowed(self, method_upper: str, path_or_url: str) -> None:
        if method_upper != "GET" and not self.allow_mutations:
            raise RuntimeError(
                f"Read-only lock active (allow_mutations=False): blocked {method_upper} request to {path_or_url}"
            )

    def _wait_for_cooldown(self) -> None:
        while True:
            with self._rate_limit_lock:
                remaining = self._cooldown_until - time.time()
            if remaining <= 0:
                return
            time.sleep(min(remaining, 1.0))

    def _set_cooldown(self, delay_sec: float) -> None:
        target = time.time() + delay_sec
        with self._rate_limit_lock:
            if target > self._cooldown_until:
                self._cooldown_until = target

    def _check_rate_limit_header(self, response: requests.Response) -> None:
        header = response.headers.get("X-Rate-Limit")
        if not header:
            return
        match = RATE_LIMIT_REM_RE.search(header)
        if not match:
            return
        remaining = int(match.group(1))
        if remaining < 100:
            if not self._rate_limit_warned:
                self._rate_limit_warned = True
                print(
                    f"[RATE-LIMIT] Low remaining hourly API quota ({remaining}); throttling gently.",
                    flush=True,
                )
            time.sleep(0.5)

    def _compute_backoff(self, attempt: int, response: requests.Response | None) -> float:
        retry_after = 0.0
        if response is not None:
            raw_ra = response.headers.get("Retry-After")
            if raw_ra:
                try:
                    retry_after = float(raw_ra)
                except ValueError:
                    retry_after = 0.0
        exp_delay = 4.0 * (2**attempt)  # 4s, 8s, 16s
        jitter = random.uniform(0.0, 0.5)
        return min(60.0, max(retry_after, exp_delay) + jitter)

    def request(
        self,
        method: str,
        path_or_url: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> requests.Response:
        """Send an authenticated HTTP request with read-only guard and 429/5xx retry/backoff."""
        method_upper = method.upper()
        self._assert_mutation_allowed(method_upper, path_or_url)

        url = (
            path_or_url
            if path_or_url.startswith("http://") or path_or_url.startswith("https://")
            else f"{self.base_url}{path_or_url}"
        )

        refreshed_on_401 = False
        attempt = 0

        while True:
            self._wait_for_cooldown()
            token = self._token_manager.get_token()
            headers = {
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
            }
            if json_body is not None:
                headers["Content-Type"] = "application/json"
            if extra_headers:
                headers.update(extra_headers)

            self._record_method(method_upper)
            try:
                response = self._session().request(
                    method=method_upper,
                    url=url,
                    headers=headers,
                    params=params,
                    json=json_body,
                    timeout=self.timeout_sec,
                )
            except requests.RequestException as exc:
                if method_upper == "GET" and attempt < self.max_retries:
                    delay = self._compute_backoff(attempt, None)
                    print(
                        f"[RETRY] GET network error ({exc.__class__.__name__}); "
                        f"retrying in {delay:.1f}s ({attempt + 1}/{self.max_retries})",
                        flush=True,
                    )
                    time.sleep(delay)
                    attempt += 1
                    continue
                raise

            self._check_rate_limit_header(response)

            if response.status_code == 401 and not refreshed_on_401:
                refreshed_on_401 = True
                self._token_manager.force_refresh()
                continue

            if (
                response.status_code == 429 or 500 <= response.status_code <= 599
            ) and attempt < self.max_retries:
                delay = self._compute_backoff(attempt, response)
                if response.status_code == 429:
                    self._set_cooldown(delay)
                print(
                    f"[RETRY] {method_upper} HTTP {response.status_code}; "
                    f"backing off {delay:.1f}s ({attempt + 1}/{self.max_retries})",
                    flush=True,
                )
                time.sleep(delay)
                attempt += 1
                continue

            return response

    def get(
        self,
        path_or_url: str,
        *,
        params: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> requests.Response:
        """Send an authenticated HTTP GET request."""
        return self.request("GET", path_or_url, params=params, extra_headers=extra_headers)

    def get_binary(
        self,
        path_or_url: str,
        *,
        params: dict[str, Any] | None = None,
        accept: str = "application/a-gzip",
    ) -> bytes:
        """Send an authenticated HTTP GET expecting binary/gzip content (e.g., Sales Reports)."""
        resp = self.get(path_or_url, params=params, extra_headers={"Accept": accept})
        if not (200 <= resp.status_code < 300):
            err_msg = extract_apple_error(resp)
            raise ASCHTTPStatusError(
                resp.status_code,
                f"GET {path_or_url} failed with HTTP {resp.status_code}: {err_msg}",
            )
        return bytes(resp.content)

    def download_presigned(
        self,
        url: str,
        *,
        max_bytes: int | None = None,
    ) -> bytes:
        """Download a pre-signed HTTPS URL WITHOUT sending the ASC Authorization header.

        Apple's Analytics Report segment URLs are pre-signed CDN/object-storage URLs that
        reject Bearer auth and must never receive App Store Connect JWT tokens.
        """
        if not isinstance(url, str) or not url.startswith("https://"):
            raise ValueError("Pre-signed download URL must use the 'https://' scheme.")

        attempt = 0
        while True:
            self._wait_for_cooldown()
            headers = {"Accept": "*/*"}
            self._record_method("GET")
            try:
                response = self._session().request(
                    method="GET",
                    url=url,
                    headers=headers,
                    timeout=self.timeout_sec,
                )
            except requests.RequestException as exc:
                if attempt < self.max_retries:
                    delay = self._compute_backoff(attempt, None)
                    print(
                        f"[RETRY] Pre-signed GET network error ({exc.__class__.__name__}); "
                        f"retrying in {delay:.1f}s ({attempt + 1}/{self.max_retries})",
                        flush=True,
                    )
                    time.sleep(delay)
                    attempt += 1
                    continue
                raise

            if (
                response.status_code == 429 or 500 <= response.status_code <= 599
            ) and attempt < self.max_retries:
                delay = self._compute_backoff(attempt, response)
                if response.status_code == 429:
                    self._set_cooldown(delay)
                print(
                    f"[RETRY] Pre-signed GET HTTP {response.status_code}; "
                    f"backing off {delay:.1f}s ({attempt + 1}/{self.max_retries})",
                    flush=True,
                )
                time.sleep(delay)
                attempt += 1
                continue

            if not (200 <= response.status_code < 300):
                err_msg = extract_apple_error(response)
                raise ASCHTTPStatusError(
                    response.status_code,
                    f"Pre-signed GET failed with HTTP {response.status_code}: {err_msg}",
                )

            content = bytes(response.content)
            if max_bytes is not None and len(content) > max_bytes:
                raise ValueError(
                    f"Downloaded payload ({len(content)} bytes) exceeds safety limit ({max_bytes} bytes)."
                )
            return content

    def get_json(
        self, path_or_url: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Send an HTTP GET request and return parsed JSON, raising ASCHTTPStatusError on failure."""
        resp = self.request("GET", path_or_url, params=params)
        if not (200 <= resp.status_code < 300):
            err_msg = extract_apple_error(resp)
            raise ASCHTTPStatusError(
                resp.status_code,
                f"GET {path_or_url} failed with HTTP {resp.status_code}: {err_msg}",
            )
        return resp.json()

    def get_all_pages(
        self, path_or_url: str, params: dict[str, Any] | None = None
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Fetch all pages of a paginated endpoint by following `links.next`.

        Returns `(all_data, deduplicated_included)`.
        """
        all_data: list[dict[str, Any]] = []
        included_by_key: dict[tuple[str, str], dict[str, Any]] = {}

        next_url: str | None = path_or_url
        first_page = True
        while next_url:
            body = self.get_json(next_url, params=params if first_page else None)
            first_page = False

            page_data = body.get("data")
            if isinstance(page_data, list):
                all_data.extend(page_data)
            elif isinstance(page_data, dict):
                all_data.append(page_data)

            for inc in body.get("included") or []:
                inc_type = inc.get("type")
                inc_id = inc.get("id")
                if inc_type and inc_id:
                    included_by_key[(inc_type, inc_id)] = inc

            links = body.get("links") or {}
            next_url = links.get("next") or None

        return all_data, list(included_by_key.values())

    def post(self, path_or_url: str, json_body: dict[str, Any]) -> requests.Response:
        """Send an HTTP POST request (blocked unless `allow_mutations=True`)."""
        self._assert_mutation_allowed("POST", path_or_url)
        return self.request("POST", path_or_url, json_body=json_body)

    def patch(self, path_or_url: str, json_body: dict[str, Any]) -> requests.Response:
        """Send an HTTP PATCH request (blocked unless `allow_mutations=True`)."""
        self._assert_mutation_allowed("PATCH", path_or_url)
        return self.request("PATCH", path_or_url, json_body=json_body)

    def put(self, path_or_url: str, json_body: dict[str, Any]) -> requests.Response:
        """Send an HTTP PUT request (blocked unless `allow_mutations=True`)."""
        self._assert_mutation_allowed("PUT", path_or_url)
        return self.request("PUT", path_or_url, json_body=json_body)

    def delete(self, path_or_url: str) -> requests.Response:
        """Send an HTTP DELETE request (blocked unless `allow_mutations=True`)."""
        self._assert_mutation_allowed("DELETE", path_or_url)
        return self.request("DELETE", path_or_url)
