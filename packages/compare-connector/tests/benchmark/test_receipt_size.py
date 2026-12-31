"""Public replies retain legacy offer sets before the whole-offer budget is spent.

START_MODULE_CONTRACT
PURPOSE: Prevent absent evidence from evicting an offer while retaining measured facts and real warnings.
SCOPE: Existing recorded responses and typed measurements only. No network or user record.
DEPENDS: replay.RecordingStub, compare_connector.server, decide, models_output; FastMCP Client.
LINKS: R-OFFER-FRESHNESS.compatibility, R-INTERFACE-GUARDS.output-size.
END_MODULE_CONTRACT
"""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
import replay
from compare_connector import decide, server
from compare_connector.models_output import CompareResponse, MarketOffer, OfferFreshness
from fastmcp import Client


@pytest.mark.req("R-OFFER-FRESHNESS.compatibility", "R-INTERFACE-GUARDS.output-size")
@pytest.mark.parametrize("filename", ["c1-iphone16-128gb.json", "c2-samsung-galaxy-s25-256gb.json"])
async def test_recorded_comparison_keeps_all_25_offers_within_the_original_wire_budget(monkeypatch, filename):
    path = Path(__file__).with_name("recordings") / filename
    tape = json.loads(path.read_text(encoding="utf-8"))
    stub = replay.RecordingStub([tape])
    names = list(tape["sources"])
    monkeypatch.delenv("MARKETPLACE_SOURCES", raising=False)
    monkeypatch.setattr(server, "SOURCES", stub.sources(names))
    async with Client(server.mcp) as client:
        result = await client.call_tool("compare_prices", {"query": tape["query"], "sources": names})
    assert not result.is_error and not stub.unrecorded
    reply = result.structured_content
    assert len(json.dumps(reply, ensure_ascii=False)) <= 40_000
    assert reply["total_offers"] == len(reply["offers"]) == 25
    assert not any(w.startswith("info:offers_omitted:") for w in reply["warnings"])
    checked = CompareResponse.model_validate(reply)
    assert len(checked.offers) == 25 and all(o.freshness is not None for o in checked.offers)
    for offer in reply["offers"]:
        info = offer["freshness"]
        assert info["status"] == "unknown" and info["price_verified"] is False
        assert info["data_origin"] in ("search_result", "product_card", "cache")


@pytest.mark.req("R-OFFER-FRESHNESS.compatibility", "R-INTERFACE-GUARDS.output-size")
def test_tight_answer_keeps_zero_age_negative_stock_and_times_without_mutating_the_source():
    stamp = datetime(2026, 12, 1, tzinfo=UTC)
    evidence = OfferFreshness(
        data_origin="api",
        fetched_at=stamp,
        cache_hit=False,
        cache_age_s=0,
        card_in_stock=False,
        warnings=["stock_unverified"],
    )
    rows = [MarketOffer(source="globus", product_id=str(i), price_rub=99, freshness=evidence) for i in range(6)]
    answer = CompareResponse(offers=rows, cheapest=rows[0], cheapest_comparable=rows[0], total_offers=len(rows))
    original = answer.model_dump(mode="json")
    limit = len(json.dumps(original, ensure_ascii=False)) - 200
    fitted = decide._fit_answer(answer, limit=limit).model_dump(mode="json")
    assert len(json.dumps(fitted, ensure_ascii=False)) <= limit
    assert len(fitted["offers"]) == 6 and not fitted["warnings"]
    assert answer.model_dump(mode="json") == original
    for row in [*fitted["offers"], fitted["cheapest"], fitted["cheapest_comparable"]]:
        info = row["freshness"]
        assert info["cache_hit"] is False and info["cache_age_s"] == 0
        assert info["stock_verified"] is False and info["card_in_stock"] is False
        assert info["warnings"] == ["stock_unverified"]
        assert OfferFreshness.model_validate(info) == evidence
    assert CompareResponse.model_validate(fitted).model_dump(mode="json") == original
