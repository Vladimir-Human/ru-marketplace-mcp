"""Strict recommendations must still match the requested region and clock at return time.

START_MODULE_CONTRACT
PURPOSE: Reject changed or unreported pack and location evidence, and stale deal receipts after history I/O.
SCOPE: Synthetic catalog and card responses, in-memory history and a deterministic UTC clock.
DEPENDS: compare_connector.deals, freshness, server; Lavka, Lenta, METRO, Pyaterochka and Yandex Eda output models; pytest.
LINKS: R-GROCERY-LOCATION.evidence; R-OFFER-FRESHNESS.verification; R-OFFER-FRESHNESS.policy; R-COMPARE-GROCERY-DEALS.ranking.
       M-COMPARE-FRESHNESS; M-COMPARE-DEAL-FRESHNESS; R-COMPARE-GROCERY-DEALS.roles; R-COMPARE-GROCERY-DEALS.eligibility.
END_MODULE_CONTRACT
START_MODULE_MAP
  _serve_pack / _compare_pack: Run typed listing and card controls through the comparison tool.
  test_*: Prove the quoted pack, deal, location and final age before recommending.
END_MODULE_MAP
"""

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from compare_connector import deals, freshness, server
from compare_connector.deal_adapters import observe_native
from compare_connector.deal_models import DealRequest
from compare_connector.models_output import SourceOutcome
from lavka_connector.models_output import LavkaCardResponse, LavkaSearchItemOut, LavkaSearchResponse
from lenta_connector.models_output import LentaCardResponse, LentaProduct, LentaSearchResponse
from mcp_core.grocery_location import current_location
from metro_connector.models_output import MetroCardResponse, MetroProductOut, MetroSearchResponse
from pyaterochka_connector.models_output import (
    PyaterochkaCardResponse,
    PyaterochkaSearchItemOut,
    PyaterochkaSearchResponse,
)
from yandex_eda_connector.models_output import YandexEdaCardResponse, YandexEdaSearchItemOut, YandexEdaSearchResponse

from .test_deal_policy import NOW, VERIFY, _card, _sale


def _serve_pack(monkeypatch, source, page, answer):
    calls = []

    async def search(**kwargs):
        calls.append("search")
        return page

    async def card(product_id_or_url, **kwargs):
        calls.append(product_id_or_url)
        return answer

    shop = SimpleNamespace(**{f"{source}_search": search, f"{source}_card": card})
    monkeypatch.setenv("MARKETPLACE_SOURCES", source)
    monkeypatch.setenv("MCP_PRICE_HISTORY", "0")
    monkeypatch.delenv("COMPARE_GROCERY_LOCATION", raising=False)
    monkeypatch.setattr(server, "SOURCES", {source: shop})
    monkeypatch.setattr(server, "try_record_observations", lambda _: None)
    return calls


async def _compare_pack(source, calls, verified):
    result = await server.compare_prices(
        "кофе", sources=[source], eur_rub_rate=100, in_stock_only=True, options={"freshness": VERIFY}
    )
    (row,) = result.offers
    assert calls == ["search", row.product_id]
    assert row.freshness.price_verified is row.freshness.stock_verified is verified
    if verified:
        assert result.cheapest == result.cheapest_comparable == row
    else:
        assert result.cheapest is result.cheapest_comparable is None
        assert row.freshness.card_in_stock is None and not row.freshness.identity_verified
    return row


@pytest.mark.req("R-OFFER-FRESHNESS.verification", "R-OFFER-FRESHNESS.policy")
@pytest.mark.parametrize("weight", [300, None, 500])
async def test_pyaterochka_same_plu_and_price_do_not_prove_the_pack(monkeypatch, weight):
    fields = {"product_id": "12345", "price_rub": 650, "is_available": True}
    item = PyaterochkaSearchItemOut(title="Кофе 500 г", weight_g=500, **fields)
    card = PyaterochkaCardResponse(title=f"Кофе {weight} г" if weight else "Кофе", weight_g=weight, **fields)
    calls = _serve_pack(monkeypatch, "pyaterochka", PyaterochkaSearchResponse(items=[item], count=1), card)
    row = await _compare_pack("pyaterochka", calls, weight == 500)
    assert (row.title, row.price_rub, row.package_quantity, row.in_stock) == ("Кофе 500 г", 650, 0.5, True)
    assert (
        row.freshness.verification_status
        == {300: "verification_mismatch", None: "verification_failed", 500: "card_verified"}[weight]
    )


def _express_pack(monkeypatch, source, title, text, amount):
    common = {"product_id": "12345", "price_rub": 80, "old_price_rub": 100, "is_available": True}
    listed = {"title": "Кофе 250 г", "weight_text": "250 г", "pack_amount": 250, "pack_unit": "g"}
    checked = {"title": title, "weight_text": text, "pack_amount": amount, "pack_unit": "g" if amount else None}
    if source == "yandex_eda":
        common.update(place_slug="store_1", in_stock=2)
        item = YandexEdaSearchItemOut(card_handle="store_1/12345", **common, **listed)
        page = YandexEdaSearchResponse(items=[item], count=1)
        answer = YandexEdaCardResponse(**common, **checked)
    else:
        page = LavkaSearchResponse(items=[LavkaSearchItemOut(**common, **listed)], count=1)
        answer = LavkaCardResponse(**common, **checked)
    return _serve_pack(monkeypatch, source, page, answer)


