"""An explicit, bounded scan over opt-in local watches. No loop, scheduling or delivery.

START_MODULE_CONTRACT
PURPOSE: Compare saved grocery queries once; publish only newly committed, evidence-backed changes.
SCOPE: Reuse the ordinary comparison path, selection, pacing, isolation and source cooldowns.
       Never fetch a saved URL. Never infer absence from a failed, truncated or empty result.
DEPENDS: mcp_core.grocery_watch, grocery_location, offer_context, watchlist, kit, source_selection, sources;
         compare_connector.server (lazy), offer_flow, freshness, basket_lines, decide, unit_price, watch_models, watch_groups, deals.
LINKS: M-WATCH-SCAN; M-WATCH-MODELS; M-GROCERY-WATCH; M-COMPARE; R-GROCERY-WATCH.identity;
       R-GROCERY-WATCH.coverage; R-GROCERY-WATCH.promotions; R-GROCERY-WATCH.storage;
       R-GROCERY-WATCH.transitions; R-PRICE-WATCHLIST; R-READ-ONLY;
       M-COMPARE-FRESHNESS; R-OFFER-FRESHNESS.observation; R-OFFER-FRESHNESS.policy; R-OFFER-FRESHNESS.verification; R-GROCERY-LOCATION.evidence.
KEYWORDS: cancellation, unpublished events, page budget, source pauses, menu route.
END_MODULE_CONTRACT
START_MODULE_MAP
  _sources, _coverage: Authorize before dispatch. Check coverage, freshness, structured failures and pauses.
  _checkout: Require the observed store to agree with selectors, the Eda handle and any product link.
  _match, _observations: Identify one fixed pack at a proven checkout. Bind optional promotion evidence.
  _text_picks: A generic query can choose a qualifying pack, not substitute it for a different saved SKU.
  _clocks: Reassess both field clocks and any requested card confirmation, without a second card lookup.
  _native_answer: Tie a retained promotion to its exact source answer, independently of payload age.
  _fetch: Same public comparison path as compare_prices; request-scoped freshness, optional native facts.
  _Batch.collect, _Batch._remember: Persist card pauses on receipt, before a later await can cancel the scan.
  _Batch.append: Preview page capacity, then recheck age and commit receipts.
  run_watchlist_scan: Collect then publish one bounded page under a single lease.
  compare_watchlist_scan: Compact public MCP boundary; no path, prices, source replies or scheduler inputs.
END_MODULE_MAP
"""

from __future__ import annotations

import asyncio
import json
import math
import re
import sqlite3
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, Literal, Protocol
from urllib.parse import urlsplit
from uuid import uuid4

from mcp_core.errors import BadRequestError, ErrorCode, raise_tool_error
from mcp_core.grocery_location import GROCERY_CAPABILITIES, LocationEvidence, normalize_location, store_token
from mcp_core.grocery_watch import (
    Condition,
    Observation,
    ScanLedger,
    SourcePause,
    TriggerPolicy,
    WatchGap,
    history_count,
    scan_lease,
)
from mcp_core.kit import url_on_hosts
from mcp_core.offer_context import OfferContext, observe_offers
from mcp_core.redact import redact_error_text
from mcp_core.resilience import health_warnings
from mcp_core.source_selection import selected
from mcp_core.sources import BY_NAME, CATEGORY_PRESETS
from mcp_core.watchlist import WatchItem, list_watches, resolve_watchlist_db_path
from pydantic import Field

from compare_connector.basket_lines import BasketLine, _fold, _preferences, _size, quote_line
from compare_connector.deal_adapters import collect_native
from compare_connector.deal_models import DealCandidate, DealProfile, DealRequest, Promotion
from compare_connector.deals import matches_deal_query, rank_deals
from compare_connector.decide import comparable_offers
from compare_connector.freshness import annotate_offers, assess_freshness, observe_card_pauses
from compare_connector.grocery_pricing import _CARDS
from compare_connector.identity import match_product_identity
from compare_connector.models_output import CompareResponse, MarketOffer, SourceOutcome
from compare_connector.offer_flow import eligible_offer
from compare_connector.query_norm import analyze_query
from compare_connector.source_error import _source_error
from compare_connector.unit_price import (
    UNIT_PRIORITY,
    enrich_offers_unit_price,
    extract_quantities,
    strip_quantity_tokens,
    uncertain_pack_size,
)
from compare_connector.watch_groups import grouped_comparison
from compare_connector.watch_models import (
    NoPromotion,
    WatchCheck,
    WatchId,
    WatchPromotion,
    WatchScanOptions,
    WatchScanRequest,
    WatchScanResponse,
)


class PriceSearch(Protocol):
    """An injected legacy adapter without clocks must itself supply uncached, freshly dated listings."""

    async def __call__(
        self, *, query: str, sources: list[str], per_source_limit: int, in_stock_only: bool, sort_by: Literal["price"]
    ) -> CompareResponse: ...


PromotionLookup = Callable[[MarketOffer, SourceOutcome, WatchScanOptions], WatchPromotion | NoPromotion | None]
Clock = Callable[[], datetime]


@dataclass(frozen=True, slots=True)
class _Assessment:
    """One decision. Keep reference identity, the original dispatch and the dated quote distinct."""

    now: datetime
    answer: SourceOutcome
    original: MarketOffer
    dated: MarketOffer


_assessment: ContextVar[_Assessment | None] = ContextVar("watch_offer_assessment", default=None)
_GROCERY = CATEGORY_PRESETS["grocery"]
_BATCH_SIZE = 10
_MAX_AGE = timedelta(minutes=5)
_KEY = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,199}")
_EDA_HANDLE = re.compile(r"([a-zA-Z0-9][a-zA-Z0-9_-]{1,119})/([a-zA-Z0-9][a-zA-Z0-9_-]{4,80})")


