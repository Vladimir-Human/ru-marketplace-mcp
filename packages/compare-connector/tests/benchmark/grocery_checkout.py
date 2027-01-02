"""Independent gate for the deals actually returned and the cost of the proposed checkout.

START_MODULE_CONTRACT
PURPOSE: Measure post-filter discovery and ordinary versus qualified payment, not just price fields.
SCOPE: Fixed, pinned candidate pools and controlled domain examples. No marketplace or history DB.
DEPENDS: grocery; compare_connector.deals, deal_models, shopping, basket, basket_lines, checkout,
         checkout_context, freshness, grocery_pricing, models_output, promotion_rules; stdlib.
LINKS: M-GROCERY-BENCHMARK; R-GROCERY-BENCHMARK.replay; R-GROCERY-BENCHMARK.promotions;
       R-COMPARE-GROCERY-DEALS.ranking; R-COMPARE-CHECKOUT.delivery; R-BASKET-PROMOTIONS.compatibility;
       R-GROCERY-PRICING.offer; R-OFFER-FRESHNESS.policy; R-OFFLINE.
END_MODULE_CONTRACT
START_MODULE_MAP
  _discover: Use the real topic, native-term, filtering and pagination pipeline with a bounded local source.
  _eligibility: Test a retained per-pack term on its exact quantity and storefront.
  _checkout: Compare full payments after choosing branch assignments and compatible benefits.
  _freshness: Reassess separate clocks and select between a cheap quote and a fresh alternative.
  load_cases / score_pricing / run_pricing: Reject ambiguous labels; report independent denominators.
END_MODULE_MAP
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from typing import Any

import grocery
from compare_connector import checkout, deals, shopping
from compare_connector.basket import aggregate_basket
from compare_connector.basket_lines import BasketLine, BasketPlan
from compare_connector.checkout_context import CheckoutRequest
from compare_connector.deal_models import DealRequest
from compare_connector.freshness import FreshnessPolicy, assess_freshness
from compare_connector.grocery_pricing import price_offer
from compare_connector.isolation import _format_success_outcome
from compare_connector.models_output import MarketOffer, OfferFreshness, SaleTerms, SourceOutcome
from compare_connector.promotion_rules import ShopperProfile

CASES = Path(__file__).with_name("grocery_pricing_cases.json")
_FLOORS = {"discovery": 7, "eligibility": 8, "delivery": 4, "compatibility": 5, "freshness": 6}
_LANES = ("promotions", "alternatives")
_QUOTE_FIELDS = {
    "source",
    "store_key",
    "product_id",
    "promotion_type",
    "price_role",
    "regular_price_rub",
    "promotion_price_rub",
    "conditional_price_rub",
    "min_quantity",
    "loyalty_program",
    "eligibility",
    "history_status",
}
Row = dict[str, Any]


# START_BLOCK_DISCOVERY
async def _discover(case: Row, source: str, native: Any, now: datetime) -> Row:
    """The same sampled pool is deliberately reused across filters, never claimed as a new search result."""
    names = [source]
    if "timeout" in case:
        names.append(case["timeout"])
    request = DealRequest(sources=names, **case["request"])
    calls = {}

    async def replay(name: str, topic: str, limit: int):
        if name in calls or name not in names or not 1 <= limit <= 12:
            raise ValueError("unexpected discovery request")
        calls[name] = topic
        if name != source:
            return SourceOutcome(source=name, status="timeout", error_code="timeout"), []
        # Adapt while search_deals is collecting native evidence, not before its request-local context.
        batch = await grocery._adapt(name, native, limit)
        return _format_success_outcome(name, batch, "", 0)

    page = await deals.search_deals(
        request,
        run_source=replay,
        resolve_sources=lambda requested, chosen: (list(requested), []),
        history=lambda _: None,
        now=now,
    )
    if calls.keys() != set(names) or any([topic] != page.topics for topic in calls.values()) or page.catalog_sources:
        raise ValueError("sample coverage does not match actual calls")
    facts = page.model_dump(
        include={"topics", "offers_considered", "total_matches", "complete", "next_cursor", "sources_failed"}
    )
    for lane in _LANES:
        facts[lane] = [quote.model_dump(include=_QUOTE_FIELDS) for quote in getattr(page, lane)]
    return facts


async def _eligibility(case: Row, feed: tuple[str, Any] | None) -> Row:
    profile = ShopperProfile.model_validate(case["profile"])
    if feed is None:
        offer = MarketOffer.model_validate(case["offer"])
    else:
        source, native = feed
        location = {"stores": {source: str(native.store_id)}}
        with shopping.scenario({"location": location, "checkout": {"profile": profile}}):
            offers = await grocery._adapt(source, native)
        (offer,) = [item for item in offers if item.product_id == case["product_id"]]
        if "substituted_point" in case:
            # Counterexample: move the quote, not its retained qualification, to a different store.
            offer = offer.model_copy(update={"store_key": case["substituted_point"]})
    payment = price_offer(offer, profile=profile, quantity=case["quantity"])
    (term,) = payment.applications
    return {
        "kind": term.kind,
        "eligibility": term.eligibility,
        "applied": term.applied,
        "total_rub": payment.total_rub,
        "qualifying_total_rub": term.qualifying_total_rub,
    }


# END_BLOCK_DISCOVERY
# START_BLOCK_CONTROLLED_CHECKOUT
def _checkout(case: Row, manifest: Row) -> Row:
    """Two whole packs, one of each SKU. A chain has one or two points, with branch-local rules."""
    catalog = manifest["catalogs"][case["catalog"]]
    if not 1 <= len(catalog) <= 2 or any(len(prices) != 2 for prices in catalog.values()):
        raise ValueError("expected one price per SKU at each point")
    items = {"milk": "молоко", "tea": "чай"}
    plan = BasketPlan(items=[BasketLine(query=q, unit="package", quantity=1) for q in items.values()])
    responses = []
    for index, (sku, query) in enumerate(items.items()):
        offers = [
            MarketOffer(
                source="globus",
                store_key=store,
                product_id=f"{sku}-{store}",
                title=query,
                price_rub=prices[index],
                in_stock=True,
                sale_terms=SaleTerms(available=1),
            )
            for store, prices in catalog.items()
        ]
        responses.append(grocery._comparison(query, {"globus": offers}))
    request = CheckoutRequest(
        profile=ShopperProfile(),
        rules=[manifest["rules"][key] for key in case.get("rules", [])],
        delivery={"rates": case["rates"]} if "rates" in case else None,
    )
    basket = aggregate_basket(list(items.values()), responses, sources_queried=["globus"], plan=plan)
    report = checkout.plan_checkout(basket, responses, request=request, plan=plan)
    facts = report.model_dump(include={"complete", "standard_goods_rub", "personalized_goods_rub"})
    facts["stores"] = sorted(order.store_key for order in report.selected)
    facts["applied"] = sorted(
        term.promotion_id for order in report.selected for term in order.applications if term.applied
    )
    if report.delivery is not None:
        facts.update(
            standard_total_rub=report.standard_total_rub,
            total_rub=report.total_rub,
            extra_rub=report.delivery.plans[0].extra_rub if report.delivery.plans else None,
            recommendation=report.delivery.recommendation,
        )
    return facts


def _freshness(case: Row, now: datetime) -> Row:
    policy = FreshnessPolicy(require_fresh=True, max_age_s=300)
    trial = MarketOffer(
        source="globus",
        store_key="A",
        product_id="milk-A",
        title="молоко 1 л",
        price_rub=90,
        in_stock=case["in_stock"],
        freshness=OfferFreshness.model_validate(case["clock"]),
    )
    peer = MarketOffer(
        source="globus",
        store_key="B",
        product_id="milk-B",
        title="молоко 1 л",
        price_rub=120,
        in_stock=True,
        freshness=OfferFreshness(fetched_at=now),
    )
    for offer in (trial, peer):
        offer.freshness = assess_freshness(offer, policy, now=now)
    pool = grocery._comparison("молоко", {"globus": [trial, peer]}, in_stock_only=True)
    result = checkout.personalized_shelf(pool, profile=ShopperProfile(), in_stock_only=True, freshness=policy)
    return {
        "price_status": trial.freshness.price_status,
        "stock_status": trial.freshness.stock_status,
        "winner_rub": result.personalized_price_rub,
    }


# END_BLOCK_CONTROLLED_CHECKOUT
# START_BLOCK_GATE
def load_cases(text: str) -> Row:
    """One unambiguous field per object, including inside expected and actual typed facts."""

    def unique(pairs: list[tuple[str, Any]]) -> Row:
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("duplicate grocery case field")
        return obj

    manifest = json.loads(text, object_pairs_hook=unique)
    if not isinstance(manifest, dict) or type(manifest.get("version")) is not int or manifest["version"] != 1:
        raise ValueError("unsupported grocery manifest")
    return manifest


def _same(left: Any, right: Any) -> bool:
    """Exact amounts and roles including inside a returned list. A flag never stands for zero or one."""
    if isinstance(left, dict):
        return (
            isinstance(right, dict) and left.keys() == right.keys() and all(_same(v, right[k]) for k, v in left.items())
        )
    if isinstance(left, list):
        return (
            isinstance(right, list)
            and len(left) == len(right)
            and all(_same(a, b) for a, b in zip(left, right, strict=True))
        )
    return left == right and isinstance(left, bool) == isinstance(right, bool)


def _identities(facts: Row) -> Counter[tuple]:
    # A conditional price leaking to the public lane is both a false positive and a missed alternative.
    return Counter(
        (lane, q["source"], q["store_key"], q["product_id"], q["price_role"], q["promotion_type"])
        for lane in _LANES
        for q in facts[lane]
    )


def score_pricing(rows: list[Row], reserved_ids: Iterable[str] = ()) -> Row:
    """An identity is a hit only within its own scenario. A duplicate prediction contributes a false positive."""
    seen = set(reserved_ids)
    errors = []
    votes: dict[str, list[bool]] = {group: [] for group in _FLOORS}
    distinct = set()
    expected_count = returned_count = hits = 0
    for row in rows:
        key, group, expected, actual = row["case_id"], row["group"], row["expected"], row["actual"]
        if key in seen or group not in votes or not expected or expected.keys() != actual.keys():
            raise ValueError("duplicate, incomplete or unrecognised pricing observation")
        seen.add(key)
        if group == "discovery":
            wanted, returned = _identities(expected), _identities(actual)
            if any(n > 1 for n in wanted.values()):
                raise ValueError("duplicate labelled promotion")
            distinct.update(wanted)
            expected_count += wanted.total()
            returned_count += returned.total()
            hits += (wanted & returned).total()
        wrong = [field for field, value in expected.items() if not _same(value, actual[field])]
        votes[group].append(not wrong)
        for field in wrong:
            errors.append({"case_id": key, "field": field, "expected": expected[field], "actual": actual[field]})
    gaps = [group for group, floor in _FLOORS.items() if len(votes[group]) < floor]
    if expected_count < 8:
        gaps.append("labelled_deals")
    if len(distinct) < 4:
        gaps.append("distinct_labelled_deals")
    metrics = {}
    for group, checks in votes.items():
        name = "offer_freshness_accuracy" if group == "freshness" else f"{group}_accuracy"
        metrics[name] = grocery._metric(name, checks)
    for label, total in (("precision", returned_count), ("recall", expected_count)):
        name = f"promotion_discovery_{label}"
        metrics[name] = grocery._metric(name, [True] * hits + [False] * (total - hits))
    failed = sorted(name for name, metric in metrics.items() if metric["meets_threshold"] is False)
    return {
        "passed": not errors and not gaps and not failed,
        "failed_metrics": failed,
        "metrics": metrics,
        "errors": errors,
        "cases": rows,
        "insufficient_support": gaps,
        "minimum_support": {**_FLOORS, "labelled_deals": 8, "distinct_labelled_deals": 4},
        "coverage": {
            "catalog_complete": False,
            "cases": len(rows),
            "distinct_labelled_deals": len(distinct),
            "labelled_deals": expected_count,
            "returned_deals": returned_count,
            "matched_deals": hits,
        },
    }


async def run_pricing(*, reserved_ids: Iterable[str] = ()) -> Row:
    """Run the additional gate separately: the original frozen score and its denominators stay intact.

    START_CONTRACT: run_pricing
    INPUTS: Bounded local labels; pinned captures by alias, declared pack prices, rates and controlled UTC clocks.
    OUTPUTS: Decision metrics, rejected evidence and case-level diagnostics, not raw upstream or profile data.
    SIDE_EFFECTS: Reads reviewed fixtures, never invokes marketplace transports or a price ledger.
    END_CONTRACT: run_pricing
    """
    manifest = load_cases(CASES.read_text(encoding="utf-8"))
    now = datetime.fromisoformat(manifest["now"])
    captures = load_cases(grocery.CASES.read_text(encoding="utf-8"))["captures"]
    feeds = {}
    pins = {}
    rows = []
    for group in _FLOORS:
        if len(manifest[group]) > 32:
            raise ValueError("too many pricing cases")
        for case in manifest[group]:
            key = case["case_id"]
            feed = case.get("feed")
            if feed is not None and feed not in feeds:
                with grocery._stage(key, "capture"):
                    spec = captures[feed]
                    payload, pins[feed] = grocery.read_capture(spec)
                    feeds[feed] = (spec["source"], grocery._parse(spec, payload))
            with grocery._stage(key, group):
                expected = case["expected"].copy()
                if group == "discovery":
                    for lane in _LANES:
                        expected[lane] = [manifest["quotes"][q] for q in expected[lane]]
                    actual = await _discover(case, *feeds[feed], now)
                elif group == "eligibility":
                    actual = await _eligibility(case, feeds.get(feed))
                elif group == "freshness":
                    actual = _freshness(case, now)
                else:
                    actual = _checkout(case, manifest)
                rows.append({"case_id": key, "group": group, "feed": feed, "expected": expected, "actual": actual})
    report = score_pricing(rows, reserved_ids)
    report.update(
        version=manifest["version"],
        captures=pins,
        scope="Per-request promotions and alternatives in fixed candidate pools. Controlled buyer, point, tariff, rule and clock scenarios.",
        unmeasured=[
            "live retrieval or exhaustive catalog recall",
            "actual account eligibility or charged fees",
            "live stock, shop update timestamps and card rechecks",
        ],
    )
    return report


# END_BLOCK_GATE
