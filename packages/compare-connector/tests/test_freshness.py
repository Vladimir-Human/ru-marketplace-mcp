"""Offer freshness on typed domain rows; exercise the real comparison verifier offline."""
# START_MODULE_CONTRACT
# PURPOSE: Distinguish an app receipt from shop clocks, track coverage by field and bound real verification dispatch.
# SCOPE: Pure prices and typed domain records; replace only native card I/O and controlled failure paths.
# DEPENDS: pytest; mcp_core.cache; compare_connector.models_output,freshness,server,identity,isolation,decide.
# LINKS: M-COMPARE-FRESHNESS; M-OFFER-CONTEXT; R-OFFER-FRESHNESS; R-NO-FABRICATION; R-TOOL-SCHEMA.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# test_*: Legacy shape, TTL receipts, field ages, policy bounds, card validation and failure isolation.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from compare_connector import server
from compare_connector.decide import comparable_offers
from compare_connector.identity import ProductIdentity
from compare_connector.isolation import run_isolated_source
from compare_connector.models_output import MarketOffer
from mcp_core.cache import TTLCache

NOW = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
GTIN = "4006381333931"


@pytest.mark.req("R-OFFER-FRESHNESS.compatibility", "R-TOOL-SCHEMA")
def test_legacy_offer_validates_unchanged_and_serialization_declares_every_field() -> None:
    payload = {"source": "ozon", "product_id": "12345", "price_rub": 1200, "in_stock": False}
    offer = MarketOffer.model_validate(payload)
    serialized = offer.model_dump(mode="json")
    assert {key: serialized[key] for key in payload} == payload
    assert serialized["price_native"] == 1200 and serialized["freshness"] is None
    schema = MarketOffer.model_json_schema(mode="serialization")
    assert "freshness" not in schema.get("required", [])
    assert schema["properties"]["freshness"]["description"]
    fields = schema["$defs"]["OfferFreshness"]["properties"]
    annotated = MarketOffer.model_validate({**payload, "freshness": {"data_origin": "api"}})
    actual = annotated.model_dump(mode="json")["freshness"]
    assert actual["data_origin"] == "api" and actual["source_observed_at"] is None
    assert actual["verification_status"] == actual["status"] == "unknown"
    assert set(actual) == set(fields) and all(field.get("description") for field in fields.values())


@pytest.mark.req("R-OFFER-FRESHNESS.observation", "R-COMPARE-PRICE-CONTEXT.observation")
async def test_per_source_receipt_survives_wait_for_and_is_not_the_response_time() -> None:
    from compare_connector import freshness as f

    tick = 20.0
    cache: TTLCache[MarketOffer] = TTLCache(ttl_s=60, clock=lambda: tick)
    original = MarketOffer(source="lenta", product_id="1", price_rub=110, in_stock=True)
    policy = f.FreshnessPolicy(max_age_s=15, require_fresh=True)

    async def search() -> list[MarketOffer]:
        async def result() -> MarketOffer:
            return original

        return [await cache.get_or_fetch("search", result)]

    async def dispatch():
        with f.observe_offers() as obs:
            outcome, rows = await run_isolated_source("lenta", search, timeout_s=3)
        assert outcome.status == "ok" and outcome.observed_at.endswith("Z")
        return f.annotate_offers(rows, obs, policy)[0]

    first = await dispatch()
    initial = first.freshness
    assert initial.data_origin == "search_result" and initial.verification_status == "search_only"
    assert initial.status == initial.price_status == initial.stock_status == "fresh"
    assert initial.cache_hit is False and initial.cache_age_s is None
    assert initial.fetched_at is not None and initial.source_observed_at is None
    assert initial.price_observed_at is None and initial.stock_observed_at is None
    assert initial.shared_observation and not initial.price_verified and not initial.stock_verified
    assert f.recommendable(first, policy, require_stock=True)
    tick += 20
    cached = await dispatch()
    hit = cached.freshness
    assert hit.data_origin == "cache" and hit.cache_hit is True and hit.cache_age_s == 20
    assert hit.fetched_at == initial.fetched_at and hit.source_observed_at is None
    assert hit.cache_expires_at == initial.fetched_at + timedelta(seconds=60)
    assert hit.status == hit.price_status == hit.stock_status == "stale" and hit.warnings
    assert not f.recommendable(cached, policy) and original.freshness is None
    assert f.assess_freshness(cached, f.FreshnessPolicy(max_age_s=20)).status == "fresh"


