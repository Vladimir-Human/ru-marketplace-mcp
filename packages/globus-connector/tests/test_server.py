"""Offline tests for Globus MCP server tools, error classification, validated cache, cooldowns and selfcheck."""

from __future__ import annotations

import copy
import json
import pathlib
from typing import Any

import httpx
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from globus_connector import parser, server
from mcp_core.cache import TTLCache
from mcp_core.pacing import host_cooldowns
from mcp_core.transport.http_tier import BodyTooLargeError, RateLimiter

FIXTURES = pathlib.Path(__file__).resolve().parent / "fixtures"


def _read_fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


@pytest.fixture(autouse=True)
def _reset_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "_cache", TTLCache(ttl_s=120.0, max_entries=64))
    monkeypatch.setattr(server, "_limiter", RateLimiter(min_gap_s=0.0))
    host_cooldowns().clear("www.globus.ru")


# ---------------------------------------------------------------------------
# MCP surface, annotations, docstrings & guide pointer conformance
# ---------------------------------------------------------------------------


async def test_mcp_tool_surface_annotations_and_guides() -> None:
    async with Client(server.mcp) as client:
        tools = await client.list_tools()
    names = {t.name for t in tools}
    assert names == {"globus_search", "globus_card"}
    assert "globus_selfcheck" not in names  # CLI-only canary

    for tool in tools:
        assert isinstance(tool.title, str) and tool.title.strip()
        assert tool.annotations is not None
        assert tool.annotations.title is None
        assert tool.annotations.readOnlyHint is True
        assert tool.annotations.destructiveHint is False
        assert tool.annotations.idempotentHint is True
        assert tool.annotations.openWorldHint is True
        desc = tool.description or ""
        assert len(desc) <= 1_600
        assert "## Return Format" not in desc
        assert "## Error Format" not in desc
        assert f"Full field list and error codes: `guide://globus/{tool.name}`." in desc
        for pname, prop in tool.input_schema.get("properties", {}).items():
            assert isinstance(prop.get("description"), str) and prop["description"].strip(), pname


# ---------------------------------------------------------------------------
# Foreign URL & invalid input rejection BEFORE transport (R-NAV-HOSTS.invariant)
# ---------------------------------------------------------------------------


