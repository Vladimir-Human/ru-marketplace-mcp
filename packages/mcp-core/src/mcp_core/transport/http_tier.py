"""Anonymous HTTP tier: polite, bounded, retry-aware reads of public endpoints.

This is tier 1 of the two-tier transport model. It suits marketplaces whose
catalog endpoints answer plain HTTPS requests (Wildberries is the reference
case). When a source rejects datacenter traffic outright, the connector falls
through to ``mcp_core.transport.chrome_cdp`` instead.

Three invariants every connector inherits from here:

**Politeness over speed.** A minimum gap between requests is enforced per client,
because unofficial endpoints are shared infrastructure and hammering them is
both rude and the fastest way to get an IP banned.

**Bounded bodies.** Responses are read in chunks against a hard byte cap, so a
compromised CDN or MITM cannot exhaust memory by streaming an endless body.

**Retry only what a retry can fix.** Connect/read timeouts, resets, and gateway
statuses (502/503/504) get a bounded retry with backoff. A 429 never does —
retrying a rate limit deepens the hole — and neither does any other 4xx, since a
repeat request cannot change a client error.
"""
# START_MODULE_CONTRACT
# PURPOSE: Read public endpoints politely with byte caps, bounded retries, strict no-retry on 4xx, and shared host cooldown propagation.
# SCOPE: Anonymous HTTP clients; simple gateway retries or whole-operation budgets; fast-fail active host cooldowns.
# DEPENDS: httpx; mcp_core.errors,http,pacing,tracing; stdlib asyncio,contextlib,os,time,dataclasses,typing,urllib.parse.
# LINKS: M-HTTP-TIER; M-TRANSPORT; M-HTTP; M-PACING; M-TRACING; R-TRACING.stages; R-TRANSPORT; R-CACHE-AND-FAULT-ISOLATION.no-retry-429; R-CACHE-AND-FAULT-ISOLATION.cooldown-propagation.
# KEYWORDS: Retry-After, rate limit, truncated body, gateway failure.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# proxy_from_env: Prefer connector proxy knobs, then conventional HTTPS/ALL proxy.
# PoliteGate: Describe a caller-supplied asynchronous pacing interface.
# RateLimiter: Serialize configured inter-request gaps.
# BodyTooLargeError: Report a streamed body beyond its byte cap.
# HttpResponse: Hold bounded raw bytes, encoding, status, and normalized response headers.
# _finish_interrupted_read: Keep a close failure from masking a refusal, cancellation or byte cap.
# read_capped_bytes: Bound response bytes; discard partial 4xx bodies without losing the status.
# read_capped_text: Buffer decoded chunks only within the supplied byte limit.
# http_attempt: Observe attempts, including custom retry loops, without the URL, headers or body.
# _ObservedClient: Observe direct sends outside a measured retry loop, without guessing retries.
# request_with_retries: Bound HTTP reads and retain 4xx headers even when the response body breaks.
# get_text_with_retries: Return status/text; never retry 4xx; enforce and record host cooldowns.
# get_text_budgeted: Return status/text/error under one deadline; a broken body never overrides a 4xx.
# build_client: Construct an httpx client with redirect-following disabled by default.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from typing import Any, Protocol
from urllib.parse import urlsplit

import httpx

from mcp_core.errors import RateLimitedError, UpstreamTimeoutError
from mcp_core.http import parse_retry_after
from mcp_core.pacing import HostCooldowns, host_cooldowns, normalize_host
from mcp_core.redact import redact_error_text
from mcp_core.tracing import Span, current_trace, span

