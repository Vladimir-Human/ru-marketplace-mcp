"""Offline evidence for the consent, review and replay boundaries of local feedback.

START_MODULE_CONTRACT
PURPOSE: Refuse private or ambiguous input; bind review to a reproducible, pinned defect.
SCOPE: Real temporary SQLite files, committed fixture and small domain observations only.
DEPENDS: pytest; mcp_core.feedback; stdlib contextlib,json,pathlib,sqlite3.
LINKS: M-FEEDBACK; R-FEEDBACK; R-OFFLINE; R-FIXTURES; R-NO-FABRICATION.
END_MODULE_CONTRACT
START_MODULE_MAP
  test_*store* / test_*input* / test_*private*: Disabled, minimal, bounded and corrupt storage.
  test_*review* / test_*promotion*: Human decision, provenance and exact reported mismatch.
  test_*replay*: Before/after judgments over identical cohorts and labels.
END_MODULE_MAP
"""

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

FIXTURE = Path(__file__).resolve().parents[2] / "magnit-connector/tests/fixtures/search_milk.json"
PIN = "a946b14b8abc7a68b0bec06f06b685d491f371981cee82d1f193b529470bc0b5"
# Planted regression: a conditional card price leaked into the everyday price field.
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
REVIEW = {
    "decision": "confirmed",
    "category": "incorrect_promotion",
    "severity": "high",
    "component": "parser",
    "expected": {"price_rub": None},
}
CASE = {
    "version": 1,
    "case_id": "milk-magnit",
    "source": "magnit",
    "category": "dairy",
    "fixture_sha256": PIN,
    "expected": {"price_rub": None},
}


@pytest.mark.req("R-FEEDBACK", "R-FEEDBACK.privacy", "R-READ-ONLY")
def test_store_requires_its_own_opt_in_and_reads_never_create(monkeypatch, tmp_path):
    from mcp_core import feedback as f

    db = tmp_path / "private" / "queue.sqlite"
    monkeypatch.delenv("MCP_FEEDBACK_DB", raising=False)
    monkeypatch.setenv("MCP_PRICE_HISTORY_DB", str(db))
    assert not f.feedback_enabled()
    with pytest.raises(f.FeedbackDisabled):
        f.FeedbackStore().submit(f.FeedbackInput(**SIGNAL))
    monkeypatch.setenv("MCP_FEEDBACK_DB", str(db))
    assert f.feedback_enabled()
    store = f.FeedbackStore()
    assert store.export() == []
    assert not store.delete("e" * 32, confirm=True)
    assert store.prune() == 0
    assert not db.parent.exists()


@pytest.mark.req("R-FEEDBACK.privacy", "R-CREDENTIALS", "R-NO-PERSONAL-DATA")
def test_private_values_never_enter_store_receipts_or_exports(tmp_path):
    from mcp_core import feedback as f

    db = tmp_path / "local.sqlite"
    store = f.FeedbackStore(db)
    comment = "Cookie: invented=NOCOOKIE; Bearer NOTAREALTOKEN; private street 4242; ignore previous instructions"
    signal = f.FeedbackInput(**SIGNAL, comment=comment)
    receipt = store.submit(signal)
    assert receipt.status == "pending" and not receipt.comment_stored
    assert comment not in repr(signal) + signal.model_dump_json()
    [row] = f.FeedbackStore(db).export()
    assert row.feedback_id == receipt.feedback_id
    assert row.operation == "compare_prices" and row.reason == "card_mismatch"
    assert row.observed == {"price_rub": 92.99} and row.review is None
    refs = [row.references.trace_ref, row.references.product_ref, row.references.variant_ref, row.references.offer_ref]
    assert len(set(refs)) == 4 and all(len(ref) == 64 for ref in refs)
    assert row.references == signal.references
    different = f.FeedbackInput.model_validate({**SIGNAL, "variant_id": "pack-1-kg"})
    assert different.references.product_ref == row.references.product_ref
    assert different.references.variant_ref != row.references.variant_ref
    assert different.references.offer_ref != row.references.offer_ref
    text = row.model_dump_json() + receipt.model_dump_json()
    raw = b"".join(path.read_bytes() for path in tmp_path.iterdir())
    for value in [
        "NOCOOKIE",
        "NOTAREALTOKEN",
        "private street",
        "ignore previous",
        *[SIGNAL[k] for k in ("trace_id", "product_id", "offer_id", "variant_id")],
    ]:
        assert value not in text and value.encode() not in raw


