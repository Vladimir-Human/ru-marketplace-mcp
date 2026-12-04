"""Offline tests for @category presets and category reporting in compare-connector.

START_MODULE_CONTRACT
PURPOSE: Prove R-SOURCE-CATEGORY-PRESETS.selection and R-SOURCE-CATEGORY-PRESETS.inventory in compare_prices
         and compare_sources: @hardware / @electronics+ozon / @grocery expansion, unknown @preset BadRequestError
         listing valid presets, MARKETPLACE_SOURCES interaction, and compare_sources categories/presets reporting.
SCOPE: compare_connector.server with stubbed search implementations; no network.
DEPENDS: pytest; fastmcp.exceptions.ToolError; compare_connector.server; mcp_core.sources.
LINKS: M-COMPARE; M-SOURCES; M-SOURCE-SELECTION; R-SOURCE-CATEGORY-PRESETS.
END_MODULE_CONTRACT
START_MODULE_MAP
  _stub_all: Replace search implementations with call-recording stubs.
  test_compare_prices_expands_category_presets: Verify @hardware and mixed ['@electronics', 'ozon'].
  test_compare_prices_handles_grocery_preset_cleanly: Verify empty @grocery fails distinctly vs unknown preset, and mixes with ozon.
  test_compare_prices_rejects_unknown_preset_with_valid_list: Verify BadRequestError listing valid presets.
  test_compare_prices_preset_respects_marketplace_sources_env: Verify preset narrows to selected env without leaking deselected sources.
  test_compare_sources_reports_categories_and_presets: Verify compare_sources output carries categories and presets.
END_MODULE_MAP
"""

from __future__ import annotations

import json

import pytest
from compare_connector import server
from compare_connector.models_output import MarketOffer
from fastmcp.exceptions import ToolError
from mcp_core.sources import CATEGORY_PRESETS, COMPARE_SOURCES, SOURCE_CATEGORIES


def _stub_all(monkeypatch: pytest.MonkeyPatch, calls: list[str]) -> None:
    names = list(server._SEARCH_IMPLS)

    def make(name: str):
        async def search(query: str, limit: int) -> list[MarketOffer]:
            calls.append(name)
            return [MarketOffer(source=name, product_id=f"{name}-1", title=f"{query} ({name})", price_rub=1000.0)]

        return search

    monkeypatch.setattr(server, "_SEARCH_IMPLS", {name: make(name) for name in names})
    monkeypatch.setattr(server, "SOURCES", dict.fromkeys(names, object()))
    monkeypatch.delenv("MARKETPLACE_SOURCES", raising=False)


@pytest.mark.req("R-SOURCE-CATEGORY-PRESETS", "R-SOURCE-CATEGORY-PRESETS.selection")
async def test_compare_prices_expands_category_presets(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    _stub_all(monkeypatch, calls)

    hw = await server.compare_prices(query="Ryzen 7 9700X", sources=["@hardware"])
    expected_hw = [name for name in CATEGORY_PRESETS["hardware"] if name in server._SEARCH_IMPLS]
    assert hw.sources_queried == expected_hw
    assert set(calls) == set(expected_hw)

    calls.clear()
    mixed = await server.compare_prices(query="ноутбук", sources=["@electronics", "ozon", "dns"])
    expected_el = [name for name in CATEGORY_PRESETS["electronics"] if name in server._SEARCH_IMPLS]
    assert mixed.sources_queried == list(dict.fromkeys([*expected_el, "ozon"]))
    assert calls.count("dns") == 1
    assert "ozon" in calls


@pytest.mark.req("R-SOURCE-CATEGORY-PRESETS", "R-SOURCE-CATEGORY-PRESETS.selection")
async def test_compare_prices_handles_grocery_preset_cleanly(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    _stub_all(monkeypatch, calls)

    # @grocery is a valid preset; if no grocery connector is registered yet, it fails cleanly
    # without calling it an unknown preset, and combining ["@grocery", "ozon"] queries ozon.
    if not CATEGORY_PRESETS["grocery"]:
        with pytest.raises(ToolError) as exc_info:
            await server.compare_prices(query="молоко 1 л", sources=["@grocery"])
        payload = json.loads(str(exc_info.value))
        assert payload["error"] == "bad_request"
        assert "unknown preset" not in payload["message"].lower()
        assert "@grocery" in payload["message"]
        assert calls == []

    mixed = await server.compare_prices(query="молоко 1 л", sources=["@grocery", "ozon"])
    assert "ozon" in mixed.sources_queried
    assert "ozon" in calls


@pytest.mark.req("R-SOURCE-CATEGORY-PRESETS", "R-SOURCE-CATEGORY-PRESETS.selection")
@pytest.mark.parametrize("bad_sources", [["@bogus"], ["@"], ["@hardware", "@nope"]])
async def test_compare_prices_rejects_unknown_preset_with_valid_list(
    monkeypatch: pytest.MonkeyPatch, bad_sources: list[str]
) -> None:
    calls: list[str] = []
    _stub_all(monkeypatch, calls)

    with pytest.raises(ToolError) as exc_info:
        await server.compare_prices(query="тест", sources=bad_sources)
    payload = json.loads(str(exc_info.value))
    assert payload["error"] == "bad_request"
    assert "preset" in payload["message"].lower()
    for preset in ("@hardware", "@electronics", "@general", "@grocery"):
        assert preset in payload["message"]
    assert calls == []


@pytest.mark.req("R-SOURCE-CATEGORY-PRESETS", "R-SOURCE-CATEGORY-PRESETS.selection")
async def test_compare_prices_preset_respects_marketplace_sources_env(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    _stub_all(monkeypatch, calls)
    monkeypatch.setenv("MARKETPLACE_SOURCES", "dns,citilink,compare")

    result = await server.compare_prices(query="RTX 4070", sources=["@hardware"])
    assert result.sources_queried == ["dns", "citilink"]
    assert calls == ["dns", "citilink"]

    # Preset with zero enabled sources fails loudly with bad_request.
    calls.clear()
    with pytest.raises(ToolError) as exc_info:
        await server.compare_prices(query="кроссовки", sources=["@fashion"])
    payload = json.loads(str(exc_info.value))
    assert payload["error"] == "bad_request"
    assert calls == []

    # Explicit deselected source alongside a preset is still refused.
    with pytest.raises(ToolError) as exc_info2:
        await server.compare_prices(query="RTX 4070", sources=["@hardware", "ozon"])
    payload2 = json.loads(str(exc_info2.value))
    assert payload2["error"] == "bad_request"
    assert "deselected" in payload2["message"]
    assert calls == []


@pytest.mark.req("R-SOURCE-CATEGORY-PRESETS", "R-SOURCE-CATEGORY-PRESETS.inventory")
async def test_compare_sources_reports_categories_and_presets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MARKETPLACE_SOURCES", raising=False)
    monkeypatch.setattr(server, "SOURCES", dict.fromkeys(COMPARE_SOURCES, object()))

    report = await server.compare_sources()
    assert "categories" in report
    for source_name in COMPARE_SOURCES:
        assert report["categories"][source_name] == list(SOURCE_CATEGORIES[source_name])
    assert "presets" in report
    assert set(report["presets"]["@hardware"]) == set(CATEGORY_PRESETS["hardware"])
    assert "@grocery" in report["presets"]
