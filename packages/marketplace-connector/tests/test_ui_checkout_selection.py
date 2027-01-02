"""Regression checks for checkout selection and exact-card evidence at the DSH boundary.

START_MODULE_CONTRACT
PURPOSE: Follow selected SKUs through real checkout serialization, the Web projection and the Host command.
SCOPE: Offline, typed listing/card inputs only. No replacement pricing logic, DSH profile or network.
DEPENDS: FastMCP Client; compare_connector.server, models_output and grocery_pricing; Node shopping harness.
LINKS: M-DSH-SHOPPING; R-DSH-SHOPPING; R-COMPARE-CHECKOUT.basket; R-COMPARE-CHECKOUT.delivery; R-NO-FABRICATION.
END_MODULE_CONTRACT
START_MODULE_MAP
  _select: Replay original FastMCP text and capture the actual registered command requests.
  test_*: Bind selected line numbers, branch, discounts and exact verification to the same server evidence.
END_MODULE_MAP
"""

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from compare_connector import server
from compare_connector.grocery_pricing import native_promotions
from compare_connector.models_output import MarketOffer, SaleTerms
from fastmcp import Client


def _select(**payload):
    run = subprocess.run(
        ["node", "scripts/test_shopping_ui.mjs", "--selection"],
        cwd=Path(__file__).resolve().parents[3],
        input=json.dumps(payload),
        capture_output=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout)


def _offer(sku, price, title="молоко", store="A", **fields):
    return MarketOffer(
        source="globus",
        store_key=store,
        title=title,
        product_id=sku,
        price_rub=price,
        in_stock=True,
        sale_terms=SaleTerms(available=10),
        **fields,
    )


@pytest.fixture
def listings(monkeypatch):
    # Replace only source reads. Exercise the public comparison, checkout and verification implementations.
    rows = {"молоко": [_offer("cheaper", 75), _offer("free", 90)], "чай": [_offer("tea", 30, "чай")]}

    async def search(query, limit):
        return rows[query][:limit]

    async def card(product_id_or_url):
        assert product_id_or_url == "free"
        return {"product_id": "free", "title": "молоко", "price_rub": 90.50, "in_stock": True}

    monkeypatch.setenv("MARKETPLACE_SOURCES", "globus,compare")
    monkeypatch.setattr(server, "SOURCES", {"globus": SimpleNamespace(globus_card=card)})
    monkeypatch.setattr(server, "_SEARCH_IMPLS", {"globus": search})
    return rows


def _plan(**checkout):
    return {
        "sources": ["globus"],
        "items": [{"query": q, "quantity": 1, "unit": "package"} for q in ("молоко", "чай")],
        "options": {"checkout": checkout},
    }


@pytest.mark.req("R-DSH-SHOPPING", "R-COMPARE-CHECKOUT.delivery", "R-NO-FABRICATION")
async def test_delivery_selected_sku_drives_display_and_verify_even_after_a_quantity_edit(listings):
    rate = {"source": "globus", "store_key": "A", "fee_rub": 40, "free_from_rub": 120}
    plan = _plan(delivery={"rates": [rate]})
    async with Client(server.mcp) as mcp:
        first = await mcp.call_tool("compare_basket", plan)
        data = first.structured_content
        text = first.content[0].text
        assert json.loads(text) == data
        assert data["split_basket_total_rub"] == 105 and data["items"][0]["best_offer"]["product_id"] == "cheaper"
        assert data["checkout"]["selected"][0]["lines"][0]["product_id"] == "free"
        assert data["checkout"]["total_rub"] == 120
        initial = _select(plan=plan, text=text, quantity=2)
        assert initial["verify"] == {"source": "globus", "product_id_or_url": "free", "expected_price_rub": 90}
        assert initial["skus"] == ["free", "tea"]
        assert initial["checkout"]["total_rub"] == 120
        assert initial["checkout"]["selected"][0]["goods_rub"] == 120
        assert initial["edit"] == {**plan, "items": [{**plan["items"][0], "quantity": 2}, plan["items"][1]]}
        second = await mcp.call_tool("compare_basket", initial["edit"])
        current = _select(plan=plan, text=text, quantity=2, changed=second.content[0].text)
        assert second.structured_content["checkout"]["total_rub"] == 180
        assert current["fresh"]["checkout"]["total_rub"] == 180
        assert current["fresh"]["skus"] == ["cheaper", "tea"]
        assert current["fresh"]["verify"] == {
            "source": "globus",
            "product_id_or_url": "cheaper",
            "expected_price_rub": 75,
        }
        assert current["fresh"]["quantity"] == 2 and current["fresh"]["line_total"] == 150


