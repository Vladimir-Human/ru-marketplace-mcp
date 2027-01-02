"""Bounded search and pure ranking of grocery promotion evidence.

START_MODULE_CONTRACT
PURPOSE: Discover grocery markdowns without presenting a seller claim as verified savings.
SCOPE: Registered searches, optional bounded card checks and scoped history. No crawl, logging or checkout.
DEPENDS: mcp_core.source_selection, sources, resilience, kit; compare_connector.deal_models,
         deal_adapters, deal_freshness, deal_history, freshness, isolation, identity, unit_price, basket_lines, decide, models_output, offer_flow.
LINKS: M-COMPARE-DEALS; M-COMPARE-DEAL-FRESHNESS; R-COMPARE-GROCERY-DEALS; R-COMPARE-SOURCE-SELECTION;
       M-OFFER-FLOW; R-OFFER-FRESHNESS.observation; R-OFFER-FRESHNESS.policy; R-OFFER-FRESHNESS.verification; R-NO-FABRICATION; R-CHALLENGE-ACTION.
KEYWORDS: duplicate markdown, late cache reply, shelf price, branch denial, card pause.
END_MODULE_CONTRACT
START_MODULE_MAP
  _product / _matches / matches_deal_query: Verify title, label, SKU, unit and requested multipack evidence.
  _price_time / _newer_price / _current_products: Order repeated quotes and resolve denials by price evidence.
  _eligibility: Check geography, availability, validity and known buyer conditions independently.
  _history / _peer: Distinct, conservative historical and cross-store baselines.
  rank_deals: Deduplicate before price and discount filters, then rank and page whole quotes.
  search_deals: Merge card pauses with listing receipts and use scoped history only after coverage checks.
END_MODULE_MAP
"""

from __future__ import annotations

import asyncio
import json
import math
import re
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, cast
from urllib.parse import urlsplit

from mcp_core.kit import url_on_hosts
from mcp_core.price_history import PriceHistoryAnalysis
from mcp_core.resilience import bound_warnings, coerce_price, health_warnings
from mcp_core.source_selection import resolve_tokens, selected
from mcp_core.sources import BY_NAME

from compare_connector.basket_lines import _size
from compare_connector.deal_adapters import collect_native, offer_candidate, receipt_status
from compare_connector.deal_freshness import CardCheck, Quote, _pack_counts, qualify_quote, verify_quotes
from compare_connector.deal_history import deal_history
from compare_connector.deal_models import (
    GROCERY,
    DealCandidate,
    DealProfile,
    DealRequest,
    DealResult,
    DealTerms,
    Eligibility,
    PriceRole,
    Promotion,
)
from compare_connector.decide import ANSWER_CHAR_LIMIT, _ranks_in_rubles
from compare_connector.freshness import FreshnessPolicy, VerifyOffer, _matches_requested_multipack, assess_freshness
from compare_connector.identity import match_product_identity, normalize_gtin
from compare_connector.isolation import gather_sources
from compare_connector.models_output import MarketOffer, SourceOutcome
from compare_connector.offer_flow import interrupted_sources
from compare_connector.unit_price import (
    UnitName,
    enrich_offers_unit_price,
    extract_quantities,
    strip_quantity_tokens,
    uncertain_pack_size,
)

_DEFAULT_TOPICS = ("кофе", "молоко", "сыр")
_PER_TOPIC = 12  # Fixed across cursor pages, within every grocery connector's first-page limit.
_OBSERVATION_ONLY = FreshnessPolicy()
_PUBLIC = {"direct_discount", "clearance"}
_NEGATIONS = ("без", "не", "not")
# Native search roles identify the store or chain. The shopper contract identifies the program.
_PROGRAM_IDS = {
    "x5": "x5_club",
    "magnit": "magnit_plus",
    "auchan": "auchan_card",
    "globus": "globus_card",
    "av": "vkusomania",
    "dixy": "dixy_club",
}


# START_BLOCK_PRODUCTS
def _fold(value: str) -> str:
    return " ".join(value.casefold().replace("ё", "е").split())


def _tokens(text: str) -> list[str]:
    return re.findall(r"[0-9]+(?:\.[0-9]+)?%?|[^\W\d_]+", _fold(text).replace(",", "."))


def _label_in(label: str, text: str) -> bool:
    phrase = " ".join(_tokens(label))
    words = f" {' '.join(_tokens(text))} "
    return (
        bool(phrase)
        and f" {phrase} " in words
        and not any(f" {negative} {phrase} " in words for negative in _NEGATIONS)
    )


def _query_terms(text: str) -> set[str]:
    """Keep direct negation attached to its word even when query terms can match in any order."""
    terms = set()
    previous = ""
    for word in _tokens(text):
        terms.add(f"{previous} {word}" if previous in _NEGATIONS else word)
        previous = word
    return terms


def _brand(offer: MarketOffer) -> str:
    # VkusVill's adapter fills the store name, not a manufacturer brand, for every listing.
    brand = "" if offer.source == "vkusvill" and offer.brand == "ВкусВилл" else offer.brand
    return brand or offer.identity.brand


def matches_deal_query(query: str, offer: MarketOffer) -> bool:
    """Match terms and explicit multipacks; callers still check the sale basis and native measures."""
    wanted = _query_terms(strip_quantity_tokens(query))
    stated = _query_terms(strip_quantity_tokens(offer.title)) | _query_terms(_brand(offer))
    return wanted.issubset(stated) and _matches_requested_multipack(query, offer.title)


