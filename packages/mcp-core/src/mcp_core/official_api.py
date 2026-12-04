"""Shared read-only HTTP and OAuth2 transport for opt-in official marketplace APIs.

Every marketplace connector in this repository stays keyless by default. When an
operator explicitly supplies their own official/partner API credentials via
runtime environment variables, connectors route supported read-only operations
through this module instead of inventing separate HTTP/auth/retry loops.

Hard guarantees enforced here:
- Read-only HTTP methods only (``GET`` and query/token ``POST``; mutating verbs
  are refused before any request is built).
- Strict exact HTTPS host allowlists and ``follow_redirects=False`` so bearer
  tokens or API keys are never forwarded to unexpected hosts.
- Bounded streamed response bodies via ``mcp_core.transport.http_tier``.
- Zero retries on 4xx or 429 (retries only transient transport faults and
  502/503/504 gateway blips).
- In-memory-only OAuth2 ``client_credentials`` token cache (never written to
  disk, never logged, scrubbed from errors).
"""

# START_MODULE_CONTRACT
# PURPOSE: Execute bounded, host-allowlisted, read-only official API JSON requests and in-memory OAuth2 token caching.
# SCOPE: Shared opt-in official API transport, mode/env helpers and status classification; no connector imports or disk storage.
# DEPENDS: httpx; pydantic SecretStr; mcp_core.errors,http,logging,redact,transport.http_tier; stdlib asyncio,collections.abc,contextlib,contextvars,dataclasses,hashlib,json,logging,os,time,typing,urllib.parse.
# LINKS: M-OFFICIAL-API; M-HTTP-TIER; M-REDACT; M-ERRORS; R-OFFICIAL-API-OPTIN; R-READ-ONLY; R-CREDENTIALS.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# ApiMode: Enumerate supported routing modes ('auto', 'official', 'web').
# OfficialApiResponse: Carry status, parsed JSON payload, headers and final URL.
# bypass_official: Context manager forcing web/CDP path inside selfcheck canaries.
# resolve_api_mode: Resolve effective API mode from runtime env var or settings default.
# read_secret_env: Read runtime secret strictly from process os.environ (never from disk/.env settings).
# should_use_official: Decide whether to invoke official API or enforce missing-credential errors.
# validate_official_url: Enforce HTTPS-only exact host allowlist without userinfo or non-443 ports.
# request_json: Perform bounded read-only GET/POST JSON request with honest status mapping and secret scrubbing.
# OAuth2ClientCredentialsCache: Cache OAuth2 client_credentials bearer tokens in memory only.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time
import urllib.parse
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Literal

import httpx
from pydantic import SecretStr

from mcp_core.errors import (
    AuthMissingError,
    BadRequestError,
    ConnectorError,
    NotFoundError,
    ParserDriftError,
    PermissionDeniedError,
    RateLimitedError,
    TransportDownError,
    UpstreamTimeoutError,
)
from mcp_core.http import parse_retry_after
from mcp_core.logging import log_event
from mcp_core.redact import redact_error_text
from mcp_core.transport.http_tier import (
    RETRYABLE_STATUSES,
    BodyTooLargeError,
    RateLimiter,
    build_client,
    read_capped_text,
)

ApiMode = Literal["auto", "official", "web"]
ALLOWED_METHODS: frozenset[str] = frozenset({"GET", "POST"})
_VALID_MODES: frozenset[str] = frozenset({"auto", "official", "web"})
_BYPASS_OFFICIAL: ContextVar[bool] = ContextVar("_BYPASS_OFFICIAL", default=False)


@contextmanager
def bypass_official() -> Iterator[None]:
    """Temporarily force the public web/SSR/CDP path (used by parser selfchecks)."""
    token = _BYPASS_OFFICIAL.set(True)
    try:
        yield
    finally:
        _BYPASS_OFFICIAL.reset(token)


@dataclass(frozen=True, slots=True)
class OfficialApiResponse:
    """Decoded JSON reply from an official marketplace API endpoint."""

    status_code: int
    data: Any
    headers: dict[str, str]
    url: str


# START_BLOCK_MODE_AND_CREDENTIALS


