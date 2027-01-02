"""One source answer must remain one piece of evidence, even through a copied offer.

START_MODULE_CONTRACT
PURPOSE: Bind receipts to the correct search row, order repeat quotes by price evidence and require opt-in history.
SCOPE: Simulated typed native adapter, actual receipt/cache flow and ranking, local temporary SQLite only.
DEPENDS: compare_connector.deals, offer_flow, deal_adapters, watch_scan; mcp_core.price_history, cache, watchlist.
LINKS: M-COMPARE-DEALS; M-COMPARE-DEAL-HISTORY; R-COMPARE-GROCERY-DEALS.history; R-COMPARE-GROCERY-DEALS.ranking;
       R-COMPARE-GROCERY-DEALS.pagination; R-OFFER-FRESHNESS.observation; R-NO-FABRICATION.
KEYWORDS: late cache reply, duplicate markdown, receipt age.
END_MODULE_CONTRACT
START_MODULE_MAP
  test_metro_*: Separate contradictory single-pack evidence from confirmed quantity tiers and stock.
  test_search_* / test_rank_*: Resolve same-listing denials and repeat quotes before discount filters.
  test_transfer_*: Keep terms on their exact annotated copy; never load again or borrow another row.
  test_receipt_*: The original load, not the answer clock, controls freshness.
  test_history_*: Compare only prior eligible observations from this branch, pack and channel.
END_MODULE_MAP
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta

import pytest
from compare_connector.deal_adapters import collect_native, observe_native
from compare_connector.deal_models import DealCandidate, DealRequest, DealTerms
from compare_connector.deals import rank_deals, search_deals
from compare_connector.freshness import FreshnessPolicy, assess_freshness
from compare_connector.grocery_location import located_search
from compare_connector.identity import ProductIdentity
from compare_connector.isolation import run_isolated_source
from compare_connector.models_output import MarketOffer, OfferFreshness, SaleTerms, SourceOutcome
from compare_connector.offer_flow import observed_source
from mcp_core.cache import TTLCache
from mcp_core.grocery_location import GROCERY_CAPABILITIES, LocationEvidence
from mcp_core.price_history import PriceObservation, query_observations, record_observations
from mcp_core.watchlist import add_watch, list_watches
from metro_connector.models_output import MetroProductOut

from .test_image_url import _fixture

START = datetime(2026, 12, 1, 9, tzinfo=UTC)


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    for key in (
        "MCP_PRICE_HISTORY",
        "MCP_PRICE_HISTORY_DB",
        "MARKETPLACE_PRICE_HISTORY_DB",
        "MCP_PRICE_HISTORY_MAX_ROWS",
        "MCP_PRICE_HISTORY_MAX_DAYS",
        "COMPARE_GROCERY_LOCATION",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("MARKETPLACE_SOURCES", "@grocery")


@pytest.mark.req("R-COMPARE-GROCERY-DEALS.roles", "R-GROCERY-WATCH.promotions", "R-NO-FABRICATION", "R-FIXTURES")
@pytest.mark.parametrize("with_tier", [False, True])
async def test_metro_conflicting_sale_is_neither_a_discount_nor_a_denial(monkeypatch, with_tier):
    from compare_connector import server
    from compare_connector.watch_models import NoPromotion, WatchPromotion, WatchScanOptions
    from compare_connector.watch_scan import _native_lookup
    from metro_connector import server as metro

    payload = json.loads(_fixture("metro", "search_milk_live.json").read_text(encoding="utf-8"))
    products = payload["data"]["search"]["products"]
    milk = next(p for p in products["products"] if p["slug"] == "ekoniva-ultrapasterizovannoe-32-1l-bzmzh")
    products["products"] = [milk]

    async def replay(method, url, *, json_body):
        return 200, json.dumps(payload)

    monkeypatch.setattr(server, "SOURCES", {"metro": metro})
    monkeypatch.setattr(metro._settings, "store_id", 10)
    monkeypatch.setattr(metro, "_request_raw", replay)

    async def compare(prices):
        monkeypatch.setattr(metro, "_cache", TTLCache(ttl_s=600))
        milk["stocks"][0]["prices"] = prices
        with collect_native() as evidence:
            outcome, (offer,) = await server._run_source("metro", "молоко", 1)
            candidate = evidence[id(offer)]
        assert candidate.fresh is True and offer.in_stock is True and offer.price_rub == 80
        request = DealRequest(sources=["metro"], include_conditional=True)
        result = rank_deals(request, [candidate], now=datetime.now(UTC))
        proof = _native_lookup((candidate,))(offer, outcome, WatchScanOptions())
        return candidate, result, proof

    # Missing is_promo also has a public False default, but is not an explicit denial.
    for flags in ({}, {"is_promo": True}):
        sale, ranked, proof = await compare({"price": 80, "old_price": 100, **flags})
        assert sale.promo_denial is None and isinstance(proof, WatchPromotion)
        assert [p.promotion_price_rub for p in ranked.promotions] == [80]
    regular, ranked, proof = await compare({"price": 80, "is_promo": False})
    assert regular.promo_denial == "confirmed" and isinstance(proof, NoPromotion)
    assert not ranked.promotions

    prices = {"price": 80, "old_price": 100, "is_promo": False}
    if with_tier:
        prices.update(discount=20, online_levels=[{"count": 3, "price": 65}])
    conflict, ranked, proof = await compare(prices)
    assert conflict.promo_denial == "conflicting" and proof is None
    assert not ranked.promotions
    assert conflict.old_price_rub is None
    (alternative,) = ranked.alternatives
    assert alternative.regular_price_rub == 80 and alternative.in_stock is True
    assert alternative.promotion_price_rub is None
    if with_tier:
        assert alternative.promotion_type == "multi_buy"
        assert (alternative.min_quantity, alternative.conditional_price_rub) == (3, 65)
    else:
        assert alternative.advertised_discount_pct is None and alternative.advertised_savings_rub is None


@pytest.mark.req("R-COMPARE-GROCERY-DEALS.ranking", "R-NO-FABRICATION", "R-OFFLINE")
@pytest.mark.parametrize(
    ("case", "expected_prices"),
    [
        ("newer_denial", []),
        ("same_price_clock", []),
        ("denial_below_stock_filter", []),
        ("older_cached_denial", [80]),
        ("unclocked_cached_denial", [80]),
        ("source_only_tie", []),
        ("source_only_denial", [80]),
        ("split_stock_clock", [80]),
        ("location_mismatch", [80]),
        ("different_store", [80]),
        ("different_region", [80]),
        ("different_variant", [80]),
        ("different_flavour", [80]),
        ("different_pack", [80]),
        ("different_pack_count", [80]),
        ("missing_denial", [80]),
        ("conflicting_denial", [80]),
    ],
)
async def test_search_resolves_confirmed_promotion_denial_before_filters(case, expected_prices):
    async def run(source, topic, limit):
        discount = topic == "кофе"
        moment = START if discount else START + timedelta(minutes=1)
        store = "11" if not discount and case == "different_store" else "10"
        region = "R2" if not discount and case == "different_region" else "R1"
        outcome = SourceOutcome(
            source=source,
            status="ok",
            offers_returned=int(topic != "сыр"),
            observed_at=moment.isoformat(),
            region=region,
            location=LocationEvidence(
                capability="store_id",
                origin="connector",
                status="mismatch" if not discount and case == "location_mismatch" else "observed",
                price_scope="store",
                selected_id=store,
                region=region,
                store_keys=[store],
            ),
        )
        if topic == "сыр":
            return outcome, []
        denial = None if discount or case == "missing_denial" else "confirmed"
        if not discount and case == "conflicting_denial":
            denial = "conflicting"
        price = 80 if discount else 100
        weight = 500 if not discount and case == "different_pack" else 250
        pack = "2×125 г" if not discount and case == "different_pack_count" else f"{weight} г"
        item = MetroProductOut(
            article="123",
            quoted_store_id=int(store),
            title=f"Кофе {pack}",
            price_rub=price,
            old_price_rub=100 if discount else None,
            is_promo=discount,
            promo_denial=denial,
            price_unit="per_item",
            in_stock=True,
            weight_g=weight,
        )
        fetched = START if not discount and case == "split_stock_clock" else moment
        if not discount and case == "split_stock_clock":
            fetched -= timedelta(seconds=1)
        observed = START if not discount and case == "same_price_clock" else None
        from_cache = not discount and case in {"older_cached_denial", "unclocked_cached_denial"}
        if from_cache:
            fetched = START - timedelta(minutes=1) if case == "older_cached_denial" else None
        offer = MarketOffer(
            source=source,
            store_key=store,
            product_id=item.article,
            title=item.title,
            variant_id="b" if not discount and case == "different_variant" else "a",
            identity=ProductIdentity(
                variant_attributes={"flavour": "dark" if not discount and case == "different_flavour" else "mild"},
            ),
            sale_terms=SaleTerms(
                weight_g=weight, available=0 if not discount and case == "denial_below_stock_filter" else 5
            ),
            price_rub=price,
            price_kind="regular",
            in_stock=True,
            freshness=(
                None
                if case == "source_only_tie" or (not discount and case == "source_only_denial")
                else OfferFreshness(
                    data_origin="cache" if from_cache else "search_result",
                    cache_hit=from_cache,
                    fetched_at=fetched,
                    price_observed_at=observed,
                    stock_fetched_at=moment if case == "split_stock_clock" else None,
                )
            ),
        )
        observe_native(offer, item)
        return outcome, [offer]

    result = await search_deals(
        DealRequest(sources=["metro"], min_discount_pct=10, in_stock_only=True),
        run_source=run,
        resolve_sources=lambda sources, _: (sources, []),
        now=START + timedelta(minutes=1),
    )

    assert result.offers_considered == 2
    assert result.topics == ["кофе", "молоко", "сыр"]
    assert [row.promotion_price_rub for row in result.promotions] == expected_prices
    assert not result.alternatives


@pytest.mark.req("R-COMPARE-GROCERY-DEALS.ranking", "R-NO-FABRICATION")
@pytest.mark.parametrize("minutes", [-1, 0, 1])
def test_rank_resolves_direct_observations_in_both_orders_and_keeps_independent_tier(minutes):
    offer = MarketOffer(
        source="metro", store_key="10", product_id="123", title="Кофе 250 г", price_rub=80, in_stock=True
    )
    sale = DealCandidate(
        offer,
        observed_at=START.isoformat(),
        fresh=True,
        terms=(DealTerms(promotion_type="direct_discount", old_price_rub=100),),
    )
    denial = replace(
        sale,
        offer=offer.model_copy(update={"price_rub": 100}),
        observed_at=(START + timedelta(minutes=minutes)).isoformat(),
        promo_denial="confirmed",
        terms=(DealTerms(promotion_type="multi_buy", conditional_price_rub=65, min_quantity=3),),
    )
    request = DealRequest(sources=["metro"], include_conditional=True)
    for candidates in ([sale, denial], [denial, sale]):
        result = rank_deals(request, candidates, now=START + timedelta(minutes=1))
        assert [row.promotion_price_rub for row in result.promotions] == ([80] if minutes < 0 else [])
        assert [row.conditional_price_rub for row in result.alternatives] == [65]


@pytest.mark.req(
    "R-COMPARE-GROCERY-DEALS.ranking", "R-COMPARE-GROCERY-DEALS.pagination", "R-OFFER-FRESHNESS.observation"
)
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    ("cached_price", "fetched", "priced", "minimum", "expected"),
    [
        (610, 24, 24, None, [(650, 46)]),
        (610, 24, 24, 20, []),  # Only the superseded price would clear 20% off 800.
        (610, 50, 50, None, [(610, 50)]),
        (610, 50, 24, None, [(650, 46)]),  # A later fetch and stock observation cannot renew the price.
        (650, 24, 24, None, [(650, 46)]),  # Even identical prices must keep the newer receipt.
    ],
)
def test_rank_rediscovered_sale_by_price_evidence_before_filters(
    reverse, cached_price, fetched, priced, minimum, expected
):
    def sale(amount, loaded, observed, answered, *, cached):
        stamp = START.replace(second=loaded)
        offer = MarketOffer(
            source="globus",
            store_key="5011",
            product_id="k",
            title="Кофе 500 г",
            price_rub=amount,
            price_kind="regular",
            in_stock=True,
            sale_terms=SaleTerms(available=10),
            freshness=OfferFreshness(
                data_origin="cache" if cached else "search_result",
                cache_hit=cached,
                fetched_at=stamp,
                price_observed_at=START.replace(second=observed),
                stock_observed_at=stamp,
            ),
        )
        return DealCandidate(
            offer,
            terms=(DealTerms(promotion_type="direct_discount", old_price_rub=800),),
            observed_at=START.replace(second=answered).isoformat(),
            region="R1",
            fresh=True,
        )

    request = DealRequest(
        query="кофе",
        sources=["globus"],
        in_stock_only=True,
        freshness={"require_fresh": True, "max_age_s": 60},
        min_discount_pct=minimum,
    )
    current = sale(650, 46, 46, 46, cached=False)
    repeat = sale(cached_price, fetched, priced, 50, cached=True)
    candidates = [repeat, current] if reverse else [current, repeat]
    result = rank_deals(request, candidates, now=START.replace(second=51))
    assert [(row.promotion_price_rub, row.freshness.fetched_at.second) for row in result.promotions] == expected
    assert not result.alternatives and result.total_matches == len(expected)


@pytest.fixture
def database(tmp_path, monkeypatch):
    db = tmp_path / "private_directory" / "sample.db"
    monkeypatch.setenv("MCP_PRICE_HISTORY_DB", str(db))
    return db


@dataclass(frozen=True)
class _Item:
    """Typed listing facts, not fabricated upstream markup."""

    price_rub: float = 80
    old_price_rub: float | None = None
    card_price_rub: float | None = None


@dataclass(frozen=True)
class _Search:
    items: tuple[_Item, ...]
    store_id: int = 5011


class _Source:
    """Different native rows can agree on every ordinary MarketOffer field."""

    def __init__(self, *items: _Item):
        self.items = items
        self.loads = 0
        self.tick = 0.0
        self.cache = TTLCache(ttl_s=600, clock=lambda: self.tick)
        self.raw = []

    async def load(self):
        self.loads += 1
        return _Search(self.items)

    async def adapter(self, query, limit):
        async def native():
            return await self.cache.get_or_fetch(query, self.load)

        batch, rows = await located_search("globus", native, limit)
        for item, key in rows:
            row = MarketOffer(
                source="globus",
                store_key=key,
                product_id="same",
                title="Coffee 250 g",
                price_rub=item.price_rub,
                price_kind="regular",
                in_stock=True,
            )
            batch.append(row)
            observe_native(row, item)
        self.raw = batch
        return batch

    async def run(self, name, query, limit):
        return await observed_source(
            name, lambda: run_isolated_source(name, lambda: self.adapter(query, limit), timeout_s=2)
        )


@pytest.mark.req("R-COMPARE-GROCERY-DEALS.roles", "R-OFFER-FRESHNESS.observation", "R-OFFLINE")
async def test_transfer_exact_references_share_neither_terms_nor_duplicate_event_proofs():
    host = _Source(_Item(old_price_rub=100), _Item(card_price_rub=55))
    with collect_native() as evidence:
        outcome, offers = await host.run("globus", "Coffee", 2)
        assert outcome.status == "ok" and host.loads == 1 and len(offers) == 2
        assert offers[0] == offers[1] and offers[0] is not offers[1]
        assert all(raw.freshness is None for raw in host.raw)
        assert set(evidence) == {id(row) for row in offers}
        first, second = (evidence[id(row)] for row in offers)
        assert first.offer is offers[0] and second.offer is offers[1]
        assert first.observed_at == second.observed_at == outcome.observed_at
        assert first.region == second.region == "5011" and first.fresh is second.fresh is True
        assert first.old_price_rub == 100 and first.terms[0].conditional_price_rub is None
        assert second.old_price_rub is None and second.terms[0].conditional_price_rub == 55
        assert id(offers[1].model_copy()) not in evidence
    assert not evidence and host.loads == 1


@pytest.mark.req("R-COMPARE-GROCERY-DEALS.roles", "R-OFFER-FRESHNESS.observation", "R-OFFER-FRESHNESS.policy")
async def test_receipt_original_load_ages_on_cache_hit_without_any_extra_lookup():
    host = _Source(_Item(old_price_rub=100))
    request = DealRequest(query="Coffee", sources=["globus"])
    current = await search_deals(request, run_source=host.run)
    (sale,) = current.promotions
    assert sale.fresh is True and sale.eligibility == "eligible" and sale.old_price_rub == 100
    assert sale.savings_unknown and sale.history_status == "unknown"
    host.tick += 301
    cached = await search_deals(request, run_source=host.run)
    (stale,) = cached.alternatives
    assert not cached.promotions and stale.fresh is False and "stale_observation" in stale.reasons
    assert host.loads == 1 and stale.old_price_rub == 100 and stale.regular_price_rub == 80


async def _sample(
    day,
    price=100,
    *,
    old=None,
    card=None,
    source="globus",
    store="5011",
    region="R1",
    variant="one",
    flavour="mild",
    title="BranchLabel coffee 250 g",
    origin="search_result",
    hit=False,
    status="observed",
    count=1,
    warnings=(),
    kind="regular",
    hour=0,
    stock=True,
    price_age=0,
    stock_age=0,
    missing_clock=False,
    failed=False,
    expired=False,
    unit_rate=None,
):
    """Replay typed observations at controlled instants to test coverage without sleeping or refetching."""
    now = START + timedelta(days=day, hours=hour)
    fetched = now - timedelta(seconds=1)
    receipt = OfferFreshness(
        data_origin=origin,
        cache_hit=hit,
        fetched_at=None if missing_clock else fetched,
        cache_age_s=1 if hit else None,
        price_observed_at=fetched - timedelta(seconds=price_age) if price_age else None,
        stock_observed_at=fetched - timedelta(seconds=stock_age) if stock_age else None,
        offer_expires_at=fetched if expired else None,
    )
    item = MarketOffer(
        source=source,
        product_id="scope-test",
        variant_id=variant,
        store_key=store,
        title=title,
        identity=ProductIdentity(variant_attributes={"flavour": flavour}),
        price_rub=price,
        unit_price_rub=unit_rate,
        unit_price_unit="kg" if unit_rate else None,
        price_kind=kind,
        in_stock=stock,
        freshness=receipt,
    )
    item.freshness = assess_freshness(item, FreshnessPolicy(), now=now)
    location = LocationEvidence(
        capability=GROCERY_CAPABILITIES[source],
        origin="connector",
        status=status,
        price_scope="store",
        store_keys=[store],
        region=region,
    )
    outcome = SourceOutcome(
        source=source,
        status="ok",
        region=region,
        warnings=list(warnings),
        offers_returned=count,
        observed_at=now.isoformat(),
    ).model_copy(update={"location": location})

    async def run(name, query, limit):
        if name != source:
            return SourceOutcome(source=name, status="timeout", error_code="timeout"), []
        observe_native(item, _Item(price, old, card))
        return outcome, [item]

    request = DealRequest(
        query="coffee",
        sources=[source, "auchan"] if failed else [source],
        include_conditional=True,
        loyalty_profile={"loyalty_programs": ["globus_card"]},
    )
    return await search_deals(request, run_source=run, now=now)


@pytest.mark.req("R-COMPARE-GROCERY-DEALS.history", "R-PRICE-HISTORY.opt-in-storage")
async def test_history_explicit_opt_out_overrides_path_and_watch_setting_does_not_grant_consent(database, monkeypatch):
    monkeypatch.setenv("MCP_PRICE_HISTORY", "0")
    data = await _sample(1, 80, old=100)
    assert data.promotions[0].fresh is True and data.promotions[0].history_status == "unknown"
    monkeypatch.delenv("MCP_PRICE_HISTORY")
    monkeypatch.delenv("MCP_PRICE_HISTORY_DB")
    monkeypatch.setenv("MARKETPLACE_PRICE_HISTORY_DB", str(database))
    await _sample(2)
    assert not database.parent.exists()


@pytest.mark.req("R-COMPARE-GROCERY-DEALS.history", "R-PRICE-HISTORY.analysis", "R-PRICE-WATCHLIST.crud-and-coexist")
async def test_history_separate_prior_days_preserve_legacy_rows_and_never_apply_conditional_price(database):
    watch = add_watch(database, query="Sample coffee", target_price_rub=85, sources=["globus"])
    assert watch.ok
    legacy = [
        PriceObservation(
            source="globus",
            product_id="scope-test",
            variant_id="one",
            price_rub=999,
            in_stock=True,
            observed_at=(START - timedelta(days=i)).isoformat(),
        )
        for i in (1, 2, 3)
    ]
    assert record_observations(legacy, now=START, db_path=database) == 3
    before = query_observations("globus", "scope-test", variant_id="one", db_path=database)
    for day, amount in enumerate((100, 102, 104)):
        repeated = await _sample(day, amount, card=20)
        assert all(p.history_status == "unknown" for p in [*repeated.promotions, *repeated.alternatives])
        await _sample(day, amount, hour=1)
    data = await _sample(3, 80, old=102, card=50)
    (sale,), (restricted,) = data.promotions, data.alternatives
    assert sale.history_status == "verified" and sale.history_count == 3 and sale.history_median_rub == 102
    assert sale.historically_verified_savings_rub == 22 and sale.historically_verified_discount_pct == 21.57
    assert (
        restricted.conditional_price_rub == 50 and restricted.history_status == "unknown" and restricted.savings_unknown
    )
    assert query_observations("globus", "scope-test", variant_id="one", db_path=database) == before
    assert list_watches(database).watches == (watch.watch,)
    with closing(sqlite3.connect(database)) as db:
        rows = db.execute("SELECT * FROM grocery_deal_observations").fetchall()
        assert len(rows) == 8  # Four distinct days, ordinary and conditional channels never pooled.
        assert not any(text in repr(rows) for text in ("BranchLabel", "mild", "scope-test", "globus_card"))
        assert db.execute("SELECT COUNT(*) FROM price_observations").fetchone()[0] == 3


@pytest.mark.req("R-COMPARE-GROCERY-DEALS.history", "R-NO-FABRICATION")
@pytest.mark.parametrize(
    "other",
    [
        {"store": "5012"},
        {"region": "R2"},
        {"source": "metro"},
        {"variant": "two"},
        {"flavour": "dark"},
        {"title": "BranchLabel coffee 500 g"},
        {"title": "BranchLabel coffee 2×125 g"},
        {"origin": "api"},
    ],
)
async def test_history_does_not_mix_or_overwrite_store_source_region_channel_pack_or_variant(database, other):
    for day in range(3):
        await _sample(day)
    alternate = await _sample(3, 85, old=100, **other)
    assert alternate.promotions[0].history_status == "unknown" and alternate.promotions[0].savings_unknown
    original = await _sample(3, 80, old=100)
    assert original.promotions[0].historically_verified_discount_pct == 20
    assert original.promotions[0].history_count == 3


@pytest.mark.req("R-COMPARE-GROCERY-DEALS.history", "R-OFFER-FRESHNESS.observation", "R-NO-FABRICATION")
@pytest.mark.parametrize(
    "gap",
    [
        {"hit": True, "origin": "cache"},
        {"hit": None},
        {"missing_clock": True},
        {"price_age": 400},
        {"stock_age": 400},
        {"stock": None},
        {"stock": False},
        {"status": "mismatch"},
        {"status": "partial"},
        {"status": "selected"},
        {"store": ""},
        {"count": 5},
        {"warnings": ["incomplete_listing"]},
        {"failed": True},
        {"kind": "card"},
        {"title": "BranchLabel coffee 200–250 g"},
    ],
)
async def test_history_missing_or_degraded_proof_does_not_write_or_count(database, gap):
    await _sample(0, **gap)
    assert not database.parent.exists()
    for day in (1, 2, 3):
        await _sample(day)
    result = await _sample(4, 80, old=100, **gap)
    assert all(row.history_status == "unknown" for row in [*result.promotions, *result.alternatives])
    assert (await _sample(4, 80, old=100)).promotions[0].history_count == 3


@pytest.mark.req("R-COMPARE-GROCERY-DEALS.history", "R-PRICE-HISTORY.opt-in-storage")
async def test_history_unavailable_store_does_not_disclose_private_paths_or_break_discovery(database):
    database.mkdir(parents=True)
    result = await _sample(3, 80, old=100)
    assert result.promotions[0].history_status == "unknown" and result.promotions[0].regular_price_rub == 80
    assert any("history_unavailable" in warning for warning in result.warnings)
    assert "private_directory" not in result.model_dump_json()


@pytest.mark.req("R-COMPARE-GROCERY-DEALS.history", "R-PRICE-HISTORY.opt-in-storage", "R-NO-FABRICATION")
async def test_history_never_replaces_an_unrecognized_table_or_treats_it_as_price_evidence(database):
    database.parent.mkdir(parents=True)
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("CREATE TABLE grocery_deal_observations (foreign_value INTEGER)")
        db.execute("INSERT INTO grocery_deal_observations VALUES (42)")
    result = await _sample(3, 80, old=100)
    assert any("history_unavailable" in note for note in result.warnings)
    assert result.promotions[0].savings_unknown
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("SELECT * FROM grocery_deal_observations").fetchall() == [(42,)]


@pytest.mark.req("R-COMPARE-GROCERY-DEALS.history", "R-PRICE-HISTORY.opt-in-storage")
async def test_history_retention_and_repeated_same_day_reads_cannot_manufacture_a_baseline(database, monkeypatch):
    monkeypatch.setenv("MCP_PRICE_HISTORY_MAX_DAYS", "1")
    for day in range(4):
        for hour in (0, 1, 2):
            await _sample(day, hour=hour)
    page = await _sample(4, 75, old=100)
    assert page.promotions[0].savings_unknown and page.promotions[0].history_status == "unknown"
    assert database.is_file()
    with closing(sqlite3.connect(database)) as db:
        assert 1 <= db.execute("SELECT count(*) FROM grocery_deal_observations").fetchone()[0] <= 2


@pytest.mark.req("R-COMPARE-GROCERY-DEALS.history", "R-PRICE-HISTORY.opt-in-storage")
async def test_history_real_receipt_creates_a_wal_only_for_a_new_eligible_store(database):
    host = _Source(_Item(old_price_rub=100))
    result = await search_deals(DealRequest(query="Coffee", sources=["globus"]), run_source=host.run)
    assert host.loads == 1 and result.promotions[0].history_status == "unknown" and database.is_file()
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert db.execute("SELECT role, price_kopecks FROM grocery_deal_observations").fetchall() == [
            ("ordinary", 8000)
        ]


@pytest.mark.req("R-COMPARE-GROCERY-DEALS.history", "R-NO-FABRICATION")
async def test_history_conflicting_prices_in_one_receipt_are_not_separate_observations(database):
    host = _Source(_Item(price_rub=80), _Item(price_rub=83))
    result = await search_deals(DealRequest(query="Coffee", sources=["globus"]), run_source=host.run)
    assert host.loads == 1 and result.offers_considered == 2
    assert not database.parent.exists()


@pytest.mark.req("R-COMPARE-GROCERY-DEALS.eligibility", "R-OFFER-FRESHNESS.policy")
async def test_receipt_explicit_offer_expiry_is_a_negative_not_an_unknown(database):
    data = await _sample(3, 80, old=100, expired=True)
    assert not data.promotions and not database.parent.exists()
    (expired,) = data.alternatives
    assert expired.fresh is False and expired.eligibility == "not_eligible" and "expired" in expired.reasons


@pytest.mark.req("R-COMPARE-GROCERY-DEALS.history", "R-COMPARE-UNIT-PRICE", "R-NO-FABRICATION")
async def test_history_contradictory_unit_rate_does_not_seed_a_pack(database):
    page = await _sample(0, 80, old=100, unit_rate=99)  # 250 g at 80 RUB implies 320 RUB/kg, not 99.
    assert page.promotions[0].history_status == "unknown"
    assert not database.parent.exists()
