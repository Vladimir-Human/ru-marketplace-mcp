"""Canary evidence must come from the reached card, not the listing or a status flag."""
# START_MODULE_CONTRACT
# PURPOSE: Reproduce parser-visible card drift even when price and stock remain healthy.
# SCOPE: Real captured payloads, existing native probes and offline transport replacements only.
# DEPENDS: pytest; mcp_core.sources,baseline_catalog,baselines,resilience; marketplace_connector.cli_baseline.
# LINKS: M-CLI-BASELINE; M-BASELINES; R-GOLDEN-BASELINES.selfcheck; R-GOLDEN-BASELINES.compare.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# test_*: Drive card and auxiliary checks independently of other endpoint outcomes.
# END_MODULE_MAP

from __future__ import annotations

import importlib
import json
from typing import Any

import pytest
from marketplace_connector.cli_baseline import run_reviewed_probe
from mcp_core import resilience as R
from mcp_core.baseline_catalog import load_catalog
from mcp_core.baselines import observations
from mcp_core.sources import BY_NAME

from .test_selfcheck_gates_price import fixture_path


async def _wb_probe(monkeypatch: pytest.MonkeyPatch, endpoint: str, body: dict, status: int = 200) -> dict:
    module = importlib.import_module(BY_NAME["wildberries"].module)
    probes = importlib.import_module(module.__package__ + ".selfcheck")
    calls = 0

    async def fetch(*args: Any) -> tuple[int, str, None]:
        nonlocal calls
        calls += 1
        return status, json.dumps(body), None

    async def no_wait() -> None:
        pass

    monkeypatch.setattr(module, "_fresh_get_text", fetch)
    monkeypatch.setattr(module, "_polite_wait", no_wait)
    checks: dict[str, dict] = {}
    if endpoint == "card":
        await probes._probe_card(checks, False)
    elif endpoint == "reviews":
        await probes._probe_reviews(checks)
    else:
        await probes._probe_root_basket(checks, module._SELFCHECK_NM)
    assert calls == 1
    return R.selfcheck_result("wildberries", checks)


@pytest.mark.req("R-GOLDEN-BASELINES.selfcheck")
@pytest.mark.parametrize("mutation", ["object", "deleted", "number", "blank", "rating-map"])
async def test_priced_wb_card_cannot_certify_a_lost_binding(monkeypatch: pytest.MonkeyPatch, mutation: str) -> None:
    payload = json.loads(fixture_path("wildberries", "card_v4_live.json").read_text(encoding="utf-8"))
    product = payload["products"][0]
    assert product["totalQuantity"] > 0 and product["sizes"][0]["price"]["product"] > 0
    field = "name"
    if mutation == "deleted":
        del product["name"]
    elif mutation == "rating-map":
        field = "review_rating"
        product["reviewRating"] = {"score": product["reviewRating"]}
    elif mutation == "object":
        product["name"] = {"value": product["name"]}
    else:
        product["name"] = 37 if mutation == "number" else "  "
    result = await run_reviewed_probe("wildberries", lambda: _wb_probe(monkeypatch, "card", payload))
    assert result["status"] == "drift_detected" and result["checks"]["card"]["state"] == "drift"
    assert field in " ".join(c.get("reason") or "" for c in result["checks"].values())


