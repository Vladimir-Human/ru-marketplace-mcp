"""A price correction is evidence only for the reviewed variant at the same shop.

START_MODULE_CONTRACT
PURPOSE: Reproduce cross-pack attribution; verify scoped links after reopening the queue.
SCOPE: Temporary SQLite, the pinned Magnit fixture and controlled sidecar mutations.
DEPENDS: pytest, mcp_core.feedback; stdlib json,pathlib.
LINKS: M-FEEDBACK; R-FEEDBACK.promotion; R-FEEDBACK.replay; R-FEEDBACK.privacy; R-FIXTURES.
END_MODULE_CONTRACT
START_MODULE_MAP
  test_pinned_*: Require one unambiguous package for the reported product.
  test_*runner* / test_*store*: Do not replace or silently discard approved subject evidence.
END_MODULE_MAP
"""

import json
from pathlib import Path

import pytest
from mcp_core.feedback import FeedbackInput, FeedbackReview, FeedbackStore, ReplayRow, assess_replays

FIXTURE = Path(__file__).resolve().parents[2] / "magnit-connector/tests/fixtures/search_milk.json"
PIN = "a946b14b8abc7a68b0bec06f06b685d491f371981cee82d1f193b529470bc0b5"
SIGNAL = {
    "source": "magnit",
    "operation": "compare_prices",
    "category": "incorrect_price",
    "reason": "card_mismatch",
    "trace_id": "0123456789abcdef0123456789abcdef",
    "offer_id": "cart-line-4059",
    "product_id": "1000172832",
    "variant_id": "pack-720-g",
    "observed": {"price_rub": 92.99},
}
CASE = {
    "version": 1,
    "case_id": "milk-magnit",
    "source": "magnit",
    "category": "dairy",
    "fixture_sha256": PIN,
    "expected": {"price_rub": None},
}


def _review(queue, **changes):
    signal = FeedbackInput.model_validate({**SIGNAL, **changes})
    receipt = queue.submit(signal)
    decision = FeedbackReview(
        decision="confirmed",
        category="incorrect_promotion",
        severity="high",
        component="parser",
        expected=CASE["expected"],
    )
    return queue.review(receipt.feedback_id, decision)


def _result(*, fixed=False, **refs):
    return ReplayRow(**CASE, actual=CASE["expected"] if fixed else SIGNAL["observed"], **refs)


def _copy_with_truth(root, *, duplicate=False, **changes):
    # Change only the review evidence in a disposable copy. The raw capture still
    # mentions 720 g elsewhere and must never be mined to fill a missing label.
    local = root / "magnit-connector/tests/fixtures/search_milk.json"
    local.parent.mkdir(parents=True)
    local.write_bytes(FIXTURE.read_bytes())
    meta = json.loads(FIXTURE.with_suffix(".provenance.json").read_text(encoding="utf-8"))
    item = meta["ground_truth"]["item_0_loyalty_card"]
    item.update(changes)
    if duplicate:
        meta["ground_truth"]["conflicting_offer"] = {**item, "title": "Молоко 1 кг"}
    local.with_suffix(".provenance.json").write_text(json.dumps(meta), encoding="utf-8")
    return local


@pytest.mark.req("R-FEEDBACK.promotion", "R-FEEDBACK.replay", "R-FIXTURES")
def test_pinned_720g_correction_cannot_fix_a_second_one_kg_report(tmp_path):
    store = FeedbackStore(tmp_path / "queue.db")
    first = _review(store)
    store.promote(first.feedback_id, _result(), fixture=FIXTURE, confirm=True)
    other = _review(store, variant_id="pack-1-kg")
    try:
        store.promote(other.feedback_id, _result(), fixture=FIXTURE, confirm=True)
    except ValueError:
        pass
    else:
        rate = assess_replays(store.export(), [_result()], [_result(fixed=True)]).feedback_fixed_rate
        pytest.fail(f"mismatched pack promoted and credited {rate.numerator}/{rate.denominator}")
    report = assess_replays(store.export(), [_result()], [_result(fixed=True)])
    assert report.confirmed_defects == 2 and report.promoted_reports == 1
    assert report.feedback_fixed_rate.numerator == report.feedback_fixed_rate.denominator == 1
    assert next(r for r in store.export() if r.feedback_id == other.feedback_id).case_ref is None


@pytest.mark.req("R-FEEDBACK.promotion", "R-NO-FABRICATION")
@pytest.mark.parametrize(
    "evidence",
    [
        {"title": None},
        {"title": "Молоко"},
        {"title": "Молоко 2 × 720 г"},
        {"title": "Молоко 720 г × 2"},
        {"title": "Молоко 500–720г"},
        {"title": "Молоко от 720 г"},
        {"title": "Молоко 720 г / 1 л"},
        {"title": "Молоко 720 г + 20 %"},
        {"title": "Молоко 720 г, 1 кг"},
        {"weight_g": 1000},
        {"volume_ml": 720},
        {"variant_id": "sku-other"},
        {"duplicate": True},
    ],
)
def test_pinned_pack_needs_single_unambiguous_same_product_evidence(tmp_path, evidence):
    store = FeedbackStore(tmp_path / "queue.db")
    row = _review(store)
    fixture = _copy_with_truth(tmp_path, **evidence)
    with pytest.raises(ValueError):
        store.promote(row.feedback_id, _result(), fixture=fixture, confirm=True)
    assert store.export() == [row]