@pytest.mark.req("R-OFFER-FRESHNESS.observation", "R-OFFER-FRESHNESS.policy")
def test_uncached_receipt_unknown_cache_and_missing_evidence_are_distinct() -> None:
    from compare_connector import freshness as f

    policy = f.FreshnessPolicy(require_fresh=True)
    with f.observe_offers() as obs:
        rows = [MarketOffer(price_rub=100)]
    direct = f.annotate_offers(rows, obs, policy, native_cached=False)[0].freshness
    assert direct.status == "fresh" and direct.cache_hit is False and direct.fetched_at is not None
    assert direct.source_observed_at is None and direct.stock_status == "unknown"
    for reported in (None, True):
        row = f.annotate_offers(rows, obs, policy, native_cached=reported)[0]
        data = row.freshness
        assert data.cache_hit is reported and data.cache_age_s is None
        assert data.fetched_at is None and data.source_observed_at is None and data.cache_expires_at is None
        assert data.status == data.price_status == "unknown" and data.warnings
        assert not f.recommendable(row, policy)


@pytest.mark.req("R-OFFER-FRESHNESS.observation", "R-OFFER-FRESHNESS.policy")
@pytest.mark.parametrize(
    ("evidence", "price", "stock", "status"),
    [
        ({"source_observed_at": NOW - timedelta(seconds=31)}, "stale", "stale", "stale"),
        ({"source_observed_at": NOW - timedelta(seconds=30)}, "fresh", "fresh", "fresh"),
        ({"price_observed_at": NOW - timedelta(minutes=4), "stock_observed_at": NOW}, "stale", "fresh", "stale"),
        ({"price_cache_age_s": 2, "stock_cache_age_s": 159}, "fresh", "stale", "stale"),
        ({"price_observed_at": NOW + timedelta(minutes=1)}, "unknown", "fresh", "unknown"),
        ({"cache_hit": True, "cache_age_s": None}, "unknown", "unknown", "unknown"),
        ({"cache_expires_at": NOW, "cache_hit": True, "cache_age_s": 20}, "stale", "stale", "stale"),
        ({"offer_expires_at": NOW}, "expired", "fresh", "expired"),
    ],
)
def test_age_is_field_specific_and_only_explicit_offer_end_means_expired(evidence, price, stock, status) -> None:
    from compare_connector import freshness as f

    # New local receipt is NOT proof that all upstream data is new.
    row = MarketOffer(price_rub=129, in_stock=True, freshness={"fetched_at": NOW, **evidence})
    policy = f.FreshnessPolicy(max_age_s=30, require_fresh=True)
    data = f.assess_freshness(row, policy, now=NOW)
    assert (data.price_status, data.stock_status, data.status) == (price, stock, status)
    assert data.source_observed_at == evidence.get("source_observed_at")
    assert data.price_observed_at == evidence.get("price_observed_at")
    assert data.stock_observed_at == evidence.get("stock_observed_at")
    assert data.shared_observation == (not any(key.startswith(("price_", "stock_")) for key in evidence))
    assert not data.price_verified and not data.stock_verified and not data.identity_verified
    if status != "fresh":
        assert data.warnings and not f.recommendable(row.model_copy(update={"freshness": data}), policy)


@pytest.mark.req("R-OFFER-FRESHNESS.policy")
@pytest.mark.parametrize(
    "bad",
    [
        {"max_age_s": -1},
        {"max_age_s": float("inf")},
        {"max_age_s": True},
        {"verify_top_n": 0},
        {"verify_top_n": 6},
        {"verify_top_n": True},
        {"require_fresh": "yes"},
        {"verify_before_recommendation": 1},
    ],
)
def test_invalid_policy_fails_before_dispatch(bad) -> None:
    from compare_connector import freshness as f

    with pytest.raises(ValueError):
        f.FreshnessPolicy(**bad)