def _utc(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.astimezone(UTC) if parsed.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


def _link(o: MarketOffer) -> str | None:
    if len(o.url) > 2048 or not url_on_hosts(o.url, BY_NAME[o.source].page_hosts):
        return None
    url = urlsplit(o.url)
    if url.scheme != "https" or url.port not in (None, 443) or url.fragment or not url.path.strip("/"):
        return None
    # Keep the storefront on Eda links; never emit an arbitrary signed or tracking query.
    if url.query and not (o.source == "yandex_eda" and o.store_key and url.query == f"placeSlug={o.store_key}"):
        return None
    return o.url


def _regular(offer: MarketOffer) -> float | None:
    return offer.price_rub if _ranks_in_rubles(offer) else None


def _measure(c: DealCandidate) -> tuple[UnitName | None, float | None]:
    """Denominator of the quote, not necessarily the size of a purchasable pack."""
    o = c.offer
    if o.sale_terms.basis == "weight_step":
        match _fold(c.quote_unit):
            case "per_kg" | "кг" | "1 кг" | "kg":
                return "kg", 1
            case "per_100g" | "100 г":
                return "kg", 0.1
            case "л":
                return "l", 1
        return None, None
    # Reuse the basket's conflict guard. A native numeric endpoint never repairs an ambiguous title.
    if o.sale_terms.basis == "pack" and (uncertain_pack_size(o.title) or len(extract_quantities(o.title)) > 1):
        return None, None
    enriched = enrich_offers_unit_price([o])[0]
    size = _size(enriched)
    if not size:
        return None, None
    unit, quantity = size
    if o.sale_terms.basis == "pack" and extract_quantities(o.title) not in ({}, {unit: float(quantity)}):
        return None, None
    return cast(UnitName, unit), float(quantity)


@dataclass(frozen=True, slots=True)
class _Product:
    candidate: DealCandidate
    regular: float | None
    unit: UnitName | None
    quantity: float | None
    gtin: str
    category: str
    brand: str

    @property
    def pack(self) -> bool:
        return self.candidate.offer.sale_terms.basis == "pack"

    def per_unit(self, amount: float | None) -> float | None:
        return coerce_price(round(amount / self.quantity, 2)) if amount and self.quantity else None


def _product(c: DealCandidate) -> _Product:
    offer = c.offer
    gtin = normalize_gtin(offer.identity.gtin)
    if c.gtin:
        gtin = c.gtin if not gtin or c.gtin.zfill(14) == gtin.zfill(14) else ""
    unit, quantity = _measure(c)
    return _Product(
        c,
        _regular(offer),
        unit,
        quantity,
        normalize_gtin(gtin),
        c.category or offer.sale_terms.category,
        _brand(offer),
    )


def _matches(req: DealRequest, p: _Product) -> bool:
    title = p.candidate.offer.title
    if req.brand:
        if p.brand and _fold(req.brand) != _fold(p.brand):
            return False
        if not p.brand and not _label_in(req.brand, title):
            return False
    if req.category and not any(_label_in(c, p.category or title) for c in req.categories):
        return False
    if req.query:
        sizes = extract_quantities(req.query)
        if sizes and (not p.pack or sizes != {p.unit: p.quantity}):
            return False
        if not matches_deal_query(req.query, p.candidate.offer):
            return False
    return True


# END_BLOCK_PRODUCTS


# START_BLOCK_APPLICABILITY
def _restricted(t: DealTerms) -> bool:
    return t.promotion_type not in _PUBLIC or any(
        (
            t.conditional_price_rub,
            t.loyalty_program,
            t.subscription,
            t.payment_method,
            t.min_quantity,
            t.min_basket_rub,
            t.requires_coupon,
        )
    )


def _eligibility(
    c: DealCandidate,
    t: DealTerms,
    role: PriceRole,
    buyer: DealProfile,
    now: datetime,
) -> tuple[Eligibility, list[str]]:
    """A known blocker dominates an unknown condition. Discovery never assumes a cart or code."""
    o = c.offer
    denied: list[str] = []
    unknown: list[str] = []
    observed = _utc(c.observed_at)
    if c.fresh is not True or observed is None or observed > now:
        unknown.append("stale_observation" if c.fresh is False else "freshness_unknown")
    if o.in_stock is False:
        denied.append("out_of_stock")
    elif o.in_stock is not True:
        unknown.append("stock_unknown")
    if role == "unknown" or (role == "conditional" and not t.conditional_price_rub):
        unknown.append("price_unknown")
    for part, required, actual in (
        ("store", t.required_store_key, o.store_key),
        ("region", t.required_region, c.region),
    ):
        if required and not actual:
            unknown.append(f"{part}_unknown")
        elif required and _fold(required) != _fold(actual):
            denied.append(f"{part}_mismatch")
    start, end = _utc(t.starts_at), _utc(t.ends_at)
    if (t.starts_at and not start) or (t.ends_at and not end):
        unknown.append("schedule_unknown")
    if start and start > now:
        denied.append("not_started")
    expires = o.freshness.offer_expires_at if o.freshness else None
    if (end and end <= now) or (expires and expires <= now):
        denied.append("expired")
    current = _regular(o)
    if role == "ordinary" and t.conditions:
        unknown.append("conditions_unknown")
    if role == "ordinary" and t.old_price_rub and current and not _difference(t.old_price_rub, current):
        unknown.append("reference_conflict")
    if t.conditional_price_rub and current is not None and t.conditional_price_rub >= current:
        denied.append("not_lower")
    requirements: tuple[tuple[str, str | None, Sequence[str] | None], ...] = (
        ("loyalty", t.loyalty_program, buyer.loyalty_programs),
        ("subscription", t.subscription, buyer.subscriptions),
        ("payment", t.payment_method, buyer.payment_methods),
    )
    for label, required, supplied in requirements:
        if required and supplied is None:
            unknown.append(f"{label}_unknown")
        elif required and supplied is not None and required not in supplied:
            denied.append(f"{label}_missing")
    if t.promotion_type == "first_order":
        eligible = buyer.first_order_eligible.get(o.source)
        returning = buyer.existing_customer.get(o.source)
        if eligible is False or returning is True:
            denied.append("not_first_order")
        elif eligible is not True:
            unknown.append("first_order_unknown")
    if (
        t.promotion_type in {"bundle", "mix_and_match", "basket_threshold", "multi_buy"}
        or t.min_basket_rub
        or t.min_quantity
    ):
        unknown.append("cart_required")
    if t.promotion_type == "coupon" or t.requires_coupon:
        unknown.append("coupon_required")
    if (
        (role == "conditional" and t.promotion_type == "unknown")
        or (t.promotion_type == "loyalty_price" and not t.loyalty_program)
        or (t.promotion_type == "subscription" and not t.subscription)
    ):
        unknown.append("conditions_unknown")
    minimum = t.min_quantity or 1
    if t.max_quantity and t.max_quantity < minimum:
        denied.append("purchase_limit")
    if o.sale_terms.basis == "pack" and t.quantity_unit != "kg":
        available, step = o.sale_terms.available, o.sale_terms.stock_step
        if available is not None and step and available < minimum * step:
            denied.append("insufficient_stock")
    state: Eligibility = "not_eligible" if denied else "unknown" if unknown else "eligible"
    return state, denied + unknown


# END_BLOCK_APPLICABILITY


# START_BLOCK_SAVINGS
def _difference(reference: float | None, current: float | None) -> float | None:
    if not reference or not current:
        return None
    return coerce_price(round(reference - current, 2))


def _percentage(diff: float | None, reference: float | None) -> float | None:
    if diff is None or not reference:
        return None
    return coerce_price(round(diff / reference * 100, 2))


@dataclass(frozen=True, slots=True)
class _History:
    status: Literal["unknown", "verified", "not_confirmed"] = "unknown"
    count: int | None = None
    median: float | None = None
    savings: float | None = None


def _history(p: _Product) -> _History:
    """Only prior scoped regular prices. Never test the card amount against an ordinary baseline."""
    c = p.candidate
    h = c.history
    if not h or not c.offer.store_key or not p.pack or not p.quantity or not p.regular:
        return _History()
    first, last, observed = _utc(h.first_observed_at), _utc(h.last_observed_at), _utc(c.observed_at)
    reference = coerce_price(h.window_median_rub)
    if (
        h.current_price_rub != round(p.regular, 2)
        or not reference
        or not first
        or not last
        or not observed
        or not first < last < observed
        or not 3 <= h.window_count <= h.count
        or (observed - last).total_seconds() > h.window_days * 86400
    ):
        return _History()
    diff = None if h.suspicious_discount else _difference(reference, p.regular)
    return _History("verified" if diff else "not_confirmed", h.window_count, reference, diff)


def _peer_key(p: _Product, now: datetime) -> tuple[object, ...] | None:
    c, o = p.candidate, p.candidate.offer
    # A source-local numeric store code is not a shared price region. Treat missing context as unknown.
    if not (p.gtin and p.pack and p.quantity and p.regular and o.store_key and c.region) or c.region.isdigit():
        return None
    for term in [t for t in c.terms if not _restricted(t)] or [DealTerms()]:
        if _eligibility(c, term, "ordinary", DealProfile(), now)[0] != "eligible":
            return None
    # A multipack and a single pack can have equal total mass. Require the label to agree as well.
    title = tuple(_tokens(o.title))
    if not title:
        return None
    return p.gtin.zfill(14), p.unit, p.quantity, o.variant_id, _fold(c.region), title


def _peer(p: _Product, matches: Sequence[_Product]) -> _Product | None:
    """An advantage is relative to the *lowest* comparable quote elsewhere, even if above a filter."""
    o = p.candidate.offer
    identity = o.identity.model_copy(update={"gtin": p.gtin, "brand": p.brand})
    others = []
    for other in matches:
        candidate = other.candidate.offer
        if candidate.source == o.source:
            continue
        observed = candidate.identity.model_copy(update={"gtin": other.gtin, "brand": other.brand})
        if match_product_identity(identity, observed).status == "exact":
            others.append(other)
    cheapest = min(others, key=lambda q: q.regular or math.inf, default=None)
    return cheapest if cheapest and _difference(cheapest.regular, p.regular) else None


# END_BLOCK_SAVINGS


# START_BLOCK_PROMOTIONS
def _promotion(
    p: _Product,
    term: DealTerms,
    role: PriceRole,
    buyer: DealProfile,
    now: datetime,
    peer: _Product | None = None,
) -> Promotion:
    c = p.candidate
    o = c.offer
    if term.loyalty_program and term.loyalty_program in _PROGRAM_IDS:
        term = term.model_copy(update={"loyalty_program": _PROGRAM_IDS[term.loyalty_program]})
    eligibility, reasons = _eligibility(c, term, role, buyer, now)
    public = role == "ordinary"
    open_sale = public and term.promotion_type in _PUBLIC
    # A card/quantity quote is relative to the current shelf quote, not an additional cut off the crossed price.
    reference = term.old_price_rub if public else p.regular or term.old_price_rub
    diff = _difference(reference, p.regular if public else term.conditional_price_rub)
    pct = term.advertised_discount_pct or _percentage(diff, reference)
    basis: Literal["native", "price_pair"] | None = (
        "native" if term.advertised_discount_pct else "price_pair" if pct else None
    )
    history = _history(p) if public and eligibility == "eligible" else _History()
    comparison = peer.candidate.offer if peer else None
    if open_sale:
        reasons.append("advertised_discount")
    if history.status != "unknown":
        reasons.append(f"history_{history.status}")
    if comparison:
        reasons.append("cross_store_price_advantage")
    if public and not (open_sale or history.savings or comparison):
        reasons.append("no_promotion_evidence")
    return Promotion(
        **term.model_dump(exclude={"advertised_discount_pct"}),
        source=o.source,
        store_key=o.store_key or None,
        region=c.region or None,
        product_id=o.product_id,
        variant_id=o.variant_id or None,
        gtin=p.gtin or None,
        title=o.title,
        brand=p.brand or None,
        category=p.category or None,
        url=_link(o),
        in_stock=o.in_stock,
        observed_at=c.observed_at or None,
        fresh=c.fresh,
        freshness=o.freshness,
        eligibility=eligibility,
        price_role=role,
        sale_basis=o.sale_terms.basis,
        quote_unit=c.quote_unit or None,
        package_quantity=p.quantity if p.pack else None,
        unit_price_unit=p.unit,
        regular_price_rub=p.regular,
        promotion_price_rub=p.regular if open_sale else None,
        unknown_price_rub=o.price_native if role == "unknown" else None,
        regular_unit_price_rub=p.per_unit(p.regular),
        promotion_unit_price_rub=p.per_unit(p.regular) if open_sale else None,
        conditional_unit_price_rub=p.per_unit(term.conditional_price_rub),
        discount_basis=basis,
        advertised_savings_rub=diff,
        advertised_discount_pct=pct,
        history_status=history.status,
        history_count=history.count,
        history_median_rub=history.median,
        historically_verified_savings_rub=history.savings,
        historically_verified_discount_pct=_percentage(history.savings, history.median),
        cross_store_price_advantage_rub=_difference(peer.regular, p.regular) if peer else None,
        comparison_source=comparison.source if comparison else None,
        comparison_store_key=comparison.store_key if comparison else None,
        savings_unknown=history.savings is None and comparison is None,
        reasons=reasons,
    )


def _quotes(req: DealRequest, products: list[_Product], now: datetime) -> Iterable[Quote]:
    buyer = req.loyalty_profile or DealProfile()
    peers: dict[tuple[object, ...], list[_Product]] = defaultdict(list)
    for p in products:
        if key := _peer_key(p, now):
            peers[key].append(p)
    for p in products:
        c = p.candidate
        public = [t for t in c.terms if not _restricted(t)]
        restricted = [t for t in c.terms if _restricted(t)] if req.include_conditional else []
        if p.regular:
            key = _peer_key(p, now)
            peer = _peer(p, peers[key]) if key else None
            for term in public or [DealTerms()]:
                row = _promotion(p, term, "ordinary", buyer, now, peer)
                if public or not restricted or not row.savings_unknown:
                    yield Quote(c, row, peer.candidate if peer else None)
        for term in restricted:
            yield Quote(c, _promotion(p, term, "conditional", buyer, now))
        if (
            req.include_conditional
            and not restricted
            and coerce_price(c.offer.price_native)
            and (not p.regular or c.offer.price_native != p.regular)
        ):
            yield Quote(c, _promotion(p, DealTerms(), "unknown", buyer, now))


def _prices(p: Promotion) -> tuple[float | None, float | None]:
    if p.price_role == "conditional":
        return p.conditional_price_rub, p.conditional_unit_price_rub
    if p.price_role == "ordinary":
        return p.regular_price_rub, p.regular_unit_price_rub
    return None, None


def _passes(req: DealRequest, p: Promotion, now: datetime, warnings: list[str]) -> bool:
    if req.new_since_days:
        start = _utc(p.starts_at)
        if start is None:
            warnings.append("start_unknown: excluded offers without an explicit time-zone-qualified start")
            return False
        if not now - timedelta(days=req.new_since_days) <= start <= now:
            return False
    if req.min_discount_pct is not None and (
        p.advertised_discount_pct is None or p.advertised_discount_pct < req.min_discount_pct
    ):
        return False
    price, unit_price = _prices(p)
    if req.max_price_rub and (p.sale_basis != "pack" or not price or price > req.max_price_rub):
        return False
    return not req.max_unit_price_rub or (unit_price is not None and unit_price <= req.max_unit_price_rub)


def _primary(p: Promotion) -> bool:
    return (
        p.price_role == "ordinary"
        and p.eligibility != "not_eligible"
        and p.fresh is not False
        and not {
            "schedule_unknown",
            "region_unknown",
            "store_unknown",
            "conditions_unknown",
            "reference_conflict",
            "promotion_unverified",
            "freshness_required",
        }.intersection(p.reasons)
        and (p.promotion_price_rub is not None or not p.savings_unknown)
    )


def _sort_key(req: DealRequest, p: Promotion) -> tuple[Any, ...]:
    amount, unit_price = _prices(p)
    # A rate for a loose item must not look cheaper than a pack; only compare within the same denominator.
    basis = (p.sale_basis, (p.quote_unit or "") if p.sale_basis != "pack" else "")
    score: tuple[Any, ...]
    match req.sort_by:
        case "price":
            score = (basis, amount or math.inf)
        case "unit_price":
            score = (p.unit_price_unit or "~", unit_price or math.inf)
        case "savings":
            score = (basis, -(p.advertised_savings_rub or 0))
        case "verified_discount":
            score = (-(p.historically_verified_discount_pct or 0),)
        case _:
            score = (
                p.history_status != "verified",
                p.cross_store_price_advantage_rub is None,
                p.history_status == "not_confirmed",
                bool(req.brand and not p.brand),
                bool(req.category and not p.category),
                basis,
                amount or math.inf,
            )
    return (
        not _primary(p),
        p.price_role,
        p.eligibility != "eligible",
        p.eligibility == "not_eligible",
        score,
        p.source,
        p.store_key or "",
        p.product_id,
        p.variant_id or "",
        p.promotion_type,
        p.min_quantity or 0,
    )


# END_BLOCK_PROMOTIONS


# START_BLOCK_RANKING
def _at_time(candidate: DealCandidate, now: datetime, policy: FreshnessPolicy | None) -> DealCandidate:
    """Reassess the actual price and stock clocks after fan-in. Response time is not a payload clock."""
    info = candidate.offer.freshness
    if info is None and policy is None:
        return candidate
    if policy is None and (candidate.fresh is False or receipt_status(info) is False):
        return replace(candidate, fresh=False)
    assessment = assess_freshness(candidate.offer, policy or _OBSERVATION_ONLY, now=now)
    if policy and policy.verify_before_recommendation and assessment.verification_status == "card_verified":
        # A prior comparison is not a successful check for the current request.
        assessment.verification_status = "unknown"
        assessment.identity_verified = assessment.price_verified = assessment.stock_verified = False
    current = candidate.offer.model_copy(update={"freshness": assessment})
    return replace(candidate, offer=current, fresh=receipt_status(assessment))


def _listing_key(p: _Product) -> tuple[object, ...] | None:
    c, o = p.candidate, p.candidate.offer
    place = c.location
    if not o.store_key or (
        place is not None
        and (
            place.status != "observed"
            or place.price_scope != "store"
            or o.store_key not in place.store_keys
            or (place.selected_id and place.selected_id != o.store_key)
            or (place.region and c.region and place.region != c.region)
        )
    ):
        return None
    if p.pack and (uncertain_pack_size(o.title) or len(extract_quantities(o.title)) > 1):
        return None
    # Native SKU is store-local. The label and pack structure also separate implicit variants
    # (e.g. 2 × 125 g is not a single 250 g pack) when there is no separate variant ID.
    return (
        (o.source, o.store_key, (place.region if place else "") or c.region, o.product_id, o.variant_id),
        _fold(o.seller),
        tuple(_tokens(strip_quantity_tokens(o.title))),
        _fold(p.brand),
        p.gtin,
        o.identity.model_dump_json(exclude={"variant_attributes"}),
        tuple(sorted(o.identity.variant_attributes.items())),
        (o.sale_terms.basis, o.sale_terms.step_kg, c.quote_unit, p.unit, p.quantity),
        (o.sale_terms.weight_g, o.sale_terms.volume_ml) if p.unit is None else (),
        tuple(_pack_counts(o.title)),
    )


def _price_time(c: DealCandidate, now: datetime, *, direct: bool) -> datetime | None:
    info = c.offer.freshness
    if info is not None:
        # A fresh download or response must not re-date an older native price. A cached
        # receipt can be ordered only by the actual payload clocks it still carries.
        clocks = [t for t in (info.price_observed_at or info.source_observed_at, info.fetched_at) if t is not None]
        return min(clocks) if clocks and all(t <= now for t in clocks) else None
    # Only a qualified direct observation can stand in for a missing receipt, never a search response timestamp.
    observed = _utc(c.observed_at) if direct and c.fresh is True else None
    return observed if observed is not None and observed <= now else None


def _newer_price(candidate: DealCandidate, prior: DealCandidate, now: datetime, *, direct: bool) -> bool:
    current = _price_time(candidate, now, direct=direct)
    previous = _price_time(prior, now, direct=direct)
    return current is not None and (previous is None or current > previous)


def _current_products(products: list[_Product], now: datetime, *, direct: bool) -> Iterable[_Product]:
    denials: dict[tuple[object, ...], datetime | None] = {}
    for p in products:
        c = p.candidate
        if c.promo_denial != "confirmed" or not p.regular or any(not _restricted(t) for t in c.terms):
            continue
        key, observed = _listing_key(p), _price_time(c, now, direct=direct)
        if key is not None:
            prior = denials.get(key)
            if prior is None or (observed is not None and observed > prior):
                denials[key] = observed
    for p in products:
        c = p.candidate
        if denials and any(not _restricted(t) for t in c.terms):
            key = _listing_key(p)
            if key is not None and key in denials:
                observed = _price_time(c, now, direct=direct)
                denial = denials[key]
                # An unclocked denial cannot supersede a dated sale. In a tie, including two
                # unclocked opposing observations, neither can establish an active sale.
                if observed is None or (denial is not None and observed <= denial):
                    continue
        yield p


def _samples(
    req: DealRequest, candidates: Sequence[DealCandidate | MarketOffer], now: datetime, *, direct: bool = False
) -> list[_Product]:
    if now.tzinfo is None:
        raise ValueError("now must include a time zone")
    allowed = set(resolve_tokens(req.sources).ordered)
    eligible_sources = []
    for candidate in candidates:
        c = DealCandidate(candidate) if isinstance(candidate, MarketOffer) else candidate
        o = c.offer
        if o.source not in allowed or o.currency != "rub" or not o.product_id.strip() or not o.title.strip():
            continue
        if not c.terms:
            c = replace(c, terms=offer_candidate(o).terms)
        eligible_sources.append(_product(c))
    products: dict[tuple[object, ...], _Product] = {}
    for product in _current_products(eligible_sources, now, direct=direct):
        c, o = product.candidate, product.candidate.offer
        available, step = o.sale_terms.available, o.sale_terms.stock_step
        if req.in_stock_only and (o.in_stock is not True or (available is not None and step and available < step)):
            continue
        if not _matches(req, product):
            continue
        # The same SKU can appear in several topic feeds. Query history once for identical facts only.
        key = (
            o.source,
            o.store_key,
            c.region,
            o.product_id,
            o.variant_id,
            o.title,
            product.brand,
            product.category,
            product.gtin,
            product.unit,
            product.quantity,
            o.sale_terms,
            o.price_kind,
            o.price_native,
            o.price_rub,
            o.in_stock,
            c.terms,
            c.quote_unit,
            o.identity.model_dump_json(),
        )
        prior = products.get(key)
        if prior is None or _newer_price(c, prior.candidate, now, direct=direct):
            products[key] = product
    return [replace(p, candidate=_at_time(p.candidate, now, req.freshness)) for p in products.values()]


def _distinct(rows: Iterable[Quote], now: datetime, *, direct: bool) -> list[Quote]:
    # Rediscovery on another topic is not a new promotion. Never collapse two places or independent tiers.
    unique: dict[tuple[object, ...], Quote] = {}
    for quote in rows:
        row = quote.row
        key = (
            row.source,
            row.store_key,
            row.region,
            row.product_id,
            row.variant_id,
            row.gtin,
            row.title,
            row.sale_basis,
            row.package_quantity,
            row.unit_price_unit,
            row.price_role,
            *(
                getattr(row, k)
                for k in DealTerms.model_fields
                if k not in {"old_price_rub", "conditional_price_rub", "advertised_discount_pct"}
            ),
        )
        prior = unique.get(key)
        if prior is None or _newer_price(quote.candidate, prior.candidate, now, direct=direct):
            unique[key] = quote
    return list(unique.values())


def _ranked(req: DealRequest, sample: list[_Product], now: datetime, notes: list[str], *, direct: bool) -> list[Quote]:
    quotes = _distinct(_quotes(req, sample, now), now, direct=direct)
    matched = [q for q in quotes if _passes(req, q.row, now, notes)]
    return sorted(matched, key=lambda q: _sort_key(req, q.row))


def _size_json(value: DealResult | Promotion) -> int:
    return len(json.dumps(value.model_dump(mode="json"), ensure_ascii=False))


def _page(req: DealRequest, result: DealResult, rows: list[Promotion]) -> DealResult:
    # Reserve room for the trim diagnostic and cursor. Never truncate a product, condition or URL.
    room = ANSWER_CHAR_LIMIT - _size_json(result) - 250
    offset = int(req.cursor or 0)
    end = offset
    for item in rows[offset : offset + req.limit]:
        size = _size_json(item) + 2
        if room < size:
            if end > offset:
                result.warnings.append("info:page_trimmed: more whole rows available via next_cursor")
            else:
                end += 1  # Do not return an endless cursor loop on one oversized row.
                result.warnings.append("oversized_offer: omitted one row larger than the remaining answer budget")
            break
        room -= size
        end += 1
        (result.promotions if _primary(item) else result.alternatives).append(item)
    if end < len(rows):
        result.next_cursor = str(end)
    return result


# START_CONTRACT: rank_deals
# PURPOSE: Apply evidence and ranking to a finite sample, without changing inputs or reading a clock.
# INPUTS: Strict intent, ordinary offers or qualified candidates, an aware clock and optional coverage facts.
# OUTPUTS: Page of open promotions followed by annotated alternatives, with honest coverage.
# SIDE_EFFECTS: None.
# END_CONTRACT: rank_deals
def rank_deals(
    request: DealRequest,
    candidates: Sequence[DealCandidate | MarketOffer],
    *,
    now: datetime,
    source_outcomes: Sequence[SourceOutcome] = (),
    topics: Sequence[str] = (),
    warnings: Sequence[str] = (),
) -> DealResult:
    return _result(
        request,
        _samples(request, candidates, now, direct=True),
        now=now,
        source_outcomes=source_outcomes,
        topics=topics,
        warnings=warnings,
        offers_considered=len(candidates),
    )


def _result(
    request: DealRequest,
    products: list[_Product],
    *,
    now: datetime,
    source_outcomes: Sequence[SourceOutcome],
    topics: Sequence[str],
    warnings: Sequence[str],
    offers_considered: int,
    ranked: list[Quote] | None = None,
    checks: dict[tuple[object, ...], CardCheck] | None = None,
) -> DealResult:
    if now.tzinfo is None:
        raise ValueError("now must include a time zone")
    now = now.astimezone(UTC)
    queried = [s.source for s in source_outcomes if s.status != "not_installed"]
    failed = [s.source for s in source_outcomes if s.status != "ok" or s.requires_user_action or s.error_code]
    notes = [
        "bounded_search: first-page topic samples only, not a promotion catalog. Empty results do not rule out deals.",
        "info:cursor: pages the ranked sample, not store inventories; refreshed prices may change the order.",
        *warnings,
    ]
    if failed:
        notes.append("partial_sources: a search or requested card check was incomplete; see source_outcomes")
    if request.include_conditional:
        notes.append("info:conditional: alternatives are separate quotes, not applied or combined discounts")
    if request.sort_by == "savings":
        notes.append("info:savings: sorted by absolute posted difference, not guaranteed savings")
    if ranked is None:
        ranked = _ranked(request, products, now, notes, direct=True)
    rows = []
    for quote in ranked:
        check = checks.get(quote.key) if checks else None
        if request.freshness and request.freshness.verify_before_recommendation:
            # Keep the verified page and original offer bindings, but age both receipts after history I/O.
            current = _at_time(quote.candidate, now, request.freshness)
            fresh = quote.row.fresh if current.fresh is True else current.fresh
            updated = quote.row.model_copy(update={"freshness": current.offer.freshness, "fresh": fresh})
            quote = replace(quote, row=updated)
            if check:
                check = check.at_time(request.freshness, now)
        row = qualify_quote(quote, request.freshness, check)
        if check and check.matched:
            current = replace(quote.candidate, offer=check.offer, fresh=True)
            eligibility, _ = _eligibility(current, row, row.price_role, request.loyalty_profile or DealProfile(), now)
            row = row.model_copy(update={"eligibility": eligibility})
        rows.append(row)
    if any("promotion_unverified" in row.reasons or "freshness_required" in row.reasons for row in rows):
        notes.append("freshness: unconfirmed prices or promotion terms retained as alternatives only")
    for row in rows:
        if request.category and not row.category:
            row.reasons.append("category_in_title")
        if request.brand and not row.brand:
            row.reasons.append("brand_in_title")
    if request.sort_by == "unit_price" or request.max_unit_price_rub:
        units = {r.unit_price_unit for r in rows if r.unit_price_unit}
        if len(units) > 1:
            notes.append("unit_families: costs per kg, litre and piece are not comparable; unit sorting groups them")
        if any(_prices(r)[1] is None for r in rows):
            notes.append("unit_missing: quotes without a reliable denominator do not rank by unit price")
    if any(r.sale_basis != "pack" for r in rows):
        notes.append("weight_bases: weighted quotes describe sale units or rates, not guaranteed pack totals")
    if any(r.fresh is not True for r in rows):
        notes.append("freshness_unknown: check unconfirmed prices and stock before purchase")
    # Verification partitions the already ranked page. Re-sorting across its cursor would
    # repeat earlier rows and silently lose the current page's successfully rechecked quote.
    timestamps = [s.observed_at for s in source_outcomes] + [p.candidate.observed_at for p in products]
    latest = max((s for s in timestamps if _utc(s)), key=lambda s: _utc(s) or now, default=None)
    filters = request.model_dump(exclude={"loyalty_profile", "cursor", "location", "freshness"}, exclude_none=True)
    if request.freshness is not None:
        filters.update(request.freshness.model_dump())
    filters["loyalty_profile_used"] = request.loyalty_profile is not None
    return _page(
        request,
        DealResult(
            promotions=[],
            alternatives=[],
            filters=filters,
            sources_queried=queried,
            sources_failed=failed,
            source_outcomes=list(source_outcomes),
            search_sources=queried,
            topics=list(topics),
            per_topic_limit=_PER_TOPIC if topics else None,
            observed_at=latest,
            offers_considered=offers_considered,
            total_matches=len(rows),
            next_cursor=None,
            warnings=bound_warnings(notes, limit=16),
        ),
        rows,
    )


# END_BLOCK_RANKING


# START_BLOCK_SEARCH
RunSource = Callable[[str, str, int], Awaitable[tuple[SourceOutcome, list[MarketOffer]]]]
ResolveSources = Callable[[list[str] | None, set[str] | None], tuple[list[str], list[str]]]
History = Callable[[DealCandidate], PriceHistoryAnalysis | None]
Freshness = Callable[[DealCandidate], bool | None]


def _topics(request: DealRequest) -> list[str]:
    if request.query:
        return [request.query]
    if request.categories:
        labels = (f"{category} {request.brand or ''}".strip() for category in request.categories)
        return list(dict.fromkeys(labels))
    return [request.brand] if request.brand else list(_DEFAULT_TOPICS)


def _combined(prior: SourceOutcome | None, current: SourceOutcome, topic: int, total: int, count: int) -> SourceOutcome:
    """One outcome per store, including any late interruption and the offers that arrived before it."""
    notes = [*(prior.warnings if prior else []), *current.warnings]
    # Normal compare warnings can contain prices of excluded products. Preserve failure diagnostics only.
    notes = [n for n in notes if not n.startswith(("info:conditional_price_available:", "conditional_price:"))]
    detail = bound_warnings([current.detail], limit=1)
    return current.model_copy(
        update={
            "offers_returned": count + (prior.offers_returned if prior else 0),
            "elapsed_ms": current.elapsed_ms + (prior.elapsed_ms if prior else 0),
            "warnings": bound_warnings(notes, limit=2),
            "detail": f"topic {topic}/{total}: {detail[0] if detail else current.status}",
        }
    )


def _enrich(p: _Product, history: History | None, freshness: Freshness | None, notes: list[str]) -> _Product:
    c = p.candidate
    if freshness is not None:
        try:
            additional = freshness(c)
            # A caller may tighten a known age, but cannot freshen an expired or undated receipt.
            if c.offer.freshness is None or c.fresh is True or additional is False:
                c = replace(c, fresh=additional)
        except Exception:
            c = replace(c, fresh=None if c.fresh is not False else False)
            notes.append("freshness_unavailable: could not establish the age of a quote")
    o = c.offer
    if (
        history is not None
        and c.fresh is True
        and _regular(o)
        and o.in_stock is True
        and o.product_id
        and o.store_key
        and p.pack
        and p.quantity
    ):
        try:
            c = replace(c, history=history(c))
        except Exception:
            # DB errors can contain private local paths. The public search is still useful.
            notes.append("history_unavailable: a comparable prior price could not be read")
    return replace(p, candidate=c)


async def _local_history(
    products: list[_Product],
    request: DealRequest,
    now: datetime,
    notes: list[str],
) -> list[_Product]:
    buyer = request.loyalty_profile or DealProfile()
    inputs = []
    for product in products:
        c = product.candidate
        if c.fresh is not True or not product.pack or not product.regular or not product.unit or not product.quantity:
            continue
        public = [term for term in c.terms if not _restricted(term)] or [DealTerms()]
        if all(_eligibility(c, term, "ordinary", buyer, now)[0] == "eligible" for term in public):
            inputs.append((c, product.unit, product.quantity))
    if not inputs:
        return products
    try:
        evidence = await deal_history(inputs, now=now, include_conditional=request.include_conditional)
    except Exception:
        notes.append("history_unavailable: local scoped history could not be read or saved")
        return products
    return [
        replace(p, candidate=replace(p.candidate, history=evidence[id(p.candidate)]))
        if id(p.candidate) in evidence
        else p
        for p in products
    ]


async def _checked_history(
    request: DealRequest,
    products: list[_Product],
    ranked: list[Quote],
    checks: dict[tuple[object, ...], CardCheck],
    moment: datetime,
    notes: list[str],
) -> list[Quote]:
    """Store only corroborated search observations, never an unverified or re-dated cached quote."""
    verified = {key for key, status in checks.items() if status.matched}
    checked_offers = {id(q.candidate.offer) for q in ranked if q.key in verified}
    scoped = []
    for product in products:
        if id(product.candidate.offer) not in checked_offers:
            continue
        # Filters or pagination may hide another restriction carried by the same listing. Never
        # store that rate based on proof of a different role, even with the same product ID.
        required = {quote.key for quote in _quotes(request, [product], moment)}
        if required and required <= verified:
            scoped.append(product)
    historical = await _local_history(scoped, request, moment, notes)
    updated = {q.key: q for q in _quotes(request, historical, moment)}
    return [updated.get(q.key, q) for q in ranked]


# START_CONTRACT: search_deals
# PURPOSE: Gather a bounded sample through the normal comparison registry, authorization and isolation.
# INPUTS: Strict request, injectable server dispatch, optional scoped history/freshness readers and clock.
# OUTPUTS: Typed page, including all source failures and explicit non-catalog coverage.
# SIDE_EFFECTS: Public searches, optional bounded verification and consent-only history. No raw logs.
# END_CONTRACT: search_deals
async def search_deals(
    request: DealRequest,
    *,
    run_source: RunSource | None = None,
    resolve_sources: ResolveSources | None = None,
    history: History | None = None,
    freshness: Freshness | None = None,
    verify_offer: VerifyOffer | None = None,
    verification_timeout_s: float = 45.0,
    now: datetime | None = None,
    overall_timeout_s: float | None = None,
) -> DealResult:
    if now is not None and now.tzinfo is None:
        raise ValueError("now must include a time zone")
    if run_source is None or resolve_sources is None:
        # A local import keeps pure clients independent of server startup and optional connector discovery.
        from compare_connector import server

        if run_source is None and verify_offer is None:
            verify_offer = server.compare_verify_offer
        run_source = run_source or server._run_source
        resolve_sources = resolve_sources or server._resolve_compare_sources
        if overall_timeout_s is None:
            overall_timeout_s = server.OVERALL_TIMEOUT_S
    chosen = selected()
    active, missing = resolve_sources(request.sources, chosen)
    requested = set(resolve_tokens(request.sources).ordered)
    if any(
        name not in GROCERY or name not in requested or (chosen is not None and name not in chosen) for name in active
    ):
        raise ValueError("source outside the selected grocery stores")
    topics = _topics(request)
    deadline = asyncio.get_running_loop().time() + overall_timeout_s if overall_timeout_s else None
    notes: list[str] = []
    candidates: list[DealCandidate] = []
    outcomes: dict[str, SourceOutcome] = {}
    considered = 0
    # Complete answers to this finite set of searches do not imply an exhaustive promotion catalog.
    expected = requested if chosen is None else requested & chosen
    covered = not missing and set(active) == expected and len(active) == len(expected)

    async def wave(names: list[str], text: str, budget: float | None) -> list[tuple[SourceOutcome, list[MarketOffer]]]:
        return await gather_sources(names, lambda name: run_source(name, text, _PER_TOPIC), overall_timeout_s=budget)

    # Each wave launches at most one call per store. Never retry a failed or paused source on a new topic.
    for index, topic in enumerate(topics, start=1):
        if not active:
            break
        remaining = deadline - asyncio.get_running_loop().time() if deadline else None
        if remaining is not None and remaining <= 0:
            covered = False
            for name in active:
                timeout = SourceOutcome(
                    source=name,
                    status="timeout",
                    error_code="timeout",
                    retryable=True,
                    detail="overall search budget exhausted before this topic",
                )
                outcomes[name] = _combined(outcomes.get(name), timeout, index, len(topics), 0)
            break
        with collect_native() as native:
            results = await wave(active, topic, remaining)
            next_wave = []
            for name, (outcome, offers) in zip(active, results, strict=True):
                if outcome.source != name:
                    outcome = SourceOutcome(
                        source=name,
                        status="error",
                        error_code="parser_drift",
                        detail="unexpected source in search result",
                    )
                    offers = []
                considered += len(offers)
                outcomes[name] = _combined(outcomes.get(name), outcome, index, len(topics), len(offers))
                if outcome.status != "ok" or outcome.requires_user_action or outcome.error_code:
                    covered = False
                    continue
                if (
                    health_warnings(outcome.warnings)
                    or outcome.offers_returned != len(offers)
                    or len(offers) > _PER_TOPIC
                ):
                    covered = False
                next_wave.append(name)
                for offer in offers[:_PER_TOPIC]:
                    if offer.source != name:
                        covered = False
                        notes.append("source_mismatch: excluded a quote attributed to another source")
                        continue
                    candidate = native.get(id(offer)) or offer_candidate(offer)
                    candidates.append(
                        replace(
                            candidate,
                            observed_at=outcome.observed_at,
                            region=outcome.region,
                            location=getattr(outcome, "location", None),
                        )
                    )
            active = next_wave
    for name in missing:
        outcomes[name] = SourceOutcome(source=name, status="not_installed", detail="connector unavailable")
    moment = now or datetime.now(UTC)
    enriched = [_enrich(p, history, freshness, notes) for p in _samples(request, candidates, moment)]
    verify = request.freshness is not None and request.freshness.verify_before_recommendation
    if history is None and covered and not verify:
        enriched = await _local_history(enriched, request, moment, notes)
    if request.freshness and not verify:
        # Age eligible rows before computing savings: a peer may have expired during the same wait.
        moment = now or datetime.now(UTC)
        enriched = [
            replace(p, candidate=_at_time(p.candidate, moment, request.freshness)) if p.candidate.fresh is True else p
            for p in enriched
        ]
    ranked = _ranked(request, enriched, moment, notes, direct=False)
    if deadline is not None:
        verification_timeout_s = min(verification_timeout_s, deadline - asyncio.get_running_loop().time())
    interruptions: dict[str, SourceOutcome] = {}
    checks = await verify_quotes(
        ranked,
        request,
        verify_offer=verify_offer,
        timeout_s=verification_timeout_s,
        now=now,
        paused={s.source for s in outcomes.values() if s.status != "ok" or s.requires_user_action or s.error_code},
        interruptions=interruptions,
    )
    if history is None and covered and not interruptions and verify and checks:
        ranked = await _checked_history(request, enriched, ranked, checks, moment, notes)
    return _result(
        request,
        enriched,
        now=(now or datetime.now(UTC)) if verify else moment,
        ranked=ranked,
        checks=checks,
        source_outcomes=interrupted_sources(outcomes.values(), interruptions),
        topics=topics,
        warnings=notes,
        offers_considered=considered,
    )


# END_BLOCK_SEARCH
