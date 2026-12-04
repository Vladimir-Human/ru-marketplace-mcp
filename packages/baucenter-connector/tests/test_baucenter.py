"""Offline unit & tool-contract tests for baucenter-connector on real captured fixtures."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from baucenter_connector import parser, server
from fastmcp.exceptions import ToolError
from mcp_core.pacing import host_cooldowns

FIXTURES = Path(__file__).parent / "fixtures"


def _read(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


@pytest.fixture(autouse=True)
def _reset_state(monkeypatch: pytest.MonkeyPatch) -> None:
    server._cache.clear()
    server._pacer.reset()
    host_cooldowns().reset()
    monkeypatch.setattr(server, "_min_gap", 0.0)


@pytest.mark.req("R-BAUCENTER-CONNECTOR.hosts")
@pytest.mark.parametrize(
    ("raw", "expected_article"),
    [
        ("706000602", "706000602"),
        ("150000941", "150000941"),
        ("https://baucenter.ru/product/shurupovert-ctg-29290-706000602/", "706000602"),
        ("https://www.baucenter.ru:443/product/laminat-ctg-29471-150000941/", "150000941"),
        ("http://baucenter.ru:80/product/laminat-150000941/", "150000941"),
        ("0", None),
        ("00150000941", None),
        ("https://evil.example/product/laminat-150000941/", None),
        ("https://api.baucenter.ru/product/laminat-150000941/", None),
        ("https://baucenter.ru:8443/product/laminat-150000941/", None),
        ("http://baucenter.ru:8080/product/laminat-150000941/", None),
        ("https://baucenter.ru./product/laminat-150000941/", None),
        ("https://.baucenter.ru/product/laminat-150000941/", None),
        ("https://baucenter..ru/product/laminat-150000941/", None),
        ("https://user:pw@baucenter.ru/product/laminat-150000941/", None),
        ("https://baucenter.ru/product/laminat-150000941/\r", None),
        ("https://baucenter.ru:/product/laminat-150000941/", None),
        ("https://baucenter.ru/product/laminat-150000941/\u200b", None),
        ("https://baucenter.ru/product/laminat-150000941/\u00ad", None),
        ("https://baucenter.ru/product/te st-150000941/", None),
        ("https://baucenter.ru/product/../laminat-150000941/", None),
    ],
)
def test_extract_article_strict_hosts_and_ports(raw: str, expected_article: str | None) -> None:
    article, _path = parser.extract_article_and_path(raw)
    assert article == expected_article
    assert parser.strict_page_url_path("/product/te st-150000941/", parser.PAGE_HOSTS) is None
    assert parser.strict_page_url_path("https://baucenter.ru/product/item\u00ad-150000941/", parser.PAGE_HOSTS) is None


@pytest.mark.req("R-BAUCENTER-CONNECTOR.prices")
def test_dual_unit_kopeck_pricing_and_oos_clearing() -> None:
    lam_parsed = parser.parse_search_html(_read("search_laminat_live.html"))
    first = lam_parsed["items"][0]
    assert first["product_id"] == "150000941"
    assert first["price_rub"] == 1290.0
    assert first["price_unit"] == "м²"
    assert first["secondary_price_rub"] == 2720.61
    assert first["secondary_price_unit"] == "упак."
    # Bonus points (5158 / 14186) MUST NEVER leak into price_rub or old_price_rub
    assert first["old_price_rub"] is None
    assert first["club_price_rub"] is None

    # Discount + OOS clearing
    promo_row = {
        "id": 1,
        "article": "706000602",
        "title": "Товар",
        "availableType": "online",
        "price": {
            "main": {"price": 500000, "basePrice": 625000, "unit": "шт.", "bonus": 1000},
            "alternative": {"price": 100000, "unit": "л"},
            "clubPrice": 450000,
        },
    }
    p = parser.parse_search_item(promo_row)
    assert p["price_rub"] == 5000.0
    assert p["old_price_rub"] == 6250.0
    assert p["discount_percent"] == 20
    assert p["secondary_price_rub"] == 1000.0
    assert p["secondary_price_unit"] == "л"
    assert p["club_price_rub"] == 4500.0

    oos = parser.parse_search_item({**promo_row, "availableType": "not-available"})
    assert oos["in_stock"] is False
    assert oos["price_rub"] is None
    assert oos["old_price_rub"] is None
    assert oos["discount_percent"] is None
    assert oos["secondary_price_rub"] is None
    assert oos["club_price_rub"] is None

    # SSR card price=0 never becomes 0.0
    card_ssr = parser.parse_card_html(_read("card_drill_live.html"), requested_article="706000602")
    assert card_ssr["price_rub"] is None

    # clubPrice >= price_rub duplicates everyday price -> must be cleared to None
    eq_club = parser.parse_search_item(
        {
            **promo_row,
            "price": {"main": {"price": 659000, "unit": "шт."}, "clubPrice": 659000},
        }
    )
    assert eq_club["price_rub"] == 6590.0
    assert eq_club["club_price_rub"] is None

    # Club-only live row merged into SSR card must preserve club_price_rub, secondary_price_rub, and price_unit
    merged_club = parser.merge_card_with_live_search_row(
        card_ssr,
        {
            "in_stock": True,
            "price_rub": None,
            "price_unit": "шт.",
            "secondary_price_rub": 900.0,
            "secondary_price_unit": "упак.",
            "club_price_rub": 500.0,
        },
    )
    assert merged_club["price_rub"] is None
    assert merged_club["club_price_rub"] == 500.0
    assert merged_club["secondary_price_rub"] == 900.0
    assert merged_club["secondary_price_unit"] == "упак."
    assert merged_club["price_unit"] == "шт."

    # __NEXT_DATA__ tag with reordered attributes and nonce/crossorigin must still parse
    reordered = (
        '<html><body><script type="application/json" nonce="abc" id="__NEXT_DATA__" crossorigin="anonymous">'
        '{"props":{"pageProps":{"initialState":{"search-page":{"count":0,"nothingFound":true,"list":[]}}}}}'
        "</script></body></html>"
    )
    assert parser.parse_search_html(reordered)["total_available"] == 0


@pytest.mark.req("R-BAUCENTER-CONNECTOR.search")
async def test_search_live_fixtures_drill_laminat_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    drill_html = _read("search_drill_live.html")
    lam_html = _read("search_laminat_live.html")
    emp_html = _read("search_empty_live.html")

    async def fake_get(_c: Any, url: str, **_kw: Any) -> tuple[int, str, float | None]:
        if "zzzznonexistent" in url:
            return 200, emp_html, None
        if "%D0%BB%D0%B0%D0%BC%D0%B8%D0%BD%D0%B0%D1%82" in url:
            return 200, lam_html, None
        return 200, drill_html, None

    monkeypatch.setattr(server, "_get_html_with_retries", fake_get)

    res = await server.baucenter_search(query="шуруповерт", limit=3)
    assert res.meta.healthy is True
    assert res.total_available == 116
    assert res.returned == 3
    assert res.items[0].product_id == "706000602"
    assert res.items[0].price_rub == 6590.0
    assert res.items[0].price_unit == "шт."
    assert res.items[0].rating == 4.0
    assert res.items[0].review_count == 18

    res_lam = await server.baucenter_search(query="ламинат", limit=3)
    assert res_lam.meta.healthy is True
    assert res_lam.items[0].price_rub == 1290.0
    assert res_lam.items[0].price_unit == "м²"
    assert res_lam.items[0].secondary_price_rub == 2720.61
    assert res_lam.items[0].secondary_price_unit == "упак."

    res_emp = await server.baucenter_search(query="zzzznonexistent99999xyz")
    assert res_emp.returned == 0
    assert res_emp.meta.healthy is True
    assert any(w.startswith("info:no_results") for w in res_emp.meta.warnings)

    # Page-1 empty drift (count=116, list=[], nothingFound=False) must raise ParserDriftError uncached
    # and page=9 out-of-range must preserve total_available=116 (never overwrite to 0)
    drift_nd = {
        "props": {
            "pageProps": {
                "initialState": {
                    "search-page": {"count": 116, "nothingFound": False, "isLoadedBalance": True, "list": []}
                }
            }
        }
    }
    drift_html = (
        '<html><body><script id="__NEXT_DATA__" type="application/json">'
        f"{json.dumps(drift_nd, ensure_ascii=False)}"
        "</script></body></html>"
    )

    async def fake_drift(_c: Any, _url: str, **_kw: Any) -> tuple[int, str, float | None]:
        return 200, drift_html, None

    monkeypatch.setattr(server, "_get_html_with_retries", fake_drift)
    with pytest.raises(ToolError, match="parser_drift"):
        await server.baucenter_search(query="дрейф пусто", page=1)
    assert server._cache.get("search:дрейф пусто:1:12") is None
    res_p9 = await server.baucenter_search(query="дрейф пусто", page=9)
    assert res_p9.returned == 0
    assert res_p9.total_available == 116
    assert res_p9.has_next_page is False


@pytest.mark.req("R-BAUCENTER-CONNECTOR.card")
async def test_card_merges_live_price_with_specs_and_rejects_mismatch(monkeypatch: pytest.MonkeyPatch) -> None:
    by_art = _read("search_by_article_live.html")
    card_drill = _read("card_drill_live.html")
    emp = _read("search_empty_live.html")

    async def fake_get(_c: Any, url: str, **_kw: Any) -> tuple[int, str, float | None]:
        if "/search/?query=706000602" in url:
            return 200, by_art, None
        if "/search/?query=999999999" in url:
            return 200, emp, None
        if "/search/?query=888888888" in url:
            return 200, by_art.replace("706000602", "888888888"), None
        if "/product/" in url:
            return 200, card_drill, None
        return 404, "Not Found", None

    monkeypatch.setattr(server, "_get_html_with_retries", fake_get)

    res = await server.baucenter_card("706000602")
    assert res.meta.healthy is True
    assert res.product_id == "706000602"
    assert res.price_rub == 6590.0
    assert res.price_unit == "шт."
    assert res.brand == "DORN PRO"
    assert res.rating == 4.0
    assert res.review_count == 18
    assert len(res.specs) >= 3
    assert res.category_path[-1] == "Шуруповерты, гайковерты"

    with pytest.raises(ToolError, match="not_found"):
        await server.baucenter_card("999999999")

    # Card page returns article 706000602 while 888888888 was requested -> ParserDriftError uncached
    with pytest.raises(ToolError, match="parser_drift"):
        await server.baucenter_card("888888888")
    assert server._cache.get("card:888888888") is None


@pytest.mark.req("R-BAUCENTER-CONNECTOR.cooldown", "R-CACHE-AND-FAULT-ISOLATION.cooldown-propagation")
async def test_429_cooldown_fast_fails_and_clears_on_200(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    async def fail_429(_c: Any, _url: str, **_kw: Any) -> tuple[int, str, float | None]:
        nonlocal calls
        calls += 1
        return 429, "rate limited", None

    monkeypatch.setattr(server, "_get_html_with_retries", fail_429)
    with pytest.raises(ToolError, match="rate_limited"):
        await server.baucenter_search(query="шуруповерт")
    assert server._pacer.consecutive_refusals == 1
    assert host_cooldowns().remaining(server.FETCH_HOST) > 0

    calls_before = calls
    with pytest.raises(ToolError, match="rate_limited"):
        await server.baucenter_search(query="ламинат")
    assert calls == calls_before

    host_cooldowns().clear(server.FETCH_HOST)

    # HTTP 200 unparseable HTML drift must NOT reset consecutive_refusals
    async def drift_200(_c: Any, _url: str, **_kw: Any) -> tuple[int, str, float | None]:
        return 200, "<html><body>not next data</body></html>", None

    monkeypatch.setattr(server, "_get_html_with_retries", drift_200)
    with pytest.raises(ToolError, match="parser_drift"):
        await server.baucenter_search(query="дрейф200")
    assert server._pacer.consecutive_refusals == 1

    drill_html = _read("search_drill_live.html")

    async def ok_get(_c: Any, _url: str, **_kw: Any) -> tuple[int, str, float | None]:
        return 200, drill_html, None

    monkeypatch.setattr(server, "_get_html_with_retries", ok_get)
    res = await server.baucenter_search(query="шуруповерт")
    assert res.meta.healthy is True
    assert server._pacer.consecutive_refusals == 0
    assert host_cooldowns().active(server.FETCH_HOST) is None


@pytest.mark.req("R-BAUCENTER-CONNECTOR.cache")
async def test_all_oos_search_healthy_and_drift_uncached(monkeypatch: pytest.MonkeyPatch) -> None:
    def _wrap(items: list[dict[str, Any]]) -> str:
        nd = {"props": {"pageProps": {"initialState": {"search-page": {"count": len(items), "list": items}}}}}
        return f'<html><body><script id="__NEXT_DATA__" type="application/json">{json.dumps(nd, ensure_ascii=False)}</script></body></html>'

    oos_html = _wrap(
        [
            {
                "id": 1,
                "article": "706000602",
                "title": "Товар OOS",
                "availableType": "not-available",
                "price": {"main": {"price": 10000, "unit": "шт."}},
            }
        ]
    )
    drift_html = _wrap(
        [
            {
                "id": 2,
                "article": "706000603",
                "title": "Товар без цены",
                "availableType": "online",
                "price": {"main": {"price": 0, "unit": "шт."}},
            }
        ]
    )

    async def fake_get(_c: Any, url: str, **_kw: Any) -> tuple[int, str, float | None]:
        return 200, oos_html if "oos" in url else drift_html, None

    monkeypatch.setattr(server, "_get_html_with_retries", fake_get)
    r_oos = await server.baucenter_search(query="oos item")
    assert r_oos.meta.healthy is True
    assert r_oos.items[0].price_rub is None
    assert any(w.startswith("info:all_out_of_stock") for w in r_oos.meta.warnings)

    r_drift = await server.baucenter_search(query="drift item")
    assert r_drift.meta.healthy is False
    assert server._cache.get("search:drift item:1:12") is None

    # Card-only pricing (only club_price_rub set) must stay healthy=True with info:card_price_only
    card_only_warnings = server._card_warnings(
        {"title": "Шуруповерт", "in_stock": True, "price_rub": None, "club_price_rub": 1200.0}
    )
    assert any(w.startswith("info:card_price_only") for w in card_only_warnings)
    assert not any(not w.startswith("info:") for w in card_only_warnings)


@pytest.mark.req("R-BAUCENTER-CONNECTOR.walls")
async def test_ddos_guard_wall_raises_challenge_required(monkeypatch: pytest.MonkeyPatch) -> None:
    wall = (
        "<html><head><title>DDoS-Guard</title></head><body>Checking your browser via check.ddos-guard.net</body></html>"
    )

    async def fake_get(_c: Any, _url: str, **_kw: Any) -> tuple[int, str, float | None]:
        return 403, wall, None

    monkeypatch.setattr(server, "_get_html_with_retries", fake_get)
    with pytest.raises(ToolError, match="challenge_required"):
        await server.baucenter_search(query="шуруповерт")
    assert len(server._cache) == 0


@pytest.mark.req("R-BAUCENTER-CONNECTOR.selfcheck")
async def test_selfcheck_bypasses_cache_and_gates_prices(monkeypatch: pytest.MonkeyPatch) -> None:
    server._cache.set("search:шуруповерт:1:5", _read("search_empty_live.html"))
    drill = _read("search_drill_live.html")
    by_art = _read("search_by_article_live.html")
    card_drill = _read("card_drill_live.html")
    calls = 0

    async def fake_get(_c: Any, url: str, **_kw: Any) -> tuple[int, str, float | None]:
        nonlocal calls
        calls += 1
        if "/product/" in url:
            return 200, card_drill, None
        if "706000602" in url:
            return 200, by_art, None
        return 200, drill, None

    monkeypatch.setattr(server, "_get_html_with_retries", fake_get)
    verdict = await server.baucenter_selfcheck()
    assert calls == 3
    assert verdict.status == "success"
    assert verdict.checks["search"].state == "healthy"
    assert verdict.checks["card"].state == "healthy"
    assert "baucenter_selfcheck" not in {t.name for t in await server.mcp.list_tools()}