@pytest.mark.req("R-OFFER-FRESHNESS.policy", "R-OFFER-FRESHNESS.compatibility")
async def test_legacy_and_default_do_not_fetch_then_only_ranked_candidates_are_checked(monkeypatch) -> None:
    from compare_connector import freshness as f

    calls = []

    async def card(source, product_id):
        calls.append(product_id)
        return {"product_id": product_id, "price_rub": int(product_id), "in_stock": True}, ""

    monkeypatch.setattr(server, "_call_card_tool", card)
    rows = [MarketOffer(source="lenta", product_id=str(p), title="milk", price_rub=p) for p in (130, 100, 120, 110)]
    rows += [
        MarketOffer(source="lenta", product_id="99", title="milk", price_rub=99, price_kind="card"),
        MarketOffer(source="lenta", product_id="98", title="milk", price_rub=98, in_stock=False),
        MarketOffer(source="lenta", product_id="97", title="milk", price_rub=97, freshness={"offer_expires_at": NOW}),
    ]
    with f.observe_offers() as obs:
        assert f.annotate_offers(rows, obs, None) is rows
    assert await f.apply_freshness_policy(rows, None, verify_offer=server.compare_verify_offer) is rows
    default = await f.apply_freshness_policy(
        rows, f.FreshnessPolicy(), verify_offer=server.compare_verify_offer, now=NOW
    )
    assert not calls and default[-1].freshness.status == "expired"
    assert not f.recommendable(default[-1], f.FreshnessPolicy())
    policy = f.FreshnessPolicy(verify_before_recommendation=True, verify_top_n=2)
    ranked = comparable_offers("milk", rows)
    result = await f.apply_freshness_policy(
        rows, policy, candidates=ranked, verify_offer=server.compare_verify_offer, timeout_s=3, now=NOW
    )
    assert calls == ["100", "110"]
    assert [o.price_rub for o in result] == [o.price_rub for o in rows]
    assert [o.product_id for o in result if f.recommendable(o, policy)] == ["100", "110"]
    assert all(o.freshness is None for o in rows[:-1])


@pytest.mark.req("R-OFFER-FRESHNESS.verification", "R-OFFER-FRESHNESS.cache")
@pytest.mark.parametrize("stock", [None, False, True])
async def test_live_card_refreshes_existing_cache_without_confusing_unknown_stock(monkeypatch, stock) -> None:
    from compare_connector import freshness as f

    # Only the native I/O seam is substituted. compare_verify_offer must choose the exact WB row.
    cache: TTLCache[dict] = TTLCache(ttl_s=90)
    cache.set("123", {"items": [{"nm_id": 123, "price_rub": 450}]})
    reads = []

    async def fetch():
        reads.append(1)
        requested = {
            "nm_id": 123,
            "price_rub": 500,
            "gtin": GTIN,
            "total_quantity": None if stock is None else int(stock),
            "in_stock": bool(stock),  # WB defaults False even when it has no quantity.
        }
        return {"items": [{"nm_id": 999, "price_rub": 1, "in_stock": True}, requested]}

    async def card(source, product_id):
        return await cache.get_or_fetch(product_id, fetch), product_id

    monkeypatch.setattr(server, "_call_card_tool", card)
    row = MarketOffer(
        source="wildberries", product_id="123", price_rub=500, in_stock=True, identity=ProductIdentity(gtin=GTIN)
    )
    policy = f.FreshnessPolicy(require_fresh=True, verify_before_recommendation=True)
    result = (await f.apply_freshness_policy([row], policy, verify_offer=server.compare_verify_offer))[0]
    info = result.freshness
    assert len(reads) == 1 and cache.get("123")["items"][1]["price_rub"] == 500
    assert info.verification_status == "card_verified" and info.data_origin == "product_card"
    assert info.verified_at == info.fetched_at and info.verified_at is not None
    assert info.price_verified and info.identity_verified and info.stock_verified is (stock is True)
    assert info.card_in_stock is stock and info.stock_status == ("unknown" if stock is None else "fresh")
    assert info.price_status == "fresh" and info.source_observed_at is None
    assert info.cache_hit is False and info.cache_expires_at == info.fetched_at + timedelta(seconds=90)
    assert result.in_stock is True and result.price_rub == result.price_native == 500
    assert f.recommendable(result, policy, require_stock=True) is (stock is True)
    if stock is False:
        assert not f.recommendable(result, policy) and info.warnings