@pytest.mark.req("R-GLOBUS-CONNECTOR.isolation", "R-NAV-HOSTS.invariant")
@pytest.mark.parametrize(
    "bad_input",
    [
        "https://example.com/products/moloko-713696_ST",
        "https://www.globus.ru@example.com/products/moloko-713696_ST",
        "http://127.0.0.1:9222/json/version",
        "file:///c:/windows/win.ini",
        "ftp://www.globus.ru/products/moloko-713696_ST",
        "//www.globus.ru/products/moloko-713696_ST",
        "https://www.globus.ru/search?q=milk",
        "https://www.globus.ru/products/../personal",
        "00000_ST",
    ],
)
async def test_card_rejects_foreign_and_malformed_before_transport(
    bad_input: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    called = False

    async def fail_transport(*args: Any, **kwargs: Any) -> tuple[int, str]:
        nonlocal called
        called = True
        raise AssertionError("transport must not be reached")

    monkeypatch.setattr(server, "_fetch_raw", fail_transport)
    with pytest.raises(ToolError) as caught:
        await server.globus_card(product_id_or_url=bad_input)
    assert json.loads(str(caught.value))["error"] == "bad_request"
    assert called is False


async def test_search_rejects_empty_query_and_invalid_sort_before_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail_transport(*args: Any, **kwargs: Any) -> tuple[int, str]:
        raise AssertionError("transport must not be reached")

    monkeypatch.setattr(server, "_fetch_raw", fail_transport)
    with pytest.raises(ToolError) as exc1:
        await server.globus_search(query="   ")
    assert json.loads(str(exc1.value))["error"] == "bad_request"

    with pytest.raises(ToolError) as exc2:
        await server.globus_search(query="молоко", sort="bogus")
    assert json.loads(str(exc2.value))["error"] == "bad_request"


# ---------------------------------------------------------------------------
# Search & Card happy paths through real parser + FastMCP models
# ---------------------------------------------------------------------------


async def test_search_tool_on_captured_milk_fixture(monkeypatch: pytest.MonkeyPatch) -> None:
    html = _read_fixture("search_milk_live.html")
    seen_urls: list[str] = []

    async def fake_raw(url: str, **kwargs: Any) -> tuple[int, str]:
        seen_urls.append(url)
        return 200, html

    monkeypatch.setattr(server, "_fetch_raw", fake_raw)
    res = await server.globus_search(query="молоко 3.2%", limit=10, sort="price_asc")
    assert len(seen_urls) == 1
    assert "sort=price_asc" in seen_urls[0]
    assert res.status == "success"
    assert res.store_id == 5011
    assert res.total == 109
    assert res.count == 4
    assert res.meta.healthy is True
    assert res.items[1].price_rub == 196.99
    assert res.items[1].card_price_rub == 176.99
    assert res.items[2].price_rub == 193.99
    assert res.items[2].wholesale_price_rub == 164.99
    assert res.items[2].wholesale_min_qty == 5


async def test_search_limit_trims_items_and_empty_is_healthy(monkeypatch: pytest.MonkeyPatch) -> None:
    milk_html = _read_fixture("search_milk_live.html")
    empty_html = _read_fixture("search_empty_live.html")

    async def fake_milk(*args: Any, **kwargs: Any) -> tuple[int, str]:
        return 200, milk_html

    monkeypatch.setattr(server, "_fetch_raw", fake_milk)
    res = await server.globus_search(query="молоко", limit=2)
    assert res.count == len(res.items) == 2
    assert res.meta.healthy is True

    async def fake_empty(*args: Any, **kwargs: Any) -> tuple[int, str]:
        return 200, empty_html

    monkeypatch.setattr(server, "_fetch_raw", fake_empty)
    empty = await server.globus_search(query="zzzznonexistent987654xyz")
    assert empty.items == []
    assert empty.total == 0
    assert empty.meta.healthy is True
    assert any(w.startswith("info:no_results:") for w in empty.meta.warnings)


@pytest.mark.req("R-GLOBUS-CONNECTOR.isolation")
async def test_card_tool_resolves_bare_id_via_validated_308_redirect(monkeypatch: pytest.MonkeyPatch) -> None:
    viola_html = _read_fixture("card_viola_live.html")
    calls: list[str] = []

    async def fake_raw(url: str, **kwargs: Any) -> tuple[int, str]:
        calls.append(url)
        if url.endswith("/products/p-713696_ST"):
            return 308, "/products/moloko-viola-uht-32-973ml-713696_ST/"
        if url.endswith("/products/moloko-viola-uht-32-973ml-713696_ST"):
            return 200, viola_html
        raise AssertionError(f"unexpected URL {url}")

    monkeypatch.setattr(server, "_fetch_raw", fake_raw)
    card = await server.globus_card(product_id_or_url="000000000000713696_ST")
    assert card.product_id == "713696_ST"
    assert card.price_rub == 196.99
    assert card.card_price_rub == 176.99
    assert card.brand == "Viola"
    assert card.meta.healthy is True
    assert len(calls) == 2


@pytest.mark.req("R-GLOBUS-CONNECTOR.isolation", "R-NAV-HOSTS.invariant")
async def test_card_tool_rejects_off_host_or_mismatched_308_redirect(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_evil_redirect(url: str, **kwargs: Any) -> tuple[int, str]:
        return 308, "https://evil.example/products/moloko-713696_ST"

    monkeypatch.setattr(server, "_fetch_raw", fake_evil_redirect)
    with pytest.raises(ToolError) as caught:
        await server.globus_card(product_id_or_url="713696_ST")
    assert json.loads(str(caught.value))["error"] == "transport_down"


@pytest.mark.req("R-GLOBUS-CONNECTOR.isolation")
async def test_card_bare_id_mismatch_raises_parser_drift(monkeypatch: pytest.MonkeyPatch) -> None:
    nd = copy.deepcopy(parser.extract_next_data(_read_fixture("card_viola_live.html")))
    for q in nd["props"]["pageProps"]["dehydratedState"]["queries"]:
        if isinstance(q.get("queryKey"), list) and q["queryKey"][0] == "product-detail":
            q["state"]["data"]["data"]["product"]["id"] = "000000000000999999_ST"
    mismatched_html = f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(nd)}</script>'

    async def fake_raw(url: str, **kwargs: Any) -> tuple[int, str]:
        if url.endswith("/products/p-713696_ST"):
            return 308, "/products/moloko-viola-uht-32-973ml-713696_ST/"
        return 200, mismatched_html

    monkeypatch.setattr(server, "_fetch_raw", fake_raw)
    with pytest.raises(ToolError) as caught:
        await server.globus_card(product_id_or_url="713696_ST")
    assert json.loads(str(caught.value))["error"] == "parser_drift"
    assert len(server._cache) == 0

    probe = await server._selfcheck_card_probe(("id", "713696_ST"))
    assert probe["state"] == "drift"
    assert probe["reason"] == "id_mismatch"


@pytest.mark.req("R-GLOBUS-CONNECTOR.prices", "R-NO-FABRICATION")
async def test_card_out_of_stock_clears_prices_and_stays_healthy(monkeypatch: pytest.MonkeyPatch) -> None:
    nd = copy.deepcopy(parser.extract_next_data(_read_fixture("card_viola_live.html")))
    for q in nd["props"]["pageProps"]["dehydratedState"]["queries"]:
        if isinstance(q.get("queryKey"), list) and q["queryKey"][0] == "product-detail":
            prod = q["state"]["data"]["data"]["product"]
            prod["active"] = False
            prod["quantity_max"] = 0
    oos_card_html = f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(nd)}</script>'

    async def fake_raw(*args: Any, **kwargs: Any) -> tuple[int, str]:
        return 200, oos_card_html

    monkeypatch.setattr(server, "_fetch_raw", fake_raw)
    card = await server.globus_card(
        product_id_or_url="https://www.globus.ru/products/moloko-viola-uht-32-973ml-713696_ST"
    )
    assert card.in_stock is False
    assert card.price_rub is None
    assert card.card_price_rub is None
    assert card.meta.healthy is True
    assert any(w.startswith("info:out_of_stock:") for w in card.meta.warnings)
    assert len(server._cache) == 1