def _utc() -> datetime:
    return datetime.now(UTC)


# START_BLOCK_COVERAGE
def _link(source: str, raw: str) -> str:
    # URLs are only local equality constraints and display links. Never navigate
    # them or strip a query parameter that might select a different variant.
    if not raw or len(raw) > 1000 or not url_on_hosts(raw, BY_NAME[source].page_hosts):
        return ""
    parsed = urlsplit(raw)
    # Eda uses the place in the public card link to distinguish two stores. No
    # other query, extra argument or fragment is a safe listing identifier.
    eda_place = source == "yandex_eda" and re.fullmatch(r"placeSlug=[a-zA-Z0-9][a-zA-Z0-9_-]{1,119}", parsed.query)
    if (
        parsed.scheme != "https"
        or parsed.port is not None
        or parsed.fragment
        or (parsed.query and not eda_place)
        or not parsed.path.strip("/")
        or any(c.isspace() or c == "\\" for c in raw)
        or redact_error_text(raw, max_len=1000) != raw
    ):
        return ""
    return raw.rstrip("/")


def _sources(watch: WatchItem, opts: WatchScanOptions, chosen: set[str] | None) -> list[str]:
    query = watch.query
    if (
        not 2 <= len(query) <= 200
        or not query.isprintable()
        or "://" in query
        or redact_error_text(query) != query
        or not query.strip()
        or uncertain_pack_size(query)
    ):
        raise WatchGap("unsafe_or_ambiguous_query")
    names = list(watch.sources or [s for s in _GROCERY if chosen is None or s in chosen])
    if not names or not set(names).issubset(_GROCERY) or len(set(names)) != len(names):
        raise WatchGap("unsupported_watch_sources")
    if watch.url:
        names = [s for s in names if _link(s, watch.url)]
        if len(names) != 1:
            raise WatchGap("untrusted_watch_url")
    if (opts.product_id or opts.variant_id or opts.store_key) and len(names) != 1:
        raise WatchGap("native_id_needs_one_source")
    if watch.sort_by == "unit_price" and opts.unit is None and len(extract_quantities(query)) != 1:
        raise WatchGap("unit_required")
    return names


def _timestamp(raw: str, now: datetime, started: datetime) -> datetime:
    try:
        stamp = datetime.fromisoformat(raw)
        if stamp.tzinfo is None:
            raise ValueError
        stamp = stamp.astimezone(UTC)
    except (ValueError, TypeError, OverflowError):
        raise WatchGap("missing_observation_time") from None
    if stamp > now or now - stamp > _MAX_AGE or stamp < started - timedelta(seconds=1):
        raise WatchGap("stale_observation")
    return stamp


def _deadline(now: datetime, seconds: float) -> datetime:
    try:
        return now + timedelta(seconds=seconds)
    except (OverflowError, ValueError):
        # Never turn an unrepresentably long delay into permission to retry early.
        return datetime.max.replace(tzinfo=UTC)


def _pause(outcome: SourceOutcome, now: datetime) -> SourcePause | None:
    code = outcome.error_code
    if (
        outcome.requires_user_action
        or outcome.retry_when == "after_user_confirmation"
        or code in {"challenge_required", "auth_missing", "permission_denied"}
    ):
        reason = code if code in ("auth_missing", "permission_denied") else "challenge_required"
        delay = outcome.retry_after_s or 0
        return SourcePause(reason, retry_at=_deadline(now, delay) if delay else None, confirmation=uuid4().hex)
    if (
        code in {"timeout", "transport_down", "rate_limited"}
        or outcome.status in {"blocked", "timeout", "error", "unhealthy", "not_installed"}
        or outcome.retryable_now is False
        or outcome.retry_after_s
    ):
        delay = outcome.retry_after_s or 300
        reason = code if code in {"timeout", "transport_down", "rate_limited"} else "source_paused"
        return SourcePause(reason, retry_at=_deadline(now, max(delay, 60)))
    return None


@dataclass(frozen=True, slots=True)
class _Reply:
    result: CompareResponse
    started: datetime
    direct: OfferContext | None
    uncached: bool
    legacy_adapter: bool
    promotions: PromotionLookup | None


def _coverage(reply: _Reply, query: str, names: list[str], check: WatchCheck) -> dict[str, SourceOutcome]:
    result = reply.result
    outcomes = {o.source: o for o in result.source_outcomes}
    counts = Counter(row.source for row in result.offers)
    unscoped = []
    for name in names:
        outcome = outcomes.get(name)
        if outcome is None:
            check.source_errors[name] = "missing_source"
        elif (
            outcome.status != "ok" or outcome.error_code or outcome.requires_user_action or name in check.paused_sources
        ):
            code = outcome.error_code
            check.source_errors[name] = code if code and code in set(ErrorCode) else "source_unavailable"
        elif health_warnings(outcome.warnings) or any(
            "stale" in w.casefold() or "cache_hit" in w.casefold() for w in outcome.warnings
        ):
            check.source_errors[name] = "degraded_source"
        elif counts[name] != outcome.offers_returned:
            check.source_errors[name] = "incomplete_listing"
        elif (
            GROCERY_CAPABILITIES[name].endswith("unreported") or GROCERY_CAPABILITIES[name] == "coordinates_fixed_city"
        ):
            # Some healthy catalogs never identify their priced stock node. They
            # cannot own state and must not veto independent, verified checkouts.
            # A contradictory source or a failed dispatch is still a hard gap.
            place = outcome.location
            if any(row.store_key for row in result.offers if row.source == name) or (
                place is not None
                and (
                    not isinstance(place, LocationEvidence)
                    or place.capability != GROCERY_CAPABILITIES[name]
                    or place.status not in {"unresolved", "selected"}
                    or place.price_scope != "unknown"
                    or place.store_keys
                    or place.omitted_stores
                )
            ):
                check.source_errors[name] = "location_unconfirmed"
            else:
                unscoped.append(name)
        elif (place := getattr(outcome, "location", None)) is not None and (
            not isinstance(place, LocationEvidence)
            or place.status != "observed"
            or place.price_scope != "store"
            or place.capability != GROCERY_CAPABILITIES[name]
            or place.omitted_stores
        ):
            check.source_errors[name] = "location_unconfirmed"
    expected = set(names)
    if (
        check.source_errors
        or not result.complete
        or result.query not in {query, analyze_query(query).normalized}
        or result.total_offers != len(result.offers)
        or not set(counts).issubset(expected)
        or set(outcomes) != expected
        or len(outcomes) != len(result.source_outcomes)
        or sorted(result.sources_queried) != sorted(names)
        or sorted(result.sources_ok) != sorted(names)
        or any(
            w.startswith(("partial:", "truncated:", "source_warning:", "unhealthy", "info:offers_omitted:"))
            for w in result.warnings
        )
    ):
        raise WatchGap("incomplete_comparison")
    if unscoped:
        check.warnings.append("partial_coverage: unreported checkouts excluded")
        for name in unscoped:
            check.source_errors[name] = "location_unconfirmed"
            del outcomes[name]
    return outcomes


