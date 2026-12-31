"""Offline contracts for the optional DSH-only grocery skills.

START_MODULE_CONTRACT
PURPOSE: Bind the shopping instructions to real MCP profile inventories and the quantity planner.
SCOPE: Read the shipped skills; list tools without calling them. No model, network or user state.
DEPENDS: compare_connector, marketplace_connector, pytest, yaml; stdlib json, pathlib, re.
LINKS: M-DSH-GROCERY-SKILLS; R-DSH-GROCERY-SKILLS; R-COMPARE-BASKET.lines; R-NO-FABRICATION.
END_MODULE_CONTRACT
START_MODULE_MAP
  test_*: Separate catalog, minimal tool/profile contracts, typed example and missing evidence.
  scripts/test_grocery_skills.mjs: isolated DSH catalog, prompt replay and decision gates.
END_MODULE_MAP
"""

import json
import re
from pathlib import Path

import pytest
import yaml
from compare_connector.basket import prepare_basket
from compare_connector.basket_lines import quote_line
from compare_connector.models_output import MarketOffer, SaleTerms

DSH = Path(__file__).resolve().parents[3] / "dsh"
GROCERY = DSH / "grocery-skills"
NAMES = {"grocery-buyer", "product-advisor"}


def _skill(name: str) -> str:
    return (GROCERY / name / "SKILL.md").read_text(encoding="utf-8")


@pytest.mark.req("R-DSH-GROCERY-SKILLS.discovery")
def test_two_self_contained_entries_outside_the_parity_collection():
    legacy = {path.parent.name for path in (DSH / "skills").glob("*/SKILL.md")}
    assert len(legacy) == 53 and legacy.isdisjoint(NAMES)
    assert {path.parent.name for path in GROCERY.glob("*/SKILL.md")} == NAMES
    for name in NAMES:
        start, front, body = _skill(name).split("---", 2)
        metadata = yaml.safe_load(front)
        assert not start and metadata["name"] == name
        assert 60 <= len(metadata["description"]) <= 500  # DSH model catalog before truncation
        assert "mcp__rumarket__load_tools" in body
        assert "compare_verify_offer" in body and "source_outcomes" in body
        assert not re.search(r"\.(?:m?js|py)\b|dsh-native/", body)


@pytest.mark.req("R-DSH-GROCERY-SKILLS.routing")
async def test_routes_start_with_a_real_tool_on_the_smallest_profile():
    from compare_connector import decision_server, server
    from marketplace_connector import server as unified

    profiles = {
        "Compare": {tool.name for tool in await server.mcp.list_tools()},
        "Decision": {tool.name for tool in await decision_server.mcp.list_tools()},
        "Full": {tool.name for tool in await unified.mcp.list_tools()},
    }
    # An advertised capability, never a promise that this installation has enabled it.
    optional = {"compare_grocery_advisor", "compare_grocery_deals", "compare_watchlist_scan"}
    text = "\n".join(_skill(name) for name in sorted(NAMES))
    mentioned = set(re.findall(r"\b(?:compare_\w+|decision_\w+|\w+_card|\w+_search)\b", text))
    assert optional <= mentioned <= profiles["Compare"] | profiles["Decision"] | profiles["Full"] | optional
    rows = re.findall(r"^\| (\w+) \| (Compare|Decision|Full) \| `(\w+)` \|", text, re.MULTILINE)
    assert {tool for _, _, tool in rows} >= {
        "compare_prices",
        "compare_basket",
        "compare_verify_offer",
        "compare_watchlist",
        "decision_inspect",
        "metro_card",
    } | optional
    for intent, profile, tool in rows:
        if tool in optional:
            assert profile == "Compare"
        else:
            assert profile == next(label for label, tools in profiles.items() if tool in tools), intent


@pytest.mark.req("R-DSH-GROCERY-SKILLS.evidence", "R-COMPARE-BASKET.lines", "R-NO-FABRICATION")
def test_quantity_example_prices_whole_packs_but_not_unknown_sizes_or_prices():
    """Run the actual skill example through production validation and whole-pack pricing."""
    [example] = re.findall(r"```json\n(.*?)\n```", _skill("grocery-buyer"), re.DOTALL)
    request = json.loads(example)
    queries, plan, sources = prepare_basket(**request, sort_by="price", use_online_tiers=False)
    assert queries == ["молоко", "сыр"] and sources == ["@grocery"] and plan is not None
    milk, cheese = plan.items
    assert [(item.quantity, item.unit) for item in plan.items] == [(2, "l"), (350, "g")]
    # Unit arithmetic, not a listing capture: 2 L needs three 900 ml packs and 350 g two 200 g packs.
    for item, terms, packs, surplus in [
        (milk, SaleTerms(volume_ml=900), 3, 0.7),
        (cheese, SaleTerms(weight_g=200), 2, 50),
    ]:
        offer = MarketOffer(title=item.query, price_rub=100, in_stock=True, sale_terms=terms)
        cost = quote_line(item, offer, use_online_tiers=plan.use_online_tiers)
        assert cost and (cost.sale_units, cost.surplus, cost.line_total_rub) == (packs, surplus, 100 * packs)
        for change in ({"price_rub": None}, {"sale_terms": SaleTerms()}, {"in_stock": False}):
            assert quote_line(item, offer.model_copy(update=change), use_online_tiers=False) is None
