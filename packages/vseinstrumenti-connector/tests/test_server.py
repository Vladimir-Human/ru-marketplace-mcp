"""Offline public-tool tests for the VseInstrumenti.ru MCP connector.

Covers input host/port validation, ``render_json`` string-return seam,
ServicePipe wall handling, 429 shared ``host_cooldowns`` + recovery, OOS and
empty-search health, cache admission, strict card ID verification, tri-state
selfcheck, and MCP / skill / zero-PII contracts.
"""

from __future__ import annotations

import contextlib
import copy
import json
import re
from pathlib import Path
from typing import Any

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from fastmcp.tools import Tool
from mcp_core.domtest import JsdomUnavailable, run_extractor
from mcp_core.output_schema import registered_tools
from mcp_core.pacing import host_cooldowns
from mcp_core.sources import MARKETPLACE_PRICE_WORDING
from mcp_core.transport import chrome_cdp
from mcp_core.transport.chrome_cdp import NavBlocked
from vseinstrumenti_connector import extract, server, settings

REPO_ROOT = Path(__file__).resolve().parents[3]
FIXTURES = Path(__file__).parent / "fixtures"

SEARCH_EXTRACTED = {
    "title": "Перфоратор bosch — ВсеИнструменты.ру",
    "page_url": "https://www.vseinstrumenti.ru/category/perforatory-33/#searchQuery=%D0%BF%D0%B5%D1%80%D1%84%D0%BE%D1%80%D0%B0%D1%82%D0%BE%D1%80+bosch",
    "empty_notice": False,
    "servicepipe_wall": False,
    "items": [
        {
            "product_id": "1712",
            "sku_code": "1712",
            "title": "Перфоратор Bosch GBH 2-26 DRE 0.611.253.708",
            "price_meta": None,
            "price_text": "24 280 ₽",
            "old_price_text": "27 589 ₽",
            "old_price_marked": True,
            "price_texts": {"attached": ["24 280 ₽"], "other": []},
            "rating_text": "4.7",
            "review_count_text": "(526)",
            "is_available": True,
            "availability_text": "> 100 шт. в магазинах сегодня",
            "url": "https://www.vseinstrumenti.ru/product/perforator-bosch-gbh-2-26-dre-1712/",
            "image_url": "https://cdn.vseinstrumenti.ru/images/goods/1712/52202757.jpg",
        },
        {
            "product_id": "51470",
            "sku_code": "13536339",
            "title": "Перфоратор Bosch GBH 3-28 DFR",
            "price_meta": None,
            "price_text": None,
            "old_price_text": None,
            "old_price_marked": True,
            "price_texts": {"attached": [], "other": []},
            "rating_text": "4.6",
            "review_count_text": "(27)",
            "is_available": False,
            "availability_text": None,
            "url": "https://www.vseinstrumenti.ru/product/perforator-bosch-gbh-3-28-dfr-51470/",
            "image_url": "https://cdn.vseinstrumenti.ru/images/goods/51470/51060965.jpg",
        },
    ],
}

CARD_EXTRACTED = {
    "product_id": "1712",
    "sku_code": "1712",
    "title": "Перфоратор Bosch GBH 2-26 DRE 0.611.253.708",
    "brand": "Bosch",
    "model": "Bosch GBH 2-26 DRE 0.611.253.708",
    "price_meta": "24280",
    "price_text": "24 280 ₽",
    "old_price_text": "27 589 ₽",
    "old_price_marked": True,
    "price_texts": {"attached": ["24 280 ₽"], "other": []},
    "rating_text": "4.7",
    "review_count_text": "526",
    "is_available": True,
    "availability_text": "> 100 шт. в магазинах сегодня",
    "description": "Надёжный перфоратор Bosch SDS-plus.",
    "specs": [{"name": "Мощность", "value": "800 Вт"}],
    "canonical_url": "https://www.vseinstrumenti.ru/product/perforator-bosch-gbh-2-26-dre-1712/",
    "page_url": "https://www.vseinstrumenti.ru/product/perforator-bosch-gbh-2-26-dre-1712/",
    "page_title": "Перфоратор Bosch GBH 2-26 DRE — купить во ВсеИнструменты.ру",
    "image_url": "https://cdn.vseinstrumenti.ru/images/goods/1712/52202757.jpg",
    "not_found": False,
    "servicepipe_wall": False,
}


