"""Offline jsdom + Node raw-JSON-string + tool-contract tests for lemanapro-connector."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastmcp.exceptions import ToolError
from lemanapro_connector import extract, server
from mcp_core import kit
from mcp_core.domtest import JsdomUnavailable, run_extractor
from mcp_core.pacing import host_cooldowns
from mcp_core.transport.chrome_cdp import NavBlocked

FIXTURES = Path(__file__).parent / "fixtures"
SEARCH_URL = "https://lemanapro.ru/search/?q=%D1%88%D1%83%D1%80%D1%83%D0%BF%D0%BE%D0%B2%D0%B5%D1%80%D1%82"


def _extract(js_source: str, fixture_name: str, page_url: str = SEARCH_URL) -> dict[str, Any]:
    try:
        return run_extractor(js_source, FIXTURES / fixture_name, page_url=page_url)
    except JsdomUnavailable as exc:
        pytest.skip(str(exc))


@pytest.fixture(autouse=True)
def _reset_state(monkeypatch: pytest.MonkeyPatch) -> None:
    server._cache.clear()
    server._pacer.reset()
    host_cooldowns().reset()
    monkeypatch.setattr(server, "_min_gap", 0.0)


@pytest.mark.req("R-LEMANAPRO-CONNECTOR.hosts")
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("89348554", "89348554"),
        ("89433615", "89433615"),
        ("https://lemanapro.ru/product/drel-neolaser-89348554/", "89348554"),
        ("https://www.lemanapro.ru:443/set/komplekt-89477678/", "89477678"),
        ("http://lemanapro.ru:80/product/p-89348554/", "89348554"),
        ("0", None),
        ("0089348554", None),
        ("https://api.lemanapro.ru/product/p-89348554/", None),
        ("https://cdn.lemanapro.ru/product/p-89348554/", None),
        ("https://evil.example/product/p-89348554/", None),
        ("https://lemanapro.ru:8443/product/p-89348554/", None),
        ("http://lemanapro.ru:8080/product/p-89348554/", None),
        ("https://lemanapro.ru./product/p-89348554/", None),
        ("https://.lemanapro.ru/product/p-89348554/", None),
        ("https://lemana..pro.ru/product/p-89348554/", None),
        ("https://user:pw@lemanapro.ru/product/p-89348554/", None),
        ("https://lemanapro.ru/product/p-89348554/\n", None),
        ("https://lemanapro.ru:/product/p-89348554/", None),
        ("https://lemanapro.ru/product/p-89348554/\u200b", None),
        ("https://lemanapro.ru/product/p-89348554/\u00ad", None),
        ("https://lemanapro.ru/product/te st-89348554/", None),
        ("https://lemanapro.ru/product/../p-89348554/", None),
    ],
)
def test_extract_product_id_strict_hosts_and_ports(raw: str, expected: str | None) -> None:
    assert extract.extract_product_id(raw) == expected
    assert extract.strict_page_url_path("/product/te st-89348554/", extract.PAGE_HOSTS) is None
    assert extract.strict_page_url_path("https://lemanapro.ru/product/p\u00ad-89348554/", extract.PAGE_HOSTS) is None


@pytest.mark.req("R-LEMANAPRO-CONNECTOR.search")
def test_search_extractors_return_json_string_and_parse_live_fixtures_in_jsdom() -> None:
    # Verify extractors use textContent, never innerText, and return JSON.stringify strings
    for js in (extract.SEARCH_EXTRACT_JS, extract.CARD_EXTRACT_JS):
        code = "\n".join(line.split("//")[0] for line in js.splitlines())
        assert "innerText" not in code
        assert "JSON.stringify(" in code

    raw_drill = _extract(extract.SEARCH_EXTRACT_JS, "search_drill_live.html")
    assert raw_drill["has_state"] is True
    assert raw_drill["qrator_wall"] is False
    parsed_drill = extract.parse_search_payload(raw_drill)
    assert parsed_drill["total_available"] == 703
    assert parsed_drill["items"][0]["product_id"] == "89348554"
    assert parsed_drill["items"][0]["price_rub"] == 11968.0
    assert parsed_drill["items"][0]["price_unit"] == "шт."

    raw_lam = _extract(extract.SEARCH_EXTRACT_JS, "search_laminat_live.html")
    parsed_lam = extract.parse_search_payload(raw_lam)
    assert parsed_lam["total_available"] == 1552
    assert parsed_lam["items"][0]["product_id"] == "82405577"
    assert parsed_lam["items"][0]["price_rub"] == 1815.0
    assert parsed_lam["items"][0]["price_unit"] == "м²"
    assert parsed_lam["items"][0]["secondary_price_rub"] == 2896.74
    assert parsed_lam["items"][0]["secondary_price_unit"] == "кор."
    # Discounted laminate carries both per-m² and per-box old prices cleanly
    disc = parsed_lam["items"][2]
    assert disc["product_id"] == "92932616"
    assert disc["price_rub"] == 1627.22
    assert disc["old_price_rub"] == 2033.89
    assert disc["secondary_price_rub"] == 2929.0
    assert disc["secondary_old_price_rub"] == 3661.0

    raw_emp = _extract(extract.SEARCH_EXTRACT_JS, "search_empty_live.html")
    assert raw_emp["empty_notice"] is True
    assert raw_emp["products"] == []


@pytest.mark.req("R-LEMANAPRO-CONNECTOR.search")
async def test_render_json_integration_rejects_raw_object_and_accepts_json_string(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prove render_json expects a JSON.stringify string and works end-to-end with SEARCH_EXTRACT_JS output."""
    payload_str = json.dumps(
        {
            "has_state": True,
            "qrator_wall": False,
            "empty_notice": False,
            "total_count": 1,
            "products": [
                {
                    "product_id": "89348554",
                    "title": "Дрель",
                    "brand": "NEOLASER",
                    "main_price": 11968,
                    "main_uom_rus": "шт.",
                    "eligibility": {"homeDeliveryEligible": True},
                    "url": "/product/drel-89348554/",
                }
            ],
            "page_url": SEARCH_URL,
            "page_title": "Поиск",
        }
    )

    class _FakePage:
        async def evaluate(self, _expr: str) -> str:
            return payload_str

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def fake_open_page(*_a: Any, **_kw: Any):
        yield _FakePage()

    monkeypatch.setattr("mcp_core.transport.chrome_cdp.open_page", fake_open_page)
    out = await kit.render_json(
        SEARCH_URL,
        extract.SEARCH_EXTRACT_JS,
        100,
        lock=server._cdp_lock,
        wait=server._polite_wait,
        max_body_bytes=server.MAX_BODY_BYTES,
        allowed_hosts=server.ALLOWED_HOSTS,
    )
    assert out["products"][0]["product_id"] == "89348554"


