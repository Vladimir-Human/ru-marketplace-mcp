"""Verified listing transitions and their small, opt-in SQLite checkpoint.

START_MODULE_CONTRACT
PURPOSE: Emit only new events for a proven listing; keep independent stores and packages independent.
SCOPE: Pure decisions and short local transactions. No marketplace access, scheduler or delivery.
DEPENDS: mcp_core.watchlist, price_history, sources; Pydantic; stdlib datetime, hashlib, sqlite3.
LINKS: M-GROCERY-WATCH; R-GROCERY-WATCH.storage; R-GROCERY-WATCH.transitions; R-GROCERY-WATCH.promotions;
       R-PRICE-WATCHLIST.evaluate; R-PRICE-HISTORY; R-NO-FABRICATION.
KEYWORDS: repeated alert, temporary filters, unchanged stock, simultaneous facts.
END_MODULE_CONTRACT
START_MODULE_MAP
  Observation, Promotion, TriggerPolicy: Validated facts and opt-in thresholds. No user-supplied live price.
  _deal_events: Distinguish an announced campaign from the current scan’s eligibility and filters.
  transition: Validate individual clocks and retain target crossings independently of display filters.
  ScanLedger, scan_lease: Atomic state, final receipt check after writer acquisition, deduplication and pauses.
END_MODULE_MAP
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal, Self
from uuid import uuid4

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

from mcp_core.price_history import analyze_price_history, query_observations
from mcp_core.sources import CATEGORY_PRESETS
from mcp_core.watchlist import WatchItem, evaluate_watch

# START_BLOCK_EVIDENCE
Amount = Annotated[float, Field(ge=0.01, le=1e12, allow_inf_nan=False)]
Percent = Annotated[float, Field(gt=0, le=100, allow_inf_nan=False)]
Unit = Literal["kg", "l", "pcs"]
Condition = Literal["loyalty_card", "subscription", "first_order"]
Eligibility = Literal["eligible", "ineligible", "unknown"]
EventType = Literal[
    "target_price_reached",
    "price_drop",
    "historical_low",
    "price_increased",
    "offer_disappeared",
    "back_in_stock",
    "promotion_started",
    "promotion_improved",
    "promotion_expiring",
    "promotion_eligibility_changed",
]


class WatchGap(ValueError):
    """A fixed diagnostic code, not a marketplace message or local exception text."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, allow_inf_nan=False)


class TriggerPolicy(_Strict):
    """Thresholds apply to one scan; neither personal entitlements nor filters are stored."""

    min_drop_rub: Amount | None = None
    min_drop_pct: Percent | None = None
    max_price_rub: Amount | None = None
    suppression_s: int = Field(default=3600, ge=0, le=2_592_000)
    promotions_only: bool = False
    history_only: bool = False
    min_discount_pct: Percent | None = None
    unconditional_only: bool = True
    loyalty_cards: list[str] = Field(default_factory=list, max_length=20)
    subscriptions: list[str] = Field(default_factory=list, max_length=20)
    first_order_sources: list[str] = Field(default_factory=list, max_length=20)
    expiring_hours: int = Field(default=24, ge=1, le=168)

    @field_validator("loyalty_cards", "subscriptions", "first_order_sources")
    @classmethod
    def _sources(cls, names: list[str]) -> list[str]:
        if not set(names).issubset(CATEGORY_PRESETS["grocery"]):
            raise ValueError("entitlements require canonical grocery source names")
        return names

    def significant(self, previous: float, current: float) -> bool:
        # Compare the exact kopeck delta before rounding any percentage for display.
        delta = abs(round(previous * 100) - round(current * 100))
        pct = self.min_drop_pct or (0 if self.min_drop_rub else 5)
        return delta >= Decimal(str(self.min_drop_rub or 0)) * 100 and delta * 100 >= round(previous * 100) * Decimal(
            str(pct)
        )


