"""Offline tests for the Eldorado MCP server shell, errors, caching and selfcheck."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path
from typing import Any

import httpx
import mcp_core
import pytest
from eldorado_connector import server
from fastmcp.exceptions import ToolError
from mcp_core.errors import RateLimitedError, TransportDownError, raise_tool_error
from mcp_core.pacing import host_cooldowns

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def _raw(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _error_payload(err: ToolError) -> dict[str, Any]:
    return json.loads(str(err))


@pytest.fixture(autouse=True)
def reset_state(monkeypatch: pytest.MonkeyPatch) -> None:
    server._cache.clear()
    host_cooldowns().reset()
    monkeypatch.setattr(server._limiter, "min_gap_s", 0.0)


def _stub_fetch_text(monkeypatch: pytest.MonkeyPatch, routes: dict[str, Any]) -> list[str]:
    """Fake only the outbound HTTP boundary (_fetch_text) so decoding, parsing & validation run for real."""
    calls: list[str] = []

    async def fake_fetch(url: str, label: str, *, allow_404: bool = False) -> tuple[int, str]:
        calls.append(url)
        for needle, response in routes.items():
            if needle in url:
                if callable(response):
                    return response(url, allow_404)
                if isinstance(response, Exception):
                    raise response
                return response
        raise AssertionError(f"unexpected URL requested: {url}")

    monkeypatch.setattr(server, "_fetch_text", fake_fetch)
    return calls


# START_BLOCK_CONTRACT_TESTS
def test_version_matches_pyproject() -> None:
    pyproject = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["version"] == server.SERVER_VERSION == mcp_core.__version__


async def test_registered_tools_and_docstrings_match_contract() -> None:
    tools = await server.mcp.list_tools()
    names = {tool.name for tool in tools}
    assert names == {"eldorado_search", "eldorado_card"}
    for tool in tools:
        desc = tool.description or ""
        assert len(desc) <= 1600
        assert f"Full field list and error codes: `guide://eldorado/{tool.name}`." in desc
        assert "## Return Format" not in desc
        assert "## Error Format" not in desc
        assert tool.annotations is not None
        assert tool.annotations.readOnlyHint is True
        assert tool.annotations.destructiveHint is False
        for param_name, prop in tool.parameters.get("properties", {}).items():
            assert isinstance(prop.get("description"), str) and prop["description"].strip(), (
                f"{tool.name}.{param_name} missing description"
            )


# END_BLOCK_CONTRACT_TESTS


# START_BLOCK_SEARCH_TESTS
async def test_eldorado_search_returns_real_fixture_offers_and_caches(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _stub_fetch_text(monkeypatch, {"/search.data": (200, _raw("search_data.json"))})

    first = await server.eldorado_search(query="dyson v15", limit=5)
    assert first.status == "success"
    assert first.tier_used == "http_data"
    assert first.meta.healthy is True
    assert first.meta.cached is False
    assert first.meta.extraction == "single_fetch"
    assert first.total_available == 7
    assert first.count == 5
    assert first.items[0].product_id == "400444019"
    assert first.items[0].price_rub == 111848.0
    assert first.items[0].old_price_rub == 199999.0
    assert first.items[0].bonus_rubles == 5592
    assert len(calls) == 1

    second = await server.eldorado_search(query="dyson v15", limit=5)
    assert second.tier_used == "cache"
    assert second.meta.cached is True
    assert second.count == 5
    assert len(calls) == 1


async def test_eldorado_search_empty_results_stay_healthy(monkeypatch: pytest.MonkeyPatch) -> None:
    empty_arr = json.dumps(
        [
            {"_1": 2},
            "ui/pages/Search/Search",
            {"_3": 4},
            "data",
            {"_5": 6},
            "initialListingChunk",
            {"_7": 8, "_9": 10},
            "total",
            0,
            "items",
            [],
        ]
    )
    _stub_fetch_text(monkeypatch, {"/search.data": (200, empty_arr)})

    res = await server.eldorado_search(query="zzxqwkj987654")
    assert res.count == 0
    assert res.total_available == 0
    assert res.items == []
    assert res.meta.healthy is True
    assert any(w.startswith("info:no_results") for w in res.meta.warnings)


async def test_eldorado_search_rejects_whitespace_query() -> None:
    with pytest.raises(ToolError) as excinfo:
        await server.eldorado_search(query="   ")
    assert _error_payload(excinfo.value)["error"] == "bad_request"


async def test_eldorado_search_raises_parser_drift_on_unreadable_body(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_fetch_text(monkeypatch, {"/search.data": (200, "<html>unexpected</html>")})

    with pytest.raises(ToolError) as excinfo:
        await server.eldorado_search(query="ноутбук")
    assert _error_payload(excinfo.value)["error"] == "parser_drift"


async def test_eldorado_search_does_not_cache_unpriced_and_recovers(monkeypatch: pytest.MonkeyPatch) -> None:
    """R-CACHE-VALIDATED: an unhealthy unpriced search must never poison _cache."""
    unpriced_arr = json.dumps(
        [
            {"_1": 2},
            "ui/pages/Search/Search",
            {"_3": 4},
            "data",
            {"_5": 6},
            "initialListingChunk",
            {"_7": 8, "_9": 10},
            "total",
            1,
            "items",
            [11],
            {"_12": 13, "_14": 15, "_16": 17},
            "skuId",
            400444019,
            "title",
            "Товар без цены",
            "customerPrice",
            0,
        ]
    )
    responses = iter([(200, unpriced_arr), (200, _raw("search_data.json"))])
    calls = _stub_fetch_text(monkeypatch, {"/search.data": lambda *_a: next(responses)})

    bad = await server.eldorado_search(query="dyson v15", limit=5)
    assert bad.meta.healthy is False
    assert any("no_prices_on_page" in w for w in bad.meta.warnings)
    assert all(it.price_rub is None for it in bad.items)

    recovered = await server.eldorado_search(query="dyson v15", limit=5)
    assert recovered.meta.healthy is True
    assert recovered.tier_used == "http_data"
    assert recovered.meta.cached is False
    assert recovered.items[0].price_rub == 111848.0
    assert len(calls) == 2


# END_BLOCK_SEARCH_TESTS


# START_BLOCK_CARD_TESTS
async def test_eldorado_card_parses_real_fixture_and_caches(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _stub_fetch_text(monkeypatch, {"/products/400451018.data": (200, _raw("card_data.json"))})

    card = await server.eldorado_card(product_url="https://www.eldorado.ru/products/400451018")
    assert card.product_id == "400451018"
    assert card.title == "Пылесос ручной Dyson V15 Detect Gold Absolute"
    assert card.price_rub == 104086.0
    assert card.old_price_rub == 147777.0
    assert card.bonus_rubles == 5204
    assert card.is_available is True
    assert len(card.reviews) >= 3
    assert card.meta.healthy is True
    assert len(calls) == 1

    cached_card = await server.eldorado_card(product_url="400451018")
    assert cached_card.tier_used == "cache"
    assert cached_card.meta.cached is True
    assert len(calls) == 1


async def test_eldorado_card_rejects_off_host_and_legacy_urls() -> None:
    for bad in (
        "https://evil.example/products/400451018",
        "https://www.eldorado.ru/cat/detail/pylesos-dyson/",
    ):
        with pytest.raises(ToolError) as excinfo:
            await server.eldorado_card(product_url=bad)
        assert _error_payload(excinfo.value)["error"] == "bad_request"


async def test_eldorado_card_maps_404_to_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    nf_arr = json.dumps(
        [
            {"_1": 2},
            "ui/pages/ProductPage/ProductPage",
            {"_3": 4},
            "error",
            ["ErrorResponse", 5, 6, 7],
            "Not Found",
            404,
            "",
        ]
    )
    _stub_fetch_text(monkeypatch, {"/products/999999999999.data": (404, nf_arr)})

    with pytest.raises(ToolError) as excinfo:
        await server.eldorado_card(product_url="999999999999")
    payload = _error_payload(excinfo.value)
    assert payload["error"] == "not_found"
    assert payload["retryable"] is False


async def test_eldorado_card_does_not_cache_unpriced_in_stock_and_recovers(monkeypatch: pytest.MonkeyPatch) -> None:
    """R-CACHE-VALIDATED: an in-stock card missing its price must not enter _cache."""
    unpriced_card_arr = json.dumps(
        [
            {"_1": 2},
            "ui/pages/ProductPage/ProductPage",
            {"_3": 4},
            "data",
            {"_5": 6, "_7": 8, "_9": 10},
            "product",
            {"_11": 12, "_13": 14, "_15": 16},
            "summary",
            {"_17": 18, "_19": 20, "_13": 14},
            "priceBlock",
            {"_21": 22},
            "sku_id",
            400451018,
            "name",
            "Пылесос ручной Dyson V15 Detect Gold Absolute",
            "customer_price",
            0,
            "isOutOfStock",
            False,
            "leftoversQuantity",
            1,
            "priceLabel",
            "",
        ]
    )
    responses = iter([(200, unpriced_card_arr), (200, _raw("card_data.json"))])
    calls = _stub_fetch_text(monkeypatch, {"/products/400451018.data": lambda *_a: next(responses)})

    bad = await server.eldorado_card(product_url="400451018")
    assert bad.is_available is True
    assert bad.price_rub is None
    assert bad.meta.healthy is False

    recovered = await server.eldorado_card(product_url="400451018")
    assert recovered.meta.healthy is True
    assert recovered.tier_used == "http_data"
    assert recovered.meta.cached is False
    assert recovered.price_rub == 104086.0
    assert len(calls) == 2


# END_BLOCK_CARD_TESTS


# START_BLOCK_TRANSPORT_ERROR_TESTS
async def test_fetch_text_classifies_http_statuses_without_retrying_429(monkeypatch: pytest.MonkeyPatch) -> None:
    seen_429 = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal seen_429
        if "rate" in str(request.url):
            seen_429 += 1
            return httpx.Response(429, text="Too Many Requests")
        if "missing" in str(request.url):
            return httpx.Response(404, text="not found")
        if "empty" in str(request.url):
            return httpx.Response(200, text="   ")
        return httpx.Response(403, text="blocked")

    monkeypatch.setattr(
        server,
        "build_client",
        lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(handler), headers=kwargs.get("headers")),
    )

    with pytest.raises(ToolError) as exc_429:
        await server._fetch_text("https://www.eldorado.ru/rate", "test")
    assert _error_payload(exc_429.value)["error"] == "rate_limited"
    assert seen_429 == 1

    with pytest.raises(ToolError) as exc_404:
        await server._fetch_text("https://www.eldorado.ru/missing", "test")
    assert _error_payload(exc_404.value)["error"] == "not_found"

    with pytest.raises(ToolError) as exc_empty:
        await server._fetch_text("https://www.eldorado.ru/empty", "test")
    assert _error_payload(exc_empty.value)["error"] == "transport_down"

    with pytest.raises(ToolError) as exc_403:
        await server._fetch_text("https://www.eldorado.ru/blocked", "test")
    assert _error_payload(exc_403.value)["error"] == "transport_down"


# END_BLOCK_TRANSPORT_ERROR_TESTS


# START_BLOCK_SELFCHECK_TESTS
@pytest.mark.req("R-ELDORADO-CONNECTOR.errors-cache-selfcheck")
async def test_product_route_smoke_does_not_certify_another_sku(monkeypatch: pytest.MonkeyPatch) -> None:
    # The first search SKU differs from the captured card. This is a shape probe, not an offer receipt.
    _stub_fetch_text(
        monkeypatch,
        {
            "/search.data": (200, _raw("search_data.json")),
            "/products/400444019.data": (200, _raw("card_data.json")),
        },
    )
    result = await server.eldorado_selfcheck()
    assert any("different SKU" in note for note in result.checks["card"].notes)
    assert len(server._cache) == 0
    with pytest.raises(ToolError) as caught:
        await server.eldorado_card(product_url="400444019")
    assert _error_payload(caught.value)["error"] == "parser_drift"
    assert len(server._cache) == 0


@pytest.mark.req("R-ELDORADO-CONNECTOR", "R-ELDORADO-CONNECTOR.errors-cache-selfcheck")
async def test_eldorado_selfcheck_tri_state(monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. Healthy (chains first live search SKU 400444019 -> card)
    _stub_fetch_text(
        monkeypatch,
        {
            "/search.data": (200, _raw("search_data.json")),
            "/products/400444019.data": (200, _raw("card_data.json")),
        },
    )
    ok = await server.eldorado_selfcheck()
    assert ok.status == "success"
    assert ok.healthy is True
    assert ok.checks["search"].state == "healthy"
    assert ok.checks["card"].state == "healthy"

    # 2. Drift (unpriced search items trigger price_gate -> drift, never healthy)
    unpriced_arr = json.dumps(
        [
            {"_1": 2},
            "ui/pages/Search/Search",
            {"_3": 4},
            "data",
            {"_5": 6},
            "initialListingChunk",
            {"_7": 8, "_9": 10},
            "total",
            1,
            "items",
            [11],
            {"_12": 13, "_14": 15, "_16": 17},
            "skuId",
            400444019,
            "title",
            "Товар без цены",
            "customerPrice",
            0,
        ]
    )
    _stub_fetch_text(
        monkeypatch,
        {
            "/search.data": (200, unpriced_arr),
            "/products/400444019.data": (200, _raw("card_data.json")),
        },
    )
    drift = await server.eldorado_selfcheck()
    assert drift.status == "drift_detected"
    assert drift.healthy is False
    assert drift.checks["search"].state == "drift"

    # 3. Inconclusive (429 / transport block is NEVER drift)
    def raise_rl(*_args: Any) -> Any:
        raise_tool_error(RateLimitedError("eldorado"))

    _stub_fetch_text(monkeypatch, {"/search.data": raise_rl})
    inc = await server.eldorado_selfcheck()
    assert inc.status == "inconclusive"
    assert inc.checks["search"].state == "inconclusive"
    assert inc.checks["card"].state == "inconclusive"

    def raise_down(*_args: Any) -> Any:
        raise_tool_error(TransportDownError("upstream 503", provider="eldorado", status_code=503))

    _stub_fetch_text(monkeypatch, {"/search.data": raise_down})
    inc2 = await server.eldorado_selfcheck()
    assert inc2.status == "inconclusive"


@pytest.mark.req("R-ELDORADO-CONNECTOR", "R-ELDORADO-CONNECTOR.errors-cache-selfcheck")
async def test_fetch_text_timeout_maps_to_upstream_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("upstream slow", request=request)

    monkeypatch.setattr(
        server,
        "build_client",
        lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(handler), headers=kwargs.get("headers")),
    )
    monkeypatch.setattr(server._settings, "net_retries", 0)
    with pytest.raises(ToolError) as exc:
        await server._fetch_text("https://www.eldorado.ru/search.data?q=test", "eldorado_search")
    assert _error_payload(exc.value)["error"] == "timeout"


@pytest.mark.req("R-SELFCHECK-GATES-PRICE", "R-ELDORADO-CONNECTOR.errors-cache-selfcheck")
async def test_eldorado_selfcheck_gates_priceless_card_and_validation_warnings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Priceless in-stock card derived from the real fixture must report drift (no_prices), never healthy.
    priceless_card = (
        _raw("card_data.json")
        .replace('"104\u00a0086 ₽"', '""')
        .replace("104086", "0")
        .replace('"147\u00a0777 ₽"', '""')
        .replace("147777", "0")
    )
    _stub_fetch_text(
        monkeypatch,
        {
            "/search.data": (200, _raw("search_data.json")),
            "/products/400444019.data": (200, priceless_card),
        },
    )
    res = await server.eldorado_selfcheck()
    assert res.status == "drift_detected"
    assert res.checks["search"].state == "healthy"
    assert res.checks["card"].state == "drift"
    assert res.checks["card"].reason == "no_prices"


# END_BLOCK_SELFCHECK_TESTS