@pytest.mark.req("R-LEMANAPRO-CONNECTOR.prices")
def test_dual_unit_club_separation_and_oos_clearing() -> None:
    row = {
        "product_id": "89433615",
        "title": "Ламинат",
        "main_price": 1080,
        "previous_price": 1200,
        "main_uom_rus": "м²",
        "additional_price": 1879.2,
        "previous_additional_price": 2088.0,
        "additional_uom_rus": "кор.",
        "club_price": 999.0,
        "eligibility": {"homeDeliveryEligible": True, "storeDeliveryEligible": False},
    }
    ok = extract.parse_search_row(row)
    assert ok["price_rub"] == 1080.0
    assert ok["price_unit"] == "м²"
    assert ok["old_price_rub"] == 1200.0
    assert ok["discount_percent"] == 10
    assert ok["secondary_price_rub"] == 1879.2
    assert ok["secondary_price_unit"] == "кор."
    assert ok["secondary_old_price_rub"] == 2088.0
    assert ok["club_price_rub"] == 999.0

    oos = extract.parse_search_row(
        {**row, "eligibility": {"homeDeliveryEligible": False, "storeDeliveryEligible": False}}
    )
    assert oos["in_stock"] is False
    assert oos["price_rub"] is None
    assert oos["old_price_rub"] is None
    assert oos["discount_percent"] is None
    assert oos["secondary_price_rub"] is None
    assert oos["secondary_old_price_rub"] is None
    assert oos["club_price_rub"] is None

    # Explicit fulfillment channels all False must remain OOS even when webEligible=True or isPro=True
    assert (
        extract._resolve_in_stock(
            {
                "homeDeliveryEligible": False,
                "relayPointEligible": False,
                "storeDeliveryEligible": False,
                "webEligible": True,
            }
        )
        is False
    )
    assert (
        extract._resolve_in_stock({"homeDeliveryEligible": False, "storeDeliveryEligible": False, "isPro": True})
        is False
    )
    # Fallback to webEligible ONLY when no explicit fulfillment keys exist
    assert extract._resolve_in_stock({"webEligible": True}) is True
    # Unknown boolean keys alone return None
    assert extract._resolve_in_stock({"isPro": True}) is None

    # club_price >= price_rub duplicates everyday price -> must be cleared to None
    eq_club = extract.parse_search_row({**row, "main_price": 1000.0, "club_price": 1000.0})
    assert eq_club["price_rub"] == 1000.0
    assert eq_club["club_price_rub"] is None