# ---------------------------------------------------------------------------
# Error classification, timeouts, cooldowns & R-CACHE-VALIDATED
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "body", "expected_code"),
    [
        (429, "Too Many Requests", "rate_limited"),
        (404, "Not Found", "not_found"),
        (403, "Forbidden", "transport_down"),
        (502, "Bad Gateway", "transport_down"),
        (200, "<html><script src='https://servicepipe.tech/loaders/x.js'></script></html>", "transport_down"),
        (200, "<html><body>no next data here</body></html>", "parser_drift"),
        (200, '<script id="__NEXT_DATA__">{invalid</script>', "parser_drift"),
    ],
)
async def test_error_classification(
    status: int, body: str, expected_code: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_raw(*args: Any, **kwargs: Any) -> tuple[int, str]:
        return status, body

    monkeypatch.setattr(server, "_fetch_raw", fake_raw)
    with pytest.raises(ToolError) as caught:
        await server.globus_search(query="молоко")
    assert json.loads(str(caught.value))["error"] == expected_code


@pytest.mark.req("R-GLOBUS-CONNECTOR.isolation")
async def test_fetch_raw_timeout_vs_transport_vs_body_cap_and_cooldown(monkeypatch: pytest.MonkeyPatch) -> None:
    class _RaisingClient:
        def __init__(self, exc: Exception) -> None:
            self._exc = exc

        async def __aenter__(self) -> _RaisingClient:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        def build_request(self, *args: Any, **kwargs: Any) -> Any:
            return object()

        async def send(self, *args: Any, **kwargs: Any) -> Any:
            raise self._exc

    monkeypatch.setattr(server._settings, "net_retries", 0)

    # TimeoutException MUST map to 'timeout' (UpstreamTimeoutError), NOT transport_down
    monkeypatch.setattr(server, "build_client", lambda **kw: _RaisingClient(httpx.ReadTimeout("timed out")))
    with pytest.raises(ToolError) as exc_to:
        await server.globus_search(query="молоко")
    assert json.loads(str(exc_to.value))["error"] == "timeout"

    # Non-timeout TransportError maps to 'transport_down'
    monkeypatch.setattr(server, "build_client", lambda **kw: _RaisingClient(httpx.ConnectError("refused")))
    with pytest.raises(ToolError) as exc_tr:
        await server.globus_search(query="молоко")
    assert json.loads(str(exc_tr.value))["error"] == "transport_down"

    # BodyTooLargeError maps to 'transport_down'
    async def raise_too_large(*args: Any, **kwargs: Any) -> tuple[int, str]:
        raise BodyTooLargeError(1024)

    monkeypatch.setattr(server, "get_text_with_retries", raise_too_large)
    with pytest.raises(ToolError) as exc_big:
        await server.globus_search(query="молоко")
    assert json.loads(str(exc_big.value))["error"] == "transport_down"

    # Active HostCooldowns fast-fails as rate_limited before network send
    host_cooldowns().record("www.globus.ru", 30.0, reason="rate_limited", status_code=429)
    monkeypatch.undo()
    monkeypatch.setattr(server, "_limiter", RateLimiter(min_gap_s=0.0))
    monkeypatch.setattr(
        server,
        "build_client",
        lambda **kw: _RaisingClient(AssertionError("network must not be called during active cooldown")),
    )
    with pytest.raises(ToolError) as exc_cd:
        await server.globus_search(query="молоко")
    assert json.loads(str(exc_cd.value))["error"] == "rate_limited"


@pytest.mark.req("R-GLOBUS-CONNECTOR.isolation", "R-CACHE-VALIDATED")
async def test_unhealthy_search_and_card_never_poison_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    good_html = _read_fixture("search_milk_live.html")
    nd = copy.deepcopy(parser.extract_next_data(good_html))
    for q in nd["props"]["pageProps"]["dehydratedState"]["queries"]:
        if isinstance(q.get("queryKey"), list) and q["queryKey"][0] == "catalog-search-result":
            for it in q["state"]["data"]["pages"][0]["data"]["products"]["items"]:
                it["price"] = 0
                it["cost"] = None
                it["price_representation"] = {
                    "style": "regular",
                    "main_value": 0,
                    "additional_value": None,
                    "comments": [],
                }
                it["promotions"] = []
                it["badges"] = []
    priceless_html = f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(nd)}</script>'

    calls = 0

    async def fake_raw(*args: Any, **kwargs: Any) -> tuple[int, str]:
        nonlocal calls
        calls += 1
        return 200, priceless_html if calls == 1 else good_html

    monkeypatch.setattr(server, "_fetch_raw", fake_raw)
    first = await server.globus_search(query="молоко-test")
    assert first.meta.healthy is False
    assert any(w.startswith("no_prices:") for w in first.meta.warnings)
    assert len(server._cache) == 0

    second = await server.globus_search(query="молоко-test")
    assert second.meta.healthy is True
    assert calls == 2
    assert len(server._cache) == 1

    third = await server.globus_search(query="молоко-test")
    assert third.count == 4
    assert calls == 2  # Positive control: validated healthy result served from cache


