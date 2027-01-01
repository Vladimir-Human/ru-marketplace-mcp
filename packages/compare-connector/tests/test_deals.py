"""Public-price evidence, filters, and isolated, non-exhaustive grocery searches.

START_MODULE_CONTRACT
PURPOSE: Check deal discovery against pure domain facts and explicit source interruptions.
SCOPE: Offline; no seller payloads, clocks, configured buyer profiles, or history files.
DEPENDS: compare_connector.deals, deal_models, models_output, server; mcp_core.price_history; metro_connector.parser, models_output; pytest.
LINKS: M-COMPARE-DEALS; R-COMPARE-GROCERY-DEALS; R-NO-FABRICATION; R-OFFLINE.
END_MODULE_CONTRACT
START_MODULE_MAP
  test_request_*: Reject invalid filters before dispatch.
  test_history_* / test_peer_*: Do not mistake crossed prices or near matches for evidence.
  test_conditions_* / test_filters_*: Separate advertised, usable, conditional and unknown quotes.
  test_search_*: Exercise source boundaries, interruption, pagination and diagnostic honesty.
END_MODULE_MAP
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from compare_connector.decide import ANSWER_CHAR_LIMIT
from compare_connector.identity import ProductIdentity
from compare_connector.models_output import MarketOffer, SaleTerms, SourceOutcome
from mcp_core.price_history import PriceObservation, analyze_price_history
from pydantic import ValidationError

NOW = datetime(2026, 12, 21, 12, tzinfo=UTC)
OBSERVED = "2026-12-21T11:59:00Z"


def _offer(pid="A", price=80, **overrides):
    return MarketOffer(
        product_id=pid,
        price_rub=price,
        **({"title": "Кофе зерновой Alfa 250 г", "source": "globus", "store_key": "S1", "in_stock": True} | overrides),
    )


def _candidate(offer, *terms, fresh=True, region="R1", history=None):
    from compare_connector.deal_models import DealCandidate, DealTerms

    return DealCandidate(
        offer,
        observed_at=OBSERVED,
        region=region,
        fresh=fresh,
        history=history,
        terms=tuple(DealTerms(**term) for term in terms),
    )


def _discount(offer, old=100, **kwargs):
    return _candidate(offer, {"promotion_type": "direct_discount", "old_price_rub": old}, **kwargs)


def _rank(*rows, **filters):
    from compare_connector.deal_models import DealRequest
    from compare_connector.deals import rank_deals

    return rank_deals(DealRequest(**filters), rows, now=NOW)


def _history(offer, *prices, old=100, last=1):
    prior = [
        PriceObservation(
            source=offer.source,
            product_id=offer.product_id,
            variant_id=offer.variant_id,
            price_rub=p,
            observed_at=(NOW - timedelta(days=i)).isoformat(),
        )
        for i, p in enumerate(prices, start=last)
    ]
    return analyze_price_history(prior, offer.price_rub, old, as_of=NOW)


@pytest.mark.req("R-COMPARE-GROCERY-DEALS", "R-COMPARE-GROCERY-DEALS.request", "R-INPUT-TRUST")
@pytest.mark.parametrize(
    "bad",
    [
        {"query": " "},
        {"query": "A" * 201},
        {"query": "milk\n"},
        {"category": ".."},
        {"category": "сыр,мясо,рыба,молоко"},
        {"brand": "A\u202eB"},
        {"sources": "globus"},
        {"sources": []},
        {"sources": ["globus", ""]},
        {"sources": ["@hardware"]},
        {"sources": ["dns"]},
        {"sources": ["@grocery", "not-a-store"]},
        {"limit": 0},
        {"limit": True},
        {"limit": 51},
        {"cursor": "-1"},
        {"cursor": "1.5"},
        {"cursor": "٠١"},
        {"cursor": "1" * 2000},
        {"max_price_rub": True},
        {"max_price_rub": 0},
        {"max_price_rub": "30"},
        {"max_unit_price_rub": float("nan")},
        {"max_unit_price_rub": float("inf")},
        {"min_discount_pct": -1},
        {"min_discount_pct": 101},
        {"in_stock_only": 1},
        {"include_conditional": "yes"},
        {"new_since_days": 0},
        {"sort_by": "random"},
        {"loyalty_profile": {"first_order_eligible": 1}},
        {"loyalty_profile": {"coupon_code": "not-an-input"}},
        {"url": "not-an-input"},
    ],
)
def test_request_rejects_malformed_or_out_of_scope_filters(bad):
    from compare_connector.deal_models import DealRequest

    with pytest.raises(ValidationError):
        DealRequest.model_validate(bad)


@pytest.mark.req("R-COMPARE-GROCERY-DEALS.history", "R-PRICE-HISTORY.analysis", "R-NO-FABRICATION")
def test_history_beats_a_larger_ad_without_certifying_it():
    steady, spike, drop = _offer("steady", 90), _offer("spike", 90), _offer("drop", 75)
    data = _rank(
        _discount(steady, old=150, history=_history(steady, 85, 85, 85, old=150)),
        _discount(spike, old=180, history=_history(spike, 95, 89, 90, old=180)),
        _discount(drop, history=_history(drop, 95, 100, 105)),
        sort_by="verified_discount",
    )
    first, *others = data.promotions
    assert first.product_id == "drop"
    assert first.history_status == "verified" and first.history_count == 3
    assert first.historically_verified_discount_pct == 25
    assert first.historically_verified_savings_rub == 25 and not first.savings_unknown
    assert {p.advertised_discount_pct for p in others} == {40, 50}
    assert all(p.history_status == "not_confirmed" and p.savings_unknown for p in others)
    assert all(p.historically_verified_discount_pct is None for p in others)


@pytest.mark.req("R-COMPARE-GROCERY-DEALS.history", "R-NO-FABRICATION")
def test_history_insufficient_future_unscoped_and_wrong_price_never_confirm():
    offer = _offer()
    good = _history(offer, 100, 100, 100)
    for row in [
        _discount(offer),
        _discount(offer, history=_history(offer, 100, 100)),
        _discount(offer, history=_history(offer, 100, 100, 100, last=0)),
        _discount(_offer(price=81), history=good),
        _discount(_offer(store_key=""), history=good),
        _discount(offer, history=good, fresh=False),
        _discount(offer, history=good, fresh=None),
    ]:
        result = _rank(row)
        (item,) = [*result.promotions, *result.alternatives]
        assert item.history_status == "unknown"
        assert item.savings_unknown and item.historically_verified_savings_rub is None
    # A real fall without a marketing label is still discoverable. It does not invent a campaign.
    (item,) = _rank(_candidate(offer, history=good)).promotions
    assert item.historically_verified_discount_pct == 20 and item.advertised_discount_pct is None
    assert item.promotion_type == "unknown" and item.promotion_price_rub is None


@pytest.mark.req("R-COMPARE-GROCERY-DEALS.ranking", "R-COMPARE-VARIANT-IDENTITY", "R-NO-FABRICATION")
def test_peer_advantage_uses_next_cheapest_exact_in_stock_pack_not_shared_words():
    gtin = ProductIdentity(gtin="4006381333931", variant_attributes={"roast": "medium"})
    target = _discount(_offer(identity=gtin, variant_id="M"))

    def peer(price=100, region="R1", fresh=True, **fields):
        options = {"source": "auchan", "store_key": "S2", "identity": gtin, "variant_id": "M"} | fields
        return _candidate(_offer("B", price, **options), region=region, fresh=fresh)

    data = _rank(target, peer(150, source="metro"), peer(), max_price_rub=80)
    (winner,) = data.promotions
    assert winner.cross_store_price_advantage_rub == 20
    assert winner.comparison_source == "auchan" and winner.comparison_store_key == "S2"
    assert not winner.savings_unknown and winner.historically_verified_discount_pct is None
    for mismatch in [
        peer(title="Кофе зерновой Alfa 500 г"),
        peer(title="Кофе молотый Alfa 250 г"),
        peer(title="Кофе зерновой Alfa 200–250 г"),
        peer(variant_id="X"),
        peer(identity=ProductIdentity()),
        peer(identity=ProductIdentity(gtin="4006381333931", variant_attributes={"roast": "dark"})),
        peer(region="R2"),
        peer(region=""),
        peer(in_stock=None),
        peer(in_stock=False),
        peer(store_key=""),
        peer(fresh=False),
        peer(price_kind="card"),
        peer(currency="cny"),
        peer(source="globus", store_key="S1"),
    ]:
        row = _rank(target, mismatch).promotions[0]
        assert row.cross_store_price_advantage_rub is None and row.savings_unknown


@pytest.mark.req("R-COMPARE-GROCERY-DEALS.roles", "R-COMPARE-CONDITIONAL-PRICE", "R-NO-FABRICATION")
def test_filters_do_not_turn_an_unknown_role_or_lower_native_amount_into_a_deal():
    rows = [
        _offer("shelf"),
        _offer("unclassified", None, price_native=65, price_kind="opaque"),
        _offer("card", 1, price_native=1, price_kind="card"),
        _offer("fx", 10, currency="cny"),
        _offer("missing", None),
        _offer("invalid", float("nan")),
    ]
    ordinary = _rank(*rows)
    assert ordinary.promotions == []
    assert [r.product_id for r in ordinary.alternatives] == ["shelf"]
    assert "no_promotion_evidence" in ordinary.alternatives[0].reasons
    by_id = {r.product_id: r for r in _rank(*rows, include_conditional=True).alternatives}
    assert set(by_id) == {"shelf", "card", "unclassified"}
    assert by_id["unclassified"].unknown_price_rub == 65 and by_id["unclassified"].conditional_price_rub is None
    assert by_id["card"].conditional_price_rub == 1 and by_id["card"].regular_price_rub is None
    assert all(r.savings_unknown and r.historically_verified_discount_pct is None for r in by_id.values())
    assert _rank(*rows, min_discount_pct=1, include_conditional=True).total_matches == 0


@pytest.mark.req("R-COMPARE-GROCERY-DEALS.eligibility", "R-NO-FABRICATION")
@pytest.mark.parametrize(
    ("kind", "extra", "profile", "expected"),
    [
        ("loyalty_price", {"loyalty_program": "globus"}, {}, "unknown"),
        ("loyalty_price", {"loyalty_program": "globus"}, {"loyalty_programs": ["globus_card"]}, "eligible"),
        ("subscription", {"subscription": "yandex_plus"}, {"subscriptions": ["yandex_plus"]}, "eligible"),
        ("first_order", {}, {"first_order_eligible": {"globus": True}}, "eligible"),
        ("first_order", {}, {"existing_customer": {"globus": True}}, "not_eligible"),
        ("first_order", {}, {"first_order_eligible": {"globus": False}}, "not_eligible"),
        ("coupon", {"requires_coupon": True}, {}, "unknown"),
        ("bundle", {}, {}, "unknown"),
        ("mix_and_match", {}, {}, "unknown"),
        ("basket_threshold", {"min_basket_rub": 500}, {}, "unknown"),
        ("multi_buy", {"min_quantity": 3, "quantity_unit": "pcs"}, {}, "unknown"),
        ("multi_buy", {"min_quantity": 3, "quantity_unit": "pcs", "max_quantity": 2}, {}, "not_eligible"),
        ("unknown", {"conditions": "Дополнительные условия"}, {}, "unknown"),
    ],
)
def test_conditions_have_to_be_met_not_assumed_or_stacked(kind, extra, profile, expected):
    offer = _offer()
    term = {"promotion_type": kind, "conditional_price_rub": 50, **extra}
    candidate = _candidate(offer, term, history=_history(offer, 80, 80, 80, old=None))
    assert _rank(candidate).promotions == []
    result = _rank(candidate, include_conditional=True, loyalty_profile=profile)
    (row,) = result.alternatives
    assert result.promotions == []
    assert row.price_role == "conditional" and row.promotion_type == kind and row.eligibility == expected
    assert row.conditional_price_rub == 50 and row.regular_price_rub == 80 and row.promotion_price_rub is None
    assert row.conditional_unit_price_rub == 200 and row.regular_unit_price_rub == 320
    assert row.stackable is None and row.historically_verified_savings_rub is None and row.savings_unknown
    assert "loyalty_profile" not in result.filters


@pytest.mark.req("R-COMPARE-GROCERY-DEALS.eligibility")
def test_conditions_end_dates_and_location_evidence_override_discount_labels():
    terms = {"promotion_type": "direct_discount", "old_price_rub": 100}
    for mismatch in [
        {"ends_at": "2026-12-20T23:30:00Z"},
        {"starts_at": "2026-12-22T00:00:00+01:00"},
        {"required_region": "R2"},
        {"required_store_key": "S2"},
    ]:
        result = _rank(_candidate(_offer(), terms | mismatch))
        assert result.promotions == [] and result.alternatives[0].eligibility == "not_eligible"
    current = _candidate(_offer("new"), terms | {"starts_at": "2026-12-20T11:00:00+03:00"})
    old = _candidate(_offer("old"), terms | {"starts_at": "2026-12-01T11:00:00Z"})
    missing = _candidate(_offer("missing"), terms)
    result = _rank(current, old, missing, new_since_days=2)
    assert [p.product_id for p in result.promotions] == ["new"] and not result.alternatives
    assert any("start_unknown" in warning for warning in result.warnings)


@pytest.mark.req("R-COMPARE-GROCERY-DEALS.ranking", "R-COMPARE-UNIT-PRICE", "R-NO-FABRICATION")
def test_filters_require_positive_brand_category_price_quantity_and_stock_evidence():
    valid = _discount(_offer("valid", brand="ALFA"))
    cases = [
        valid,
        _discount(_offer("other-brand", brand="Beta")),
        _discount(_offer("partial-brand", title="Кофе зерновой Alfabet 250 г")),
        _discount(_offer("wrong-category", sale_terms=SaleTerms(category="Мороженое"))),
        _discount(_offer("other-form", title="Кофе молотый Alfa 250 г")),
        _discount(_offer("dearer", 81), old=150),
        _discount(_offer("weak"), old=90),
        _discount(_offer("stock", in_stock=None)),
        _discount(_offer("out", in_stock=False)),
        _discount(_offer("size", title="Кофе зерновой Alfa 100 г")),
        _discount(_offer("ambiguous", title="Кофе зерновой Alfa 250–500 г", sale_terms=SaleTerms(weight_g=500))),
        _discount(_offer("conflict", sale_terms=SaleTerms(weight_g=500))),
        _discount(_offer("other", source="metro")),
    ]
    result = _rank(
        *cases,
        query="зерновой",
        category="кофе",
        brand="Alfa",
        sources=["globus.ru"],
        min_discount_pct=20,
        max_price_rub=80,
        max_unit_price_rub=320,
        in_stock_only=True,
    )
    (row,) = result.promotions
    assert not result.alternatives and row.product_id == "valid"
    assert row.promotion_type == "direct_discount" and row.price_role == "ordinary"
    assert row.regular_price_rub == row.promotion_price_rub == 80 and row.old_price_rub == 100
    assert row.conditional_price_rub is None and row.advertised_savings_rub == 20
    assert row.advertised_discount_pct == 20 and row.discount_basis == "price_pair"
    assert row.package_quantity == 0.25 and row.unit_price_unit == "kg" and row.promotion_unit_price_rub == 320
    assert result.filters["in_stock_only"] and result.filters["brand"] == "Alfa"
    assert result.offers_considered == len(cases) and result.total_matches == 1
    assert _rank(valid, query="кофе 500 г").total_matches == 0


@pytest.mark.req("R-COMPARE-GROCERY-DEALS.ranking", "R-COMPARE-GROCERY-DEALS.pagination")
def test_filters_sort_deduplicate_and_page_without_merging_storefronts_or_units():
    small = _discount(_offer("A", 75, store_key="S1"), old=90)
    large = _discount(_offer("A", 80, store_key="S2", title="Кофе Alfa 500 г"), old=140)
    volume = _discount(_offer("B", 5, title="Кофе Alfa 1 л"))
    original = small.offer.model_dump()
    assert _rank(small, large, sort_by="price").promotions[0].store_key == "S1"
    assert _rank(small, large, sort_by="savings").promotions[0].store_key == "S2"
    pairs = (small, large, small)
    page = _rank(*pairs, sort_by="unit_price", limit=1)
    assert page.offers_considered == 3 and page.total_matches == 2
    assert page.promotions[0].store_key == "S2" and page.next_cursor
    second = _rank(*pairs, sort_by="unit_price", limit=1, cursor=page.next_cursor)
    assert second.promotions[0].store_key == "S1" and second.next_cursor is None
    mixed = _rank(small, large, volume, sort_by="unit_price")
    assert any("unit_families" in note for note in mixed.warnings)
    assert small.offer.model_dump() == original


@pytest.mark.req("R-COMPARE-GROCERY-DEALS.pagination", "R-INTERFACE-GUARDS.output-size")
def test_filters_size_guard_pages_whole_rows_without_losing_or_truncating_any():
    rows = [_discount(_offer(str(i), title="Сыр " + "я" * 500, url="https://off-host.example/no")) for i in range(50)]
    seen, cursor = set(), None
    while True:
        result = _rank(*rows, limit=50, cursor=cursor)
        assert len(json.dumps(result.model_dump(mode="json"), ensure_ascii=False)) <= ANSWER_CHAR_LIMIT
        assert result.promotions and result.total_matches == 50
        for p in result.promotions:
            assert p.product_id not in seen and p.title == rows[0].offer.title and not p.url
            seen.add(p.product_id)
        cursor = result.next_cursor
        if not cursor:
            break
    assert len(seen) == 50


@pytest.mark.req("R-COMPARE-GROCERY-DEALS.coverage", "R-COMPARE-SOURCE-SELECTION", "R-CHALLENGE-ACTION")
async def test_search_bounded_default_coverage_preserves_first_failure_and_siblings(monkeypatch):
    from compare_connector import server
    from compare_connector.deal_models import DealRequest
    from compare_connector.deals import search_deals

    # The resolver is real. Simulate one missing install and one unavailable source, without contacting either.
    monkeypatch.setenv("MARKETPLACE_SOURCES", "globus,metro,magnit")
    monkeypatch.delitem(server.SOURCES, "magnit", raising=False)
    calls = []

    async def search(name, query, limit):
        calls.append((name, query, limit))
        if name == "metro":
            return SourceOutcome(
                source=name,
                status="blocked",
                error_code="challenge_required",
                requires_user_action=True,
                retryable_now=False,
                retry_when="after_user_confirmation",
            ), []
        return SourceOutcome(source=name, status="ok", observed_at=OBSERVED, offers_returned=1), [_offer()]

    result = await search_deals(
        DealRequest(), run_source=search, resolve_sources=server._resolve_compare_sources, now=NOW
    )
    assert 1 < len(result.topics) <= 3 and len(set(result.topics)) == len(result.topics)
    assert all(topic and 1 <= cap <= 30 for _, topic, cap in calls)
    assert [topic for name, topic, _ in calls if name == "globus"] == result.topics
    assert [name for name, _, _ in calls if name != "globus"] == ["metro"]
    assert set(result.search_sources) == set(result.sources_queried) == {"metro", "globus"}
    assert set(result.sources_failed) == {"metro", "magnit"} and result.catalog_sources == []
    assert not result.complete and result.observed_at == OBSERVED and result.offers_considered == len(result.topics)
    assert len(result.alternatives) == 1 and not result.promotions
    by_name = {s.source: s for s in result.source_outcomes}
    assert by_name["metro"].requires_user_action and by_name["metro"].retry_when == "after_user_confirmation"
    assert by_name["magnit"].status == "not_installed" and by_name["globus"].status == "ok"
    assert any("bounded_search" in note for note in result.warnings)
    assert any("partial_sources" in note for note in result.warnings)


@pytest.mark.req("R-COMPARE-GROCERY-DEALS.coverage", "R-COMPARE-SOURCE-ALIASES", "R-COMPARE-SOURCE-SELECTION.refusal")
@pytest.mark.parametrize(
    ("intent", "expected"),
    [
        ({"category": "сыр, рыба"}, ["сыр", "рыба"]),
        ({"category": "кофе", "brand": "Lavazza"}, ["кофе Lavazza"]),
        ({"brand": "Lavazza"}, ["Lavazza"]),
        ({"query": "Lavazza Crema e Aroma"}, ["Lavazza Crema e Aroma"]),
    ],
)
async def test_search_topic_constraints_before_dispatch_and_honest_empty(monkeypatch, intent, expected):
    from compare_connector import server
    from compare_connector.deal_models import DealRequest
    from compare_connector.deals import search_deals

    monkeypatch.setenv("MARKETPLACE_SOURCES", "globus")
    calls = []

    async def empty(name, topic, limit):
        calls.append((name, topic))
        return SourceOutcome(source=name, status="ok", observed_at=OBSERVED), []

    with pytest.raises(server.ToolError, match="deselected"):
        await search_deals(
            DealRequest(sources=["метро"]), run_source=empty, resolve_sources=server._resolve_compare_sources
        )
    assert not calls
    data = await search_deals(
        DealRequest(**intent, sources=["globus.ru", "globus"]),
        run_source=empty,
        resolve_sources=server._resolve_compare_sources,
        now=NOW,
    )
    assert calls == [("globus", topic) for topic in expected]
    assert data.topics == expected and data.sources_failed == [] and not data.complete
    assert not data.promotions and not data.alternatives and data.offers_considered == 0
    assert any("bounded_search" in warning for warning in data.warnings)


@pytest.mark.req("R-COMPARE-GROCERY-DEALS.request", "R-COMPARE-GROCERY-DEALS.ranking", "R-NO-FABRICATION")
async def test_search_requires_the_requested_multipack_not_just_its_total(monkeypatch):
    from compare_connector.deal_models import DealRequest
    from compare_connector.deals import search_deals

    monkeypatch.setenv("MARKETPLACE_SOURCES", "globus")
    offers = [
        _offer("single", title="Кофе 250 г"),
        _offer("other", title="Кофе 5×50 г"),
        _offer("ambiguous", title="Кофе 2×125 г / 5×50 г"),
        _offer("larger", title="Кофе 2×150 г"),
        _offer("reverse", title="Кофе 125 г х 2"),
        _offer("each", title="Кофе 2 пачки по 0,125 кг"),
    ]

    async def search(name, query, limit):
        outcome = SourceOutcome(
            source=name, status="ok", observed_at=OBSERVED, region="R1", offers_returned=len(offers)
        )
        return outcome, offers

    result = await search_deals(
        DealRequest(query="кофе 2×125 г", sources=["globus"]),
        run_source=search,
        history=lambda c: _history(c.offer, 100, 100, 100, old=None),
        freshness=lambda _: True,
        now=NOW,
    )
    assert {p.product_id for p in result.promotions} == {"reverse", "each"}
    assert not result.alternatives and result.total_matches == 2


@pytest.mark.req("R-COMPARE-GROCERY-DEALS.request", "R-METRO-CONNECTOR.prices", "R-NO-FABRICATION")
async def test_search_metro_multipack_uses_total_not_component_weight(monkeypatch):
    from compare_connector import server
    from compare_connector.deal_models import DealRequest
    from compare_connector.deals import search_deals
    from metro_connector.models_output import MetroSearchResponse
    from metro_connector.parser import parse_search_payload

    async def search(**kwargs):
        titles = ["125 г × 2", "2 пачки по 0,125 кг", "250 г", "5×50 г", "125 г × 2 / 50 г × 5"]
        prices = {"price": 80, "old_price": 100, "is_promo": True}
        rows = [
            {
                "id": pid,
                "name": f"Кофе {label}",
                "packing": {"type": "шт"},
                "stocks": [{"store_id": 10, "value": 3, "prices": prices}],
            }
            for pid, label in enumerate(titles, start=1)
        ]
        parsed = parse_search_payload({"data": {"search": {"products": {"products": rows}}}})
        return MetroSearchResponse(store_id=10, returned=len(rows), items=parsed["items"])

    monkeypatch.setenv("MARKETPLACE_SOURCES", "metro")
    monkeypatch.setattr(server, "SOURCES", {"metro": SimpleNamespace(metro_search=search)})
    result = await search_deals(
        DealRequest(query="кофе 2×125 г", sources=["metro"], in_stock_only=True, min_discount_pct=10),
        history=lambda _: None,
    )
    assert result.offers_considered == 5 and not result.sources_failed
    assert {p.product_id for p in result.promotions} == {"1", "2"}
    assert result.total_matches == 2 and not result.alternatives
    for row in result.promotions:
        assert (row.store_key, row.in_stock, row.promotion_price_rub) == ("10", True, 80)
        assert (row.package_quantity, row.unit_price_unit, row.promotion_unit_price_rub) == (0.25, "kg", 320)


@pytest.mark.req("R-COMPARE-GROCERY-DEALS.request", "R-NO-FABRICATION")
@pytest.mark.parametrize("query", ["кофе 2×125 г / 5×50 г", "кофе 2×125 г / 2×150 г"])
def test_filters_distinguish_an_ambiguous_multipack_query_from_a_generic_one(query):
    row = _discount(_offer(title="Кофе 2×125 г"))
    assert _rank(row, query="кофе").total_matches == 1
    assert _rank(row, query="кофе 125 г x 2").total_matches == 1
    assert _rank(row, query=query).total_matches == 0


@pytest.mark.req("R-COMPARE-GROCERY-DEALS.coverage", "R-COMPARE-GROCERY-DEALS.history", "R-OFFLINE")
async def test_search_callbacks_consume_only_scoped_facts_and_reject_wrong_source(monkeypatch):
    from compare_connector import server
    from compare_connector.deal_models import DealRequest
    from compare_connector.deals import search_deals

    monkeypatch.setenv("MARKETPLACE_SOURCES", "globus")
    offer = _offer()
    checked = []

    async def search(name, query, limit):
        return (
            SourceOutcome(source=name, status="ok", observed_at=OBSERVED, region="R1", offers_returned=3),
            [offer, _offer("other", source="metro"), _offer("card", price_kind="card")],
        )

    def history(candidate):
        checked.append((candidate.offer.product_id, candidate.region, candidate.observed_at))
        return _history(candidate.offer, 100, 100, 100, old=None)

    request = DealRequest(query="кофе", loyalty_profile={"subscriptions": ["yandex_plus"]})
    result = await search_deals(
        request,
        run_source=search,
        resolve_sources=server._resolve_compare_sources,
        history=history,
        freshness=lambda c: c.observed_at == OBSERVED,
        now=NOW,
    )
    assert checked == [("A", "R1", OBSERVED)]
    assert result.promotions[0].history_status == "verified" and not result.alternatives
    assert result.filters["loyalty_profile_used"] and "private-plan" not in result.model_dump_json()
    assert "yandex_plus" not in result.model_dump_json()
    assert any("source_mismatch" in warning for warning in result.warnings)


@pytest.mark.req("R-COMPARE-GROCERY-DEALS.coverage", "R-COMPARE-GROCERY-DEALS.history", "R-OFFLINE")
async def test_search_history_failure_does_not_discard_public_prices_or_expose_raw_detail(monkeypatch):
    from compare_connector import server
    from compare_connector.deal_models import DealRequest
    from compare_connector.deals import search_deals

    monkeypatch.setenv("MARKETPLACE_SOURCES", "globus")

    async def search(name, query, limit):
        return SourceOutcome(source=name, status="ok", observed_at=OBSERVED, offers_returned=1), [_offer()]

    def unavailable(candidate):
        raise OSError("untrusted-local-error-detail")

    data = await search_deals(
        DealRequest(query="кофе"),
        run_source=search,
        resolve_sources=server._resolve_compare_sources,
        history=unavailable,
        freshness=lambda _: True,
        now=NOW,
    )
    assert data.alternatives[0].regular_price_rub == 80 and not data.promotions
    assert any("history_unavailable" in warning for warning in data.warnings)
    assert "untrusted-local-error-detail" not in data.model_dump_json()


@pytest.mark.req("R-COMPARE-GROCERY-DEALS.request", "R-COMPARE-GROCERY-DEALS.eligibility", "R-INPUT-TRUST")
@pytest.mark.parametrize(
    "unknown",
    [
        {"loyalty_programs": ["globus"]},
        {"loyalty_programs": {"globus_card": True}},
        {"subscriptions": ["private-plan"]},
        {"payment_methods": ["unsupported"]},
        {"first_order_eligible": True},
        {"existing_customer": False},
        {"existing_customer": {"5ka": True}},
        {"first_order_eligible": {"not_a_source": True}},
        {"first_order_eligible": {"lavka": 1}},
    ],
)
def test_request_profile_uses_only_known_programs_and_source_specific_flags(unknown):
    from compare_connector.deal_models import DealRequest

    with pytest.raises(ValidationError):
        DealRequest(loyalty_profile=unknown)


@pytest.mark.req("R-COMPARE-GROCERY-DEALS.eligibility", "R-NO-FABRICATION")
def test_conditions_explicit_profile_is_not_transferable_between_stores_or_payment_methods():
    profile = {
        "first_order_eligible": {"lavka": True},
        "payment_methods": ["wb_wallet"],
        "subscriptions": ["yandex_plus"],
        "loyalty_programs": ["globus_card"],
    }
    terms = {"promotion_type": "first_order", "conditional_price_rub": 40}
    subscription = {
        "promotion_type": "subscription",
        "conditional_price_rub": 30,
        "subscription": "yandex_plus",
        "payment_method": "yandex_pay",
    }
    data = _rank(
        _candidate(_offer("A", source="lavka"), terms),
        _candidate(_offer("B"), terms),
        _candidate(_offer("C", source="lavka"), subscription),
        include_conditional=True,
        loyalty_profile=profile,
    )
    assert {r.product_id: r.eligibility for r in data.alternatives} == {
        "A": "eligible",
        "B": "unknown",
        "C": "not_eligible",
    }
    assert "wb_wallet" not in data.model_dump_json()


@pytest.mark.req("R-COMPARE-GROCERY-DEALS.history", "R-NO-FABRICATION")
def test_history_does_not_certify_ambiguous_pack_or_conflicting_reference():
    uncertain = _offer(title="Кофе 200–250 г", sale_terms=SaleTerms(weight_g=250))
    result = _rank(_discount(uncertain, history=_history(uncertain, 100, 100, 100)))
    assert result.promotions[0].historically_verified_discount_pct is None
    assert result.promotions[0].savings_unknown


@pytest.mark.req("R-COMPARE-GROCERY-DEALS.ranking", "R-NO-FABRICATION")
def test_peer_cannot_swap_a_single_pack_for_a_multipack_even_when_the_totals_match():
    gtin = ProductIdentity(gtin="4006381333931")
    single = _discount(_offer(identity=gtin))
    multi = _candidate(
        _offer("B", 100, identity=gtin, source="metro", store_key="S2", title="Кофе зерновой Alfa 2×125 г")
    )
    assert _rank(single, multi).promotions[0].cross_store_price_advantage_rub is None


@pytest.mark.req("R-COMPARE-GROCERY-DEALS.eligibility", "R-NO-FABRICATION")
@pytest.mark.parametrize(
    "contradiction",
    [{"old_price_rub": 70}, {"old_price_rub": 80}, {"conditions": "Прочие условия не указаны"}],
)
def test_conditions_contradictory_or_opaque_markdown_is_not_an_open_deal(contradiction):
    terms = {"promotion_type": "direct_discount", "old_price_rub": 100, **contradiction}
    result = _rank(_candidate(_offer(), terms))
    assert not result.promotions and result.alternatives[0].eligibility != "eligible"
    assert result.alternatives[0].savings_unknown and result.alternatives[0].reasons


@pytest.mark.req("R-COMPARE-GROCERY-DEALS.eligibility", "R-COMPARE-GROCERY-DEALS.pagination")
def test_conditions_distinct_basket_thresholds_and_same_sku_are_not_a_duplicate():
    restricted = {"promotion_type": "basket_threshold", "conditional_price_rub": 50}
    tier1 = restricted | {"min_basket_rub": 1000}
    tier2 = restricted | {"min_basket_rub": 1500, "conditional_price_rub": 45}
    data = _rank(_candidate(_offer(), tier1, tier2, tier1), include_conditional=True)
    assert {(r.min_basket_rub, r.conditional_price_rub) for r in data.alternatives} == {(1000, 50), (1500, 45)}
    assert data.total_matches == 2 and all(r.eligibility == "unknown" for r in data.alternatives)


@pytest.mark.req("R-COMPARE-GROCERY-DEALS.ranking", "R-NO-FABRICATION")
def test_filters_stock_and_title_fallback_do_not_override_negative_facts():
    data = _rank(_discount(_offer(sale_terms=SaleTerms(available=0))), in_stock_only=True)
    assert data.total_matches == 0
    assert _rank(_discount(_offer(title="Напиток без кофе 250 г")), category="кофе").total_matches == 0
    match = _rank(_discount(_offer()), brand="Alfa", category="кофе").promotions[0]
    assert match.brand is None and match.category is None
    assert {"brand_in_title", "category_in_title"} <= set(match.reasons)


@pytest.mark.req("R-COMPARE-GROCERY-DEALS.coverage", "R-COMPARE-GROCERY-DEALS.history", "R-OFFLINE")
async def test_search_does_not_read_local_history_for_rejected_or_repeated_products(monkeypatch):
    from compare_connector import server
    from compare_connector.deal_models import DealRequest
    from compare_connector.deals import search_deals

    monkeypatch.setenv("MARKETPLACE_SOURCES", "globus")
    checks = []

    async def answers(name, query, limit):
        return SourceOutcome(source=name, status="ok", observed_at=OBSERVED), [_offer(), _offer("B", title="Шоколад")]

    def reader(candidate):
        checks.append(candidate.offer.product_id)
        return None

    result = await search_deals(
        DealRequest(category="кофе, чай"),
        run_source=answers,
        resolve_sources=server._resolve_compare_sources,
        history=reader,
        freshness=lambda _: True,
        now=NOW,
    )
    assert checks == ["A"] and result.offers_considered == 4 and result.total_matches == 1
