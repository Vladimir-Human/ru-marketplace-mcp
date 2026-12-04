"""Offline tests for the M.Video MCP server shell, errors, caching and selfcheck."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path
from typing import Any

import httpx
import mcp_core
import pytest
from fastmcp.exceptions import ToolError
from mcp_core.errors import NotFoundError, RateLimitedError, TransportDownError, raise_tool_error
from mcp_core.pacing import host_cooldowns
from mvideo_connector import server

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def _load(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _error_payload(err: ToolError) -> dict[str, Any]:
    return json.loads(str(err))


@pytest.fixture(autouse=True)
def reset_state(monkeypatch: pytest.MonkeyPatch) -> None:
    server._cache.clear()
    host_cooldowns().reset()
    monkeypatch.setattr(server._limiter, "min_gap_s", 0.0)


def _stub_request_json(monkeypatch: pytest.MonkeyPatch, routes: dict[str, Any]) -> list[tuple[str, str]]:
    """Fake only the outbound HTTP boundary (_request_json) so all parsing/validation runs."""
    calls: list[tuple[str, str]] = []

    async def fake_request(
        method: str,
        url: str,
        label: str,
        *,
        json_payload: dict[str, Any] | None = None,
        referer: str = "",
    ) -> Any:
        calls.append((method, url))
        for needle, response in routes.items():
            if needle in url:
                if callable(response):
                    return response(method, url, json_payload)
                if isinstance(response, Exception):
                    raise response
                return response
        raise AssertionError(f"unexpected URL requested: {method} {url}")

    monkeypatch.setattr(server, "_request_json", fake_request)
    return calls


# START_BLOCK_CONTRACT_TESTS
def test_version_matches_pyproject() -> None:
    pyproject = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["version"] == server.SERVER_VERSION == mcp_core.__version__


async def test_registered_tools_and_docstrings_match_contract() -> None:
    tools = await server.mcp.list_tools()
    names = {tool.name for tool in tools}
    assert names == {"mvideo_search", "mvideo_card"}
    for tool in tools:
        desc = tool.description or ""
        assert len(desc) <= 1600
        assert f"Full field list and error codes: `guide://mvideo/{tool.name}`." in desc
        assert "## Return Format" not in desc
        assert "## Error Format" not in desc
        assert tool.annotations is not None
        assert tool.annotations.readOnlyHint is True
        assert tool.annotations.destructiveHint is False
        for param_name, prop in tool.parameters.get("properties", {}).items():
            assert isinstance(prop.get("description"), str) and prop["description"].strip(), (
                f"{tool.name}.{param_name} missing description"
            )


def test_anonymous_cookie_header_contains_required_seven_cookies() -> None:
    header = server._anonymous_cookie_header()
    for key in (
        "MVID_CITY_ID=",
        "MVID_REGION_ID=",
        "MVID_REGION_SHOP=",
        "MVID_TIMEZONE_OFFSET=",
        "bIPs=",
        "JSESSIONID=",
        "MVID_GUEST_ID=",
    ):
        assert key in header


# END_BLOCK_CONTRACT_TESTS


# START_BLOCK_SEARCH_TESTS
async def test_mvideo_search_returns_real_fixture_offers_and_caches(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _stub_request_json(
        monkeypatch,
        {
            "/bff/products/v2/search": _load("search_ids.json"),
            "/bff/product-details/list": _load("details_list.json"),
            "/bff/products/prices": _load("prices.json"),
        },
    )

    first = await server.mvideo_search(query="ноутбук", limit=12, offset=0)
    assert first.status == "success"
    assert first.tier_used == "http_bff"
    assert first.meta.healthy is True
    assert first.meta.cached is False
    assert first.total_available == 33062
    assert first.count == 3
    assert first.items[0].price_rub == 69999.0
    assert first.items[0].old_price_rub == 79999.0
    assert first.items[0].bonus_rubles == 3500
    assert first.items[1].old_price_rub is None
    assert len(calls) == 3

    second = await server.mvideo_search(query="ноутбук", limit=12, offset=0)
    assert second.tier_used == "cache"
    assert second.meta.cached is True
    assert second.count == 3
    assert len(calls) == 3  # no new network calls on cache hit


async def test_mvideo_search_empty_results_stay_healthy(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_request_json(
        monkeypatch,
        {"/bff/products/v2/search": {"success": True, "messages": [], "body": {"total": 0, "products": []}}},
    )

    res = await server.mvideo_search(query="zzxqwkj987654")
    assert res.count == 0
    assert res.total_available == 0
    assert res.items == []
    assert res.meta.healthy is True
    assert any(w.startswith("info:no_results") for w in res.meta.warnings)


async def test_mvideo_search_offset_past_total_returns_honest_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_request_json(
        monkeypatch,
        {"/bff/products/v2/search": {"success": True, "messages": [], "body": {"total": 58, "products": []}}},
    )

    res = await server.mvideo_search(query="dyson v15", limit=12, offset=60)
    assert res.count == 0
    assert res.total_available == 58
    assert res.offset == 60
    assert res.items == []
    assert res.meta.healthy is True
    assert any(w.startswith("info:no_results") for w in res.meta.warnings)


async def test_mvideo_search_rejects_whitespace_query() -> None:
    with pytest.raises(ToolError) as excinfo:
        await server.mvideo_search(query="   ")
    assert _error_payload(excinfo.value)["error"] == "bad_request"


async def test_mvideo_search_raises_parser_drift_on_broken_envelope(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_request_json(monkeypatch, {"/bff/products/v2/search": {"unexpected": True}})

    with pytest.raises(ToolError) as excinfo:
        await server.mvideo_search(query="ноутбук")
    assert _error_payload(excinfo.value)["error"] == "parser_drift"


async def test_mvideo_search_flags_unpriced_page_and_does_not_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _stub_request_json(
        monkeypatch,
        {
            "/bff/products/v2/search": _load("search_ids.json"),
            "/bff/product-details/list": _load("details_list.json"),
            "/bff/products/prices": {"success": True, "body": {"materialPrices": []}},
        },
    )

    res = await server.mvideo_search(query="ноутбук")
    assert res.meta.healthy is False
    assert any("no_prices_on_page" in w for w in res.meta.warnings)
    assert all(it.price_rub is None for it in res.items)
    # Unhealthy responses must never be cached (R-CACHE-VALIDATED)
    await server.mvideo_search(query="ноутбук")
    assert len(calls) == 6


# END_BLOCK_SEARCH_TESTS


# START_BLOCK_CARD_TESTS
async def test_mvideo_card_parses_real_fixture_and_caches(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _stub_request_json(
        monkeypatch,
        {
            "/bff/product-details?productId=400839571": _load("card.json"),
            "/bff/products/prices?productIds=400839571": _load("prices.json"),
        },
    )

    card = await server.mvideo_card(product_url="https://www.mvideo.ru/products/noutbuk-400839571")
    assert card.product_id == "400839571"
    assert card.title == "Ноутбук H-book 14 IPK4 (T54E4WО)"
    assert card.price_rub == 69999.0
    assert card.old_price_rub == 79999.0
    assert card.bonus_rubles == 3500
    assert card.is_available is True
    assert card.meta.healthy is True
    assert len(calls) == 2

    cached_card = await server.mvideo_card(product_url="400839571")
    assert cached_card.tier_used == "cache"
    assert cached_card.meta.cached is True
    assert len(calls) == 2


async def test_mvideo_card_rejects_off_host_url() -> None:
    with pytest.raises(ToolError) as excinfo:
        await server.mvideo_card(product_url="https://evil.example/products/400839571")
    assert _error_payload(excinfo.value)["error"] == "bad_request"


async def test_mvideo_card_maps_404_to_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    def raise_404(*_args: Any) -> Any:
        raise_tool_error(NotFoundError("not found", provider="mvideo"))

    _stub_request_json(monkeypatch, {"/bff/product-details": raise_404})
    with pytest.raises(ToolError) as excinfo:
        await server.mvideo_card(product_url="999999999999")
    payload = _error_payload(excinfo.value)
    assert payload["error"] == "not_found"
    assert payload["retryable"] is False


async def test_mvideo_card_does_not_cache_unpriced_in_stock_and_recovers(monkeypatch: pytest.MonkeyPatch) -> None:
    """R-CACHE-VALIDATED: an in-stock M.Video card with missing prices must not enter _cache."""
    price_responses = iter([{"success": True, "body": {"materialPrices": []}}, _load("prices.json")])
    calls = _stub_request_json(
        monkeypatch,
        {
            "/bff/product-details?productId=400839571": _load("card.json"),
            "/bff/products/prices?productIds=400839571": lambda *_a: next(price_responses),
        },
    )

    bad = await server.mvideo_card(product_url="400839571")
    assert bad.is_available is True
    assert bad.price_rub is None
    assert bad.meta.healthy is False

    recovered = await server.mvideo_card(product_url="400839571")
    assert recovered.meta.healthy is True
    assert recovered.tier_used == "http_bff"
    assert recovered.meta.cached is False
    assert recovered.price_rub == 69999.0
    assert len(calls) == 4


# END_BLOCK_CARD_TESTS


# START_BLOCK_TRANSPORT_ERROR_TESTS
async def test_request_json_classifies_http_statuses_without_retrying_429(monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercise real _request_json error mapping via httpx.MockTransport (no real network)."""
    seen_429 = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal seen_429
        if "rate" in str(request.url):
            seen_429 += 1
            return httpx.Response(429, text="Too Many Requests")
        if "missing" in str(request.url):
            return httpx.Response(404, json={"statusCode": 404})
        if "badjson" in str(request.url):
            return httpx.Response(200, text="<html>not json</html>")
        return httpx.Response(400, json={"errors": ["cookie missing"]})

    monkeypatch.setattr(
        server,
        "build_client",
        lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(handler), headers=kwargs.get("headers")),
    )

    with pytest.raises(ToolError) as exc_429:
        await server._request_json("GET", "https://www.mvideo.ru/bff/rate", "test")
    assert _error_payload(exc_429.value)["error"] == "rate_limited"
    assert seen_429 == 1  # 429 must NEVER be retried

    with pytest.raises(ToolError) as exc_404:
        await server._request_json("GET", "https://www.mvideo.ru/bff/missing", "test")
    assert _error_payload(exc_404.value)["error"] == "not_found"

    with pytest.raises(ToolError) as exc_badjson:
        await server._request_json("GET", "https://www.mvideo.ru/bff/badjson", "test")
    assert _error_payload(exc_badjson.value)["error"] == "parser_drift"

    with pytest.raises(ToolError) as exc_400:
        await server._request_json("GET", "https://www.mvideo.ru/bff/bad400", "test")
    assert _error_payload(exc_400.value)["error"] == "transport_down"


