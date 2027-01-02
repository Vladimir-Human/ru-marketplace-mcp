"""Freshness must belong to the selected grocery offer, not the search response.

START_MODULE_CONTRACT
PURPOSE: Require current offer, stock and checkout evidence before watch state changes.
SCOPE: Captured and simulated Globus pages, real TTL lookups, typed age/checkout scenarios and temporary SQLite only.
DEPENDS: compare_connector.watch_scan, offer_flow, deal_adapters, deal_models, models_output; mcp_core.cache,
         grocery_location, watchlist; pytest. No marketplace network requests.
LINKS: M-WATCH-SCAN; R-GROCERY-WATCH.coverage; R-GROCERY-WATCH.identity; R-GROCERY-WATCH.promotions;
       R-GROCERY-WATCH.storage; R-GROCERY-WATCH.transitions; R-OFFER-FRESHNESS.observation;
       R-OFFER-FRESHNESS.policy; R-OFFER-FRESHNESS.verification; R-GROCERY-LOCATION.evidence.
KEYWORDS: field timestamps, delayed publication, retained stock, replay.
END_MODULE_CONTRACT
START_MODULE_MAP
  test_globus_*: Captured direct/card prices through the native parser, public ranker and scoped cache.
  test_fresh_*, test_page_*: Independent field clocks and final age checks on a multi-watch page.
  test_*: Strict checks including stale fields, conflicting selectors, failed confirmations and replay.
END_MODULE_MAP
"""

import json
from datetime import UTC, datetime, timedelta

import pytest
from compare_connector import server
from compare_connector.deal_adapters import observe_native
from compare_connector.deal_models import DealCandidate, DealTerms
from compare_connector.models_output import CompareResponse, MarketOffer, OfferFreshness, SourceOutcome
from compare_connector.offer_flow import observed_source
from compare_connector.watch_scan import _native_lookup, run_watchlist_scan
from mcp_core.cache import TTLCache
from mcp_core.errors import BadRequestError
from mcp_core.grocery_location import GROCERY_CAPABILITIES, LocationEvidence
from mcp_core.watchlist import add_watch

from .test_image_url import _fixture

NOW = datetime(2026, 12, 30, 12, tzinfo=UTC)


