"""Strict recommendations must still match the requested region and clock at return time.

START_MODULE_CONTRACT
PURPOSE: Reject changed or unreported pack and location evidence, and stale deal receipts after history I/O.
SCOPE: Synthetic catalog and card responses, in-memory history and a deterministic UTC clock.
DEPENDS: compare_connector.deals, freshness, server; lenta_connector.models_output; metro_connector.models_output; pytest.
LINKS: R-GROCERY-LOCATION.evidence; R-OFFER-FRESHNESS.verification; R-OFFER-FRESHNESS.policy; R-COMPARE-GROCERY-DEALS.ranking.
END_MODULE_CONTRACT
"""

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from compare_connector import deals, freshness, server
from compare_connector.deal_adapters import observe_native
from compare_connector.deal_models import DealRequest
from compare_connector.models_output import SourceOutcome
from lenta_connector.models_output import LentaCardResponse, LentaProduct, LentaSearchResponse
from mcp_core.grocery_location import current_location
from metro_connector.models_output import MetroCardResponse, MetroProductOut, MetroSearchResponse

from .test_deal_policy import NOW, VERIFY, _card, _sale


@pytest.mark.req("R-OFFER-FRESHNESS.verification")
@pytest.mark.parametrize(
    ("card_title", "card_weight", "status"),
    [
        pytest.param("Кофе 125 г", 125, "verification_mismatch", id="smaller-pack"),
        pytest.param("Кофе", 125, "verification_mismatch", id="native-size-only"),
        pytest.param("Кофе 4 × 62,5 г", None, "verification_mismatch", id="equal-weight-different-count"),
        pytest.param("Кофе 1 × 250 г", None, "verification_mismatch", id="explicit-single-pack"),
        pytest.param("Кофе 250 г", 250, "verification_failed", id="equal-weight-unknown-composition"),
        pytest.param("Кофе 2 × 125 г", 125, "verification_failed", id="title-conflicts-with-native-weight"),
        pytest.param("Кофе", None, "verification_failed", id="size-not-reported"),
        pytest.param("Кофе 125 г / 250 г", 250, "verification_failed", id="ambiguous-title"),
        pytest.param("Кофе 125 г × 2", None, "card_verified", id="equivalent-multipack"),
        pytest.param("Кофе 2 уп. по 0,125 кг", None, "card_verified", id="equivalent-unit-and-syntax"),
    ],
)
async def test_metro_card_must_corroborate_the_normalized_search_pack(monkeypatch, card_title, card_weight, status):
    calls = []
    native = {
        "product_id": "1234",
        "quoted_store_id": 12,
        "price_rub": 80,
        "price_unit": "per_item",
        "in_stock": True,
        "stock_qty": 10,
    }

    async def search(**kwargs):
        row = MetroProductOut(title="Кофе 2×125 г", **native)
        assert row.weight_g is None
        return MetroSearchResponse(store_id=12, returned=1, items=[row])

    async def card(item_id_or_url, **kwargs):
        calls.append(item_id_or_url)
        return MetroCardResponse(title=card_title, weight_g=card_weight, store_id=12, **native)

    monkeypatch.setenv("MARKETPLACE_SOURCES", "metro")
    monkeypatch.setattr(server, "SOURCES", {"metro": SimpleNamespace(metro_search=search, metro_card=card)})
    monkeypatch.setattr(server, "try_record_observations", lambda _: None)
    policy = freshness.FreshnessPolicy(require_fresh=True, verify_before_recommendation=True)
    result = await server.compare_prices(
        "кофе",
        sources=["metro"],
        options={"freshness": policy.model_dump()},
        in_stock_only=True,
        eur_rub_rate=100,
    )

    (row,) = result.offers
    assert calls == ["1234"]
    assert row.title == "Кофе 2×125 г" and row.store_key == "12" and row.in_stock is True
    assert (row.price_rub, row.package_quantity, row.unit_price_unit, row.unit_price_rub) == (80, 0.25, "kg", 320)
    assert row.freshness.verification_status == status
    verified = status == "card_verified"
    assert row.freshness.price_verified is row.freshness.stock_verified is verified
    assert freshness.recommendable(row, policy, require_stock=True) is verified
    if verified:
        assert result.cheapest == result.cheapest_comparable == row
    else:
        assert row.freshness.card_in_stock is None and not row.freshness.identity_verified
        assert result.cheapest is result.cheapest_comparable is None


