"""Policy decisions on complete ranked answers, before any answer-size cut."""

# START_MODULE_CONTRACT
# PURPOSE: Pin checkout evidence before gather, real receipt age and the separation of old rows from winners.
# SCOPE: Pinned grocery listing, pure domain rows, isolated native I/O; no live stores or browser.
# DEPENDS: compare_connector.offer_flow,server,decide,adapters_grocery,isolation; mcp_core.cache; pytest.
# LINKS: M-OFFER-FLOW; R-OFFER-FRESHNESS; R-GROCERY-LOCATION.evidence; R-COMPARE-PRICE-CONTEXT.observation.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# test_*: Source context, unknown clocks, failure summaries, optional verification and ranking safeguards.
# END_MODULE_MAP

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from compare_connector import server
from compare_connector.adapters_grocery import _search_auchan
from compare_connector.decide import ResponseOptions, build_response
from compare_connector.freshness import FreshnessPolicy
from compare_connector.grocery_location import grocery_location, location_evidence
from compare_connector.isolation import gather_sources, run_isolated_source
from compare_connector.models_output import CompareResponse, MarketOffer, OfferFreshness, SourceOutcome
from mcp_core.cache import TTLCache

from .test_image_url import _fixture, _native_response


def _row(price: int, age_s: int | None, *, title: str = "milk", **fields) -> MarketOffer:
    facts = OfferFreshness(fetched_at=datetime.now(UTC) - timedelta(seconds=age_s)) if age_s is not None else None
    return MarketOffer(source="lenta", product_id=str(price), title=title, price_rub=price, freshness=facts, **fields)


def _ranked(offers: list[MarketOffer], query: str = "milk", **settings) -> CompareResponse:
    source = SourceOutcome(source="lenta", status="ok", offers_returned=len(offers), warnings=["info:origin"])
    return build_response(
        query, [(source, offers)], ResponseOptions(active=["lenta"], missing=[], fit_answer=False, **settings)
    )


@pytest.mark.req("R-OFFER-FRESHNESS.observation", "R-GROCERY-LOCATION.evidence", "R-COMPARE-BASKET.store", "R-FIXTURES")
async def test_gather_keeps_quoted_store_separate_from_selector_and_tracks_the_actual_cache_hit(monkeypatch) -> None:
    from compare_connector.offer_flow import observed_source

    tool, native = _native_response("auchan")
    tick = 13.0
    cache = TTLCache(ttl_s=60, clock=lambda: tick)
    requests = []

    async def captured(**kwargs):
        async def load():
            requests.append(kwargs["merchant_id"])
            return native

        return await cache.get_or_fetch("listing", load)

    monkeypatch.setitem(server.SOURCES, "auchan", SimpleNamespace(**{tool: captured}))

    async def dispatch(name):
        return await observed_source(
            name, lambda: run_isolated_source(name, lambda: _search_auchan("молоко", 1), timeout_s=3)
        )

    with grocery_location({"stores": {"auchan": 3}}):
        original, batch = await dispatch("auchan")
        # Direct callers still have the native batch until gather deliberately converts it to a list.
        assert location_evidence("auchan", batch).selected_id == "3"
        tick += 17
        [(outcome, rows)] = await gather_sources(["auchan"], dispatch)

    assert requests == [3] and type(rows) is list and isinstance(rows[0], MarketOffer)
    assert outcome.location == original.location and outcome.location.store_keys == ["18"]
    assert outcome.location.selected_id == "3" and outcome.location.delivery_available is None
    assert rows[0].store_key == "18" and rows[0].price_rub == native.items[0].price_rub
    assert rows[0].sale_terms == batch[0].sale_terms
    assert original.observed_at and outcome.observed_at and outcome.warnings == original.warnings
    first, second = batch[0].freshness, rows[0].freshness
    assert first.cache_hit is False and second.cache_hit is True and second.cache_age_s == 17
    assert second.fetched_at == first.fetched_at and second.fetched_at is not None
    assert second.source_observed_at is None and first.source_observed_at is None


@pytest.mark.req("R-OFFER-FRESHNESS.observation", "R-COMPARE-PRICE-CONTEXT.observation")
async def test_response_clock_does_not_date_unobserved_search_data_or_overwrite_shop_time() -> None:
    from compare_connector.offer_flow import observed_source

    old = datetime.now(UTC) - timedelta(hours=1)
    offers = [_row(100, None), _row(120, None)]
    offers[1].freshness = OfferFreshness(source_observed_at=old)
    source = SourceOutcome(source="lenta", status="ok", observed_at=datetime.now(UTC).isoformat())

    async def answer():
        return source, offers

    outcome, rows = await observed_source("lenta", answer)
    assert outcome.observed_at == source.observed_at and offers[0].freshness is None
    unknown, dated = (offer.freshness for offer in rows)
    assert unknown.fetched_at is None and unknown.source_observed_at is None and unknown.cache_hit is None
    assert unknown.status == "unknown" and unknown.verification_status == "search_only"
    assert dated.source_observed_at == old and dated.status == "stale"


