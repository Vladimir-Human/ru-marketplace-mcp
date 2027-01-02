"""Cross-component grocery checks. Only source I/O is replaced."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from compare_connector import server
from compare_connector.models_output import MarketOffer
from fastmcp import Client


@pytest.mark.req("R-GROCERY-LOCATION.evidence", "R-COMPARE-BASKET.store")
async def test_identical_sku_at_two_nodes_keeps_both_until_checkout(monkeypatch):
    async def rows(query, limit):
        return [
            MarketOffer(source="metro", store_key=key, product_id="202", title=query, price_rub=price)
            for key, price in ([("A", 100), ("B", 140)] if query == "молоко" else [("B", 90)])
        ]

    monkeypatch.delenv("MARKETPLACE_SOURCES", raising=False)
    monkeypatch.setattr(server, "SOURCES", {"metro": object()})
    monkeypatch.setattr(server, "_SEARCH_IMPLS", {"metro": rows})
    async with Client(server.mcp) as client:
        reply = await client.call_tool("compare_basket", {"items": ["молоко", "сыр"], "sources": ["metro"]})
    data = reply.structured_content
    assert data["best_single_store_total_rub"] == 230
    assert data["single_store_totals"][0]["store_key"] == "B"
    assert data["split_basket_total_rub"] == 190 and data["split_savings_rub"] == 40


@pytest.mark.req("R-GROCERY-LOCATION.routing", "R-GROCERY-LOCATION.evidence", "R-OFFER-FRESHNESS.policy")
async def test_store_evidence_does_not_echo_a_requested_merchant_as_observed_stock(monkeypatch):
    from auchan_connector import models_output, parser

    seen = []

    async def search(**kwargs):
        seen.append(kwargs.get("merchant_id"))
        path = Path(__file__).resolve().parents[2] / "auchan-connector" / "tests" / "fixtures" / "search_milk_live.json"
        rows = parser.parse_search_payload(json.loads(path.read_text(encoding="utf-8")))["items"]
        return models_output.AuchanSearchResponse(items=rows, merchant_id=3)

    monkeypatch.setattr(server, "SOURCES", {"auchan": SimpleNamespace(auchan_search=search)})
    monkeypatch.delenv("MARKETPLACE_SOURCES", raising=False)
    options = {"location": {"stores": {"auchan": 3}}, "freshness": {"max_age_s": 10, "require_fresh": True}}
    async with Client(server.mcp) as client:
        response = await client.call_tool(
            "compare_prices", {"query": "молоко", "sources": ["auchan"], "options": options}
        )
        data = response.structured_content
        assert seen == [3]
        assert data["source_outcomes"][0]["location"]["selected_id"] == "3"
        assert {o["store_key"] for o in data["offers"]} == {"18"}
        assert data["offers"][0]["freshness"]["status"] == "unknown"
        assert data["cheapest_comparable"] is None
        basket = await client.call_tool(
            "compare_basket", {"items": ["молоко", "сыр"], "sources": ["auchan"], "options": options}
        )
        assert basket.structured_content["locations"]["auchan"]["store_keys"] == ["18"]
        assert (
            not basket.structured_content["split_complete"] and basket.structured_content["best_single_store"] is None
        )
        seen.clear()
        for invalid in (
            {"location": {"stores": {"auchan": False}}},
            {"unsupported": True},
            {"freshness": {"max_age_s": -1}},
        ):
            rejected = await client.call_tool(
                "compare_prices", {"query": "молоко", "sources": ["auchan"], "options": invalid}, raise_on_error=False
            )
            assert rejected.is_error and rejected.structured_content is None
        assert not seen


@pytest.mark.req("R-COMPARE-CHECKOUT.basket", "R-COMPARE-CHECKOUT.delivery", "R-GROCERY-PRICING.offer")
async def test_public_member_quote_never_replaces_the_base_comparison(monkeypatch):
    from compare_connector.grocery_pricing import native_promotions
    from compare_connector.models_output import SaleTerms

    async def search(query, limit):
        a = MarketOffer(
            source="globus",
            store_key="A",
            product_id="a-" + query,
            title=query,
            price_rub=100,
            in_stock=True,
            sale_terms=SaleTerms(available=10),
        )
        if query == "чай":
            return [a]
        b = MarketOffer(
            source="globus",
            store_key="B",
            product_id="b-milk",
            title=query,
            price_rub=120,
            in_stock=True,
            sale_terms=SaleTerms(available=10),
        )
        return [a, b.model_copy(update={"promotions": native_promotions(b, card_price_rub=50)})]

    monkeypatch.delenv("MARKETPLACE_SOURCES", raising=False)
    monkeypatch.setattr(server, "SOURCES", {"globus": object()})
    monkeypatch.setattr(server, "_SEARCH_IMPLS", {"globus": search})
    profile = {"loyalty_programs": ["globus_card"]}
    rates = [
        {"source": "globus", "store_key": "A", "fee_rub": 0},
        {"source": "globus", "store_key": "B", "fee_rub": 15},
    ]
    args = {"items": [{"query": q, "unit": "package", "quantity": 1} for q in ("молоко", "чай")], "sources": ["globus"]}
    async with Client(server.mcp) as client:
        price = await client.call_tool(
            "compare_prices", {"query": "молоко", "sources": ["globus"], "options": {"checkout": {"profile": profile}}}
        )
        assert price.structured_content["cheapest_comparable"]["price_rub"] == 100
        assert price.structured_content["personalized"]["personalized_price_rub"] == 50
        reply = await client.call_tool(
            "compare_basket", {**args, "options": {"checkout": {"profile": profile, "delivery": {"rates": rates}}}}
        )
        data = reply.structured_content
        assert data["best_single_store_total_rub"] == data["split_basket_total_rub"] == 200
        assert data["checkout"]["delivery"]["recommendation"] == "split"
        assert data["checkout"]["total_rub"] == 165 and data["checkout"]["net_savings_rub"] == 35
        assert data["items"][0]["best_offer"]["freshness"]["status"] == "unknown"
        assert "globus_card" not in json.dumps(data["locations"])
        regular = await client.call_tool("compare_basket", args)
        assert regular.structured_content["checkout"] is None
        assert regular.structured_content["split_basket_total_rub"] == 200


@pytest.mark.req("R-GROCERY-WATCH.cli", "R-FEEDBACK.cli")
@pytest.mark.parametrize("path", [["watchlist", "check"], ["feedback"]])
def test_operator_commands_are_discoverable_without_storage_or_network(path, monkeypatch, capsys):
    from marketplace_connector import cli

    monkeypatch.delenv("MCP_FEEDBACK_DB", raising=False)
    monkeypatch.delenv("MCP_PRICE_HISTORY_DB", raising=False)
    assert cli.main([*path, "--help"]) == 0
    result = capsys.readouterr()
    assert " ".join(path) in result.out and not result.err