@pytest.mark.req("R-GROCERY-LOCATION.evidence", "R-OFFER-FRESHNESS.verification")
@pytest.mark.parametrize(("region", "status"), [("R2", "verification_mismatch"), ("", "verification_failed")])
async def test_lenta_region_must_still_match_when_rechecking_without_branch(monkeypatch, region, status):
    fields = {"product_id": "1234", "title": "Молоко 1 л", "price_rub": 80.0, "in_stock": True}
    calls = []

    async def search(**kwargs):
        return LentaSearchResponse(region="R1", items=[LentaProduct(**fields)], returned=1)

    async def card(product_id_or_url, **kwargs):
        calls.append((current_location().region, product_id_or_url))
        return LentaCardResponse(region=card_region, **fields)

    monkeypatch.setenv("MARKETPLACE_SOURCES", "lenta")
    monkeypatch.setattr(server, "SOURCES", {"lenta": SimpleNamespace(lenta_search=search, lenta_card=card)})
    monkeypatch.setattr(server, "try_record_observations", lambda _: None)
    options = {"location": {"region": "r1"}, "freshness": VERIFY}
    card_region = "R1"
    same = await server.compare_prices("молоко", sources=["lenta"], options=options, eur_rub_rate=100)
    assert same.cheapest_comparable.freshness.price_verified
    card_region = region
    changed = await server.compare_prices("молоко", sources=["lenta"], options=options, eur_rub_rate=100)
    assert calls == [("r1", "1234"), ("r1", "1234")]
    (row,) = changed.offers
    assert not row.store_key and row.price_rub == 80 and changed.source_outcomes[0].region == "R1"
    assert row.freshness.verification_status == status
    assert not row.freshness.price_verified and not row.freshness.stock_verified
    assert changed.cheapest is changed.cheapest_comparable is None


@pytest.mark.req("R-OFFER-FRESHNESS.policy", "R-OFFER-FRESHNESS.verification", "R-COMPARE-GROCERY-DEALS.ranking")
@pytest.mark.parametrize("verify", [False, True])
async def test_deal_receipt_ages_during_history_read(monkeypatch, verify):
    class Clock(datetime):
        instant = NOW

        @classmethod
        def now(cls, tz):
            return cls.instant

    offer = _sale(age=0)
    calls = []

    async def search(name, query, limit):
        observe_native(offer, SimpleNamespace(price_rub=80, old_price_rub=100))
        return SourceOutcome(source=name, status="ok", offers_returned=1, observed_at=NOW.isoformat()), [offer]

    async def card(name, target):
        calls.append("card")
        return _card(offer)

    async def history(inputs, **kwargs):
        calls.append("history")
        Clock.instant += timedelta(seconds=11)
        return {}

    monkeypatch.setenv("MARKETPLACE_SOURCES", "globus")
    monkeypatch.setattr(deals, "datetime", Clock)
    monkeypatch.setattr(freshness, "datetime", Clock)
    monkeypatch.setattr(deals, "deal_history", history)
    monkeypatch.setattr(server, "_call_card_tool", card)
    policy = {"max_age_s": 10, "require_fresh": True, "verify_before_recommendation": verify}
    request = DealRequest(query="Coffee", sources=["globus"], freshness=policy)
    result = await deals.search_deals(request, run_source=search, verify_offer=server.compare_verify_offer)
    assert calls == (["card", "history"] if verify else ["history"])
    assert not result.promotions
    (row,) = result.alternatives
    assert row.fresh is False and row.eligibility != "eligible" and not row.promotion_verified
    assert row.freshness.status == "stale" and row.freshness.fetched_at == NOW
    assert not row.freshness.price_verified and not row.freshness.stock_verified
    assert ("promotion_unverified" if verify else "freshness_required") in row.reasons
    if verify:
        assert row.search_freshness.status == "stale" and row.search_freshness.fetched_at == NOW