@pytest.mark.req("R-GOLDEN-BASELINES.selfcheck")
async def test_wb_card_records_both_real_input_and_tool_projection(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = json.loads(fixture_path("wildberries", "card_v4_live.json").read_text(encoding="utf-8"))
    layers = load_catalog()["sources"]["wildberries"]["layers"]
    with observations() as seen:
        result = await _wb_probe(monkeypatch, "card", payload)
    assert result["status"] == "success"
    assert seen["probe.raw_card"] == layers["input.card"]
    assert seen["probe.card"] == layers["probe.card"]

    # The shipped tool accepts nested products, decimal-string IDs and a
    # legacy top-level price. A delisted SKU or a refusal is not drift.
    item = payload["products"][0]
    item["id"] = str(item["id"])
    item["salePriceU"] = item["sizes"][0]["price"]["product"]
    item["sizes"] = []
    alternate = await run_reviewed_probe("wildberries", lambda: _wb_probe(monkeypatch, "card", {"data": payload}))
    assert alternate["status"] == "success"
    item.pop("salePriceU")
    item["totalQuantity"] = 0
    for status, reason in ((200, "baseline_gone"), (403, "transport_down")):
        result = await run_reviewed_probe(
            "wildberries", lambda status=status: _wb_probe(monkeypatch, "card", payload, status)
        )
        assert result["status"] == "inconclusive" and result["checks"]["card"]["reason"] == reason


@pytest.mark.req("R-GOLDEN-BASELINES.selfcheck")
@pytest.mark.parametrize(
    ("source", "signals"),
    [
        ("funpay", ("card", "categories")),
        ("playerok", ("card", "raw_card")),
        ("priceru", ("card", "raw_card", "offers")),
        ("mvideo", ("card", "details", "prices", "card_prices")),
        ("baucenter", ("card", "article")),
        ("cian", ("card", "raw_card")),
        ("aliexpress", ("card",)),
        ("lamoda", ("card",)),
    ],
)
async def test_card_and_companion_fetches_expose_typed_evidence(
    monkeypatch: pytest.MonkeyPatch, source: str, signals: tuple[str, ...]
) -> None:
    from .test_output_size import ADAPTER_BY_SOURCE, CARD_SAMPLES, install_sample

    spec = BY_NAME[source]
    module = importlib.import_module(spec.module)
    adapter = ADAPTER_BY_SOURCE[source]
    adapter.install(module, monkeypatch, adapter.load(module))
    if source == "cian":
        # The listing adapter stubs the companion. Supply actual recorded offerData.
        raw = json.loads(fixture_path(source, "card_sale_live.json").read_text(encoding="utf-8"))

        async def fetch_card(*args: Any, **kwargs: Any) -> tuple[int, str, str]:
            return 200, json.dumps({"kind": "ok", "offerData": raw["offerData"]}), "cdp"

        monkeypatch.setattr(module, "_fetch_card", fetch_card)
    if source == "aliexpress":
        install_sample(next(case for case in CARD_SAMPLES if case.source == source), monkeypatch)
    with observations() as seen:
        result = await getattr(module, spec.selfcheck)()
    for signal in signals:
        assert seen.get("probe." + signal), f"{source} missing {signal}"
    assert "title" in seen["probe.card"] and any("price" in path for path in seen["probe.card"])
    if source == "lamoda":
        # The existing listing adapter simulates the unrecorded GraphQL answer.
        assert "schema.card" in load_catalog()["sources"][source]["layers"]
    elif source == "aliexpress":
        assert result.checks["card"].state == "inconclusive"  # recorded price module was empty
    else:
        assert result.checks["card"].state == "healthy"


@pytest.mark.req("R-GOLDEN-BASELINES.selfcheck")
async def test_wb_declaration_only_review_and_basket_signals(monkeypatch: pytest.MonkeyPatch) -> None:
    # No committed response exists here: test adapter wiring and declared
    # rating types, not provenance. Alternate imtId spelling is supported.
    server = importlib.import_module(BY_NAME["wildberries"].module)
    basket = {"data": {"imtId": str(server._SELFCHECK_IMT)}, "options": []}
    with observations() as seen:
        result = await _wb_probe(monkeypatch, "root_basket", basket)
    assert result["status"] == "success" and seen["probe.root_info"]["imt_id"] == "number"
    data = {"feedbacks": [{"text": "example", "productValuation": 4}]}
    assert (await run_reviewed_probe("wildberries", lambda: _wb_probe(monkeypatch, "reviews", data)))["healthy"]
    data["feedbacks"][0]["productValuation"] = {"value": 4}
    result = await run_reviewed_probe("wildberries", lambda: _wb_probe(monkeypatch, "reviews", data))
    assert result["status"] == "drift_detected" and "rating" in result["checks"]["reviews"]["reason"]


@pytest.mark.req("R-GOLDEN-BASELINES.selfcheck")
@pytest.mark.parametrize(
    ("source", "check", "signal", "field", "valid"),
    [
        ("ozon", "card", "card", "price", {"price": 1, "rating_score": 5}),
        ("lamoda", "card_graphql", "card", "title", {"title": "shirt", "price_rub": 1, "sizes": []}),
        ("ozon", "reviews_sort", "reviews_sort", "reviews", {"reviews": [{"item_id": 1, "score": 4, "text": "x"}]}),
        ("detsky_mir", "categories", "categories", "items", {"items": [{"alias": "a", "title": "a", "children": []}]}),
    ],
)
async def test_declared_bindings_check_reached_data_not_the_success_flag(
    source: str, check: str, signal: str, field: str, valid: dict
) -> None:
    async def probe(payload: dict) -> dict:
        R.observe(signal, payload)
        return R.selfcheck_result(source, {check: R.selfcheck_entry("healthy")})

    assert (await run_reviewed_probe(source, lambda: probe(valid)))["healthy"]
    bad = {**valid, field: {"value": valid[field]}}
    result = await run_reviewed_probe(source, lambda: probe(bad))
    assert result["status"] == "drift_detected" and field in result["checks"][check]["reason"]


@pytest.mark.req("R-GOLDEN-BASELINES.replay")
async def test_captured_seller_profile_pins_reputation_not_private_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    from mcp_core.baselines import fingerprint

    from .test_output_size import SAMPLES, install_sample

    case = next(s for s in SAMPLES if s.tool == "avito_seller")
    module = importlib.import_module(BY_NAME[case.source].module)
    args = install_sample(case, monkeypatch)
    profile = await getattr(module, case.tool)(**args)
    projection = fingerprint(profile)
    assert projection["seller.rating_score"] == projection["seller.rating_count"] == "number"
    assert not ({"seller.seller_id", "seller.name", "seller.profile_url"} & projection.keys())
    assert projection == load_catalog()["sources"][case.source]["layers"]["seller"]


@pytest.mark.req("R-GOLDEN-BASELINES.selfcheck")
@pytest.mark.parametrize(
    ("source", "check", "signal", "path", "residue"),
    [
        ("ozon", "card", "card", "price", {"rating_score": 4}),
        ("lamoda", "card_graphql", "card", "title", {"price_rub": 20, "sizes": []}),
        ("ozon", "reviews", "reviews", "reviews", {"status": "success"}),
        ("wildberries", "reviews", "reviews", "feedbacks", {"feedback_count": 2}),
        ("detsky_mir", "categories", "categories", "items", {"returned": 4}),
    ],
)
async def test_success_metadata_cannot_replace_the_reached_binding(
    source: str, check: str, signal: str, path: str, residue: dict
) -> None:
    async def incomplete() -> dict:
        R.observe(signal, residue)
        return R.selfcheck_result(source, {check: R.selfcheck_entry("healthy")})

    result = await run_reviewed_probe(source, incomplete)
    assert result["status"] == "drift_detected" and path in result["checks"][check]["reason"]