class Promotion(_Strict):
    """One independently verified single-pack offer; None means no promotion evidence."""

    promotion_type: str = Field(pattern=r"^[a-z][a-z0-9_]{0,39}$")
    price_rub: Amount
    old_price_rub: Amount
    eligibility: Eligibility
    conditions: tuple[Condition, ...] = ()
    ends_at: AwareDatetime | None = None
    campaign_id: str = Field(default="", max_length=200)


class Observation(_Strict):
    """An exact fixed pack, not a price range, ambiguous match or unverified stock."""

    source: str = Field(min_length=1)
    store_key: str = Field(min_length=1)
    region: str = ""
    product_id: str = Field(min_length=1)
    variant_id: str = ""
    title: str = Field(min_length=1, max_length=300)
    brand: str = ""
    variant_evidence: str = Field(default="", max_length=4096)
    url: str = ""
    unit: Unit
    quantity: float = Field(ge=0.000001, le=1_000_000)
    in_stock: bool
    price_rub: Amount | None
    observed_at: AwareDatetime
    expires_at: AwareDatetime | None = Field(default=None, exclude=True)
    price_clock: AwareDatetime | None = None
    stock_clock: AwareDatetime | None = None
    promotion: Promotion | None = None
    promotion_checked: bool = False

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.in_stock != (self.price_rub is not None):
            raise ValueError("only confirmed in-stock listings have a price")
        if self.price_rub is not None and (
            self.price_rub != round(self.price_rub, 2) or not 0 < round(self.price_rub / self.quantity, 2) <= 1e12
        ):
            raise ValueError("invalid sale or unit amount")
        if self.unit == "pcs" and not self.quantity.is_integer():
            raise ValueError("fractional item count")
        return self

    def identity(self) -> str:
        # SKU-only grocers do not expose a separate variant ID. Keep the full label
        # and measured pack in the identity even when the native ID stays constant.
        return _digest(
            self.source,
            self.store_key,
            self.region,
            self.product_id,
            self.variant_id,
            self.title.casefold(),
            self.brand.casefold(),
            self.variant_evidence,
            self.unit,
            self.quantity,
        )


class WatchEvent(_Strict):
    """Prices and savings are per pack; target_unit describes the saved threshold."""

    event_id: str
    watch_id: int
    event_type: EventType
    source: str
    store_key: str
    region: str
    title: str
    product_id: str
    variant_id: str
    url: str
    observed_at: AwareDatetime
    in_stock: bool
    current_price_rub: float | None
    previous_price_rub: float | None
    unit_price_rub: float | None
    unit: Unit
    quantity: float
    target_price_rub: float
    target_unit: Literal["package", "kg", "l", "pcs"]
    historical_min_rub: float | None
    real_savings_rub: float | None
    promotion_type: str | None
    promotion_price_rub: float | None
    conditions: tuple[Condition, ...]
    eligibility: Eligibility | None
    ends_at: AwareDatetime | None
    confidence: Literal["matched_listing"] = "matched_listing"
    warnings: tuple[str, ...] = ("verify_before_purchase",)


class _Campaign(_Strict):
    key: str
    terms: str
    price_rub: Amount
    baseline_rub: Amount | None
    eligibility: Eligibility
    # Keep the persisted key: this campaign has qualified before, not proof of current entitlement.
    qualifying: bool
    expiry_notified: AwareDatetime | None = None


class _Receipt(_Strict):
    event_id: str
    at: AwareDatetime
    price_rub: Amount | None


class ScanState(_Strict):
    """Only opaque identity/receipt keys, thresholds already evaluated, amounts and times."""

    identity: str
    observation_key: str
    last_evaluated_at: AwareDatetime
    # Older checkpoints held only the shared instant; these fields are additive.
    price_clock: AwareDatetime | None = None
    stock_clock: AwareDatetime | None = None
    last_triggered_at: AwareDatetime | None
    in_stock: bool
    price_rub: Amount | None
    min_price_rub: Amount | None
    target_announced: bool
    campaign: _Campaign | None
    receipts: dict[EventType, _Receipt]


@dataclass(frozen=True, slots=True)
class Step:
    state: ScanState
    events: tuple[WatchEvent, ...]