# Gateway/overload statuses worth one more attempt. 429 is deliberately absent:
# retrying a rate limit makes it worse. 4xx are absent because a repeat request
# cannot change a client error.
RETRYABLE_STATUSES = frozenset({502, 503, 504})
# Explicit retry overrides may select e.g. a redirect, never a client error.
NON_RETRYABLE_STATUSES = frozenset(range(400, 500))

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def proxy_from_env(*env_names: str) -> str | None:
    """First non-empty proxy URL among ``env_names``, then the standard vars.

    Lets a connector expose its own knob (e.g. ``WB_PROXY``) while still
    honouring the conventional ``HTTPS_PROXY``/``ALL_PROXY`` settings that users
    already have configured.
    """
    candidates = (*env_names, "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy")
    for name in candidates:
        value = (os.environ.get(name) or "").strip()
        if value:
            return value
    return None


class PoliteGate(Protocol):
    """Anything that can space out requests.

    Structural, not nominal, so a connector that already owns a polite gate (WB
    keeps one as module state its tests monkeypatch) can hand it to
    ``get_text_budgeted`` without inheriting from ``RateLimiter`` or giving up
    those test seams.
    """

    async def wait(self) -> None: ...


@dataclass(slots=True)
class RateLimiter:
    """Serialises requests so consecutive calls stay ``min_gap_s`` apart."""

    min_gap_s: float
    _last_ts: float = field(default=0.0, init=False)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False)

    async def wait(self) -> None:
        if self.min_gap_s <= 0:
            return
        async with self._lock:
            elapsed = time.monotonic() - self._last_ts
            remaining = self.min_gap_s - elapsed
            if remaining > 0:
                await asyncio.sleep(remaining)
            self._last_ts = time.monotonic()


class BodyTooLargeError(Exception):
    """A response body exceeded the configured byte cap and was abandoned."""

    def __init__(self, limit_bytes: int) -> None:
        self.limit_bytes = limit_bytes
        super().__init__(f"response body exceeded {limit_bytes} bytes")


@dataclass(frozen=True, slots=True)
class HttpResponse:
    """Bounded response payload and normalized lowercase headers returned by ``request_with_retries``."""

    status_code: int
    raw_bytes: bytes
    encoding: str = ""
    headers: dict[str, str] = field(default_factory=dict)

    @property
    def text(self) -> str:
        try:
            return self.raw_bytes.decode(self.encoding or "utf-8", errors="replace")
        except (LookupError, TypeError):
            return self.raw_bytes.decode("utf-8", errors="replace")

    @property
    def retry_after_s(self) -> float | None:
        return parse_retry_after(self.headers.get("retry-after"))

    @property
    def location(self) -> str:
        return self.headers.get("location") or ""


async def _finish_interrupted_read(response: httpx.Response, error: BaseException) -> bool:
    """Close the interrupted stream. Return True only for a known refusal with a broken body."""
    # A second transport error during the caller's cleanup must not replace the first outcome,
    # especially cancellation or a byte cap. Some stream-only adapters own cleanup themselves.
    if hasattr(response, "aclose"):
        with suppress(httpx.TransportError):
            await response.aclose()
    return isinstance(error, httpx.TransportError) and response.status_code in NON_RETRYABLE_STATUSES


async def read_capped_bytes(response: httpx.Response, max_bytes: int) -> bytes:
    """Enforce the byte cap. On transport failure after a 4xx, keep the refusal but no partial bytes."""
    chunks: list[bytes] = []
    total = 0
    try:
        async for chunk in response.aiter_bytes():
            total += len(chunk)
            if total > max_bytes:
                raise BodyTooLargeError(max_bytes)
            chunks.append(chunk)
    except (asyncio.CancelledError, BodyTooLargeError, httpx.TransportError) as exc:
        if not await _finish_interrupted_read(response, exc):
            raise
        return b""
    return b"".join(chunks)


async def read_capped_text(response: httpx.Response, max_bytes: int) -> str:
    """Stream ``response`` into text, refusing to buffer past ``max_bytes``.

    The response must have been issued with ``stream=True`` semantics (i.e. via
    ``client.send(..., stream=True)`` or ``client.stream(...)``).
    """
    raw = await read_capped_bytes(response, max_bytes)
    encoding = response.encoding or "utf-8"
    try:
        return raw.decode(encoding, errors="replace")
    except (LookupError, TypeError):
        return raw.decode("utf-8", errors="replace")