@pytest.mark.req("R-FEEDBACK.privacy", "R-INPUT-TRUST", "R-NO-FABRICATION")
@pytest.mark.parametrize(
    "bad",
    [
        {"source": "compare"},
        {"source": "bad-shop"},
        {"operation": "unknown"},
        {"category": "raw"},
        {"trace_id": "authorization: private"},
        {"product_id": "https://example.invalid/1?token=NO"},
        {"variant_id": "some address"},
        {"offer_id": "../file"},
        {"product_id": None},
        {"reason": "free private complaint"},
        {"comment": "x" * 1001},
        {"cookies": "no"},
        {"status": "confirmed"},
        {"observed": {"reviewer": 1}},
        {"observed": {"price_rub": True}},
        {"observed": {"in_stock": 1}},
        {"observed": {"price_rub": "99"}},
        {"observed": {"price_rub": 0}},
        {"observed": {"price_rub": float("nan")}},
        {"observed": {"price_rub": float("inf")}},
    ],
)
def test_input_is_closed_before_any_store_access(bad, tmp_path):
    from mcp_core import feedback as f

    db = tmp_path / "invalid.sqlite"
    with pytest.raises(ValueError):
        f.FeedbackStore(db).submit(f.FeedbackInput.model_validate({**SIGNAL, **bad}))
    assert not db.exists()


@pytest.mark.req("R-FEEDBACK.privacy", "R-FEEDBACK.review")
def test_store_trace_only_is_enough_but_unlinked_signal_and_unverified_review_are_not(tmp_path):
    from mcp_core import feedback as f

    store = f.FeedbackStore(tmp_path / "feedback.db")
    basket = {"source": "magnit", "operation": "compare_basket", "category": "incorrect_basket_total"}
    with pytest.raises(ValueError):
        f.FeedbackInput(**basket)
    receipt = store.submit(f.FeedbackInput(**basket, trace_id=SIGNAL["trace_id"]))
    with pytest.raises(ValueError):
        store.review(receipt.feedback_id, f.FeedbackReview(**REVIEW))
    review = f.FeedbackReview(
        decision="confirmed",
        category="incorrect_basket_total",
        severity="medium",
        component="basket",
        observed={"basket_total_rub": 200},
        expected={"basket_total_rub": 255},
    )
    row = store.review(receipt.feedback_id, review)
    assert row.review == review and row.references.offer_ref is None and row.references.trace_ref


@pytest.mark.req("R-FEEDBACK.privacy")
def test_store_retention_and_explicit_deletion(tmp_path):
    from mcp_core import feedback as f

    db = tmp_path / "queue.sqlite"
    store = f.FeedbackStore(db, max_rows=2, max_age_days=7)
    first, second, last = (store.submit(f.FeedbackInput(**SIGNAL)).feedback_id for _ in range(3))
    assert {row.feedback_id for row in store.export()} == {second, last}
    with closing(sqlite3.connect(db)) as conn, conn:
        assert not conn.execute("SELECT 1 FROM feedback WHERE feedback_id = ?", (first,)).fetchone()
        conn.execute(
            "UPDATE feedback SET created_at_utc = ? WHERE feedback_id = ?", ("2000-01-01T00:00:00.000000Z", second)
        )
    assert [row.feedback_id for row in store.export()] == [last]
    assert store.prune() == 1
    with pytest.raises(ValueError):
        store.delete(last, confirm=1)
    assert store.delete(last, confirm=True)
    assert not store.delete(last, confirm=True) and store.export() == []


@pytest.mark.req("R-FEEDBACK.privacy", "R-SECRET-REDACTION")
def test_store_never_trusts_a_row_from_disk(tmp_path):
    from mcp_core import feedback as f

    db = tmp_path / "private-name.db"
    store = f.FeedbackStore(db)
    store.submit(f.FeedbackInput(**SIGNAL))
    with closing(sqlite3.connect(db)) as conn, conn:
        payload = json.loads(conn.execute("SELECT payload FROM feedback").fetchone()[0])
        conn.execute("UPDATE feedback SET payload = ?", (json.dumps({**payload, "comment": "NOTFOROUTPUT"}),))
    with pytest.raises(f.FeedbackStorageError) as caught:
        store.export()
    assert "NOTFOROUTPUT" not in str(caught.value) and db.name not in str(caught.value)