# END_BLOCK_COVERAGE
# START_BLOCK_MATCH
def _checkout(row: MarketOffer, outcome: SourceOutcome, opts: WatchScanOptions) -> bool:
    source, key = row.source, row.store_key
    if source == "auchan":
        # Its selector is a merchant; the checkout key belongs to stock.storeId.
        if not re.fullmatch(r"[1-9][0-9]{0,11}", key):
            return False
    elif not key or store_token(source, key) != key:
        return False
    place: LocationEvidence | None = getattr(outcome, "location", None)
    if place is None:
        # Older, source-attributed adapters only supplied row keys. Never accept a
        # merchant fallback, requested slug or configured store code as evidence.
        return source in {"metro", "lenta", "globus"} and opts.location is None
    # _coverage checked the whole selected source set. A summary does not prove
    # that this particular retained listing was priced at its requested checkout.
    if key not in place.store_keys or (place.region and outcome.region and place.region != outcome.region):
        return False
    if source != "auchan" and place.selected_id and place.selected_id != key:
        return False
    if opts.location is not None:
        target = normalize_location(opts.location)
        selector = target.store_for(source)
        actual = place.selected_id if source == "auchan" else key
        if (selector and selector != actual) or (
            target.region and place.region and target.region != place.region.lower()
        ):
            return False
    if source == "yandex_eda":
        # The selector was checked against the observed store above. The handle must agree independently.
        handle = _EDA_HANDLE.fullmatch(row.product_id)
        if not handle or handle[1] != key:
            return False
        if row.url:
            parsed = urlsplit(row.url)
            return (
                parsed.query == f"placeSlug={key}"
                and re.fullmatch(r"/retail/[a-zA-Z0-9][a-zA-Z0-9_-]{1,80}/product/" + re.escape(handle[2]), parsed.path)
                is not None
            )
    return True


def _match(
    watch: WatchItem,
    opts: WatchScanOptions,
    line: BasketLine,
    row: MarketOffer,
    outcome: SourceOutcome,
) -> bool:
    if row.source != "yandex_eda" and not _KEY.fullmatch(row.product_id):
        return False
    if row.variant_id and not _KEY.fullmatch(row.variant_id):
        return False
    if outcome.region and not _KEY.fullmatch(outcome.region):
        return False
    if any(redact_error_text(key) != key for key in (row.product_id, row.variant_id, row.store_key, outcome.region)):
        return False
    if any(
        expected is not None and actual != expected
        for actual, expected in (
            (row.product_id, opts.product_id),
            (row.variant_id, opts.variant_id),
            (row.store_key, opts.store_key),
            (outcome.region, opts.region),
        )
    ):
        return False
    if not _checkout(row, outcome, opts):
        return False
    if row.url and not _link(row.source, row.url):
        return False
    if watch.url and _link(row.source, row.url) != _link(row.source, watch.url):
        return False
    if opts.category and _fold(opts.category) != _fold(row.sale_terms.category):
        return False
    if (
        not row.title.strip()
        or not row.title.isprintable()
        or redact_error_text(row.title, max_len=300) != row.title
        or row.sale_terms.basis != "pack"
        or uncertain_pack_size(row.title)
    ):
        return False
    size = _size(row)
    if size is None or not matches_deal_query(watch.query, row) or _preferences(line, row, size) is None:
        return False
    unit, count = size
    if opts.unit and opts.unit != unit:
        return False
    for label in (watch.query, row.title):
        measures = extract_quantities(label)
        if measures and (len(measures) != 1 or unit not in measures or not math.isclose(measures[unit], float(count))):
            return False
    return True


def _variant_evidence(row: MarketOffer) -> str:
    identities = [row.identity]
    if row.evidence:
        if match_product_identity(row.identity, row.evidence.identity).status == "mismatch":
            raise WatchGap("identity_mismatch")
        identities.append(row.evidence.identity)
    for identity in identities:
        if (
            (identity.source and identity.source != row.source)
            or (identity.native_product_id and identity.native_product_id != row.product_id)
            or (identity.brand and row.brand and _fold(identity.brand) != _fold(row.brand))
        ):
            raise WatchGap("identity_mismatch")
    # Keep variant attributes (e.g. flavour) in the digest even for a source
    # that reports no separate variant_id. No raw metadata is stored on disk.
    parts = [i.model_dump(exclude_defaults=True) for i in identities]
    return json.dumps([row.seller, *filter(bool, parts)], ensure_ascii=False, sort_keys=True)