def resolve_api_mode(configured_mode: str, env_var: str, *alias_env_vars: str) -> ApiMode:
    """Resolve effective API routing mode, letting runtime env vars override defaults."""
    raw: str | None = None
    source_name = env_var
    for name in (env_var, *alias_env_vars):
        if name in os.environ:
            candidate = (os.environ.get(name) or "").strip()
            if candidate:
                raw = candidate
                source_name = name
                break
    mode = (raw if raw is not None else configured_mode).strip().lower() or "auto"
    if mode not in _VALID_MODES:
        raise BadRequestError(f"{source_name} must be one of auto, official, web; got {mode!r}")
    return mode  # type: ignore[return-value]


def read_secret_env(_configured: SecretStr | str | None, *env_names: str) -> str:
    """Read a runtime credential strictly from process ``os.environ``.

    The first positional argument is intentionally ignored so credentials loaded
    from on-disk ``.env`` files via Pydantic settings can never activate official
    mode (R-CREDENTIALS / R-OFFICIAL-API-OPTIN.secret-hygiene).
    """
    for name in env_names:
        if name in os.environ:
            return (os.environ.get(name) or "").strip()
    return ""


def should_use_official(mode: ApiMode, has_credentials: bool, *, provider: str, env_hint: str) -> bool:
    """Return True when the official API path should run; raise in strict official mode without keys."""
    if _BYPASS_OFFICIAL.get():
        return False
    if mode == "web":
        return False
    if mode == "official":
        if not has_credentials:
            raise AuthMissingError(
                f"{provider} official API mode is enabled, but credentials are not configured; "
                f"set {env_hint} in the server environment",
                provider=provider,
            )
        return True
    return has_credentials


# END_BLOCK_MODE_AND_CREDENTIALS

# START_BLOCK_URL_AND_SCRUBBING


def validate_official_url(url: str, allowed_hosts: Collection[str]) -> str:
    """Validate that ``url`` targets an exact allowlisted HTTPS official API host."""
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise BadRequestError("official API URL is malformed") from exc
    allowed = {host.strip().lower() for host in allowed_hosts if host and host.strip()}
    hostname = (parts.hostname or "").lower()
    if (
        parts.scheme != "https"
        or not hostname
        or parts.username is not None
        or parts.password is not None
        or port not in (None, 443)
        or hostname not in allowed
    ):
        raise BadRequestError(f"official API URL host {hostname!r} is not on the allowed HTTPS host list")
    return url


def _scrub(text: str, extra_secrets: Sequence[str] = ()) -> str:
    cleaned = text or ""
    for secret in sorted({s for s in extra_secrets if s and len(s) >= 6}, key=len, reverse=True):
        cleaned = cleaned.replace(secret, "<redacted>")
    return redact_error_text(cleaned)


def _classify_status(
    status_code: int,
    body_text: str,
    headers: Mapping[str, str],
    *,
    provider: str,
    extra_secrets: Sequence[str] = (),
) -> ConnectorError:
    snippet = _scrub(body_text, extra_secrets)[:180].strip()
    suffix = f": {snippet}" if snippet else ""
    if status_code == 401:
        return AuthMissingError(
            f"{provider} official API rejected credentials (HTTP 401): verify your API key/token{suffix}",
            provider=provider,
        )
    if status_code == 403:
        err = PermissionDeniedError(
            f"{provider} official API denied access (HTTP 403): verify token scopes/permissions{suffix}"
        )
        err.provider = provider
        return err
    if status_code == 429:
        retry_after = parse_retry_after(headers.get("retry-after") or headers.get("Retry-After"))
        return RateLimitedError(provider, retry_after_s=retry_after)
    if status_code == 404:
        return NotFoundError(f"{provider} official API resource not found (HTTP 404){suffix}", provider=provider)
    if 300 <= status_code < 400:
        return TransportDownError(
            f"{provider} official API returned unexpected redirect (HTTP {status_code}); redirects are disabled",
            provider=provider,
            status_code=status_code,
        )
    if 400 <= status_code < 500:
        return BadRequestError(f"{provider} official API rejected request (HTTP {status_code}){suffix}")
    return TransportDownError(
        f"{provider} official API server error (HTTP {status_code}){suffix}",
        provider=provider,
        status_code=status_code,
    )


# END_BLOCK_URL_AND_SCRUBBING

# START_BLOCK_HTTP_REQUEST