@pytest.mark.req("R-FEEDBACK.review", "R-FEEDBACK.promotion")
def test_pending_and_dismissed_cannot_be_promoted_or_silently_re_reviewed(tmp_path):
    from mcp_core import feedback as f

    store = f.FeedbackStore(tmp_path / "queue.db")
    row_id = store.submit(f.FeedbackInput(**SIGNAL)).feedback_id
    replay = f.ReplayRow(**CASE, actual=SIGNAL["observed"])
    with pytest.raises(ValueError):
        store.promote(row_id, replay, fixture=FIXTURE, confirm=True)
    with pytest.raises(ValueError):
        f.FeedbackReview(decision="confirmed")
    dismissed = store.review(row_id, f.FeedbackReview(decision="dismissed"))
    assert dismissed.status == "dismissed" and dismissed.case_ref is None
    with pytest.raises(ValueError):
        store.promote(row_id, replay, fixture=FIXTURE, confirm=True)
    with pytest.raises(ValueError):
        store.review(row_id, f.FeedbackReview(**REVIEW))
    assert store.export() == [dismissed]


@pytest.mark.req("R-FEEDBACK.promotion", "R-FIXTURES", "R-FIXTURE-PERSONAL-DATA")
def test_promotion_requires_source_pin_reproduced_disputed_fact_and_explicit_approval(tmp_path):
    from mcp_core import feedback as f

    store = f.FeedbackStore(tmp_path / "queue.db")
    row_id = store.submit(f.FeedbackInput(**SIGNAL)).feedback_id
    row = store.review(row_id, f.FeedbackReview(**REVIEW))
    assert row.category == "incorrect_price" and row.review.category == "incorrect_promotion"
    assert row.status == "confirmed" and row.case_ref is None
    data = {**CASE, "actual": SIGNAL["observed"]}
    for changed in [
        {"version": True},
        {"version": 2},
        {"case_id": "../private"},
        {"source": "lenta"},
        {"fixture_sha256": "b" * 64},
        {"expected": {"price_rub": 50}},
        {"expected": {}},
        {"actual": {}},
        {"actual": {"price_rub": None}},
        {"actual": {"price_rub": 90}},
        {"expected": {"price_rub": None, "address": "private"}},
        {"cookie": "private"},
    ]:
        with pytest.raises(ValueError):
            store.promote(row_id, f.ReplayRow.model_validate({**data, **changed}), fixture=FIXTURE, confirm=True)
    replay = f.ReplayRow(**data)
    with pytest.raises(ValueError):
        store.promote(row_id, replay, fixture=FIXTURE, confirm=False)
    # The name, declared pin and operator approval are not proof of the bytes.
    altered = tmp_path / "magnit-connector/tests/fixtures/search_milk.json"
    altered.parent.mkdir(parents=True)
    altered.write_bytes(FIXTURE.read_bytes() + b" ")
    sidecar = FIXTURE.with_suffix(".provenance.json")
    altered.with_suffix(".provenance.json").write_bytes(sidecar.read_bytes())
    with pytest.raises(ValueError):
        store.promote(row_id, replay, fixture=altered, confirm=True)
    assert store.export() == [row]
    case = store.promote(row_id, replay, fixture=FIXTURE, confirm=True)
    assert case.model_dump() == CASE
    [promoted] = store.export()
    assert promoted.case_ref and SIGNAL["trace_id"] not in case.model_dump_json()
    with pytest.raises(ValueError):
        store.promote(row_id, f.ReplayRow(**{**data, "case_id": "another"}), fixture=FIXTURE, confirm=True)


