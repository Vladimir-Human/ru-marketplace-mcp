"""Tests for the anonymous HTTP tier.

All network is served by an ``httpx.MockTransport``, so the suite is fully
offline and deterministic.
"""

from __future__ import annotations

import httpx
import pytest
from mcp_core.errors import ErrorCode, RateLimitedError, UpstreamTimeoutError
from mcp_core.pacing import HostCooldowns
from mcp_core.transport import (
    RETRYABLE_STATUSES,
    BodyTooLargeError,
    RateLimiter,
    build_client,
    get_text_with_retries,
    http_tier,
    proxy_from_env,
)


def make_client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=5.0)


async def test_returns_status_and_body():
    async def handler(_request):
        return httpx.Response(200, text='{"ok":true}')

    async with make_client(handler) as client:
        status, text = await get_text_with_retries(client, "https://x.test/a", max_bytes=1000)

    assert status == 200
    assert text == '{"ok":true}'


async def test_body_cap_is_enforced():
    async def handler(_request):
        return httpx.Response(200, text="x" * 5000)

    async with make_client(handler) as client:
        with pytest.raises(BodyTooLargeError):
            await get_text_with_retries(client, "https://x.test/big", max_bytes=100)


async def test_transport_error_is_retried_then_succeeds():
    attempts = []

    async def handler(request):
        attempts.append(1)
        if len(attempts) < 3:
            raise httpx.ConnectTimeout("boom", request=request)
        return httpx.Response(200, text="ok")

    async with make_client(handler) as client:
        status, text = await get_text_with_retries(client, "https://x.test/a", max_bytes=1000, retries=2, backoff_s=0)

    assert (status, text) == (200, "ok")
    assert len(attempts) == 3


async def test_transport_error_propagates_when_budget_exhausted():
    async def handler(request):
        raise httpx.ConnectTimeout("boom", request=request)

    async with make_client(handler) as client:
        with pytest.raises(httpx.ConnectTimeout):
            await get_text_with_retries(client, "https://x.test/a", max_bytes=1000, retries=1, backoff_s=0)


@pytest.mark.parametrize("status", sorted(RETRYABLE_STATUSES))
async def test_gateway_statuses_are_retried(status):
    """502/503/504 are transient upstream overload — worth one more attempt."""
    attempts = []

    async def handler(_request):
        attempts.append(1)
        if len(attempts) == 1:
            return httpx.Response(status, text="gateway")
        return httpx.Response(200, text="recovered")

    async with make_client(handler) as client:
        got_status, text = await get_text_with_retries(
            client, "https://x.test/a", max_bytes=1000, retries=2, backoff_s=0
        )

    assert (got_status, text) == (200, "recovered")
    assert len(attempts) == 2


async def test_rate_limit_status_is_never_retried():
    """Retrying a 429 deepens the rate-limit hole, so it must pass straight through."""
    attempts = []

    async def handler(_request):
        attempts.append(1)
        return httpx.Response(429, text="slow down")

    async with make_client(handler) as client:
        status, _ = await get_text_with_retries(client, "https://x.test/a", max_bytes=1000, retries=3, backoff_s=0)

    assert status == 429
    assert len(attempts) == 1


async def test_client_error_is_not_retried():
    attempts = []

    async def handler(_request):
        attempts.append(1)
        return httpx.Response(404, text="nope")

    async with make_client(handler) as client:
        status, _ = await get_text_with_retries(client, "https://x.test/a", max_bytes=1000, retries=3, backoff_s=0)

    assert status == 404
    assert len(attempts) == 1


async def test_exhausted_gateway_retries_return_the_real_response():
    """After the budget runs out the caller still gets the status, not an exception."""

    async def handler(_request):
        return httpx.Response(503, text="still down")

    async with make_client(handler) as client:
        status, text = await get_text_with_retries(client, "https://x.test/a", max_bytes=1000, retries=2, backoff_s=0)

    assert status == 503
    assert text == "still down"


async def test_error_bodies_are_truncated_by_default():
    async def handler(_request):
        return httpx.Response(400, text="e" * 5000)

    async with make_client(handler) as client:
        with pytest.raises(BodyTooLargeError):
            await get_text_with_retries(client, "https://x.test/a", max_bytes=100_000, error_body_max_bytes=10)


async def test_error_body_cap_can_be_disabled():
    """Detsky Mir's search route answers 404 with a full page of real content."""

    async def handler(_request):
        return httpx.Response(404, text="p" * 5000)

    async with make_client(handler) as client:
        status, text = await get_text_with_retries(
            client, "https://x.test/a", max_bytes=100_000, error_body_max_bytes=None
        )

    assert status == 404
    assert len(text) == 5000


