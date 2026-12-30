"""Grocery basket replay: what a shopper could buy at one storefront, before delivery.

START_MODULE_CONTRACT
PURPOSE: Catch a cheap split being sold as a single checkout when a source serves several branches.
SCOPE: Pinned, scrubbed grocery search responses through native parsing, adapters and the MCP client.
DEPENDS: pytest; fastmcp.Client; compare_connector.server; yandex_eda_connector.server; mcp_core.cache.
LINKS: M-COMPARE-BASKET; R-COMPARE-BASKET.store; R-OFFLINE; R-FIXTURES.
END_MODULE_CONTRACT
START_MODULE_MAP
  test_one_checkout_needs_one_store: Distinguish shop coverage from source and split coverage.
  test_storefront_* / test_unknown_*: Keep storefront identity and unknown-store caveats in exports.
  test_last_oversized_line_*: Keep warnings and totals even when one whole offer exceeds the limit.
END_MODULE_MAP
"""

import json
from pathlib import Path
from typing import Any

import pytest
from compare_connector import server
from fastmcp import Client
from mcp_core.cache import TTLCache
from yandex_eda_connector import server as eda

PACKAGES = Path(__file__).resolve().parents[3]
EDA = PACKAGES / "yandex-eda-connector" / "tests" / "fixtures"


@pytest.mark.req("R-COMPARE-BASKET", "R-COMPARE-BASKET.store", "R-COMPARE-BASKET.math", "R-NO-FABRICATION")
@pytest.mark.parametrize(
    ("limit", "sort_by", "single", "split", "savings"),
    [
        pytest.param(1, "price", None, 225, None, id="no-common-store"),
        pytest.param(4, "price", 255, 200, 55, id="same-chain-different-stores"),
        pytest.param(4, "unit_price", 255, 200, 55, id="same-pack-sizes"),
        pytest.param(6, "unit_price", 215, 170, None, id="different-pack-sizes"),
    ],
)
async def test_one_checkout_needs_one_store(monkeypatch, limit, sort_by, single, split, savings):
    # Only replace HTTP. Vary the returned prefix of the same two captured searches, not the prices.
    files = {"молоко": "search_milk.json", "яблоки": "search_apples.json"}
    seen = []

    async def replay(url: str, label: str, body: dict[str, Any]) -> Any:
        assert url == eda.FTS_SEARCH_URL and body["selector"] == "shop"
        seen.append(body["text"])
        return json.loads((EDA / files[body["text"]]).read_text(encoding="utf-8"))

    monkeypatch.setattr(eda, "_post_json", replay)
    monkeypatch.setattr(eda, "_cache", TTLCache(ttl_s=60, max_entries=4))
    monkeypatch.setitem(server.SOURCES, "yandex_eda", eda)
    monkeypatch.delenv("MARKETPLACE_SOURCES", raising=False)
    async with Client(server.mcp) as client:
        reply = await client.call_tool(
            "compare_basket",
            {"items": list(files), "sources": ["yandex_eda"], "per_source_limit": limit, "sort_by": sort_by},
        )
    data = reply.structured_content
    assert sorted(seen) == sorted(files)
    assert data["complete"] and data["split_complete"]
    assert data["best_single_store_total_rub"] == single
    assert data["split_basket_total_rub"] == split
    assert data["split_savings_rub"] == savings
    assert data["best_single_store"] == ("yandex_eda" if single is not None else None)
    full = [row for row in data["single_store_totals"] if row["complete_coverage"]]
    if single is None:
        assert not full
        assert all(row["missing_items"] for row in data["single_store_totals"])
    else:
        assert [row["store_key"] for row in full] == ["perekryostok_dn3hm"]
        assert full[0]["item_prices_rub"] == {"молоко": 125, "яблоки": 130 if limit == 4 else 90}
    if limit == 4:
        # The two 100 RUB winners share a chain name, not a checkout. The one 255 RUB order uses neither.
        milk, apples = (item["best_offer"] for item in data["items"])
        assert (milk["store_key"], apples["store_key"]) == ("pyaterochka_qygwe", "pyaterochka_pocwr")
        assert milk["source"] == apples["source"] == "yandex_eda"
        for offer in (milk, apples):
            assert offer["product_id"].startswith(offer["store_key"] + "/")
        assert (milk["package_quantity"], apples["package_quantity"]) == (0.93, 1)
        assert (milk["unit_price_rub"], apples["unit_price_rub"]) == (107.53, 100)
    if limit == 6:
        assert any(note.startswith("unit_price_pack_mismatch:") for note in data["warnings"])


