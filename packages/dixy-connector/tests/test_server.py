"""Offline tests for the Dixy (dixy.ru) MCP connector.

Only the CDP browser fetch seam (``_cdp_fetch``) is monkeypatched; all URL/slug
validation, Qrator wall detection, Klub Druzey Dixy (KDD) loyalty separation,
empty-search fallback suppression, weighted produce typing, cooldown
propagation, cache admission and selfcheck logic run their real production code
against captured fixtures.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
from dixy_connector import parser, server
from fastmcp.exceptions import ToolError
from mcp_core import resilience as R
from mcp_core.output_schema import registered_tools
from mcp_core.pacing import host_cooldowns
from mcp_core.sources import MARKETPLACE_PRICE_WORDING

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def _load_text(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch: pytest.MonkeyPatch) -> None:
    server._cache._data.clear()
    server._pacer.reset()
    host_cooldowns().reset()
    monkeypatch.setattr(server, "_min_gap", 0.0)


def _envelope(
    text: str,
    *,
    status: int = 200,
    retry_after: str | None = None,
    final_url: str = "https://dixy.ru/",
    body_cap_exceeded: bool = False,
) -> dict[str, Any]:
    return {
        "status": status,
        "retry_after": retry_after,
        "content_type": "application/json; charset=utf-8",
        "final_url": final_url,
        "text": text,
        "body_cap_exceeded": body_cap_exceeded,
    }


def _patch_fetch(monkeypatch: pytest.MonkeyPatch, envelopes: list[dict[str, Any]]) -> list[str]:
    calls: list[str] = []
    queue = [copy.deepcopy(e) for e in envelopes]

    async def fake_fetch(
        path: str,
        *,
        headers: dict[str, str],
        referrer: str | None = None,
        ctx: Any = None,
    ) -> dict[str, Any]:
        _ = headers, referrer, ctx
        server._check_cooldown()
        calls.append(path)
        return queue.pop(0) if len(queue) > 1 else copy.deepcopy(queue[0])

    monkeypatch.setattr(server, "_cdp_fetch", fake_fetch)
    return calls


# --- R-DIXY-CONNECTOR.hosts-and-slugs ---


@pytest.mark.req("R-DIXY-CONNECTOR.hosts-and-slugs")
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("banany-spelye-10e0074360", "banany-spelye-10e0074360"),
        (
            "https://dixy.ru/product/moloko-domik-v-derevne-32-950ml-ultrapasterizovannoe-2000066819/",
            "moloko-domik-v-derevne-32-950ml-ultrapasterizovannoe-2000066819",
        ),
        ("https://www.dixy.ru/product/banany-spelye-10e0074360", "banany-spelye-10e0074360"),
        ("https://dixy.ru:443/product/banany-spelye-10e0074360/", "banany-spelye-10e0074360"),
        ("http://dixy.ru:80/product/banany-spelye-10e0074360/", "banany-spelye-10e0074360"),
        ("/product/banany-spelye-10e0074360/", "banany-spelye-10e0074360"),
        # Reject bare numeric IDs (404 upstream), off-host, API/CDN hosts, ports, userinfo, control chars, bad dots, traversal
        ("2000066819", None),
        ("https://dixy.ru/product/2000066819/", None),
        ("https://api.dixy.ru/product/banany-spelye-10e0074360/", None),
        ("https://cdn.diginetica.net/product/banany-spelye-10e0074360/", None),
        ("https://evil.com/product/banany-spelye-10e0074360/", None),
        ("https://user:pass@dixy.ru/product/banany-spelye-10e0074360/", None),
        ("https://dixy.ru:8443/product/banany-spelye-10e0074360/", None),
        ("http://dixy.ru:8080/product/banany-spelye-10e0074360/", None),
        ("https://dixy.ru:/product/banany-spelye-10e0074360/", None),
        ("https://dixy.ru./product/banany-spelye-10e0074360/", None),
        ("https://.dixy.ru/product/banany-spelye-10e0074360/", None),
        ("https://dixy..ru/product/banany-spelye-10e0074360/", None),
        ("https://dixy.ru/product/banany-spelye-10e0074360/\n", None),
        ("https://dixy.ru/product/banany-spelye-10e0074360\x00/", None),
        ("https://dixy.ru/product/../personal/banany-spelye-10e0074360/", None),
        ("https://dixy.ru/catalog/molochnye-produkty/", None),
        ("//dixy.ru/product/banany-spelye-10e0074360/", None),
    ],
)
def test_extract_product_slug_strict(raw: str, expected: str | None) -> None:
    assert parser.extract_product_slug(raw) == expected


@pytest.mark.req("R-DIXY-CONNECTOR.hosts-and-slugs")
@pytest.mark.asyncio
async def test_card_rejects_bad_input_and_slug_mismatch_uncached(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ToolError) as exc_bad:
        await server.dixy_card("https://api.dixy.ru/product/banany-spelye-10e0074360/")
    assert json.loads(str(exc_bad.value))["error"] == "bad_request"

    # Upstream serves bananas card when milk slug was requested -> ParserDriftError, uncached
    calls = _patch_fetch(monkeypatch, [_envelope(_load_text("card_bananas.html"))])
    milk_slug = "moloko-domik-v-derevne-32-950ml-ultrapasterizovannoe-2000066819"
    with pytest.raises(ToolError) as exc_drift:
        await server.dixy_card(milk_slug)
    assert json.loads(str(exc_drift.value))["error"] == "parser_drift"
    assert server._cache.get(f"card:{milk_slug}") is None
    assert calls == [f"/product/{milk_slug}/"]


# --- R-DIXY-CONNECTOR.prices-kdd-weighted ---


@pytest.mark.req("R-DIXY-CONNECTOR.prices-kdd-weighted")
@pytest.mark.asyncio
async def test_search_regular_promo_kdd_and_weighted_truth(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_fetch(monkeypatch, [_envelope(_load_text("search_milk.json"))])
    res = await server.dixy_search("молоко")
    assert res.meta.healthy is True
    assert res.total_results == 399
    assert res.total_pages == 14
    by_xml = {it.xml_id: it for it in res.items}

    # Regular non-discounted: oldPriceSimple == priceSimple -> old_price_rub MUST be None
    reg = by_xml["2000066819"]
    assert reg.product_id == "moloko-domik-v-derevne-32-950ml-ultrapasterizovannoe-2000066819"
    assert reg.price_rub == 129.99
    assert reg.old_price_rub is None
    assert reg.card_price_rub is None
    assert reg.is_weighted is False
    assert reg.unit_price_rub is None  # packaged шт never fabricates per-kg from gross weight

    # Everyday promo (status="in-time", yellow badge): 89.99 / old 99.99
    promo = by_xml["2000271385"]
    assert promo.price_rub == 89.99
    assert promo.old_price_rub == 99.99
    assert promo.discount_percent == 10
    assert promo.card_price_rub is None

    # Klub Druzey Dixy (status="kdd", "-15% по карте"): everyday=189.90, card_price_rub=159.90, old_price_rub=None!
    kdd = by_xml["2000335387"]
    assert kdd.price_rub == 189.90
    assert kdd.card_price_rub == 159.90
    assert kdd.old_price_rub is None
    assert kdd.discount_percent is None
    assert kdd.promo_condition and "по карте" in kdd.promo_condition.lower()

    # Weighted produce (bananas 10E0074360): per-kg 139.99 / old 144.99, min_order_quantum=0.7
    _patch_fetch(monkeypatch, [_envelope(_load_text("search_bananas.json"))])
    ban_res = await server.dixy_search("бананы")
    assert ban_res.meta.healthy is True
    ban_by_xml = {it.xml_id: it for it in ban_res.items}

    ban = ban_by_xml["10E0074360"]
    assert ban.product_id == "banany-spelye-10e0074360"
    assert ban.price_rub == 139.99
    assert ban.old_price_rub == 144.99
    assert ban.unit == "кг"
    assert ban.is_weighted is True
    assert ban.unit_price_rub == 139.99
    assert ban.unit_price_unit == "кг"
    assert ban.min_order_quantum == 0.7

    # OOS item clears stale priceSimple/oldPriceSimple/card_price/unit_price strictly to None
    oos_raw = json.loads(_load_text("search_bananas.json"))[0]["cards"][0]
    oos_raw["canBuy"] = False
    oos_item = parser.parse_search_item(oos_raw)
    assert oos_item.is_available is False
    assert oos_item.price_rub is None
    assert oos_item.old_price_rub is None
    assert oos_item.card_price_rub is None
    assert oos_item.unit_price_rub is None
    assert oos_item.discount_percent is None

    # P1: Non-kg weighted item ("100 г") must NEVER be disguised as ₽/кг
    per_100g = parser.parse_search_item(
        {
            "id": "1",
            "xml_id": "999",
            "code": "syr-vesovoy-999",
            "title": "Сыр весовой",
            "priceSimple": "120.00",
            "oldPriceSimple": "120.00",
            "canBuy": True,
            "variant": "весовой",
            "symbol": "100 г",
            "realSymbol": "100 г",
        }
    )
    assert per_100g.is_weighted is True
    assert per_100g.price_rub == 120.0
    assert per_100g.unit == "100 г"
    assert per_100g.unit_price_rub is None
    assert per_100g.unit_price_unit is None

    # P1: Container repr() must never leak into catalog_id
    nested_id = parser.parse_search_item({"id": {"nested": 1}, "code": "test-slug-1", "title": "Тест"})
    assert nested_id.catalog_id is None


@pytest.mark.req("R-DIXY-CONNECTOR.prices-kdd-weighted")
@pytest.mark.asyncio
async def test_cards_milk_and_weighted_bananas(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_fetch(monkeypatch, [_envelope(_load_text("card_milk.html"))])
    milk = await server.dixy_card(
        "https://dixy.ru/product/moloko-domik-v-derevne-32-950ml-ultrapasterizovannoe-2000066819/"
    )
    assert milk.meta.healthy is True
    assert milk.xml_id == "2000066819"
    assert milk.price_rub == 129.99
    assert milk.old_price_rub is None
    assert milk.brand == "Домик в деревне"
    assert milk.description and "Домик в деревне" in milk.description
    assert milk.rating == 4.9

    _patch_fetch(monkeypatch, [_envelope(_load_text("card_bananas.html"))])
    ban = await server.dixy_card("banany-spelye-10e0074360")
    assert ban.meta.healthy is True
    assert ban.xml_id == "10E0074360"
    assert ban.price_rub == 139.99
    assert ban.old_price_rub == 144.99
    assert ban.is_weighted is True
    assert ban.unit_price_rub == 139.99
    assert ban.unit_price_unit == "кг"
    assert ban.min_order_quantum == 0.7


# --- R-DIXY-CONNECTOR.empty-and-health ---


@pytest.mark.req("R-DIXY-CONNECTOR.empty-and-health")
@pytest.mark.asyncio
async def test_empty_fallback_suppressed_all_oos_card_only_and_drift(monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. Real captured empty search carries 2 fallback cards with search_info.empty=true -> MUST suppress!
    _patch_fetch(monkeypatch, [_envelope(_load_text("search_empty.json"))])
    empty_res = await server.dixy_search("zzzxxyy99887766qqq")
    assert empty_res.count == 0
    assert empty_res.total_results == 0
    assert empty_res.items == []
    assert empty_res.meta.healthy is True
    assert any(w.startswith("info:no_results:") for w in empty_res.meta.warnings)

    # 2. All-OOS search stays healthy with info:all_out_of_stock
    all_oos = json.loads(_load_text("search_milk.json"))
    for c in all_oos[0]["cards"]:
        c["canBuy"] = False
    _patch_fetch(monkeypatch, [_envelope(json.dumps(all_oos, ensure_ascii=False))])
    oos_res = await server.dixy_search("нет в наличии")
    assert oos_res.meta.healthy is True
    assert all(it.price_rub is None for it in oos_res.items)
    assert any(w.startswith("info:all_out_of_stock:") for w in oos_res.meta.warnings)

    # 3. Card-only KDD item (priceSimple == oldPriceSimple under status="kdd") stays healthy with info:card_price_only
    card_only = json.loads(_load_text("search_milk.json"))
    kdd_only_card = next(c for c in card_only[0]["cards"] if c["xml_id"] == "2000335387")
    kdd_only_card["oldPriceSimple"] = kdd_only_card["priceSimple"]
    card_only[0]["cards"] = [kdd_only_card]
    _patch_fetch(monkeypatch, [_envelope(json.dumps(card_only, ensure_ascii=False))])
    co_res = await server.dixy_search("только по карте")
    assert co_res.meta.healthy is True
    assert co_res.items[0].price_rub is None
    assert co_res.items[0].card_price_rub == 159.90
    assert any(w.startswith("info:card_price_only:") for w in co_res.meta.warnings)

    # 4. Genuine price drift (in-stock regular items missing priceSimple) -> healthy=False, uncached
    broken = json.loads(_load_text("search_milk.json"))
    for c in broken[0]["cards"]:
        c["status"] = None
        c["badges"] = None
        c["priceSimple"] = "0"
    _patch_fetch(monkeypatch, [_envelope(json.dumps(broken, ensure_ascii=False))])
    drift_res = await server.dixy_search("битые цены")
    assert drift_res.meta.healthy is False
    assert any("no_prices_on_page" in w for w in drift_res.meta.warnings)
    assert server._cache.get(f"search:{parser.build_search_path('битые цены')}") is None


# --- R-DIXY-CONNECTOR.walls-cooldown-cache ---


@pytest.mark.req("R-DIXY-CONNECTOR.walls-cooldown-cache")
@pytest.mark.asyncio
async def test_qrator_wall_404_429_cooldown_and_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    # Qrator 403 Transaction ID -> challenge_required (qrator), uncached
    _patch_fetch(monkeypatch, [_envelope("Forbidden\nTransaction ID: 8377c393-0230", status=403)])
    with pytest.raises(ToolError) as exc_q:
        await server.dixy_search("молоко")
    assert json.loads(str(exc_q.value))["error"] == "challenge_required"
    assert server._pacer.consecutive_refusals == 1

    # HTTP 404 -> not_found
    _patch_fetch(monkeypatch, [_envelope("<html>404</html>", status=404)])
    with pytest.raises(ToolError) as exc_404:
        await server.dixy_card("nonexistent-product-9999")
    assert json.loads(str(exc_404.value))["error"] == "not_found"

    # HTTP 429 records host_cooldowns (default 30.0s when Retry-After absent) & fast-fails
    calls = _patch_fetch(monkeypatch, [_envelope("", status=429)])
    with pytest.raises(ToolError) as exc_429:
        await server.dixy_search("молоко")
    err_429 = json.loads(str(exc_429.value))
    assert err_429["error"] == "rate_limited"
    assert err_429["retry_after_s"] == pytest.approx(30.0, abs=1.0)
    assert host_cooldowns().active("dixy.ru") is not None
    with pytest.raises(ToolError) as exc_fast:
        await server.dixy_card("banany-spelye-10e0074360")
    assert json.loads(str(exc_fast.value))["error"] == "rate_limited"
    assert len(calls) == 1

    # Clear cooldown -> valid 200 clears pacer refusals & caches healthy result
    host_cooldowns().reset()
    calls_ok = _patch_fetch(monkeypatch, [_envelope(_load_text("search_milk.json"))])
    r1 = await server.dixy_search("молоко")
    r2 = await server.dixy_search("молоко")
    assert r1.tier_used == "cdp"
    assert r2.tier_used == "cache"
    assert len(calls_ok) == 1
    assert server._pacer.consecutive_refusals == 0

    # UTF-8 byte cap enforcement in JS fetch template & envelope handling
    assert "new TextEncoder().encode(text).length" in server._JS_FETCH
    _patch_fetch(monkeypatch, [_envelope("", body_cap_exceeded=True)])
    with pytest.raises(ToolError) as exc_cap:
        await server.dixy_card("banany-spelye-10e0074360")
    assert json.loads(str(exc_cap.value))["error"] == "transport_down"


# --- R-DIXY-CONNECTOR.selfcheck-and-contract ---


@pytest.mark.req("R-DIXY-CONNECTOR.selfcheck-and-contract")
@pytest.mark.asyncio
async def test_selfcheck_uncached_and_mcp_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    # Populate cache to prove selfcheck bypasses _cache
    server._cache.set(
        f"search:{parser.build_search_path('молоко', page=1, limit=15)}", json.loads(_load_text("search_milk.json"))
    )

    calls = _patch_fetch(
        monkeypatch,
        [_envelope(_load_text("search_milk.json")), _envelope(_load_text("card_milk.html"))],
    )
    sc = await server.dixy_selfcheck()
    assert sc.status == "success"
    assert sc.healthy is True
    assert sc.checks["search"].state == "healthy"
    assert sc.checks["card"].state == "healthy"
    assert len(calls) == 2

    # Price gate flips selfcheck to drift when all items lack everyday prices
    no_price = json.loads(_load_text("search_milk.json"))
    for c in no_price[0]["cards"]:
        c["status"] = None
        c["badges"] = None
        c["priceSimple"] = "0"
    _patch_fetch(monkeypatch, [_envelope(json.dumps(no_price, ensure_ascii=False))])
    sc_drift = await server.dixy_selfcheck()
    assert sc_drift.status == "drift_detected"
    assert sc_drift.checks["search"].reason == "no_prices"

    # Selfcheck skips a slug-less item (bare xml_id fallback) and picks the first real slug
    slugless_first = json.loads(_load_text("search_milk.json"))
    slugless_first[0]["cards"][0]["url"] = ""
    slugless_first[0]["cards"][0].pop("code", None)
    second_slug = "moloko-khutorok-pasterizovannoe-otbornoe-tselnoe-900ml-2000271385"
    card2_html = _load_text("card_milk.html").replace(
        "moloko-domik-v-derevne-32-950ml-ultrapasterizovannoe-2000066819", second_slug
    )
    sc_calls = _patch_fetch(
        monkeypatch, [_envelope(json.dumps(slugless_first, ensure_ascii=False)), _envelope(card2_html)]
    )
    sc_skip = await server.dixy_selfcheck()
    assert sc_skip.status == "success"
    assert sc_calls[1] == f"/product/{second_slug}/"

    # MCP surface: exactly 2 read-only tools, no selfcheck, guide:// pointers, MARKETPLACE_PRICE_WORDING
    tools = {t.name: t for t in registered_tools(server.mcp)}
    assert set(tools) == {"dixy_search", "dixy_card"}
    for name, tool in tools.items():
        assert tool.annotations is not None
        assert tool.annotations.readOnlyHint is True
        assert tool.annotations.destructiveHint is False
        assert f"guide://dixy/{name}" in (tool.description or "")
    assert MARKETPLACE_PRICE_WORDING in (server.DixyCardResponse.model_fields["old_price_rub"].description or "")
    assert "store" not in server.DixyCardResponse.model_fields


@pytest.mark.req("R-DIXY-CONNECTOR.selfcheck-and-contract")
def test_init_element_data_handles_braces_and_escaped_quotes_in_strings() -> None:
    import time

    sample = (
        '<script>module.initElementData({"code":"test-slug-1","title":"Сыр \\"{special}\\" 100г",'
        '"priceSimple":"199.99","oldPriceSimple":"199.99","canBuy":true});</script>'
    )
    parsed = parser.extract_init_element_data(sample)
    assert parsed["code"] == "test-slug-1"
    assert parsed["title"] == 'Сыр "{special}" 100г'

    # P0 ReDoS regression: 5,000 unclosed ld+json tags must finish linearly (< 300 ms)
    t0 = time.perf_counter()
    assert parser.extract_ld_json_product('<script type="application/ld+json">' * 5000) is None
    assert (time.perf_counter() - t0) < 0.30

    # P1: Committed HTML fixtures must contain zero store street addresses
    for fname in ("card_milk.html", "card_bananas.html"):
        raw = _load_text(fname)
        assert "Южнобутовская" not in raw
        assert "117042" not in raw


@pytest.mark.req("R-DIXY-CONNECTOR.walls-cooldown-cache")
@pytest.mark.asyncio
async def test_timeout_non_int_status_and_drift_does_not_clear_pacer(monkeypatch: pytest.MonkeyPatch) -> None:
    from contextlib import asynccontextmanager

    # P1: TimeoutError inside _cdp_fetch -> error="timeout" (UpstreamTimeoutError), not transport_down
    @asynccontextmanager
    async def fake_open_page(*args: Any, **kwargs: Any):
        class _SlowPage:
            async def evaluate(self, *a: Any, **kw: Any) -> Any:
                raise TimeoutError("evaluate timed out")

        yield _SlowPage()

    monkeypatch.setattr(server, "open_page", fake_open_page)
    with pytest.raises(ToolError) as exc_to:
        await server.dixy_search("молоко")
    assert json.loads(str(exc_to.value))["error"] == "timeout"

    # P2: non-integer status string in envelope -> parser_drift
    _patch_fetch(
        monkeypatch, [{"status": "oops", "text": "", "final_url": "https://dixy.ru/", "body_cap_exceeded": False}]
    )
    with pytest.raises(ToolError) as exc_st:
        await server.dixy_card("banany-spelye-10e0074360")
    assert json.loads(str(exc_st.value))["error"] == "parser_drift"

    # P2: HTTP 200 with garbage non-JSON listing must NOT clear pacer refusals
    server._pacer.record_refusal()
    assert server._pacer.consecutive_refusals == 1
    _patch_fetch(monkeypatch, [_envelope("not json", status=200)])
    with pytest.raises(ToolError) as exc_bad_json:
        await server.dixy_search("молоко")
    assert json.loads(str(exc_bad_json.value))["error"] == "parser_drift"
    assert server._pacer.consecutive_refusals == 1

    # In-page AbortError / TimeoutError fetch_error -> error="timeout"; network error -> transport_down
    _patch_fetch(monkeypatch, [{"status": 0, "fetch_error": "TimeoutError: signal timed out"}])
    with pytest.raises(ToolError) as exc_abort:
        await server.dixy_card("banany-spelye-10e0074360")
    assert json.loads(str(exc_abort.value))["error"] == "timeout"

    _patch_fetch(monkeypatch, [{"status": 0, "fetch_error": "TypeError: Failed to fetch"}])
    with pytest.raises(ToolError) as exc_net:
        await server.dixy_card("banany-spelye-10e0074360")
    assert json.loads(str(exc_net.value))["error"] == "transport_down"


@pytest.mark.req("R-DIXY-CONNECTOR.prices-kdd-weighted")
def test_cashback_badge_mixed_oos_card_only_and_unicode_format_chars() -> None:
    # Cashback-only badge mentioning card/club must NOT erase everyday price_rub
    cashback_item = parser.parse_search_item(
        {
            "code": "moloko-test-1",
            "title": "Молоко 3.2%",
            "canBuy": True,
            "priceSimple": "129.99",
            "oldPriceSimple": "129.99",
            "badges": [{"title": "Кэшбэк 5% по карте"}],
        }
    )
    assert cashback_item.price_rub == 129.99
    assert cashback_item.card_price_rub is None

    # Mixed OOS + card-only page stays healthy (no false no_prices_on_page)
    mixed_block = [
        {
            "pagenData": {"element_count": 2, "pages_count": 1},
            "cards": [
                {
                    "code": "item-oos-1",
                    "title": "Товар 1",
                    "canBuy": False,
                    "priceSimple": "99.90",
                },
                {
                    "code": "item-kdd-2",
                    "title": "Товар 2",
                    "canBuy": True,
                    "status": "kdd",
                    "priceSimple": "79.90",
                    "oldPriceSimple": "79.90",
                },
            ],
        }
    ]
    _resp, warns = parser.parse_search_payload(mixed_block, query="x", page=1, tier="cdp")
    assert R.health_warnings(warns) == []
    assert any(w.startswith("info:card_price_only") for w in warns)

    # Title-less OOS item + healthy in-stock item must flag title_missing drift (unhealthy)
    titleless_oos = [
        {
            "pagenData": {"element_count": 2, "pages_count": 1},
            "cards": [
                {"code": "item-oos-3", "title": "", "canBuy": False, "priceSimple": "0"},
                {"code": "item-ok-4", "title": "Сыр", "canBuy": True, "priceSimple": "219.90"},
            ],
        }
    ]
    _resp2, warns2 = parser.parse_search_payload(titleless_oos, query="x", page=1, tier="cdp")
    assert any(w.startswith("title_missing:") for w in R.health_warnings(warns2))

    # Unicode variation selector and format char rejected in slugs / URLs
    assert parser.extract_product_slug("banany-spelye-10e0074360\ufe0f") is None
    assert parser.extract_product_slug("https://dixy.ru/product/banany-spelye-10e0074360\u2060/") is None