@pytest.mark.req("R-GLOBUS-CONNECTOR.prices", "R-NO-FABRICATION")
async def test_all_out_of_stock_search_clears_prices_and_stays_healthy(monkeypatch: pytest.MonkeyPatch) -> None:
    nd = copy.deepcopy(parser.extract_next_data(_read_fixture("search_milk_live.html")))
    for q in nd["props"]["pageProps"]["dehydratedState"]["queries"]:
        if isinstance(q.get("queryKey"), list) and q["queryKey"][0] == "catalog-search-result":
            for it in q["state"]["data"]["pages"][0]["data"]["products"]["items"]:
                it["active"] = False
                it["quantity_max"] = 0
    oos_html = f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(nd)}</script>'

    async def fake_raw(*args: Any, **kwargs: Any) -> tuple[int, str]:
        return 200, oos_html

    monkeypatch.setattr(server, "_fetch_raw", fake_raw)
    res = await server.globus_search(query="молоко-oos")
    assert res.count == 4
    assert all(it.in_stock is False and it.price_rub is None and it.unit_price_rub is None for it in res.items)
    assert res.meta.healthy is True
    assert not any(w.startswith("no_prices:") for w in res.meta.warnings)
    assert any(w.startswith("info:all_out_of_stock:") for w in res.meta.warnings)


