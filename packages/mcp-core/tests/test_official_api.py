"""Offline tests for the shared opt-in read-only official API transport (M-OFFICIAL-API).

Exercises real httpx.AsyncClient + httpx.MockTransport (no accept-all mocks):
- strict HTTPS host allowlists and read-only GET/POST method guards;
- bounded response bodies and redirect refusal;
- zero retries on 4xx/429 and bounded retries on 502/503/504;
- honest status classification (401/403/404/429/5xx/malformed JSON);
- in-memory OAuth2 client_credentials caching, expiry, and secret scrubbing.
"""

from __future__ import annotations

import json

import httpx
import pytest
from mcp_core import official_api as official_api_mod
from mcp_core.errors import (
    AuthMissingError,
    BadRequestError,
    NotFoundError,
    ParserDriftError,
    PermissionDeniedError,
    RateLimitedError,
    TransportDownError,
    UpstreamTimeoutError,
)
from mcp_core.official_api import (
    OAuth2ClientCredentialsCache,
    read_secret_env,
    request_json,
    resolve_api_mode,
    should_use_official,
    validate_official_url,
)

ALLOWED = frozenset({"api.example.ru"})


@pytest.mark.req("R-OFFICIAL-API-OPTIN.read-only-and-hosts")
@pytest.mark.parametrize(
    "bad_url",
    [
        "http://api.example.ru/v1/items",
        "https://evil.example.com/v1/items",
        "https://api.example.ru.evil.com/v1/items",
        "https://user:pass@api.example.ru/v1/items",
        "https://api.example.ru:8443/v1/items",
        "file:///etc/passwd",
    ],
)
def test_validate_official_url_rejects_disallowed_urls(bad_url):
    with pytest.raises(BadRequestError):
        validate_official_url(bad_url, ALLOWED)