async def test_rate_limiter_spaces_requests(monkeypatch):
    slept: list[float] = []
    now = {"t": 0.0}

    async def fake_sleep(seconds):
        slept.append(seconds)
        now["t"] += seconds

    monkeypatch.setattr("mcp_core.transport.http_tier.asyncio.sleep", fake_sleep)
    monkeypatch.setattr("mcp_core.transport.http_tier.time.monotonic", lambda: now["t"])

    limiter = RateLimiter(min_gap_s=1.5)
    await limiter.wait()  # first call goes through immediately
    await limiter.wait()  # second must wait out the gap

    assert slept and slept[-1] == pytest.approx(1.5, abs=0.01)


async def test_rate_limiter_disabled_when_gap_is_zero(monkeypatch):
    async def fail_sleep(_seconds):
        raise AssertionError("a zero gap must not sleep")

    monkeypatch.setattr("mcp_core.transport.http_tier.asyncio.sleep", fail_sleep)
    limiter = RateLimiter(min_gap_s=0)
    await limiter.wait()
    await limiter.wait()


def test_proxy_from_env_prefers_connector_specific_var(monkeypatch):
    monkeypatch.setenv("WB_PROXY", "http://connector:8080")
    monkeypatch.setenv("HTTPS_PROXY", "http://generic:8080")
    assert proxy_from_env("WB_PROXY") == "http://connector:8080"


def test_proxy_from_env_falls_back_to_standard_vars(monkeypatch):
    monkeypatch.delenv("WB_PROXY", raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "http://generic:8080")
    assert proxy_from_env("WB_PROXY") == "http://generic:8080"


def test_proxy_from_env_ignores_blank_values(monkeypatch):
    for name in ("WB_PROXY", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("WB_PROXY", "   ")
    assert proxy_from_env("WB_PROXY") is None


def test_build_client_does_not_follow_redirects_by_default():
    """Several RU marketplaces answer datacenter IPs with a self-referential 307."""
    client = build_client(timeout_s=5)
    assert client.follow_redirects is False


@pytest.mark.req("R-CACHE-AND-FAULT-ISOLATION.no-retry-429", "R-CACHE-AND-FAULT-ISOLATION.cooldown-propagation")
async def test_request_with_retries_enforces_cooldowns_no_429_retry_and_timeout_mapping():
    now = {"t": 100.0}
    cooldowns = HostCooldowns(clock=lambda: now["t"])
    seen: list[tuple[str, str, bytes]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, str(request.url), request.content))
        if request.url.path == "/rate":
            return httpx.Response(429, text="slow down", headers={"Retry-After": "30"})
        if request.url.path == "/timeout":
            raise httpx.ReadTimeout("upstream hung", request=request)
        if request.url.path == "/redir":
            return httpx.Response(301, content=b"\xcf\xf0\xe8\xe2\xe5\xf2", headers={"Location": "/target"})
        return httpx.Response(200, text='{"ok":true}')

    async with make_client(handler) as client:
        # 1. POST with JSON + params; 429 is never retried even if passed in retry_statuses,
        #    and records a host cooldown that fast-fails the subsequent call before any network I/O.
        resp = await http_tier.request_with_retries(
            client,
            "POST",
            "https://shared.example/rate",
            params={"p": "1"},
            json={"q": "ryzen"},
            max_bytes=1024,
            retries=2,
            backoff_s=0.0,
            retry_statuses=frozenset({429, 503}),
            cooldowns=cooldowns,
            provider="demo",
        )
        assert resp.status_code == 429
        assert resp.retry_after_s == pytest.approx(30.0)
        assert len(seen) == 1

        with pytest.raises(RateLimitedError) as rl_exc:
            await http_tier.request_with_retries(
                client,
                "GET",
                "https://shared.example/other",
                max_bytes=1024,
                retries=2,
                backoff_s=0.0,
                cooldowns=cooldowns,
                provider="demo",
            )
        assert rl_exc.value.code == ErrorCode.RATE_LIMITED
        assert rl_exc.value.provider == "demo"
        assert rl_exc.value.retry_after_s == pytest.approx(30.0)
        assert len(seen) == 1, "active cooldown must fast-fail without hitting upstream"

        # 2. After cooldown expires, raw bytes + location header survive intact.
        now["t"] += 31.0
        redir = await http_tier.request_with_retries(
            client,
            "GET",
            "https://shared.example/redir",
            max_bytes=1024,
            retries=0,
            backoff_s=0.0,
            cooldowns=cooldowns,
        )
        assert redir.status_code == 301
        assert redir.raw_bytes == b"\xcf\xf0\xe8\xe2\xe5\xf2"
        assert redir.location == "/target"

        # 3. Exhausted TimeoutException maps cleanly to UpstreamTimeoutError.
        with pytest.raises(UpstreamTimeoutError) as to_exc:
            await http_tier.request_with_retries(
                client,
                "GET",
                "https://shared.example/timeout",
                max_bytes=1024,
                retries=1,
                backoff_s=0.0,
                cooldowns=cooldowns,
                provider="demo",
                label="demo_search",
            )
        assert to_exc.value.code == ErrorCode.TIMEOUT
        assert to_exc.value.provider == "demo"
        assert "demo_search" in str(to_exc.value)