def _oldest(*clocks: datetime | None) -> datetime:
    stamps = [t.astimezone(UTC) for t in clocks if t is not None]
    if not stamps:
        raise WatchGap("missing_observation_time")
    return min(stamps)


def _clocks(
    row: MarketOffer, outcome: SourceOutcome, reply: _Reply, opts: WatchScanOptions, now: datetime
) -> tuple[datetime | None, datetime, MarketOffer]:
    """Reassess after ranking and after any requested card reads. Never promote response time to offer age."""
    policy = opts.policy
    if row.freshness is None and reply.legacy_adapter and getattr(outcome, "location", None) is None:
        # The original Python callback contract is an explicitly fresh supplier,
        # not the public comparison. It cannot satisfy a requested age or card policy.
        moment = _timestamp(outcome.observed_at, now, reply.started)
        return (moment if row.in_stock else None), moment, row
    original = row.freshness
    if reply.direct and (
        original is None
        or (
            reply.uncached
            and original.data_origin == "search_result"
            and original.verification_status == "search_only"
            and original.fetched_at is None
            and original.cache_hit is None
        )
    ):
        # A single legacy dispatch can supply a TTL receipt directly. The explicit
        # native no-cache path has no TTL lookup; use only its measured live scope.
        [row] = annotate_offers([row], reply.direct, policy, native_cached=False if reply.uncached else None, now=now)
    facts = assess_freshness(row, policy, now=now)
    if (
        facts.verification_status in {"verification_mismatch", "verification_failed"}
        or facts.status in {"expired", "stale"}
        or facts.stock_status != "fresh"
        or (facts.card_in_stock is not None and facts.card_in_stock != row.in_stock)
    ):
        raise WatchGap("stock_or_price_unconfirmed")
    if (facts.cache_hit or facts.data_origin == "cache") and (not facts.fetched_at or facts.fetched_at < reply.started):
        raise WatchGap("preexisting_cache")
    if (policy.verify_before_recommendation or facts.verification_status == "card_verified") and not (
        facts.identity_verified
        and facts.verification_status == "card_verified"
        and facts.price_verified
        and facts.stock_verified
    ):
        raise WatchGap("card_unconfirmed")
    stock = _oldest(facts.stock_fetched_at or facts.fetched_at, facts.stock_observed_at or facts.source_observed_at)
    if row.in_stock is False:
        return None, stock, row  # Explicit current unavailability; the missing price is never zero.
    dated = row.model_copy(update={"freshness": facts})
    if facts.price_status != "fresh" or not eligible_offer(dated, policy, in_stock_only=True):
        raise WatchGap("price_unconfirmed")
    price = _oldest(facts.fetched_at, facts.price_observed_at or facts.source_observed_at)
    return price, stock, dated


def _verified(
    row: MarketOffer,
    outcome: SourceOutcome,
    reply: _Reply,
    opts: WatchScanOptions,
    now: datetime,
) -> Observation:
    price_clock, stock_clock, assessed = _clocks(row, outcome, reply, opts, now)
    observed = _oldest(price_clock, stock_clock)
    evidence = row.evidence
    if evidence:
        if (
            (evidence.source and evidence.source != row.source)
            or (evidence.native_id and evidence.native_id != row.product_id)
            or evidence.currency != row.currency
            or (evidence.availability and evidence.availability != ("in_stock" if row.in_stock else "out_of_stock"))
            or "cache" in evidence.route.casefold()
        ):
            raise WatchGap("conflicting_offer_evidence")
        if evidence.observed_at:
            native = _timestamp(evidence.observed_at, now, now - _MAX_AGE)
            if (now - native).total_seconds() > opts.policy.max_age_s:
                raise WatchGap("stale_observation")
            price_clock = min(price_clock, native) if price_clock else None
            stock_clock = min(stock_clock, native)
            observed = min(native, observed)
    if row.currency != "rub" or row.price_kind not in (None, "", "regular") or row.in_stock is None:
        raise WatchGap("price_or_stock_unconfirmed")
    if row.in_stock and row.price_native is not None and row.price_native != row.price_rub:
        raise WatchGap("conflicting_shelf_price")
    size = _size(row)
    if size is None:
        raise WatchGap("pack_unknown")
    unit = next((u for u in UNIT_PRIORITY if u == size[0]), None)
    if unit is None:
        raise WatchGap("unit_unknown")
    quantity = size[1]
    if (
        row.unit_price_rub is not None
        and row.price_rub is not None
        and (round(row.price_rub / float(quantity), 2) != row.unit_price_rub)
    ):
        raise WatchGap("conflicting_unit_price")
    variant = _variant_evidence(row)
    # A promotion proof must be for this observation, not the later response envelope.
    dated = outcome.model_copy(update={"observed_at": observed.isoformat()})
    # Assess both the ordinary quote and its promotion at this same decision instant. The receipt is
    # from the shop and cannot act as a clock; external three-argument readers keep their contract.
    stamp = _assessment.set(_Assessment(now, outcome, row, assessed))
    try:
        proof = reply.promotions(row, dated, opts) if row.in_stock and reply.promotions else None
    except Exception:
        raise WatchGap("promotion_evidence_unavailable") from None
    finally:
        _assessment.reset(stamp)
    if proof is not None and (
        not isinstance(proof, (WatchPromotion, NoPromotion))
        or not proof.fresh
        or datetime.fromisoformat(proof.observed_at) != observed
        or (isinstance(proof, WatchPromotion) and proof.ends_at is not None and proof.ends_at <= now)
        or proof.source != row.source
        or proof.store_key != row.store_key
        or proof.product_id != row.product_id
        or proof.variant_id != row.variant_id
    ):
        raise WatchGap("promotion_evidence_mismatch")
    if opts.promotions_only and row.in_stock and proof is None:
        raise WatchGap("promotion_evidence_missing")
    # Absolute deadlines are exclusive, independently of the inclusive maximum age.
    expiry = [proof.ends_at if isinstance(proof, WatchPromotion) else None]
    if (receipt := assessed.freshness) is not None:
        expiry.append(receipt.offer_expires_at)
        if receipt.cache_hit or receipt.data_origin == "cache":
            expiry.append(receipt.cache_expires_at)
    return Observation(
        source=row.source,
        product_id=row.product_id,
        variant_id=row.variant_id,
        variant_evidence=variant,
        store_key=row.store_key,
        region=outcome.region,
        title=row.title,
        brand=row.brand,
        url=_link(row.source, row.url),
        in_stock=row.in_stock,
        price_rub=row.price_rub,
        unit=unit,
        quantity=float(quantity),
        observed_at=observed,
        expires_at=min((stamp for stamp in expiry if stamp is not None), default=None),
        price_clock=price_clock,
        stock_clock=stock_clock,
        promotion=proof if isinstance(proof, WatchPromotion) else None,
        promotion_checked=proof is not None,
    )