# END_BLOCK_TRANSPORT_ERROR_TESTS


# START_BLOCK_SELFCHECK_TESTS
@pytest.mark.req("R-MVIDEO-CONNECTOR", "R-MVIDEO-CONNECTOR.errors-cache-selfcheck")
async def test_mvideo_selfcheck_tri_state(monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. Healthy (chains live search SKU -> card)
    _stub_request_json(
        monkeypatch,
        {
            "/bff/products/v2/search": _load("search_ids.json"),
            "/bff/product-details/list": _load("details_list.json"),
            "/bff/products/prices": _load("prices.json"),
            "/bff/product-details?productId=400839571": _load("card.json"),
        },
    )
    ok = await server.mvideo_selfcheck()
    assert ok.status == "success"
    assert ok.healthy is True
    assert ok.checks["search"].state == "healthy"
    assert ok.checks["card"].state == "healthy"

    # 2. Drift (prices vanished -> price_gate triggers drift, never healthy)
    _stub_request_json(
        monkeypatch,
        {
            "/bff/products/v2/search": _load("search_ids.json"),
            "/bff/product-details/list": _load("details_list.json"),
            "/bff/products/prices": {"success": True, "body": {"materialPrices": []}},
            "/bff/product-details?productId=400839571": _load("card.json"),
        },
    )
    drift = await server.mvideo_selfcheck()
    assert drift.status == "drift_detected"
    assert drift.healthy is False
    assert drift.checks["search"].state == "drift"

    # 3. Inconclusive (transport / 429 block is NEVER drift)
    def raise_rl(*_args: Any) -> Any:
        raise_tool_error(RateLimitedError("mvideo"))

    _stub_request_json(monkeypatch, {"/bff/products/v2/search": raise_rl})
    inc = await server.mvideo_selfcheck()
    assert inc.status == "inconclusive"
    assert inc.checks["search"].state == "inconclusive"
    assert inc.checks["card"].state == "inconclusive"

    def raise_down(*_args: Any) -> Any:
        raise_tool_error(TransportDownError("upstream 503", provider="mvideo", status_code=503))

    _stub_request_json(monkeypatch, {"/bff/products/v2/search": raise_down})
    inc2 = await server.mvideo_selfcheck()
    assert inc2.status == "inconclusive"


@pytest.mark.req("R-MVIDEO-CONNECTOR.errors-cache-selfcheck", "R-CACHE-AND-FAULT-ISOLATION.cooldown-propagation")
async def test_request_json_timeout_and_host_cooldown_propagation(monkeypatch: pytest.MonkeyPatch) -> None:
    hits = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal hits
        hits += 1
        if "timeout" in str(request.url):
            raise httpx.ReadTimeout("mvideo timeout", request=request)
        return httpx.Response(429, text="Too Many Requests", headers={"Retry-After": "45"})

    monkeypatch.setattr(
        server,
        "build_client",
        lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(handler), headers=kwargs.get("headers")),
    )
    monkeypatch.setattr(server._settings, "net_retries", 0)

    with pytest.raises(ToolError) as to_exc:
        await server._request_json("GET", "https://www.mvideo.ru/bff/timeout", "mvideo_search")
    assert _error_payload(to_exc.value)["error"] == "timeout"

    hits = 0
    with pytest.raises(ToolError) as rl1:
        await server._request_json("GET", "https://www.mvideo.ru/bff/rate", "mvideo_search")
    assert _error_payload(rl1.value)["error"] == "rate_limited"
    assert hits == 1

    with pytest.raises(ToolError) as rl2:
        await server._request_json("GET", "https://www.mvideo.ru/bff/next", "mvideo_search")
    assert _error_payload(rl2.value)["error"] == "rate_limited"
    assert hits == 1, "active HostCooldowns window must fast-fail without hitting upstream"


@pytest.mark.req("R-SELFCHECK-GATES-PRICE", "R-MVIDEO-CONNECTOR.errors-cache-selfcheck")
async def test_mvideo_selfcheck_gates_priceless_card(monkeypatch: pytest.MonkeyPatch) -> None:
    prices_empty = {"success": True, "body": {"materialPrices": []}}

    def route_prices(method: str, url: str, _body: Any) -> Any:
        # Return priced search batch, then unpriced single-SKU card price call.
        if "," in url:
            return _load("prices.json")
        return prices_empty

    _stub_request_json(
        monkeypatch,
        {
            "/bff/products/v2/search": _load("search_ids.json"),
            "/bff/product-details/list": _load("details_list.json"),
            "/bff/products/prices": route_prices,
            "/bff/product-details?productId=400839571": _load("card.json"),
        },
    )
    res = await server.mvideo_selfcheck()
    assert res.status == "drift_detected"
    assert res.checks["search"].state == "healthy"
    assert res.checks["card"].state == "drift"
    assert res.checks["card"].reason == "no_prices"


# END_BLOCK_SELFCHECK_TESTS