@pytest.mark.req("R-LEMANAPRO-CONNECTOR.card")
async def test_card_jsdom_live_fixtures_not_found_and_id_mismatch(monkeypatch: pytest.MonkeyPatch) -> None:
    drill_payload = _extract(
        extract.CARD_EXTRACT_JS,
        "card_drill_live.html",
        page_url="https://lemanapro.ru/product/drel-89348554/",
    )
    lam_payload = _extract(
        extract.CARD_EXTRACT_JS,
        "card_laminat_live.html",
        page_url="https://lemanapro.ru/product/laminat-89433615/",
    )

    async def fake_render(url: str, _js: str, _wait: int, _ctx: Any) -> dict[str, Any]:
        if "p-89348554" in url:
            return drill_payload
        if "p-89433615" in url:
            return lam_payload
        if "p-99999999" in url:
            return {"has_state": False, "qrator_wall": False, "not_found": True}
        return drill_payload  # Mismatch for p-77777777

    monkeypatch.setattr(server, "_cdp_render", fake_render)

    c1 = await server.lemanapro_card("89348554")
    assert c1.meta.healthy is True
    assert c1.product_id == "89348554"
    assert c1.price_rub == 11968.0
    assert c1.price_unit == "шт."
    assert c1.brand == "NEOLASER"
    assert c1.rating == 4.7
    assert c1.review_count == 130
    assert len(c1.specs) >= 5

    c2 = await server.lemanapro_card("https://lemanapro.ru/product/laminat-kreaforta-89433615/")
    assert c2.price_rub == 1080.0
    assert c2.price_unit == "м²"
    assert c2.secondary_price_rub == 1879.2
    assert c2.secondary_price_unit == "кор."
    assert c2.rating == 4.1
    assert c2.review_count == 80

    with pytest.raises(ToolError, match="not_found"):
        await server.lemanapro_card("99999999")

    with pytest.raises(ToolError, match="parser_drift"):
        await server.lemanapro_card("77777777")
    assert server._cache.get("card:77777777") is None