@pytest.mark.req("R-OFFICIAL-API-OPTIN.read-only-and-hosts")
@pytest.mark.parametrize("method", ["PUT", "PATCH", "DELETE"])
async def test_request_json_refuses_mutating_http_methods(method):
    called = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called += 1
        return httpx.Response(200, json={"ok": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(PermissionDeniedError):
            await request_json(
                method,  # type: ignore[arg-type]
                "https://api.example.ru/v1/items",
                allowed_hosts=ALLOWED,
                provider="example",
                client=client,
            )
    assert called == 0


@pytest.mark.req("R-OFFICIAL-API-OPTIN.read-only-and-hosts")
@pytest.mark.parametrize(
    ("status", "expected_exc"),
    [
        (401, AuthMissingError),
        (403, PermissionDeniedError),
        (404, NotFoundError),
        (429, RateLimitedError),
        (400, BadRequestError),
    ],
)
async def test_request_json_never_retries_4xx_or_429(status, expected_exc):
    attempts = 0
    secret_tok = "super-secret-official-token-42"

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        headers = {"Retry-After": "12"} if status == 429 else {}
        return httpx.Response(
            status,
            text=f"rejected token {secret_tok}",
            headers=headers,
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(expected_exc) as excinfo:
            await request_json(
                "GET",
                "https://api.example.ru/v1/items",
                allowed_hosts=ALLOWED,
                provider="example",
                retries=2,
                backoff_s=0.0,
                client=client,
                extra_secrets=(secret_tok,),
            )

    assert attempts == 1
    assert secret_tok not in str(excinfo.value)
    if status == 429:
        assert isinstance(excinfo.value, RateLimitedError)
        assert excinfo.value.retry_after_s == 12.0


@pytest.mark.req("R-OFFICIAL-API-OPTIN.read-only-and-hosts")
async def test_request_json_retries_503_then_succeeds():
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(503, text="temporarily unavailable")
        return httpx.Response(200, json={"items": [1, 2]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        resp = await request_json(
            "POST",
            "https://api.example.ru/v1/items",
            allowed_hosts=ALLOWED,
            provider="example",
            json_body={"ids": [1, 2]},
            retries=2,
            backoff_s=0.0,
            client=client,
        )

    assert attempts == 2
    assert resp.status_code == 200
    assert resp.data == {"items": [1, 2]}


@pytest.mark.req("R-OFFICIAL-API-OPTIN.read-only-and-hosts")
async def test_request_json_enforces_body_cap_and_rejects_redirects_and_non_json():
    def redirect_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "https://evil.example.com/steal"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(redirect_handler), follow_redirects=False) as client:
        with pytest.raises(TransportDownError, match="redirect"):
            await request_json(
                "GET", "https://api.example.ru/v1/items", allowed_hosts=ALLOWED, provider="ex", client=client
            )

    def huge_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="x" * 2048)

    async with httpx.AsyncClient(transport=httpx.MockTransport(huge_handler)) as client:
        with pytest.raises(TransportDownError, match="exceeded"):
            await request_json(
                "GET",
                "https://api.example.ru/v1/items",
                allowed_hosts=ALLOWED,
                provider="ex",
                max_bytes=256,
                client=client,
            )

    def html_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>not json</html>")

    async with httpx.AsyncClient(transport=httpx.MockTransport(html_handler)) as client:
        with pytest.raises(ParserDriftError):
            await request_json(
                "GET", "https://api.example.ru/v1/items", allowed_hosts=ALLOWED, provider="ex", client=client
            )


@pytest.mark.req("R-OFFICIAL-API-OPTIN.read-only-and-hosts")
async def test_request_json_maps_timeout_and_scrubs_secrets():
    secret = "raw-timeout-secret-999111"

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout(f"timed out carrying {secret}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(timeout_handler)) as client:
        with pytest.raises(UpstreamTimeoutError) as excinfo:
            await request_json(
                "GET",
                "https://api.example.ru/v1/items",
                allowed_hosts=ALLOWED,
                provider="ex",
                retries=0,
                client=client,
                extra_secrets=(secret,),
            )
    assert secret not in str(excinfo.value)


@pytest.mark.req("R-OFFICIAL-API-OPTIN.secret-hygiene")
async def test_oauth2_cache_mints_caches_refreshes_and_never_leaks_secret():
    now = [1000.0]
    calls = 0
    cache = OAuth2ClientCredentialsCache(clock=lambda: now[0])

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        assert request.method == "POST"
        assert str(request.url) == "https://api.avito.ru/token"
        body = request.content.decode("utf-8")
        assert "grant_type=client_credentials" in body
        assert "client_id=cid_123456" in body
        assert "client_secret=csec_987654" in body
        return httpx.Response(
            200,
            text=json.dumps({"access_token": f"tok_runtime_{calls}", "expires_in": 300, "token_type": "Bearer"}),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        t1 = await cache.get_token(
            "https://api.avito.ru/token",
            client_id="cid_123456",
            client_secret="csec_987654",
            allowed_hosts=frozenset({"api.avito.ru"}),
            provider="avito",
            client=client,
        )
        t2 = await cache.get_token(
            "https://api.avito.ru/token",
            client_id="cid_123456",
            client_secret="csec_987654",
            allowed_hosts=frozenset({"api.avito.ru"}),
            provider="avito",
            client=client,
        )
        assert t1 == "tok_runtime_1"
        assert t2 == "tok_runtime_1"
        assert calls == 1
        assert "tok_runtime_1" not in repr(cache)
        assert "csec_987654" not in repr(cache)

        # Advance past safety margin -> refreshes token
        now[0] += 260.0
        t3 = await cache.get_token(
            "https://api.avito.ru/token",
            client_id="cid_123456",
            client_secret="csec_987654",
            allowed_hosts=frozenset({"api.avito.ru"}),
            provider="avito",
            client=client,
        )
        assert t3 == "tok_runtime_2"
        assert calls == 2


@pytest.mark.req("R-OFFICIAL-API-OPTIN.keyless-default")
def test_mode_and_secret_resolution(monkeypatch):
    monkeypatch.delenv("TEST_API_MODE", raising=False)
    monkeypatch.delenv("TEST_API_KEY", raising=False)

    assert resolve_api_mode("auto", "TEST_API_MODE") == "auto"
    assert should_use_official("auto", False, provider="test", env_hint="TEST_API_KEY") is False
    assert should_use_official("web", True, provider="test", env_hint="TEST_API_KEY") is False
    assert should_use_official("auto", True, provider="test", env_hint="TEST_API_KEY") is True
    with pytest.raises(AuthMissingError, match="TEST_API_KEY"):
        should_use_official("official", False, provider="test", env_hint="TEST_API_KEY")

    assert read_secret_env(None, "TEST_API_KEY") == ""
    monkeypatch.setenv("TEST_API_KEY", "from-env")
    assert read_secret_env(None, "TEST_API_KEY") == "from-env"
    monkeypatch.setenv("TEST_API_KEY", "")
    assert read_secret_env(None, "TEST_API_KEY") == ""
    # Disk-loaded settings fallback is forbidden: only runtime os.environ counts.
    monkeypatch.delenv("TEST_API_KEY", raising=False)
    assert read_secret_env("from-dotenv-on-disk", "TEST_API_KEY") == ""

    monkeypatch.setenv("TEST_API_MODE", "OFFICIAL")
    assert resolve_api_mode("auto", "TEST_API_MODE") == "official"
    monkeypatch.setenv("TEST_API_MODE", "bogus")
    with pytest.raises(BadRequestError, match="TEST_API_MODE"):
        resolve_api_mode("auto", "TEST_API_MODE")


@pytest.mark.req("R-OFFICIAL-API-OPTIN.read-only-and-hosts")
async def test_request_json_production_build_client_disables_redirects_and_closes(monkeypatch):
    build_kwargs: dict[str, object] = {}
    closed = False

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.example.ru"
        return httpx.Response(200, json={"ok": True})

    class _TrackedClient(httpx.AsyncClient):
        async def aclose(self) -> None:
            nonlocal closed
            closed = True
            await super().aclose()

    def fake_build_client(**kwargs):
        build_kwargs.update(kwargs)
        return _TrackedClient(
            transport=httpx.MockTransport(handler),
            follow_redirects=bool(kwargs.get("follow_redirects", True)),
        )

    monkeypatch.setattr(official_api_mod, "build_client", fake_build_client)
    resp = await request_json(
        "GET",
        "https://api.example.ru/v1/ping",
        allowed_hosts=ALLOWED,
        provider="example",
    )
    assert resp.data == {"ok": True}
    assert build_kwargs.get("follow_redirects") is False
    assert closed is True


@pytest.mark.req("R-OFFICIAL-API-OPTIN.honest-routing")
def test_bypass_official_forces_web_path():
    with official_api_mod.bypass_official():
        assert should_use_official("official", False, provider="test", env_hint="TEST_API_KEY") is False
        assert should_use_official("official", True, provider="test", env_hint="TEST_API_KEY") is False
    with pytest.raises(AuthMissingError):
        should_use_official("official", False, provider="test", env_hint="TEST_API_KEY")
