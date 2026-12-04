"""Offline unit & tool-contract tests for domlenta-connector on real captured fixtures."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from domlenta_connector import parser, server
from fastmcp.exceptions import ToolError
from mcp_core.pacing import host_cooldowns

FIXTURES = Path(__file__).parent / "fixtures"


def _load(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


@pytest.fixture(autouse=True)
def _reset_state(monkeypatch: pytest.MonkeyPatch) -> None:
    server._cache.clear()
    server._pacer.reset()
    host_cooldowns().reset()
    monkeypatch.setattr(server, "_min_gap", 0.0)


@pytest.mark.req("R-DOMLENTA-CONNECTOR.hosts")
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("5859", "5859"),
        ("36220", "36220"),
        ("https://new.domlenta.ru/product/shurupovert-worx-5859/8533/", "5859"),
        ("https://new.domlenta.ru:443/product/laminat-egger-36220/14371/", "36220"),
        ("https://domlenta.ru/product/laminat-egger-36220/", "36220"),
        ("http://www.domlenta.ru:80/product/item-5859/", "5859"),
        # Rejected inputs: off-host, non-standard ports, trailing/leading/double dots, userinfo, controls, zero
        ("0", None),
        ("005859", None),
        ("https://obi.ru/product/item-5859/", None),
        ("https://evil.example/product/item-5859/", None),
        ("https://api.domlenta.ru/product/item-5859/", None),
        ("https://new.domlenta.ru:8443/product/item-5859/", None),
        ("http://new.domlenta.ru:8080/product/item-5859/", None),
        ("https://new.domlenta.ru./product/item-5859/", None),
        ("https://.new.domlenta.ru/product/item-5859/", None),
        ("https://new..domlenta.ru/product/item-5859/", None),
        ("https://user:pass@new.domlenta.ru/product/item-5859/", None),
        ("https://new.domlenta.ru/product/item-5859/\n", None),
        ("https://new.domlenta.ru:/product/item-5859/", None),
        ("https://new.domlenta.ru/product/item-5859/\u200b", None),
        ("https://new.domlenta.ru/product/item-5859/\u00ad", None),
        ("https://new.domlenta.ru/product/te st-5859/", None),
        ("https://new.domlenta.ru/product/../item-5859/", None),
    ],
)
def test_extract_product_id_strict_hosts_and_ports(raw: str, expected: str | None) -> None:
    assert parser.extract_product_id(raw) == expected
    assert parser.strict_page_url_path("/product/te st-5859/", parser.PAGE_HOSTS) is None
    assert parser.strict_page_url_path("https://new.domlenta.ru/product/item\u00ad-5859/", parser.PAGE_HOSTS) is None


@pytest.mark.req("R-DOMLENTA-CONNECTOR.prices")
def test_kopeck_conversion_diy_units_and_oos_clearing() -> None:
    assert parser.kopecks_to_rub(449900) == 4499.0
    assert parser.kopecks_to_rub(195266) == 1952.66
    assert parser.kopecks_to_rub(0) is None
    assert parser.kopecks_to_rub(-100) is None
    assert parser.kopecks_to_rub(True) is None
    assert parser.kopecks_to_rub(float("inf")) is None
    assert parser.kopecks_to_rub(10**400) is None

    assert parser.normalize_unit("ST") == "шт."
    assert parser.normalize_unit("MTK") == "м²"
    assert parser.normalize_unit("CAR") == "уп."
    assert parser.normalize_unit("LTR") == "л"
    assert parser.normalize_unit("KGM") == "кг"

    # Dual unit + separate club price when in stock
    in_stock_row = {
        "product_id": 100,
        "id": 200,
        "name": "Ламинат",
        "is_active": True,
        "qty": 5,
        "price": 195266,
        "cost": 216206,
        "info_price": 111900,
        "uom": "CAR",
        "alternative_uom": "MTK",
        "club_price": 180000,
    }
    parsed = parser.parse_offer_row(in_stock_row)
    assert parsed["price_rub"] == 1952.66
    assert parsed["price_unit"] == "уп."
    assert parsed["old_price_rub"] == 2162.06
    assert parsed["discount_percent"] == 10
    assert parsed["secondary_price_rub"] == 1119.0
    assert parsed["secondary_price_unit"] == "м²"
    assert parsed["club_price_rub"] == 1800.0

    # OOS MUST clear price, old_price, discount_percent, secondary_price, and club_price
    oos_row = dict(in_stock_row, qty=0)
    oos_parsed = parser.parse_offer_row(oos_row)
    assert oos_parsed["in_stock"] is False
    assert oos_parsed["price_rub"] is None
    assert oos_parsed["old_price_rub"] is None
    assert oos_parsed["discount_percent"] is None
    assert oos_parsed["secondary_price_rub"] is None
    assert oos_parsed["club_price_rub"] is None

    # club_price >= price_rub duplicates everyday price -> must be cleared to None
    eq_club = parser.parse_offer_row({**in_stock_row, "price": 100000, "club_price": 100000})
    assert eq_club["price_rub"] == 1000.0
    assert eq_club["club_price_rub"] is None
    hi_club = parser.parse_offer_row({**in_stock_row, "price": 100000, "club_price": 120000})
    assert hi_club["club_price_rub"] is None


@pytest.mark.req("R-DOMLENTA-CONNECTOR.search")
async def test_search_live_fixtures_drill_laminat_and_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    drill = _load("search_drill_live.json")
    laminat = _load("search_laminat_live.json")
    empty = _load("search_empty_live.json")

    async def fake_post(_c: Any, _url: str, *, payload: dict[str, Any], **_kw: Any) -> tuple[int, str, float | None]:
        q = payload["filter"]["query"]
        if q == "шуруповерт":
            return 200, json.dumps(drill, ensure_ascii=False), None
        if q == "ламинат":
            return 200, json.dumps(laminat, ensure_ascii=False), None
        return 200, json.dumps(empty, ensure_ascii=False), None

    monkeypatch.setattr(server, "_post_json_with_retries", fake_post)

    res = await server.domlenta_search(query="шуруповерт", limit=3)
    assert res.meta.healthy is True
    assert res.total_available == 90
    assert res.returned == 3
    assert res.items[0].product_id == "5859"
    assert res.items[0].price_rub == 4499.0
    assert res.items[0].old_price_rub == 4799.0
    assert res.items[0].price_unit == "шт."
    assert res.items[0].in_stock is True
    assert res.items[0].url.startswith("https://new.domlenta.ru/product/")

    res_lam = await server.domlenta_search(query="ламинат", limit=3)
    assert res_lam.meta.healthy is True
    assert res_lam.items[0].product_id == "36220"
    assert res_lam.items[0].price_rub == 1952.66
    assert res_lam.items[0].old_price_rub == 2162.06

    res_emp = await server.domlenta_search(query="zzzznonexistent99999xyz")
    assert res_emp.returned == 0
    assert res_emp.meta.healthy is True
    assert any(w.startswith("info:no_results") for w in res_emp.meta.warnings)

    # Page-1 empty drift (data=[] with total=500) must raise ParserDriftError uncached; page=9 preserves total=500
    drift_empty = {"data": [], "meta": {"pagination": {"total": 500}}}

    async def fake_drift_empty(_c: Any, _url: str, **_kw: Any) -> tuple[int, str, float | None]:
        return 200, json.dumps(drift_empty, ensure_ascii=False), None

    monkeypatch.setattr(server, "_post_json_with_retries", fake_drift_empty)
    with pytest.raises(ToolError, match="parser_drift"):
        await server.domlenta_search(query="шуруповерт дрейф", page=1)
    assert server._cache.get("search:1:шуруповерт дрейф:relevance:1:12") is None
    res_p9 = await server.domlenta_search(query="шуруповерт дрейф", page=9)
    assert res_p9.returned == 0
    assert res_p9.total_available == 500
    assert res_p9.has_next_page is False


@pytest.mark.req("R-DOMLENTA-CONNECTOR.card")
async def test_card_live_fixture_not_found_and_id_mismatch_drift(monkeypatch: pytest.MonkeyPatch) -> None:
    card_ok = _load("card_drill_live.json")
    card_nf = _load("card_not_found_live.json")

    async def fake_post(_c: Any, _url: str, *, payload: dict[str, Any], **_kw: Any) -> tuple[int, str, float | None]:
        pid = payload["filter"]["product_id"][0]
        if pid == 5859:
            return 200, json.dumps(card_ok, ensure_ascii=False), None
        if pid == 999999999:
            return 200, json.dumps(card_nf, ensure_ascii=False), None
        # Wrong returned ID (5859 returned when 777777 requested)
        return 200, json.dumps(card_ok, ensure_ascii=False), None

    monkeypatch.setattr(server, "_post_json_with_retries", fake_post)

    res = await server.domlenta_card("https://new.domlenta.ru/product/shurupovert-worx-5859/8533/")
    assert res.meta.healthy is True
    assert res.product_id == "5859"
    assert res.price_rub == 4499.0
    assert res.old_price_rub == 4799.0

    with pytest.raises(ToolError, match="not_found"):
        await server.domlenta_card("999999999")

    with pytest.raises(ToolError, match="parser_drift"):
        await server.domlenta_card("777777")
    assert server._cache.get("card:1:777777") is None


@pytest.mark.req("R-DOMLENTA-CONNECTOR.cooldown", "R-CACHE-AND-FAULT-ISOLATION.cooldown-propagation")
async def test_429_records_cooldown_fast_fails_and_recovers_on_200(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    async def fake_post(_c: Any, _url: str, *, payload: dict[str, Any], **_kw: Any) -> tuple[int, str, float | None]:
        nonlocal calls
        calls += 1
        return 429, "Too Many Requests", 45.0

    monkeypatch.setattr(server, "_post_json_with_retries", fake_post)
    with pytest.raises(ToolError, match="rate_limited"):
        await server.domlenta_search(query="шуруповерт")
    assert server._pacer.consecutive_refusals == 1
    assert host_cooldowns().remaining(server.FETCH_HOST) > 0

    # Active cooldown must fast-fail BEFORE HTTP I/O
    calls_before = calls
    with pytest.raises(ToolError, match="rate_limited"):
        await server.domlenta_search(query="ламинат")
    assert calls == calls_before

    # Clearing cooldown and getting valid 200 resets refusals and clears cooldown
    host_cooldowns().clear(server.FETCH_HOST)

    # First prove HTTP 200 unparseable drift does NOT clear consecutive refusals
    async def drift_200(_c: Any, _url: str, **_kw: Any) -> tuple[int, str, float | None]:
        return 200, json.dumps({"unexpected": True}), None

    monkeypatch.setattr(server, "_post_json_with_retries", drift_200)
    with pytest.raises(ToolError, match="parser_drift"):
        await server.domlenta_search(query="дрейф200")
    assert server._pacer.consecutive_refusals == 1

    drill = _load("search_drill_live.json")

    async def ok_post(_c: Any, _url: str, **_kw: Any) -> tuple[int, str, float | None]:
        return 200, json.dumps(drill, ensure_ascii=False), None

    monkeypatch.setattr(server, "_post_json_with_retries", ok_post)
    res = await server.domlenta_search(query="шуруповерт")
    assert res.meta.healthy is True
    assert server._pacer.consecutive_refusals == 0
    assert host_cooldowns().active(server.FETCH_HOST) is None


@pytest.mark.req("R-DOMLENTA-CONNECTOR.cache")
async def test_all_oos_search_stays_healthy_and_drift_stays_uncached(monkeypatch: pytest.MonkeyPatch) -> None:
    oos_payload = {
        "data": [
            {"id": 1, "product_id": 10, "name": "Товар нет", "is_active": True, "qty": 0, "price": 10000, "uom": "ST"}
        ],
        "meta": {"pagination": {"total": 1}},
    }
    drift_payload = {
        "data": [
            {
                "id": 2,
                "product_id": 20,
                "name": "Товар без цены",
                "is_active": True,
                "qty": 5,
                "price": None,
                "uom": "ST",
            }
        ],
        "meta": {"pagination": {"total": 1}},
    }

    async def fake_post(_c: Any, _url: str, *, payload: dict[str, Any], **_kw: Any) -> tuple[int, str, float | None]:
        q = payload["filter"]["query"]
        return 200, json.dumps(oos_payload if q == "товар нет" else drift_payload, ensure_ascii=False), None

    monkeypatch.setattr(server, "_post_json_with_retries", fake_post)
    res_oos = await server.domlenta_search(query="товар нет")
    assert res_oos.meta.healthy is True
    assert res_oos.items[0].price_rub is None
    assert any(w.startswith("info:all_out_of_stock") for w in res_oos.meta.warnings)

    res_drift = await server.domlenta_search(query="товар дрейф")
    assert res_drift.meta.healthy is False
    assert server._cache.get("search:1:товар дрейф:relevance:1:12") is None

    # Card-only pricing (only club_price_rub set) must stay healthy=True with info:card_price_only
    card_only_warnings = server._card_warnings(
        {"title": "Шуруповерт", "in_stock": True, "price_rub": None, "club_price_rub": 999.0}
    )
    assert any(w.startswith("info:card_price_only") for w in card_only_warnings)
    assert not any(not w.startswith("info:") for w in card_only_warnings)


@pytest.mark.req("R-DOMLENTA-CONNECTOR.walls")
async def test_qrator_html_wall_raises_challenge_required_uncached(monkeypatch: pytest.MonkeyPatch) -> None:
    wall = '<!DOCTYPE html><html><head><script src="/__qrator/qauth.js"></script></head><body></body></html>'

    async def fake_post(_c: Any, _url: str, **_kw: Any) -> tuple[int, str, float | None]:
        return 401, wall, None

    monkeypatch.setattr(server, "_post_json_with_retries", fake_post)
    with pytest.raises(ToolError, match="challenge_required"):
        await server.domlenta_search(query="шуруповерт")
    assert len(server._cache) == 0


@pytest.mark.req("R-DOMLENTA-CONNECTOR.selfcheck")
async def test_selfcheck_bypasses_cache_and_gates_on_prices(monkeypatch: pytest.MonkeyPatch) -> None:
    # Seed cache with stale data to confirm selfcheck bypasses cache
    server._cache.set("search:1:шуруповерт:relevance:1:5", {"data": [], "meta": {"pagination": {"total": 0}}})
    drill = _load("search_drill_live.json")
    card_ok = _load("card_drill_live.json")
    calls = 0

    async def fake_post(_c: Any, _url: str, *, payload: dict[str, Any], **_kw: Any) -> tuple[int, str, float | None]:
        nonlocal calls
        calls += 1
        if "product_id" in payload["filter"]:
            return 200, json.dumps(card_ok, ensure_ascii=False), None
        return 200, json.dumps(drill, ensure_ascii=False), None

    monkeypatch.setattr(server, "_post_json_with_retries", fake_post)
    verdict = await server.domlenta_selfcheck()
    assert calls == 2
    assert verdict.status == "success"
    assert verdict.checks["search"].state == "healthy"
    assert verdict.checks["card"].state == "healthy"
    assert "domlenta_selfcheck" not in {t.name for t in await server.mcp.list_tools()}