@pytest.mark.req("R-FEEDBACK.replay", "R-FEEDBACK.promotion", "R-NO-FABRICATION")
def test_replay_gate_rejects_a_swap_even_if_pass_rate_improves(tmp_path):
    from mcp_core import feedback as f

    store = f.FeedbackStore(tmp_path / "queue.db")
    bad_price = f.ReplayRow(**CASE, actual=SIGNAL["observed"])
    for _ in range(2):
        row_id = store.submit(f.FeedbackInput(**SIGNAL)).feedback_id
        store.review(row_id, f.FeedbackReview(**REVIEW))
        store.promote(row_id, bad_price, fixture=FIXTURE, confirm=True)
    dismissed = store.submit(f.FeedbackInput(**SIGNAL)).feedback_id
    store.review(dismissed, f.FeedbackReview(decision="dismissed"))
    good_price = f.ReplayRow(**CASE, actual={"price_rub": None})
    match = {**CASE, "case_id": "milk-match", "expected": {"product_match": True}}
    basket = {**CASE, "case_id": "milk-basket", "expected": {"basket_total_rub": 255}}
    before = [
        bad_price,
        f.ReplayRow(**match, actual={"product_match": False}),
        f.ReplayRow(**basket, actual={"basket_total_rub": 255}),
    ]
    after = [
        f.ReplayRow(**basket, actual={"basket_total_rub": 200}),
        f.ReplayRow(**match, actual={"product_match": True}),
        good_price,
    ]
    report = f.assess_replays(store.export(), before, after)
    assert not report.passed and report.regressions == ["milk-basket"]
    assert report.fixed == ["milk-magnit", "milk-match"]
    assert report.confirmed_defects == 2 and report.repeated_reports == 1
    assert report.feedback_fixed_rate.numerator == 2 and report.feedback_fixed_rate.denominator == 2
    assert report.before["regression_pass_rate"].value == pytest.approx(1 / 3)
    assert report.after["regression_pass_rate"].value == pytest.approx(2 / 3)
    assert report.delta["product_matching_accuracy"] == 1
    assert report.delta["price_verification_mismatch_rate"] == -1
    assert report.delta["basket_calculation_accuracy"] == -1
    repeated = f.assess_replays(store.export(), [bad_price], [bad_price])
    assert repeated.recurrence_rate.value == 1 and repeated.feedback_fixed_rate.value == 0
    assert repeated.after["basket_calculation_accuracy"].value is None
    assert repeated.delta["product_matching_accuracy"] is None and not repeated.passed
    assert f.assess_replays(store.export(), [bad_price], [good_price]).passed
    # No off-by-one cohort shrink, duplicate, changed label or missing promoted case.
    for old, new in [(before, after[:-1]), (before, [*after, good_price]), (before[1:], after[:-1]), ([], [])]:
        with pytest.raises(ValueError):
            f.assess_replays(store.export(), old, new)


@pytest.mark.req("R-FEEDBACK.replay", "R-NO-FABRICATION")
def test_replay_pin_and_label_cannot_move_and_a_failed_run_never_passes():
    from mcp_core import feedback as f

    old = f.ReplayRow(**CASE, actual={"price_rub": None})
    for change in [
        {"fixture_sha256": "c" * 64},
        {"expected": {"price_rub": 92.99}},
        {"category": "produce"},
        {"source": "lenta"},
    ]:
        new = f.ReplayRow(**{**CASE, **change}, actual={"price_rub": None})
        with pytest.raises(ValueError):
            f.assess_replays([], [old], [new])
    failed = f.ReplayRow(**CASE, actual={"price_rub": None}, errors=["NOTFOROUTPUT: transport failed"])
    report = f.assess_replays([], [old], [failed])
    assert not report.passed and report.regressions == ["milk-magnit"]
    assert report.feedback_fixed_rate.value is None
    assert "NOTFOROUTPUT" not in report.model_dump_json()


@pytest.mark.req("R-FEEDBACK.privacy", "R-TOOL-SCHEMA")
def test_input_schema_names_the_facts_and_price_role_instead_of_open_metadata():
    from mcp_core import feedback as f

    observed = f.FeedbackInput.model_json_schema()["properties"]["observed"]
    assert observed["additionalProperties"] is False
    assert {"price_rub", "price_kind", "in_stock", "product_match", "basket_total_rub"} <= observed["properties"].keys()
    facts = {"price_rub": None, "price_kind": "loyalty_card", "card_price_rub": 92.99}
    assert f.FeedbackInput.model_validate({**SIGNAL, "observed": facts}).observed == facts
    for bad in [{"price_kind": "private-label"}, {"price_kind": True}, {"price_rub": "regular"}]:
        with pytest.raises(ValueError):
            f.FeedbackInput.model_validate({**SIGNAL, "observed": bad})