def _url_host(url: str) -> str:
    try:
        return normalize_host(urlsplit(url).hostname or "")
    except ValueError:
        return ""


def _check_host_cooldown(url: str, cooldowns: HostCooldowns, *, provider: str | None = None) -> str:
    host = _url_host(url)
    if host:
        entry = cooldowns.active(host)
        if entry is not None:
            raise RateLimitedError(provider or host, retry_after_s=entry.remaining_s)
    return host


def _note_http_outcome(
    host: str,
    status_code: int,
    headers: Any,
    cooldowns: HostCooldowns,
    default_429_cooldown_s: float,
) -> None:
    if not host:
        return
    if status_code == 429:
        raw_retry_after = headers.get("retry-after") if headers is not None and hasattr(headers, "get") else None
        delay = parse_retry_after(raw_retry_after if isinstance(raw_retry_after, str) else None)
        cooldown_s = delay if (delay is not None and delay > 0) else default_429_cooldown_s
        if cooldown_s > 0:
            cooldowns.record(host, cooldown_s, reason="rate_limited", status_code=429)
    elif 200 <= status_code < 300:
        cooldowns.clear(host)


def _normalize_headers(raw_headers: Any) -> dict[str, str]:
    if raw_headers is None or not hasattr(raw_headers, "items"):
        return {}
    return {str(key).lower(): str(val) for key, val in raw_headers.items()}


@contextmanager
def http_attempt(attempt: int | None = None, provider: str | None = None) -> Iterator[Span]:
    """Measure one attempt. Only a loop owner knows its zero-based retry ordinal."""
    with span("http", source=provider, attempt=attempt + 1 if attempt is not None else None) as stage:
        try:
            yield stage
        except httpx.HTTPStatusError as exc:
            stage.http_status(getattr(getattr(exc, "response", None), "status_code", 0))
            raise
        except httpx.TimeoutException:
            stage.set_status("timeout", error_code="timeout")
            raise
        except httpx.TransportError:
            stage.set_status("error", error_code="transport_down")
            raise
        except BodyTooLargeError:
            stage.set_status("error", error_code="body_too_large")
            raise


