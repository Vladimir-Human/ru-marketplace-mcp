"""Offline public-tool tests for the OnlineTrade.ru MCP connector.

Only the CDP browser render seam (``_cdp_render``) is monkeypatched; all input
validation, cp1251 query building, ServicePipe wall detection, price/club
separation, offer validation, cache admission and selfcheck verdicts execute
their real production code.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from fastmcp.tools import Tool
from mcp_core.errors import RateLimitedError, TransportDownError
from mcp_core.output_schema import registered_tools
from mcp_core.sources import MARKETPLACE_PRICE_WORDING
from mcp_core.transport.chrome_cdp import NavBlocked
from onlinetrade_connector import extract, server, settings

REPO_ROOT = Path(__file__).resolve().parents[3]

SEARCH_EXTRACTED = {
    "title": "Intel Core i5-14600K — купить в ОНЛАЙН ТРЕЙД.РУ",
    "page_url": "https://www.onlinetrade.ru/sitesearch.html?query=Intel+Core+i5-14600K",
    "empty_notice": False,
    "servicepipe_wall": False,
    "items": [
        {
            "product_id": "3954067",
            "title": "Процессор INTEL Core i5-14600KF LGA1700 OEM",
            "price_meta": None,
            "price_text": "23 149 ₽",
            "old_price_text": None,
            "old_price_marked": True,
            "club_price_text": None,
            "price_texts": {"attached": ["23 149 ₽"], "other": []},
            "mpn": "CM8071504821014",
            "rating_text": "5 звезд по 7 оценкам",
            "review_count_text": "7",
            "is_available": True,
            "url": "https://www.onlinetrade.ru/catalogue/protsessory-c342/intel/protsessor_intel_core_i5_14600kf_lga1700_oem_cm8071504821014-3954067.html",
            "image_url": "https://static.onlinetrade.ru/img/items/s/intel_core_i5_14600kf_lga1700_oem_2803050_1.jpg",
        },
        {
            "product_id": "3971487",
            "title": "Товар без цены",
            "price_meta": None,
            "price_text": None,
            "old_price_text": None,
            "old_price_marked": True,
            "club_price_text": "21 900 ₽",
            "price_texts": {"attached": [], "other": []},
            "mpn": None,
            "rating_text": None,
            "review_count_text": None,
            "is_available": True,
            "url": "",
            "image_url": None,
        },
    ],
}

CARD_EXTRACTED = {
    "product_id": "3954067",
    "title": "Процессор INTEL Core i5-14600KF LGA1700 OEM",
    "price_meta": "23149",
    "price_text": "23 149 ₽",
    "old_price_text": "24 949 ₽",
    "old_price_marked": True,
    "club_price_text": None,
    "price_texts": {"attached": ["23 149 ₽", "23 149"], "other": []},
    "mpn": "CM8071504821014",
    "rating_text": "5.0",
    "review_count_text": "7",
    "is_available": True,
    "canonical_url": "https://www.onlinetrade.ru/catalogue/protsessory-c342/intel/protsessor_intel_core_i5_14600kf_lga1700_oem_cm8071504821014-3954067.html",
    "page_url": "https://www.onlinetrade.ru/catalogue/protsessory-c342/intel/protsessor_intel_core_i5_14600kf_lga1700_oem_cm8071504821014-3954067.html",
    "page_title": "Процессор INTEL Core i5-14600KF — ОНЛАЙН ТРЕЙД.РУ",
    "not_found": False,
    "servicepipe_wall": False,
}


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch: pytest.MonkeyPatch) -> None:
    server._cache._data.clear()
    monkeypatch.setattr(server, "_min_gap", 0.0)


def _patch_render(monkeypatch: pytest.MonkeyPatch, payload: dict) -> list[str]:
    seen: list[str] = []

    async def fake_render(url: str, extract_js: str, wait_ms: int, ctx) -> dict:
        seen.append(url)
        return copy.deepcopy(payload)

    monkeypatch.setattr(server, "_cdp_render", fake_render)
    return seen


# ------------------------------------------------------------ onlinetrade_search ----


@pytest.mark.req("R-ONLINETRADE-CONNECTOR")
@pytest.mark.req("R-ONLINETRADE-CONNECTOR.hosts-cp1251", "R-ONLINETRADE-CONNECTOR.walls-cache-selfcheck")
async def test_search_parses_tiles_and_preserves_null_and_club_boundaries(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _patch_render(monkeypatch, SEARCH_EXTRACTED)

    result = await server.onlinetrade_search("ноутбук")

    assert seen == ["https://www.onlinetrade.ru/sitesearch.html?query=%ED%EE%F3%F2%E1%F3%EA"]
    assert result.status == "success"
    assert result.tier_used == "cdp"
    assert result.count == 2
    assert result.meta.healthy is True
    assert result.items[0].product_id == "3954067"
    assert result.items[0].price_rub == 23149.0
    assert result.items[0].mpn == "CM8071504821014"
    # Second tile has only club price -> everyday price_rub stays None, NEVER 0 or 21900.
    assert result.items[1].price_rub is None
    assert result.items[1].price_rub != 0
    assert result.items[1].club_price_rub == 21900.0

    # Validated healthy result enters cache.
    cached = await server.onlinetrade_search("ноутбук")
    assert cached.tier_used == "cache"
    assert len(seen) == 1


@pytest.mark.req("R-ONLINETRADE-CONNECTOR")
async def test_search_positive_empty_notice_returns_zero_items_not_drift(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_render(
        monkeypatch,
        {
            "title": "zzzz — ОНЛАЙН ТРЕЙД.РУ",
            "page_url": "https://www.onlinetrade.ru/sitesearch.html?query=zzzz",
            "items": [],
            "empty_notice": True,
            "servicepipe_wall": False,
        },
    )

    result = await server.onlinetrade_search("zzzz")
    assert result.status == "success"
    assert result.count == 0
    assert result.items == []
    assert result.meta.healthy is True
    assert any(w.startswith("info:no_results:") for w in result.meta.warnings)


@pytest.mark.req("R-ONLINETRADE-CONNECTOR")
async def test_search_unexplained_zero_tiles_is_parser_drift_and_never_cached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_render(
        monkeypatch,
        {
            "title": "Онлайн Трейд",
            "page_url": server.SEARCH_URL,
            "items": [],
            "empty_notice": False,
            "servicepipe_wall": False,
        },
    )

    with pytest.raises(ToolError) as caught:
        await server.onlinetrade_search("Intel Core i5")
    assert json.loads(str(caught.value))["error"] == "parser_drift"
    assert len(server._cache) == 0


@pytest.mark.req("R-ONLINETRADE-CONNECTOR")
async def test_search_rejects_whitespace_only_query_before_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_args, **_kwargs):
        raise AssertionError("transport must not be called for blank query")

    monkeypatch.setattr(server, "_cdp_render", boom)
    with pytest.raises(ToolError) as caught:
        await server.onlinetrade_search("   ")
    assert json.loads(str(caught.value))["error"] == "bad_request"


@pytest.mark.req("R-ONLINETRADE-CONNECTOR")
async def test_search_unhealthy_priceless_page_never_poisons_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """R-CACHE-VALIDATED: a degraded all-priceless search response must not enter _cache."""
    priceless = copy.deepcopy(SEARCH_EXTRACTED)
    priceless["items"][0]["price_text"] = None
    priceless["items"][0]["price_texts"] = {"attached": [], "other": []}
    calls = 0

    async def render(url: str, extract_js: str, wait_ms: int, ctx) -> dict:
        nonlocal calls
        calls += 1
        return copy.deepcopy(priceless if calls == 1 else SEARCH_EXTRACTED)

    monkeypatch.setattr(server, "_cdp_render", render)

    first = await server.onlinetrade_search("Intel Core i5")
    assert first.meta.healthy is False
    assert "no_prices_on_page" in first.meta.warnings
    assert len(server._cache) == 0

    second = await server.onlinetrade_search("Intel Core i5")
    assert second.tier_used == "cdp"
    assert second.meta.healthy is True
    assert second.items[0].price_rub == 23149.0
    assert calls == 2
    assert len(server._cache) == 1


@pytest.mark.req("R-ONLINETRADE-CONNECTOR")
async def test_search_shape_drift_warns_and_never_poisons_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    drifted = copy.deepcopy(SEARCH_EXTRACTED)
    for tile in drifted["items"]:
        tile.pop("price_text")
    _patch_render(monkeypatch, drifted)

    result = await server.onlinetrade_search("Intel Core i5")
    assert result.meta.healthy is False
    assert any(
        w.startswith("shape_drift: onlinetrade_search: missing items[].price_text") for w in result.meta.warnings
    )
    assert len(server._cache) == 0


@pytest.mark.parametrize(
    "wall_patch",
    [
        {"servicepipe_wall": True},
        {"page_url": "https://www.onlinetrade.ru/xpvnsulc/?back_location=https%3A%2F%2Fwww.onlinetrade.ru%2F"},
        {"title": "Доступ ограничен"},
    ],
)
@pytest.mark.req("R-ONLINETRADE-CONNECTOR")
async def test_search_rejects_servicepipe_wall_before_mapping_and_never_caches(
    monkeypatch: pytest.MonkeyPatch, wall_patch: dict
) -> None:
    _patch_render(monkeypatch, {**SEARCH_EXTRACTED, **wall_patch})

    def explode(_tile):
        pytest.fail("ServicePipe wall must be rejected before tile mapping")

    monkeypatch.setattr(server, "_search_item_from_tile", explode)
    with pytest.raises(ToolError) as caught:
        await server.onlinetrade_search("Intel Core i5")

    error = json.loads(str(caught.value))
    assert error["error"] == "challenge_required"
    assert error["provider"] == "onlinetrade"
    assert error["challenge_type"] == "servicepipe"
    assert error["requires_user_action"] is True
    assert error["retryable"] is True
    assert len(server._cache) == 0


@pytest.mark.req("R-ONLINETRADE-CONNECTOR")
async def test_search_maps_nav_blocked_429_and_403(monkeypatch: pytest.MonkeyPatch) -> None:
    async def block_429(*_args, **_kwargs):
        raise NavBlocked(429, server.SEARCH_URL)

    monkeypatch.setattr(server, "_cdp_render", block_429)
    with pytest.raises(ToolError) as caught:
        await server.onlinetrade_search("ssd")
    assert json.loads(str(caught.value))["error"] == "rate_limited"

    async def block_403(*_args, **_kwargs):
        raise NavBlocked(403, server.SEARCH_URL)

    monkeypatch.setattr(server, "_cdp_render", block_403)
    with pytest.raises(ToolError) as caught2:
        await server.onlinetrade_search("ssd")
    assert json.loads(str(caught2.value))["error"] == "transport_down"


# -------------------------------------------------------------- onlinetrade_card ----


@pytest.mark.req("R-ONLINETRADE-CONNECTOR")
async def test_card_accepts_bare_id_and_full_url_and_navigates_rebuilt_url(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _patch_render(monkeypatch, CARD_EXTRACTED)

    r1 = await server.onlinetrade_card("3954067")
    assert seen == ["https://www.onlinetrade.ru/catalogue/p-3954067.html"]
    assert r1.product_id == "3954067"
    assert r1.price_rub == 23149.0
    assert r1.old_price_rub == 24949.0
    assert r1.club_price_rub is None
    assert r1.mpn == "CM8071504821014"
    assert r1.rating == 5.0
    assert r1.review_count == 7
    assert r1.is_available is True
    assert r1.meta.healthy is True

    # Full URL with query/fragment hits the exact same canonical cache key and rebuilt URL.
    r2 = await server.onlinetrade_card(
        "https://www.onlinetrade.ru/catalogue/protsessory-c342/intel/"
        "protsessor_intel_core_i5_14600kf_lga1700_oem_cm8071504821014-3954067.html?utm=1#tabs"
    )
    assert r2.tier_used == "cache"
    assert len(seen) == 1


_HOSTILE_CARD_INPUTS = [
    "https://evil.example/catalogue/p-3954067.html",
    "https://onlinetrade.ru.evil.example/catalogue/p-3954067.html",
    "https://www.onlinetrade.ru@evil.example/catalogue/p-3954067.html",
    "http://127.0.0.1:9222/catalogue/p-3954067.html",
    "//evil.example/catalogue/p-3954067.html",
    "file:///etc/passwd#/catalogue/p-3954067.html",
    "javascript:fetch('/catalogue/p-3954067.html')",
    "https://www.onlinetrade.ru/member/orders-3954067.html",
    "https://www.onlinetrade.ru/basket.html?add=3954067",
    "https://www.onlinetrade.ru/catalogue/../../member/p-3954067.html",
    "0000",
    "123",
    "3954067?redirect=evil",
    "3954067#frag",
    "not-a-product",
]


@pytest.mark.parametrize("hostile", _HOSTILE_CARD_INPUTS)
@pytest.mark.req("R-ONLINETRADE-CONNECTOR")
async def test_card_rejects_hostile_and_malformed_inputs_before_transport(
    monkeypatch: pytest.MonkeyPatch, hostile: str
) -> None:
    def boom(*_args, **_kwargs):
        raise AssertionError(f"card must not navigate hostile input: {hostile!r}")

    monkeypatch.setattr(server, "_cdp_render", boom)
    with pytest.raises(ToolError) as caught:
        await server.onlinetrade_card(hostile)
    assert json.loads(str(caught.value))["error"] == "bad_request"


@pytest.mark.req("R-ONLINETRADE-CONNECTOR")
async def test_card_handles_not_found_and_404_without_caching(monkeypatch: pytest.MonkeyPatch) -> None:
    async def nav_404(*_args, **_kwargs):
        raise NavBlocked(404, "https://www.onlinetrade.ru/catalogue/p-9999999.html")

    monkeypatch.setattr(server, "_cdp_render", nav_404)
    with pytest.raises(ToolError) as caught:
        await server.onlinetrade_card("9999999")
    assert json.loads(str(caught.value))["error"] == "not_found"
    assert len(server._cache) == 0

    _patch_render(
        monkeypatch, {**CARD_EXTRACTED, "title": None, "price_meta": None, "price_text": None, "not_found": True}
    )
    with pytest.raises(ToolError) as caught2:
        await server.onlinetrade_card("9999998")
    assert json.loads(str(caught2.value))["error"] == "not_found"
    assert len(server._cache) == 0

    # Python backstop: even if JS missed not_found, a 404 heading with no price/availability raises not_found.
    _patch_render(
        monkeypatch,
        {
            **CARD_EXTRACTED,
            "title": "Страница не найдена",
            "page_title": "Страница не найдена — Онлайн Трейд",
            "price_meta": None,
            "price_text": None,
            "old_price_text": None,
            "club_price_text": None,
            "price_texts": {"attached": [], "other": []},
            "is_available": None,
            "not_found": False,
        },
    )
    with pytest.raises(ToolError) as caught3:
        await server.onlinetrade_card("9999997")
    assert json.loads(str(caught3.value))["error"] == "not_found"
    assert len(server._cache) == 0


@pytest.mark.parametrize(
    ("club_price_text", "expected_club", "expected_prefix"),
    [
        (None, None, "no_card_price:"),
        ("22 000 ₽", 22000.0, "club_price_only:"),
    ],
)
@pytest.mark.req("R-ONLINETRADE-CONNECTOR")
async def test_card_unknown_availability_without_regular_price_is_unhealthy_and_not_cached(
    monkeypatch: pytest.MonkeyPatch,
    club_price_text: str | None,
    expected_club: float | None,
    expected_prefix: str,
) -> None:
    drifted = {
        **CARD_EXTRACTED,
        "title": "Some CPU",
        "price_meta": None,
        "price_text": None,
        "old_price_text": None,
        "club_price_text": club_price_text,
        "price_texts": {"attached": [], "other": []},
        "is_available": None,
    }
    _patch_render(monkeypatch, drifted)

    card = await server.onlinetrade_card("3954067")
    assert card.price_rub is None
    assert card.club_price_rub == expected_club
    assert card.is_available is None
    assert card.meta.healthy is False
    assert any(w.startswith(expected_prefix) for w in card.meta.warnings)
    assert len(server._cache) == 0


@pytest.mark.req("R-ONLINETRADE-CONNECTOR")
async def test_card_in_stock_missing_price_warns_and_never_poisons_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    unpriced = {
        **CARD_EXTRACTED,
        "price_meta": None,
        "price_text": None,
        "old_price_text": None,
        "price_texts": {"attached": [], "other": []},
        "is_available": True,
    }
    calls = 0

    async def render(url: str, extract_js: str, wait_ms: int, ctx) -> dict:
        nonlocal calls
        calls += 1
        return copy.deepcopy(unpriced if calls == 1 else CARD_EXTRACTED)

    monkeypatch.setattr(server, "_cdp_render", render)

    first = await server.onlinetrade_card("3954067")
    assert first.price_rub is None
    assert first.meta.healthy is False
    assert any(w.startswith("in_stock_no_price:") for w in first.meta.warnings)
    assert len(server._cache) == 0

    second = await server.onlinetrade_card("3954067")
    assert second.tier_used == "cdp"
    assert second.price_rub == 23149.0
    assert second.meta.healthy is True
    assert calls == 2
    assert len(server._cache) == 1


@pytest.mark.req("R-ONLINETRADE-CONNECTOR")
async def test_card_out_of_stock_without_price_stays_healthy_and_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    oos = {
        **CARD_EXTRACTED,
        "price_meta": None,
        "price_text": None,
        "old_price_text": None,
        "price_texts": {"attached": [], "other": []},
        "is_available": False,
    }
    seen = _patch_render(monkeypatch, oos)

    first = await server.onlinetrade_card("3954067")
    assert first.price_rub is None
    assert first.is_available is False
    assert first.meta.healthy is True
    assert len(server._cache) == 1

    second = await server.onlinetrade_card("3954067")
    assert second.tier_used == "cache"
    assert len(seen) == 1


@pytest.mark.req("R-ONLINETRADE-CONNECTOR")
async def test_card_rejects_servicepipe_wall_and_invalidates_legacy_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    url = extract.build_card_url("3954067")
    server._cache.set(url, {**CARD_EXTRACTED, "servicepipe_wall": True})

    seen = _patch_render(monkeypatch, CARD_EXTRACTED)
    with pytest.raises(ToolError) as caught:
        await server.onlinetrade_card("3954067")
    assert json.loads(str(caught.value))["error"] == "challenge_required"
    assert server._cache.get(url) is None

    recovered = await server.onlinetrade_card("3954067")
    assert recovered.tier_used == "cdp"
    assert recovered.price_rub == 23149.0
    assert seen == [url]


# --------------------------------------------------------- onlinetrade_selfcheck ----


@pytest.mark.req("R-ONLINETRADE-CONNECTOR")
async def test_selfcheck_healthy_and_bypasses_cache_across_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    async def render(url: str, extract_js: str, wait_ms: int, ctx) -> dict:
        nonlocal calls
        calls += 1
        return copy.deepcopy(SEARCH_EXTRACTED)

    monkeypatch.setattr(server, "_cdp_render", render)

    r1 = await server.onlinetrade_selfcheck()
    r2 = await server.onlinetrade_selfcheck()
    assert r1.status == "success"
    assert r1.healthy is True
    assert r1.checks["search"].state == "healthy"
    assert r2.status == "success"
    assert calls == 2
    assert len(server._cache) == 0


@pytest.mark.req("R-ONLINETRADE-CONNECTOR")
async def test_selfcheck_gates_on_readable_prices(monkeypatch: pytest.MonkeyPatch) -> None:
    """R-SELFCHECK-GATES-PRICE: intact shape with unreadable prices is drift(no_prices)."""
    stripped = copy.deepcopy(SEARCH_EXTRACTED)
    for tile in stripped["items"]:
        tile["price_text"] = "no-price"
        tile["price_texts"] = {"attached": ["no-price"], "other": []}
    _patch_render(monkeypatch, stripped)

    result = await server.onlinetrade_selfcheck()
    assert result.status == "drift_detected"
    assert result.checks["search"].state == "drift"
    assert result.checks["search"].reason == "no_prices"


@pytest.mark.req("R-ONLINETRADE-CONNECTOR")
async def test_selfcheck_distinguishes_wall_empty_drift_and_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. ServicePipe wall -> inconclusive(blocked), NEVER drift.
    _patch_render(monkeypatch, {**SEARCH_EXTRACTED, "servicepipe_wall": True})
    blocked = await server.onlinetrade_selfcheck()
    assert blocked.status == "inconclusive"
    assert blocked.healthy is None
    assert blocked.checks["search"].reason == "blocked"

    # 2. Missing required key -> drift(shape_drift).
    missing_key = copy.deepcopy(SEARCH_EXTRACTED)
    for tile in missing_key["items"]:
        tile.pop("price_text")
    _patch_render(monkeypatch, missing_key)
    shape_drift = await server.onlinetrade_selfcheck()
    assert shape_drift.status == "drift_detected"
    assert shape_drift.checks["search"].reason == "shape_drift"

    # 3. Positive empty notice -> inconclusive(baseline_gone).
    _patch_render(
        monkeypatch,
        {"title": "x", "page_url": server.SEARCH_URL, "items": [], "empty_notice": True, "servicepipe_wall": False},
    )
    gone = await server.onlinetrade_selfcheck()
    assert gone.status == "inconclusive"
    assert gone.checks["search"].reason == "baseline_gone"

    # 4. Unexplained zero tiles -> drift(parse_smoke_failed).
    _patch_render(
        monkeypatch,
        {"title": "x", "page_url": server.SEARCH_URL, "items": [], "empty_notice": False, "servicepipe_wall": False},
    )
    empty_drift = await server.onlinetrade_selfcheck()
    assert empty_drift.status == "drift_detected"
    assert empty_drift.checks["search"].reason == "parse_smoke_failed"

    # 5. Rate limit / transport down -> inconclusive.
    async def rate_limited(*_args, **_kwargs):
        raise RateLimitedError("onlinetrade", retry_after_s=60.0)

    monkeypatch.setattr(server, "_cdp_render", rate_limited)
    rl = await server.onlinetrade_selfcheck()
    assert rl.status == "inconclusive"
    assert rl.checks["search"].reason == "rate_limited"

    async def down(*_args, **_kwargs):
        raise TransportDownError("chrome down")

    monkeypatch.setattr(server, "_cdp_render", down)
    td = await server.onlinetrade_selfcheck()
    assert td.status == "inconclusive"
    assert td.checks["search"].reason == "transport_down"


@pytest.mark.parametrize(
    ("http_status", "expected_reason"),
    [
        (429, "rate_limited"),
        (403, "blocked"),
        (401, "blocked"),
        (407, "blocked"),
        (503, "blocked"),
        (404, "baseline_gone"),
        (500, "transport_down"),
    ],
)
@pytest.mark.req("R-ONLINETRADE-CONNECTOR")
async def test_selfcheck_classifies_nav_blocked_http_statuses(
    monkeypatch: pytest.MonkeyPatch, http_status: int, expected_reason: str
) -> None:
    async def nav_blocked(*_args, **_kwargs):
        raise NavBlocked(http_status, server.SEARCH_URL)

    monkeypatch.setattr(server, "_cdp_render", nav_blocked)
    result = await server.onlinetrade_selfcheck()
    assert result.status == "inconclusive"
    assert result.healthy is None
    assert result.checks["search"].state == "inconclusive"
    assert result.checks["search"].reason == expected_reason


# ------------------------------------------------ MCP contract, settings, skills ----


@pytest.mark.req("R-ONLINETRADE-CONNECTOR")
async def test_mcp_surface_annotations_guides_and_discount_wording() -> None:
    async with Client(server.mcp) as client:
        tools = await client.list_tools()

    names = {tool.name for tool in tools}
    assert names == {"onlinetrade_search", "onlinetrade_card"}
    assert "onlinetrade_selfcheck" not in names

    for tool in tools:
        assert isinstance(tool.title, str) and tool.title.strip()
        assert tool.annotations is not None
        assert tool.annotations.title is None
        assert tool.annotations.readOnlyHint is True
        assert tool.annotations.destructiveHint is False
        assert tool.annotations.idempotentHint is True
        assert tool.annotations.openWorldHint is True
        assert f"`guide://onlinetrade/{tool.name}`" in (tool.description or "")

    # Verify MARKETPLACE_PRICE_WORDING on every old_price_rub schema field.
    for local_tool in registered_tools(server.mcp):
        schema_str = json.dumps(Tool.from_function(local_tool.fn).output_schema, ensure_ascii=False)
        assert "old_price_rub" in schema_str
        assert MARKETPLACE_PRICE_WORDING in schema_str


def test_settings_prefix_and_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ONLINETRADE_TIMEOUT", "22")
    monkeypatch.setenv("ONLINETRADE_MIN_GAP", "4.5")
    monkeypatch.setenv("ONLINETRADE_CACHE_TTL", "60")
    cfg = settings.OnlinetradeSettings(_env_file=None)
    assert cfg.timeout == 22.0
    assert cfg.min_gap == 4.5
    assert cfg.cache_ttl == 60.0


def test_skills_exist_and_are_byte_identical() -> None:
    main_skill = REPO_ROOT / "skills" / "onlinetrade-connector" / "SKILL.md"
    dsh_skill = REPO_ROOT / "dsh" / "skills" / "onlinetrade-connector" / "SKILL.md"
    assert main_skill.is_file()
    assert dsh_skill.is_file()
    assert main_skill.read_bytes() == dsh_skill.read_bytes()
    text = main_skill.read_text(encoding="utf-8")
    assert "onlinetrade_search" in text
    assert "onlinetrade_card" in text
    assert "onlinetrade_selfcheck" in text
    assert "RU_MARKETPLACE_MCP_FULL=1" in text
    assert "never 0" in text.lower()
