"""Offline tests for Yandex Lavka MCP server shell, SmartCaptcha, 429 cooldowns, caching and selfcheck."""

from __future__ import annotations

import copy
import json
import tomllib
from pathlib import Path
from typing import Any

import httpx
import mcp_core
import pytest
from fastmcp.exceptions import ToolError
from lavka_connector import server
from mcp_core.errors import ChallengeRequiredError, NotFoundError, RateLimitedError, raise_tool_error
from mcp_core.pacing import host_cooldowns

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def _load(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _err(exc: ToolError) -> dict[str, Any]:
    return json.loads(str(exc))


@pytest.fixture(autouse=True)
def reset_state(monkeypatch: pytest.MonkeyPatch) -> None:
    server._cache.clear()
    server._invalidate_csrf()
    server._pacer.reset()
    host_cooldowns().clear(server.API_HOST)
    monkeypatch.setattr(server, "_min_gap", 0.0)


@pytest.mark.req("R-LAVKA-CONNECTOR.hosts-and-identity")
async def test_lavka_version_tools_and_docstrings() -> None:
    pyproject = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["version"] == server.SERVER_VERSION == mcp_core.__version__
    tools = await server.mcp.list_tools()
    assert {t.name for t in tools} == {"lavka_search", "lavka_card"}
    for tool in tools:
        desc = tool.description or ""
        assert f"Full field list and error codes: `guide://lavka/{tool.name}`." in desc
        assert tool.annotations is not None
        assert tool.annotations.readOnlyHint is True
        assert tool.annotations.destructiveHint is False


@pytest.mark.req("R-LAVKA-CONNECTOR.transport-cache-selfcheck", "R-CACHE-VALIDATED.recovery")
@pytest.mark.parametrize("kind", ["renamed", "unknown", "partial", "empty", "out_of_stock"])
async def test_lavka_structural_search_recovers_inside_ttl(monkeypatch, kind):
    good = _load("search_milk.json")
    changed = copy.deepcopy(good)
    if kind == "renamed":
        for product in changed["cacheProducts"]:
            product["new_id"] = product.pop("id")
    elif kind == "unknown":
        changed["layoutItems"] = [{"type": "good", "id": "missing"}]
    elif kind == "partial":
        changed["layoutItems"][0].pop("id")
    elif kind == "empty":
        changed["layoutItems"] = []
    else:
        for product in changed["cacheProducts"]:
            product["available"] = False
    replies = [changed, good]

    async def post(url, label, body):
        return replies.pop(0)

    monkeypatch.setattr(server, "_post_json", post)

    async def read():
        return await server.lavka_search(query="молоко", limit=10)

    if kind in {"empty", "out_of_stock"}:
        first = await read()
        assert first.meta.healthy and first.count == (0 if kind == "empty" else 3)
        assert all(item.is_available is False for item in first.items)
        assert (await read()).tier_used == "cache" and len(replies) == 1
        return
    if kind == "partial":
        partial = await read()
        assert partial.count == 2 and not partial.meta.healthy
        assert any(w.startswith("shape_drift:") for w in partial.meta.warnings)
    else:
        with pytest.raises(ToolError) as exc:
            await read()
        assert _err(exc.value)["error"] == "parser_drift"
    repaired = await read()
    assert repaired.meta.healthy and repaired.tier_used == "http_json" and repaired.count == 3
    assert (await read()).tier_used == "cache" and not replies


@pytest.mark.req("R-LAVKA-CONNECTOR.transport-cache-selfcheck", "R-CACHE-VALIDATED.recovery")
@pytest.mark.parametrize("card", [False, True])
async def test_failed_structural_refresh_retains_good_response(monkeypatch, card):
    from mcp_core.offer_context import observe_offers

    good = _load("card_milk.json" if card else "search_milk.json")
    replies = [good, {}]

    async def fetch(*args, **kwargs):
        return replies.pop(0)

    monkeypatch.setattr(server, "_post_json", fetch)

    async def read():
        if card:
            return await server.lavka_card(good["product"]["deepLink"])
        return await server.lavka_search("молоко")

    first = await read()
    assert first.meta.healthy
    with observe_offers(refresh=True), pytest.raises(ToolError) as exc:
        await read()
    assert _err(exc.value)["error"] == "parser_drift"
    assert not replies
    reused = await read()
    assert reused.tier_used == "cache" and reused.meta.healthy
    assert reused.items == first.items if not card else reused.price_rub == first.price_rub


@pytest.mark.req("R-LAVKA-CONNECTOR.transport-cache-selfcheck")
async def test_lavka_search_caches_healthy_and_never_caches_drift(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    async def fake_post(url: str, label: str, body: dict[str, Any]) -> Any:
        nonlocal calls
        calls += 1
        return _load("search_milk.json")

    monkeypatch.setattr(server, "_post_json", fake_post)
    r1 = await server.lavka_search(query="молоко", limit=10)
    r2 = await server.lavka_search(query="молоко", limit=10)
    assert r1.meta.healthy is True and r1.tier_used == "http_json"
    assert r2.meta.healthy is True and r2.tier_used == "cache"
    assert calls == 1

    # Drift payload (missing prices on active items) must flip healthy=False and NOT be cached
    server._cache.clear()
    broken = _load("search_milk.json")
    for p in broken["cacheProducts"]:
        p["currentPrice"] = None
        p["oldPrice"] = None
        p["discountPricing"] = None

    drift_calls = 0

    async def fake_post_drift(url: str, label: str, body: dict[str, Any]) -> Any:
        nonlocal drift_calls
        drift_calls += 1
        return broken if drift_calls == 1 else _load("search_milk.json")

    monkeypatch.setattr(server, "_post_json", fake_post_drift)
    d1 = await server.lavka_search(query="молоко", limit=10)
    assert d1.meta.healthy is False
    d2 = await server.lavka_search(query="молоко", limit=10)
    assert d2.meta.healthy is True and d2.tier_used == "http_json"
    assert drift_calls == 2


@pytest.mark.req("R-LAVKA-CONNECTOR.hosts-and-identity")
async def test_lavka_card_rejects_bad_host_and_id_mismatch(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ToolError) as exc_info:
        await server.lavka_card("https://evil.example/good/moloko-1-liter")
    assert _err(exc_info.value)["error"] == "bad_request"

    with pytest.raises(ToolError) as exc_port:
        await server.lavka_card("https://lavka.yandex.ru:8443/good/moloko-1-liter")
    assert _err(exc_port.value)["error"] == "bad_request"

    # Returned card with mismatched slug raises parser_drift and does not cache
    calls = 0

    async def fake_post(url: str, label: str, body: dict[str, Any]) -> Any:
        nonlocal calls
        calls += 1
        return _load("card_milk.json")

    monkeypatch.setattr(server, "_post_json", fake_post)
    with pytest.raises(ToolError) as exc_mismatch:
        await server.lavka_card("other-product-slug")
    assert _err(exc_mismatch.value)["error"] == "parser_drift"
    assert server._cache.get(f"card:other-product-slug:{server._settings.lat:.4f}:{server._settings.lon:.4f}") is None
    assert calls == 1


@pytest.mark.req("R-LAVKA-CONNECTOR.transport-cache-selfcheck")
async def test_lavka_http_429_cooldown_no_retry_and_smartcaptcha_and_success_clear(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Wire httpx.MockTransport through build_client to test real _post_json / _bootstrap_session behavior!
    bootstrap_html = '<script id="__page_props__-data">{"authProxyCsrfToken":"ap1","csrfToken":"bff1"}</script>'
    post_hits = 0
    mode = {"step": "429"}

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal post_hits
        if request.method == "GET" and request.url.path == "/":
            return httpx.Response(200, text=bootstrap_html, headers={"set-cookie": "lavka__session=anon"})
        post_hits += 1
        if mode["step"] == "429":
            return httpx.Response(429, text="Too Many Requests", headers={"Retry-After": "45"})
        if mode["step"] == "smartcaptcha":
            return httpx.Response(
                403, text="<html><title>Вы не робот?</title></html>", headers={"x-yandex-captcha": "captcha"}
            )
        return httpx.Response(200, json=_load("search_milk.json"))

    def fake_build_client(**kwargs: Any) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), headers=kwargs.get("headers"))

    monkeypatch.setattr(server, "build_client", fake_build_client)

    # 1. HTTP 429 records cooldown (45s), does NOT retry 429, and next call fast-fails without hitting network
    with pytest.raises(ToolError) as e429:
        await server.lavka_search(query="молоко")
    payload_429 = _err(e429.value)
    assert payload_429["error"] == "rate_limited"
    assert payload_429["retry_after_s"] == 45.0
    assert post_hits == 1
    assert server._pacer.consecutive_refusals == 1
    assert host_cooldowns().active(server.API_HOST) is not None

    with pytest.raises(ToolError) as e429_fast:
        await server.lavka_search(query="молоко")
    assert _err(e429_fast.value)["error"] == "rate_limited"
    assert post_hits == 1  # Fast-failed via host_cooldowns!

    # 2. SmartCaptcha raises ChallengeRequiredError(challenge_type="smartcaptcha"), never cached
    host_cooldowns().clear(server.API_HOST)
    mode["step"] = "smartcaptcha"
    with pytest.raises(ToolError) as esc:
        await server.lavka_search(query="молоко")
    sc_payload = _err(esc.value)
    assert sc_payload["error"] == "challenge_required"
    assert sc_payload["challenge_type"] == "smartcaptcha"
    assert server._pacer.consecutive_refusals >= 1

    # 3. Valid 200 clears pacer refusals and host cooldowns
    mode["step"] = "ok"
    ok_resp = await server.lavka_search(query="молоко")
    assert ok_resp.meta.healthy is True
    assert server._pacer.consecutive_refusals == 0
    assert host_cooldowns().active(server.API_HOST) is None


@pytest.mark.req("R-LAVKA-CONNECTOR.transport-cache-selfcheck")
async def test_lavka_selfcheck_bypasses_cache_and_gates_on_price(monkeypatch: pytest.MonkeyPatch) -> None:
    milk_search = _load("search_milk.json")
    milk_card = _load("card_milk.json")
    # Pre-populate warm cache to verify selfcheck bypasses it!
    server._cache.set(f"search:молоко:10:{server._settings.lat:.4f}:{server._settings.lon:.4f}", milk_search)
    live_calls: list[str] = []

    async def fake_post(url: str, label: str, body: dict[str, Any]) -> Any:
        live_calls.append(label)
        if "search" in url:
            return milk_search
        return milk_card

    monkeypatch.setattr(server, "_post_json", fake_post)
    res = await server.lavka_selfcheck()
    assert res.status == "success"
    assert res.healthy is True
    assert res.checks["search"].state == "healthy"
    assert res.checks["card"].state == "healthy"
    assert live_calls == ["lavka_selfcheck.search", "lavka_selfcheck.card"]

    # Price gate triggers drift when all search items lose everyday price
    priceless = copy.deepcopy(milk_search)
    for p in priceless["cacheProducts"]:
        p["currentPrice"] = 0
        p["oldPrice"] = None
        p["discountPricing"] = None

    async def fake_post_priceless(url: str, label: str, body: dict[str, Any]) -> Any:
        return priceless if "search" in url else milk_card

    monkeypatch.setattr(server, "_post_json", fake_post_priceless)
    drift_res = await server.lavka_selfcheck()
    assert drift_res.status == "drift_detected"
    assert drift_res.checks["search"].reason == "no_prices"

    # SmartCaptcha during selfcheck reports inconclusive (not drift)
    async def fake_post_sc(url: str, label: str, body: dict[str, Any]) -> Any:
        raise_tool_error(ChallengeRequiredError("sc", provider="lavka", challenge_type="smartcaptcha"))

    monkeypatch.setattr(server, "_post_json", fake_post_sc)
    sc_res = await server.lavka_selfcheck()
    assert sc_res.status == "inconclusive"
    assert sc_res.checks["search"].reason == "challenge_required"
    _ = NotFoundError, RateLimitedError


@pytest.mark.req("R-LAVKA-CONNECTOR.transport-cache-selfcheck")
async def test_lavka_selfcheck_picks_priced_canary_and_gates_on_health_warnings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    milk_card = _load("card_milk.json")
    mixed_search = {
        "layoutItems": [{"type": "good", "id": "cond-1"}, {"type": "good", "id": "ok-2"}],
        "cacheProducts": [
            {
                "type": "good",
                "id": "cond-1",
                "deepLink": "conditional-only-milk",
                "title": "Условное молоко",
                "available": True,
                "currentPrice": "49",
                "oldPrice": None,
                "discountPricing": {"discountCategory": "discount_for_beginners"},
            },
            {
                "type": "good",
                "id": "ok-2",
                "deepLink": "moloko-25percent-prostokvashino-pasterizovannoe-930-millilitre",
                "title": "Молоко 2,5% Простоквашино",
                "available": True,
                "currentPrice": "105",
            },
        ],
    }
    probed_ids: list[str] = []

    async def fake_post(url: str, label: str, body: dict[str, Any]) -> Any:
        if "search" in url:
            return mixed_search
        probed_ids.append(str(body.get("productId")))
        return milk_card

    monkeypatch.setattr(server, "_post_json", fake_post)
    res = await server.lavka_selfcheck()
    assert res.status == "success"
    assert res.healthy is True
    assert probed_ids == ["moloko-25percent-prostokvashino-pasterizovannoe-930-millilitre"]

    # Search health warning (title-less OOS item) MUST flip selfcheck to drift_detected
    broken_search = copy.deepcopy(mixed_search)
    broken_search["cacheProducts"][0]["title"] = ""
    broken_search["cacheProducts"][0]["available"] = False

    async def fake_post_broken(url: str, label: str, body: dict[str, Any]) -> Any:
        return broken_search if "search" in url else milk_card

    monkeypatch.setattr(server, "_post_json", fake_post_broken)
    dres = await server.lavka_selfcheck()
    assert dres.status == "drift_detected"
    assert dres.checks["search"].state == "drift"


@pytest.mark.req("R-LAVKA-CONNECTOR.transport-cache-selfcheck")
@pytest.mark.parametrize(
    "mode",
    ["unavailable", "malformed", "numeric-guest", "numeric-companion", "numeric-companion-empty-guest", "usable"],
)
async def test_public_mcp_guest_bootstrap(
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    """A real public MCP call over a synthetic transport; never contacts the shop."""
    from fastmcp import Client
    from mcp_core.runtime import install_tool_error_middleware

    monkeypatch.setattr(server.mcp, "middleware", list(server.mcp.middleware))
    install_tool_error_middleware(server.mcp)

    props: dict[str, str | int] = {"csrfToken": "synthetic-bff"}
    if mode != "malformed":
        props["authProxyCsrfToken"] = "synthetic-guest"
    if mode in ("unavailable", "numeric-companion-empty-guest"):
        props["authProxyCsrfToken"] = ""
    if mode == "numeric-guest":
        props["authProxyCsrfToken"] = 12345
    if mode in ("numeric-companion", "numeric-companion-empty-guest"):
        props["csrfToken"] = 23456
    methods: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        methods.append(request.method)
        if request.method == "GET":
            html = '<script id="__page_props__-data">' + json.dumps(props) + "</script>"
            return httpx.Response(200, text=html)
        assert request.method == "POST"
        return httpx.Response(200, json=_load("search_milk.json"))

    def build_mock(**kwargs: Any) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), headers=kwargs.get("headers"))

    monkeypatch.setattr(server, "build_client", build_mock)
    async with Client(server.mcp) as client:
        result = await client.call_tool("lavka_search", {"query": "milk", "limit": 1}, raise_on_error=False)
    if mode == "usable":
        assert not result.is_error
        assert result.structured_content["_meta"]["healthy"] is True
        assert result.structured_content["items"][0]["price_rub"] > 0
        assert methods == ["GET", "POST"]
        return

    assert result.is_error
    payload = json.loads(result.content[0].text)
    assert payload["error"] == ("auth_missing" if mode == "unavailable" else "parser_drift")
    assert "status_code" not in payload
    assert "synthetic-bff" not in result.content[0].text
    assert methods == ["GET"]
    if mode == "unavailable":
        assert payload["retryable"] is False
        assert payload["next_step"] == (
            "Anonymous catalog access is unavailable; do not log in or supply credentials; use another source."
        )
        check = await server.lavka_selfcheck()
        assert check.status == "inconclusive" and check.healthy is None
        assert check.checks["search"].reason == "not_authenticated"
        assert check.checks["card"].reason == "upstream_prerequisite_unavailable"
        assert methods == ["GET", "GET"]
        async with Client(server.mcp) as client:
            card = await client.call_tool("lavka_card", {"product_id_or_url": "test-milk"}, raise_on_error=False)
        assert card.is_error and json.loads(card.content[0].text)["error"] == "auth_missing"
        assert methods == ["GET", "GET", "GET"]


@pytest.mark.req("R-LAVKA-CONNECTOR.transport-cache-selfcheck")
async def test_public_mcp_guides_document_guest_bootstrap() -> None:
    from fastmcp import Client

    async with Client(server.mcp) as client:
        for tool in ("lavka_search", "lavka_card"):
            guide = (await client.read_resource(f"guide://lavka/{tool}"))[0].text
            assert "auth_missing" in guide and "before requesting the catalog" in guide
            assert "mistyped bootstrap fields" in guide
