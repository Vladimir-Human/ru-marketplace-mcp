"""Offline jsdom extractor, parser, server, cache, security and selfcheck tests for Apteka.ru."""

from __future__ import annotations

import json
import pathlib
from typing import Any

import pytest
from apteka_connector import extract, server
from fastmcp import Client
from fastmcp.exceptions import ToolError
from mcp_core.cache import TTLCache
from mcp_core.domtest import JsdomUnavailable, run_extractor

FIXTURES = pathlib.Path(__file__).resolve().parent / "fixtures"


def _run_js(js_source: str, fixture_name: str, page_url: str) -> dict[str, Any]:
    try:
        out = run_extractor(js_source, FIXTURES / fixture_name, page_url=page_url)
    except JsdomUnavailable as exc:
        pytest.skip(str(exc))
    assert isinstance(out, dict)
    return out


@pytest.fixture(autouse=True)
def _reset_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "_cache", TTLCache(ttl_s=120.0, max_entries=64))
    monkeypatch.setattr(server, "_min_gap", 0.0)


@pytest.mark.req("R-APTEKA-CONNECTOR.prices")
def test_jsdom_search_extractor_distinguishes_from_price_and_empty_promos() -> None:
    raw = _run_js(
        extract.SEARCH_EXTRACT_JS,
        "search_grid_live.html",
        "https://apteka.ru/search/?q=%D0%B8%D0%B1%D1%83%D0%BF%D1%80%D0%BE%D1%84%D0%B5%D0%BD+400",
    )
    items, total, is_empty, warnings = extract.search_items_from_payload(raw)
    assert is_empty is False
    assert warnings == []
    assert total == 65
    assert len(items) == 4

    # [0] concrete single-pack tile (no 'от' prefix)
    concrete = items[0]
    assert concrete.product_id == "68a3049499593048ebf62918"
    assert concrete.is_from_price is False
    assert concrete.price_rub == 132.0
    assert concrete.min_price_rub == 132.0
    assert concrete.old_price_rub == 170.17
    assert concrete.discount_percent == 22

    # [1] multi-variant 'от 260 ₽' tile -> min_price_rub=260.0, price_rub=None!
    multi = items[1]
    assert multi.product_id == "6311fa7f67328a6d3bd4bf4b"
    assert "ИБУПРОФЕН КАНОН" in multi.title.upper()
    assert multi.brand == "КАНОНФАРМА ПРОДАКШН"
    assert multi.variants == ["200 мг", "400 мг"]
    assert multi.is_from_price is True
    assert multi.min_price_rub == 260.0
    assert multi.price_rub is None  # 'от 260 ₽' multi-variant tile must NOT pose as a concrete single-pack price!
    assert multi.old_price_rub == 288.89
    assert multi.discount_percent == 10
    assert multi.rating == 4.95
    assert multi.url == "https://apteka.ru/product/ibuprofen-kanon-400-mg-20-sht-kapsuly-6311fa7f67328a6d3bd4bf4b/"

    # Empty search MUST ignore promo carousel inside .SearchNotFound
    raw_empty = _run_js(
        extract.SEARCH_EXTRACT_JS,
        "search_empty_live.html",
        "https://apteka.ru/search/?q=zzzznonexistent987654xyz",
    )
    e_items, _e_total, e_empty, _e_warns = extract.search_items_from_payload(raw_empty)
    assert e_empty is True
    assert e_items == []


@pytest.mark.req("R-APTEKA-CONNECTOR.prices")
def test_jsdom_card_extractor_matches_exact_sku_offer_not_other_dosage() -> None:
    raw = _run_js(
        extract.CARD_EXTRACT_JS,
        "card_ibuprofen_kanon_live.html",
        "https://apteka.ru/product/ibuprofen-kanon-400-mg-20-sht-kapsuly-6311fa7f67328a6d3bd4bf4b/",
    )
    card, warnings = extract.card_from_payload(raw, expected_id="6311fa7f67328a6d3bd4bf4b")
    assert warnings == []
    assert card.product_id == "6311fa7f67328a6d3bd4bf4b"
    assert card.title == "Ибупрофен Канон 400 мг 20 шт. капсулы"
    assert card.dosage == "400 мг"
    assert card.release_form == "капсулы"
    assert card.pack_count == 20
    assert card.active_substance == "Ибупрофен"
    assert card.brand == "КАНОНФАРМА ПРОДАКШН"
    assert card.manufacturer == "Канонфарма продакшн ЗАО"
    # MUST match SKU 6311fa7f... (260 RUB, InStock), NOT offer[0] 200mg (239 RUB, OutOfStock)!
    assert card.price_rub == 260.0
    assert card.old_price_rub == 288.89
    assert card.in_stock is True
    assert card.rating == 4.9
    assert card.review_count == 230
    assert len(card.reviews) == 3
    assert "author" not in card.reviews[0].model_dump()


