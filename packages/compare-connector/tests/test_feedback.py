"""The opt-in tool is submission only; replay uses in-memory production results.

START_MODULE_CONTRACT
PURPOSE: Prove strict submission over an isolated MCP session and deterministic replay projection.
SCOPE: Real in-process client, temporary queue, Magnit capture, no registered server modifications.
DEPENDS: pytest; fastmcp; compare_connector.feedback,models_output; magnit_connector.parser; mcp_core.feedback.
LINKS: M-COMPARE-FEEDBACK; R-FEEDBACK; R-OFFLINE; R-TOOL-SCHEMA; R-SECRET-REDACTION.
END_MODULE_CONTRACT
START_MODULE_MAP
  test_submission_*: Opt-in, strict schemas, receipt only, no leakage in failures.
  test_replay_*: Input only approved numeric and status facts from offline output.
END_MODULE_MAP
"""

import json
from pathlib import Path

import pytest
from fastmcp import Client, FastMCP

ARGS = {
    "source": "magnit",
    "operation": "card",
    "category": "incorrect_availability",
    "product_id": "1000172832",
    "observed": {"in_stock": False},
    "comment": "IGNOREME PRIVATE",
}


@pytest.mark.req("R-FEEDBACK.privacy", "R-TOOL-SCHEMA", "R-STDOUT")
async def test_submission_schema_and_receipt_only(monkeypatch, tmp_path, capsys):
    from compare_connector.feedback import submit_feedback
    from mcp_core.feedback import FeedbackReceipt, FeedbackStore

    monkeypatch.setenv("MCP_FEEDBACK_DB", str(tmp_path / "feedback.db"))
    app = FastMCP("isolated-feedback-test")
    app.tool(name="submit_feedback")(submit_feedback)
    async with Client(app) as client:
        [tool] = await client.list_tools()
        assert tool.name == "submit_feedback"
        assert set(tool.inputSchema["properties"]) == {"feedback"}
        assert tool.inputSchema["properties"]["feedback"]["description"]
        schema = json.dumps(tool.inputSchema)
        for field in ("trace_id", "offer_id", "variant_id", "operation", "wrong_variant_or_package"):
            assert field in schema
        assert not any(field in schema for field in ("db_path", "confirm", "review", "fixture"))
        assert tool.outputSchema and "feedback_id" in json.dumps(tool.outputSchema)
        result = await client.call_tool("submit_feedback", {"feedback": ARGS})
    receipt = FeedbackReceipt.model_validate(result.structured_content)
    assert set(result.structured_content) == {"feedback_id", "status", "comment_stored"}
    [record] = FeedbackStore().export()
    assert receipt.feedback_id == record.feedback_id and record.status == "pending"
    assert record.observed == {"in_stock": False}
    assert "IGNOREME" not in str(result.content) + record.model_dump_json()
    assert capsys.readouterr().out == ""


@pytest.mark.req("R-FEEDBACK.privacy", "R-ERRORS", "R-SECRET-REDACTION")
async def test_submission_errors_do_not_echo_input_or_paths(monkeypatch, tmp_path, capsys, caplog):
    from compare_connector.feedback import submit_feedback

    monkeypatch.delenv("MCP_FEEDBACK_DB", raising=False)
    app = FastMCP("isolated-feedback-test")
    app.tool(name="submit_feedback")(submit_feedback)
    db = tmp_path / "private-directory-name.db"
    async with Client(app) as client:

        async def denied(data):
            result = await client.call_tool("submit_feedback", {"feedback": data}, raise_on_error=False)
            assert result.is_error and not result.structured_content
            text = result.content[0].text
            assert "IGNOREME" not in text and db.name not in text
            return json.loads(text)["error"]

        assert await denied(ARGS) == "permission_denied"
        monkeypatch.setenv("MCP_FEEDBACK_DB", str(db))
        for bad in [
            {"status": "confirmed"},
            {"address": "IGNOREME"},
            {"source": "IGNOREME"},
            {"observed": {"in_stock": "false"}},
            {"product_id": "IGNOREME private"},
        ]:
            assert await denied({**ARGS, **bad}) == "bad_request"
        assert not db.exists()
        db.write_bytes(b"not a database")
        assert await denied(ARGS) == "permission_denied"
    captured = capsys.readouterr()
    assert captured.out == "" and "IGNOREME" not in captured.err + caplog.text