def _digest(*parts: object) -> str:
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def _stamp(when: datetime) -> str:
    return when.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


# END_BLOCK_EVIDENCE
# START_BLOCK_TRANSITIONS
def _deal_events(
    item: Observation, prior: ScanState | None, rule: TriggerPolicy
) -> tuple[_Campaign | None, list[EventType], bool]:
    """Return the campaign checkpoint, events and whether savings qualify for this scan alone."""
    previous = prior.campaign if prior else None
    deal = item.promotion
    if deal is None:
        # An adapter without promotion support says nothing about the previous deal.
        return (None if item.promotion_checked else previous), [], False
    if deal.ends_at is not None and deal.ends_at <= item.observed_at:
        return None, [], False
    price = deal.price_rub
    if not item.in_stock or not item.price_rub or deal.old_price_rub <= price:
        raise WatchGap("unproven_deal")
    if deal.conditions:
        if deal.old_price_rub != item.price_rub or price >= item.price_rub:
            raise WatchGap("conditional_price_mismatch")
    elif price != item.price_rub:
        raise WatchGap("regular_price_mismatch")
    if deal.eligibility == "unknown":
        return previous, [], False
    key = _digest(deal.promotion_type, deal.campaign_id)
    terms = _digest(sorted(deal.conditions))
    same = previous if previous and previous.key == key else None
    # Keep the pre-campaign minimum, not the just-written discounted observation,
    # as a conservative baseline while this same promotion is running.
    baseline = same.baseline_rub if same else (prior.min_price_rub if prior else None)
    allowances = {
        "loyalty_card": rule.loyalty_cards,
        "subscription": rule.subscriptions,
        "first_order": rule.first_order_sources,
    }
    allowed = not deal.conditions or (
        not rule.unconditional_only and all(item.source in allowances[c] for c in deal.conditions)
    )
    reference = min(deal.old_price_rub, baseline) if rule.history_only and baseline else deal.old_price_rub
    qualifying = (
        allowed
        and deal.eligibility == "eligible"
        and (not rule.history_only or baseline is not None)
        and price < reference
        and (rule.max_price_rub is None or price <= rule.max_price_rub)
        and round((reference - price) * 100) * 100 >= round(reference * 100) * Decimal(str(rule.min_discount_pct or 0))
    )
    types: list[EventType] = []
    expiry_notified = same.expiry_notified if same else None
    if same and (same.qualifying or qualifying) and (same.eligibility != deal.eligibility or same.terms != terms):
        types.append("promotion_eligibility_changed")
    if qualifying:
        if not same or not same.qualifying:
            types.append("promotion_started")
        elif price < same.price_rub:
            types.append("promotion_improved")
        if (
            deal.ends_at
            and deal.ends_at != expiry_notified
            and deal.ends_at - item.observed_at <= timedelta(hours=rule.expiring_hours)
        ):
            types.append("promotion_expiring")
            expiry_notified = deal.ends_at
    campaign = _Campaign(
        key=key,
        terms=terms,
        price_rub=price,
        eligibility=deal.eligibility,
        baseline_rub=baseline,
        qualifying=qualifying or (same is not None and same.qualifying),
        expiry_notified=expiry_notified,
    )
    return campaign, types, qualifying


def _price_events(
    item: Observation, prior: ScanState | None, rule: TriggerPolicy, target_met: bool, new_low: bool
) -> list[EventType]:
    if rule.promotions_only:
        return []
    types: list[EventType] = []
    price = item.price_rub
    if price is None:
        return ["offer_disappeared"] if prior and prior.in_stock else []
    if rule.max_price_rub is not None and price > rule.max_price_rub:
        return []
    if prior and not prior.in_stock:
        types.append("back_in_stock")
    if target_met and not (prior and prior.target_announced):
        types.append("target_price_reached")
    if prior and prior.price_rub and rule.significant(prior.price_rub, price):
        types.append("price_drop" if prior.price_rub > price else "price_increased")
    if new_low:
        types.append("historical_low")
    return types