# START_CONTRACT: request_json
# PURPOSE: Perform one bounded, host-allowlisted, read-only GET/POST JSON request to an official API.
# INPUTS: method, url, allowed_hosts, provider, headers/params/body, byte caps, retry budget and optional client/secrets.
# OUTPUTS: OfficialApiResponse with decoded JSON; raises typed ConnectorError on policy, auth, throttle, transport or JSON drift failures.
# SIDE_EFFECTS: Sends bounded HTTPS traffic; never follows redirects; never retries 4xx/429; logs redacted metadata on stderr.
# END_CONTRACT: request_json
async def request_json(
    method: Literal["GET", "POST"],
    url: str,
    *,
    allowed_hosts: Collection[str],
    provider: str,
    headers: Mapping[str, str] | None = None,
    params: Mapping[str, Any] | None = None,
    json_body: Any | None = None,
    form_data: Mapping[str, str] | None = None,
    timeout_s: float = 15.0,
    max_bytes: int = 10_000_000,
    error_body_max_bytes: int = 64_000,
    retries: int = 2,
    backoff_s: float = 0.6,
    limiter: RateLimiter | None = None,
    proxy: str | None = None,
    client: httpx.AsyncClient | None = None,
    extra_secrets: Sequence[str] = (),
) -> OfficialApiResponse:
    """Send a bounded read-only GET/POST request and return parsed JSON."""
    verb = str(method).upper()
    if verb not in ALLOWED_METHODS:
        err = PermissionDeniedError(f"{provider} official API client permits read-only GET/POST only, not {verb}")
        err.provider = provider
        raise err
    validate_official_url(url, allowed_hosts)

    owns_client = client is None
    active_client = client or build_client(timeout_s=timeout_s, proxy=proxy, follow_redirects=False)
    req_headers = {"Accept": "application/json", **(dict(headers) if headers else {})}
    log_event(
        "[M-OFFICIAL-API][BLOCK_HTTP_REQUEST] request",
        level=logging.DEBUG,
        provider=provider,
        method=verb,
        host=urllib.parse.urlsplit(url).hostname or "",
        path=urllib.parse.urlsplit(url).path,
    )

    attempt = 0
    last_exc: Exception | None = None
    last_status: tuple[int, str, dict[str, str]] | None = None
    try:
        while attempt <= retries:
            if limiter is not None:
                await limiter.wait()
            try:
                request = active_client.build_request(
                    verb,
                    url,
                    headers=req_headers,
                    params=params,
                    json=json_body,
                    data=form_data,
                )
                response = await active_client.send(request, stream=True)
                try:
                    status_code = response.status_code
                    resp_headers = {k.lower(): v for k, v in response.headers.items()}
                    limit = min(max_bytes, error_body_max_bytes) if status_code >= 400 else max_bytes
                    text = await read_capped_text(response, limit)
                finally:
                    await response.aclose()
            except BodyTooLargeError as exc:
                raise TransportDownError(
                    f"{provider} official API response exceeded {max_bytes} bytes",
                    provider=provider,
                ) from exc
            except httpx.TimeoutException as exc:
                last_exc = exc
                if attempt < retries:
                    await asyncio.sleep(backoff_s * (2**attempt))
                    attempt += 1
                    continue
                raise UpstreamTimeoutError(
                    f"{provider} official API timed out: {_scrub(str(exc), extra_secrets)}",
                    provider=provider,
                ) from exc
            except httpx.TransportError as exc:
                last_exc = exc
                if attempt < retries:
                    await asyncio.sleep(backoff_s * (2**attempt))
                    attempt += 1
                    continue
                raise TransportDownError(
                    f"{provider} official API network error: {_scrub(str(exc), extra_secrets)}",
                    provider=provider,
                ) from exc

            if status_code in RETRYABLE_STATUSES and attempt < retries:
                last_status = (status_code, text, resp_headers)
                await asyncio.sleep(backoff_s * (2**attempt))
                attempt += 1
                continue

            if status_code != 200:
                raise _classify_status(
                    status_code,
                    text,
                    resp_headers,
                    provider=provider,
                    extra_secrets=extra_secrets,
                )

            try:
                decoded = json.loads(text)
            except json.JSONDecodeError as exc:
                raise ParserDriftError(
                    f"{provider} official API returned non-JSON response ({_scrub(str(exc), extra_secrets)})",
                    provider=provider,
                ) from exc
            return OfficialApiResponse(status_code=status_code, data=decoded, headers=resp_headers, url=url)
    finally:
        if owns_client:
            await active_client.aclose()

    if last_status is not None:
        raise _classify_status(
            last_status[0],
            last_status[1],
            last_status[2],
            provider=provider,
            extra_secrets=extra_secrets,
        )
    raise TransportDownError(
        f"{provider} official API request failed: {_scrub(str(last_exc or 'unknown error'), extra_secrets)}",
        provider=provider,
    )