@pytest.mark.req("R-OFFER-FRESHNESS.verification", "R-NO-FABRICATION")
@pytest.mark.parametrize("source", ["yandex_eda", "lavka"])
@pytest.mark.parametrize(
    ("title", "text", "amount", "verified"),
    [
        ("Кофе 250 г", None, 500, False),
        ("Кофе 250 г", "500 г", 250, False),
        ("Кофе 250 г", "125–250 г", 250, False),
        ("Кофе 250 г", "2 × 125 г", 250, False),
        ("Кофе", None, 250, True),
        ("Кофе", "0,25 кг", None, True),
    ],
)
async def test_express_card_must_corroborate_the_pack_across_fields(monkeypatch, source, title, text, amount, verified):
    calls = _express_pack(monkeypatch, source, title, text, amount)
    row = await _compare_pack(source, calls, verified)
    assert (row.title, row.price_rub, row.package_quantity) == ("Кофе 250 г", 80, 0.25)


@pytest.mark.req(
    "R-COMPARE-GROCERY-DEALS.roles", "R-COMPARE-GROCERY-DEALS.eligibility", "R-OFFER-FRESHNESS.verification"
)
@pytest.mark.parametrize(
    ("title", "text", "amount", "verified"), [("Кофе 250 г", "500 г", 500, False), ("Кофе", None, 250, True)]
)
async def test_eda_deal_requires_the_same_native_pack(monkeypatch, title, text, amount, verified):
    calls = _express_pack(monkeypatch, "yandex_eda", title, text, amount)
    result = await deals.search_deals(DealRequest(query="кофе", sources=["yandex_eda"], freshness=VERIFY))
    assert calls == ["search", "store_1/12345"]
    (row,) = result.promotions + result.alternatives
    assert (row.title, row.regular_price_rub, row.old_price_rub, row.package_quantity) == ("Кофе 250 г", 80, 100, 0.25)
    assert row.promotion_verified is row.freshness.price_verified is row.freshness.stock_verified is verified
    assert (row.eligibility == "eligible") is verified
    assert bool(result.promotions) is verified
    if not verified:
        assert "promotion_unverified" in row.reasons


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


@pytest.mark.req("R-OFFER-FRESHNESS.policy", "R-OFFER-FRESHNESS.verification")
@pytest.mark.parametrize("verify", [False, True])
@pytest.mark.parametrize("delay", [20, 21])
async def test_price_publication_clock_after_history(monkeypatch, verify, delay):
    class Clock(datetime):
        instant = NOW

        @classmethod
        def now(cls, tz):
            return cls.instant

    offer = _sale(age=0)
    calls = []

    async def search(name, query, limit):
        calls.append("search")
        return SourceOutcome(source=name, status="ok", offers_returned=1, observed_at=NOW.isoformat()), [offer]

    async def card(name, target):
        calls.append("card")
        return _card(offer)

    def history(rows):
        calls.append("history")
        assert [row.product_id for row in rows] == [offer.product_id]
        Clock.instant += timedelta(seconds=delay)

    monkeypatch.setenv("MARKETPLACE_SOURCES", "globus")
    monkeypatch.setattr(freshness, "datetime", Clock)
    monkeypatch.setattr(server, "_run_source", search)
    monkeypatch.setattr(server, "_call_card_tool", card)
    monkeypatch.setattr(server, "try_record_observations", history)
    policy = {"max_age_s": 20, "require_fresh": True, "verify_before_recommendation": verify}
    result = await server.compare_prices(
        "Coffee", sources=["globus"], eur_rub_rate=100, in_stock_only=True, options={"freshness": policy}
    )
    assert calls == (["search", "card", "history"] if verify else ["search", "history"])
    (row,) = result.offers
    assert row.price_rub == 80 and row.freshness.fetched_at == NOW
    assert row.freshness.status == ("fresh" if delay == 20 else "stale")
    assert row.freshness.price_verified is (verify and delay == 20)
    assert row.freshness.stock_verified is (verify and delay == 20)
    assert result.cheapest == result.cheapest_comparable == (row if delay == 20 else None)


@pytest.mark.req("R-OFFER-FRESHNESS.policy", "R-COMPARE-GROCERY-DEALS.ranking")
@pytest.mark.parametrize("delay", [20, 21])
async def test_advisory_deal_publication_clock_after_history(monkeypatch, delay):
    class Clock(datetime):
        instant = NOW

        @classmethod
        def now(cls, tz):
            return cls.instant

    offer = _sale(age=0)

    async def search(name, query, limit):
        observe_native(offer, SimpleNamespace(price_rub=80, old_price_rub=100))
        return SourceOutcome(source=name, status="ok", offers_returned=1, observed_at=NOW.isoformat()), [offer]

    async def history(inputs, **kwargs):
        Clock.instant += timedelta(seconds=delay)
        return {}

    monkeypatch.setenv("MARKETPLACE_SOURCES", "globus")
    monkeypatch.setattr(deals, "datetime", Clock)
    monkeypatch.setattr(freshness, "datetime", Clock)
    monkeypatch.setattr(deals, "deal_history", history)
    request = DealRequest(query="Coffee", sources=["globus"], freshness={"max_age_s": 20})
    result = await deals.search_deals(request, run_source=search)
    assert Clock.instant == NOW + timedelta(seconds=delay)
    (row,) = result.promotions + result.alternatives
    assert row.fresh is (delay == 20)
    assert row.freshness.status == ("fresh" if delay == 20 else "stale")
    assert (row.eligibility == "eligible") is (delay == 20)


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