def _suppress(kind: EventType, previous: _Receipt | None, item: Observation, rule: TriggerPolicy, at: datetime) -> bool:
    if previous is None or at - previous.at >= timedelta(seconds=rule.suppression_s):
        return False
    if kind.startswith("promotion_"):
        # The campaign machine already distinguishes genuine changes, including another expiry.
        return False
    if previous.price_rub and item.price_rub and rule.significant(previous.price_rub, item.price_rub):
        if kind == "price_increased" and item.price_rub > previous.price_rub:
            return False
        if kind in {"historical_low", "price_drop", "target_price_reached"} and item.price_rub < previous.price_rub:
            return False
    return True


# START_CONTRACT: transition
# PURPOSE: Compute receipts and a replacement checkpoint from one confirmed observation.
# INPUTS: Legacy watch, verified pack, optional checkpoint and scan policy. Each field clock must be monotone.
# OUTPUTS: Step with new events only. Identity conflicts or conflicting simultaneous facts fail closed.
# SIDE_EFFECTS: None; no unscoped history or marketplace access. evaluate_watch uses its own wall clock
#               only for its legacy evaluated_at field, which is deliberately not used here.
def transition(watch: WatchItem, item: Observation, prior: ScanState | None, rule: TriggerPolicy) -> Step:
    if watch.sources is not None and item.source not in watch.sources:
        raise WatchGap("source_not_watched")
    identity = item.identity()
    instant = item.observed_at.astimezone(UTC)
    price_clock = (item.price_clock or instant) if item.in_stock else None
    stock_clock = item.stock_clock or instant
    snapshot = _digest(
        identity,
        item.price_rub,
        item.in_stock,
        item.promotion_checked,
        item.promotion.model_dump_json() if item.promotion else None,
    )
    if prior:
        if prior.identity != identity:
            raise WatchGap("identity_changed")
        # The earlier clock describes the joint observation. It can advance while
        # the other field goes backwards, e.g. old price plus newly fetched stock.
        previous_price_clock = prior.price_clock or prior.last_evaluated_at
        previous_stock_clock = prior.stock_clock or prior.last_evaluated_at
        if (
            price_clock
            and prior.price_rub is not None
            and (
                price_clock < previous_price_clock
                or (price_clock == previous_price_clock and item.price_rub != prior.price_rub)
            )
        ):
            raise WatchGap("conflicting_price_observation")
        if stock_clock < previous_stock_clock or (
            stock_clock == previous_stock_clock and item.in_stock != prior.in_stock
        ):
            raise WatchGap("conflicting_stock_observation")
        # The joint minimum can stay fixed while one field advances. A repeated price on a newer
        # clock can release a pending crossing; a replay of the same observation cannot.
        price_advanced = price_clock is not None and price_clock > previous_price_clock
        if instant == prior.last_evaluated_at and snapshot == prior.observation_key:
            if not price_advanced:
                refreshed = prior.model_copy(
                    update={"price_clock": price_clock or prior.price_clock, "stock_clock": stock_clock}
                )
                return Step(refreshed, ())
        elif instant <= prior.last_evaluated_at and not (
            (price_advanced and item.price_rub != prior.price_rub)
            or (stock_clock > previous_stock_clock and item.in_stock != prior.in_stock)
        ):
            raise WatchGap("conflicting_or_stale_observation")
    previous = prior.price_rub if prior else None
    minimum = prior.min_price_rub if prior else None
    price = item.price_rub
    per_unit = round(price / item.quantity, 2) if price is not None else None
    unit_target = watch.sort_by == "unit_price"
    decision = evaluate_watch(
        watch,
        current_best_rub=per_unit if unit_target else price,
        current_source=item.source,
        current_url=item.url,
        current_title=item.title,
        historical_min_rub=round(minimum / item.quantity, 2) if unit_target and minimum else minimum,
    )
    # _price_events applies the scan ceiling. Only the saved target determines whether a crossing is armed.
    target_met = "below_target" in decision.reasons
    types = _price_events(item, prior, rule, target_met, "new_all_time_low" in decision.reasons)
    campaign, promoted, qualifies_now = _deal_events(item, prior, rule)
    receipts = dict(prior.receipts) if prior else {}
    events: list[WatchEvent] = []
    for kind in [*types, *promoted]:
        # Freshness uses the oldest evidence. Deduplication and cooldown belong to the signal itself.
        if kind in {"offer_disappeared", "back_in_stock"}:
            at = stock_clock
        elif kind in promoted:
            at = instant
        else:
            at = price_clock or instant
        if _suppress(kind, receipts.get(kind), item, rule, at):
            continue
        event_id = _digest(watch.watch_id, watch.created_at_utc, identity, kind, _stamp(at), snapshot)
        receipts[kind] = _Receipt(event_id=event_id, at=at, price_rub=price)
        promo = item.promotion if kind in promoted else None
        reference = campaign.baseline_rub if promo and campaign else previous
        cost = promo.price_rub if promo else price
        savings = round(reference - cost, 2) if reference and cost and cost < reference else None
        if promo and not qualifies_now:
            savings = None
        events.append(
            WatchEvent(
                event_id=event_id,
                watch_id=watch.watch_id,
                event_type=kind,
                source=item.source,
                store_key=item.store_key,
                region=item.region,
                title=decision.current_title,
                product_id=item.product_id,
                variant_id=item.variant_id,
                url=decision.current_url,
                observed_at=instant,
                in_stock=item.in_stock,
                current_price_rub=price,
                previous_price_rub=previous,
                unit_price_rub=per_unit,
                unit=item.unit,
                quantity=item.quantity,
                target_price_rub=watch.target_price_rub,
                target_unit=item.unit if unit_target else "package",
                historical_min_rub=minimum,
                real_savings_rub=savings,
                promotion_type=promo.promotion_type if promo else None,
                promotion_price_rub=promo.price_rub if promo else None,
                conditions=promo.conditions if promo else (),
                eligibility=promo.eligibility if promo else None,
                ends_at=promo.ends_at if promo else None,
            )
        )
    state = ScanState(
        identity=identity,
        observation_key=snapshot,
        last_evaluated_at=instant,
        price_clock=price_clock or (prior.price_clock if prior else None),
        stock_clock=stock_clock,
        last_triggered_at=instant if events else (prior.last_triggered_at if prior else None),
        in_stock=item.in_stock,
        price_rub=price if price is not None else previous,
        min_price_rub=min(price, minimum) if price and minimum else price or minimum,
        # A fresh crossing suppressed inside the quiet period remains armed until
        # an eligible check actually emits it, not forever hidden behind the receipt.
        target_announced=target_met
        and (
            (prior is not None and prior.target_announced)
            or any(e.event_type == "target_price_reached" for e in events)
        ),
        campaign=campaign,
        receipts=receipts,
    )
    return Step(state, tuple(events))