@pytest.mark.req("R-OFFER-FRESHNESS.verification", "R-COMPARE-CONDITIONAL-PRICE.verify")
@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({"price_rub": 601}, "verification_mismatch"),
        ({"price_rub": 500.50}, "verification_mismatch"),  # existing matches tolerance is not exact equality
        ({"gtin": "5901234123457"}, "verification_mismatch"),
        ({"product_id": "321"}, "verification_mismatch"),
        ({"sku_id": "another"}, "verification_mismatch"),
        ({"price_kind": "wallet"}, "verification_failed"),
        ({"price_rub": None}, "verification_failed"),
        ({"meta": {"healthy": False}}, "verification_failed"),
        ({"meta": {"cached": True}}, "verification_failed"),
    ],
)
async def test_rejected_or_mismatched_card_cannot_rewrite_or_certify_a_quote(monkeypatch, change, expected) -> None:
    from compare_connector import freshness as f

    async def card(source, product_id):
        return {"product_id": product_id, "sku_id": "42", "price_rub": 500, "gtin": GTIN, **change}, product_id

    monkeypatch.setattr(server, "_call_card_tool", card)
    row = MarketOffer(
        source="yandex_market",
        product_id="123",
        variant_id="42",
        price_rub=500,
        in_stock=True,
        identity=ProductIdentity(gtin=GTIN),
        freshness={"fetched_at": NOW, "data_origin": "search_result"},
    )
    policy = f.FreshnessPolicy(verify_before_recommendation=True)
    result = (await f.apply_freshness_policy([row], policy, verify_offer=server.compare_verify_offer, now=NOW))[0]
    data = result.freshness
    assert data.verification_status == expected and data.verified_at is None
    assert not data.price_verified and data.warnings and not f.recommendable(result, policy)
    assert data.status != "fresh" and data.fetched_at == NOW and data.data_origin == "search_result"
    assert result.price_rub == result.price_native == 500 and result.in_stock is True


@pytest.mark.req("R-OFFER-FRESHNESS.verification")
async def test_stock_and_identity_need_real_evidence_and_the_requested_store(monkeypatch) -> None:
    from compare_connector import freshness as f

    async def card(source, product_id):
        return {"store_code": "R1", "product_id": product_id, "price_rub": 90, "in_stock": "yes"}, ""

    monkeypatch.setattr(server, "_call_card_tool", card)
    policy = f.FreshnessPolicy(verify_before_recommendation=True, verify_top_n=2)
    rows = [MarketOffer(source="magnit", store_key=s, product_id="11", price_rub=90) for s in ("R1", "R2")]
    first, other = await f.apply_freshness_policy(rows, policy, verify_offer=server.compare_verify_offer)
    assert (
        first.freshness.price_verified and not first.freshness.stock_verified and not first.freshness.identity_verified
    )
    assert first.freshness.warnings and first.freshness.card_in_stock is None
    assert other.freshness.verification_status == "verification_mismatch" and not other.freshness.price_verified
    assert not f.recommendable(other, policy)


@pytest.mark.req("R-OFFER-FRESHNESS.verification", "R-OFFER-FRESHNESS.policy")
async def test_unavailable_source_keeps_last_observation_without_leaking_text_or_retrying(caplog) -> None:
    from compare_connector import freshness as f

    calls = []

    async def offline(**kwargs):
        calls.append(kwargs["product_id_or_url"])
        raise RuntimeError("seller data must stay private")

    old = NOW - timedelta(hours=1)
    rows = [
        MarketOffer(
            source="ozon",
            product_id=pid,
            price_rub=500,
            freshness={"data_origin": "cache", "cache_hit": True, "cache_age_s": 3600, "fetched_at": old},
        )
        for pid in ("23", "24")
    ]
    policy = f.FreshnessPolicy(verify_before_recommendation=True, verify_top_n=2)
    result = await f.apply_freshness_policy(rows, policy, verify_offer=offline, now=NOW)
    assert calls == ["23"]
    data = result[0].freshness
    assert data.verification_status == "verification_failed" and data.status == data.price_status == "stale"
    assert data.warnings and data.fetched_at == old and data.cache_age_s == 3600 and result[0].price_rub == 500
    assert not any(f.recommendable(row, policy) for row in result)
    assert "seller data must stay private" not in result[0].model_dump_json() + caplog.text


