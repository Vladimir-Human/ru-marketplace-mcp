"""Domain checks for a confirmed, same-store grocery listing. No mock marketplace pages.

START_MODULE_CONTRACT
PURPOSE: Prove when price, stock and deal transitions are allowed, including re-arming.
SCOPE: Pure observations and immutable state, never marketplace access.
DEPENDS: mcp_core.grocery_watch, watchlist; datetime; pytest.
LINKS: M-GROCERY-WATCH; R-GROCERY-WATCH.transitions; R-GROCERY-WATCH.promotions.
KEYWORDS: temporary filters, duplicate alerts, quiet period.
END_MODULE_CONTRACT
START_MODULE_MAP
  test_*: Same listing across observations, explicit price basis, cooldown and promotion proof.
  test_discount_filter_*, test_price_ceiling_*: Hiding an event does not arm another start or crossing.
END_MODULE_MAP
"""

from datetime import UTC, datetime, timedelta

import pytest
from mcp_core.watchlist import WatchItem

START = datetime(2026, 12, 1, 10, tzinfo=UTC)
WATCH = WatchItem(7, "Кофе", 700, ("metro",), "price", None, "", "", "")


def _step(minute, price, previous=None, *, policy=None, promo=None, **changes):
    from mcp_core.grocery_watch import Observation, TriggerPolicy, transition

    facts = {
        "source": "metro",
        "store_key": "10",
        "product_id": "beans",
        "variant_id": "arabica",
        "title": "Кофе 500 г",
        "url": "https://online.metro-cc.ru/products/beans",
        "quantity": 0.5,
        "unit": "kg",
        "price_rub": price,
        "in_stock": price is not None,
        "observed_at": START + timedelta(minutes=minute),
        "promotion": promo,
    }
    return transition(WATCH, Observation(**(facts | changes)), previous, policy or TriggerPolicy())


def _kinds(step):
    return {event.event_type for event in step.events}


@pytest.mark.req("R-GROCERY-WATCH.transitions", "R-PRICE-WATCHLIST.evaluate")
def test_crossings_rearm_and_a_new_low_must_have_an_earlier_observation():
    reached = _step(0, 700)
    assert _kinds(reached) == {"target_price_reached"}
    first = reached.events[0]
    assert (first.watch_id, first.current_price_rub, first.target_price_rub, first.unit_price_rub) == (
        7,
        700,
        700,
        1400,
    )
    assert first.historical_min_rub is first.previous_price_rub is first.real_savings_rub is None
    assert _step(0, 700).events[0].event_id == first.event_id
    steady = _step(70, 700, reached.state)
    assert not steady.events
    assert steady.state.last_triggered_at == START
    assert steady.state.last_evaluated_at == START + timedelta(minutes=70)
    cheaper = _step(71, 620, steady.state)
    assert _kinds(cheaper) == {"historical_low", "price_drop"}
    for event in cheaper.events:
        assert (event.previous_price_rub, event.historical_min_rub, event.real_savings_rub) == (700, 700, 80)
    rise = _step(72, 800, cheaper.state)
    assert _kinds(rise) == {"price_increased"}
    back = _step(150, 700, rise.state)
    assert _kinds(back) == {"target_price_reached", "price_drop"}
    assert first.event_id not in {event.event_id for event in back.events}


@pytest.mark.req("R-GROCERY-WATCH.transitions")
def test_both_drop_thresholds_and_cooldown_allow_a_further_significant_drop():
    from mcp_core.grocery_watch import TriggerPolicy

    rule = TriggerPolicy(min_drop_rub=90, min_drop_pct=10, suppression_s=3600)
    state = _step(0, 1200, policy=rule).state
    small = _step(1, 1100, state, policy=rule)
    assert "price_drop" not in _kinds(small)
    drop = _step(2, 990, small.state, policy=rule)
    assert "price_drop" in _kinds(drop)
    bounce = _step(3, 1100, drop.state, policy=rule)
    again = _step(4, 990, bounce.state, policy=rule)
    assert not again.events
    assert "price_drop" in _kinds(_step(5, 890, again.state, policy=rule))
    assert "price_drop" not in _kinds(_step(5, 690, _step(3, 770, policy=rule).state, policy=rule))