# END_CONTRACT: transition
# END_BLOCK_TRANSITIONS
# START_BLOCK_CHECKPOINTS
# The legacy remover opens SQLite without foreign_keys=ON. The cleanup trigger
# therefore also works when the older CLI removes a previously scanned watch.
_MIGRATION = """
CREATE TABLE IF NOT EXISTS price_watch_scan (
    watch_id INTEGER NOT NULL, slot TEXT NOT NULL, state_json TEXT NOT NULL,
    PRIMARY KEY (watch_id, slot)
);
CREATE TRIGGER IF NOT EXISTS price_watch_scan_removed AFTER DELETE ON price_watchlist
BEGIN
    DELETE FROM price_watch_scan WHERE watch_id = OLD.id;
END;
CREATE TABLE IF NOT EXISTS price_watch_pause (
    source TEXT PRIMARY KEY, reason TEXT NOT NULL, retry_at TEXT, confirmation TEXT
);
CREATE TABLE IF NOT EXISTS price_watch_lease (
    id INTEGER PRIMARY KEY CHECK (id = 1), owner TEXT NOT NULL, expires_at TEXT NOT NULL
);
"""


@dataclass(frozen=True, slots=True)
class SourcePause:
    reason: str
    retry_at: datetime | None = None
    confirmation: str | None = None

    def __post_init__(self) -> None:
        # A damaged local row must not become arbitrary text or a new retry instruction.
        if self.reason not in {
            "challenge_required",
            "auth_missing",
            "permission_denied",
            "timeout",
            "rate_limited",
            "transport_down",
            "source_paused",
        }:
            raise WatchGap("invalid_pause")
        if self.confirmation is not None and not re.fullmatch("[0-9a-f]{32}", self.confirmation):
            raise WatchGap("invalid_pause")
        if self.retry_at is not None and self.retry_at.tzinfo is None:
            raise WatchGap("invalid_pause")
        if not self.confirmation and (
            not self.retry_at or self.reason in {"challenge_required", "auth_missing", "permission_denied"}
        ):
            raise WatchGap("invalid_pause")


