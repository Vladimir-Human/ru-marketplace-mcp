"""Runner evidence must survive the complete feedback-to-grocery path.

START_MODULE_CONTRACT
PURPOSE: Keep runner subject identity local and reject branch or variant swaps before scoring.
SCOPE: Pinned Magnit parser, adapter, temporary SQLite and offline grocery benchmark.
DEPENDS: pytest; grocery; compare_connector.feedback,models_output; mcp_core.feedback; stdlib json,pathlib.
LINKS: M-FEEDBACK; M-COMPARE-FEEDBACK; M-GROCERY-BENCHMARK; R-FEEDBACK.replay; R-GROCERY-BENCHMARK.replay.
END_MODULE_CONTRACT
START_MODULE_MAP
  test_replay_offer_*: Include branch and native variant hashes but never export raw identifiers.
  test_approved_*: Replay the reviewed, captured offer through #402 with an independent negative control.
END_MODULE_MAP
"""

import json
from pathlib import Path

import pytest
from compare_connector.feedback import replay_offer
from compare_connector.models_output import MarketOffer
from mcp_core.feedback import FeedbackInput, FeedbackReview, FeedbackStore, RegressionCase, assess_replays


@pytest.mark.req("R-FEEDBACK.replay", "R-FEEDBACK.privacy")
def test_replay_offer_distinguishes_same_product_different_variant_or_shop():
    case = RegressionCase(
        version=1,
        case_id="scoped-offer",
        source="magnit",
        category="dairy",
        fixture_sha256="a" * 64,
        expected={"in_stock": True},
    )
    offer = MarketOffer(source=case.source, product_id="sku-123", variant_id="small", store_key="shop-a", in_stock=True)
    row = replay_offer(case, offer)
    for dimension, other in (("variant_id", "large"), ("store_key", "shop-b")):
        changed = replay_offer(case, offer.model_copy(update={dimension: other}))
        assert row != changed
        with pytest.raises(ValueError):
            assess_replays([], [row], [changed])
    signal = FeedbackInput(
        source=case.source,
        operation="search",
        category="incorrect_availability",
        product_id=offer.product_id,
        variant_id=offer.variant_id,
        store_key=offer.store_key,
    )
    assert row.variant_ref == signal.references.variant_ref and row.store_ref == signal.references.store_ref
    assert "shop-a" not in row.model_dump_json() and "small" not in row.model_dump_json()
    with pytest.raises(ValueError):
        replay_offer(case, offer.model_copy(update={"product_id": ""}))


