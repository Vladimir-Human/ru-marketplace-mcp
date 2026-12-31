"""A fixed-selector price estimate is not proof of a physical checkout.

START_MODULE_CONTRACT
PURPOSE: Keep quantity plans compatible with legacy source-only grocery results without inferring a store.
SCOPE: Offline basket comparisons with only the search adapter replaced.
DEPENDS: compare_connector.server, basket_lines, models_output; pytest.
LINKS: M-COMPARE-BASKET; R-COMPARE-BASKET.lines; R-COMPARE-BASKET.store; R-GROCERY-LOCATION.evidence.
END_MODULE_CONTRACT
"""

import pytest
from compare_connector import server
from compare_connector.basket_lines import BasketLine
from compare_connector.models_output import MarketOffer


@pytest.mark.req(
    "R-COMPARE-BASKET.lines", "R-COMPARE-BASKET.store", "R-GROCERY-LOCATION.evidence", "R-COMPARE-CHECKOUT.delivery"
)
@pytest.mark.parametrize(("source", "branch"), [("metro", "10"), ("magnit", "992301")])
async def test_source_estimate_is_not_a_shared_checkout(monkeypatch, source, branch):
    async def search(query, limit):
        return [MarketOffer(source=source, product_id=query, title=query, price_rub=50, in_stock=True)]

    monkeypatch.delenv("MARKETPLACE_SOURCES", raising=False)
    monkeypatch.delenv("COMPARE_GROCERY_LOCATION", raising=False)
    monkeypatch.setattr(server, "_SEARCH_IMPLS", {source: search})
    monkeypatch.setattr(server, "SOURCES", {source: object()})
    lines = [BasketLine(query=q, quantity=n, unit="package") for q, n in (("чай", 2), ("кофе", 1))]
    rate = {"source": source, "store_key": branch, "fee_rub": 30}
    options = {"checkout": {"delivery": {"rates": [rate]}}}
    basket = await server.compare_basket(lines, sources=[source], options=options, eur_rub_rate=100)

    assert basket.split_basket_total_rub == 150
    assert basket.locations[source].store_keys == [] and basket.locations[source].delivery_available is None
    assert any(note.startswith("store_unconfirmed:") for note in basket.warnings)
    assert not basket.checkout.selected and "unknown_store" in basket.checkout.gaps
    assert basket.checkout.total_rub is None and basket.checkout.delivery.recommendation is None
    assert basket.best_single_store_total_rub == 150
    (estimate,) = basket.single_store_totals
    assert estimate.store_key == "" and estimate.item_prices_rub == {"чай": 100, "кофе": 50}
    assert all(not offer.store_key for offer in estimate.item_offers.values())
