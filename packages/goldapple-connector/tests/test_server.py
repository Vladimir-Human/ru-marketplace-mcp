"""Offline public-tool tests for the Gold Apple (goldapple.ru) MCP connector.

Only the CDP in-page fetch seam (``_cdp_fetch_json`` or ``chrome_cdp.open_page``)
is monkeypatched; all URL/itemId/cityId validation, loyalty separation,
zero-match fallback filtering, 429 cooldown propagation, device-check / WAF
classification, cache admission, selfcheck, and MCP contracts run real code.
"""

from __future__ import annotations

import contextlib
import json
import re
from pathlib import Path
from typing import Any

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from fastmcp.tools import Tool
from goldapple_connector import server, settings
from mcp_core.output_schema import registered_tools
from mcp_core.pacing import host_cooldowns
from mcp_core.sources import MARKETPLACE_PRICE_WORDING
from mcp_core.transport import chrome_cdp

REPO_ROOT = Path(__file__).resolve().parents[3]
FIXTURES = Path(__file__).parent / "fixtures"


def _fixture_text(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _fixture_json(name: str) -> dict[str, Any]:
    return json.loads(_fixture_text(name))


def _patch_fetch(
    monkeypatch: pytest.MonkeyPatch,
    *,
    status: int = 200,
    body: str = "",
    checking: bool = False,
) -> list[str]:
    seen: list[str] = []

    async def fake_fetch(api_path: str, label: str, ctx: Any = None) -> tuple[int, str, bool]:
        seen.append(api_path)
        return status, body, checking

    monkeypatch.setattr(server, "_cdp_fetch_json", fake_fetch)
    return seen


# ------------------------------------------------------------ goldapple_search ----


@pytest.mark.req("R-GOLDAPPLE-CONNECTOR", "R-GOLDAPPLE-CONNECTOR.cache-and-drift")
async def test_search_parses_real_fixture_caches_healthy_and_recovers_pacer(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _patch_fetch(monkeypatch, status=200, body=_fixture_text("search_vivienne.json"))
    server._pacer.record_refusal()
    assert server._pacer._consecutive_refusals == 1

    first = await server.goldapple_search("тушь vivienne sabo", limit=2)
    second = await server.goldapple_search("тушь vivienne sabo", limit=4)

    assert len(seen) == 1
    assert first.tier_used == "cdp"
    assert second.tier_used == "cache"
    assert first.count == 2
    assert second.count == 4
    assert first.meta.healthy is True
    assert first.items[0].price_rub == 339.0
    assert first.items[0].old_price_rub == 629.0
    assert first.items[0].discount_percent == 46
    assert server._pacer._consecutive_refusals == 0
    assert host_cooldowns().active(server._COOLDOWN_HOST) is None


@pytest.mark.req("R-GOLDAPPLE-CONNECTOR", "R-GOLDAPPLE-CONNECTOR.zero-match-fallback")
async def test_search_zero_match_fallback_returns_healthy_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_fetch(monkeypatch, status=200, body=_fixture_text("search_empty_fallback.json"))
    res = await server.goldapple_search("фывйцукенгшщз999")
    assert res.count == 0
    assert res.items == []
    assert res.meta.healthy is True
    assert any(w.startswith("info:no_results") for w in res.meta.warnings)


@pytest.mark.req("R-GOLDAPPLE-CONNECTOR", "R-GOLDAPPLE-CONNECTOR.cache-and-drift")
async def test_search_all_oos_and_loyalty_only_stay_healthy_while_priceless_drifts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # All-OOS search stays healthy with info:all_out_of_stock
    oos_env = _fixture_json("search_vivienne.json")
    for p in oos_env["data"]["products"]:
        p["inStock"] = False
    _patch_fetch(monkeypatch, status=200, body=json.dumps(oos_env, ensure_ascii=False))
    res_oos = await server.goldapple_search("тушь oos")
    assert res_oos.meta.healthy is True
    assert all(it.price_rub is None and it.old_price_rub is None for it in res_oos.items)
    assert any(w.startswith("info:all_out_of_stock") for w in res_oos.meta.warnings)

    # Loyalty-only search stays healthy with info:loyalty_card_prices
    server._cache._data.clear()
    loy_env = _fixture_json("search_vivienne.json")
    loy_env["data"]["products"] = [loy_env["data"]["products"][0]]
    loy_env["data"]["products"][0]["price"] = {
        "regular": None,
        "discount": None,
        "loyalty": {"amount": 500, "currency": "RUB", "denominator": 1},
        "actual": {"amount": 500, "currency": "RUB", "denominator": 1},
        "hasLoyalty": True,
    }
    _patch_fetch(monkeypatch, status=200, body=json.dumps(loy_env, ensure_ascii=False))
    res_loy = await server.goldapple_search("тушь карта")
    assert res_loy.meta.healthy is True
    assert res_loy.items[0].price_rub is None
    assert res_loy.items[0].card_price_rub == 500.0
    assert any(w.startswith("info:loyalty_card_prices") for w in res_loy.meta.warnings)

    # In-stock priceless drift -> healthy=False, uncached
    server._cache._data.clear()
    drift_env = _fixture_json("search_vivienne.json")
    drift_env["data"]["products"] = [drift_env["data"]["products"][0]]
    drift_env["data"]["products"][0]["price"] = {}
    _patch_fetch(monkeypatch, status=200, body=json.dumps(drift_env, ensure_ascii=False))
    res_drift = await server.goldapple_search("тушь без цены")
    assert res_drift.meta.healthy is False
    assert any("no_prices_on_page" in w for w in res_drift.meta.warnings)
    assert len(server._cache._data) == 0


# ------------------------------------------------------------ walls, 429 cooldowns & body cap ----


@pytest.mark.req("R-GOLDAPPLE-CONNECTOR", "R-GOLDAPPLE-CONNECTOR.walls-and-cooldowns")
async def test_device_check_and_waf_403_classify_honestly(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_fetch(
        monkeypatch,
        status=200,
        body="<html><head><title>Gold Apple — checking device</title></head><body>wait</body></html>",
        checking=True,
    )
    with pytest.raises(ToolError, match="challenge_required"):
        await server.goldapple_search("тушь")
    assert server._pacer._consecutive_refusals == 1

    _patch_fetch(
        monkeypatch,
        status=403,
        body="<html><body style='background:#c8df34'><h1>An error occurred.</h1></body></html>",
        checking=False,
    )
    with pytest.raises(ToolError, match="transport_down"):
        await server.goldapple_search("тушь")


@pytest.mark.req("R-GOLDAPPLE-CONNECTOR", "R-GOLDAPPLE-CONNECTOR.walls-and-cooldowns")
async def test_inpage_429_records_host_cooldown_and_fast_fails_before_open_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opens = 0

    class Fake429Page:
        async def evaluate(self, js: str, args: list[Any]) -> str:
            return json.dumps(
                {
                    "status": 429,
                    "body": "Too Many Requests",
                    "contentType": "text/plain",
                    "retryAfter": "42",
                    "checkingDevice": False,
                }
            )

    @contextlib.asynccontextmanager
    async def fake_open_page(url: str, **kwargs: Any):
        nonlocal opens
        opens += 1
        yield Fake429Page()

    monkeypatch.setattr(chrome_cdp, "open_page", fake_open_page)

    with pytest.raises(ToolError, match="rate_limited"):
        await server.goldapple_search("тушь")
    assert opens == 1
    entry = host_cooldowns().active(server._COOLDOWN_HOST)
    assert entry is not None and entry.remaining_s > 35.0

    # Second call fast-fails before opening CDP page.
    with pytest.raises(ToolError, match="rate_limited"):
        await server.goldapple_search("парфюм")
    assert opens == 1


@pytest.mark.req("R-GOLDAPPLE-CONNECTOR", "R-GOLDAPPLE-CONNECTOR.walls-and-cooldowns")
async def test_nav_blocked_429_and_body_cap_599_handled_cleanly(monkeypatch: pytest.MonkeyPatch) -> None:
    @contextlib.asynccontextmanager
    async def fail_nav_429(url: str, **kwargs: Any):
        raise chrome_cdp.NavBlocked(429, url)
        yield  # pragma: no cover

    monkeypatch.setattr(chrome_cdp, "open_page", fail_nav_429)
    with pytest.raises(ToolError, match="rate_limited"):
        await server.goldapple_search("крем")
    entry = host_cooldowns().active(server._COOLDOWN_HOST)
    assert entry is not None and 20.0 < entry.remaining_s <= 30.5

    host_cooldowns().clear(server._COOLDOWN_HOST)

    class FakeCapPage:
        async def evaluate(self, js: str, args: list[Any]) -> str:
            return json.dumps(
                {
                    "status": 599,
                    "body": "BODY_CAP_EXCEEDED",
                    "contentType": "application/json",
                    "retryAfter": None,
                    "checkingDevice": False,
                }
            )

    @contextlib.asynccontextmanager
    async def open_cap(url: str, **kwargs: Any):
        yield FakeCapPage()

    monkeypatch.setattr(chrome_cdp, "open_page", open_cap)
    with pytest.raises(ToolError, match="transport_down"):
        await server.goldapple_search("крем")


# ------------------------------------------------------------ goldapple_card ----


@pytest.mark.req("R-GOLDAPPLE-CONNECTOR", "R-GOLDAPPLE-CONNECTOR.hosts-and-ids")
@pytest.mark.parametrize(
    "bad_input",
    [
        "https://evil.example/3216800006-cabaret",
        "https://cdn-01.goldapple.ru/3216800006-cabaret",
        "https://user@goldapple.ru/3216800006-cabaret",
        "https://goldapple.ru:8443/3216800006-cabaret",
        "https://goldapple.ru./3216800006-cabaret",
        "https://www..goldapple.ru/3216800006-cabaret",
        "0",
        "03216800006",
        "12345",
        "https://goldapple.ru/3216800006-%2e%2e",
    ],
)
async def test_card_rejects_bad_hosts_ports_and_ids_before_cdp(monkeypatch: pytest.MonkeyPatch, bad_input: str) -> None:
    called = False

    async def boom(*args: Any, **kwargs: Any) -> tuple[int, str, bool]:
        nonlocal called
        called = True
        return 200, "{}", False

    monkeypatch.setattr(server, "_cdp_fetch_json", boom)
    with pytest.raises(ToolError, match="bad_request"):
        await server.goldapple_card(bad_input)
    assert called is False


@pytest.mark.req("R-GOLDAPPLE-CONNECTOR", "R-GOLDAPPLE-CONNECTOR.hosts-and-ids")
async def test_card_parses_loyalty_fixture_and_rejects_mismatched_id_uncached(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _patch_fetch(monkeypatch, status=200, body=_fixture_text("card_loyalty.json"))
    res = await server.goldapple_card("https://goldapple.ru/19000470510-aqua-zenzero?utm=1")
    assert len(seen) == 1
    assert "itemId=19000470510" in seen[0]
    assert res.item_id == "19000470510"
    assert res.price_rub == 17000.0
    assert res.card_price_rub == 13600.0
    assert res.old_price_rub is None
    assert res.meta.healthy is True

    # Mismatched itemId -> ParserDriftError, uncached
    server._cache._data.clear()
    _patch_fetch(monkeypatch, status=200, body=_fixture_text("card_sale.json"))
    with pytest.raises(ToolError, match="parser_drift"):
        await server.goldapple_card("19000470510")
    assert len(server._cache._data) == 0


@pytest.mark.req("R-GOLDAPPLE-CONNECTOR", "R-GOLDAPPLE-CONNECTOR.walls-and-cooldowns")
async def test_card_http_404_raises_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_fetch(monkeypatch, status=404, body='{"error": "Not Found"}')
    with pytest.raises(ToolError, match="not_found"):
        await server.goldapple_card("9999999999")


# ------------------------------------------------------------ goldapple_selfcheck ----


@pytest.mark.req("R-GOLDAPPLE-CONNECTOR", "R-GOLDAPPLE-CONNECTOR.selfcheck")
async def test_selfcheck_bypasses_cache_chains_search_to_card_and_gates_prices(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    city = settings.get_settings().city_id
    q_key = f"search:{city}:{settings.get_settings().selfcheck_query.lower()}"
    c_key = f"card:{city}:3216800006"
    # Seed poisoned cache entries that MUST be bypassed.
    server._cache.set(q_key, {"data": {"products": []}})
    server._cache.set(c_key, {"data": {}})

    seen: list[str] = []

    async def fake_fetch(api_path: str, label: str, ctx: Any = None) -> tuple[int, str, bool]:
        seen.append(api_path)
        if "autocomplete" in api_path:
            return 200, _fixture_text("search_vivienne.json"), False
        return 200, _fixture_text("card_sale.json"), False

    monkeypatch.setattr(server, "_cdp_fetch_json", fake_fetch)
    res = await server.goldapple_selfcheck()
    assert res.status == "success"
    assert res.healthy is True
    assert res.checks["search"].state == "healthy"
    assert res.checks["card"].state == "healthy"
    assert len(seen) == 2

    # Unpriced OOS search -> R.price_gate flags drift
    oos_env = _fixture_json("search_vivienne.json")
    for p in oos_env["data"]["products"]:
        p["inStock"] = False
    _patch_fetch(monkeypatch, status=200, body=json.dumps(oos_env, ensure_ascii=False))
    res_drift = await server.goldapple_selfcheck()
    assert res_drift.checks["search"].state == "drift"
    assert res_drift.checks["search"].reason == "no_prices"
    assert res_drift.checks["card"].state == "inconclusive"

    # Zero-match canary -> inconclusive (baseline_gone)
    _patch_fetch(monkeypatch, status=200, body=_fixture_text("search_empty_fallback.json"))
    res_empty = await server.goldapple_selfcheck()
    assert res_empty.checks["search"].state == "inconclusive"
    assert res_empty.checks["search"].reason == "baseline_gone"


# ------------------------------------------------------------ MCP / skills / zero PII ----


@pytest.mark.req("R-GOLDAPPLE-CONNECTOR", "R-GOLDAPPLE-CONNECTOR.mcp-contract")
async def test_mcp_surface_annotations_resources_wording_and_zero_pii() -> None:
    async with Client(server.mcp) as client:
        tools = await client.list_tools()
        resources = await client.list_resources()

    names = {tool.name for tool in tools}
    assert names == {"goldapple_search", "goldapple_card"}
    assert "goldapple_selfcheck" not in names

    for tool in tools:
        assert isinstance(tool.title, str) and tool.title.strip()
        assert tool.annotations is not None, tool.name
        assert tool.annotations.title is None
        assert tool.annotations.readOnlyHint is True
        assert tool.annotations.destructiveHint is False
        assert tool.annotations.idempotentHint is True
        assert tool.annotations.openWorldHint is True
        assert f"`guide://goldapple/{tool.name}`" in (tool.description or "")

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
    skill_main = (REPO_ROOT / "skills/goldapple-connector/SKILL.md").read_bytes()
    skill_dsh = (REPO_ROOT / "dsh/skills/goldapple-connector/SKILL.md").read_bytes()
    assert skill_main == skill_dsh
    assert b"\r\n" not in skill_main

    uris = {str(r.uri) for r in resources}
    assert "marketplace://errors" in uris
    assert settings.get_settings().min_gap >= 4.0