def _text_picks(items: list[Observation], watch: WatchItem) -> list[Observation]:
    """Pick one fixed-pack listing per source for an unpinned query, never a pooled history."""
    grouped: dict[str, list[Observation]] = {}
    for item in items:
        grouped.setdefault(item.source, []).append(item)
    picks: list[Observation] = []
    for rows in grouped.values():
        if len(rows) == 1:
            picks.append(rows[0])
            continue
        # A repeated product id might describe conflicting prices or different
        # variants. Neither that nor two branches proves a unique listing.
        if (
            len({row.product_id for row in rows}) != len(rows)
            or len({(row.store_key, row.region) for row in rows}) != 1
        ):
            raise WatchGap("ambiguous_listing")
        priced = []
        for row in rows:
            if row.in_stock and row.price_rub is not None:
                amount = round(row.price_rub / row.quantity, 2) if watch.sort_by == "unit_price" else row.price_rub
                priced.append((amount, row.product_id, row))
        if not priced:
            raise WatchGap("ambiguous_listing")
        # Tie-break independent of result order. The ledger still checks the
        # original SKU, branch and variant before comparing to any prior price.
        picks.append(min(priced, key=lambda candidate: candidate[:2])[2])
    return picks


def _observations(
    watch: WatchItem,
    opts: WatchScanOptions,
    reply: _Reply,
    outcomes: dict[str, SourceOutcome],
    now: datetime,
) -> list[Observation]:
    query = strip_quantity_tokens(watch.query).strip()
    if len(query) < 2:
        raise WatchGap("missing_product_label")
    line = opts.line(query)
    offers = enrich_offers_unit_price(reply.result.offers)
    eligible = {id(row) for row in comparable_offers(watch.query, offers, in_stock_only=True)}
    matched = []
    for row in offers:
        outcome = outcomes.get(row.source)
        if outcome is None or not _match(watch, opts, line, row, outcome):
            continue
        if row.in_stock is True and (id(row) not in eligible or quote_line(line, row, use_online_tiers=False) is None):
            raise WatchGap("not_a_comparable_pack")
        matched.append(_verified(row, outcome, reply, opts, now))
    if not matched:
        raise WatchGap("no_verified_listing")
    if not (watch.url or opts.product_id or opts.variant_id or opts.category or opts.brand):
        return _text_picks(matched, watch)
    return matched


# END_BLOCK_MATCH
# START_BLOCK_PRICE_SEARCH
def _same_receipt(row: MarketOffer, raw: MarketOffer) -> bool:
    current, original = row.freshness, raw.freshness
    if current is original:
        return current is not None or row.identity is raw.identity
    # qualify can re-assess age into a new model. Require the very same immutable
    # receipt object, original listing and unchanged clocks, never merely an equal
    # timestamp. A later card read does not confirm a search promotion.
    if (
        not current
        or not original
        or original.fetched_at is None
        or current.fetched_at is not original.fetched_at
        or raw.identity is not row.identity
        or raw.sale_terms is not row.sale_terms
        or current.verification_status == "card_verified"
    ):
        return False
    derived = {"price_status", "stock_status", "status", "warnings", "shared_observation"}
    return original.model_dump(exclude=derived) == current.model_dump(exclude=derived)


def _same_offer(row: MarketOffer, raw: MarketOffer) -> bool:
    return (
        _same_receipt(row, raw)
        and row.source == raw.source
        and row.store_key == raw.store_key
        and row.product_id == raw.product_id
        and row.variant_id == raw.variant_id
        and row.identity == raw.identity
        and row.title == raw.title
        and row.brand == raw.brand
        and row.seller == raw.seller
        and row.sale_terms == raw.sale_terms
        and row.in_stock is raw.in_stock
        and row.currency == raw.currency
        and row.price_kind == raw.price_kind
        and row.price_rub == raw.price_rub
        and row.price_native == raw.price_native
    )


_SUBSCRIPTION_SOURCES = ("lavka", "yandex_eda")


def _trigger_policy(opts: WatchScanOptions) -> TriggerPolicy:
    """Project only declared rights to the source allowlists. Never persist a profile."""
    if not opts.checkout or not opts.checkout.profile:
        return opts
    buyer = opts.checkout.profile
    return opts.model_copy(
        update={
            "loyalty_cards": [s for s, program in _CARDS.items() if program in (buyer.loyalty_programs or [])],
            "subscriptions": list(_SUBSCRIPTION_SOURCES) if "yandex_plus" in (buyer.subscriptions or []) else [],
            "first_order_sources": [
                s for s in _GROCERY if buyer.first_order_eligible.get(s) and not buyer.existing_customer.get(s)
            ],
        }
    )


