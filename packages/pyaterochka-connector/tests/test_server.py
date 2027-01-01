"""Offline public-tool tests for the Pyaterochka (5ka.ru) MCP connector.

Only the CDP browser render seam (``_cdp_render``) is monkeypatched; all input
validation, ServicePipe wall detection, price/promo/weight parsing, cache
admission (R-CACHE-VALIDATED), and tri-state selfcheck logic execute real code.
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
from mcp_core.transport.chrome_cdp import NavBlocked
from pyaterochka_connector import server

FIXTURES = Path(__file__).parent / "fixtures"


def _load(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _wrap_search_payload(
    search_result: dict[str, Any], *, url: str = "https://5ka.ru/search/?text=test"
) -> dict[str, Any]:
    return {
        "page_url": url,
        "page_title": "Пятёрочка",
        "next_page": "/search",
        "is_not_found": False,
        "servicepipe_wall": False,
        "parse_error": False,
        "search_result": search_result,
        "product": None,
    }


def _wrap_card_payload(
    product: dict[str, Any], *, url: str = "https://5ka.ru/product/moloko--4333821/"
) -> dict[str, Any]:
    return {
        "page_url": url,
        "page_title": "Пятёрочка",
        "next_page": "/product/[pluWithSlug]",
        "is_not_found": False,
        "servicepipe_wall": False,
        "parse_error": False,
        "search_result": None,
        "product": product,
    }


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch: pytest.MonkeyPatch) -> None:
    server._cache._data.clear()
    server._pacer.reset()
    monkeypatch.setattr(server, "_min_gap", 0.0)


def _patch_render(monkeypatch: pytest.MonkeyPatch, payload_or_fn: Any) -> list[str]:
    seen: list[str] = []

    async def fake_render(url: str, extract_js: str, wait_ms: int, ctx: Any) -> dict[str, Any]:
        seen.append(url)
        if callable(payload_or_fn):
            return payload_or_fn(url)
        return copy.deepcopy(payload_or_fn)

    monkeypatch.setattr(server, "_cdp_render", fake_render)
    return seen


# ------------------------------------------------------------ pyaterochka_search ----


@pytest.mark.req("R-PYATEROCHKA-CONNECTOR.prices", "R-PYATEROCHKA-CONNECTOR.cache")
async def test_search_parses_real_fixture_and_caches_only_healthy(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _patch_render(monkeypatch, _wrap_search_payload(_load("search_milk.json")))

    res = await server.pyaterochka_search("молоко 3.2%", limit=10)
    assert len(seen) == 1
    assert seen[0].startswith("https://5ka.ru/search/?text=")
    assert res.status == "success"
    assert res.tier_used == "cdp"
    assert res.count == 4
    assert res.meta.healthy is True
    assert res.items[0].price_rub == 159.99
    assert res.items[3].price_rub == 94.99
    assert res.items[3].old_price_rub == 119.99
    assert res.items[3].card_price_rub == 76.78

    cached = await server.pyaterochka_search("молоко 3.2%", limit=2)
    assert cached.tier_used == "cache"
    assert cached.count == 2
    assert len(seen) == 1


@pytest.mark.req("R-PYATEROCHKA-CONNECTOR.empty")
async def test_search_empty_result_returns_healthy_zero_with_info_note(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_render(monkeypatch, _wrap_search_payload(_load("search_empty.json")))
    res = await server.pyaterochka_search("zzzxxyy99887766qqq")
    assert res.status == "success"
    assert res.count == 0
    assert res.items == []
    assert res.meta.healthy is True
    assert any("info:no_results" in w for w in res.meta.warnings)


@pytest.mark.req("R-PYATEROCHKA-CONNECTOR.cache")
async def test_search_unhealthy_priceless_payload_never_enters_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    broken = copy.deepcopy(_load("search_milk.json"))
    for prod in broken["products"]:
        prod["prices"] = {"regular": None, "discount": None, "cpd_promo_price": None}
    seen = _patch_render(monkeypatch, _wrap_search_payload(broken))

    first = await server.pyaterochka_search("молоко")
    assert first.meta.healthy is False
    assert any("no_prices_on_page" in w for w in first.meta.warnings)

    second = await server.pyaterochka_search("молоко")
    assert second.tier_used == "cdp"
    assert len(seen) == 2


@pytest.mark.req("R-PYATEROCHKA-CONNECTOR.prices")
async def test_search_all_oos_page_does_not_false_alarm_no_prices_on_page(monkeypatch: pytest.MonkeyPatch) -> None:
    oos_data = copy.deepcopy(_load("search_milk.json"))
    for prod in oos_data["products"]:
        prod["is_available"] = False
    _patch_render(monkeypatch, _wrap_search_payload(oos_data))

    res = await server.pyaterochka_search("молоко")
    assert res.count == 4
    assert res.meta.healthy is True
    assert all(it.price_rub is None and it.is_available is False for it in res.items)
    assert not any("no_prices_on_page" in w for w in res.meta.warnings)
    assert any(w.startswith("info:all_out_of_stock:") for w in res.meta.warnings)


@pytest.mark.parametrize(
    "wall_payload",
    [
        {
            "page_url": "https://5ka.ru/xpvnsulc/?back_location=https%3A%2F%2F5ka.ru%2F",
            "page_title": "",
            "servicepipe_wall": True,
            "search_result": None,
            "product": None,
        },
        {
            "page_url": "https://5ka.ru/search/?text=test&oirutpspca=123_abc",
            "page_title": "",
            "servicepipe_wall": False,
            "search_result": None,
            "product": None,
        },
    ],
)
@pytest.mark.req("R-PYATEROCHKA-CONNECTOR.walls")
async def test_search_servicepipe_wall_raises_challenge_required_never_drift(
    monkeypatch: pytest.MonkeyPatch, wall_payload: dict[str, Any]
) -> None:
    seen = _patch_render(monkeypatch, wall_payload)
    with pytest.raises(ToolError) as exc_info:
        await server.pyaterochka_search("молоко")
    err = json.loads(str(exc_info.value))
    assert err["error"] == "challenge_required"
    assert err["provider"] == "pyaterochka"
    assert err["requires_user_action"] is True
    assert err["retryable"] is True
    assert err["challenge_type"] == "servicepipe"
    assert len(seen) == 1
    assert not server._cache._data


@pytest.mark.req("R-PYATEROCHKA-CONNECTOR.cache", "R-PYATEROCHKA-CONNECTOR.walls", "R-CACHE-VALIDATED.recovery")
@pytest.mark.parametrize("card", [False, True])
async def test_servicepipe_wall_evicts_only_a_cached_wall_not_a_healthy_receipt(
    monkeypatch: pytest.MonkeyPatch, card: bool
) -> None:
    from mcp_core.offer_context import observe_offers

    if card:
        key = server.parser.build_card_url("4333821")
        good = _wrap_card_payload(_load("card_milk.json"))
    else:
        key = server.parser.build_search_url("milk")
        good = _wrap_search_payload(_load("search_milk.json"))
    wall = {**good, "servicepipe_wall": True}  # Even parseable product data must not be served.
    replies = iter((good, wall, good))
    seen = _patch_render(monkeypatch, lambda _: next(replies))

    async def read():
        return await server.pyaterochka_card("4333821") if card else await server.pyaterochka_search("milk")

    async def expect_wall() -> None:
        with pytest.raises(ToolError) as exc:
            await read()
        error = json.loads(str(exc.value))
        assert error["error"] == "challenge_required" and error["challenge_type"] == "servicepipe"
        assert error["requires_user_action"] is True

    server._cache.set(key, wall)
    await expect_wall()
    assert not seen and server._cache.get(key) is None

    with observe_offers() as loaded:
        first = await read()
    assert first.meta.healthy and first.tier_used == "cdp"
    assert loaded.observation is not None and loaded.observation.cache_expires_at is not None
    with observe_offers(refresh=True) as failed:
        await expect_wall()
    assert failed.observation is None
    with observe_offers() as reused:
        hit = await read()
    assert hit.tier_used == "cache" and hit.meta.healthy and len(seen) == 2
    assert hit.price_rub == first.price_rub if card else hit.items == first.items
    assert reused.observation is not None and reused.observation.cache_hit is True
    assert reused.observation.fetched_at == loaded.observation.fetched_at
    assert reused.observation.cache_expires_at == loaded.observation.cache_expires_at


@pytest.mark.req("R-PYATEROCHKA-CONNECTOR.drift-and-selfcheck")
async def test_search_missing_next_data_raises_parser_drift(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_render(
        monkeypatch,
        {
            "page_url": "https://5ka.ru/search/?text=test",
            "page_title": "Пятёрочка",
            "servicepipe_wall": False,
            "parse_error": False,
            "search_result": None,
            "product": None,
        },
    )
    with pytest.raises(ToolError) as exc_info:
        await server.pyaterochka_search("молоко")
    assert json.loads(str(exc_info.value))["error"] == "parser_drift"


@pytest.mark.req("R-PYATEROCHKA-CONNECTOR.hosts-and-ids")
async def test_search_rejects_blank_query() -> None:
    with pytest.raises(ToolError) as exc_info:
        await server.pyaterochka_search("   ")
    assert json.loads(str(exc_info.value))["error"] == "bad_request"


@pytest.mark.req("R-PYATEROCHKA-CONNECTOR.walls")
async def test_search_nav_blocked_429_raises_rate_limited(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_blocked(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise NavBlocked(429, "https://5ka.ru/search/?text=test")

    monkeypatch.setattr(server, "_cdp_render", fake_blocked)
    with pytest.raises(ToolError) as exc_info:
        await server.pyaterochka_search("молоко")
    err = json.loads(str(exc_info.value))
    assert err["error"] == "rate_limited"
    assert err["retryable"] is True


# ------------------------------------------------------------ pyaterochka_card ----


@pytest.mark.req("R-PYATEROCHKA-CONNECTOR.prices", "R-PYATEROCHKA-CONNECTOR.cache")
async def test_card_rebuilds_canonical_url_and_caches_healthy_card(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _patch_render(monkeypatch, _wrap_card_payload(_load("card_promo_multibuy.json")))
    res = await server.pyaterochka_card("https://5ka.ru/product/moloko--3485660/")
    assert seen == ["https://5ka.ru/product/--3485660/"]
    assert res.status == "success"
    assert res.tier_used == "cdp"
    assert res.meta.healthy is True
    assert res.product_id == "3485660"
    assert res.price_rub == 94.99
    assert res.old_price_rub == 119.99
    assert res.card_price_rub == 76.78
    assert res.promo_condition == "от 3 шт"

    cached = await server.pyaterochka_card("3485660")
    assert cached.tier_used == "cache"
    assert len(seen) == 1


@pytest.mark.req("R-PYATEROCHKA-CONNECTOR.hosts-and-ids")
async def test_card_rejects_offhost_or_zero_plu_before_cdp(monkeypatch: pytest.MonkeyPatch) -> None:
    called = False

    async def boom(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal called
        called = True
        return {}

    monkeypatch.setattr(server, "_cdp_render", boom)
    for bad in (
        "0",
        "https://evil.com/product/--4333821/",
        "https://5ka.ru/api/orders/v3/orders/4333821",
        "https://5d.5ka.ru/api/catalog/v2/stores/35XY/products/4282139",
        "https://5ka.ru./product/--4333821/",
        "https://5ka.ru:8443/product/--4333821/",
    ):
        with pytest.raises(ToolError) as exc_info:
            await server.pyaterochka_card(bad)
        assert json.loads(str(exc_info.value))["error"] == "bad_request"
    assert called is False


@pytest.mark.req("R-PYATEROCHKA-CONNECTOR.walls")
async def test_card_404_page_raises_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_render(
        monkeypatch,
        {
            "page_url": "https://5ka.ru/404/",
            "page_title": "Пятёрочка",
            "next_page": "/404",
            "is_not_found": True,
            "servicepipe_wall": False,
            "parse_error": False,
            "search_result": None,
            "product": None,
        },
    )
    with pytest.raises(ToolError) as exc_info:
        await server.pyaterochka_card("999999999")
    assert json.loads(str(exc_info.value))["error"] == "not_found"


# ------------------------------------------------------------ pyaterochka_selfcheck ----


@pytest.mark.req("R-PYATEROCHKA-CONNECTOR.drift-and-selfcheck")
async def test_selfcheck_healthy_chains_search_and_card_and_bypasses_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    search_pl = _wrap_search_payload(_load("search_milk.json"))
    card_pl = _wrap_card_payload(_load("card_milk.json"))
    server._cache.set(server.parser.build_search_url(server._SELFCHECK_QUERY), search_pl)

    def router(url: str) -> dict[str, Any]:
        if "/search/" in url:
            return copy.deepcopy(search_pl)
        return copy.deepcopy(card_pl)

    seen = _patch_render(monkeypatch, router)
    res = await server.pyaterochka_selfcheck()
    assert res.status == "success"
    assert res.healthy is True
    assert res.checks["search"].state == "healthy"
    assert res.checks["card"].state == "healthy"
    assert len(seen) == 2
    assert seen[1] == "https://5ka.ru/product/--4333821/"


@pytest.mark.req("R-PYATEROCHKA-CONNECTOR.drift-and-selfcheck")
async def test_selfcheck_servicepipe_wall_is_inconclusive_not_drift(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_render(
        monkeypatch,
        {
            "page_url": "https://5ka.ru/xpvnsulc/",
            "page_title": "",
            "servicepipe_wall": True,
            "search_result": None,
            "product": None,
        },
    )
    res = await server.pyaterochka_selfcheck()
    assert res.status == "inconclusive"
    assert res.healthy is None
    assert res.checks["search"].state == "inconclusive"
    assert res.checks["search"].reason == "blocked"


@pytest.mark.req("R-PYATEROCHKA-CONNECTOR.drift-and-selfcheck")
async def test_selfcheck_priceless_search_is_drift_via_price_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    broken = copy.deepcopy(_load("search_milk.json"))
    for prod in broken["products"]:
        prod["prices"] = {"regular": None, "discount": None, "cpd_promo_price": None}
    _patch_render(monkeypatch, _wrap_search_payload(broken))

    res = await server.pyaterochka_selfcheck()
    assert res.status == "drift_detected"
    assert res.healthy is False
    assert res.checks["search"].state == "drift"


# ------------------------------------------------------------ MCP surface contract ----


@pytest.mark.req("R-PYATEROCHKA-CONNECTOR.mcp-contract")
async def test_mcp_surface_exposes_two_readonly_tools_without_selfcheck() -> None:
    tools = registered_tools(server.mcp)
    names = {t.name for t in tools}
    assert names == {"pyaterochka_search", "pyaterochka_card"}
    for tool in tools:
        assert tool.annotations is not None
        assert tool.annotations.readOnlyHint is True
        assert tool.annotations.destructiveHint is False
        assert f"guide://pyaterochka/{tool.name}" in (tool.description or "")

    # Verify MARKETPLACE_PRICE_WORDING on old_price_rub descriptions
    assert MARKETPLACE_PRICE_WORDING in (
        server.PyaterochkaSearchItemOut.model_fields["old_price_rub"].description or ""
    )
    assert MARKETPLACE_PRICE_WORDING in (server.PyaterochkaCardResponse.model_fields["old_price_rub"].description or "")

    async with Client(server.mcp) as client:
        listed = await client.list_tools()
        assert {t.name for t in listed} == {"pyaterochka_search", "pyaterochka_card"}


@pytest.mark.req("R-PYATEROCHKA-CONNECTOR.drift-and-selfcheck", "R-PYATEROCHKA-CONNECTOR.cache")
async def test_card_wrong_plu_raises_parser_drift_and_never_caches(monkeypatch: pytest.MonkeyPatch) -> None:
    wrong = copy.deepcopy(_load("card_milk.json"))
    wrong["plu"] = 9999999
    seen = _patch_render(monkeypatch, _wrap_card_payload(wrong))
    with pytest.raises(ToolError) as exc_info:
        await server.pyaterochka_card("4333821")
    assert json.loads(str(exc_info.value))["error"] == "parser_drift"
    assert len(seen) == 1
    assert not server._cache._data


@pytest.mark.req("R-PYATEROCHKA-CONNECTOR.prices", "R-PYATEROCHKA-CONNECTOR.cache")
async def test_conditional_only_card_and_search_stay_healthy_and_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    club_card = {
        "plu": 123456,
        "name": "Кофе только по карте Х5 Клуб",
        "uom": "шт",
        "is_available": True,
        "prices": [{"value": "299.99", "price_signature": "по карте Х5 Клуб", "placement_type": "promotional_primary"}],
    }
    seen_card = _patch_render(monkeypatch, _wrap_card_payload(club_card, url="https://5ka.ru/product/kofe--123456/"))
    res_card = await server.pyaterochka_card("123456")
    assert res_card.price_rub is None
    assert res_card.card_price_rub == 299.99
    assert res_card.meta.healthy is True
    assert any(w.startswith("info:card_price_only:") for w in res_card.meta.warnings)
    res_card2 = await server.pyaterochka_card("123456")
    assert res_card2.tier_used == "cache"
    assert len(seen_card) == 1

    club_search = {
        "products": [
            {
                "plu": 123456,
                "name": "Кофе только по карте Х5 Клуб",
                "uom": "шт",
                "is_available": True,
                "prices": {"regular": None, "discount": None, "cpd_promo_price": "299.99"},
                "cpd_labels": [{"label": "Х5 Клуб"}],
            }
        ]
    }
    seen_search = _patch_render(monkeypatch, _wrap_search_payload(club_search))
    res_s = await server.pyaterochka_search("кофе клуб")
    assert res_s.items[0].price_rub is None
    assert res_s.items[0].card_price_rub == 299.99
    assert res_s.meta.healthy is True
    assert any(w.startswith("info:card_price_only:") for w in res_s.meta.warnings)
    res_s2 = await server.pyaterochka_search("кофе клуб")
    assert res_s2.tier_used == "cache"
    assert len(seen_search) == 1


@pytest.mark.req("R-CACHE-AND-FAULT-ISOLATION.cooldown-propagation")
async def test_429_host_cooldown_fast_fails_before_cdp_and_pacer_recovers(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    async def fake_429(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        raise NavBlocked(429, "https://5ka.ru/search/?text=test")

    monkeypatch.setattr(server, "_cdp_render", fake_429)
    with pytest.raises(ToolError) as exc1:
        await server.pyaterochka_search("молоко")
    assert json.loads(str(exc1.value))["error"] == "rate_limited"
    assert calls == 1
    assert server._pacer.consecutive_refusals == 1

    # Second call during cooldown must fast-fail WITHOUT touching _cdp_render!
    with pytest.raises(ToolError) as exc2:
        await server.pyaterochka_search("кофе")
    assert json.loads(str(exc2.value))["error"] == "rate_limited"
    assert calls == 1

    # After cooldown clears and a healthy call returns, pacer resets refusals to 0.
    server.host_cooldowns().reset()
    _patch_render(monkeypatch, _wrap_search_payload(_load("search_milk.json")))
    ok = await server.pyaterochka_search("сыр")
    assert ok.meta.healthy is True
    assert server._pacer.consecutive_refusals == 0


@pytest.mark.req("R-PYATEROCHKA-CONNECTOR.drift-and-selfcheck")
def test_validate_search_items_bounds_warnings_to_ten(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = _load("search_milk.json")
    items = server.parser.parse_search_products(raw)
    monkeypatch.setattr(server.R, "validate_items", lambda *a, **kw: [f"warn_{i}: detail" for i in range(12)])
    bounded = server._validate_search_items(items, raw)
    assert len(bounded) == 10
    assert any("truncated" in w for w in bounded)
