"""Offline native shopping client acceptance at the existing MCP wire.

START_MODULE_CONTRACT
PURPOSE: A user edit requests another scoped compare_basket, never a locally computed quote.
SCOPE: Captured METRO searches through the real parser, compare tools, Markdown export and JS adapter.
DEPENDS: fastmcp.Client; compare_connector.server/export; metro_connector; Node; scripts/test_shopping_ui.mjs.
LINKS: M-DSH-SHOPPING; R-DSH-SHOPPING; R-COMPARE-BASKET.request; R-NO-FABRICATION; R-OFFLINE.
END_MODULE_CONTRACT
START_MODULE_MAP
  test_result_views_and_action_boundaries: Execute portable Host and Client contract cases.
  test_quantity_edit_round_trips_through_mcp: Reprice a real captured offer and keep old clients working.
END_MODULE_MAP
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from compare_connector import server
from compare_connector.export import format_basket_markdown, format_compare_markdown
from fastmcp import Client
from metro_connector.models_output import MetroSearchResponse
from metro_connector.parser import parse_search_payload

ROOT = Path(__file__).resolve().parents[3]
METRO = ROOT / "packages" / "metro-connector" / "tests" / "fixtures"


def _node(*args, value=None):
    result = subprocess.run(
        ["node", "scripts/test_shopping_ui.mjs", *args],
        cwd=ROOT,
        input=json.dumps(value),
        capture_output=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@pytest.mark.req("R-DSH-SHOPPING", "R-READ-ONLY", "R-INPUT-TRUST", "R-NO-FABRICATION")
def test_result_views_and_action_boundaries():
    assert _node() == {"registered": ["compare_prices", "compare_basket", "compare_verify_offer"], "schema": 1}


@pytest.mark.req("R-DSH-SHOPPING", "R-COMPARE-BASKET.request", "R-OFFLINE", "R-FIXTURES")
async def test_quantity_edit_round_trips_through_mcp(monkeypatch):
    # Replace native listing I/O only. Use the pinned store and quantity-tier captures, not synthetic HTML.
    async def search(query, **kwargs):
        fixture = "search_online_levels_live.json" if query == "молоко Распак" else "search_milk_live.json"
        raw = json.loads((METRO / fixture).read_text(encoding="utf-8"))
        return MetroSearchResponse(store_id=10, items=parse_search_payload(raw)["items"])

    monkeypatch.setattr(server, "SOURCES", {"metro": SimpleNamespace(metro_search=search)})
    monkeypatch.setenv("MARKETPLACE_SOURCES", "metro,compare")
    items = [
        {"query": "молоко Распак", "quantity": 3, "unit": "package"},
        {"query": "молоко", "quantity": 2, "unit": "l", "required_attributes": {"fat": "3.2%"}},
    ]
    plan = {"items": items, "sources": ["metro"], "use_online_tiers": True}
    legacy = {"items": [item["query"] for item in items], "sources": ["metro"]}
    async with Client(server.mcp) as mcp:
        offers = await mcp.call_tool("compare_prices", {"query": "молоко", "sources": ["metro"]})
        old = await mcp.call_tool("compare_basket", legacy)
        first = await mcp.call_tool("compare_basket", plan)
        assert first.structured_content["split_basket_total_rub"] == 892
        assert old.structured_content["items"][1]["best_offer"]["purchase"] is None
        assert "молоко" in format_compare_markdown(offers.structured_content).lower()
        assert "молоко" in format_basket_markdown(first.structured_content).lower()
        # DSH persists MCP text for replay, not the transient program value. Check both paths use identical data.
        for answer in (first, old, offers):
            assert json.loads(answer.content[0].text) == answer.structured_content
        request = _node("--edit", value={"plan": plan, "text": first.content[0].text})
        assert request["name"] == "mcp__rumarket__compare_basket"
        assert request["args"] == {**plan, "items": [{**items[0], "quantity": 2}, items[1]]}
        fresh = await mcp.call_tool("compare_basket", request["args"])
        assert fresh.structured_content["split_basket_total_rub"] != first.structured_content["split_basket_total_rub"]
        view = _node(
            "--fresh",
            value={
                "plan": plan,
                "text": first.content[0].text,
                "updated": fresh.structured_content,
                "prices": offers.content[0].text,
                "legacy": old.content[0].text,
            },
        )
        assert view["total"] == fresh.structured_content["split_basket_total_rub"]
        assert view["purchase"]["sale_units"] == 2
        assert (
            view["purchase"]["line_total_rub"]
            == fresh.structured_content["items"][0]["best_offer"]["purchase"]["line_total_rub"]
        )
        assert view["legacy"] == old.structured_content["split_basket_total_rub"]
        assert view["price"] == offers.structured_content["offers"][0]["price_rub"]
        assert view["photo"].startswith("https://cdn.metro-cc.ru/")
        assert view["link"].startswith("https://online.metro-cc.ru/products/")
        assert (await mcp.call_tool("compare_basket", legacy)).structured_content == old.structured_content