# END_BLOCK_HTTP_REQUEST

# START_BLOCK_OAUTH2_CACHE


class OAuth2ClientCredentialsCache:
    """Process-local in-memory OAuth2 ``client_credentials`` access-token cache.

    Tokens live strictly in RAM (never written to disk, never exposed via repr).
    Entries are keyed by a SHA-256 digest of ``(token_url, client_id, client_secret)``
    so changing runtime environment variables immediately isolates credentials.
    """

    def __init__(self, *, refresh_margin_s: float = 60.0, clock: Callable[[], float] = time.monotonic) -> None:
        self._refresh_margin_s = max(0.0, float(refresh_margin_s))
        self._clock = clock
        self._entries: dict[str, tuple[str, float]] = {}

    def __repr__(self) -> str:
        return f"OAuth2ClientCredentialsCache(entries={len(self._entries)})"

    @staticmethod
    def _cache_key(token_url: str, client_id: str, client_secret: str) -> str:
        digest = hashlib.sha256(f"{token_url}\0{client_id}\0{client_secret}".encode()).hexdigest()
        return digest

    def invalidate(self, token_url: str, client_id: str, client_secret: str) -> None:
        """Drop a cached access token for this credential tuple."""
        self._entries.pop(self._cache_key(token_url, client_id, client_secret), None)

    def clear(self) -> None:
        """Remove all cached access tokens from memory."""
        self._entries.clear()

    # START_CONTRACT: get_token
    # PURPOSE: Return a valid in-memory OAuth2 bearer token, minting one via client_credentials when absent or near expiry.
    # INPUTS: token_url, client_id, client_secret, allowed_hosts, provider and transport options.
    # OUTPUTS: Non-empty access token string; raises AuthMissingError/RateLimitedError/ParserDriftError on failure.
    # SIDE_EFFECTS: Stores token and monotonic expiry in RAM only; performs POST /token on cache miss.
    # END_CONTRACT: get_token
    async def get_token(
        self,
        token_url: str,
        *,
        client_id: str,
        client_secret: str,
        allowed_hosts: Collection[str],
        provider: str,
        timeout_s: float = 15.0,
        max_bytes: int = 262_144,
        retries: int = 1,
        backoff_s: float = 0.5,
        limiter: RateLimiter | None = None,
        proxy: str | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> str:
        key = self._cache_key(token_url, client_id, client_secret)
        now = self._clock()
        cached = self._entries.get(key)
        if cached is not None and cached[1] - self._refresh_margin_s > now:
            return cached[0]

        resp = await request_json(
            "POST",
            token_url,
            allowed_hosts=allowed_hosts,
            provider=provider,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            form_data={
                "grant_type": "client_credentials",
                "client_id": client_id,
                "client_secret": client_secret,
            },
            timeout_s=timeout_s,
            max_bytes=max_bytes,
            retries=retries,
            backoff_s=backoff_s,
            limiter=limiter,
            proxy=proxy,
            client=client,
            extra_secrets=(client_id, client_secret),
        )
        if not isinstance(resp.data, dict):
            raise ParserDriftError(f"{provider} OAuth2 token response is not a JSON object", provider=provider)
        token = resp.data.get("access_token")
        expires_raw = resp.data.get("expires_in", 3600)
        if not isinstance(token, str) or not token.strip():
            raise ParserDriftError(f"{provider} OAuth2 token response omitted access_token", provider=provider)
        try:
            expires_in = float(expires_raw)
        except (TypeError, ValueError) as exc:
            raise ParserDriftError(
                f"{provider} OAuth2 token response had invalid expires_in", provider=provider
            ) from exc
        if expires_in <= 0:
            raise ParserDriftError(f"{provider} OAuth2 token response had non-positive expires_in", provider=provider)
        clean_token = token.strip()
        self._entries[key] = (clean_token, self._clock() + expires_in)
        log_event(
            "[M-OFFICIAL-API][BLOCK_OAUTH2_CACHE] token_minted",
            level=logging.DEBUG,
            provider=provider,
            expires_in=int(expires_in),
        )
        return clean_token


# END_BLOCK_OAUTH2_CACHE
