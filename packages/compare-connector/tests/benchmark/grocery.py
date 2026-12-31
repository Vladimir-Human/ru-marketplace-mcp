"""Grocery quality gate: what can a buyer actually buy from the labelled candidate pools?

START_MODULE_CONTRACT
PURPOSE: Replay pinned parser inputs and typed counterexamples; measure matches, price roles and checkout.
SCOPE: Offline only. The catalog samples are trimmed, not exhaustive. No server, history DB or transport.
DEPENDS: mcp_core.sources, price_history; compare_connector adapters, basket, decide, isolation, output models,
         query_norm, code_lookup, intel_hooks, conditional_summary; registry parsers and output models; Pydantic.
LINKS: M-GROCERY-BENCHMARK; M-ADAPTERS-GROCERY; M-COMPARE-BASKET; M-COMPARE-DECIDE; M-PRICE-HISTORY;
       R-GROCERY-BENCHMARK.replay; R-GROCERY-BENCHMARK.quality; R-GROCERY-BENCHMARK.promotions;
       R-OFFLINE; R-FIXTURES; R-NO-FABRICATION.
END_MODULE_CONTRACT
START_MODULE_MAP
  Observation / score: Normalize a reviewed match alias, keep cost roles distinct and track unsupported rates.
  read_capture / _parse / _adapt: Verify provenance, then feed native typed answers to the real adapters.
  _comparison / _probe: Judge offer and promotion signals as well as everyday rank and disclosure.
  _basket / _matches: Check eligible alternatives, quantities, storefronts and one-order versus split spend.
  _history: Exercise the production detector with controlled in-memory price series.
  _stage / ReplayError: Name broken replay inputs and stages without disclosing exception contents.
  run_suite: Frozen corpus, required support and additive observations from reviewed tests only.
END_MODULE_MAP
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import date
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from compare_connector import adapters
from compare_connector.adapt import OfferBatch
from compare_connector.basket import aggregate_basket, fit_basket_response, prepare_basket
from compare_connector.basket_lines import BasketLine, BasketPlan, quote_line
from compare_connector.code_lookup import detect_product_code
from compare_connector.conditional_summary import summarize_conditional_savings
from compare_connector.decide import ResponseOptions, basket_candidates, build_response
from compare_connector.intel_hooks import enrich_compare_response
from compare_connector.isolation import _format_success_outcome
from compare_connector.models_output import CompareResponse, MarketOffer, SourceOutcome
from compare_connector.query_norm import analyze_query
from mcp_core.price_history import PriceObservation, analyze_price_history
from mcp_core.sources import BY_NAME, CATEGORY_PRESETS
from pydantic import BaseModel, ConfigDict, Field, field_validator

CASES = Path(__file__).with_name("grocery_cases.json")
PACKAGES = Path(__file__).resolve().parents[3]
VERSION = 1
Fact = str | int | float | bool | None
Row = dict[str, Any]


# START_BLOCK_LABELS
# These reviewed flags gate exact agreement only. A variant or pack is not a product
# verdict, price verification is not freshness, and a promotion need not reduce cash spend.
_REPLAY_FLAGS = {"variant_match", "package_match", "price_verified", "promotion_applied"}


class Observation(BaseModel):
    """The extension seam. No titles, URLs, review text or raw payloads pass through it."""

    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    case_id: str = Field(pattern=r"^[a-z][a-z0-9_-]{2,63}$")
    version: int = Field(default=VERSION, ge=VERSION, le=VERSION)
    category: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,47}$")
    group: str = Field(default="extension", pattern=r"^[a-z][a-z0-9_-]{0,47}$")
    source: str = "domain"
    fixture_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    captured_at: str | None = None
    extraction: str = "domain"
    feeds: list[str] = Field(default_factory=list)
    expected: dict[str, Fact] = Field(min_length=1)
    actual: dict[str, Fact]

    @field_validator("expected", "actual")
    @classmethod
    def _reviewed_keys(cls, values: dict[str, Fact]) -> dict[str, Fact]:
        amount = values.get("basket_total_rub")
        if amount is not None and (type(amount) not in (float, int) or not 0 < amount <= 1e12):
            raise ValueError("invalid reviewed basket amount")
        # ReplayRow names the same match decision differently. Never silently pick one of two labels.
        if "product_match" in values:
            if "matched" in values:
                raise ValueError("product_match / matched collision")
            values = {"matched" if key == "product_match" else key: value for key, value in values.items()}
        for key, value in values.items():
            if (key in _REPLAY_FLAGS or key == "matched") and value is not None and not isinstance(value, bool):
                raise ValueError("expected a boolean or null for a reviewed flag")
        return values


# One case is one vote per dimension, even if checking several related fields.
_FIELDS = {
    "product_identification_accuracy": {"source", "product_id", "cheapest_id"},
    "candidate_coverage": {"count", "candidate_id", "complete"},
    "unit_price_accuracy": {"unit_price_rub", "native_unit_price_rub", "unit_price_unit"},
    "package_quantity_accuracy": {"package_quantity", "unit_price_unit"},
    "price_role_accuracy": {
        "price_rub",
        "price_native",
        "price_kind",
        "conditional_note",
        "old_price_rub",
        "card_price_rub",
        "offline_price_rub",
        "price_per_100g_rub",
        "first_order_price_rub",
        "wholesale_price_rub",
        "conditional_price_rub",
        "conditional_kind",
    },
    "availability_accuracy": {"in_stock", "available_sale_units"},
    "store_identity_accuracy": {"store_key", "store_mismatch", "best_single_store", "best_store_key"},
    "purchase_quantity_accuracy": {"sale_units", "basis", "purchased_quantity", "surplus", "estimated"},
    "basket_calculation_accuracy": {
        "basket_total_rub",  # An unspecific reviewed amount is neither a split nor a single-store claim.
        "best_single_store_total_rub",
        "split_basket_total_rub",
        "split_savings_rub",
        "split_complete",
    },
    "final_price_accuracy": {"line_total_rub", "regular_total_rub"},
    "promotion_type_accuracy": {"promotion_type"},
    "promotion_applicability_accuracy": {
        "applied_min_qty",
        "discount_applied",
        "promo_condition",
        "wholesale_min_qty",
        "wholesale_channel",
    },
    "historical_evidence_accuracy": {
        "suspicious_discount",
        "warning_codes",
        "median_price_rub",
        "delta_vs_median_rub",
        "trend",
    },
    "offer_freshness_accuracy": {"freshness", "cache_hit", "fetched_at", "cache_age_seconds", "source_updated_at"},
}
_FACTS = {"matched", *_REPLAY_FLAGS}.union(*_FIELDS.values())
_RATES = (
    "product_matching_precision",
    "product_matching_recall",
    "attribute_mismatch_rate",
    "promotion_discovery_precision",
    "promotion_discovery_recall",
    "false_discount_rate",
    "unknown_preservation",
)
_MAXIMUM = {"attribute_mismatch_rate", "false_discount_rate"}


def _rates(votes: dict[str, list[bool]], case: Observation) -> None:
    """Do not count negatives as precision successes, or abstentions as matches."""
    if "matched" in case.expected:
        wanted = case.expected["matched"]
        if not isinstance(wanted, bool):
            raise ValueError("a match control needs a boolean label")
        predicted = case.actual.get("matched") is True
        if predicted:
            votes["product_matching_precision"].append(wanted)
        if wanted:
            votes["product_matching_recall"].append(predicted)
        else:
            votes["attribute_mismatch_rate"].append(predicted)
    if "promotion_type" in case.expected:
        labelled = case.expected["promotion_type"] is not None
        detected = case.actual.get("promotion_type") is not None
        if detected:
            votes["promotion_discovery_precision"].append(labelled)
        if labelled:
            votes["promotion_discovery_recall"].append(detected)
    if case.actual.get("discount_applied") is True:
        votes["false_discount_rate"].append(case.expected["discount_applied"] is not True)


def _metric(name: str, votes: list[bool]) -> Row:
    n = len(votes)
    numerator = sum(votes)
    value = numerator / n if n else None
    threshold = 0 if name in _MAXIMUM else 1
    meets = None
    if value is not None:
        meets = value <= threshold if name in _MAXIMUM else value >= threshold
    return {
        "numerator": numerator,
        "denominator": n,
        "value": value,
        "threshold": threshold,
        "meets_threshold": meets,
        "direction": "max" if name in _MAXIMUM else "min",
    }


def score(rows: Iterable[Row]) -> Row:
    """Strict, exact gates. A missing prediction differs from an explicit unknown; True is not one rouble.

    START_CONTRACT: score
    INPUTS: Nonempty unique case IDs, reviewed scalar labels, independently observed facts.
    OUTPUTS: Numerators and denominators; absent evidence scores null. Errors retain case and field.
    SIDE_EFFECTS: None.
    END_CONTRACT: score
    """
    votes: dict[str, list[bool]] = {key: [] for key in (*_FIELDS, *_RATES)}
    cases: dict[str, Row] = {}
    errors: list[Row] = []
    for row in rows:
        case = Observation.model_validate(row)
        if case.case_id in cases or case.expected.keys() - _FACTS or case.actual.keys() - case.expected.keys():
            raise ValueError(f"duplicate case or unrecognised fact: {case.case_id}")
        wrong = []
        for field, expected in case.expected.items():
            actual = case.actual.get(field)
            missing = field not in case.actual
            same = not missing and actual == expected and isinstance(expected, bool) == isinstance(actual, bool)
            if expected is None:
                votes["unknown_preservation"].append(same)
            if not same:
                wrong.append(field)
                error = {"case_id": case.case_id, "field": field, "expected": expected, "actual": actual}
                if missing:
                    error["missing"] = True
                errors.append(error)
        for name, fields in _FIELDS.items():
            if fields.intersection(case.expected):
                votes[name].append(fields.isdisjoint(wrong))
        _rates(votes, case)
        cases[case.case_id] = {**case.model_dump(), "errors": wrong}
    if not cases:
        raise ValueError("empty grocery benchmark")
    metrics = {name: _metric(name, values) for name, values in votes.items()}
    failed = sorted(name for name, metric in metrics.items() if metric["meets_threshold"] is False)
    return {
        "passed": not errors and not failed,
        "failed_metrics": failed,
        "metrics": metrics,
        "errors": errors,
        "cases": list(cases.values()),
    }


def _row(spec: Row, group: str, facts: Row, **provenance: Any) -> Row:
    expected = spec["expected"]
    return {
        "case_id": spec["case_id"],
        "group": group,
        **provenance,
        "expected": expected,
        "actual": {key: facts[key] for key in expected if key in facts},
    }


# END_BLOCK_LABELS
# START_BLOCK_CAPTURE_REPLAY
def read_capture(spec: Row) -> tuple[Any, Row]:
    """Read only registered grocery search fixtures; require both independent pins and the dated sidecar."""
    source, name = spec["source"], spec["file"]
    if source not in CATEGORY_PRESETS["grocery"] or not re.fullmatch(r"search_[a-z0-9_]+[.](json|html)", name):
        raise ValueError("not a grocery search fixture")
    path = PACKAGES / BY_NAME[source].package / "tests" / "fixtures" / name
    sidecar = json.loads(path.with_suffix(".provenance.json").read_text(encoding="utf-8"))
    raw = path.read_bytes()
    # Same Windows line-ending rule as check_provenance; no stale-pin exceptions here.
    lf = raw.replace(b"\r\n", b"\n")
    digests = {hashlib.sha256(data).hexdigest() for data in (raw, lf, lf.replace(b"\n", b"\r\n"))}
    pin = spec["fixture_sha256"]
    if pin not in digests or pin != sidecar.get("sha256") or not sidecar.get("method"):
        raise ValueError(f"missing provenance or mismatched pin: {source}/{name}")
    meta = {
        "source": source,
        "extraction": path.suffix[1:],
        "fixture_sha256": pin,
        "captured_at": date.fromisoformat(sidecar["captured_at"]).isoformat(),
    }
    return (json.loads(raw) if path.suffix == ".json" else raw.decode("utf-8")), meta


def _parse(spec: Row, raw: Any) -> Any:
    """Only parser and output modules. The few request-side store IDs come from the capture method."""
    source, query = spec["source"], spec["query"]
    package = BY_NAME[source].module.removesuffix(".server")
    parser = import_module(f"{package}.parser")
    models = import_module(f"{package}.models_output")
    match source:
        case "globus":
            items, _, _, store, _ = parser.parse_search_html(raw)
            return models.GlobusSearchResponse(query=query, items=items, store_id=store)
        case "vkusvill":
            data = parser.parse_search(raw)
            if data["status"] != parser.ParseStatus.OK:
                raise ValueError("unexpected VkusVill parser status")
            return models.VkusvillSearchResponse(query=query, items=data["items"])
        case "magnit":
            store_code = spec["store_code"]
            items = parser.parse_search(raw, store_code=store_code)["items"]
            return models.MagnitSearchResponse(query=query, items=items, store_code=store_code)
        case "lenta":
            return models.LentaSearchResponse(query=query, items=parser.parse_search(raw)["items"])
        case "auchan" | "metro":
            data = parser.parse_search_payload(raw)
            if data["status"] != "ok":
                raise ValueError(f"unexpected {source} parser status")
            if source == "auchan":
                return models.AuchanSearchResponse(query=query, items=data["items"], merchant_id=spec["merchant_id"])
            return models.MetroSearchResponse(query=query, items=data["items"], store_id=spec["store_id"])
        case "pyaterochka":
            return models.PyaterochkaSearchResponse(query=query, items=parser.parse_search_products(raw))
        case "perekrestok":
            items, _ = parser.parse_search_feed(raw)
            return models.PerekrestokSearchResponse(query=query, items=items)
        case "av":
            return parser.parse_search_payload(raw, query=query, page=1, sort="popular", tier="cdp")[0]
        case "dixy":
            return parser.parse_search_payload(raw, query=query, page=1, tier="cdp")[0]
        case "lavka":
            return models.LavkaSearchResponse(query=query, items=parser.parse_search_response(raw)[0])
        case "yandex_eda":
            items, stores, _, _ = parser.parse_fts_search_response(raw)
            return models.YandexEdaSearchResponse(query=query, items=items, stores_count=stores)
        case _:
            raise ValueError("missing grocery parser binding")


async def _adapt(source: str, native: Any, limit: int = 20) -> OfferBatch:
    """The sole source stub: native listing only, no fallback for a new tool call or query."""

    async def listing(*, query: str, **kwargs: Any) -> Any:
        if native.query != query:
            raise ValueError("unrecorded grocery query")
        return native

    stand_in = SimpleNamespace(**{BY_NAME[source].listing_tool: listing})
    token = adapters._ACTIVE_HOST.set(SimpleNamespace(SOURCES={source: stand_in}))
    try:
        batch = await adapters._SEARCH_IMPLS[source](native.query, limit)
    finally:
        adapters._ACTIVE_HOST.reset(token)
    if not isinstance(batch, OfferBatch):
        raise ValueError(f"{source} lost its adapter diagnostics")
    return batch


def _comparison(
    query: str, pools: dict[str, list[MarketOffer]], *, in_stock_only: bool = False, blocked: Iterable[str] = ()
) -> CompareResponse:
    analysis = analyze_query(query)
    text = analysis.normalized or query
    results = [_format_success_outcome(name, offers, "", 0) for name, offers in pools.items()]
    for source in blocked:
        results.append((SourceOutcome(source=source, status="blocked", error_code="challenge_required"), []))
    options = ResponseOptions(
        active=[r.source for r, _ in results], missing=[], in_stock_only=in_stock_only, fit_answer=False
    )
    return enrich_compare_response(
        build_response(text, results, options),
        analysis,
        detect_product_code(text),
        in_stock_only=in_stock_only,
        fit_answer=False,
    )


# Presence of a typed, native price field is a discovery signal, NOT proof of a saving.
_SIGNALS = {
    "card_price_rub": "card",
    "first_order_price_rub": "first_order",
    "plus_price_rub": "subscription",
    "wholesale_price_rub": "bulk",
    "old_price_rub": "reference",
}


def _pick(obj: Any, *fields: str) -> Row:
    if obj is None:
        return dict.fromkeys(fields)
    return {key: getattr(obj, key) for key in fields if hasattr(obj, key)}


async def _probe(key: str, spec: Row, native: Any, batch: OfferBatch, meta: Row) -> list[Row]:
    source = spec["source"]
    response = _comparison(spec["query"], {source: batch})
    by_id = {offer.product_id: offer for offer in response.offers}
    rows = []
    for label in spec["probes"]:
        observed = response
        group = "promotions" if "promotion_type" in label["expected"] else "catalog"
        if "requested_store_id" in label:
            # Negative control: change only the request context, not the native stock row or its price.
            different = native.model_copy(update={"store_id": label["requested_store_id"]})
            observed = _comparison(spec["query"], {source: await _adapt(source, different)})
            group = "store_control"
        facts = {
            "count": len(observed.offers),
            "complete": observed.complete,
            "cheapest_id": observed.cheapest.product_id if observed.cheapest else None,
            "store_mismatch": any("store_mismatch:" in note for note in observed.warnings),
        }
        index = label.get("index")
        if index is not None and 0 <= index < min(len(batch), len(native.items)):
            # Pin the native position AND the adapted ID; a lost or shifted row cannot satisfy a null label.
            item = native.items[index]
            offer = by_id.get(batch[index].product_id)
            if offer is not None:
                facts.update(
                    _pick(
                        offer,
                        "product_id",
                        "price_rub",
                        "price_native",
                        "price_kind",
                        "in_stock",
                        "package_quantity",
                        "unit_price_unit",
                        "unit_price_rub",
                    )
                )
                facts["store_key"] = offer.store_key or None
                facts.update(
                    _pick(
                        item,
                        *_SIGNALS,
                        "offline_price_rub",
                        "price_per_100g_rub",
                        "wholesale_min_qty",
                        "wholesale_channel",
                        "promo_condition",
                    )
                )
                if hasattr(item, "unit_price_rub"):
                    facts["native_unit_price_rub"] = item.unit_price_rub
                facts["promotion_type"] = (
                    "+".join(role for key, role in _SIGNALS.items() if facts.get(key) is not None) or None
                )
                marker = f"{source}/{offer.product_id}: "
                facts["conditional_note"] = next(
                    (
                        text.partition(marker)[2]
                        for text in observed.warnings
                        if marker in text and "conditional_price" in text
                    ),
                    None,
                )
        rows.append(_row(label, group, facts, category=label.get("category", spec["category"]), feeds=[key], **meta))
    return rows


# END_BLOCK_CAPTURE_REPLAY
# START_BLOCK_BUYER_DECISIONS
def _matches(
    label: Row, line: BasketLine, reply: CompareResponse, *, stock: bool, tiers: bool, provenance: Row
) -> Iterable[Row]:
    """Explicit positive and negative controls, before stock allocation or tie-breaking."""
    controls = label.get("matches", {})
    if not controls:
        return
    candidates = basket_candidates(line.query, reply.offers, in_stock_only=stock)
    offered = Counter(offer.product_id for offer in reply.offers)
    eligible = {offer.product_id for offer in candidates if quote_line(line, offer, use_online_tiers=tiers) is not None}
    for index, (pid, valid) in enumerate(controls.items()):
        yield {
            "case_id": f"{label['case_id']}-match-{index}",
            "group": "matching",
            **provenance,
            "expected": {"candidate_id": pid, "matched": valid},
            "actual": {"candidate_id": pid if offered[pid] == 1 else None, "matched": pid in eligible},
        }


async def _basket(spec: Row, feeds: dict[str, tuple[str, Any]]) -> list[Row]:
    """Subqueries constrain the fixed pool; they do not simulate how a live search retrieves it."""
    tiers = spec.get("use_online_tiers", False)
    stock = spec.get("in_stock_only", False)
    plan = BasketPlan(
        items=[BasketLine.model_validate(item["request"]) for item in spec["lines"]], use_online_tiers=tiers
    )
    queries, _, _ = prepare_basket(plan, None, "price", tiers)
    replies = []
    for line, label in zip(plan.items, spec["lines"], strict=True):
        pools: dict[str, list[MarketOffer]] = {}
        if "offers" in label:
            pools["domain"] = [MarketOffer(source="domain", **offer) for offer in label["offers"]]
        else:
            for key in label["feeds"]:
                source, native = feeds[key]
                if source in pools:
                    raise ValueError("duplicate source in one candidate pool")
                pools[source] = await _adapt(source, native, spec.get("limit", 20))
        replies.append(_comparison(line.query, pools, in_stock_only=stock, blocked=spec.get("blocked_sources", ())))

    sources = list(dict.fromkeys(name for reply in replies for name in reply.sources_queried))
    basket = fit_basket_response(
        aggregate_basket(queries, replies, sources_queried=sources, in_stock_only=stock, plan=plan)
    )
    references = list(dict.fromkeys(key for label in spec["lines"] for key in label.get("feeds", [])))
    origin = {"source": "comparison", "extraction": "replay"} if references else {}
    rows = []
    for line, label, reply, item in zip(plan.items, spec["lines"], replies, basket.items, strict=True):
        provenance = {"category": label["category"], "feeds": label.get("feeds", []), **origin}
        rows.extend(_matches(label, line, reply, stock=stock, tiers=tiers, provenance=provenance))
        best = item.best_offer
        purchase = best.purchase if best else None
        facts = _pick(
            best,
            "product_id",
            "source",
            "store_key",
            "price_rub",
            "in_stock",
            "unit_price_unit",
            "package_quantity",
            "unit_price_rub",
        )
        facts.update(
            _pick(
                purchase,
                "sale_units",
                "basis",
                "purchased_quantity",
                "surplus",
                "estimated",
                "regular_total_rub",
                "line_total_rub",
                "available_sale_units",
                "applied_min_qty",
            )
        )
        facts["complete"] = item.complete
        facts["discount_applied"] = purchase.line_total_rub < purchase.regular_total_rub if purchase else None
        summary = summarize_conditional_savings(reply.offers, reply.cheapest_comparable, in_stock_only=stock)
        offer = summary.conditional_cheapest
        facts["conditional_kind"] = offer.price_kind if offer else None
        facts["conditional_price_rub"] = offer.conditional_price_rub if offer else None
        rows.append(_row(label, "checkout", facts, **provenance))
    facts = _pick(
        basket,
        "complete",
        "best_single_store",
        "best_single_store_total_rub",
        "split_basket_total_rub",
        "split_savings_rub",
        "split_complete",
    )
    facts["best_store_key"] = next(
        (store.store_key for store in basket.single_store_totals if store.complete_coverage), None
    )
    rows.append(_row(spec, "basket", facts, category="basket", feeds=references, **origin))
    return rows


def _history(label: Row) -> Row:
    # Artificial dates put the controlled observations in a single window, without using the wall clock.
    points = [
        PriceObservation(
            source="domain", product_id=label["case_id"], price_rub=p, observed_at=f"2000-01-{i:02d}T00:00:00Z"
        )
        for i, p in enumerate(label["prices"], 1)
    ]
    result = analyze_price_history(points, current_price_rub=label["current"], claimed_old_price_rub=label["old"])
    facts = _pick(result, "suspicious_discount", "trend", "median_price_rub", "delta_vs_median_rub")
    facts["warning_codes"] = ",".join(sorted(flag.code for flag in result.flags if flag.severity == "warning"))
    return _row(label, "history", facts, category="history")


# END_BLOCK_BUYER_DECISIONS
# START_BLOCK_SUITE
# These floors apply to the base suite alone. An extension cannot make a lost fixture look like coverage.
_MIN_SUPPORT = {
    "product_matching_precision": 18,
    "product_matching_recall": 18,
    "attribute_mismatch_rate": 12,
    "product_identification_accuracy": 48,
    "candidate_coverage": 54,
    "unit_price_accuracy": 22,
    "package_quantity_accuracy": 14,
    "price_role_accuracy": 34,
    "availability_accuracy": 24,
    "store_identity_accuracy": 27,
    "purchase_quantity_accuracy": 18,
    "basket_calculation_accuracy": 10,
    "final_price_accuracy": 22,
    "promotion_discovery_precision": 16,
    "promotion_discovery_recall": 16,
    "promotion_type_accuracy": 22,
    "promotion_applicability_accuracy": 15,
    "false_discount_rate": 2,
    "historical_evidence_accuracy": 4,
    "unknown_preservation": 37,
}
_CATEGORIES = {"dairy", "cheese_butter", "coffee_tea", "produce", "eggs", "oils", "meat", "staples"}


class ReplayError(ValueError):
    """Safe evidence failure for CI; direct callers can inspect the original exception chain."""

    def __init__(self, case_id: str, field: str, cause: Exception) -> None:
        self.error = {"case_id": case_id, "field": field, "reason": type(cause).__name__}
        super().__init__(f"{case_id}: {field} failed")


@contextmanager
def _stage(case_id: str, name: str) -> Iterator[None]:
    if not re.fullmatch(r"[a-z][a-z0-9_-]{2,63}", case_id):
        raise ValueError("invalid grocery case ID")
    try:
        yield
    except Exception as exc:
        raise ReplayError(case_id, name, exc) from exc


async def run_suite(extra: Iterable[Row] = ()) -> Row:
    """Run only the reviewed corpus. Extensions supply facts, never commands, raw feedback or paths.

    START_CONTRACT: run_suite
    INPUTS: grocery_cases.json and optional labelled observations; captures referenced by (source, pin).
    OUTPUTS: Scorecard, input traces, coverage gaps and strict CI verdict for this frozen sample only.
    SIDE_EFFECTS: Reads checked-in fixtures and sidecars; binds and restores a task-local adapter host.
    END_CONTRACT: run_suite
    """
    manifest = json.loads(CASES.read_text(encoding="utf-8"))
    if type(manifest.get("version")) is not int or manifest["version"] != VERSION:
        raise ValueError("unsupported grocery scenario version")
    feeds = {}
    pins = {}
    rows = []
    labelled_offers = 0
    for key, spec in manifest["captures"].items():
        with _stage(key, "fixture"):
            payload, meta = read_capture(spec)
            source = meta["source"]
            if not spec["probes"] or (source, meta["fixture_sha256"]) in pins:
                raise ValueError("duplicate or unlabelled grocery capture")
            labelled_offers += len({probe["index"] for probe in spec["probes"] if "index" in probe})
            pins[source, meta["fixture_sha256"]] = meta
        with _stage(key, "parser"):
            native = _parse(spec, payload)
        with _stage(key, "adapter"):
            batch = await _adapt(source, native)
        with _stage(key, "comparison"):
            rows.extend(await _probe(key, spec, native, batch, meta))
        feeds[key] = (source, native)
    for basket in manifest["baskets"]:
        with _stage(basket["case_id"], "basket"):
            rows.extend(await _basket(basket, feeds))
    for label in manifest["history"]:
        with _stage(label["case_id"], "history"):
            rows.append(_history(label))
    sources = {source for source, _ in pins}
    categories = {row["category"] for row in rows} & _CATEGORIES
    captured = {row["category"] for row in rows if row.get("fixture_sha256")}
    base = score(rows)
    gaps = [name for name, floor in _MIN_SUPPORT.items() if base["metrics"][name]["denominator"] < floor]
    gaps.extend(sorted(_CATEGORIES - categories))
    gaps.extend(sorted(set(CATEGORY_PRESETS["grocery"]) - sources))
    if len(pins) < 20 or labelled_offers < 31:
        gaps.append("capture_count")
    for row in extra:
        observed = Observation.model_validate(row)
        if observed.source != "domain" or observed.fixture_sha256 is not None:
            meta = pins.get((observed.source, observed.fixture_sha256))
            if meta is None:
                raise ValueError(f"unreviewed source/pin pair: {observed.case_id}")
            row = {**row, **meta}
        rows.append(row)
    report = score(rows) if len(rows) != len(base["cases"]) else base
    report.update(
        version=VERSION,
        passed=report["passed"] and not gaps,
        minimum_support=_MIN_SUPPORT.copy(),
        insufficient_support=gaps,
        coverage={
            "sources": sorted(sources),
            "captures": len(pins),
            "captured_offers": sum(len(native.items) for _, native in feeds.values()),
            "labelled_offers": labelled_offers,
            "promotion_labels": base["metrics"]["promotion_type_accuracy"]["denominator"],
            "catalog_complete": False,
            "categories": sorted(categories),
            "domain_only_categories": sorted(categories - captured),
            "by_group": dict(Counter(row["group"] for row in report["cases"])),
        },
        scope={
            "catalog": "Trimmed search pools only. Complete means selected sources answered, not full catalog coverage.",
            "matching": "Labelled candidate eligibility. Attribute mismatch denominator: labelled forbidden alternatives.",
            "promotion_discovery": "Presence of typed native promotion signals on labelled items, not search recall across stores.",
            "false_discount_rate": "Unjustified cuts among applied checkout discounts. A struck price is not a verified saving.",
            "history": "Controlled price series; a missing warning does not confirm a discount.",
        },
        freshness=dict.fromkeys(["cache_hit", "fetched_at", "cache_age_seconds", "source_updated_at"], "unknown"),
        unmeasured={
            "promotion_catalog": "No complete promotion catalog, category or brand search ground truth.",
            "stacking": "No verified store stacking rules in these captures. See pricing for controlled combinations.",
            "delivery": "No actual fee quotes in these captures. See pricing for declared tariffs and delivered totals.",
            "offer_freshness": "No cache, expiry, store update or card confirmation clock in the pinned search inputs.",
        },
    )
    return report


# END_BLOCK_SUITE