@pytest.mark.req("R-APTEKA-CONNECTOR.isolation")
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("6311fa7f67328a6d3bd4bf4b", "6311fa7f67328a6d3bd4bf4b"),
        (
            "https://apteka.ru/product/ibuprofen-kanon-400-mg-20-sht-kapsuly-6311fa7f67328a6d3bd4bf4b/",
            "6311fa7f67328a6d3bd4bf4b",
        ),
        ("https://www.apteka.ru/product/6311fa7f67328a6d3bd4bf4b/", "6311fa7f67328a6d3bd4bf4b"),
        ("000000000000000000000000", None),
        ("not-a-hex-id", None),
        ("https://example.com/product/6311fa7f67328a6d3bd4bf4b/", None),
        ("https://apteka.ru@example.com/product/6311fa7f67328a6d3bd4bf4b/", None),
        ("http://127.0.0.1:9222/json/version", None),
        ("file:///c:/windows/win.ini", None),
        ("https://apteka.ru/product/../cart/6311fa7f67328a6d3bd4bf4b/", None),
        ("https://err.apteka.ru/432", None),
    ],
)
def test_extract_product_id_validation(raw: str, expected: str | None) -> None:
    assert extract.extract_product_id(raw) == expected


@pytest.mark.req("R-TOOL-SCHEMA")
async def test_mcp_tool_surface_annotations_and_guides() -> None:
    async with Client(server.mcp) as client:
        tools = await client.list_tools()
    names = {t.name for t in tools}
    assert names == {"apteka_search", "apteka_card"}
    assert "apteka_selfcheck" not in names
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
        assert f"Full field list and error codes: `guide://apteka/{tool.name}`." in desc


@pytest.mark.req("R-APTEKA-CONNECTOR.walls-cache-selfcheck")
async def test_qrator_wall_raises_challenge_and_never_caches(monkeypatch: pytest.MonkeyPatch) -> None:
    good = _run_js(
        extract.SEARCH_EXTRACT_JS,
        "search_grid_live.html",
        "https://apteka.ru/search/?q=%D0%B8%D0%B1%D1%83%D0%BF%D1%80%D0%BE%D1%84%D0%B5%D0%BD+400",
    )
    calls = 0

    async def fake_render(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if calls == 1:
            return {"qrator_wall": True, "url": "https://err.apteka.ru/432", "items": []}
        return good

    monkeypatch.setattr(server, "_cdp_render", fake_render)
    with pytest.raises(ToolError) as exc:
        await server.apteka_search(query="ибупрофен 400")
    assert json.loads(str(exc.value))["error"] == "challenge_required"
    assert len(server._cache) == 0

    res = await server.apteka_search(query="ибупрофен 400")
    assert res.meta.healthy is True
    assert res.count == 4
    assert len(server._cache) == 1
    assert calls == 2


@pytest.mark.req("R-SELFCHECK-GATES-PRICE")
async def test_selfcheck_uncached_and_price_gated(monkeypatch: pytest.MonkeyPatch) -> None:
    search_payload = _run_js(
        extract.SEARCH_EXTRACT_JS,
        "search_grid_live.html",
        "https://apteka.ru/search/?q=%D0%B8%D0%B1%D1%83%D0%BF%D1%80%D0%BE%D1%84%D0%B5%D0%BD+400",
    )
    card_payload = _run_js(
        extract.CARD_EXTRACT_JS,
        "card_ibuprofen_kanon_live.html",
        "https://apteka.ru/product/ibuprofen-kanon-400-mg-20-sht-kapsuly-6311fa7f67328a6d3bd4bf4b/",
    )
    calls = 0

    async def fake_render(url: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return search_payload if "/search/" in url else card_payload

    monkeypatch.setattr(server, "_cdp_render", fake_render)
    r1 = await server.apteka_selfcheck()
    assert r1.status == "success"
    assert r1.checks["search"].state == "healthy"
    assert r1.checks["card"].state == "healthy"
    assert len(server._cache) == 0
    await server.apteka_selfcheck()
    assert calls == 4

    priceless = {
        **search_payload,
        "items": [
            {**it, "price_text": "no-price", "old_price_text": "", "price_texts": {"attached": [], "other": []}}
            for it in search_payload["items"]
        ],
    }

    async def priceless_render(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return priceless

    monkeypatch.setattr(server, "_cdp_render", priceless_render)
    r2 = await server.apteka_selfcheck()
    assert r2.status == "drift_detected"
    assert r2.checks["search"].reason == "no_prices"