# START_CONTRACT: request_with_retries
# PURPOSE: Execute a bounded HTTP request (GET/POST/etc.) with strict 4xx no-retry, HostCooldowns, and timeout mapping.
# INPUTS: AsyncClient, method, URL, byte caps, optional params/json/data/headers, retry/backoff, limiter, cooldowns, provider/label.
# OUTPUTS: HttpResponse (empty bytes for an interrupted 4xx); raises RateLimitedError on active host cooldown, UpstreamTimeoutError on exhausted timeout (when map_timeout=True), BodyTooLargeError, or httpx.TransportError.
# SIDE_EFFECTS: Check/update host cooldowns, send HTTP requests, consume/close responses, wait on limiter and retry backoff.
# END_CONTRACT: request_with_retries
async def request_with_retries(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    max_bytes: int,
    params: Mapping[str, Any] | None = None,
    json: Any = None,
    data: Any = None,
    headers: dict[str, str] | None = None,
    retries: int = 2,
    backoff_s: float = 0.6,
    limiter: PoliteGate | None = None,
    error_body_max_bytes: int | None = 64_000,
    retry_statuses: frozenset[int] | None = RETRYABLE_STATUSES,
    cooldowns: HostCooldowns | None = None,
    default_429_cooldown_s: float = 0.0,
    provider: str | None = None,
    label: str | None = None,
    map_timeout: bool = True,
) -> HttpResponse:
    """Send ``method`` to ``url`` and return a bounded ``HttpResponse``.

    Centralises tier-1 retry, byte-cap, strict 4xx no-retry, ``HostCooldowns``
    enforcement/propagation, and ``TimeoutException -> UpstreamTimeoutError``
    mapping across GET/POST JSON, form, and raw-byte connectors.
    """
    active_cooldowns = host_cooldowns() if cooldowns is None else cooldowns
    host = _check_host_cooldown(url, active_cooldowns, provider=provider)
    retryable = (retry_statuses or frozenset()) - NON_RETRYABLE_STATUSES
    attempt = 0
    last_exc: Exception | None = None
    last_result: HttpResponse | None = None

    build_kwargs: dict[str, Any] = {}
    if headers is not None:
        build_kwargs["headers"] = headers
    if params is not None:
        build_kwargs["params"] = params
    if json is not None:
        build_kwargs["json"] = json
    if data is not None:
        build_kwargs["data"] = data

    while attempt <= retries:
        if limiter is not None:
            await limiter.wait()
        try:
            with http_attempt(attempt, provider) as stage:
                request = client.build_request(method, url, **build_kwargs)
                response = await client.send(request, stream=True)
                try:
                    stage.http_status(response.status_code)
                    resp_headers = getattr(response, "headers", None)
                    _note_http_outcome(
                        host, response.status_code, resp_headers, active_cooldowns, default_429_cooldown_s
                    )
                    if response.status_code >= 400 and error_body_max_bytes is not None:
                        limit = min(max_bytes, error_body_max_bytes)
                    else:
                        limit = max_bytes
                    raw = await read_capped_bytes(response, limit)
                    result = HttpResponse(
                        status_code=response.status_code,
                        raw_bytes=raw,
                        encoding=getattr(response, "encoding", None) or "",
                        headers=_normalize_headers(resp_headers),
                    )
                finally:
                    await response.aclose()

            if response.status_code in retryable and attempt < retries:
                last_result = result
                await asyncio.sleep(backoff_s * (2**attempt))
                attempt += 1
                continue
            return result
        except httpx.TransportError as exc:
            last_exc = exc
            if attempt == retries:
                break
            await asyncio.sleep(backoff_s * (2**attempt))
            attempt += 1

    if last_result is not None:
        return last_result
    if isinstance(last_exc, httpx.TimeoutException) and map_timeout:
        detail = redact_error_text(str(last_exc)).strip() or "(timeout)"
        prefix = f"{label}: " if label else ""
        raise UpstreamTimeoutError(
            f"{prefix}{type(last_exc).__name__}: {detail}",
            provider=provider or host or None,
        ) from last_exc
    raise last_exc if last_exc else RuntimeError("request failed without an exception")


# START_CONTRACT: get_text_with_retries
# PURPOSE: Fetch capped text with bounded transport and configured status retries, strict no-retry on 4xx, and host cooldown propagation.
# INPUTS: AsyncClient, URL, byte caps, retry/backoff policy, optional limiter/headers, and optional HostCooldowns registry.
# OUTPUTS: Status/text tuple; raises RateLimitedError on active host cooldown, body-cap, or exhausted transport errors.
# SIDE_EFFECTS: Check/update host cooldowns, send GETs, consume/close responses, wait on limiter and retry backoff.
# END_CONTRACT: get_text_with_retries
async def get_text_with_retries(
    client: httpx.AsyncClient,
    url: str,
    *,
    max_bytes: int,
    retries: int = 2,
    backoff_s: float = 0.6,
    limiter: PoliteGate | None = None,
    headers: dict[str, str] | None = None,
    error_body_max_bytes: int | None = 64_000,
    retry_statuses: frozenset[int] | None = RETRYABLE_STATUSES,
    cooldowns: HostCooldowns | None = None,
    default_429_cooldown_s: float = 0.0,
) -> tuple[int, str]:
    """GET ``url`` and return ``(status_code, body_text)``.

    Thin GET-text wrapper over :func:`request_with_retries` preserving raw
    ``httpx.TransportError`` propagation for legacy callers.
    """
    resp = await request_with_retries(
        client,
        "GET",
        url,
        max_bytes=max_bytes,
        headers=headers,
        retries=retries,
        backoff_s=backoff_s,
        limiter=limiter,
        error_body_max_bytes=error_body_max_bytes,
        retry_statuses=retry_statuses,
        cooldowns=cooldowns,
        default_429_cooldown_s=default_429_cooldown_s,
        map_timeout=False,
    )
    return resp.status_code, resp.text