def _buyer(opts: WatchScanOptions, source: str) -> DealProfile:
    if opts.checkout and opts.checkout.profile:
        return DealProfile.model_validate(opts.checkout.profile.model_dump())
    card = _CARDS.get(source)
    return DealProfile(
        loyalty_programs=[card] if card and source in opts.loyalty_cards else None,
        subscriptions=["yandex_plus"] if source in _SUBSCRIPTION_SOURCES and source in opts.subscriptions else None,
        first_order_eligible={source: True} if source in opts.first_order_sources else {},
    )


def _promo_proof(row: MarketOffer, p: Promotion) -> WatchPromotion | None:
    """A cash alternative needs a confirmed condition, never an ambiguous Plus-or-payment label."""
    # #412 spells an unreported variant as None. It can corroborate only a
    # listing that also has no separate SKU; it is never a wildcard.
    if (
        not p.store_key
        or p.store_key != row.store_key
        or p.source != row.source
        or p.product_id != row.product_id
        or (p.variant_id or "") != row.variant_id
        or not p.observed_at
        or p.fresh is not True
        or p.in_stock is not True
        or p.regular_price_rub != row.price_rub
        or p.sale_basis != "pack"
        or p.eligibility == "unknown"
        or p.min_quantity
        or p.min_basket_rub
        or p.payment_method
        or p.requires_coupon
    ):
        return None
    conditions: list[Condition] = []
    if p.price_role == "ordinary" and p.promotion_type in {"direct_discount", "clearance"}:
        price, reference = p.promotion_price_rub, p.old_price_rub
        if price != row.price_rub or p.eligibility != "eligible":
            return None
    elif p.price_role == "conditional" and p.promotion_type in {"loyalty_price", "subscription", "first_order"}:
        if p.eligibility == "not_eligible" and (
            set(p.reasons) - {"not_first_order", "loyalty_missing", "subscription_missing"}
        ):
            return None
        if p.conditions and _fold(p.conditions) not in {
            "по карте",
            "х5 клуб",
            "x5 клуб",
            "по карте х5 клуб",
            "по карте x5 клуб",
        }:
            return None
        if p.loyalty_program:
            if p.loyalty_program != _CARDS.get(row.source):
                return None
            conditions.append("loyalty_card")
        if p.subscription:
            if p.subscription != "yandex_plus" or row.source not in _SUBSCRIPTION_SOURCES:
                return None
            conditions.append("subscription")
        if p.promotion_type == "first_order":
            conditions.append("first_order")
        if not conditions:
            return None
        price, reference = p.conditional_price_rub, p.regular_price_rub
    else:
        return None
    if not price or not reference or price >= reference:
        return None
    return WatchPromotion(
        source=p.source,
        product_id=p.product_id,
        variant_id=row.variant_id,
        store_key=p.store_key,
        fresh=True,
        observed_at=p.observed_at,
        promotion_type=p.promotion_type,
        price_rub=price,
        old_price_rub=reference,
        conditions=tuple(conditions),
        eligibility="eligible" if p.eligibility == "eligible" else "ineligible",
        ends_at=datetime.fromisoformat(p.ends_at) if p.ends_at else None,
    )


def _native_answer(candidate: DealCandidate, outcome: SourceOutcome, now: datetime) -> bool:
    """transfer_native dates the dispatch; the price and stock may have been observed earlier."""
    if candidate.offer.source != outcome.source or (candidate.region and candidate.region != outcome.region):
        return False
    if candidate.location is not None and candidate.location != outcome.location:
        return False
    if not candidate.observed_at:
        # Legacy in-process suppliers have no dispatch envelope. _same_offer still
        # requires the original listing and receipt; a torn transfer is not one.
        return candidate.location is None
    answered = datetime.fromisoformat(candidate.observed_at)
    if answered.tzinfo is None or answered != datetime.fromisoformat(outcome.observed_at) or answered > now:
        return False
    facts = candidate.offer.freshness
    return facts is None or facts.fetched_at is None or facts.fetched_at <= answered


def _native_lookup(candidates: tuple[DealCandidate, ...], clock: Clock = _utc) -> PromotionLookup:
    """Consume #412 evidence from this search, never run another search or infer a negative from absent badges."""

    def lookup(row: MarketOffer, outcome: SourceOutcome, opts: WatchScanOptions) -> WatchPromotion | NoPromotion | None:
        matched = [c for c in candidates if _same_offer(row, c.offer)]
        if len(matched) != 1 or matched[0].fresh is False:
            return None
        candidate = matched[0]
        decision = _assessment.get()
        if decision and decision.original is not row:
            return None
        now = decision.now if decision else clock()
        # Compare like clocks. The callback outcome holds the oldest applicable
        # quote time, not the later answer captured by the native collector.
        if not _native_answer(candidate, decision.answer if decision else outcome, now):
            return None
        if candidate.promo_denial is not None:
            # Only a denial from this exact search can rearm a watch. A separate
            # multi-buy tier says nothing about the single-pack campaign.
            if candidate.promo_denial != "confirmed" or any(t.promotion_type != "multi_buy" for t in candidate.terms):
                return None
            return NoPromotion(
                source=row.source,
                product_id=row.product_id,
                store_key=row.store_key,
                variant_id=row.variant_id,
                observed_at=outcome.observed_at,
                fresh=True,
            )
        # Reuse the exact assessed clocks, including the measured direct-read
        # receipt if this connector explicitly performed a non-cacheable read.
        current = replace(
            candidate,
            offer=decision.dated if decision else row,
            observed_at=outcome.observed_at,
            region=outcome.region,
            fresh=True,
        )
        request = DealRequest(
            sources=[row.source],
            include_conditional=not opts.unconditional_only,
            loyalty_profile=_buyer(opts, row.source),
        )
        ranked = rank_deals(request, [current], now=now)
        proofs = [
            proof
            for promo in (*ranked.promotions, *ranked.alternatives)
            if (proof := _promo_proof(row, promo)) is not None
        ]
        return proofs[0] if len(proofs) == 1 else None

    return lookup