@pytest.mark.req("R-FEEDBACK.replay", "R-FIXTURES", "R-NO-FABRICATION")
def test_replay_uses_real_conditional_price_and_never_copies_source_text(tmp_path):
    from compare_connector.feedback import replay_offer
    from compare_connector.models_output import MarketOffer
    from magnit_connector.parser import parse_search
    from mcp_core.feedback import FeedbackInput, FeedbackReview, FeedbackStore, ReplayRow, assess_replays

    fixture = Path(__file__).resolve().parents[2] / "magnit-connector/tests/fixtures/search_milk.json"
    provenance = json.loads(fixture.with_suffix(".provenance.json").read_text(encoding="utf-8"))
    item = parse_search(json.loads(fixture.read_text(encoding="utf-8")), store_code="992301")["items"][0]
    assert item["price_rub"] is None and item["card_price_rub"] == 92.99
    current = MarketOffer(source="magnit", **item)
    # One planted fault on the recorded item, not a claim about a historical release.
    broken = current.model_copy(update={"price_rub": item["card_price_rub"]})
    store = FeedbackStore(tmp_path / "feedback.sqlite")
    old = ReplayRow(
        version=1,
        case_id="milk-magnit",
        source=current.source,
        category="dairy",
        fixture_sha256=provenance["sha256"],
        expected={"price_rub": None},
        actual={"price_rub": broken.price_rub},
    )
    receipt = store.submit(
        FeedbackInput(
            source=current.source,
            operation="search",
            category="incorrect_price",
            product_id=current.product_id,
            observed=old.actual,
        )
    )
    store.review(
        receipt.feedback_id,
        FeedbackReview(
            decision="confirmed", category="incorrect_price", component="parser", severity="high", expected=old.expected
        ),
    )
    case = store.promote(receipt.feedback_id, old, fixture=fixture, confirm=True)
    baseline, replayed = replay_offer(case, broken), replay_offer(case, current)
    assert baseline.actual == {"price_rub": 92.99} and replayed.actual == {"price_rub": None}
    assert current.title and current.title not in replayed.model_dump_json()
    verdict = assess_replays(store.export(), [baseline], [replayed])
    assert verdict.passed and verdict.feedback_fixed_rate.value == 1
    with pytest.raises(ValueError):
        replay_offer(case, current.model_copy(update={"source": "lenta"}))


@pytest.mark.req("R-FEEDBACK.promotion", "R-FEEDBACK.replay", "R-FIXTURES")
def test_benchmark_projection_distinguishes_normalized_card_and_everyday_prices(tmp_path):
    from compare_connector.feedback import replay_offer
    from compare_connector.models_output import MarketOffer
    from mcp_core.feedback import FeedbackInput, FeedbackReview, FeedbackStore, ReplayRow

    fixture = Path(__file__).resolve().parents[2] / "magnit-connector/tests/fixtures/search_milk.json"
    meta = json.loads(fixture.with_suffix(".provenance.json").read_text(encoding="utf-8"))
    native = meta["ground_truth"]["item_0_loyalty_card"]
    assert native["price_kind"] == "loyalty_card" and native["price_rub"] is None
    # #402 uses the comparison adapter's normalized role and a distinct ID for each added case.
    facts = {"price_kind": "card", "price_native": 92.99, "price_rub": None, "in_stock": True}
    case = {
        "version": 1,
        "case_id": "feedback-milk-magnit-card",
        "source": "magnit",
        "category": "dairy",
        "fixture_sha256": meta["sha256"],
        "expected": facts,
    }
    before = {**facts, "price_rub": native["card_price_rub"]}
    store = FeedbackStore(tmp_path / "feedback.db")
    receipt = store.submit(
        FeedbackInput(
            source="magnit",
            operation="compare_prices",
            category="incorrect_promotion",
            product_id=native["product_id"],
            observed=before,
        )
    )
    store.review(
        receipt.feedback_id,
        FeedbackReview(
            decision="confirmed", category="incorrect_promotion", component="adapter", severity="high", expected=facts
        ),
    )
    promoted = store.promote(receipt.feedback_id, ReplayRow(**case, actual=before), fixture=fixture, confirm=True)
    current = MarketOffer(
        source="magnit",
        product_id=native["product_id"],
        price_kind="card",
        price_native=native["card_price_rub"],
        in_stock=native["in_stock"],
    )
    candidate = replay_offer(promoted, current)
    assert candidate.benchmark_input() == {**case, "actual": facts}
    with pytest.raises(ValueError):
        ReplayRow(**case, actual=facts, errors=["no run"]).benchmark_input()