@pytest.mark.req("R-GLOBUS-CONNECTOR.isolation", "R-CACHE-VALIDATED", "R-SELFCHECK-GATES-PRICE")
async def test_titleless_search_drift_is_unhealthy_uncached_and_fails_selfcheck(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    nd = copy.deepcopy(parser.extract_next_data(_read_fixture("search_milk_live.html")))
    for q in nd["props"]["pageProps"]["dehydratedState"]["queries"]:
        if isinstance(q.get("queryKey"), list) and q["queryKey"][0] == "catalog-search-result":
            for it in q["state"]["data"]["pages"][0]["data"]["products"]["items"]:
                it.pop("name_optional", None)
                it.pop("name_required", None)
                it.pop("name", None)
    titleless_html = f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(nd)}</script>'

    async def fake_raw(*args: Any, **kwargs: Any) -> tuple[int, str]:
        return 200, titleless_html

    monkeypatch.setattr(server, "_fetch_raw", fake_raw)
    res = await server.globus_search(query="молоко-notitle")
    assert res.count == 4
    assert all(it.title is None for it in res.items)
    assert res.meta.healthy is False
    assert any(w.startswith("title_missing:") for w in res.meta.warnings)
    assert len(server._cache) == 0

    sc = await server.globus_selfcheck()
    assert sc.status == "drift_detected"
    assert sc.checks["search"].state == "drift"
    assert sc.checks["search"].reason == "unhealthy_parse"


async def test_search_pagination_past_total_pages_is_empty_while_page1_is_drift(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    empty_with_total = {
        "props": {
            "pageProps": {
                "dehydratedState": {
                    "queries": [
                        {
                            "queryKey": ["catalog-search-result", {"query": "молоко"}],
                            "state": {
                                "data": {
                                    "pages": [
                                        {
                                            "data": {
                                                "products": {
                                                    "items": [],
                                                    "pagination": {
                                                        "per_page": 40,
                                                        "page": 5,
                                                        "total": 109,
                                                        "total_page": 3,
                                                    },
                                                }
                                            }
                                        }
                                    ]
                                }
                            },
                        }
                    ]
                }
            }
        }
    }
    html = f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(empty_with_total)}</script>'

    async def fake_raw(*args: Any, **kwargs: Any) -> tuple[int, str]:
        return 200, html

    monkeypatch.setattr(server, "_fetch_raw", fake_raw)
    res_p5 = await server.globus_search(query="молоко", page=5)
    assert res_p5.items == []
    assert res_p5.meta.healthy is True
    assert any(w.startswith("info:page_out_of_range:") for w in res_p5.meta.warnings)

    with pytest.raises(ToolError) as caught:
        await server.globus_search(query="молоко", page=1)
    assert json.loads(str(caught.value))["error"] == "parser_drift"


# ---------------------------------------------------------------------------
# Uncached tri-state selfcheck & price gate (R-SELFCHECK-GATES-PRICE)
# ---------------------------------------------------------------------------