@pytest.mark.req("R-OFFER-FRESHNESS.verification", "R-CACHE-AND-FAULT-ISOLATION.compare-isolation")
async def test_timeout_is_local_but_cancellation_propagates_and_restores_cache_reads() -> None:
    from compare_connector import freshness as f

    async def blocked(**kwargs):
        await asyncio.Event().wait()

    async def cancelled(**kwargs):
        raise asyncio.CancelledError

    row = MarketOffer(source="ozon", product_id="23", price_rub=500)
    policy = f.FreshnessPolicy(verify_before_recommendation=True)
    cache: TTLCache[int] = TTLCache(ttl_s=60)
    cache.set("card", 500)
    async with asyncio.timeout(3):
        result = await f.apply_freshness_policy([row], policy, verify_offer=blocked, timeout_s=0.01)
    assert result[0].freshness.verification_status == "verification_failed"
    with pytest.raises(asyncio.CancelledError):
        await f.apply_freshness_policy([row], policy, verify_offer=cancelled)
    assert cache.get("card") == 500


@pytest.mark.req("R-OFFER-FRESHNESS.observation")
def test_a_reused_payload_cannot_override_its_own_cache_hit() -> None:
    from compare_connector import freshness as f

    tick = 10.0
    cache: TTLCache[MarketOffer] = TTLCache(ttl_s=60, clock=lambda: tick)
    row = MarketOffer(price_rub=70, freshness={"cache_hit": False, "data_origin": "search_result"})
    cache.set("milk", row)
    tick += 30
    with f.observe_offers() as scope:
        cached = cache.get("milk")
    actual = f.annotate_offers([cached], scope, f.FreshnessPolicy(max_age_s=10))[0].freshness
    assert actual.cache_hit is True and actual.data_origin == "cache" and actual.cache_age_s == 30
    assert actual.status == "stale" and row.freshness.cache_hit is False


@pytest.mark.req("R-OFFER-FRESHNESS.policy", "R-OFFER-FRESHNESS.verification")
async def test_previous_confirmation_outside_this_shortlist_is_not_a_new_check(monkeypatch) -> None:
    from compare_connector import freshness as f

    async def card(source, product_id):
        return {"product_id": product_id, "price_rub": 80, "in_stock": True}, ""

    monkeypatch.setattr(server, "_call_card_tool", card)
    policy = f.FreshnessPolicy(verify_before_recommendation=True)
    old = MarketOffer(source="lenta", product_id="123", price_rub=80)
    previous = await f.apply_freshness_policy([old], policy, verify_offer=server.compare_verify_offer, now=NOW)
    assert f.recommendable(previous[0], policy)
    result = await f.apply_freshness_policy(
        previous, policy, candidates=[], verify_offer=server.compare_verify_offer, now=NOW + timedelta(seconds=1)
    )
    assert not f.recommendable(result[0], policy) and not result[0].freshness.price_verified
    assert result[0].freshness.verified_at == NOW and result[0].freshness.warnings


@pytest.mark.req("R-OFFER-FRESHNESS.verification")
@pytest.mark.parametrize(
    ("listing", "record", "matches"),
    [
        (
            {"source": "yandex_eda", "product_id": "R1/123", "store_key": "R1"},
            {"product_id": "123", "place_slug": "R1"},
            True,
        ),
        (
            {"source": "petrovich", "product_id": "123", "variant_id": "A1"},
            {"product_id": "123", "mpn": "A1"},
            True,
        ),
        ({"source": "lamoda", "product_id": "A1"}, {"sku": "B2"}, False),
        ({"source": "lenta", "product_id": "123"}, {"product_id": "456", "slug": "123"}, False),
    ],
)
async def test_card_matches_the_identifier_actually_used_by_the_adapter(monkeypatch, listing, record, matches) -> None:
    from compare_connector import freshness as f

    async def card(source, product_id):
        return {**record, "price_rub": 123}, ""

    monkeypatch.setattr(server, "_call_card_tool", card)
    policy = f.FreshnessPolicy(verify_before_recommendation=True)
    row = MarketOffer(**listing, price_rub=123)
    result = await f.apply_freshness_policy([row], policy, verify_offer=server.compare_verify_offer)
    assert result[0].freshness.price_verified is matches
    assert f.recommendable(result[0], policy) is matches