@pytest.mark.req("R-DSH-SHOPPING", "R-COMPARE-CHECKOUT.basket", "R-COMPARE-CHECKOUT.delivery")
async def test_split_branch_discounts_remain_at_their_declared_scope(listings):
    other = _offer("b-milk", 120, store="B", variant_id="750ml")
    other.promotions = native_promotions(other, card_price_rub=50)
    listings["молоко"] = [_offer("a-milk", 100), other]
    listings["чай"] = [_offer("tea", 100, "чай")]
    rates = [{"source": "globus", "store_key": store, "fee_rub": fee} for store, fee in (("A", 0), ("B", 15))]
    plan = _plan(profile={"loyalty_programs": ["globus_card"]}, delivery={"rates": rates})
    async with Client(server.mcp) as mcp:
        result = await mcp.call_tool("compare_basket", plan)
    checkout = result.structured_content["checkout"]
    assert checkout["delivery"]["recommendation"] == "split" and checkout["total_rub"] == 165
    assert [order["lines"][0]["line"] for order in checkout["selected"]] == [2, 1]
    selected = _select(plan=plan, text=result.content[0].text)
    assert selected["skus"] == ["b-milk", "tea"] and selected["stores"] == ["B", "A"]
    assert selected["verify"]["expected_price_rub"] == 120  # sticker, not discounted line or delivery
    assert selected["checkout"]["net_savings_rub"] == 35
    branch = next(order for order in selected["checkout"]["selected"] if order["store_key"] == "B")
    assert branch["base_goods_rub"] == 120 and branch["goods_rub"] == 50
    assert branch["lines"][0]["variant_id"] == "750ml"
    discount = branch["applications"][0]
    assert discount["applied"] and discount["discount_rub"] == 70 and discount["total_rub"] == 50
    assert "globus_card" not in json.dumps(selected["checkout"])


@pytest.mark.req("R-DSH-SHOPPING", "R-OFFER-FRESHNESS.verification", "R-NO-FABRICATION")
async def test_half_ruble_difference_is_not_an_exact_card_match(listings):
    request = {"source": "globus", "product_id_or_url": "free", "expected_price_rub": 90}
    async with Client(server.mcp) as mcp:
        reply = await mcp.call_tool("compare_verify_offer", request)
    check = reply.structured_content["price_verification"]
    assert check["matches"] is True and check["delta_rub"] == 0.5  # legacy tolerance is a wire contract
    display = _select(verification=reply.content[0].text)
    assert display["matches"] is False and display["delta_rub"] == 0.5
    assert display["observed_price_rub"] == 90.5 and display["expected_price_rub"] == 90


@pytest.mark.req("R-DSH-SHOPPING", "R-COMPARE-CHECKOUT.basket", "R-NO-FABRICATION")
async def test_goods_only_has_its_own_skus_without_an_invented_delivery_total(listings):
    branch = "A:shop.2"  # Valid storefront key, not a product slug.
    offer = _offer("member", 120, store=branch)
    offer.promotions = native_promotions(offer, card_price_rub=50)
    listings["молоко"] = [_offer("shelf", 100, store=branch), offer]
    listings["чай"] = [_offer("tea", 30, "чай", store=branch)]
    plan = _plan(profile={"loyalty_programs": ["globus_card"]})
    async with Client(server.mcp) as mcp:
        answer = await mcp.call_tool("compare_basket", plan)
    checkout = answer.structured_content["checkout"]
    assert checkout["cost_status"] == "goods_only" and checkout["personalized_goods_rub"] == 80
    selected = _select(plan=plan, text=answer.content[0].text)
    assert selected["skus"] == ["member", "tea"] and selected["stores"] == [branch, branch]
    assert selected["checkout"]["total_rub"] is None and selected["checkout"]["personalized_goods_rub"] == 80
    assert selected["checkout"]["selected"][0]["applications"][0]["conditional_price_rub"] == 50
    assert selected["verify"]["expected_price_rub"] == 120