async def _fetch(
    query: str,
    names: list[str],
    search: PriceSearch | None,
    promotions: PromotionLookup | None,
    clock: Clock,
    opts: WatchScanOptions,
) -> _Reply:
    """One full comparison on the host. Never treat a clipped tools/call reply as the whole pool."""
    options = opts.comparison_options()
    legacy_adapter = search is not None and not options
    uncached = False
    with ExitStack() as stack:
        if search is None:
            from compare_connector import server

            # Same validation, location binding and request-local policy as compare_prices.
            # Like a basket, the watch qualifies all rows before any public size cut.
            stack.enter_context(server.shopping.scenario(options or None))
            if len(names) == 1 and not options:
                switch = getattr(server.SOURCES.get(names[0]), "_BYPASS_CACHE", None)
                if isinstance(switch, ContextVar):
                    stack.callback(switch.reset, switch.set(True))
                    uncached = True
        evidence = stack.enter_context(collect_native()) if promotions is None else None
        started = clock()
        with observe_offers(refresh=True) as receipt:
            async with asyncio.timeout(120):
                if search is None:
                    result = await server._compare_prices_core(
                        query,
                        sources=names,
                        per_source_limit=5,
                        in_stock_only=False,
                        sort_by="price",
                        eur_rub_rate=None,
                        fit_answer=False,
                    )
                else:
                    extra: dict[str, Any] = {"options": options} if options else {}

                    async def read(group: list[str]) -> CompareResponse:
                        return await search(
                            query=query,
                            per_source_limit=5,
                            sources=group,
                            in_stock_only=False,
                            sort_by="price",
                            **extra,
                        )

                    result = await grouped_comparison(
                        names, read, allow_groups=not opts.policy.verify_before_recommendation
                    )
        if not isinstance(result, CompareResponse):
            raise WatchGap("invalid_comparison")
        if evidence:
            promotions = _native_lookup(tuple(evidence.values()), clock)
        return _Reply(result, started, receipt if uncached else None, uncached, legacy_adapter, promotions)


# END_BLOCK_PRICE_SEARCH
# START_BLOCK_SCAN
def _length(response: WatchScanResponse) -> int:
    return len(json.dumps(response.model_dump(mode="json"), ensure_ascii=False))


@contextmanager
def _diagnostics(check: WatchCheck) -> Iterator[None]:
    """Keep failures local to one watch in both phases of the scan."""
    try:
        yield
    except WatchGap as exc:
        check.warnings.append(str(exc))
    except (sqlite3.Error, OSError):
        check.status = "error"
        check.warnings.append("watchlist_db_error")
    except (ValueError, TypeError, OverflowError, RecursionError):
        check.warnings.append("invalid_evidence_or_checkpoint")


@dataclass(slots=True)
class _Batch:
    path: Path
    ledger: ScanLedger
    opts: WatchScanOptions
    search: PriceSearch | None
    promotions: PromotionLookup | None
    clock: Clock
    chosen: set[str] | None
    paused: dict[str, SourcePause]
    cache: dict[tuple[str, tuple[str, ...]], _Reply]

    def _remember(self, outcomes: list[SourceOutcome], names: list[str], check: WatchCheck) -> None:
        failures = {}
        for outcome in outcomes:
            # The final reply repeats card pauses. Do not renew their deadlines or replace confirmation tokens.
            if outcome.source not in names or outcome.source in check.paused_sources:
                continue
            if pause := _pause(outcome, self.clock()):
                failures[outcome.source] = pause
        if failures:
            self.paused.update(failures)
            check.paused_sources.update(failures)
            self.ledger.pause(failures)

    async def collect(self, watch: WatchItem, check: WatchCheck) -> tuple[_Reply, dict[str, SourceOutcome]] | None:
        self.ledger.verify(watch)
        names = _sources(watch, self.opts, self.chosen)
        active = []
        for name in names:
            if self.chosen is not None and name not in self.chosen:
                check.source_errors[name] = "source_deselected"
            elif name in self.paused:
                check.source_errors[name] = self.paused[name].reason
                check.paused_sources[name] = self.paused[name]
            else:
                active.append(name)
        if not active:
            check.status = "skipped"
            return None
        cache_key = (watch.query, tuple(active))
        reply = self.cache.get(cache_key)
        if not reply or self.clock() - reply.started > _MAX_AGE:
            try:
                with observe_card_pauses(lambda pause: self._remember([pause], active, check)):
                    reply = await _fetch(watch.query, active, self.search, self.promotions, self.clock, self.opts)
            except Exception as exc:
                # A callback may raise instead of returning a partial outcome. Never forward its text.
                fields = _source_error(exc)
                if isinstance(exc, TimeoutError):
                    fields = {"status": "timeout", "error_code": "timeout"}
                failed = [SourceOutcome(source=name, **fields) for name in active]
                self._remember(failed, active, check)
                check.status = "error"
                check.source_errors.update({name: fields.get("error_code") or "search_failed" for name in active})
                return None
            self._remember(reply.result.source_outcomes, active, check)
        outcomes = _coverage(reply, watch.query, active, check)
        self.cache[cache_key] = reply
        return reply, outcomes

    def append(
        self,
        watch: WatchItem,
        check: WatchCheck,
        response: WatchScanResponse,
        ready: tuple[_Reply, dict[str, SourceOutcome]] | None,
        *,
        commit: bool,
    ) -> bool:
        if ready is not None:
            with _diagnostics(check):
                self._evaluate(watch, check, response, *ready, commit=commit)
            if response.checks and "event_budget" in check.warnings:
                return False
        response.checks.append(check)
        return True

    def _evaluate(
        self,
        watch: WatchItem,
        check: WatchCheck,
        response: WatchScanResponse,
        reply: _Reply,
        outcomes: dict[str, SourceOutcome],
        *,
        commit: bool,
    ) -> None:
        matches = _observations(watch, self.opts, reply, outcomes, self.clock())
        check.unscoped_history_count = sum(history_count(self.path, item) for item in matches)

        def still_current() -> None:
            # The history read and the wait for SQLite may have consumed the remaining lifetime.
            now = self.clock()
            for item in matches:
                age = (now - item.observed_at).total_seconds()
                if not 0 <= age <= self.opts.policy.max_age_s:
                    raise WatchGap("stale_observation")
                if item.expires_at is not None and now >= item.expires_at:
                    raise WatchGap("stale_observation")

        # Keep room for diagnostics. Never discard an event after marking it delivered.
        steps = self.ledger.accept(
            watch,
            matches,
            _trigger_policy(self.opts),
            multiple=bool(self.opts.category or self.opts.brand),
            remaining_chars=36_000 - _length(response),
            commit=commit,
            before_commit=still_current,
        )
        response.events.extend(event for step in steps for event in step.events)
        check.matched = len(steps)
        check.last_evaluated_at = max(s.state.last_evaluated_at for s in steps)
        check.last_triggered_at = max(
            (s.state.last_triggered_at for s in steps if s.state.last_triggered_at), default=None
        )
        check.status = "checked"