@pytest.mark.req("R-COMPARE-BASKET.store", "R-COMPARE-EXPORT.basket-formats")
def test_storefront_stays_visible_outside_json():
    from compare_connector.export import format_basket_csv, format_basket_markdown, format_basket_table

    # A compact export must not turn the two split stores back into one label.
    payload = {
        "best_single_store": "yandex_eda",
        "items": [{"best_offer": {"source": "yandex_eda", "store_key": key}} for key in ("branch_a", "branch_b")],
        "single_store_totals": [{"source": "yandex_eda", "store_key": "branch_c", "complete_coverage": True}],
    }
    for formatter in (format_basket_markdown, format_basket_table, format_basket_csv):
        rendered = formatter(payload)
        assert "branch_a" in rendered and "branch_b" in rendered
        if formatter is not format_basket_csv:
            assert "branch_c" in rendered


@pytest.mark.req("R-COMPARE-BASKET.store", "R-NO-FABRICATION")
def test_unknown_point_is_not_a_shared_store_or_a_reason_to_drop_other_sources():
    from compare_connector.basket import aggregate_basket
    from compare_connector.decide import ResponseOptions, build_response
    from compare_connector.models_output import MarketOffer, SourceOutcome

    # Only an id without a place is available. Equal seller names are not evidence of a single checkout.
    sources = ["yandex_eda", "dns"]
    items = ["Кофе", "Чай"]
    replies = []
    for title in items:
        results = []
        for source, price in zip(sources, (100, 125), strict=True):
            offer = MarketOffer(source=source, title=title, product_id="123", seller="Store", price_rub=price)
            results.append((SourceOutcome(source=source, status="ok"), [offer]))
        replies.append(build_response(title, results, ResponseOptions(active=sources, missing=[])))

    basket = aggregate_basket(items, replies, sources_queried=sources)
    assert basket.best_single_store == "dns"
    assert basket.best_single_store_total_rub == 250
    assert basket.split_basket_total_rub == 200
    assert basket.split_savings_rub == 50
    assert not any(row.complete_coverage for row in basket.single_store_totals if row.source == "yandex_eda")
    assert any(note.startswith("store_unknown:") for note in basket.warnings)


@pytest.mark.req("R-COMPARE-BASKET.store", "R-INTERFACE-GUARDS.output-size")
def test_last_oversized_line_does_not_erase_checkout_limitations():
    from compare_connector.basket import BasketItemSummary, BasketOfferRef, BasketResponse, fit_basket_response
    from compare_connector.decide import ANSWER_CHAR_LIMIT

    offer = BasketOfferRef(source="yandex_eda", store_key="branch", title="x" * ANSWER_CHAR_LIMIT, price_rub=125)
    data = BasketResponse(
        items=[BasketItemSummary(query="молоко", best_offer=offer), BasketItemSummary(query="яблоки")],
        warnings=["estimated_weight: estimates only", "stock_conflict: limited supply"],
        split_basket_total_rub=125,
        split_missing_items=["яблоки"],
    )
    answer = fit_basket_response(data)
    assert len(json.dumps(answer.model_dump(mode="json"), ensure_ascii=False)) <= ANSWER_CHAR_LIMIT
    assert answer.split_basket_total_rub == 125 and not answer.split_complete
    assert set(data.warnings) <= set(answer.warnings)
    assert any(w.startswith("info:basket_trimmed:") for w in answer.warnings)