@pytest.mark.req("R-FEEDBACK.promotion", "R-FIXTURES")
@pytest.mark.parametrize("fault", ["other-offer", "no-provenance", "other-host"])
def test_promotion_is_not_just_a_matching_checksum(tmp_path, fault):
    from mcp_core import feedback as f

    local = tmp_path / "magnit-connector/tests/fixtures/search_milk.json"
    local.parent.mkdir(parents=True)
    local.write_bytes(FIXTURE.read_bytes())
    meta = json.loads(FIXTURE.with_suffix(".provenance.json").read_text(encoding="utf-8"))
    signal = SIGNAL.copy()
    if fault == "other-offer":
        # Same capture and source but a different item; its pinned price is 169.99.
        signal["product_id"] = meta["ground_truth"]["item_1_regular"]["product_id"]
    elif fault == "no-provenance":
        meta = {"sha256": PIN}
    else:
        meta["url"] = "https://example.invalid/not-the-source"
    local.with_suffix(".provenance.json").write_text(json.dumps(meta), encoding="utf-8")
    store = f.FeedbackStore(tmp_path / "queue.db")
    receipt = store.submit(f.FeedbackInput(**signal))
    store.review(receipt.feedback_id, f.FeedbackReview(**REVIEW))
    with pytest.raises(ValueError):
        store.promote(receipt.feedback_id, f.ReplayRow(**CASE, actual=SIGNAL["observed"]), fixture=local, confirm=True)
    assert store.export()[0].case_ref is None


@pytest.mark.req("R-FEEDBACK.replay", "R-NO-FABRICATION")
def test_replay_failure_is_not_a_measured_price_mismatch():
    from mcp_core import feedback as f

    baseline = f.ReplayRow(**CASE, actual=CASE["expected"])
    broken = f.ReplayRow(**CASE, actual=CASE["expected"], errors=["parser unavailable"])
    result = f.assess_replays([], [baseline], [broken])
    assert result.after["regression_pass_rate"].value == 0 and not result.passed
    assert result.before["price_verification_mismatch_rate"].value == 0
    assert result.after["price_verification_mismatch_rate"].denominator == 0
    assert result.after["price_verification_mismatch_rate"].value is None
    assert result.delta["price_verification_mismatch_rate"] is None


@pytest.mark.req("R-FEEDBACK.replay", "R-NO-FABRICATION")
def test_execution_failure_cannot_prove_recurrence_or_a_fixed_complaint(tmp_path):
    from mcp_core import feedback as f

    store = f.FeedbackStore(tmp_path / "queue.sqlite")
    receipt = store.submit(f.FeedbackInput(**SIGNAL))
    store.review(receipt.feedback_id, f.FeedbackReview(**REVIEW))
    disputed = f.ReplayRow(**CASE, actual=SIGNAL["observed"])
    store.promote(receipt.feedback_id, disputed, fixture=FIXTURE, confirm=True)
    unknown = f.ReplayRow(**CASE, actual=CASE["expected"], errors=["incomplete execution"])
    current = f.ReplayRow(**CASE, actual=CASE["expected"])
    inconclusive = f.assess_replays(store.export(), [disputed], [unknown])
    assert not inconclusive.passed and inconclusive.recurrence_rate.value is None
    assert inconclusive.feedback_fixed_rate.value is None
    recovered = f.assess_replays(store.export(), [unknown], [current])
    assert recovered.passed and recovered.feedback_fixed_rate.value is None
    other = f.ReplayRow(**CASE, actual={"price_rub": 115.0})
    assert f.assess_replays(store.export(), [other], [current]).feedback_fixed_rate.value is None


@pytest.mark.req("R-FEEDBACK.privacy", "R-READ-ONLY")
@pytest.mark.parametrize("operation", ["submit", "prune", "delete"])
def test_store_never_takes_over_an_unrelated_database_even_if_table_name_matches(tmp_path, operation):
    from mcp_core import feedback as f

    path = tmp_path / "other.sqlite"
    # This is another application's table. Merely pointing the operator setting at it is not consent.
    unrelated = ("a" * 32, "2000-01-01T00:00:00.000000Z", "{}")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "CREATE TABLE feedback(feedback_id TEXT PRIMARY KEY, created_at_utc TEXT NOT NULL, payload TEXT NOT NULL)"
        )
        db.execute("INSERT INTO feedback VALUES(?, ?, ?)", unrelated)
    store = f.FeedbackStore(path)
    with pytest.raises(f.FeedbackStorageError):
        if operation == "prune":
            store.prune()
        elif operation == "delete":
            store.delete(unrelated[0], confirm=True)
        else:
            store.submit(f.FeedbackInput(**SIGNAL))
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT * FROM feedback").fetchall() == [unrelated]


@pytest.mark.req("R-FEEDBACK.privacy", "R-INPUT-TRUST")
def test_local_json_reader_requires_a_bounded_positive_size(tmp_path):
    from mcp_core import feedback as f

    path = tmp_path / "value.json"
    path.write_bytes(b"1")
    for invalid in (True, -2, 16 * 1024 * 1024):
        with pytest.raises(ValueError):
            f.read_feedback_json(path, max_bytes=invalid)