@pytest.mark.req("R-FEEDBACK.promotion", "R-FEEDBACK.replay")
def test_pinned_fields_can_establish_exact_identity_but_not_a_different_runner(tmp_path):
    store = FeedbackStore(tmp_path / "queue.db")
    row = _review(store, store_key="branch-A")
    fixture = _copy_with_truth(tmp_path, title="Молоко", weight_g=720, store_key="branch-A")
    store.promote(row.feedback_id, _result(), fixture=fixture, confirm=True)
    assert assess_replays(store.export(), [_result()], [_result(fixed=True)]).passed
    for field in ("variant_ref", "store_ref"):
        wrong = {"product_ref": row.references.product_ref, field: "d" * 64}
        with pytest.raises(ValueError):
            assess_replays(store.export(), [_result(**wrong)], [_result(fixed=True, **wrong)])


@pytest.mark.req("R-FEEDBACK.promotion")
@pytest.mark.parametrize(
    "changes", [{"variant_id": "sku-unreported"}, {"variant_id": "pack-720-oz"}, {"store_key": "992301"}]
)
def test_pinned_title_and_request_method_are_not_native_sku_or_store_evidence(tmp_path, changes):
    store = FeedbackStore(tmp_path / "queue.db")
    row = _review(store, **changes)
    with pytest.raises(ValueError):
        store.promote(row.feedback_id, _result(), fixture=FIXTURE, confirm=True)


@pytest.mark.req("R-FEEDBACK.promotion", "R-FEEDBACK.replay", "R-FEEDBACK.privacy")
def test_runner_scope_survives_reopen_and_cannot_be_changed_or_erased(tmp_path):
    db = tmp_path / "queue.db"
    store = FeedbackStore(db)
    row = _review(store, variant_id="sku-green", store_key="branch-green")
    refs = {key: getattr(row.references, key) for key in ("product_ref", "variant_ref", "store_ref")}
    assert all(len(v) == 64 for v in refs.values())
    store.promote(row.feedback_id, _result(**refs), fixture=FIXTURE, confirm=True)
    stored = FeedbackStore(db).export()
    assert assess_replays(stored, [_result(**refs)], [_result(fixed=True, **refs)]).feedback_fixed_rate.value == 1
    for private in ("sku-green", "branch-green"):
        assert private not in stored[0].model_dump_json() and private.encode() not in db.read_bytes()
    for key in ("variant_ref", "store_ref"):
        for replacement in (None, "a" * 64):
            bad = {**refs, key: replacement}
            with pytest.raises(ValueError):
                store.promote(row.feedback_id, _result(**bad), fixture=FIXTURE, confirm=True)
            for old, new in ((bad, refs), (refs, bad), (bad, bad)):
                with pytest.raises(ValueError):
                    assess_replays(stored, [_result(**old)], [_result(fixed=True, **new)])
    assert store.export() == stored


@pytest.mark.req("R-FEEDBACK.promotion", "R-FEEDBACK.replay")
def test_unscoped_report_still_binds_the_exact_runner_and_prevents_case_collisions(tmp_path):
    store = FeedbackStore(tmp_path / "queue.db")
    row = _review(store, variant_id=None)
    first = {"product_ref": row.references.product_ref, "variant_ref": "b" * 64, "store_ref": "c" * 64}
    store.promote(row.feedback_id, _result(**first), fixture=FIXTURE, confirm=True)
    other = _review(store, variant_id=None)
    for bad in ({**first, "store_ref": "d" * 64}, {**first, "variant_ref": "e" * 64}, {}):
        with pytest.raises(ValueError):
            store.promote(other.feedback_id, _result(**bad), fixture=FIXTURE, confirm=True)
        with pytest.raises(ValueError):
            assess_replays(store.export(), [_result(**bad)], [_result(fixed=True, **bad)])
    assert assess_replays(store.export(), [_result(**first)], [_result(fixed=True, **first)]).promoted_reports == 1


@pytest.mark.req("R-FEEDBACK.promotion", "R-FEEDBACK.replay")
def test_pinned_pack_disagreement_cannot_be_overridden_even_by_matching_runner(tmp_path):
    store = FeedbackStore(tmp_path / "queue.db")
    wrong = _review(store, variant_id="pack-1-kg")
    replay = _result(product_ref=wrong.references.product_ref, variant_ref=wrong.references.variant_ref)
    with pytest.raises(ValueError):
        store.promote(wrong.feedback_id, replay, fixture=FIXTURE, confirm=True)


@pytest.mark.req("R-FEEDBACK.privacy", "R-FEEDBACK.replay")
def test_store_is_part_of_offer_identity_and_legacy_reference_keys_remain_required():
    first = FeedbackInput.model_validate({**SIGNAL, "store_key": "branch-one"}).references
    second = FeedbackInput.model_validate({**SIGNAL, "store_key": "branch-two"}).references
    assert first.offer_ref != second.offer_ref
    assert first.variant_ref == second.variant_ref and first.product_ref == second.product_ref
    for key in ("variant_ref", "product_ref"):
        data = first.model_dump()
        del data[key]
        with pytest.raises(ValueError):
            type(first).model_validate(data)


@pytest.mark.req("R-FEEDBACK.promotion", "R-FEEDBACK.replay")
@pytest.mark.parametrize("target", ["same", "second"])
def test_narrower_operator_view_cannot_overwrite_a_bound_subject(tmp_path, target):
    db = tmp_path / "queue.db"
    store = FeedbackStore(db)
    prior = _review(store, variant_id=None)
    store.promote(
        prior.feedback_id,
        _result(product_ref=prior.references.product_ref, store_ref="a" * 64),
        fixture=FIXTURE,
        confirm=True,
    )
    other = _review(store, variant_id=None)
    original = store.export()
    narrow = FeedbackStore(db, max_rows=1)
    assert narrow.export() == [other]
    changed = _result(product_ref=prior.references.product_ref, store_ref="b" * 64)
    with pytest.raises(ValueError):
        narrow.promote((prior if target == "same" else other).feedback_id, changed, fixture=FIXTURE, confirm=True)
    assert store.export() == original