@pytest.mark.req("R-FEEDBACK.promotion", "R-FEEDBACK.replay", "R-GROCERY-BENCHMARK.replay", "R-OFFLINE")
async def test_approved_magnit_replay_preserves_exact_pack_at_one_store_and_enters_grocery_suite(tmp_path):
    import grocery

    spec = json.loads(grocery.CASES.read_text(encoding="utf-8"))["captures"]["milk-magnit"]
    raw, meta = grocery.read_capture(spec)
    native = grocery._parse(spec, raw)
    offer = (await grocery._adapt(spec["source"], native))[0]
    assert (offer.product_id, offer.store_key, offer.variant_id) == ("1000172832", "992301", "")
    assert (offer.price_kind, offer.price_native, offer.price_rub) == ("card", 92.99, None)
    expected = {"price_rub": None, "price_native": 92.99, "price_kind": "card", "in_stock": True}
    label = RegressionCase(
        version=1,
        case_id="reviewed-magnit-card-720",
        category=spec["category"],
        source=spec["source"],
        fixture_sha256=meta["fixture_sha256"],
        expected=expected,
    )
    # Only planted fault: the conditional price is copied into the everyday field.
    faulty = offer.model_copy(update={"price_rub": offer.price_native})
    before = replay_offer(label, faulty)
    db = tmp_path / "local.db"
    queue = FeedbackStore(db)
    receipt = queue.submit(
        FeedbackInput(
            source=offer.source,
            operation="compare_prices",
            category="incorrect_price",
            product_id=offer.product_id,
            variant_id="pack-720-g",
            store_key=offer.store_key,
            observed=before.actual,
        )
    )
    queue.review(
        receipt.feedback_id,
        FeedbackReview(
            decision="confirmed",
            category="incorrect_promotion",
            component="adapter",
            severity="high",
            expected=expected,
        ),
    )
    fixture = Path(__file__).resolve().parents[2] / "magnit-connector/tests/fixtures" / spec["file"]
    approved = queue.promote(receipt.feedback_id, before, fixture=fixture, confirm=True)
    current = replay_offer(approved, offer)
    records = FeedbackStore(db).export()
    result = assess_replays(records, [before], [current])
    assert result.passed and result.feedback_fixed_rate.value == 1
    for changes in (
        {"store_key": "different-shop"},
        {"store_key": ""},
        {"variant_id": "pack-1-kg"},
        {"product_id": "1000169025"},
    ):
        other = offer.model_copy(update=changes)
        with pytest.raises(ValueError):
            replay_offer(approved, other)
        with pytest.raises(ValueError):
            assess_replays(
                records,
                [replay_offer(label, other.model_copy(update={"price_rub": 92.99}))],
                [replay_offer(label, other)],
            )
    extension = current.benchmark_input()
    assert extension == {**label.model_dump(), "actual": expected}
    negative = grocery.score([before.benchmark_input()])
    assert not negative["passed"] and negative["errors"][0]["field"] == "price_rub"
    report = await grocery.run_suite(extra=[extension])
    assert report["passed"], report["errors"]
    [extra] = [entry for entry in report["cases"] if entry["case_id"] == label.case_id]
    assert extra["fixture_sha256"] == meta["fixture_sha256"] and extra["errors"] == []
    assert extra["actual"] == expected and extra["group"] == "extension"


@pytest.mark.req("R-FEEDBACK.promotion", "R-FEEDBACK.replay", "R-NO-FABRICATION")
def test_approved_pack_refuses_contradictory_explicit_measures_even_without_native_variant(tmp_path):
    from compare_connector.models_output import SaleTerms
    from mcp_core.feedback import ReplayRow

    fixture = Path(__file__).resolve().parents[2] / "magnit-connector/tests/fixtures/search_milk.json"
    meta = json.loads(fixture.with_suffix(".provenance.json").read_text(encoding="utf-8"))
    item = meta["ground_truth"]["item_0_loyalty_card"]
    queue = FeedbackStore(tmp_path / "queue.db")
    observed = {"price_rub": item["card_price_rub"]}
    expected = {"price_rub": item["price_rub"]}
    signal = FeedbackInput(
        source="magnit",
        operation="search",
        category="incorrect_price",
        product_id=item["product_id"],
        variant_id="pack-720-g",
        observed=observed,
    )
    receipt = queue.submit(signal)
    queue.review(
        receipt.feedback_id,
        FeedbackReview(
            decision="confirmed", severity="high", component="adapter", category="incorrect_price", expected=expected
        ),
    )
    old = ReplayRow(
        version=1,
        case_id="milk-card-branch",
        source="magnit",
        category="dairy",
        fixture_sha256=meta["sha256"],
        expected=expected,
        actual=observed,
    )
    approved = queue.promote(receipt.feedback_id, old, fixture=fixture, confirm=True)
    # In either measurement convention this is the same size, not a native SKU.
    correct = MarketOffer(
        source="magnit",
        product_id=item["product_id"],
        package_quantity=0.72,
        unit_price_unit="kg",
        sale_terms=SaleTerms(weight_g=720),
    )
    assert replay_offer(approved, correct).variant_ref is None
    for fields in [
        {"package_quantity": 1, "unit_price_unit": "kg"},
        {"package_quantity": 0.72, "unit_price_unit": "l"},
        {"sale_terms": SaleTerms(weight_g=1000)},
    ]:
        wrong = MarketOffer(source="magnit", product_id=item["product_id"], **fields)
        with pytest.raises(ValueError):
            replay_offer(approved, wrong)
        with pytest.raises(ValueError):
            assess_replays(
                queue.export(),
                [replay_offer(old.case, wrong.model_copy(update=observed))],
                [replay_offer(old.case, wrong)],
            )