@pytest.fixture
def local(tmp_path, monkeypatch):
    for name in (
        "MCP_PRICE_HISTORY_DB",
        "MARKETPLACE_PRICE_HISTORY_DB",
        "MCP_PRICE_HISTORY",
        "COMPARE_EUR_RUB_RATE",
        "COMPARE_GROCERY_LOCATION",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("MARKETPLACE_SOURCES", "compare,metro,globus,auchan,yandex_eda,lenta")
    monkeypatch.setenv("COMPARE_AUTO_CBR_FX", "0")
    return tmp_path / "watches.db"


def _saved(path, source="metro", target=700, query="Кофе"):
    saved = add_watch(path, query=query, sources=[source], target_price_rub=target)
    assert saved.ok


@pytest.mark.req(
    "R-GROCERY-WATCH.coverage",
    "R-GROCERY-WATCH.promotions",
    "R-OFFER-FRESHNESS.observation",
    "R-GROCERY-LOCATION.evidence",
    "R-FIXTURES",
)
@pytest.mark.parametrize(
    "sku,regular,sale,conditions",
    [
        ("339373_ST", 645.99, 645.99, ()),
        ("704929_ST", 335.99, 299.99, ("loyalty_card",)),
    ],
)
async def test_globus_preexisting_cache_is_refreshed_once_and_confirmed_terms_survive_copies(
    local,
    monkeypatch,
    sku,
    regular,
    sale,
    conditions,
):
    from globus_connector import server as globus

    query = "кофе молотый"
    _saved(local, "globus", 650 if not conditions else 310, query)
    fixture = _fixture("globus", "search_coffee_live.html").read_text(encoding="utf-8")
    calls = []
    cache = TTLCache(ttl_s=600)

    async def captured(url, *, label):
        calls.append(label)
        return fixture

    monkeypatch.setattr(globus, "_fetch_page_html", captured)
    monkeypatch.setattr(globus, "_cache", cache)
    monkeypatch.setattr(server, "SOURCES", {"globus": globus})
    public_search = globus.globus_search
    native = []

    async def remember(**kwargs):
        response = await public_search(**kwargs)
        native.append(response)
        return response

    monkeypatch.setattr(globus, "globus_search", remember)
    await globus.globus_search(query=query, page=1, limit=5)
    original = server._run_source
    # The shared server and adapter hooks are integrated separately. Exercise the real
    # observed dispatch and collector here, using the exact records of the same capture.
    receipts = []

    async def observed(name, query, limit):
        outcome, rows = await observed_source(name, lambda: original(name, query, limit))
        for row, item in zip(rows, native[-1].items, strict=True):
            assert row.product_id == item.product_id
            observe_native(row, item)
        receipts.append(rows[0].freshness)
        return outcome, rows

    monkeypatch.setattr(server, "_run_source", observed)
    options = {
        "product_id": sku,
        "store_key": "5011",
        "unconditional_only": not conditions,
        "loyalty_cards": ["globus"] if conditions else [],
    }
    first = await run_watchlist_scan(db_path=local, options=options)
    again = await run_watchlist_scan(db_path=local, options=options)
    assert calls == ["globus_search"] * 3
    assert all(data.cache_hit is False and data.status == "fresh" for data in receipts)
    assert first.complete and again.complete and not again.events
    expected = {"promotion_started"} if conditions else {"target_price_reached", "promotion_started"}
    assert {e.event_type for e in first.events} == expected
    deal = next(e for e in first.events if e.event_type == "promotion_started")
    assert (deal.current_price_rub, deal.promotion_price_rub, deal.conditions) == (regular, sale, conditions)
    assert deal.observed_at == receipts[0].fetched_at and deal.store_key == "5011"
    assert deal.real_savings_rub is None and deal.eligibility == "eligible"
    await globus.globus_search(query=query, page=1, limit=5)
    assert len(calls) == 3  # The task-local refresh scope was restored, not a permanent cache eviction.


@pytest.mark.req("R-OFFER-FRESHNESS.verification", "R-GROCERY-WATCH.identity", "R-GROCERY-WATCH.coverage")
@pytest.mark.parametrize(
    "listing,card,match",
    [
        ("4006381333931", "4006381333931", "exact"),
        ("4006381333931", "04006381333931", "exact"),
        ("4006381333931", "4607060503241", "mismatch"),
        (None, "4006381333931", "unknown"),
        ("4006381333931", None, "unknown"),
        ("4006381333932", "4006381333931", "unknown"),
        ("4006381333931", "4006381333932", "unknown"),
    ],
)
async def test_globus_strict_watch_checks_the_selected_listings_own_ean(local, monkeypatch, listing, card, match):
    from globus_connector import server as globus

    url = "https://www.globus.ru/products/coffee-test/"
    product = {
        "id": "339373_ST",
        "name": "Кофе 500 г",
        "price": 8000,
        "active": True,
        "quantity_max": 25,
        "package_type": "piece",
        "url": url,
    }
    # More expensive but first in the native result, with the conflicting card’s valid code.
    other = {
        **product,
        "id": "123456_ST",
        "url": "https://www.globus.ru/products/other/",
        "price": 12000,
        "ean": "4607060503241",
    }
    calls = []

    def page(key, data):
        context = {"queryKey": "context", "state": {"data": {"data": {"context": {"store_id": 5011}}}}}
        query = {"queryKey": [key], "state": {"data": data}}
        root = {"props": {"pageProps": {"dehydratedState": {"queries": [context, query]}}}}
        return '<script id="__NEXT_DATA__">' + json.dumps(root) + "</script>"

    async def search(url, *, label):
        calls.append(label)
        items = [other, {**product, "ean": listing}]
        return page("catalog-search-result", {"pages": [{"data": {"products": {"items": items}}}]})

    async def details(kind, target, *, label):
        calls.append((label, kind, target))
        return page("product-detail", {"data": {"product": {**product, "ean": card}}}), url

    monkeypatch.setattr(globus, "_fetch_page_html", search)
    monkeypatch.setattr(globus, "_fetch_card_html", details)
    monkeypatch.setattr(globus, "_cache", TTLCache(ttl_s=120))
    monkeypatch.setattr(server, "SOURCES", {"globus": globus})
    _saved(local, "globus", target=100)
    policy = {"require_fresh": True, "verify_before_recommendation": True, "verify_top_n": 1}
    result = await server.compare_prices(query="Кофе", sources=["globus"], options={"freshness": policy})
    scan = await run_watchlist_scan(
        db_path=local, options={"product_id": product["id"], "store_key": "5011", "freshness": policy}
    )
    assert calls == ["globus_search", ("globus_card", "id", product["id"])] * 2
    rows = {o.product_id: o for o in result.offers}
    chosen = rows[product["id"]]
    assert chosen.price_rub == 80 and chosen.store_key == "5011"
    assert chosen.freshness.identity_verified is (match == "exact")
    if match == "mismatch":
        assert chosen.freshness.verification_status == "verification_mismatch"
        assert not chosen.freshness.price_verified
    assert rows[other["id"]].identity.gtin == other["ean"]
    assert chosen.identity.gtin == (listing if listing == "4006381333931" else "")
    assert scan.complete is (match == "exact")
    events = [(e.event_type, e.product_id, e.current_price_rub) for e in scan.events]
    assert events == ([("target_price_reached", product["id"], 80)] if match == "exact" else [])


def _listing(price=680, *, source="metro", store="10", pid="coffee", sku="a", clocks=None, location=None, at=NOW):
    row = MarketOffer(
        source=source,
        store_key=store,
        product_id=pid,
        variant_id=sku,
        title="Кофе 500 г",
        price_rub=price,
        price_kind="regular",
        in_stock=price is not None,
        freshness=OfferFreshness(
            **({"data_origin": "search_result", "fetched_at": at, "cache_hit": False} | (clocks or {}))
        ),
    )
    boundary = LocationEvidence(
        **(
            {
                "capability": GROCERY_CAPABILITIES[source],
                "origin": "request",
                "status": "observed",
                "price_scope": "store",
                "store_keys": [store],
            }
            | (location or {})
        )
    )
    outcome = SourceOutcome(source=source, status="ok", observed_at=at.isoformat(), offers_returned=1)
    return CompareResponse(
        query="Кофе",
        complete=True,
        sources_queried=[source],
        sources_ok=[source],
        source_outcomes=[outcome.model_copy(update={"location": boundary})],
        offers=[row],
        total_offers=1,
    )


async def _check(db, result, *, now=NOW, options=None, promotions=None):
    async def compare(**kwargs):
        return result

    return await run_watchlist_scan(compare, db_path=db, options=options, promotions=promotions, clock=lambda: now)


@pytest.mark.req("R-OFFER-FRESHNESS.policy", "R-GROCERY-WATCH.coverage", "R-GROCERY-WATCH.transitions")
@pytest.mark.parametrize(
    "fields",
    [
        {"fetched_at": None},
        {"fetched_at": NOW - timedelta(hours=1), "status": "fresh", "price_status": "fresh", "stock_status": "fresh"},
        {"fetched_at": NOW + timedelta(seconds=1)},
        {"stock_observed_at": NOW - timedelta(minutes=10)},
        {"price_observed_at": NOW - timedelta(minutes=10)},
        {"source_observed_at": NOW - timedelta(minutes=10)},
        {"cache_hit": True, "cache_age_s": 400},
        {"cache_hit": True, "cache_age_s": 1, "cache_expires_at": NOW},
        {"offer_expires_at": NOW},
        {"verification_status": "verification_mismatch"},
        {"verification_status": "verification_failed"},
        {"card_in_stock": False},
    ],
)
async def test_response_time_cannot_rescue_bad_offer_evidence_or_advance_history(local, fields):
    _saved(local)
    start = NOW - timedelta(hours=2)
    assert (await _check(local, _listing(800, at=start), now=start)).complete
    refused = await _check(local, _listing(400, clocks=fields))
    assert not refused.complete and not refused.events and refused.checks[0].status == "inconclusive"
    after = NOW + timedelta(minutes=10)
    next_scan = await _check(local, _listing(600, at=after), now=after)
    assert {e.event_type for e in next_scan.events} == {"historical_low", "target_price_reached", "price_drop"}
    assert all(e.previous_price_rub == e.historical_min_rub == 800 for e in next_scan.events)


@pytest.mark.req("R-OFFER-FRESHNESS.observation", "R-GROCERY-WATCH.transitions")
async def test_a_recent_price_cannot_date_a_stock_gap_or_backdate_a_known_price(local):
    _saved(local)
    price_clock, stock_clock = NOW - timedelta(seconds=10), NOW - timedelta(seconds=30)
    first = await _check(
        local, _listing(800, clocks={"price_observed_at": price_clock, "stock_observed_at": stock_clock})
    )
    assert first.complete and first.checks[0].last_evaluated_at == stock_clock
    later = NOW + timedelta(seconds=1)
    contrary = await _check(local, _listing(at=later, clocks={"price_observed_at": stock_clock}), now=later)
    assert not contrary.complete and not contrary.events
    gap = await _check(local, _listing(None, at=later, clocks={"stock_cache_age_s": 900}), now=later)
    assert not gap.events and not gap.complete
    gone = await _check(local, _listing(None, at=later), now=later)
    assert [e.event_type for e in gone.events] == ["offer_disappeared"]
    restored = NOW + timedelta(minutes=2)
    back = await _check(local, _listing(800, at=restored), now=restored)
    assert [e.event_type for e in back.events] == ["back_in_stock"]


@pytest.mark.req("R-GROCERY-LOCATION.evidence", "R-GROCERY-WATCH.identity")
@pytest.mark.parametrize(
    "evidence",
    [
        {"status": "partial"},
        {"status": "selected"},
        {"status": "unresolved"},
        {"status": "mismatch"},
        {"store_keys": ["11"]},
        {"selected_id": "11"},
        {"price_scope": "region"},
        {"capability": "merchant_id"},
    ],
)
async def test_a_selector_or_conflicting_location_is_not_the_priced_store(local, evidence):
    _saved(local)
    gap = await _check(local, _listing(location=evidence))
    assert not gap.complete and not gap.events
    accepted = await _check(local, _listing(location={"selected_id": "10"}))
    assert [e.store_key for e in accepted.events] == ["10"]


@pytest.mark.req("R-GROCERY-LOCATION.evidence", "R-GROCERY-WATCH.identity", "R-OFFER-FRESHNESS.policy")
async def test_auchan_merchant_is_not_a_checkout_id_and_receipt_precedes_search_reply(local):
    _saved(local, "auchan")
    receipt = NOW - timedelta(seconds=5)
    result = _listing(source="auchan", store="18", clocks={"fetched_at": receipt}, location={"selected_id": "3"})
    watch = await _check(local, result, options={"store_key": "18"})
    assert [(e.observed_at, e.store_key) for e in watch.events] == [(receipt, "18")]
    assert not (await _check(local, result, options={"store_key": "3"})).complete


@pytest.mark.req("R-GROCERY-LOCATION.evidence", "R-GROCERY-WATCH.identity", "R-INPUT-TRUST")
async def test_eda_native_handle_needs_matching_observed_place_and_exact_product_link(local):
    _saved(local, "yandex_eda")
    place, item = "store_1", "coffee00001"
    handle = f"{place}/{item}"
    link = f"https://eda.yandex.ru/retail/market/product/{item}?placeSlug={place}"
    opts = {"product_id": handle, "store_key": place}
    row = _listing(source="yandex_eda", store=place, pid=handle)
    for invalid in (link + "&extra=ignored", link.replace(place, "store_2"), link.replace(item, "coffee00002")):
        row.offers[0].url = invalid
        assert not (await _check(local, row, options=opts)).complete
    row.offers[0].url = link
    valid = await _check(local, row, options=opts)
    assert [(e.product_id, e.url, e.store_key) for e in valid.events] == [(handle, link, place)]


@pytest.mark.req("R-OFFER-FRESHNESS.verification", "R-GROCERY-WATCH.coverage", "R-GROCERY-LOCATION.privacy")
async def test_only_the_public_comparer_may_check_cards_and_unknown_or_unverified_stock_fails(local):
    _saved(local)
    calls = []
    policy = {"require_fresh": True, "max_age_s": 20, "verify_before_recommendation": True, "verify_top_n": 2}
    location = {"stores": {"metro": 10}}
    requested = {"freshness": policy, "location": location, "store_key": "10"}
    clocks = {
        "verification_status": "card_verified",
        "data_origin": "product_card",
        "price_verified": True,
        "stock_verified": True,
        "identity_verified": True,
        "card_in_stock": True,
        "verified_at": NOW,
    }

    async def supplied(**kwargs):
        calls.append(kwargs)
        return _listing(clocks=clocks)

    for field in ("stock_verified", "identity_verified", "price_verified"):
        clocks[field] = False
        gap = await run_watchlist_scan(supplied, db_path=local, clock=lambda: NOW, options=requested)
        assert not gap.events and not gap.complete
        clocks[field] = True
    current = await run_watchlist_scan(supplied, db_path=local, clock=lambda: NOW, options=requested)
    assert current.complete and [e.current_price_rub for e in current.events] == [680]
    assert len(calls) == 4 and all(req["options"] == {"freshness": policy, "location": location} for req in calls)
    assert all(not req["in_stock_only"] and req["sort_by"] == "price" for req in calls)


@pytest.mark.req("R-OFFER-FRESHNESS.policy", "R-GROCERY-WATCH.coverage")
async def test_strict_scan_defaults_cannot_be_loosened_by_a_permissive_compare_policy(local):
    _saved(local)
    stale = _listing(clocks={"fetched_at": NOW - timedelta(minutes=8)})
    unknown = _listing()
    unknown.offers[0].freshness = None
    for reply, policy in (
        (unknown, {}),
        (stale, {"max_age_s": 999, "require_fresh": False}),
        (_listing(clocks={"fetched_at": NOW - timedelta(seconds=21)}), {"max_age_s": 20}),
    ):
        skipped = await _check(local, reply, options={"freshness": policy})
        assert not skipped.complete and not skipped.events
    limit = _listing(clocks={"fetched_at": NOW - timedelta(seconds=20)})
    assert (await _check(local, limit, options={"freshness": {"max_age_s": 20}})).complete
    for invalid in (
        {"freshness": {"require_fresh": 1}},
        {"freshness": {"verify_top_n": 6}},
        {"location": {"street": "private"}},
        {"checkout": {"profile": {"unknown": True}}},
    ):
        with pytest.raises(BadRequestError):
            await _check(local, limit, options=invalid)


@pytest.mark.req("R-GROCERY-WATCH.promotions", "R-COMPARE-GROCERY-DEALS.eligibility", "R-OFFER-FRESHNESS.observation")
async def test_subscription_needs_exact_eligibility_and_cannot_replace_ordinary_price(local):
    _saved(local, "yandex_eda", target=600)
    result = _listing(source="yandex_eda", store="store_1", pid="store_1/coffee00001", sku="")
    offer = result.offers[0]
    request = {
        "promotions_only": True,
        "unconditional_only": False,
        "checkout": {"profile": {"subscriptions": ["yandex_plus"]}},
    }
    term = DealTerms(promotion_type="subscription", subscription="yandex_plus", conditional_price_rub=550)
    for candidate in (
        DealCandidate(offer, terms=(term,), fresh=False),
        DealCandidate(offer.model_copy(update={"store_key": "store_2"}), terms=(term,)),
        DealCandidate(offer.model_copy(update={"variant_id": "b"}), terms=(term,)),
        DealCandidate(offer.model_copy(deep=True), terms=(term,)),
        DealCandidate(offer, terms=(DealTerms(conditions="plus_or_payment_method", conditional_price_rub=550),)),
    ):
        wrong = await _check(local, result, options=request, promotions=_native_lookup((candidate,)))
        assert not wrong.events and not wrong.complete
    confirmed = _native_lookup((DealCandidate(offer, terms=(term,)),))
    unknown = await _check(
        local, result, options={"promotions_only": True, "unconditional_only": False}, promotions=confirmed
    )
    assert not unknown.events
    answer = await _check(local, result, options=request, promotions=confirmed)
    assert [e.event_type for e in answer.events] == ["promotion_started"]
    event = answer.events[0]
    assert (event.current_price_rub, event.promotion_price_rub, event.conditions) == (680, 550, ("subscription",))
    assert "yandex_plus" not in answer.model_dump_json()


@pytest.mark.req("R-GROCERY-WATCH.coverage", "R-OFFER-FRESHNESS.compatibility", "R-FIXTURES")
async def test_public_age_limit_also_works_on_a_single_legacy_dispatch_without_extra_reads(local, monkeypatch):
    from globus_connector import server as globus

    _saved(local, "globus", target=660, query="кофе молотый")
    calls = []

    async def captured(url, *, label):
        calls.append(label)
        return _fixture("globus", "search_coffee_live.html").read_text(encoding="utf-8")

    monkeypatch.setattr(globus, "_fetch_page_html", captured)
    monkeypatch.setattr(globus, "_cache", TTLCache(ttl_s=60))
    monkeypatch.setattr(server, "SOURCES", {"globus": globus})
    result = await run_watchlist_scan(
        db_path=local, options={"product_id": "339373_ST", "freshness": {"max_age_s": 60}}
    )
    assert calls == ["globus_search"] and result.complete
    assert any(e.event_type == "target_price_reached" and e.current_price_rub == 645.99 for e in result.events)


@pytest.mark.req("R-GROCERY-WATCH.promotions", "R-OFFER-FRESHNESS.policy")
async def test_policy_only_reassessment_keeps_the_same_receipt_but_not_a_copied_record(local):
    from compare_connector.freshness import FreshnessPolicy
    from compare_connector.offer_flow import qualify

    _saved(local)
    reply = _listing(at=datetime.now(UTC))
    listing = reply.offers[0]
    term = DealTerms(promotion_type="direct_discount", old_price_rub=800)
    checked = await qualify(reply, policy=FreshnessPolicy(require_fresh=True), verify_offer=None)
    options = {"promotions_only": True, "freshness": {"require_fresh": True}}
    for source, accepted in [(listing.model_copy(deep=True), False), (listing, True)]:
        lookup = _native_lookup((DealCandidate(source, terms=(term,)),))
        answer = await _check(local, checked, now=datetime.now(UTC), options=options, promotions=lookup)
        assert answer.complete is accepted
        assert [e.event_type for e in answer.events] == (["promotion_started"] if accepted else [])


@pytest.mark.req("R-OFFER-FRESHNESS.observation", "R-GROCERY-WATCH.coverage")
async def test_unrelated_cache_activity_must_not_overwrite_failed_verification(local):
    _saved(local)
    cache = TTLCache(ttl_s=90)

    async def conflict(**request):
        cache.set("unrelated", 1)
        return _listing(at=datetime.now(UTC), clocks={"verification_status": "verification_failed"})

    rejected = await run_watchlist_scan(conflict, db_path=local)
    assert not rejected.complete and not rejected.events


@pytest.mark.req("R-OFFER-FRESHNESS.observation", "R-GROCERY-WATCH.transitions")
async def test_a_repeated_value_still_advances_its_individual_observation_clock(local):
    _saved(local)
    # Stock has the same earlier confirmation on both calls; price was nevertheless read twice.
    fixed_stock = NOW - timedelta(seconds=50)
    for age in (40, 10):
        clocks = {"price_observed_at": NOW - timedelta(seconds=age), "stock_observed_at": fixed_stock}
        checked = await _check(local, _listing(800, clocks=clocks))
        assert checked.complete and not checked.events
    reversed_price = _listing(650, clocks={"price_observed_at": NOW - timedelta(seconds=25)})
    rejected = await _check(local, reversed_price)
    assert not rejected.complete and not rejected.events


@pytest.mark.req("R-GROCERY-WATCH.transitions", "R-GROCERY-WATCH.coverage", "R-OFFER-FRESHNESS.observation")
@pytest.mark.parametrize("advance_stock", [False, True])
async def test_fresh_price_crosses_the_target_with_a_still_valid_stock_clock(local, advance_stock):
    _saved(local, target=630)
    now = NOW.replace(second=51)

    async def quote(price, priced, stocked):
        clocks = {"price_observed_at": NOW.replace(second=priced), "stock_observed_at": NOW.replace(second=stocked)}
        return await _check(local, _listing(price, at=max(clocks.values()), clocks=clocks), now=now)

    stock = 50 if advance_stock else 46
    first = await quote(800, 43, 43)
    drop = await quote(650, 46, 46)
    crossed = await quote(610, 50, stock)
    repeated = await quote(610, 50, stock)
    assert first.complete and not first.events
    assert drop.complete and {e.event_type for e in drop.events} == {"price_drop", "historical_low"}
    assert crossed.complete and {e.event_type for e in crossed.events} == {
        "target_price_reached",
        "price_drop",
        "historical_low",
    }
    assert all((e.previous_price_rub, e.current_price_rub) == (650, 610) for e in crossed.events)
    assert repeated.complete and not repeated.events
    for price, priced, stocked, field in (
        (600, 49, 51, "price"),
        (600, 50, 51, "price"),
        (600, 51, stock - 1, "stock"),
        (None, 51, stock, "stock"),
    ):
        rejected = await quote(price, priced, stocked)
        assert not rejected.complete and not rejected.events
        assert rejected.checks[0].warnings == [f"conflicting_{field}_observation"]


@pytest.mark.req("R-GROCERY-WATCH.transitions", "R-OFFER-FRESHNESS.observation")
async def test_fresh_stock_return_does_not_need_a_new_price_for_the_same_amount(local):
    _saved(local)
    price_time = NOW - timedelta(seconds=30)
    before = await _check(local, _listing(800, at=price_time))
    gone = await _check(local, _listing(None, at=NOW - timedelta(seconds=15)))
    assert before.complete and not before.events
    assert gone.complete and [e.event_type for e in gone.events] == ["offer_disappeared"]
    restored = _listing(800, clocks={"price_observed_at": price_time, "stock_observed_at": NOW})
    back = await _check(local, restored)
    assert back.complete and [e.event_type for e in back.events] == ["back_in_stock"]
    assert back.events[0].previous_price_rub == back.events[0].current_price_rub == 800
    repeated = await _check(local, restored)
    assert repeated.complete and not repeated.events


@pytest.mark.req("R-GROCERY-WATCH.storage", "R-GROCERY-WATCH.coverage", "R-OFFER-FRESHNESS.policy")
@pytest.mark.parametrize("edge", ["history", "writer"])
@pytest.mark.parametrize("delay", [20, 21])
async def test_watch_publication_clock_after_history_and_writer_wait(local, monkeypatch, edge, delay):
    from contextlib import contextmanager

    from compare_connector import watch_scan

    _saved(local)
    now = NOW
    history_read = False
    original = watch_scan.ScanLedger._write

    def count(path, item):
        nonlocal now, history_read
        history_read = True
        if edge == "history":
            now = NOW + timedelta(seconds=delay)
        return 1

    @contextmanager
    def delayed_write(self):
        nonlocal now
        with original(self) as connection:
            if edge == "writer" and history_read:
                now = NOW + timedelta(seconds=delay)
            yield connection

    async def search(**kwargs):
        return _listing(680, at=NOW)

    monkeypatch.setattr(watch_scan, "history_count", count)
    monkeypatch.setattr(watch_scan.ScanLedger, "_write", delayed_write)
    page = await run_watchlist_scan(search, db_path=local, clock=lambda: now, options={"freshness": {"max_age_s": 20}})
    assert history_read and now == NOW + timedelta(seconds=delay)
    assert page.complete is (delay == 20)
    assert [e.event_type for e in page.events] == (["target_price_reached"] if delay == 20 else [])
    assert (page.checks[0].last_evaluated_at is not None) is (delay == 20)
    retry = await _check(local, _listing(680, at=now), now=now)
    assert retry.complete
    assert [e.event_type for e in retry.events] == ([] if delay == 20 else ["target_price_reached"])


@pytest.mark.req("R-GROCERY-WATCH.storage", "R-OFFER-FRESHNESS.policy")
@pytest.mark.parametrize("cutoff", [20, 21])
async def test_watch_publication_clock_honors_explicit_offer_expiry(local, monkeypatch, cutoff):
    from compare_connector import watch_scan

    _saved(local)
    now = NOW

    def count(path, item):
        nonlocal now
        now = NOW + timedelta(seconds=20)
        return 1

    async def search(**kwargs):
        return _listing(680, at=NOW, clocks={"offer_expires_at": NOW + timedelta(seconds=cutoff)})

    monkeypatch.setattr(watch_scan, "history_count", count)
    page = await run_watchlist_scan(search, db_path=local, clock=lambda: now, options={"freshness": {"max_age_s": 20}})
    assert page.complete is (cutoff == 21)
    assert [e.event_type for e in page.events] == (["target_price_reached"] if cutoff == 21 else [])


@pytest.mark.req("R-GROCERY-WATCH.storage", "R-GROCERY-WATCH.coverage", "R-OFFER-FRESHNESS.policy")
@pytest.mark.parametrize("delay", [20, 21])
async def test_page_checks_the_age_of_the_first_quote_after_the_last_search(local, delay):
    _saved(local)
    _saved(local, query="Кофе запас")
    now = NOW

    async def search(**request):
        nonlocal now
        if request["query"] == "Кофе":
            return _listing(680, at=now)
        now += timedelta(seconds=delay)
        reply = _listing(790, pid="other", at=now)
        reply.query = "Кофе запас"
        reply.offers[0].title = "Кофе запас 500 г"
        return reply

    page = await run_watchlist_scan(search, db_path=local, clock=lambda: now, options={"freshness": {"max_age_s": 20}})
    assert page.checks[1].status == "checked"
    assert page.complete is (delay == 20)
    assert [e.event_type for e in page.events] == (["target_price_reached"] if delay == 20 else [])
    retry = await run_watchlist_scan(search, db_path=local, clock=lambda: now, watch_id=page.checks[0].watch_id)
    assert retry.complete
    assert [e.event_type for e in retry.events] == ([] if delay == 20 else ["target_price_reached"])


@pytest.mark.req("R-GROCERY-WATCH.coverage", "R-GROCERY-LOCATION.evidence")
@pytest.mark.parametrize("status", ["selected", "unresolved"])
async def test_an_unconfirmed_second_checkout_is_not_complete_watch_coverage(local, status):
    assert add_watch(local, query="Кофе", sources=["metro", "globus"], target_price_rub=700).ok
    first = _listing()
    second = _listing(650, source="globus", store="5011", location={"status": status})
    first.offers.extend(second.offers)
    first.total_offers += 1
    first.source_outcomes.extend(second.source_outcomes)
    first.sources_queried.append("globus")
    first.sources_ok.append("globus")
    coverage = await _check(local, first)
    assert not coverage.complete and not coverage.events
    assert "globus" in coverage.checks[0].source_errors


@pytest.mark.req("R-GROCERY-WATCH.identity", "R-GROCERY-WATCH.promotions")
def test_missing_deal_variant_does_not_prove_the_selected_sku():
    from compare_connector.deal_models import DealRequest
    from compare_connector.deals import rank_deals
    from compare_connector.watch_scan import _promo_proof

    row = _listing(sku="arabica").offers[0]
    candidate = DealCandidate(
        row,
        fresh=True,
        observed_at=NOW.isoformat(),
        terms=(DealTerms(promotion_type="direct_discount", old_price_rub=850),),
    )
    (promotion,) = rank_deals(DealRequest(sources=["metro"]), [candidate], now=NOW).promotions
    for variant in (None, "", "other"):
        assert _promo_proof(row, promotion.model_copy(update={"variant_id": variant})) is None
    assert _promo_proof(row, promotion).variant_id == "arabica"