# START_CONTRACT: get_text_budgeted
# PURPOSE: Bound all GET attempts and retry waits by one wall-clock deadline with host cooldown propagation.
# INPUTS: AsyncClient, URL, positive byte cap, operation budget, optional retry gate, and optional HostCooldowns registry.
# OUTPUTS: Status/text/error tuple; an interrupted 4xx returns (status, None, None); active host cooldown raises RateLimitedError before I/O.
# SIDE_EFFECTS: Check/update host cooldowns, stream/close responses and wait on transport backoff; gate runs before retries only.
# END_CONTRACT: get_text_budgeted
async def get_text_budgeted(
    client: httpx.AsyncClient,
    url: str,
    *,
    max_bytes: int,
    wall_timeout_s: float,
    retries: int = 2,
    backoff_s: float = 0.8,
    limiter: PoliteGate | None = None,
    headers: dict[str, str] | None = None,
    chunk_size: int = 64 * 1024,
    cooldowns: HostCooldowns | None = None,
    default_429_cooldown_s: float = 0.0,
) -> tuple[int, str | None, str | None]:
    """GET ``url`` under a hard wall-clock budget, returning ``(status, text, err)``.

    The sibling of ``get_text_with_retries``, for callers that need three things
    it cannot offer:

    **A whole-operation deadline.** ``retries`` bounds the *number* of attempts
    but not the time they consume: a per-request timeout of 15s with two retries
    can still block an agent for 45s plus backoff. ``wall_timeout_s`` caps the
    total, so a tool call has a predictable worst case no matter how the failures
    arrange themselves.

    **Errors returned, not raised.** A connector that fans out over several hosts
    (WB probes its basket CDN mirrors in order) needs to inspect a failure and
    try the next candidate. Exceptions force that control flow into try/except
    around every call site; a classified ``err`` string keeps it as a value. The
    prefix is stable and meaningful: ``timeout:``, ``network:``, ``http_status:``,
    or a body-cap message.

    **Politeness preserved across retries.** The rate limiter is re-entered
    before each retry. Skipping it would burst a marketplace precisely when it
    has already signalled trouble — the surest way to earn an IP ban.

    HTTP statuses are never retried here, deliberately. Retrying a 429 deepens a
    rate limit, and no repeat request changes a 4xx. An active host cooldown
    fast-fails with ``RateLimitedError`` before any request is sent, and a 429
    carrying ``Retry-After`` records the host cooldown for subsequent HTTP and
    CDP callers.
    """
    active_cooldowns = host_cooldowns() if cooldowns is None else cooldowns
    host = _check_host_cooldown(url, active_cooldowns)
    deadline = time.monotonic() + wall_timeout_s
    budget_exhausted = f"timeout: global {wall_timeout_s}s budget exhausted"
    last_exc: Exception | None = None

    for attempt in range(retries + 1):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return 0, None, budget_exhausted

        async def _drain(response: Any) -> tuple[int, str | None, str | None]:
            _note_http_outcome(
                host,
                response.status_code,
                getattr(response, "headers", None),
                active_cooldowns,
                default_429_cooldown_s,
            )
            chunks: list[bytes] = []
            total = 0
            try:
                async for chunk in response.aiter_bytes(chunk_size=chunk_size):
                    total += len(chunk)
                    if total > max_bytes:
                        raise BodyTooLargeError(max_bytes)
                    chunks.append(chunk)
            except (asyncio.CancelledError, BodyTooLargeError, httpx.TransportError) as exc:
                if await _finish_interrupted_read(response, exc):
                    return response.status_code, None, None
                if isinstance(exc, BodyTooLargeError):
                    return response.status_code, None, f"body exceeds {max_bytes} bytes"
                raise
            raw = b"".join(chunks)
            try:
                text = raw.decode(response.encoding or "utf-8", errors="replace")
            except (LookupError, TypeError):
                text = raw.decode("utf-8", errors="replace")
            return response.status_code, text, None

        async def _once() -> tuple[int, str | None, str | None]:
            # Two client shapes are supported on purpose. ``build_request``/``send``
            # is the path that carries per-request headers, which the plain
            # ``stream()`` context manager cannot. Callers with a client whose
            # headers are already set (and test doubles that only implement
            # ``stream``) still work through the second branch.
            if headers is not None and hasattr(client, "build_request"):
                request = client.build_request("GET", url, headers=headers)
                response = await client.send(request, stream=True)
                try:
                    return await _drain(response)
                finally:
                    await response.aclose()
            async with client.stream("GET", url) as response:
                return await _drain(response)

        try:
            with http_attempt(attempt) as stage:
                status, text, error = await asyncio.wait_for(_once(), timeout=remaining)
                stage.http_status(status)
                if error is not None:  # _drain returns only body-cap failures here.
                    stage.set_status("error", error_code="body_too_large")
                return status, text, error
        except httpx.HTTPStatusError as exc:
            resp = getattr(exc, "response", None)
            status_code = getattr(resp, "status_code", 0) or 0
            if status_code == 429:
                _note_http_outcome(
                    host,
                    429,
                    getattr(resp, "headers", None),
                    active_cooldowns,
                    default_429_cooldown_s,
                )
            return status_code, None, f"http_status: {exc.__class__.__name__}: {exc}"
        except (TimeoutError, httpx.TransportError) as exc:
            last_exc = exc
            # A builtin/asyncio TimeoutError here is wait_for firing, i.e. the wall
            # clock ran out mid-attempt. httpx's own timeouts are TransportError
            # subclasses and stay retryable.
            if isinstance(exc, asyncio.TimeoutError):
                return 0, None, f"timeout: {exc.__class__.__name__}: {exc} (after {attempt + 1} attempt)"
            if attempt < retries:
                delay = backoff_s * (attempt + 1)
                if (deadline - time.monotonic()) <= delay:
                    return 0, None, budget_exhausted
                await asyncio.sleep(delay)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return 0, None, budget_exhausted
                if limiter is not None:
                    try:
                        await asyncio.wait_for(limiter.wait(), timeout=remaining)
                    except TimeoutError:
                        return 0, None, budget_exhausted
                continue
            kind = "timeout" if isinstance(exc, httpx.TimeoutException) else "network"
            return 0, None, f"{kind}: {exc.__class__.__name__}: {exc} (after {attempt + 1} attempts)"

    return 0, None, f"network: {last_exc}"