@pytest.mark.req("R-GROCERY-WATCH.transitions", "R-GROCERY-WATCH.identity")
@pytest.mark.parametrize(
    "changed",
    [
        {"store_key": "11"},
        {"region": "R2"},
        {"product_id": "ground"},
        {"variant_id": "robusta"},
        {"quantity": 0.25},
        {"unit": "l"},
        {"title": "Кофе с ванилью 500 г"},
    ],
)
def test_older_or_rebound_prices_cannot_mutate_a_known_listing(changed):
    state = _step(3, 800).state
    with pytest.raises(ValueError):
        _step(4, 500, state, **changed)
    with pytest.raises(ValueError):
        _step(2, 500, state)
    with pytest.raises(ValueError):
        _step(3, 500, state)
    assert not _step(3, 800, state).events


@pytest.mark.req("R-GROCERY-WATCH.transitions")
def test_stock_changes_require_a_definite_transition_and_keep_the_last_priced_point():
    initial = _step(0, None)
    assert not initial.events
    stocked = _step(1, 900, initial.state)
    assert _kinds(stocked) == {"back_in_stock"}
    missing = _step(2, None, stocked.state)
    assert _kinds(missing) == {"offer_disappeared"}
    assert missing.events[0].current_price_rub is None
    assert not _step(3, None, missing.state).events
    back = _step(90, 900, missing.state)
    assert _kinds(back) == {"back_in_stock"}
    assert back.events[0].previous_price_rub == 900


@pytest.mark.req("R-GROCERY-WATCH.promotions", "R-NO-FABRICATION")
def test_verified_deal_improves_expires_and_changes_eligibility_once():
    from mcp_core.grocery_watch import Promotion, TriggerPolicy

    policy = TriggerPolicy(promotions_only=True, history_only=True, min_discount_pct=10)
    state = _step(0, 1000, policy=policy).state
    expiry = START + timedelta(hours=25)
    sale = Promotion(
        promotion_type="discount", price_rub=900, old_price_rub=1200, eligibility="eligible", ends_at=expiry
    )
    started = _step(1, 900, state, promo=sale, policy=policy)
    assert _kinds(started) == {"promotion_started"}
    assert started.events[0].real_savings_rub == 100  # Not the advertised 300.
    assert not _step(2, 900, started.state, promo=sale, policy=policy).events
    better = sale.model_copy(update={"price_rub": 750.0})
    changed = _step(61, 750, started.state, promo=better, policy=policy)
    assert _kinds(changed) == {"promotion_improved", "promotion_expiring"}
    assert not _step(62, 750, changed.state, promo=better, policy=policy).events
    lost = better.model_copy(update={"eligibility": "ineligible"})
    revoked = _step(63, 750, changed.state, promo=lost, policy=policy)
    assert _kinds(revoked) == {"promotion_eligibility_changed"}
    assert revoked.events[0].eligibility == "ineligible"
    assert not _step(64, 750, revoked.state, promo=lost, policy=policy).events


@pytest.mark.req("R-GROCERY-WATCH.promotions")
def test_promotions_need_positive_evidence_and_never_lower_shelf_price():
    from mcp_core.grocery_watch import Promotion, TriggerPolicy

    sale = Promotion(promotion_type="discount", old_price_rub=1000, price_rub=800, eligibility="eligible")
    verified = TriggerPolicy(promotions_only=True, history_only=True)
    assert not _step(0, 800, promo=sale, policy=verified).events
    assert not _step(0, 800, promo=sale.model_copy(update={"ends_at": START})).events
    assert not _step(0, 800, promo=sale.model_copy(update={"eligibility": "unknown"})).events
    assert not _step(0, 800, promo=sale, policy=TriggerPolicy(min_discount_pct=21)).events
    conditional = Promotion(
        promotion_type="discount",
        old_price_rub=800,
        price_rub=600,
        eligibility="eligible",
        conditions=("loyalty_card", "subscription", "first_order"),
    )
    assert not _step(0, 800, promo=conditional).events
    cards = TriggerPolicy(unconditional_only=False, loyalty_cards=["metro"], subscriptions=["metro"])
    assert not _step(0, 800, promo=conditional, policy=cards).events
    eligible = cards.model_copy(update={"first_order_sources": ["metro"]})
    accepted = _step(0, 800, promo=conditional, policy=eligible)
    assert _kinds(accepted) == {"promotion_started"}
    event = accepted.events[0]
    assert event.current_price_rub == 800 and event.promotion_price_rub == 600
    assert set(event.conditions) == {"loyalty_card", "subscription", "first_order"}
    assert event.real_savings_rub is None


