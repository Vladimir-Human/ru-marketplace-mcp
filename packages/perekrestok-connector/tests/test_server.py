"""Offline public-tool tests for the Perekrestok (perekrestok.ru) MCP connector.

Only the CDP in-page fetch seam (``_cdp_fetch``) is monkeypatched; all input
validation, ServicePipe wall detection, kopeck/unit/conditional-price parsing,
cache admission (R-CACHE-VALIDATED), and tri-state selfcheck execute real code.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from mcp_core.output_schema import registered_tools
from mcp_core.sources import MARKETPLACE_PRICE_WORDING
from perekrestok_connector import server

FIXTURES = Path(__file__).parent / "fixtures"


def _load(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch: pytest.MonkeyPatch) -> None:
    server._cache._data.clear()
    monkeypatch.setattr(server, "_min_gap", 0.0)


def _patch_fetch(monkeypatch: pytest.MonkeyPatch, responder: Any) -> list[tuple[str, str, dict[str, Any] | None]]:
    seen: list[tuple[str, str, dict[str, Any] | None]] = []

    async def fake_fetch(method: str, url: str, body: dict[str, Any] | None, ctx: Any) -> tuple[int, str, str]:
        seen.append((method, url, body))
        if callable(responder):
            return responder(method, url, body)
        return 200, json.dumps(responder, ensure_ascii=False), url

    monkeypatch.setattr(server, "_cdp_fetch", fake_fetch)
    return seen


# ------------------------------------------------------------ perekrestok_search ----


@pytest.mark.req("R-PEREKRESTOK-CONNECTOR.prices", "R-PEREKRESTOK-CONNECTOR.cache")
async def test_search_parses_feed_fixture_and_caches_only_healthy(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _patch_fetch(monkeypatch, _load("search_coffee.json"))

    res = await server.perekrestok_search("кофе молотый", page=1, limit=12, sort="relevance")
    assert len(seen) == 1
    assert seen[0][0] == "POST"
    assert seen[0][1] == "https://www.perekrestok.ru/api/customer/1.4.1.0/catalog/product/feed"
    assert res.status == "success"
    assert res.tier_used == "cdp"
    assert res.count == 3
    assert res.has_next_page is True
    assert res.meta.healthy is True
    assert res.items[0].price_rub == 299.99
    assert res.items[0].old_price_rub == 499.99
    assert res.items[0].weight_g == 66

    cached = await server.perekrestok_search("кофе молотый", page=1, limit=12, sort="relevance")
    assert cached.tier_used == "cache"
    assert len(seen) == 1


@pytest.mark.req("R-PEREKRESTOK-CONNECTOR.empty")
async def test_search_empty_feed_returns_healthy_zero_with_info_note(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_fetch(monkeypatch, _load("search_empty.json"))
    res = await server.perekrestok_search("zzzxxyy99887766qqq")
    assert res.status == "success"
    assert res.count == 0
    assert res.items == []
    assert res.has_next_page is False
    assert res.meta.healthy is True
    assert any("info:no_results" in w for w in res.meta.warnings)


@pytest.mark.req("R-PEREKRESTOK-CONNECTOR.cache")
async def test_search_unhealthy_priceless_feed_never_enters_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    broken = copy.deepcopy(_load("search_coffee.json"))
    for it in broken["content"]["items"]:
        it["priceTag"] = {"price": 0, "grossPrice": None}
    seen = _patch_fetch(monkeypatch, broken)

    first = await server.perekrestok_search("кофе")
    assert first.meta.healthy is False
    assert any("no_prices_on_page" in w for w in first.meta.warnings)

    second = await server.perekrestok_search("кофе")
    assert second.tier_used == "cdp"
    assert len(seen) == 2


@pytest.mark.req("R-PEREKRESTOK-CONNECTOR.prices")
async def test_search_all_oos_feed_does_not_false_alarm_no_prices_on_page(monkeypatch: pytest.MonkeyPatch) -> None:
    oos = copy.deepcopy(_load("search_coffee.json"))
    for it in oos["content"]["items"]:
        it["balanceState"] = "none"
    _patch_fetch(monkeypatch, oos)

    res = await server.perekrestok_search("кофе")
    assert res.count == 3
    assert all(it.price_rub is None and it.is_available is False for it in res.items)
    assert not any("no_prices_on_page" in w for w in res.meta.warnings)


@pytest.mark.parametrize(
    ("status", "body", "final_url"),
    [
        (
            200,
            '<script src="https://servicepipe.tech/loaders/x.js"></script><div id="id_spinner"></div>',
            "https://www.perekrestok.ru/api/customer/1.4.1.0/catalog/product/feed",
        ),
        (
            200,
            "<html><h1>Разверните картинку правильно</h1></html>",
            "https://www.perekrestok.ru/xpvnsulc/?back_location=%2F",
        ),
    ],
)
@pytest.mark.req("R-PEREKRESTOK-CONNECTOR.walls")
async def test_search_servicepipe_wall_raises_challenge_required_never_drift(
    monkeypatch: pytest.MonkeyPatch, status: int, body: str, final_url: str
) -> None:
    _patch_fetch(monkeypatch, lambda m, u, b: (status, body, final_url))
    with pytest.raises(ToolError) as exc_info:
        await server.perekrestok_search("молоко")
    err = json.loads(str(exc_info.value))
    assert err["error"] == "challenge_required"
    assert err["provider"] == "perekrestok"
    assert err["requires_user_action"] is True
    assert err["retryable"] is True
    assert err["challenge_type"] == "servicepipe"
    assert not server._cache._data


@pytest.mark.req("R-PEREKRESTOK-CONNECTOR.walls")
async def test_search_http_429_raises_rate_limited(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_fetch(monkeypatch, lambda m, u, b: (429, "Too Many Requests", u))
    with pytest.raises(ToolError) as exc_info:
        await server.perekrestok_search("молоко")
    err = json.loads(str(exc_info.value))
    assert err["error"] == "rate_limited"
    assert err["retryable"] is True


@pytest.mark.req("R-PEREKRESTOK-CONNECTOR.hosts-and-ids")
async def test_search_rejects_blank_query_and_bad_sort() -> None:
    with pytest.raises(ToolError) as exc_info:
        await server.perekrestok_search("   ")
    assert json.loads(str(exc_info.value))["error"] == "bad_request"

    with pytest.raises(ToolError) as exc_info2:
        await server.perekrestok_search("молоко", sort="bogus")
    assert json.loads(str(exc_info2.value))["error"] == "bad_request"


# ------------------------------------------------------------ perekrestok_card ----


@pytest.mark.req("R-PEREKRESTOK-CONNECTOR.prices", "R-PEREKRESTOK-CONNECTOR.cache")
async def test_card_fetches_plu_endpoint_and_caches_healthy(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _patch_fetch(monkeypatch, _load("card_milk.json"))
    res = await server.perekrestok_card("https://www.perekrestok.ru/product/moloko--2059346")
    assert seen == [("GET", "https://www.perekrestok.ru/api/customer/1.4.1.0/catalog/product/plu2059346", None)]
    assert res.status == "success"
    assert res.tier_used == "cdp"
    assert res.meta.healthy is True
    assert res.product_id == "2059346"
    assert res.price_rub == 99.99
    assert res.old_price_rub == 129.99
    assert res.weight_g == 950
    assert res.volume_ml == 925

    cached = await server.perekrestok_card("2059346")
    assert cached.tier_used == "cache"
    assert len(seen) == 1


@pytest.mark.req("R-PEREKRESTOK-CONNECTOR.hosts-and-ids")
async def test_card_rejects_offhost_or_zero_plu_before_cdp(monkeypatch: pytest.MonkeyPatch) -> None:
    called = False

    async def boom(*args: Any, **kwargs: Any) -> tuple[int, str, str]:
        nonlocal called
        called = True
        return 200, "{}", ""

    monkeypatch.setattr(server, "_cdp_fetch", boom)
    for bad in (
        "0",
        "https://evil.com/product/--2059346",
        "https://www.perekrestok.ru/api/customer/1.4.1.0/user/profile/123",
    ):
        with pytest.raises(ToolError) as exc_info:
            await server.perekrestok_card(bad)
        assert json.loads(str(exc_info.value))["error"] == "bad_request"
    assert called is False


@pytest.mark.req("R-PEREKRESTOK-CONNECTOR.walls")
async def test_card_404_raises_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    not_found = '{"content":null,"error":{"code":"NOT_FOUND_HTTP_EXCEPTION","message":""}}'
    _patch_fetch(monkeypatch, lambda m, u, b: (404, not_found, u))
    with pytest.raises(ToolError) as exc_info:
        await server.perekrestok_card("999999999")
    assert json.loads(str(exc_info.value))["error"] == "not_found"


# ------------------------------------------------------------ perekrestok_selfcheck ----


@pytest.mark.req("R-PEREKRESTOK-CONNECTOR.drift-and-selfcheck")
async def test_selfcheck_healthy_chains_search_and_card_and_bypasses_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    search_json = json.dumps(_load("search_coffee.json"), ensure_ascii=False)
    card_json = json.dumps(_load("card_bananas.json"), ensure_ascii=False)
    server._cache.set(("search", server._SELFCHECK_QUERY, 1, 12, "relevance"), _load("search_coffee.json"))

    def router(method: str, url: str, body: Any) -> tuple[int, str, str]:
        if url.endswith("/feed"):
            return 200, search_json, url
        return 200, card_json, url

    seen = _patch_fetch(monkeypatch, router)
    res = await server.perekrestok_selfcheck()
    assert res.status == "success"
    assert res.healthy is True
    assert res.checks["search"].state == "healthy"
    assert res.checks["card"].state == "healthy"
    assert len(seen) == 2
    assert seen[1][1].endswith("/plu4332739")


@pytest.mark.req("R-PEREKRESTOK-CONNECTOR.drift-and-selfcheck")
async def test_selfcheck_servicepipe_wall_is_inconclusive_not_drift(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_fetch(
        monkeypatch,
        lambda m, u, b: (
            200,
            '<script src="https://servicepipe.tech/loaders/x.js"></script>',
            "https://www.perekrestok.ru/xpvnsulc/",
        ),
    )
    res = await server.perekrestok_selfcheck()
    assert res.status == "inconclusive"
    assert res.healthy is None
    assert res.checks["search"].state == "inconclusive"
    assert res.checks["search"].reason == "blocked"


@pytest.mark.req("R-PEREKRESTOK-CONNECTOR.drift-and-selfcheck")
async def test_selfcheck_priceless_search_is_drift_via_price_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    broken = copy.deepcopy(_load("search_coffee.json"))
    for it in broken["content"]["items"]:
        it["priceTag"] = {"price": 0, "grossPrice": None}
    _patch_fetch(monkeypatch, broken)

    res = await server.perekrestok_selfcheck()
    assert res.status == "drift_detected"
    assert res.healthy is False
    assert res.checks["search"].state == "drift"


# ------------------------------------------------------------ MCP surface contract ----


@pytest.mark.req("R-PEREKRESTOK-CONNECTOR.mcp-contract")
async def test_mcp_surface_exposes_two_readonly_tools_without_selfcheck() -> None:
    tools = registered_tools(server.mcp)
    names = {t.name for t in tools}
    assert names == {"perekrestok_search", "perekrestok_card"}
    for tool in tools:
        assert tool.annotations is not None
        assert tool.annotations.readOnlyHint is True
        assert tool.annotations.destructiveHint is False
        assert f"guide://perekrestok/{tool.name}" in (tool.description or "")

    assert MARKETPLACE_PRICE_WORDING in (
        server.PerekrestokSearchItemOut.model_fields["old_price_rub"].description or ""
    )
    assert MARKETPLACE_PRICE_WORDING in (server.PerekrestokCardResponse.model_fields["old_price_rub"].description or "")

    async with Client(server.mcp) as client:
        listed = await client.list_tools()
        assert {t.name for t in listed} == {"perekrestok_search", "perekrestok_card"}
