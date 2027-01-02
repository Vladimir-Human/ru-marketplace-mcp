"""Deal policy and grocery dispatch through the same public and typed seams as comparison.

START_MODULE_CONTRACT
PURPOSE: Require a bound Lenta condition and isolate destination, quote receipt and card evidence.
SCOPE: Pinned searches, typed card variants and pure domain rows; no external stores or real profiles.
DEPENDS: compare_connector.grocery_tools, deals, shopping, server; mcp_core.cache; FastMCP Client; pytest.
LINKS: R-COMPARE-GROCERY-DEALS.roles; R-GROCERY-LOCATION; R-OFFER-FRESHNESS; R-GROCERY-TOOLS.dispatch.
END_MODULE_CONTRACT
START_MODULE_MAP
  test_lenta_*: Native qualification survives search, but not a serialized, conflicting or altered role.
  test_location_*: Request and process targets are validated, isolated and never echoed.
  test_policy_*: Screen by real age, then recheck bounded leading rows without promoting failed ones.
END_MODULE_MAP
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from compare_connector import server, shopping
from compare_connector.adapters_grocery import _sale_terms
from compare_connector.deal_adapters import collect_native, native_terms, observe_native
from compare_connector.deal_models import DealCandidate, DealRequest, DealTerms
from compare_connector.deals import rank_deals, search_deals
from compare_connector.grocery_pricing import price_offer
from compare_connector.models_output import MarketOffer, OfferFreshness, SaleTerms, SourceOutcome
from compare_connector.promotion_rules import ShopperProfile
from fastmcp import Client
from lenta_connector import parser as lenta
from lenta_connector.models_output import LentaCardResponse, LentaProduct, LentaSearchResponse
from mcp_core.cache import TTLCache
from mcp_core.grocery_location import current_location

from .test_grocery_tools import ADVISOR, DEALS, _app, _error, _ReplayHost

PACKAGES = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 12, 15, 10, tzinfo=UTC)
VERIFY = {"verify_before_recommendation": True, "verify_top_n": 1, "require_fresh": True}
MEMBER = {"loyalty_programs": ["lenta_card"]}


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.setenv("MARKETPLACE_GROCERY_TOOLS", "1")
    monkeypatch.setenv("MARKETPLACE_SOURCES", "globus,lenta")
    monkeypatch.setenv("MCP_PRICE_HISTORY", "0")
    monkeypatch.delenv("MCP_FEEDBACK_DB", raising=False)
    monkeypatch.delenv("COMPARE_GROCERY_LOCATION", raising=False)


def _capture(name):
    return json.loads((PACKAGES / "lenta-connector/tests/fixtures" / name).read_text(encoding="utf-8"))


def _lenta(**flags):
    payload = _capture("search_milk.json")
    payload["items"][0]["prices"].update(flags)
    return LentaProduct.model_validate(lenta.parse_search(payload)["items"][0])


def _listing(item):
    return MarketOffer(
        source="lenta",
        store_key=str(item.store_id),
        product_id=item.product_id,
        title=item.title,
        price_rub=item.price_rub,
        in_stock=item.in_stock,
        sale_terms=_sale_terms(item, "lenta"),
    )


@pytest.mark.req("R-COMPARE-GROCERY-DEALS.roles", "R-GROCERY-PRICING.offer", "R-LENTA-CONNECTOR.prices", "R-FIXTURES")
def test_lenta_only_retains_membership_with_a_bound_nonpersonal_card_role():
    item = _lenta()
    offer = _listing(item)
    assert item.promotion_scope == "card" and "promotion_scope" not in item.model_dump()
    assert native_terms("lenta", item)[0].promotion_type == "unknown"  # unbound compatibility projection
    with collect_native() as evidence, shopping.scenario({"checkout": {"profile": MEMBER}}):
        shopping.retain_terms(offer, item)
        retained = evidence[id(offer)]
    assert price_offer(offer, profile=ShopperProfile(**MEMBER)).effective_price_rub == 229.99
    (price,) = retained.terms
    assert price.promotion_type == "loyalty_price" and price.loyalty_program == "lenta_card"
    assert price.conditional_price_rub == 229.99 and offer.price_rub == 284.29
    for raw, original in [
        (LentaProduct.model_validate(item.model_dump()), offer),
        (_lenta(isSubscriptionPrice=True), offer),
        (_lenta(isSubscriptionPrice=None), offer),
        (item, offer.model_copy(update={"store_key": "777"})),
        (item, offer.model_copy(update={"product_id": "99999"})),
        (item, offer.model_copy(update={"price_rub": 111.0})),
        (item, offer.model_copy(update={"variant_id": "other"})),
    ]:
        with collect_native() as other:
            observe_native(original, raw)
            assert not any(t.loyalty_program for t in other[id(original)].terms)


@pytest.mark.req("R-COMPARE-GROCERY-DEALS.eligibility", "R-OFFER-FRESHNESS.observation", "R-GROCERY-TOOLS.dispatch")
@pytest.mark.parametrize(
    ("profile", "state"), [(MEMBER, "eligible"), ({"loyalty_programs": []}, "not_eligible"), ({}, "unknown")]
)
async def test_lenta_real_dispatch_keeps_the_rate_separate_without_an_implicit_card(monkeypatch, profile, state):
    item = _lenta()
    calls = []
    cache = TTLCache(ttl_s=60)

    async def search(**kwargs):
        calls.append(kwargs["query"])
        result = LentaSearchResponse(items=[item], returned=1, region="R1")
        cache.set("sample", result)
        return result

    monkeypatch.setattr(server, "SOURCES", {"lenta": SimpleNamespace(lenta_search=search)})
    result = await search_deals(
        DealRequest(query="молоко", sources=["lenta"], include_conditional=True, loyalty_profile=profile)
    )
    assert calls == ["молоко"] and not result.promotions
    (row,) = result.alternatives
    assert row.price_role == "conditional" and row.promotion_type == "loyalty_price"
    assert row.loyalty_program == "lenta_card" and row.eligibility == state
    assert row.regular_price_rub == 284.29 and row.conditional_price_rub == 229.99 and row.savings_unknown
    assert row.freshness.fetched_at and row.freshness.cache_hit is False and not row.promotion_verified


@pytest.mark.req("R-COMPARE-GROCERY-DEALS.roles", "R-OFFER-FRESHNESS.verification", "R-FIXTURES")
@pytest.mark.parametrize("role", ["same", "subscription", "lost"])
async def test_lenta_matching_public_card_bytes_do_not_reconfirm_a_lost_or_changed_role(monkeypatch, role):
    item = _lenta()
    raw = _capture("card_milk.json")
    expected = LentaCardResponse.model_validate(lenta.parse_card(raw, product_id=item.product_id)[0])
    if role == "subscription":
        raw["prices"].update(isLoyaltyCardPrice=False, isSubscriptionPrice=True)
    card = LentaCardResponse.model_validate(lenta.parse_card(raw, product_id=item.product_id)[0])
    assert card.model_dump() == expected.model_dump()
    calls = []
    cache = TTLCache(ttl_s=120)

    async def search(**options):
        calls.append(("search", current_location().store_for("lenta")))
        response = LentaSearchResponse(items=[item], returned=1, region="R1")
        cache.set("listing", response)
        return response

    async def inspect_card(product_id_or_url, **options):
        calls.append((product_id_or_url, current_location().store_for("lenta")))
        return card if role != "lost" else card.model_dump(mode="json")

    monkeypatch.setattr(server, "SOURCES", {"lenta": SimpleNamespace(lenta_search=search, lenta_card=inspect_card)})
    async with Client(_app(server)) as client:
        result = await client.call_tool(
            DEALS,
            {
                "query": "молоко",
                "options": {
                    "include_conditional": True,
                    "sources": ["lenta"],
                    "loyalty_profile": MEMBER,
                    "location": {"stores": {"lenta": 124}},
                    "freshness": VERIFY,
                },
            },
        )
    assert calls == [("search", "124"), (item.product_id, "124")]
    assert not result.structured_content["promotions"]
    (row,) = result.structured_content["alternatives"]
    assert row["regular_price_rub"] == 284.29 and row["conditional_price_rub"] == 229.99
    assert row["promotion_verified"] is (role == "same") and row["savings_unknown"]
    assert row["eligibility"] == ("eligible" if role == "same" else "unknown")
    if role != "same":
        assert "promotion_unverified" in row["reasons"]


class _LocatedHost(_ReplayHost):
    def __init__(self):
        super().__init__()
        self.locations = []

    async def _run_source(self, source, query, limit):
        self.locations.append(("search", current_location()))
        return await super()._run_source(source, query, limit)

    async def _call_grocery_card(self, source, handle):
        self.locations.append(("internal", current_location()))
        return await super()._call_card_tool(source, handle)


@pytest.mark.req("R-GROCERY-LOCATION.routing", "R-GROCERY-LOCATION.privacy", "R-GROCERY-TOOLS.dispatch")
@pytest.mark.parametrize("name", [ADVISOR, DEALS])
async def test_location_binding_replaces_the_default_and_reaches_the_private_advisor_card(name, monkeypatch):
    host = _LocatedHost()
    monkeypatch.setenv("COMPARE_GROCERY_LOCATION", json.dumps({"stores": {"globus": 5011}}))
    before = current_location()
    options = {"sources": ["globus"]}
    async with Client(_app(host)) as client:
        first = await client.call_tool(name, {"query": "молоко", "options": options})
        assert first.structured_content and host.locations[0][1].origin == "default"
        assert all(target.store_for("globus") == "5011" for _, target in host.locations)
        assert [op for op, _ in host.locations] == (["search", "internal"] if name == ADVISOR else ["search"])
        host.locations.clear()
        override = {"lat": 3.123456, "lon": 4.654321}
        second = await client.call_tool(name, {"query": "молоко", "options": {**options, "location": override}})
        assert host.locations and all(t.coordinates == (3.123456, 4.654321) and not t.stores for _, t in host.locations)
        assert "3.123456" not in json.dumps(second.structured_content) and "4.654321" not in json.dumps(
            second.structured_content
        )
    assert current_location() is before


@pytest.mark.req("R-GROCERY-LOCATION.input", "R-GROCERY-LOCATION.privacy", "R-GROCERY-TOOLS.dispatch")
@pytest.mark.parametrize("name", [ADVISOR, DEALS])
async def test_location_invalid_default_and_explicit_target_are_private_before_io(name, monkeypatch, caplog):
    host = _LocatedHost()
    monkeypatch.setenv("COMPARE_GROCERY_LOCATION", "PRIVATE_CONTENT invalid address")
    args = {"query": "молоко", "options": {"sources": ["globus"]}}
    async with Client(_app(host)) as client:
        assert await _error(client, name, args) == "bad_request"
        monkeypatch.delenv("COMPARE_GROCERY_LOCATION")
        for target in ({"lat": 51}, {"stores": {"globus": True}}, "PRIVATE_CONTENT invalid address"):
            assert await _error(client, name, {**args, "options": {"location": target}}) == "bad_request"
    assert not host.searches and not host.cards and "PRIVATE_CONTENT" not in caplog.text


def _sale(pid="A", *, amount=80, age=10, store="5011", title="Coffee 250 g"):
    stamp = NOW - timedelta(seconds=age) if age is not None else None
    return MarketOffer(
        source="globus",
        store_key=store,
        product_id=pid,
        title=title,
        price_rub=amount,
        price_kind="regular",
        in_stock=True,
        sale_terms=SaleTerms(weight_g=250),
        freshness=OfferFreshness(
            fetched_at=stamp, data_origin="cache", cache_hit=True, cache_age_s=age, verification_status="search_only"
        ),
    )


def _direct(offer):
    return DealCandidate(
        offer, observed_at=NOW.isoformat(), terms=(DealTerms(promotion_type="direct_discount", old_price_rub=100),)
    )


@pytest.mark.req("R-OFFER-FRESHNESS.policy", "R-COMPARE-GROCERY-DEALS.ranking")
def test_policy_age_never_infers_an_observation_from_response_time_or_an_old_card():
    current, stale, unknown = (_direct(_sale(pid, age=age)) for pid, age in [("A", 10), ("B", 11), ("C", None)])
    evidence = [current, stale, unknown]
    standard = rank_deals(DealRequest(), evidence, now=NOW)
    assert {row.product_id for row in standard.promotions} == {"A", "B", "C"}
    req = DealRequest(freshness={"require_fresh": True, "max_age_s": 10})
    result = rank_deals(req, evidence, now=NOW)
    (one,) = result.promotions
    assert one.product_id == "A" and one.freshness.status == "fresh" and one.freshness.cache_age_s == 10
    assert one.freshness.fetched_at == NOW - timedelta(seconds=10) and one.observed_at == NOW.isoformat()
    assert {r.product_id: r.freshness.status for r in result.alternatives} == {"B": "stale", "C": "unknown"}
    assert not rank_deals(DealRequest(freshness=VERIFY), evidence, now=NOW).promotions
    assert current.offer.freshness.status == "unknown"  # no mutation of the original quote


@pytest.mark.req("R-GROCERY-TOOLS.dispatch", "R-OFFER-FRESHNESS.policy", "R-INPUT-TRUST")
async def test_policy_compact_wire_exposes_only_supported_keys_and_validates_before_access():
    host = _LocatedHost()
    async with Client(_app(host)) as client:
        tools = {t.name: t for t in await client.list_tools()}
        for name in (ADVISOR, DEALS):
            properties = tools[name].input_schema["properties"]
            assert set(properties) == {"query", "options"}
            assert properties["options"]["properties"]["location"] == {}
        assert tools[DEALS].input_schema["properties"]["options"]["properties"]["freshness"] == {}
        for bad in (
            {"max_age_s": -1},
            {"max_age_s": True},
            {"verify_top_n": 6},
            {"verify_top_n": 0},
            {"require_fresh": "yes"},
            {"verify_before_recommendation": 1},
            {"clock": "PRIVATE_CONTENT"},
        ):
            assert await _error(client, DEALS, {"options": {"freshness": bad}}) == "bad_request"
        assert not host.searches and not host.cards
        value = await client.call_tool(
            DEALS, {"query": "кофе", "options": {"sources": ["globus"], "freshness": {"require_fresh": True}}}
        )
        assert not value.structured_content["promotions"] and value.structured_content["alternatives"]
        assert not host.cards  # requiring an age is not consent for a card request


async def _checked(monkeypatch, offers, read_card, **filters):
    async def search(name, query, limit):
        for offer in offers:
            observe_native(offer, SimpleNamespace(price_rub=offer.price_rub, old_price_rub=100))
        return SourceOutcome(source=name, status="ok", offers_returned=len(offers), observed_at=NOW.isoformat()), offers

    monkeypatch.setattr(server, "_call_card_tool", read_card)
    options = {"freshness": VERIFY, "sort_by": "price", "query": "Coffee", "sources": ["globus"]} | filters
    return await search_deals(
        DealRequest(**options),
        run_source=search,
        resolve_sources=server._resolve_compare_sources,
        verify_offer=server.compare_verify_offer,
        now=NOW,
    )


def _card(offer, **overrides):
    return {
        "product_id": offer.product_id,
        "store_id": int(offer.store_key),
        "title": offer.title,
        "price_rub": offer.price_rub,
        "in_stock": True,
        "old_price_rub": 100.0,
        "weight_g": 250,
        **overrides,
    }, ""


@pytest.mark.req("R-OFFER-FRESHNESS.verification", "R-COMPARE-GROCERY-DEALS.ranking", "R-NO-FABRICATION")
async def test_policy_verifies_only_top_filtered_results_and_preserves_receipt(monkeypatch):
    rows = [_sale("milk", amount=1, title="Milk 250 g"), _sale("C", amount=95), _sale("B", amount=85), _sale()]
    original = [row.model_copy(deep=True) for row in rows]
    calls = []

    async def check(name, target):
        calls.append((name, target))
        return _card(rows[-1])

    data = await _checked(monkeypatch, rows, check, max_price_rub=90)
    assert calls == [("globus", "A")] and rows == original
    (checked,), (unchecked,) = data.promotions, data.alternatives
    assert checked.product_id == "A" and checked.freshness.verification_status == "card_verified"
    assert checked.freshness.price_verified and checked.freshness.stock_verified and checked.promotion_verified
    assert checked.search_freshness.cache_age_s == 10 and checked.search_freshness.fetched_at == NOW - timedelta(
        seconds=10
    )
    assert checked.observed_at == NOW.isoformat() and checked.freshness.verified_at == NOW
    assert checked.history_status == "unknown" and checked.savings_unknown  # card proof is not historical proof
    assert unchecked.product_id == "B" and not unchecked.promotion_verified and unchecked.eligibility == "unknown"
    assert not unchecked.freshness.price_verified and unchecked.freshness.cache_hit


@pytest.mark.req("R-OFFER-FRESHNESS.verification", "R-COMPARE-GROCERY-DEALS.roles", "R-NO-FABRICATION")
@pytest.mark.parametrize(
    "mutation",
    [
        {"old_price_rub": None},
        {"old_price_rub": 120},
        {"price_rub": 80.01},
        {"weight_g": 500},
        {"in_stock": False},
        {"price_kind": "card"},
        {"store_id": 5012},
        {"product_id": "other"},
        {"meta": {"cached": True}},
    ],
)
async def test_policy_matching_an_ordinary_amount_is_not_promotion_proof(monkeypatch, mutation):
    row = _sale()

    async def check(name, target):
        return _card(row, **mutation)

    result = await _checked(monkeypatch, [row], check)
    assert not result.promotions
    (failed,) = result.alternatives
    assert not failed.promotion_verified and failed.eligibility != "eligible"
    assert failed.savings_unknown and failed.old_price_rub == 100 and failed.regular_price_rub == 80
    assert failed.search_freshness.fetched_at == NOW - timedelta(seconds=10)
    assert "promotion_unverified" in failed.reasons


@pytest.mark.req("R-OFFER-FRESHNESS.verification", "R-COMPARE-GROCERY-DEALS.coverage", "R-COMPARE-BASKET.store")
async def test_policy_two_branches_with_the_same_id_are_not_the_same_quote(monkeypatch):
    first, other = _sale(), _sale(store="5012")
    calls = []

    async def check(name, target):
        calls.append(target)
        return _card(first)

    result = await _checked(monkeypatch, [first, other], check, freshness=VERIFY | {"verify_top_n": 2})
    assert calls == ["A", "A"]
    assert [p.store_key for p in result.promotions] == ["5011"]
    assert [p.store_key for p in result.alternatives] == ["5012"]
    assert not result.alternatives[0].promotion_verified


@pytest.mark.req("R-OFFER-FRESHNESS.verification", "R-COMPARE-GROCERY-DEALS.coverage")
async def test_policy_stops_failed_store_and_preserves_cancellation(monkeypatch):
    attempts = []

    async def unavailable(name, target):
        attempts.append(target)
        raise TimeoutError("PRIVATE_CONTENT")

    rows = [_sale("A"), _sale("B")]
    data = await _checked(monkeypatch, rows, unavailable, freshness=VERIFY | {"verify_top_n": 2})
    assert attempts == ["A"] and not data.promotions and len(data.alternatives) == 2
    assert "PRIVATE_CONTENT" not in data.model_dump_json()

    async def cancelled(name, target):
        raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await _checked(monkeypatch, rows, cancelled)


@pytest.mark.req("R-OFFER-FRESHNESS.verification", "R-COMPARE-GROCERY-DEALS.pagination")
async def test_policy_verifies_the_requested_page_without_changing_cursor_membership(monkeypatch):
    first, second = _sale("A"), _sale("B", amount=85)
    calls = []

    async def check(name, target):
        calls.append(target)
        return _card(first if target == "A" else second)

    page = await _checked(monkeypatch, [second, first], check, limit=1, cursor="1")
    assert calls == ["B"] and page.next_cursor is None
    assert [p.product_id for p in page.promotions] == ["B"] and not page.alternatives


@pytest.mark.req("R-OFFER-FRESHNESS.verification", "R-COMPARE-GROCERY-DEALS.roles", "R-NO-FABRICATION")
async def test_policy_ignores_a_conflicting_second_pack_measure_even_if_the_first_matches(monkeypatch):
    offer = _sale()

    async def check(name, target):
        return _card(offer, title="Coffee", volume_ml=250)

    result = await _checked(monkeypatch, [offer], check)
    assert not result.promotions and not result.alternatives[0].promotion_verified


@pytest.mark.req("R-OFFER-FRESHNESS.verification", "R-COMPARE-GROCERY-DEALS.roles", "R-NO-FABRICATION")
async def test_policy_checks_the_listing_ean_even_when_it_is_retained_only_by_the_collector(monkeypatch):
    offer = _sale()

    async def search(name, query, limit):
        observe_native(offer, SimpleNamespace(price_rub=80, old_price_rub=100, ean="4006381333931"))
        return SourceOutcome(source=name, status="ok", observed_at=NOW.isoformat(), offers_returned=1), [offer]

    async def changed(name, target):
        return _card(offer, ean="4607060503241")

    monkeypatch.setattr(server, "_call_card_tool", changed)
    request = DealRequest(query="Coffee", sources=["globus"], freshness=VERIFY)
    result = await search_deals(request, run_source=search, verify_offer=server.compare_verify_offer, now=NOW)
    assert not result.promotions and result.alternatives[0].freshness.verification_status == "verification_mismatch"


@pytest.mark.req("R-OFFER-FRESHNESS.verification", "R-COMPARE-GROCERY-DEALS.history", "R-NO-FABRICATION")
async def test_policy_does_not_persist_a_quote_contradicted_by_its_requested_card(monkeypatch, tmp_path):
    from .test_deal_evidence import _Item, _Source

    db = tmp_path / "deal.db"
    monkeypatch.delenv("MCP_PRICE_HISTORY")
    monkeypatch.setenv("MCP_PRICE_HISTORY_DB", str(db))
    host = _Source(_Item(old_price_rub=100))
    request = DealRequest(query="Coffee", sources=["globus"], freshness=VERIFY)

    async def changed(name, target):
        return _card(host.raw[0], price_rub=79)

    monkeypatch.setattr(server, "_call_card_tool", changed)
    failed = await search_deals(request, run_source=host.run, verify_offer=server.compare_verify_offer)
    assert not failed.promotions and not db.exists()

    host = _Source(_Item(old_price_rub=100))

    async def same(name, target):
        return _card(host.raw[0])

    monkeypatch.setattr(server, "_call_card_tool", same)
    checked = await search_deals(request, run_source=host.run, verify_offer=server.compare_verify_offer)
    assert checked.promotions[0].promotion_verified and db.is_file()


@pytest.mark.req("R-COMPARE-GROCERY-DEALS.roles", "R-LENTA-CONNECTOR.prices", "R-FIXTURES")
def test_lenta_do_not_transfer_a_card_badge_to_a_conflicting_pack():
    item = _lenta()
    wrong = _listing(item).model_copy(update={"sale_terms": SaleTerms(volume_ml=500)})
    with collect_native() as records:
        observe_native(wrong, item)
        assert not any(t.loyalty_program for t in records[id(wrong)].terms)


@pytest.mark.req("R-COMPARE-GROCERY-DEALS.roles", "R-OFFER-FRESHNESS.verification", "R-NO-FABRICATION")
async def test_policy_matching_total_mass_does_not_confirm_a_different_number_of_packs(monkeypatch):
    row = _sale()

    async def multi(name, target):
        return _card(row, title="Coffee 2×125 g")

    result = await _checked(monkeypatch, [row], multi)
    assert not result.promotions and not result.alternatives[0].promotion_verified


@pytest.mark.req("R-OFFER-FRESHNESS.verification", "R-COMPARE-GROCERY-DEALS.coverage")
async def test_policy_no_card_budget_for_a_quote_without_fixed_pack_proof(monkeypatch):
    row = _sale(title="Coffee").model_copy(update={"sale_terms": SaleTerms()})
    calls = []

    async def unnecessary(name, target):
        calls.append(target)
        return _card(row)

    result = await _checked(monkeypatch, [row], unnecessary)
    assert not calls and not result.promotions and result.alternatives[0].eligibility == "unknown"
