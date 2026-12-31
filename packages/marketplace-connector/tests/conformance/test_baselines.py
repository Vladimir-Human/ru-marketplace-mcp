"""Registry-wide structural baselines: use the shipped parser and existing transport fakes."""
# START_MODULE_CONTRACT
# PURPOSE: Verify every registry listing, not just sources with hand-maintained shape references.
# SCOPE: Existing captured listing/card adapters and isolated operator canaries. No live traffic.
# DEPENDS: pytest; mcp_core.sources,baselines,structural; marketplace_connector.cli_baseline; conformance adapters.
# LINKS: M-BASELINES; M-BASELINE-CATALOG; M-CLI-BASELINE; R-GOLDEN-BASELINES.replay; R-GOLDEN-BASELINES.selfcheck.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# test_*: Check registry coverage, actual canary observations and the price-present retype regression.
# END_MODULE_MAP

from __future__ import annotations

import importlib

import pytest
from mcp_core.sources import BY_NAME, SOURCES

from .test_output_size import CARD_SAMPLES
from .test_selfcheck_gates_price import ADAPTERS, Adapter


@pytest.mark.req("R-GOLDEN-BASELINES", "R-GOLDEN-BASELINES.replay")
def test_registry_endpoint_coverage_distinguishes_real_captures_and_declarations() -> None:
    from mcp_core.baseline_catalog import load_catalog

    rows = load_catalog()["sources"]
    assert set(rows) == {s.name for s in SOURCES if s.selfcheck}
    captured_cards = {s.source for s in CARD_SAMPLES}
    for adapter in ADAPTERS:
        row = rows[adapter.source]
        assert row["fixtures"]["search"] == adapter.fixture
        assert row["layers"]["search"]
        assert row["layers"].get("probe.search") or row["layers"].get("probe.raw")
        if adapter.source in captured_cards:
            assert row["fixtures"]["card"] and row["layers"]["card"]
        else:
            assert "card" not in row["fixtures"] and row["layers"]["schema.card"]
    assert rows["priceru"]["layers"]["reviews"]
    assert rows["mvideo"]["layers"]["prices"]
    assert rows["wildberries"]["layers"]["schema.reviews"]
    assert rows["ozon"]["layers"]["schema.reviews"]


@pytest.mark.req("R-GOLDEN-BASELINES.selfcheck")
@pytest.mark.parametrize("adapter", ADAPTERS, ids=lambda case: case.source)
async def test_each_captured_listing_actually_reaches_the_observer(
    adapter: Adapter, monkeypatch: pytest.MonkeyPatch
) -> None:
    from marketplace_connector.cli_baseline import run_reviewed_probe
    from mcp_core.baseline_catalog import load_catalog
    from mcp_core.baselines import observations

    spec = BY_NAME[adapter.source]
    module = importlib.import_module(spec.module)
    payload = adapter.load(module)
    adapter.install(module, monkeypatch, payload)
    with observations() as seen:
        await getattr(module, spec.selfcheck)()
    layers = load_catalog()["sources"][spec.name]["layers"]
    expected = {k: v for k, v in layers.items() if k in {"probe.search", "probe.raw"}}
    assert expected and {k: seen.get(k) for k in expected} == expected
    result = await run_reviewed_probe(spec.name, getattr(module, spec.selfcheck))
    result = result if isinstance(result, dict) else result.model_dump()
    assert result["checks"][adapter.check]["state"] == adapter.baseline


@pytest.mark.req("R-GOLDEN-BASELINES.selfcheck")
async def test_stock_retype_reaches_doctor_even_while_prices_still_parse(monkeypatch: pytest.MonkeyPatch) -> None:
    from marketplace_connector import cli
    from marketplace_connector.cli_baseline import run_reviewed_probe

    adapter = next(a for a in ADAPTERS if a.source == "wildberries")
    spec = BY_NAME[adapter.source]
    module = importlib.import_module(spec.module)
    listing = adapter.load(module)
    for row in listing["products"]:
        row["totalQuantity"] = str(row["totalQuantity"])
    assert adapter.priced(module, listing) > 0
    adapter.install(module, monkeypatch, listing)
    result = await run_reviewed_probe(spec.name, getattr(module, spec.selfcheck))
    check = result["checks"][adapter.check]
    assert result["status"] == "drift_detected" and check["state"] == "drift"
    detail = cli._check_detail(check)
    assert "stock" in detail and "products[].totalQuantity" in detail and "str" in detail


@pytest.mark.req("R-GOLDEN-BASELINES.compare", "R-GOLDEN-BASELINES.selfcheck")
@pytest.mark.parametrize(("source", "field"), [("metro", "wholesale_tiers"), ("uteka", "partner_offers")])
async def test_priced_card_can_have_zero_auxiliary_offers_but_not_lose_their_structure(source: str, field: str) -> None:
    """Keep retail pricing and every other binding intact on a real parsed card."""
    import json

    from marketplace_connector.cli_baseline import run_reviewed_probe
    from mcp_core import resilience as R
    from mcp_core.baseline_catalog import load_catalog
    from mcp_core.baselines import compare_shapes, fingerprint

    from .test_selfcheck_gates_price import fixture_path

    reference = load_catalog()["sources"][source]
    expected = reference["layers"]["probe.card"]
    parser = importlib.import_module(BY_NAME[source].module).parser
    text = fixture_path(source, reference["fixtures"]["card"]).read_text(encoding="utf-8")
    if source == "metro":
        card = parser.parse_card_payload(json.loads(text))["card"]
        card[field] = [tier.model_dump() for tier in card[field]]
    else:
        card = parser.parse_card_html(text, offers_limit=10)[0].model_dump()
    assert fingerprint(card) == expected and card["price_rub"] > 0 and card[field]

    async def check(payload: dict) -> dict:
        # Isolate doctor from fetches. Run the real offer validator and only
        # report native success if the unchanged single-unit price is healthy.
        async def probe() -> dict:
            assert payload["price_rub"] == card["price_rub"] and not R.validate_offer(payload)
            return R.selfcheck_result(source, {"card": R.selfcheck_entry("healthy")})

        return await run_reviewed_probe(source, probe)

    empty = {**card, field: []}
    assert (await check(empty))["checks"]["card"]["state"] == "healthy"
    assert compare_shapes(expected, fingerprint(empty)), "offline replay still pins the populated capture"
    retyped = [dict(row) for row in card[field]]
    priced = next(row for row in retyped if row["price_rub"] is not None)
    priced["price_rub"] = str(priced["price_rub"])
    for broken in (
        {k: v for k, v in card.items() if k != field},
        {**card, field: None},
        {**card, field: [{}]},
        {**card, field: retyped},
    ):
        result = await check(broken)
        assert result["status"] == "drift_detected" and field in result["checks"]["card"]["reason"]
