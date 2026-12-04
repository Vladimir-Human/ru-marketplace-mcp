"""Offline conformance regressions for connector read caching, single-flight coalescing, and 429 no-retry.

Exercises real connector search/card entrypoints with transport-only fakes (asyncio.Event barriers,
never flaky sleeps).
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from fastmcp.exceptions import ToolError
from mcp_core import pacing as pacing_mod
from mcp_core.cache import TTLCache

ROOT = Path(__file__).resolve().parents[4]


@pytest.mark.req("R-CACHE-AND-FAULT-ISOLATION.cache")
async def test_citilink_does_not_cache_unhealthy_search_or_card(monkeypatch):
    from citilink_connector import server

    monkeypatch.setattr(server, "_cache", TTLCache(ttl_s=300, max_entries=128))
    calls = 0

    async def unhealthy_search(url, extract_js, wait_ms, ctx):
        nonlocal calls
        calls += 1
        return {
            "title": "Ноутбуки",
            "items": [
                {
                    "product_id": "2169270",
                    "title": "Ноутбук Lenovo",
                    "price_rub": None,
                    "price_texts": {"attached": [], "other": []},
                    "url": "https://www.citilink.ru/product/noutbuk-2169270/",
                }
            ],
        }

    monkeypatch.setattr(server, "_cdp_render", unhealthy_search)
    search_res = await server.citilink_search("ноутбук")
    assert search_res.meta.healthy is False
    assert len(server._cache) == 0

    async def unhealthy_card(url, extract_js, wait_ms, ctx):
        return {
            "title": "Ноутбук Lenovo",
            "page_title": "Ноутбук Lenovo",
            "price_rub": None,
            "is_available": True,
        }

    monkeypatch.setattr(server, "_cdp_render", unhealthy_card)
    card_res = await server.citilink_card("https://www.citilink.ru/product/noutbuk-2169270/")
    assert card_res.meta.healthy is False
    assert len(server._cache) == 0


@pytest.mark.req("R-CACHE-AND-FAULT-ISOLATION.cache")
async def test_megamarket_does_not_cache_unhealthy_search_or_card(monkeypatch):
    from megamarket_connector import server

    monkeypatch.setattr(server, "_cache", TTLCache(ttl_s=300, max_entries=128))
    monkeypatch.setattr(server, "_address_cache", {server._address_cache_key(): ("addr-1", "suggest")})
    monkeypatch.setattr(server, "_search_params_cache", {"тест": {}})

    async def empty_search(api_path, body, ctx):
        return 200, json.dumps({"success": True, "items": [], "listingSize": 0})

    monkeypatch.setattr(server, "_cdp_post_json", empty_search)
    search_res = await server.megamarket_search("тест")
    assert search_res.meta.healthy is False
    assert len(server._cache) == 0

    async def unpriced_card(api_path, body, ctx):
        return 200, json.dumps({"success": True, "goods": {"title": "Чайник", "isAvailable": True}})

    monkeypatch.setattr(server, "_cdp_post_json", unpriced_card)
    card_res = await server.megamarket_card("123456")
    assert card_res.meta.healthy is False
    assert len(server._cache) == 0


@pytest.mark.req("R-CACHE-AND-FAULT-ISOLATION.cache")
async def test_avito_search_does_not_cache_unhealthy_and_card_caches_healthy_only(monkeypatch):
    from avito_connector import server

    monkeypatch.setattr(server, "_cache", TTLCache(ttl_s=300, max_entries=256))
    monkeypatch.setattr(server, "_min_gap", 0.0)

    async def unhealthy_fetch(url, ctx):
        return 200, json.dumps({"totalCount": 42, "items": []}), "cdp"

    monkeypatch.setattr(server, "_fetch", unhealthy_fetch)
    search_res = await server.avito_search("ноутбук")
    assert search_res.meta.healthy is False
    assert len(server._cache) == 0

    # Healthy avito_card (real captured fixture) caches on second call and coalesces concurrent calls.
    healthy_html = (ROOT / "packages/avito-connector/tests/fixtures/item_page_7924452716.html").read_text(
        encoding="utf-8"
    )
    entered = asyncio.Event()
    release = asyncio.Event()
    card_calls = 0

    async def fake_item_page(url, ctx):
        nonlocal card_calls
        card_calls += 1
        entered.set()
        await release.wait()
        return 200, healthy_html, "cdp"

    monkeypatch.setattr(server, "_fetch_item_page", fake_item_page)
    t1 = asyncio.create_task(server.avito_card("7924452716"))
    try:
        await asyncio.wait_for(entered.wait(), timeout=0.5)
    except TimeoutError:
        release.set()
        await t1
        raise
    t2 = asyncio.create_task(server.avito_card("7924452716"))
    await asyncio.sleep(0)
    release.set()

    c1, c2 = await asyncio.gather(t1, t2)
    assert c1.meta.healthy is True
    assert c1.price_rub is not None and c2.price_rub == c1.price_rub
    assert c1.tier_used == "cdp"
    assert c2.tier_used == "cache"
    assert card_calls == 1


@pytest.mark.req("R-CACHE-AND-FAULT-ISOLATION.cache")
async def test_ozon_search_does_not_cache_unhealthy_empty_payload(monkeypatch):
    from ozon_connector import server

    monkeypatch.setattr(server, "_cache", TTLCache(ttl_s=300, max_entries=64))
    monkeypatch.setattr(server, "_min_gap", 0.0)

    empty_composer = json.dumps({"widgetStates": {"tileGridDesktop-1": json.dumps({"items": []})}})
    calls = 0

    async def fake_sync_bounded(fn, url, proxy, *, timeout_s):
        nonlocal calls
        calls += 1
        return 200, empty_composer

    monkeypatch.setattr(server, "_run_sync_bounded", fake_sync_bounded)
    res = await server.ozon_search("несуществующий товар")
    assert res.count == 0
    assert res.meta.healthy is False
    assert len(server._cache) == 0


@pytest.mark.req("R-CACHE-AND-FAULT-ISOLATION.cache")
async def test_wb_search_and_card_do_not_cache_unhealthy_responses(monkeypatch):
    from wb_connector import server

    monkeypatch.setattr(server, "_cache", TTLCache(ttl_s=300, max_entries=256))
    monkeypatch.setattr(server, "_min_gap", 0.0)

    # Empty v9 + failed legacy fallback => empty unhealthy response must NOT enter cache.
    async def empty_v9(client, url):
        return 200, json.dumps({"products": [], "total": 0}), None

    async def failed_legacy(query, dest, page, ctx):
        raise server.TransportDownError("legacy down", provider="wb")

    monkeypatch.setattr(server, "_safe_get_text", empty_v9)
    monkeypatch.setattr(server, "_search_via_search_goods", failed_legacy)
    res = await server.wb_search("тест")
    assert res.meta is not None and res.meta.healthy is False
    assert len(server._cache) == 0

    # wb_card with unhealthy warning (in-stock item with no price) must NOT enter cache.
    unhealthy_card_body = json.dumps(
        {
            "products": [
                {
                    "id": 12345,
                    "name": "Товар без цены",
                    "brand": "Brand",
                    "sizes": [{"stocks": [{"wh": 1, "qty": 5}]}],
                }
            ]
        }
    )

    async def unhealthy_card_get(client, url):
        return 200, unhealthy_card_body, None

    monkeypatch.setattr(server, "_safe_get_text", unhealthy_card_get)
    card_res = await server.wb_card([12345])
    assert card_res.meta.healthy is False
    assert len(server._cache) == 0


@pytest.mark.req("R-CACHE-AND-FAULT-ISOLATION.cache")
async def test_dns_search_coalesces_concurrent_identical_requests(monkeypatch):
    from dns_connector import server

    monkeypatch.setattr(server, "_cache", TTLCache(ttl_s=300, max_entries=128))
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def fake_render(url, ctx):
        nonlocal calls
        calls += 1
        entered.set()
        await release.wait()
        return {
            "title": "Поиск",
            "items": [
                {
                    "product_id": "b7a1667f9b19ed20",
                    "title": "Ноутбук Lenovo",
                    "price_rub": 52999.0,
                    "price_text": "52 999 ₽",
                    "url": "https://www.dns-shop.ru/product/b7a1667f9b19ed20/",
                }
            ],
        }

    monkeypatch.setattr(server, "_render_search", fake_render)
    t1 = asyncio.create_task(server.dns_search("ноутбук"))
    try:
        await asyncio.wait_for(entered.wait(), timeout=0.5)
    except TimeoutError:
        release.set()
        await t1
        raise
    t2 = asyncio.create_task(server.dns_search("ноутбук"))
    await asyncio.sleep(0)
    release.set()

    r1, r2 = await asyncio.gather(t1, t2)
    assert calls == 1
    assert r1.tier_used == "cdp"
    assert r2.tier_used == "cache"


@pytest.mark.req("R-CACHE-AND-FAULT-ISOLATION.no-retry-429")
async def test_wb_impersonated_429_does_not_fall_back_to_second_http_request(monkeypatch):
    from wb_connector import server

    monkeypatch.setattr(server, "_cache", TTLCache(ttl_s=300, max_entries=256))
    monkeypatch.setattr(server, "_min_gap", 0.0)
    impersonated_calls = 0
    budgeted_calls = 0

    async def fake_impersonated(url):
        nonlocal impersonated_calls
        impersonated_calls += 1
        return 429, "slow down", None

    async def forbidden_budgeted(client, url):
        nonlocal budgeted_calls
        budgeted_calls += 1
        raise AssertionError("HTTP 429 from impersonated transport must not trigger a second HTTP request")

    monkeypatch.setattr(server, "_impersonated_get_text", fake_impersonated)
    monkeypatch.setattr(server, "_budgeted_get_text", forbidden_budgeted)

    status, _text, _err = await server._safe_get_text(
        object(), "https://search.wb.ru/exactmatch/ru/common/v9/search?q=x"
    )
    assert status == 429
    assert impersonated_calls == 1
    assert budgeted_calls == 0


@pytest.mark.req("R-CACHE-AND-FAULT-ISOLATION.no-retry-429", "R-CACHE-AND-FAULT-ISOLATION.cooldown-propagation")
async def test_ozon_tier1_429_does_not_fall_back_to_cdp(monkeypatch):
    from ozon_connector import server

    monkeypatch.setattr(server, "_cache", TTLCache(ttl_s=300, max_entries=64))
    monkeypatch.setattr(server, "_min_gap", 0.0)
    pacing_mod.host_cooldowns().reset()
    tier1_calls = 0
    cdp_calls = 0

    async def tier1_429(fn, url, proxy, *, timeout_s):
        nonlocal tier1_calls
        tier1_calls += 1
        return 429, "rate limited"

    async def forbidden_cdp(api_url, ctx):
        nonlocal cdp_calls
        cdp_calls += 1
        raise AssertionError("HTTP 429 on Tier-1 must not retry through CDP")

    monkeypatch.setattr(server, "_run_sync_bounded", tier1_429)
    monkeypatch.setattr(server, "_cdp_fetch_json", forbidden_cdp)

    with pytest.raises(ToolError) as exc_info:
        await server.ozon_search("iphone")
    payload = json.loads(str(exc_info.value))
    assert payload["error"] == "rate_limited"
    assert tier1_calls == 1
    assert cdp_calls == 0
    assert pacing_mod.host_cooldowns().active("www.ozon.ru") is not None

    # A second call while cooled down must fast-fail without hitting Tier-1 or CDP.
    with pytest.raises(ToolError) as exc_info2:
        await server.ozon_search("macbook")
    assert json.loads(str(exc_info2.value))["error"] == "rate_limited"
    assert tier1_calls == 1
    assert cdp_calls == 0


@pytest.mark.req("R-CACHE-AND-FAULT-ISOLATION.no-retry-429")
async def test_lamoda_graphql_https_429_does_not_fall_back_to_cdp(monkeypatch):
    from lamoda_connector import server

    monkeypatch.setattr(server, "_cache", TTLCache(ttl_s=300, max_entries=128))
    monkeypatch.setattr(server, "_min_gap", 0.0)
    cdp_calls = 0

    async def https_429(query, sku):
        return 429, "rate limited"

    async def forbidden_cdp(query, ctx):
        nonlocal cdp_calls
        cdp_calls += 1
        raise AssertionError("HTTP 429 on GraphQL HTTPS must not retry through CDP")

    monkeypatch.setattr(server, "_graphql_via_https", https_429)
    monkeypatch.setattr(server, "_graphql_via_cdp", forbidden_cdp)

    with pytest.raises(ToolError) as excinfo:
        await server.lamoda_card("MP002XM1RMM3")
    assert json.loads(str(excinfo.value))["error"] == "rate_limited"
    assert cdp_calls == 0


@pytest.mark.req("R-CACHE-AND-FAULT-ISOLATION.cooldown-propagation", "R-CITILINK-429-WARMUP.once")
async def test_citilink_429_after_warmup_records_host_cooldown(monkeypatch):
    from citilink_connector import server

    host_cooldowns = pacing_mod.host_cooldowns
    host_cooldowns().reset()
    monkeypatch.setattr(server, "_cache", TTLCache(ttl_s=300, max_entries=128))
    renders: list[str] = []

    async def always_429(url, extract_js, wait_ms):
        renders.append(url)
        raise server.NavBlocked(429, url)

    monkeypatch.setattr(server, "_render", always_429)
    try:
        with pytest.raises(ToolError) as excinfo:
            await server.citilink_search("ноутбук")
        payload = json.loads(str(excinfo.value))
        assert payload["error"] == "rate_limited"
        assert payload["retry_after_s"] == 600.0
        # Preserves R-CITILINK-429-WARMUP: search 429 -> one home page view -> 429 -> stop.
        assert len(renders) == 2
        assert renders[1] == server.HOME_URL
        assert host_cooldowns().remaining("www.citilink.ru") > 500.0
    finally:
        host_cooldowns().reset()


@pytest.mark.req("R-CACHE-AND-FAULT-ISOLATION.cache")
async def test_yandex_degraded_ldjson_search_is_not_cached(monkeypatch):
    from yandex_connector import server

    monkeypatch.setattr(server, "_cache", TTLCache(ttl_s=300, max_entries=64))
    degraded_html = (
        '<html><body><script type="application/ld+json">'
        + json.dumps(
            {
                "@type": "ItemList",
                "itemListElement": [
                    {
                        "item": {
                            "name": "Телефон Тест",
                            "url": "https://market.yandex.ru/card/telefon/123456789",
                            "offers": {"price": "19990"},
                        }
                    }
                ],
            }
        )
        + "</script></body></html>"
    )
    calls = 0

    async def fake_get(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        return 200, degraded_html

    monkeypatch.setattr(server, "get_text_with_retries", fake_get)
    first = await server.yandex_search("телефон")
    assert first.meta.healthy is False
    assert len(server._cache) == 0
    await server.yandex_search("телефон")
    assert calls == 2