def _patch_render(monkeypatch: pytest.MonkeyPatch, payload: dict[str, Any]) -> list[str]:
    seen: list[str] = []

    async def fake_render(url: str, extract_js: str, wait_ms: int, ctx: Any) -> dict[str, Any]:
        seen.append(url)
        return copy.deepcopy(payload)

    monkeypatch.setattr(server, "_cdp_render", fake_render)
    return seen


# ------------------------------------------------------------ render_json seam ----


@pytest.mark.req("R-VSEINSTRUMENTI-CONNECTOR", "R-VSEINSTRUMENTI-CONNECTOR.extractors-and-cache")
async def test_render_json_seam_accepts_real_js_extractor_json_string(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify real mcp_core.kit.render_json decodes the JSON string emitted by SEARCH_EXTRACT_JS."""
    try:
        real_dict = run_extractor(
            server._SEARCH_EXTRACT_JS,
            FIXTURES / "search_grid.html",
            page_url=SEARCH_EXTRACTED["page_url"],
        )
    except JsdomUnavailable as exc:
        pytest.skip(str(exc))
    raw_json_str = json.dumps(real_dict, ensure_ascii=False)

    class FakePage:
        async def evaluate(self, js: str) -> Any:
            assert js is server._SEARCH_EXTRACT_JS
            return raw_json_str

    @contextlib.asynccontextmanager
    async def fake_open_page(url: str, **kwargs: Any):
        assert kwargs["allowed_hosts"] == server.ALLOWED_HOSTS
        assert kwargs["wait_for_dom_parsed"] is True
        yield FakePage()

    monkeypatch.setattr(chrome_cdp, "open_page", fake_open_page)

    res = await server.vseinstrumenti_search("перфоратор bosch")
    assert res.count == 3
    assert res.meta.healthy is True
    assert res.items[0].price_rub == 24280.0
    assert res.items[2].is_available is False
    assert res.items[2].price_rub is None


@pytest.mark.req("R-VSEINSTRUMENTI-CONNECTOR", "R-VSEINSTRUMENTI-CONNECTOR.extractors-and-cache")
async def test_render_json_seam_rejects_raw_non_string_dict(monkeypatch: pytest.MonkeyPatch) -> None:
    """Guardrail proof: render_json fails closed if an extractor ever returns a raw JS object."""

    class FakeBadPage:
        async def evaluate(self, js: str) -> Any:
            return {"items": []}  # raw dict instead of JSON string

    @contextlib.asynccontextmanager
    async def fake_open_page(url: str, **kwargs: Any):
        yield FakeBadPage()

    monkeypatch.setattr(chrome_cdp, "open_page", fake_open_page)

    with pytest.raises(ToolError, match=r"transport_down|extracted page data missing"):
        await server.vseinstrumenti_search("перфоратор bosch")


# ------------------------------------------------------------ vseinstrumenti_search ----


@pytest.mark.req("R-VSEINSTRUMENTI-CONNECTOR", "R-VSEINSTRUMENTI-CONNECTOR.extractors-and-cache")
async def test_search_caches_only_healthy_payloads_and_records_pacer_recovery(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _patch_render(monkeypatch, SEARCH_EXTRACTED)
    server._pacer.record_refusal()
    assert server._pacer._consecutive_refusals == 1

    first = await server.vseinstrumenti_search("перфоратор bosch")
    second = await server.vseinstrumenti_search("перфоратор bosch")

    assert len(seen) == 1
    assert first.tier_used == "cdp"
    assert second.tier_used == "cache"
    assert first.meta.healthy is True
    assert first.items[0].price_rub == 24280.0
    assert first.items[0].old_price_rub == 27589.0
    assert first.items[0].discount_percent == 12
    assert first.items[1].is_available is False
    assert first.items[1].price_rub is None
    assert server._pacer._consecutive_refusals == 0
    assert host_cooldowns().active(server._COOLDOWN_HOST) is None


@pytest.mark.req("R-VSEINSTRUMENTI-CONNECTOR", "R-VSEINSTRUMENTI-CONNECTOR.empty-and-carousels")
async def test_search_explicit_empty_returns_healthy_zero_and_unexplained_empty_drifts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_render(
        monkeypatch,
        {
            "title": "Поиск",
            "page_url": "https://www.vseinstrumenti.ru/search/?what=zzz",
            "empty_notice": True,
            "servicepipe_wall": False,
            "items": [],
        },
    )
    res = await server.vseinstrumenti_search("zzz999")
    assert res.count == 0
    assert res.items == []
    assert res.meta.healthy is True
    assert any(w.startswith("info:no_results") for w in res.meta.warnings)

    server._cache._data.clear()
    _patch_render(
        monkeypatch,
        {
            "title": "Поиск",
            "page_url": "https://www.vseinstrumenti.ru/search/?what=zzz",
            "empty_notice": False,
            "servicepipe_wall": False,
            "items": [],
        },
    )
    with pytest.raises(ToolError, match="parser_drift"):
        await server.vseinstrumenti_search("zzz999")
    assert len(server._cache._data) == 0


@pytest.mark.req("R-VSEINSTRUMENTI-CONNECTOR", "R-VSEINSTRUMENTI-CONNECTOR.extractors-and-cache")
async def test_search_all_oos_stays_healthy_while_in_stock_priceless_is_unhealthy_uncached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    all_oos = copy.deepcopy(SEARCH_EXTRACTED)
    all_oos["items"] = [all_oos["items"][1]]
    _patch_render(monkeypatch, all_oos)
    res = await server.vseinstrumenti_search("редкий перфоратор")
    assert res.meta.healthy is True
    assert any(w.startswith("info:all_out_of_stock") for w in res.meta.warnings)
    assert len(server._cache._data) == 1

    server._cache._data.clear()
    priceless = copy.deepcopy(SEARCH_EXTRACTED)
    priceless["items"] = [
        {
            **SEARCH_EXTRACTED["items"][0],
            "price_text": None,
            "old_price_text": None,
            "price_texts": {"attached": [], "other": []},
            "is_available": True,
        }
    ]
    _patch_render(monkeypatch, priceless)
    res2 = await server.vseinstrumenti_search("сломанный прайс")
    assert res2.meta.healthy is False
    assert any("no_prices_on_page" in w for w in res2.meta.warnings)
    assert len(server._cache._data) == 0


@pytest.mark.req("R-VSEINSTRUMENTI-CONNECTOR", "R-VSEINSTRUMENTI-CONNECTOR.walls-and-cooldowns")
async def test_search_servicepipe_wall_raises_challenge_uncached(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_render(
        monkeypatch,
        {
            "title": "Доступ ограничен",
            "page_url": "https://www.vseinstrumenti.ru/xpvnsulc/",
            "empty_notice": False,
            "servicepipe_wall": True,
            "items": [],
        },
    )
    with pytest.raises(ToolError, match="challenge_required"):
        await server.vseinstrumenti_search("перфоратор bosch")
    assert len(server._cache._data) == 0
    assert server._pacer._consecutive_refusals == 1


@pytest.mark.req("R-VSEINSTRUMENTI-CONNECTOR", "R-VSEINSTRUMENTI-CONNECTOR.walls-and-cooldowns")
async def test_search_429_records_host_cooldown_and_fast_fails_before_cdp(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    async def fail_429(url: str, extract_js: str, wait_ms: int, ctx: Any) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        exc = NavBlocked(429, url)
        exc.retry_after = "45"  # type: ignore[attr-defined]
        raise exc

    monkeypatch.setattr(server, "_cdp_render", fail_429)

    with pytest.raises(ToolError, match="rate_limited"):
        await server.vseinstrumenti_search("шуруповёрт")
    assert calls == 1
    entry = host_cooldowns().active(server._COOLDOWN_HOST)
    assert entry is not None and entry.remaining_s > 35.0

    # Subsequent call must fast-fail without entering _cdp_render.
    with pytest.raises(ToolError, match="rate_limited"):
        await server.vseinstrumenti_search("дрель")
    assert calls == 1


@pytest.mark.req("R-VSEINSTRUMENTI-CONNECTOR", "R-VSEINSTRUMENTI-CONNECTOR.walls-and-cooldowns")
async def test_search_429_without_retry_after_uses_default_30s_cooldown(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail_429(url: str, extract_js: str, wait_ms: int, ctx: Any) -> dict[str, Any]:
        raise NavBlocked(429, url)

    monkeypatch.setattr(server, "_cdp_render", fail_429)
    with pytest.raises(ToolError, match="rate_limited"):
        await server.vseinstrumenti_search("шуруповёрт")
    entry = host_cooldowns().active(server._COOLDOWN_HOST)
    assert entry is not None and 20.0 < entry.remaining_s <= 30.5


@pytest.mark.req("R-VSEINSTRUMENTI-CONNECTOR", "R-VSEINSTRUMENTI-CONNECTOR.extractors-and-cache")
async def test_search_bounds_warnings_list_length(monkeypatch: pytest.MonkeyPatch) -> None:
    noisy = copy.deepcopy(SEARCH_EXTRACTED)
    noisy["items"] = [
        {
            **SEARCH_EXTRACTED["items"][0],
            "product_id": str(2000 + i),
            "rating_text": "9.9",
            "price_text": None,
            "price_texts": {"attached": [], "other": []},
        }
        for i in range(25)
    ]
    _patch_render(monkeypatch, noisy)
    res = await server.vseinstrumenti_search("шумные карточки")
    assert len(res.meta.warnings) <= 10


# ------------------------------------------------------------ vseinstrumenti_card ----


@pytest.mark.req("R-VSEINSTRUMENTI-CONNECTOR", "R-VSEINSTRUMENTI-CONNECTOR.hosts-and-ids")
@pytest.mark.parametrize(
    "bad_input",
    [
        "https://evil.example/product/x-1712/",
        "https://bff.vseinstrumenti.ru/product/x-1712/",
        "https://cdn.vseinstrumenti.ru/product/x-1712/",
        "https://user@www.vseinstrumenti.ru/product/x-1712/",
        "https://www.vseinstrumenti.ru:8443/product/x-1712/",
        "https://www.vseinstrumenti.ru./product/x-1712/",
        "https://www..vseinstrumenti.ru/product/x-1712/",
        "0",
        "01712",
        "https://www.vseinstrumenti.ru/product/%2e%2e-1712/",
    ],
)
async def test_card_rejects_bad_hosts_ports_and_ids_before_cdp(monkeypatch: pytest.MonkeyPatch, bad_input: str) -> None:
    called = False

    async def boom(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal called
        called = True
        return {}

    monkeypatch.setattr(server, "_cdp_render", boom)
    with pytest.raises(ToolError, match="bad_request"):
        await server.vseinstrumenti_card(bad_input)
    assert called is False


@pytest.mark.req("R-VSEINSTRUMENTI-CONNECTOR", "R-VSEINSTRUMENTI-CONNECTOR.hosts-and-ids")
async def test_card_rebuilds_canonical_url_and_rejects_id_mismatch_uncached(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _patch_render(monkeypatch, CARD_EXTRACTED)
    res = await server.vseinstrumenti_card("https://www.vseinstrumenti.ru/product/anything-1712/?utm=1")
    assert seen == ["https://www.vseinstrumenti.ru/product/x-1712/"]
    assert res.product_id == "1712"
    assert res.price_rub == 24280.0
    assert res.meta.healthy is True
    assert len(server._cache._data) == 1

    # Mismatched card product_id -> ParserDriftError, uncached.
    server._cache._data.clear()
    wrong = copy.deepcopy(CARD_EXTRACTED)
    wrong["product_id"] = "999999"
    wrong["canonical_url"] = "https://www.vseinstrumenti.ru/product/wrong-999999/"
    _patch_render(monkeypatch, wrong)
    with pytest.raises(ToolError, match="parser_drift"):
        await server.vseinstrumenti_card("1712")
    assert len(server._cache._data) == 0


@pytest.mark.req("R-VSEINSTRUMENTI-CONNECTOR", "R-VSEINSTRUMENTI-CONNECTOR.empty-and-carousels")
async def test_card_soft_404_and_http_404_raise_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_render(
        monkeypatch,
        {
            "product_id": None,
            "title": None,
            "price_meta": None,
            "price_text": None,
            "old_price_text": None,
            "price_texts": {"attached": [], "other": []},
            "is_available": None,
            "not_found": True,
            "servicepipe_wall": False,
        },
    )
    with pytest.raises(ToolError, match="not_found"):
        await server.vseinstrumenti_card("15894524")

    async def fail_404(url: str, extract_js: str, wait_ms: int, ctx: Any) -> dict[str, Any]:
        raise NavBlocked(404, url)

    monkeypatch.setattr(server, "_cdp_render", fail_404)
    with pytest.raises(ToolError, match="not_found"):
        await server.vseinstrumenti_card("15894524")


@pytest.mark.req("R-VSEINSTRUMENTI-CONNECTOR", "R-VSEINSTRUMENTI-CONNECTOR.prices-and-oos")
async def test_card_oos_stays_healthy_with_null_price(monkeypatch: pytest.MonkeyPatch) -> None:
    oos = copy.deepcopy(CARD_EXTRACTED)
    oos["is_available"] = False
    _patch_render(monkeypatch, oos)
    res = await server.vseinstrumenti_card("1712")
    assert res.meta.healthy is True
    assert res.price_rub is None
    assert res.old_price_rub is None
    assert res.discount_percent is None
    assert any(w.startswith("info:out_of_stock") for w in res.meta.warnings)


# ------------------------------------------------------------ vseinstrumenti_selfcheck ----


@pytest.mark.req("R-VSEINSTRUMENTI-CONNECTOR", "R-VSEINSTRUMENTI-CONNECTOR.selfcheck")
async def test_selfcheck_bypasses_cache_and_chains_search_to_card(monkeypatch: pytest.MonkeyPatch) -> None:
    search_url = extract.build_search_url(server._SELFCHECK_QUERY)
    card_url = extract.build_card_url("1712")
    # Seed stale cache entries; selfcheck MUST bypass both.
    server._cache.set(search_url, {"items": [], "servicepipe_wall": True})
    server._cache.set(card_url, {"not_found": True})

    seen: list[str] = []

    async def fake_render(url: str, extract_js: str, wait_ms: int, ctx: Any) -> dict[str, Any]:
        seen.append(url)
        if "/search/" in url:
            return copy.deepcopy(SEARCH_EXTRACTED)
        return copy.deepcopy(CARD_EXTRACTED)

    monkeypatch.setattr(server, "_cdp_render", fake_render)
    res = await server.vseinstrumenti_selfcheck()
    assert res.status == "success"
    assert res.healthy is True
    assert res.checks["search"].state == "healthy"
    assert res.checks["card"].state == "healthy"
    assert seen == [search_url, card_url]


@pytest.mark.req("R-VSEINSTRUMENTI-CONNECTOR", "R-VSEINSTRUMENTI-CONNECTOR.selfcheck")
async def test_selfcheck_gates_on_price_gate_and_maps_walls_to_inconclusive(monkeypatch: pytest.MonkeyPatch) -> None:
    unpriced = copy.deepcopy(SEARCH_EXTRACTED)
    unpriced["items"] = [unpriced["items"][1]]  # OOS only -> priced == 0 -> price_gate triggers drift
    _patch_render(monkeypatch, unpriced)
    res_drift = await server.vseinstrumenti_selfcheck()
    assert res_drift.checks["search"].state == "drift"
    assert res_drift.checks["search"].reason == "no_prices"
    assert res_drift.checks["card"].state == "inconclusive"

    # Active 429 cooldown -> inconclusive without calling CDP.
    host_cooldowns().record(server._COOLDOWN_HOST, 25.0, reason="rate_limited", status_code=429)
    res_rl = await server.vseinstrumenti_selfcheck()
    assert res_rl.status == "inconclusive"
    assert res_rl.checks["search"].reason == "rate_limited"


# ------------------------------------------------------------ MCP / skills / zero PII ----


@pytest.mark.req("R-VSEINSTRUMENTI-CONNECTOR", "R-VSEINSTRUMENTI-CONNECTOR.mcp-contract")
async def test_mcp_surface_annotations_resources_wording_and_zero_pii() -> None:
    async with Client(server.mcp) as client:
        tools = await client.list_tools()
        resources = await client.list_resources()

    names = {tool.name for tool in tools}
    assert names == {"vseinstrumenti_search", "vseinstrumenti_card"}
    assert "vseinstrumenti_selfcheck" not in names

    for tool in tools:
        assert isinstance(tool.title, str) and tool.title.strip()
        assert tool.annotations is not None, tool.name
        assert tool.annotations.title is None
        assert tool.annotations.readOnlyHint is True
        assert tool.annotations.destructiveHint is False
        assert tool.annotations.idempotentHint is True
        assert tool.annotations.openWorldHint is True
        assert f"`guide://vseinstrumenti/{tool.name}`" in (tool.description or "")

    # MARKETPLACE_PRICE_WORDING on every old_price_rub output schema field
    for local_tool in registered_tools(server.mcp):
        schema_str = json.dumps(Tool.from_function(local_tool.fn).output_schema, ensure_ascii=False)
        assert "old_price_rub" in schema_str
        assert MARKETPLACE_PRICE_WORDING in schema_str

    # Zero PII field names across output models AND exact test_no_personal_data SENSITIVE walk
    sensitive_re = re.compile(
        r"user|author|name|phone|e_?mail|contact|reviewer|owner|^(?:seller|vendor|merchant|shop|agent|publisher)$|(?:^|_)inn$",
        re.IGNORECASE,
    )

    def _walk_schema_fields(schema: Any, model: str = "$output") -> list[str]:
        found: list[str] = []
        if isinstance(schema, dict):
            for prop in schema.get("properties", {}):
                found.append(f"{model}.{prop}")
            for k, v in schema.items():
                if k in {"$defs", "definitions"}:
                    for def_name, body in v.items():
                        found.extend(_walk_schema_fields(body, def_name))
                elif k == "properties":
                    for prop, body in v.items():
                        found.extend(_walk_schema_fields(body, f"{model}.{prop}"))
                else:
                    found.extend(_walk_schema_fields(v, model))
        elif isinstance(schema, list):
            for v in schema:
                found.extend(_walk_schema_fields(v, model))
        return found

    for local_tool in registered_tools(server.mcp):
        for schema in (Tool.from_function(local_tool.fn).output_schema, local_tool.output_schema):
            hits = [
                path
                for path in _walk_schema_fields(schema, local_tool.name)
                if sensitive_re.search(path.rsplit(".", 1)[-1])
            ]
            assert hits == [], f"Unallowlisted SENSITIVE schema fields: {hits}"

    # Byte-identical SKILL.md pair and shared error reference resource
    skill_main = (REPO_ROOT / "skills/vseinstrumenti-connector/SKILL.md").read_bytes()
    skill_dsh = (REPO_ROOT / "dsh/skills/vseinstrumenti-connector/SKILL.md").read_bytes()
    assert skill_main == skill_dsh
    assert b"\r\n" not in skill_main

    uris = {str(r.uri) for r in resources}
    assert "marketplace://errors" in uris
    assert settings.get_settings().min_gap >= 3.5