# START_CONTRACT: run_watchlist_scan
# PURPOSE: One externally invoked, cursor-bounded pass. Never require an already computed price.
# INPUTS: Optional strict watch id and filters; CLI-only local path; internal fresh search and promo callbacks.
# OUTPUTS: New events and checks; complete=False on gaps, failed checks or another page.
# SIDE_EFFECTS: Pauses survive cancellation. No checkpoint writes before the last search on this page.
async def run_watchlist_scan(
    search: PriceSearch | None = None,
    *,
    watch_id: int | None = None,
    options: WatchScanOptions | dict[str, Any] | None = None,
    db_path: str | Path | None = None,
    promotions: PromotionLookup | None = None,
    clock: Clock = _utc,
) -> WatchScanResponse:
    try:
        request = WatchScanRequest.model_validate(
            {"watch_id": watch_id, "options": options if options is not None else {}}
        )
    except (ValueError, OverflowError):
        raise BadRequestError("invalid watch_id or watch scan options") from None
    opts = request.options
    answer = WatchScanResponse(enabled=False)
    try:
        path = resolve_watchlist_db_path(db_path)
        if path is None:
            answer.warnings.append("watchlist_disabled")
            return answer
        answer.enabled = True
        saved = list_watches(path)
        if not saved.ok:
            answer.warnings.append("watchlist_db_error")
            return answer
        if saved.warning:
            answer.warnings.append("malformed_watches_skipped")
        watches = [
            item
            for item in saved.watches
            if item.watch_id > (opts.after_watch_id or 0) and (watch_id is None or item.watch_id == watch_id)
        ]
        if not watches:
            if watch_id is not None:
                answer.checks.append(WatchCheck(watch_id=watch_id, status="skipped", warnings=["watch_not_found"]))
            else:
                answer.complete = not answer.warnings
            return answer
        chosen = selected()
        with scan_lease(path) as ledger:
            paused = ledger.pauses(clock(), opts.confirmed_pauses)
            batch = _Batch(path, ledger, opts, search, promotions, clock, chosen, paused, {})
            pending = []
            preview = WatchScanResponse(enabled=True, warnings=list(answer.warnings))
            page = watches[:_BATCH_SIZE]
            for watch in page:
                check = WatchCheck(watch_id=watch.watch_id, status="inconclusive")
                ready = None
                with _diagnostics(check):
                    ready = await batch.collect(watch, check)
                pending.append((watch, check, ready))
                # Preview only while deciding whether to dispatch another search. An item that
                # exceeds the event budget must remain available on the next page.
                if len(pending) < len(page):
                    if not batch.append(watch, check.model_copy(deep=True), preview, ready, commit=False):
                        break
                    if _length(preview) >= 36_000:
                        break

            # Reassess age and saved identity under the lease. No await after the first receipt.
            for watch, check, ready in pending:
                if _length(answer) >= 36_000 or not batch.append(watch, check, answer, ready, commit=True):
                    break
            if len(answer.checks) < len(watches):
                answer.next_after_watch_id = answer.checks[-1].watch_id
        answer.complete = (
            not answer.warnings
            and answer.next_after_watch_id is None
            and all(c.status == "checked" and not c.source_errors for c in answer.checks)
        )
    except WatchGap as exc:
        answer.warnings.append(str(exc))
    except (OSError, ValueError, TypeError, OverflowError, sqlite3.Error, RecursionError):
        answer.warnings.append("watchlist_unavailable")
    return answer


# END_CONTRACT: run_watchlist_scan
async def compare_watchlist_scan(
    watch_id: Annotated[WatchId | None, Field(description="Saved id; omit for a batch.")] = None,
    options: Annotated[
        dict[str, Any] | None, Field(description="Scan filters or after_watch_id cursor; see guide.")
    ] = None,
) -> WatchScanResponse:
    """Check saved local grocery watches once. Only events are new; inspect checks for gaps. No delivery.

    Full field list and error codes: `guide://compare/compare_watchlist_scan`.
    """
    try:
        return await run_watchlist_scan(watch_id=watch_id, options=options)
    except BadRequestError as exc:
        raise_tool_error(exc)


# END_BLOCK_SCAN