@pytest.mark.req("R-OFFER-FRESHNESS.verification", "R-OFFER-FRESHNESS.observation")
async def test_new_stock_and_exact_identity_do_not_rejuvenate_a_mismatched_old_price(monkeypatch) -> None:
    from compare_connector import freshness as f

    async def card(source, product_id):
        return {"product_id": product_id, "gtin": GTIN, "price_rub": 71, "in_stock": True}, ""

    monkeypatch.setattr(server, "_call_card_tool", card)
    policy = f.FreshnessPolicy(max_age_s=60, verify_before_recommendation=True)
    old = NOW - timedelta(minutes=15)
    row = MarketOffer(
        source="lenta",
        product_id="123",
        price_rub=70,
        identity=ProductIdentity(gtin=GTIN),
        freshness={"cache_hit": True, "cache_age_s": 900, "fetched_at": old},
    )
    checked = await f.apply_freshness_policy([row], policy, verify_offer=server.compare_verify_offer, now=NOW)
    data = checked[0].freshness
    assert data.verification_status == "verification_mismatch" and not data.price_verified
    assert data.identity_verified and data.stock_verified and data.card_in_stock is True
    assert data.price_status == "stale" and data.stock_status == "fresh" and not data.shared_observation
    assert data.fetched_at == old and data.stock_fetched_at == NOW and data.stock_observed_at is None
    assert checked[0].price_rub == 70 and checked[0].in_stock is None and not f.recommendable(checked[0], policy)


@pytest.mark.req("R-OFFER-FRESHNESS.verification", "R-OFFER-FRESHNESS.observation")
async def test_stale_shop_price_on_a_new_card_is_not_a_successful_confirmation(monkeypatch) -> None:
    from compare_connector import freshness as f

    old = NOW - timedelta(minutes=15)

    async def card(source, product_id):
        return {"product_id": product_id, "price_rub": 70, "price_observed_at": old, "in_stock": True}, ""

    monkeypatch.setattr(server, "_call_card_tool", card)
    row = MarketOffer(source="lenta", product_id="123", price_rub=70)
    policy = f.FreshnessPolicy(max_age_s=60, verify_before_recommendation=True)
    checked = await f.apply_freshness_policy([row], policy, verify_offer=server.compare_verify_offer, now=NOW)
    data = checked[0].freshness
    assert data.price_status == "stale" and data.stock_status == "fresh"
    assert not data.price_verified and data.stock_verified and not f.recommendable(checked[0], policy)
    assert data.verified_at is None and data.verification_status == "verification_failed"
    assert data.fetched_at == NOW and data.source_observed_at is None and data.price_observed_at == old


@pytest.mark.req("R-OFFER-FRESHNESS.verification", "R-OFFER-FRESHNESS.observation")
@pytest.mark.parametrize("known", [False, True])
async def test_price_only_card_never_supplies_a_new_stock_clock(monkeypatch, known) -> None:
    from compare_connector import freshness as f

    async def card(source, product_id):
        return {"product_id": product_id, "price_rub": 70}, ""

    monkeypatch.setattr(server, "_call_card_tool", card)
    old = NOW - timedelta(minutes=15)
    previous = {"cache_hit": True, "cache_age_s": 900, "fetched_at": old} if known else None
    row = MarketOffer(source="lenta", product_id="123", price_rub=70, in_stock=True, freshness=previous)
    policy = f.FreshnessPolicy(max_age_s=60, verify_before_recommendation=True)
    checked = await f.apply_freshness_policy([row], policy, verify_offer=server.compare_verify_offer, now=NOW)
    again = await f.apply_freshness_policy(checked, policy, candidates=[], now=NOW + timedelta(seconds=1))
    for offer in (checked[0], again[0]):
        data = offer.freshness
        assert data.price_status == "fresh" and data.fetched_at == NOW
        assert data.stock_status == ("stale" if known else "unknown")
        assert data.stock_fetched_at == (old if known else None)
        assert data.stock_cache_age_s == (900 if known else None)
        assert not data.stock_verified and data.stock_observed_at is None and not data.shared_observation
        assert offer.in_stock is True and not f.recommendable(offer, policy, require_stock=True)