@pytest.mark.req("R-OFFER-FRESHNESS.compatibility", "R-GROCERY-LOCATION.evidence", "R-NO-FABRICATION")
async def test_legacy_stock_and_winners_stay_unchanged_and_unanswered_sources_get_no_store() -> None:
    from compare_connector.offer_flow import qualify

    calls = []

    async def unexpected(**kwargs):
        calls.append(kwargs)

    original = _ranked([_row(80, None, in_stock=False), _row(100, 999)])
    original.source_outcomes.extend(
        [
            SourceOutcome(source="metro", status="timeout"),
            SourceOutcome(
                source="lavka",
                status="blocked",
                error_code="transport_down",
                detail="lavka_search: Lavka has no delivery depot at the queried point",
            ),
        ]
    )
    with grocery_location({"stores": {"metro": "10"}}):
        result = await qualify(original, policy=None, verify_offer=unexpected)
    assert not calls and result.warnings == original.warnings and result.price_spread_rub == 20
    assert result.cheapest.price_rub == result.cheapest_comparable.price_rub == 80
    assert result.cheapest.in_stock is False and result.cheapest.freshness.status == "unknown"
    assert result.offers[0].freshness.fetched_at is None and original.offers[0].freshness is None
    metro, lavka = result.source_outcomes[1:]
    assert metro.status == "timeout" and metro.observed_at == ""
    assert metro.location.status == "unresolved" and not metro.location.store_keys and not metro.location.selected_id
    assert lavka.location.reason == "no_depot" and lavka.location.delivery_available is False


@pytest.mark.req("R-OFFER-FRESHNESS.policy", "R-COMPARE-PRICE-CONTEXT.observation")
async def test_strict_policy_recomputes_both_winners_and_spread_without_erasing_old_quotes() -> None:
    from compare_connector.offer_flow import qualify

    rows = [_row(p, age, in_stock=True) for p, age in [(90, 300), (95, None), (100, 0), (120, 0)]]
    rows.append(_row(75, 0, in_stock=False))
    before = _ranked(rows, in_stock_only=True)
    result = await qualify(
        before, policy=FreshnessPolicy(max_age_s=60, require_fresh=True), verify_offer=None, in_stock_only=True
    )
    assert before.cheapest_comparable.price_rub == 90
    assert result.cheapest.price_rub == result.cheapest_comparable.price_rub == 100
    assert result.price_spread_rub == 20 and result.total_offers == len(result.offers) == 5
    assert [o.product_id for o in result.offers] == [o.product_id for o in before.offers]
    assert [o.freshness.status for o in result.offers[:2]] == ["stale", "unknown"]
    assert sum(note.startswith("freshness:") for note in result.warnings) == 1 and "info:origin" in result.warnings
    assert result.complete == before.complete and result.source_outcomes[0].warnings == ["info:origin"]


@pytest.mark.req("R-OFFER-FRESHNESS.verification", "R-COMPARE-VARIANT-IDENTITY")
async def test_only_comparable_rows_are_verified_and_the_next_match_becomes_the_winner(monkeypatch) -> None:
    from compare_connector.offer_flow import qualify

    calls = []

    async def card(source, product_id):
        calls.append(product_id)
        price = 150 if product_id == "100" else int(product_id)
        return {"product_id": product_id, "price_rub": price, "in_stock": True}, ""

    monkeypatch.setattr(server, "_call_card_tool", card)
    query = "iPhone 15 128GB"
    rows = [_row(10, None, title=f"Чехол для {query}"), _row(85, None, title="iPhone 15 64GB")]
    rows.extend(_row(p, None, title=query, in_stock=True) for p in (100, 120, 130))
    before = _ranked(rows, query)
    result = await qualify(
        before,
        policy=FreshnessPolicy(verify_before_recommendation=True, verify_top_n=2),
        verify_offer=server.compare_verify_offer,
        timeout_s=3,
    )
    assert calls == ["100", "120"]
    assert result.cheapest == result.cheapest_comparable == result.offers[3]
    assert result.cheapest.freshness.price_verified and result.cheapest.price_rub == 120
    assert result.offers[2].freshness.verification_status == "verification_mismatch"
    assert result.offers[2].price_rub == 100 and result.price_spread_rub is None
    assert not result.offers[4].freshness.price_verified
    assert not any(w.startswith(("comparable_price:", "relevance:", "price_outlier:")) for w in result.warnings)
    assert any(w.startswith("identity_mismatch:") for w in result.warnings)