@pytest.mark.req("R-GROCERY-WATCH.promotions")
@pytest.mark.parametrize(
    "thresholds, start",
    [((10, 21, 10), 0), ((10, 10, 10), 0), ((21, 10, 10), 1)],
)
def test_discount_filter_is_not_a_campaign_denial(thresholds, start):
    from mcp_core.grocery_watch import Promotion, TriggerPolicy

    sale = Promotion(promotion_type="discount", old_price_rub=1000, price_rub=800, eligibility="eligible")
    state = None
    emitted = []
    for index, threshold in enumerate(thresholds):
        rule = TriggerPolicy(promotions_only=True, min_discount_pct=threshold)
        step = _step(index * 70, 800, state, policy=rule, promo=sale)
        emitted.append([event.event_type for event in step.events])
        state = step.state
    assert emitted == [["promotion_started"] if i == start else [] for i in range(3)]


@pytest.mark.req("R-GROCERY-WATCH.transitions")
def test_price_ceiling_is_not_a_new_target_crossing():
    from mcp_core.grocery_watch import TriggerPolicy

    reached = _step(0, 680)
    assert _kinds(reached) == {"target_price_reached"}
    hidden = _step(70, 680, reached.state, policy=TriggerPolicy(max_price_rub=650))
    assert not hidden.events
    visible = _step(140, 680, hidden.state)
    assert not visible.events
    above = _step(210, 710, visible.state)
    assert "target_price_reached" in _kinds(_step(280, 680, above.state))


@pytest.mark.req("R-GROCERY-WATCH.transitions")
def test_a_still_valid_stock_clock_does_not_freeze_the_target_cooldown():
    from mcp_core.grocery_watch import TriggerPolicy

    rule = TriggerPolicy(suppression_s=180)

    def quote(minute, price, previous=None):
        priced = START + timedelta(minutes=minute)
        return _step(0, price, previous, policy=rule, price_clock=priced, stock_clock=START)

    first = quote(0, 690)
    above = quote(1, 710, first.state)
    quiet = quote(2, 690, above.state)
    assert _kinds(first) == {"target_price_reached"} and not quiet.events
    due = quote(3, 690, quiet.state)
    assert _kinds(due) == {"target_price_reached"}
    assert due.events[0].event_id != first.events[0].event_id
    assert not quote(3, 690, due.state).events


@pytest.mark.req("R-GROCERY-WATCH.promotions", "R-NO-FABRICATION")
def test_campaign_memory_does_not_grant_current_eligibility_or_restart_on_its_return():
    from mcp_core.grocery_watch import Promotion, TriggerPolicy

    rule = TriggerPolicy(promotions_only=True, unconditional_only=False, loyalty_cards=["metro"])
    sale = Promotion(
        promotion_type="discount",
        old_price_rub=1000,
        price_rub=800,
        eligibility="eligible",
        conditions=("loyalty_card",),
    )
    start = _step(1, 1000, _step(0, 1000).state, promo=sale, policy=rule)
    denied = sale.model_copy(update={"eligibility": "ineligible"})
    lost = _step(2, 1000, start.state, promo=denied, policy=rule)
    assert _kinds(start) == {"promotion_started"} and start.events[0].real_savings_rub == 200
    assert _kinds(lost) == {"promotion_eligibility_changed"} and lost.events[0].real_savings_rub is None
    restored = _step(3, 1000, lost.state, promo=sale, policy=rule)
    assert _kinds(restored) == {"promotion_eligibility_changed"}


@pytest.mark.req("R-GROCERY-WATCH.transitions")
def test_suppressed_crossing_is_rearmed_when_quiet_period_ends_and_kopeck_thresholds_are_exact():
    from mcp_core.grocery_watch import TriggerPolicy

    rule = TriggerPolicy(min_drop_rub=1.11, suppression_s=3600)
    first = _step(0, 690, policy=rule)
    above = _step(1, 710, first.state, policy=rule)
    below = _step(2, 690, above.state, policy=rule)
    assert "target_price_reached" not in _kinds(below)
    later = _step(61, 690, below.state, policy=rule)
    assert _kinds(later) == {"target_price_reached"}
    assert not _step(130, 690, later.state, policy=rule).events
    assert "price_drop" in _kinds(_step(131, 688.89, later.state, policy=rule))