@pytest.mark.req("R-GLOBUS-CONNECTOR.isolation", "R-SELFCHECK-GATES-PRICE")
async def test_selfcheck_healthy_and_uncached_on_captured_fixtures(monkeypatch: pytest.MonkeyPatch) -> None:
    milk_html = _read_fixture("search_milk_live.html")
    viola_html = _read_fixture("card_viola_live.html")
    calls = 0

    async def fake_raw(url: str, **kwargs: Any) -> tuple[int, str]:
        nonlocal calls
        calls += 1
        if "/search?" in url:
            return 200, milk_html
        return 200, viola_html

    monkeypatch.setattr(server, "_fetch_raw", fake_raw)
    r1 = await server.globus_selfcheck()
    assert r1.status == "success"
    assert r1.checks["search"].state == "healthy"
    assert r1.checks["card"].state == "healthy"
    assert len(server._cache) == 0  # Selfcheck must never populate tool cache

    r2 = await server.globus_selfcheck()
    assert r2.status == "success"
    assert calls == 4  # Proves uncached live probe on both runs


@pytest.mark.req("R-GLOBUS-CONNECTOR.isolation", "R-SELFCHECK-GATES-PRICE")
async def test_selfcheck_priceless_listing_is_drift_no_prices(monkeypatch: pytest.MonkeyPatch) -> None:
    nd = copy.deepcopy(parser.extract_next_data(_read_fixture("search_milk_live.html")))
    for q in nd["props"]["pageProps"]["dehydratedState"]["queries"]:
        if isinstance(q.get("queryKey"), list) and q["queryKey"][0] == "catalog-search-result":
            for it in q["state"]["data"]["pages"][0]["data"]["products"]["items"]:
                it["price"] = 0
                it["cost"] = None
                it["price_representation"] = {
                    "style": "regular",
                    "main_value": 0,
                    "additional_value": None,
                    "comments": [],
                }
                it["promotions"] = []
                it["badges"] = []
    stripped_html = f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(nd)}</script>'

    async def fake_raw(*args: Any, **kwargs: Any) -> tuple[int, str]:
        return 200, stripped_html

    monkeypatch.setattr(server, "_fetch_raw", fake_raw)
    res = await server.globus_selfcheck()
    assert res.status == "drift_detected"
    assert res.checks["search"].state == "drift"
    assert res.checks["search"].reason == "no_prices"


async def test_selfcheck_blocked_is_inconclusive_not_drift(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_raw(*args: Any, **kwargs: Any) -> tuple[int, str]:
        return 403, "Forbidden"

    monkeypatch.setattr(server, "_fetch_raw", fake_raw)
    res = await server.globus_selfcheck()
    assert res.status == "inconclusive"
    assert res.checks["search"].state == "inconclusive"
    assert res.checks["search"].reason == "blocked"


async def test_selfcheck_card_without_everyday_price_is_drift(monkeypatch: pytest.MonkeyPatch) -> None:
    milk_html = _read_fixture("search_milk_live.html")
    nd_card = copy.deepcopy(parser.extract_next_data(_read_fixture("card_viola_live.html")))
    for q in nd_card["props"]["pageProps"]["dehydratedState"]["queries"]:
        if isinstance(q.get("queryKey"), list) and q["queryKey"][0] == "product-detail":
            prod = q["state"]["data"]["data"]["product"]
            prod["cost"] = None
            prod["price_representation"]["additional_value"] = None  # card-only, no everyday price
    broken_card_html = f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(nd_card)}</script>'

    async def fake_raw(url: str, **kwargs: Any) -> tuple[int, str]:
        if "/search?" in url:
            return 200, milk_html
        return 200, broken_card_html

    monkeypatch.setattr(server, "_fetch_raw", fake_raw)
    res = await server.globus_selfcheck()
    assert res.status == "drift_detected"
    assert res.checks["search"].state == "healthy"
    assert res.checks["card"].state == "drift"
    assert res.checks["card"].reason == "no_prices"