class _ObservedClient(httpx.AsyncClient):
    """Time direct sends, through headers for streaming callers.

    Helpers that own the body, close and retries already have a wider span.
    Consecutive sends alone do not prove a retry (e.g. bootstrap then search).
    """

    async def send(self, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        context = current_trace()
        if context is None or context.stage == "http":
            return await super().send(request, **kwargs)
        with http_attempt() as stage:
            response = await super().send(request, **kwargs)
            stage.http_status(response.status_code)
            return response


def build_client(
    *,
    timeout_s: float,
    connect_s: float = 5.0,
    headers: dict[str, str] | None = None,
    proxy: str | None = None,
    follow_redirects: bool = False,
    http2: bool = False,
) -> httpx.AsyncClient:
    """Construct an ``AsyncClient`` configured for marketplace catalog reads.

    ``follow_redirects`` defaults to False on purpose: several Russian
    marketplaces answer datacenter IPs with a self-referential 307 loop, and
    following it burns the request budget instead of surfacing the block.
    """
    return _ObservedClient(
        timeout=httpx.Timeout(timeout_s, connect=connect_s),
        headers=headers or {"User-Agent": DEFAULT_USER_AGENT},
        proxy=proxy,
        follow_redirects=follow_redirects,
        http2=http2,
    )