@pytest.mark.req("R-LEMANAPRO-CONNECTOR.cooldown", "R-CACHE-AND-FAULT-ISOLATION.cooldown-propagation")
async def test_nav_429_records_cooldown_fast_fails_and_recovers(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    async def fake_render(_url: str, _js: str, _wait: int, _ctx: Any) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        server._check_cooldown()
        raise NavBlocked(429, SEARCH_URL)

    monkeypatch.setattr(server, "_cdp_render", fake_render)
    with pytest.raises(ToolError, match="rate_limited"):
        await server.lemanapro_search(query="шуруповерт")
    assert server._pacer.consecutive_refusals == 1
    assert host_cooldowns().remaining(server.FETCH_HOST) > 0

    # Active cooldown fast-fails via _check_cooldown before render_json runs
    calls2 = 0

    async def should_not_open(*_a: Any, **_kw: Any) -> dict[str, Any]:
        nonlocal calls2
        calls2 += 1
        return {}

    monkeypatch.setattr(server, "_cdp_render", server._cdp_render)
    monkeypatch.setattr(server, "render_json", should_not_open)
    with pytest.raises(ToolError, match="rate_limited"):
        await server.lemanapro_search(query="ламинат")
    assert calls2 == 0

    host_cooldowns().clear(server.FETCH_HOST)
    drill_payload = _extract(extract.SEARCH_EXTRACT_JS, "search_drill_live.html")

    async def ok_render(_url: str, _js: str, _wait: int, _ctx: Any) -> dict[str, Any]:
        return drill_payload

    monkeypatch.setattr(server, "_cdp_render", ok_render)
    res = await server.lemanapro_search(query="шуруповерт")
    assert res.meta.healthy is True
    assert server._pacer.consecutive_refusals == 0
    assert host_cooldowns().active(server.FETCH_HOST) is None


@pytest.mark.req("R-LEMANAPRO-CONNECTOR.cache")
async def test_all_oos_search_healthy_and_drift_uncached(monkeypatch: pytest.MonkeyPatch) -> None:
    oos_payload = {
        "has_state": True,
        "qrator_wall": False,
        "empty_notice": False,
        "total_count": 1,
        "products": [
            {
                "product_id": "89348554",
                "title": "Товар OOS",
                "main_price": 1000,
                "main_uom_rus": "шт.",
                "eligibility": {"webEligible": False},
            }
        ],
    }
    drift_payload = {
        "has_state": True,
        "qrator_wall": False,
        "empty_notice": False,
        "total_count": 1,
        "products": [
            {
                "product_id": "89348555",
                "title": "Товар без цены",
                "main_price": None,
                "main_uom_rus": "шт.",
                "eligibility": {"webEligible": True},
            }
        ],
    }

    async def fake_render(url: str, _js: str, _wait: int, _ctx: Any) -> dict[str, Any]:
        return oos_payload if "oos" in url else drift_payload

    monkeypatch.setattr(server, "_cdp_render", fake_render)
    r_oos = await server.lemanapro_search(query="oos test")
    assert r_oos.meta.healthy is True
    assert r_oos.items[0].price_rub is None
    assert any(w.startswith("info:all_out_of_stock") for w in r_oos.meta.warnings)

    r_drift = await server.lemanapro_search(query="drift test")
    assert r_drift.meta.healthy is False
    assert server._cache.get(f"search:{extract.build_search_url('drift test')}:12") is None

    # Page-1 empty drift (products=[], total_count=500, empty_notice=False) must raise ParserDriftError uncached
    async def fake_empty_drift(_url: str, _js: str, _wait: int, _ctx: Any) -> dict[str, Any]:
        return {
            "has_state": True,
            "qrator_wall": False,
            "empty_notice": False,
            "total_count": 500,
            "products": [],
        }

    monkeypatch.setattr(server, "_cdp_render", fake_empty_drift)
    with pytest.raises(ToolError, match="parser_drift"):
        await server.lemanapro_search(query="пустой дрейф", page=1)
    assert server._cache.get(f"search:{extract.build_search_url('пустой дрейф')}:12") is None
    # Out-of-range page > 1 preserves total_available=500
    res_p9 = await server.lemanapro_search(query="пустой дрейф", page=9)
    assert res_p9.returned == 0
    assert res_p9.total_available == 500
    assert res_p9.has_next_page is False

    # Page-1 empty drift with total_count=None and empty_notice=False must also raise ParserDriftError
    async def fake_none_drift(_url: str, _js: str, _wait: int, _ctx: Any) -> dict[str, Any]:
        return {
            "has_state": True,
            "qrator_wall": False,
            "empty_notice": False,
            "total_count": None,
            "products": [],
        }

    monkeypatch.setattr(server, "_cdp_render", fake_none_drift)
    with pytest.raises(ToolError, match="parser_drift"):
        await server.lemanapro_search(query="пустой ноль", page=1)


@pytest.mark.req("R-LEMANAPRO-CONNECTOR.walls")
async def test_qrator_wall_detected_in_jsdom_and_raises_challenge_required(monkeypatch: pytest.MonkeyPatch) -> None:
    qrator_html = '<!DOCTYPE html><html><head><script src="/__qrator/qauth.js"></script></head><body></body></html>'
    source = (
        "() => { document.documentElement.innerHTML = "
        + json.dumps(qrator_html)
        + "; return ("
        + extract.SEARCH_EXTRACT_JS
        + ")(); }"
    )
    wall_payload = _extract(source, "search_empty_live.html")
    assert wall_payload["qrator_wall"] is True
    assert extract.is_qrator_wall(wall_payload) is True

    async def fake_render(_url: str, _js: str, _wait: int, _ctx: Any) -> dict[str, Any]:
        return wall_payload

    orig_cdp_render = server._cdp_render
    monkeypatch.setattr(server, "_cdp_render", fake_render)
    with pytest.raises(ToolError, match="challenge_required"):
        await server.lemanapro_search(query="шуруповерт")
    assert len(server._cache) == 0

    # TimeoutError during CDP render must classify as error="timeout" (UpstreamTimeoutError)
    monkeypatch.setattr(server, "_cdp_render", orig_cdp_render)

    async def fail_timeout(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise TimeoutError("cdp evaluate timed out")

    monkeypatch.setattr(server, "render_json", fail_timeout)
    with pytest.raises(ToolError, match="timeout"):
        await server._cdp_render("https://lemanapro.ru/search/?q=test", extract.SEARCH_EXTRACT_JS, 1000, None)


@pytest.mark.req("R-LEMANAPRO-CONNECTOR.selfcheck")
async def test_selfcheck_bypasses_cache_and_gates_prices(monkeypatch: pytest.MonkeyPatch) -> None:
    key = f"search:{extract.build_search_url(server._settings.selfcheck_query)}:5"
    server._cache.set(
        key, {"has_state": True, "qrator_wall": False, "empty_notice": True, "total_count": 0, "products": []}
    )
    drill_search = _extract(extract.SEARCH_EXTRACT_JS, "search_drill_live.html")
    drill_card = _extract(
        extract.CARD_EXTRACT_JS, "card_drill_live.html", page_url="https://lemanapro.ru/product/drel-89348554/"
    )
    calls = 0

    async def fake_render(url: str, _js: str, _wait: int, _ctx: Any) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return drill_card if "/product/" in url else drill_search

    monkeypatch.setattr(server, "_cdp_render", fake_render)
    verdict = await server.lemanapro_selfcheck()
    assert calls == 2
    assert verdict.status == "success"
    assert verdict.checks["search"].state == "healthy"
    assert verdict.checks["card"].state == "healthy"
    assert "lemanapro_selfcheck" not in {t.name for t in await server.mcp.list_tools()}