def history_count(path: Path, item: Observation) -> int:
    """Read local history for context only, never as a comparable-store baseline.

    compare_prices can already have recorded the very row we are processing.
    The legacy table also lacks store and coverage evidence. Even a prior row with
    this exact SKU can only count as context, not trigger a low or validate a sale.
    """
    _, _, rows = query_observations(item.source, item.product_id, variant_id=item.variant_id, db_path=path)
    prior = [row for row in rows if row.in_stock is True and row.observed_at < _stamp(item.observed_at)]
    return analyze_price_history(prior, as_of=item.observed_at).count


def _lease_deadline() -> str:
    # The network window per watch is capped at two minutes. Recover from a killed process
    # without holding a write transaction through I/O or allowing an old owner to publish.
    return _stamp(datetime.now(UTC) + timedelta(minutes=5))


class ScanLedger:
    """One leased batch. No local transaction is left open while awaiting a source."""

    def __init__(self, conn: sqlite3.Connection, owner: str) -> None:
        self._db = conn
        self._owner = owner

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with self._db as db:
            db.execute("BEGIN IMMEDIATE")
            renewed = db.execute(
                "UPDATE price_watch_lease SET expires_at = ? WHERE id = 1 AND owner = ?",
                (_lease_deadline(), self._owner),
            )
            if renewed.rowcount != 1:
                raise WatchGap("lease_lost")
            yield db

    def pauses(self, now: datetime, confirmed: dict[str, str]) -> dict[str, SourcePause]:
        """A challenge has no timeout. Only an explicit acknowledgement of this specific pause releases it."""
        pending = {}
        with self._write() as db:
            rows = db.execute("SELECT source, reason, retry_at, confirmation FROM price_watch_pause").fetchall()
            for source, reason, retry, token in rows:
                pause = SourcePause(reason, datetime.fromisoformat(retry) if retry else None, token)
                # An acknowledgement is not permission to ignore Retry-After.
                if (token and confirmed.get(source) != token) or (pause.retry_at and now < pause.retry_at):
                    pending[source] = pause
                else:
                    db.execute("DELETE FROM price_watch_pause WHERE source = ?", (source,))
        return pending

    def pause(self, failures: dict[str, SourcePause]) -> None:
        with self._write() as db:
            db.executemany(
                "INSERT OR REPLACE INTO price_watch_pause(source,reason,retry_at,confirmation) VALUES(?,?,?,?)",
                [
                    (name, pause.reason, _stamp(pause.retry_at) if pause.retry_at else None, pause.confirmation)
                    for name, pause in failures.items()
                ],
            )

    def verify(self, watch: WatchItem) -> None:
        # Renew before every dispatch, even if many earlier checks lacked matches.
        with self._write():
            self._verify_saved(watch)

    def _verify_saved(self, watch: WatchItem) -> None:
        # list_watches intentionally clears invalid URLs in old/corrupt rows. Never
        # broaden such a stored URL watch to a free-text watch, even temporarily.
        row = self._db.execute(
            "SELECT query, target_price_rub, sources_json, sort_by, url, created_at_utc, updated_at_utc "
            "FROM price_watchlist WHERE id = ?",
            (watch.watch_id,),
        ).fetchone()
        if row is None or row != (
            watch.query,
            watch.target_price_rub,
            row[2],
            watch.sort_by,
            watch.url,
            watch.created_at_utc,
            watch.updated_at_utc,
        ):
            raise WatchGap("watch_changed")
        saved_sources = json.loads(row[2]) if row[2] is not None else None
        if saved_sources != (list(watch.sources) if watch.sources else None):
            raise WatchGap("watch_changed")

    # START_CONTRACT: accept
    # PURPOSE: Check the watch again after I/O and commit all its new event IDs with the state or none.
    # INPUTS: Complete verified evidence for one watch, policy, allowed identity scope and remaining output budget.
    # OUTPUTS: One step per listing. Ambiguity, stale evidence or overflow rolls back the entire watch.
    # SIDE_EFFECTS: A preview renews only the lease. Only final acceptance writes checkpoints and receipts.
    def accept(
        self,
        watch: WatchItem,
        items: list[Observation],
        policy: TriggerPolicy,
        *,
        multiple: bool,
        remaining_chars: int,
        commit: bool = True,
        before_commit: Callable[[], None] | None = None,
    ) -> list[Step]:
        changes: dict[str, Step] = {}
        with self._write() as db:
            self._verify_saved(watch)
            stored = dict(
                db.execute(
                    "SELECT slot, state_json FROM price_watch_scan WHERE watch_id = ? LIMIT 201", (watch.watch_id,)
                )
            )
            visited = set()
            for item in items:
                # A normal watch cannot silently jump to the next ranked variant/store.
                # Category/brand filters can widen the set, never change the receipt key.
                source = _digest(item.source) + ":"
                slot = source + _digest(item.store_key, item.product_id, item.variant_id)
                if slot in changes or (not multiple and source in visited):
                    raise WatchGap("ambiguous_listing")
                if not multiple and slot not in stored and any(key.startswith(source) for key in stored):
                    raise WatchGap("identity_changed")
                visited.add(source)
                prior = ScanState.model_validate_json(stored[slot]) if slot in stored else None
                step = transition(watch, item, prior, policy)
                for event in step.events:
                    remaining_chars -= len(json.dumps(event.model_dump(mode="json"), ensure_ascii=False)) + 2
                if remaining_chars < 0:
                    raise WatchGap("event_budget")
                changes[slot] = step
            if len(stored.keys() | changes.keys()) > 200:
                raise WatchGap("narrow_watch_scope")
            if not commit:
                return list(changes.values())
            if before_commit is not None:
                before_commit()  # Fail before writing any event ID, even if acquiring the writer took time.
            db.executemany(
                "INSERT OR REPLACE INTO price_watch_scan(watch_id, slot, state_json) VALUES (?, ?, ?)",
                [(watch.watch_id, slot, step.state.model_dump_json()) for slot, step in changes.items()],
            )
        return list(changes.values())

    # END_CONTRACT: accept


@contextmanager
def scan_lease(path: Path) -> Iterator[ScanLedger]:
    """Lease only an existing, explicitly opted-in DB; release even on cancellation."""
    owner = uuid4().hex
    uri = path.resolve().as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True, timeout=1.0)) as conn:
        conn.executescript(_MIGRATION)
        with conn:
            reserved = conn.execute(
                "INSERT INTO price_watch_lease VALUES(1, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET owner=excluded.owner, expires_at=excluded.expires_at WHERE expires_at <= ?",
                (owner, _lease_deadline(), _stamp(datetime.now(UTC))),
            )
            if reserved.rowcount != 1:
                raise WatchGap("scan_busy")
        try:
            yield ScanLedger(conn, owner)
        finally:
            with conn:
                conn.execute("DELETE FROM price_watch_lease WHERE id = 1 AND owner = ?", (owner,))


# END_BLOCK_CHECKPOINTS
