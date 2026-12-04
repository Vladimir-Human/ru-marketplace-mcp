"""Offline tests for the Azbuka Vkusa (av.ru) MCP connector.

Only the CDP browser fetch seam (``_cdp_fetch``) is monkeypatched; all URL/ID
validation, Nuxt 3 decoding, ServicePipe wall detection, OOS/loyalty/weighted
price normalization, cooldown propagation, cache admission and selfcheck logic
run their real production code against captured fixtures.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
from av_connector import parser, server
from fastmcp.exceptions import ToolError
from mcp_core import resilience as R
from mcp_core.output_schema import registered_tools
from mcp_core.pacing import host_cooldowns
from mcp_core.sources import MARKETPLACE_PRICE_WORDING

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def _load_json(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _wrap_nuxt_html(search_block: dict[str, Any]) -> str:
    """Wrap a captured catalog-/search dict in a genuine Nuxt 3 compact array."""
    raw_list: list[Any] = [
        ["ShallowReactive", 1],
        {"data": 2},
        ["ShallowReactive", 3],
        {"catalog-/search": 4},
        search_block,
    ]
    return f'<!DOCTYPE html><html><body><script id="__NUXT_DATA__" type="application/json">{json.dumps(raw_list, ensure_ascii=False)}</script></body></html>'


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
    final_url: str = "https://av.ru/",
    body_cap_exceeded: bool = False,
) -> dict[str, Any]:
    return {
        "status": status,
        "retry_after": retry_after,
        "content_type": "text/html; charset=utf-8",
        "final_url": final_url,
        "text": text,
        "body_cap_exceeded": body_cap_exceeded,
    }


def _patch_fetch(monkeypatch: pytest.MonkeyPatch, envelopes: list[dict[str, Any]]) -> list[str]:
    calls: list[str] = []
    queue = [copy.deepcopy(e) for e in envelopes]

    async def fake_fetch(path: str, *, accept: str, ctx: Any) -> dict[str, Any]:
        _ = accept, ctx
        server._check_cooldown()
        calls.append(path)
        return queue.pop(0) if len(queue) > 1 else copy.deepcopy(queue[0])

    monkeypatch.setattr(server, "_cdp_fetch", fake_fetch)
    return calls


# --- R-AV-CONNECTOR.hosts-and-ids ---


@pytest.mark.req("R-AV-CONNECTOR.hosts-and-ids")
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("232715", "232715"),
        ("022975", "022975"),  # leading zero MUST be preserved
        ("1017888", "1017888"),
        ("https://av.ru/i/232715/", "232715"),
        ("https://www.av.ru/i/022975", "022975"),
        ("https://av.ru:443/i/388097/", "388097"),
        ("http://av.ru:80/i/388097/", "388097"),
        ("/i/269320/", "269320"),
        # Reject off-host, subdomains, fetch-only hosts, non-standard ports, userinfo, control chars, bad dots, traversal
        ("https://services-api.av.ru/i/232715/", None),
        ("https://images.av.ru/i/232715/", None),
        ("https://evil.com/i/232715/", None),
        ("https://av.ru.evil.com/i/232715/", None),
        ("https://user:pass@av.ru/i/232715/", None),
        ("https://av.ru:8443/i/232715/", None),
        ("http://av.ru:8080/i/232715/", None),
        ("https://av.ru:/i/232715/", None),
        ("https://av.ru./i/232715/", None),
        ("https://.av.ru/i/232715/", None),
        ("https://av..ru/i/232715/", None),
        ("https://av.ru/i/232715/\n", None),
        ("https://av.ru/i/232715\x00/", None),
        ("https://av.ru/i/../my-account/232715/", None),
        ("https://av.ru/i/%2e%2e/232715/", None),
        ("ftp://av.ru/i/232715/", None),
        ("//av.ru/i/232715/", None),
        ("123", None),
        ("abc123", None),
    ],
)
def test_extract_product_id_strict(raw: str, expected: str | None) -> None:
    assert parser.extract_product_id(raw) == expected


@pytest.mark.req("R-AV-CONNECTOR.hosts-and-ids")
@pytest.mark.asyncio
async def test_card_rejects_bad_input_and_sku_mismatch_uncached(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ToolError) as exc_bad:
        await server.av_card("https://services-api.av.ru/i/232715/")
    assert json.loads(str(exc_bad.value))["error"] == "bad_request"

    # Upstream returns code 388097 when 232715 was requested -> ParserDriftError, uncached
    wrong_card = _load_json("card_promo_388097.json")
    calls = _patch_fetch(monkeypatch, [_envelope(json.dumps(wrong_card, ensure_ascii=False))])
    with pytest.raises(ToolError) as exc_drift:
        await server.av_card("232715")
    assert json.loads(str(exc_drift.value))["error"] == "parser_drift"
    assert server._cache.get("card:232715") is None
    assert calls == ["/occ/api/products/232715"]


# --- R-AV-CONNECTOR.prices-and-weighted ---


@pytest.mark.req("R-AV-CONNECTOR.prices-and-weighted")
@pytest.mark.asyncio
async def test_search_weighted_promo_and_oos_truth(monkeypatch: pytest.MonkeyPatch) -> None:
    cheese_html = _wrap_nuxt_html(_load_json("search_cheese.json"))
    _patch_fetch(monkeypatch, [_envelope(cheese_html)])

    res = await server.av_search("сыр")
    assert res.meta.healthy is True
    assert res.total_results == 137
    by_id = {it.product_id: it for it in res.items}

    # PIECE_WEIGHT 600g -> price 1494 for 600g, unit_price 2490 per 1 kg
    burrata = by_id["382717"]
    assert burrata.price_rub == 1494.0
    assert burrata.unit_price_rub == 2490.0
    assert burrata.unit_price_unit == "кг"
    assert burrata.is_weighted is True
    assert burrata.weight_g == 600
    assert burrata.package_text == "600 г"

    # WEIGHT 200g -> price 238 for 200g, unit_price 1190 per 1 kg (never disguised as 238/kg)
    mozz = by_id["269320"]
    assert mozz.price_rub == 238.0
    assert mozz.unit_price_rub == 1190.0
    assert mozz.unit_price_unit == "кг"
    assert mozz.weight_g == 200
    assert mozz.weight_step_g == 200

    # PIECE everyday promo 229 / old 294 -> 22% discount
    brie = by_id["388097"]
    assert brie.price_rub == 229.0
    assert brie.old_price_rub == 294.0
    assert brie.discount_percent == 22
    assert brie.is_weighted is False
    assert brie.unit_price_rub is None

    # Now check real search_milk.json with OOS item 418105 carrying stale price 110 upstream
    milk_html = _wrap_nuxt_html(_load_json("search_milk.json"))
    _patch_fetch(monkeypatch, [_envelope(milk_html)])
    milk_res = await server.av_search("молоко")
    assert milk_res.meta.healthy is True
    milk_by_id = {it.product_id: it for it in milk_res.items}

    promo = milk_by_id["463858"]
    assert promo.price_rub == 59.9
    assert promo.old_price_rub == 75.0
    assert promo.discount_percent == 20

    oos = milk_by_id["418105"]
    assert oos.is_available is False
    assert oos.price_rub is None
    assert oos.old_price_rub is None
    assert oos.discount_percent is None
    assert oos.unit_price_rub is None


@pytest.mark.req("R-AV-CONNECTOR.prices-and-weighted")
@pytest.mark.asyncio
async def test_cards_weighted_promo_loyalty_and_zero_price_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    # Real captured promo card 388097
    _patch_fetch(monkeypatch, [_envelope(json.dumps(_load_json("card_promo_388097.json"), ensure_ascii=False))])
    c_promo = await server.av_card("https://av.ru/i/388097/")
    assert c_promo.meta.healthy is True
    assert c_promo.product_id == "388097"
    assert c_promo.price_rub == 229.0
    assert c_promo.old_price_rub == 294.0
    assert c_promo.brand == "Ришелье"
    assert c_promo.country == "Россия"

    # Real captured weighted cheese card 269320
    _patch_fetch(monkeypatch, [_envelope(json.dumps(_load_json("card_weight_269320.json"), ensure_ascii=False))])
    c_weight = await server.av_card("269320")
    assert c_weight.meta.healthy is True
    assert c_weight.price_rub == 238.0
    assert c_weight.unit_price_rub == 1190.0
    assert c_weight.unit_price_unit == "кг"
    assert c_weight.is_weighted is True

    # Real captured banana card 232715 (1 kg)
    _patch_fetch(monkeypatch, [_envelope(json.dumps(_load_json("card_banana_232715.json"), ensure_ascii=False))])
    c_ban = await server.av_card("232715")
    assert c_ban.price_rub == 278.0
    assert c_ban.unit_price_rub == 278.0
    assert c_ban.rating == 3.6
    assert c_ban.review_count == 74

    # Loyalty Vkusomania card-only + zero price never becomes 0
    loyalty_raw = _load_json("card_promo_388097.json")
    loyalty_raw["priceData"] = {"price": 0, "vkusomaniaPrice": 199.0}
    card_out, warnings = parser.parse_card_payload(loyalty_raw, requested_id="388097", tier="cdp")
    assert card_out.price_rub is None
    assert card_out.card_price_rub == 199.0
    assert card_out.unit_price_rub is None
    assert any(w.startswith("info:card_price_only:") for w in warnings)

    # Label-driven loyalty card ("по карте Вкусомания") separates card price from everyday oldPrice
    label_loyalty = _load_json("card_promo_388097.json")
    label_loyalty["priceData"] = {"price": 199.0, "oldPrice": 250.0}
    label_loyalty["labelsData"] = [{"type": "PRICE", "text": "по карте Вкусомания"}]
    card_lbl, _ = parser.parse_card_payload(label_loyalty, requested_id="388097", tier="cdp")
    assert card_lbl.card_price_rub == 199.0
    assert card_lbl.price_rub == 250.0
    assert card_lbl.old_price_rub is None
    assert card_lbl.discount_percent is None

    # Container repr() must never leak into product_id
    bad_code_item = parser.parse_search_item({"code": {"nested": 1}, "name": "Тест", "priceData": {"price": 100}})
    assert bad_code_item.product_id == ""
    with pytest.raises(ValueError, match="mismatch"):
        parser.parse_card_payload({"code": {"nested": 1}, "name": "Тест"}, requested_id="{'nested': 1}", tier="cdp")


# --- R-AV-CONNECTOR.empty-and-health ---


@pytest.mark.req("R-AV-CONNECTOR.empty-and-health")
@pytest.mark.asyncio
async def test_empty_all_oos_card_only_healthy_and_drift_unhealthy(monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. Real captured empty search
    empty_html = _wrap_nuxt_html(_load_json("search_empty.json"))
    _patch_fetch(monkeypatch, [_envelope(empty_html)])
    empty_res = await server.av_search("zzzxxyy99887766qqq")
    assert empty_res.count == 0
    assert empty_res.total_results == 0
    assert empty_res.meta.healthy is True
    assert any(w.startswith("info:no_results:") for w in empty_res.meta.warnings)

    # 2. All-OOS search stays healthy with info:all_out_of_stock
    milk_block = _load_json("search_milk.json")
    oos_only = copy.deepcopy(milk_block)
    oos_only["results"] = [it for it in milk_block["results"] if it["code"] == "418105"]
    _patch_fetch(monkeypatch, [_envelope(_wrap_nuxt_html(oos_only))])
    oos_res = await server.av_search("козье молоко")
    assert oos_res.count == 1
    assert oos_res.items[0].price_rub is None
    assert oos_res.meta.healthy is True
    assert any(w.startswith("info:all_out_of_stock:") for w in oos_res.meta.warnings)

    # 3. Genuine price drift (in-stock item with no price and no card price) flips healthy=False and is uncached
    broken = copy.deepcopy(milk_block)
    for it in broken["results"]:
        it["stockData"] = {"stockLevel": 10, "status": {"code": "inStock"}}
        it["priceData"] = {}
    _patch_fetch(monkeypatch, [_envelope(_wrap_nuxt_html(broken))])
    drift_res = await server.av_search("сломанный запрос")
    assert drift_res.meta.healthy is False
    assert any("no_prices_on_page" in w for w in drift_res.meta.warnings)
    assert server._cache.get(f"search:{parser.build_search_path('сломанный запрос')}") is None


# --- R-AV-CONNECTOR.walls-cooldown-cache ---


@pytest.mark.req("R-AV-CONNECTOR.walls-cooldown-cache")
@pytest.mark.asyncio
async def test_servicepipe_wall_404_429_cooldown_and_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    # ServicePipe JS loader wall -> challenge_required, uncached
    sp_html = '<html><head><noscript><meta http-equiv="refresh" content="0; url=/exhkqyad"></noscript></head><script src="https://servicepipe.tech/loaders/abc.js"></script><div id="id_spinner"><js-challenge-loader></js-challenge-loader></div></html>'
    _patch_fetch(monkeypatch, [_envelope(sp_html)])
    with pytest.raises(ToolError) as exc_sp:
        await server.av_search("сыр")
    assert json.loads(str(exc_sp.value))["error"] == "challenge_required"
    assert server._pacer.consecutive_refusals == 1

    # HTTP 450 VPN wall -> challenge_required
    _patch_fetch(monkeypatch, [_envelope("<title>Кажется, вы используете VPN</title>", status=450)])
    with pytest.raises(ToolError) as exc_450:
        await server.av_card("232715")
    assert json.loads(str(exc_450.value))["error"] == "challenge_required"

    # HTTP 404 -> not_found
    _patch_fetch(monkeypatch, [_envelope('{"messagedErrors":[{"code":"UnknownIdentifierException"}]}', status=404)])
    with pytest.raises(ToolError) as exc_404:
        await server.av_card("999999999")
    assert json.loads(str(exc_404.value))["error"] == "not_found"

    # HTTP 429 records host_cooldowns (Retry-After) & fast-fails subsequent calls
    calls = _patch_fetch(monkeypatch, [_envelope("", status=429, retry_after="45")])
    with pytest.raises(ToolError) as exc_429:
        await server.av_search("сыр")
    err_429 = json.loads(str(exc_429.value))
    assert err_429["error"] == "rate_limited"
    assert err_429["retry_after_s"] == pytest.approx(45.0, abs=1.0)
    assert host_cooldowns().active("av.ru") is not None
    # Second call fast-fails BEFORE calling fetch
    with pytest.raises(ToolError) as exc_fast:
        await server.av_card("232715")
    assert json.loads(str(exc_fast.value))["error"] == "rate_limited"
    assert len(calls) == 1

    # Clear cooldown -> valid 200 clears pacer refusals & caches healthy result
    host_cooldowns().reset()
    cheese_html = _wrap_nuxt_html(_load_json("search_cheese.json"))
    calls_ok = _patch_fetch(monkeypatch, [_envelope(cheese_html)])
    r1 = await server.av_search("сыр")
    r2 = await server.av_search("сыр")
    assert r1.tier_used == "cdp"
    assert r2.tier_used == "cache"
    assert len(calls_ok) == 1
    assert server._pacer.consecutive_refusals == 0

    # UTF-8 byte cap enforcement in JS fetch template & envelope handling
    assert "new TextEncoder().encode(text).length" in server._JS_FETCH
    _patch_fetch(monkeypatch, [_envelope("", body_cap_exceeded=True)])
    with pytest.raises(ToolError) as exc_cap:
        await server.av_card("232715")
    assert json.loads(str(exc_cap.value))["error"] == "transport_down"


# --- R-AV-CONNECTOR.selfcheck-and-contract ---


@pytest.mark.req("R-AV-CONNECTOR.selfcheck-and-contract")
@pytest.mark.asyncio
async def test_selfcheck_uncached_and_mcp_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    # Populate cache first to prove selfcheck bypasses _cache
    cheese_block = _load_json("search_cheese.json")
    server._cache.set(f"search:{parser.build_search_path('молоко')}", cheese_block)

    milk_html = _wrap_nuxt_html(_load_json("search_milk.json"))
    first_id = _load_json("search_milk.json")["results"][0]["code"]
    card_data = _load_json("card_promo_388097.json")
    card_data["code"] = first_id

    calls = _patch_fetch(
        monkeypatch,
        [_envelope(milk_html), _envelope(json.dumps(card_data, ensure_ascii=False))],
    )
    sc = await server.av_selfcheck()
    assert sc.status == "success"
    assert sc.healthy is True
    assert sc.checks["search"].state == "healthy"
    assert sc.checks["card"].state == "healthy"
    assert len(calls) == 2

    # Price gate flips selfcheck to drift when all items lack everyday prices
    no_price = _load_json("search_milk.json")
    for it in no_price["results"]:
        it["priceData"] = {}
    _patch_fetch(monkeypatch, [_envelope(_wrap_nuxt_html(no_price))])
    sc_drift = await server.av_selfcheck()
    assert sc_drift.status == "drift_detected"
    assert sc_drift.checks["search"].reason == "no_prices"

    # MCP surface: exactly 2 read-only tools, no selfcheck, guide:// pointers, MARKETPLACE_PRICE_WORDING
    tools = {t.name: t for t in registered_tools(server.mcp)}
    assert set(tools) == {"av_search", "av_card"}
    for name, tool in tools.items():
        assert tool.annotations is not None
        assert tool.annotations.readOnlyHint is True
        assert tool.annotations.destructiveHint is False
        assert f"guide://av/{name}" in (tool.description or "")
    assert MARKETPLACE_PRICE_WORDING in (server.AvCardResponse.model_fields["old_price_rub"].description or "")
    # Zero buyer review PII in card model
    assert "reviews" not in server.AvCardResponse.model_fields


@pytest.mark.req("R-AV-CONNECTOR.selfcheck-and-contract")
def test_nuxt_decoder_and_search_path_edges() -> None:
    import time

    # Cycle guard must terminate cleanly rather than recursing forever
    cyclic: list[Any] = [{"self": 0, "ok": 1}, "value"]
    decoded = parser.decode_nuxt_payload(cyclic)
    assert decoded["ok"] == "value"
    assert decoded["self"] is None
    assert "sort=price-asc" in parser.build_search_path("сыр", page=2, sort="price_asc")
    assert "page=1" in parser.build_search_path("сыр", page=2, sort="price_asc")

    # P0 ReDoS regression: 5,000 unclosed __NUXT_DATA__ tags must fail linearly (< 300 ms)
    t0 = time.perf_counter()
    with pytest.raises(ValueError):
        parser.extract_search_block_from_html('<script id="__NUXT_DATA__">' * 5000)
    assert (time.perf_counter() - t0) < 0.30


@pytest.mark.req("R-AV-CONNECTOR.walls-cooldown-cache")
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
        await server.av_search("молоко")
    assert json.loads(str(exc_to.value))["error"] == "timeout"

    # P2: non-integer status string in envelope -> parser_drift (not ValueError/transport_down)
    _patch_fetch(
        monkeypatch, [{"status": "oops", "text": "", "final_url": "https://av.ru/", "body_cap_exceeded": False}]
    )
    with pytest.raises(ToolError) as exc_st:
        await server.av_card("232715")
    assert json.loads(str(exc_st.value))["error"] == "parser_drift"

    # P2: HTTP 200 with garbage non-JSON card must NOT clear pacer refusals
    server._pacer.record_refusal()
    assert server._pacer.consecutive_refusals == 1
    _patch_fetch(monkeypatch, [_envelope("not valid json", status=200)])
    with pytest.raises(ToolError) as exc_bad_json:
        await server.av_card("232715")
    assert json.loads(str(exc_bad_json.value))["error"] == "parser_drift"
    assert server._pacer.consecutive_refusals == 1

    # In-page AbortError / TimeoutError fetch_error -> error="timeout"; network error -> transport_down
    _patch_fetch(monkeypatch, [{"status": 0, "fetch_error": "AbortError: The operation was aborted."}])
    with pytest.raises(ToolError) as exc_abort:
        await server.av_card("232715")
    assert json.loads(str(exc_abort.value))["error"] == "timeout"

    _patch_fetch(monkeypatch, [{"status": 0, "fetch_error": "TypeError: Failed to fetch"}])
    with pytest.raises(ToolError) as exc_net:
        await server.av_card("232715")
    assert json.loads(str(exc_net.value))["error"] == "transport_down"


@pytest.mark.req("R-AV-CONNECTOR.prices-and-weighted")
def test_cashback_label_mixed_oos_card_only_and_unicode_format_chars() -> None:
    # Cashback-only Vkusomania badge must NOT erase everyday price_rub
    cashback_item = parser.parse_search_item(
        {
            "code": "111222",
            "name": "Молоко 3.2%",
            "stockData": {"status": {"code": "inStock"}, "stockLevel": 5},
            "priceData": {"price": 159.0},
            "labelsData": [{"text": "Кэшбэк 10% Вкусомания"}],
        }
    )
    assert cashback_item.price_rub == 159.0
    assert cashback_item.card_price_rub is None

    # Mixed OOS + card-only page stays healthy (no false no_prices_on_page)
    mixed_block = {
        "pagination": {"totalNumberOfResults": 2, "numberOfPages": 1},
        "results": [
            {
                "code": "111223",
                "name": "Товар 1",
                "stockData": {"status": {"code": "outOfStock"}, "stockLevel": 0},
                "priceData": {"price": 100.0},
            },
            {
                "code": "111224",
                "name": "Товар 2",
                "stockData": {"status": {"code": "inStock"}, "stockLevel": 3},
                "priceData": {"price": 89.0, "isLoyaltyOnly": True},
            },
        ],
    }
    _resp, warns = parser.parse_search_payload(mixed_block, query="x", page=1, sort="popular", tier="cdp")
    assert R.health_warnings(warns) == []
    assert any(w.startswith("info:card_price_only") for w in warns)

    # Title-less OOS item + healthy in-stock item must flag title_missing drift (unhealthy)
    titleless_oos = {
        "pagination": {"totalNumberOfResults": 2, "numberOfPages": 1},
        "results": [
            {
                "code": "111225",
                "name": "",
                "stockData": {"status": {"code": "outOfStock"}, "stockLevel": 0},
                "priceData": {},
            },
            {
                "code": "111226",
                "name": "Сыр",
                "stockData": {"status": {"code": "inStock"}, "stockLevel": 5},
                "priceData": {"price": 249.0},
            },
        ],
    }
    _resp2, warns2 = parser.parse_search_payload(titleless_oos, query="x", page=1, sort="popular", tier="cdp")
    assert any(w.startswith("title_missing:") for w in R.health_warnings(warns2))

    # Unicode variation selector and format char rejected in product IDs / URLs
    assert parser.extract_product_id("232715\ufe0f") is None
    assert parser.extract_product_id("https://av.ru/i/232715\u2060/") is None