@pytest.mark.req("R-OFFER-FRESHNESS.policy", "R-COMPARE-UNIT-PRICE.sort-by")
@pytest.mark.parametrize("all_stale", [False, True])
async def test_freshness_does_not_switch_the_unit_family_or_promote_the_unranked_tail(all_stale) -> None:
    from compare_connector.offer_flow import qualify

    age = 600 if all_stale else 0
    rows = [
        _row(70, 600, unit_price_unit="l", unit_price_rub=35),
        _row(140, age, unit_price_unit="l", unit_price_rub=40),
        _row(110, age, unit_price_unit="l", unit_price_rub=55),
        _row(10, 0, unit_price_unit="kg", unit_price_rub=10),
        _row(5, 0),
    ]
    before = _ranked(rows, sort_by="unit_price")
    result = await qualify(before, policy=FreshnessPolicy(require_fresh=True), verify_offer=None, sort_by="unit_price")
    assert before.cheapest.price_rub == 70
    if all_stale:
        assert result.cheapest is None and result.cheapest_comparable is None
    else:
        assert result.cheapest.price_rub == result.cheapest_comparable.price_rub == 140
    assert result.total_offers == 5 and any(w.startswith("unit_price_mixed_units:") for w in result.warnings)


@pytest.mark.req("R-OFFER-FRESHNESS.policy", "R-COMPARE-COMPARABLE-OUTLIER")
async def test_freshness_filter_does_not_resurrect_a_suspicious_comparable_outlier() -> None:
    from compare_connector.offer_flow import qualify

    before = _ranked([_row(1, 0), _row(95, 900), _row(100, 0), _row(110, 900)])
    assert before.cheapest_comparable.price_rub == 95
    result = await qualify(before, policy=FreshnessPolicy(require_fresh=True), verify_offer=None)
    assert result.cheapest.price_rub == 1 and result.cheapest_comparable.price_rub == 100
    warning = next(w for w in result.warnings if w.startswith("price_outlier: skipped"))
    assert "100 ₽" in warning and "95 ₽" not in warning


@pytest.mark.req("R-OFFER-FRESHNESS.verification", "R-OFFER-FRESHNESS.policy")
async def test_failed_recheck_leaves_evidence_and_no_recommendation() -> None:
    from compare_connector.offer_flow import qualify

    async def unavailable(**kwargs):
        raise TimeoutError("server text stays private")

    before = _ranked([_row(95, 0)])
    result = await qualify(before, policy=FreshnessPolicy(verify_before_recommendation=True), verify_offer=unavailable)
    assert result.cheapest is result.cheapest_comparable is None
    assert result.total_offers == 1 and result.offers[0].price_rub == 95
    assert result.offers[0].freshness.verification_status == "verification_failed"
    assert any(w.startswith("freshness:") for w in result.warnings)
    assert "server text stays private" not in result.model_dump_json()


@pytest.mark.req("R-GROCERY-LOCATION.evidence", "R-OFFER-FRESHNESS.verification", "R-FIXTURES")
@pytest.mark.parametrize("store_key", ["18", "3", ""])
async def test_auchan_merchant_is_not_the_stock_node_even_when_the_digits_coincide(monkeypatch, store_key) -> None:
    from compare_connector.offer_flow import qualify

    native = server.SOURCES["auchan"]
    _, listing = _native_response("auchan")
    item = listing.items[0]
    assert item.quoted_store_id == 18 and item.price_rub == 119.99
    detail = json.loads(_fixture("auchan", "card_milk_live.json").read_text(encoding="utf-8"))
    assert detail["code"] == item.code and detail["price"]["value"] == item.price_rub
    requests = []

    async def replay(method, url, label, **kwargs):
        requests.append(url)
        return detail

    monkeypatch.setattr(native, "_fetch_json", replay)
    monkeypatch.setattr(native, "_settings", native._settings.model_copy(update={"merchant_id": 3}))
    # The captured quote is from node 18. Also exercise an equal-looking key and missing evidence.
    row = MarketOffer(
        source="auchan",
        product_id=item.code,
        title=item.title,
        store_key=store_key,
        url=item.url,
        price_rub=item.price_rub,
        in_stock=item.in_stock,
    )
    result = await qualify(
        CompareResponse(query="молоко", offers=[row], total_offers=1),
        policy=FreshnessPolicy(verify_before_recommendation=True),
        verify_offer=server.compare_verify_offer,
    )
    assert len(requests) == 1 and "merchantId=3" in requests[0]
    checked = result.offers[0]
    assert checked.price_rub == item.price_rub and checked.store_key == store_key
    assert checked.freshness.verification_status == "verification_failed"
    assert not checked.freshness.price_verified and not checked.freshness.stock_verified
    assert checked.freshness.verified_at is None and result.cheapest is result.cheapest_comparable is None
