"""Offline acceptance at the public MCP boundary for grocery plans and source interruptions.

START_MODULE_CONTRACT
PURPOSE: Keep legacy clients, use typed quantity lines, never stop healthy shops on another shop’s interruption.
SCOPE: Public clients with controlled listing inputs or native captured search results. Never contact stores.
DEPENDS: compare_connector.server, fastmcp, pytest, mcp_core.errors, METRO parser.
LINKS: M-COMPARE; M-COMPARE-BASKET; R-COMPARE-BASKET.request; R-COMPARE-BASKET.interruption.
END_MODULE_CONTRACT
START_MODULE_MAP
  test_*: API compatibility, eligibility and request-local interruption handling.
END_MODULE_MAP
"""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from compare_connector import server
from compare_connector.models_output import MarketOffer
from fastmcp import Client
from mcp_core.errors import ChallengeRequiredError


@pytest.mark.req("R-COMPARE-BASKET.request", "R-COMPARE-BASKET.lines", "R-TOOL-SCHEMA")
async def test_mcp_amounts_are_opt_in_and_legacy_stickers_stay_unchanged(monkeypatch):
    from metro_connector.models_output import MetroSearchResponse
    from metro_connector.parser import parse_search_payload

    called = []

    async def captured(query, **kwargs):
        called.append(query)
        name = "search_online_levels_live.json" if query == "молоко Распак" else "search_milk_live.json"
        path = Path(__file__).resolve().parents[2] / "metro-connector" / "tests" / "fixtures" / name
        return MetroSearchResponse(
            store_id=10, items=parse_search_payload(json.loads(path.read_text(encoding="utf-8")))["items"]
        )

    monkeypatch.setattr(server, "SOURCES", {"metro": SimpleNamespace(metro_search=captured)})
    monkeypatch.setenv("MARKETPLACE_SOURCES", "metro,compare")
    lines = [
        {"query": "молоко Распак", "quantity": 3, "unit": "package"},
        {"query": "молоко", "quantity": 2, "unit": "l", "required_attributes": {"fat": "3.2%"}},
    ]
    old = {"items": ["молоко Распак", "молоко"], "sources": ["metro"]}
    async with Client(server.mcp) as client:
        plain = (await client.call_tool("compare_basket", old)).structured_content
        assert plain["items"][1]["best_offer"]["price_rub"] == 104
        assert plain["items"][1]["best_offer"]["purchase"] is None
        regular = (await client.call_tool("compare_basket", {"items": lines})).structured_content
        tiered = (
            await client.call_tool("compare_basket", {"items": lines, "use_online_tiers": True})
        ).structured_content
        assert regular["split_complete"] and regular["split_basket_total_rub"] == 964
        assert tiered["best_single_store_total_rub"] == 892
        assert tiered["items"][0]["best_offer"]["purchase"]["applied_min_qty"] == 3
        assert tiered["items"][1]["best_offer"]["purchase"]["sale_units"] == 2
        assert (await client.call_tool("compare_basket", old)).structured_content == plain
        called.clear()
        for invalid in (
            {"items": [lines[0], "чай"]},
            {"items": [lines[1], lines[1]]},
            {"items": [lines[0], {**lines[1], "quantity": True}]},
            {"items": lines, "sort_by": "unit_price"},
            {"items": lines, "sources": ["@hardware"]},
            {"items": lines, "sources": []},
            {**old, "use_online_tiers": True},
        ):
            rejected = await client.call_tool("compare_basket", invalid, raise_on_error=False)
            assert rejected.is_error and rejected.structured_content is None
        assert not called


@pytest.mark.req("R-COMPARE-BASKET.interruption", "R-CHALLENGE-ACTION", "R-COMPARE-BASKET.tool")
async def test_a_single_source_pause_does_not_block_healthy_shops_or_leak_into_another_basket(monkeypatch):
    calls = []

    async def unavailable(query, limit):
        calls.append(query)
        raise ChallengeRequiredError("store needs manual verification", provider="lenta", challenge_type="captcha")

    async def priced(query, limit):
        return [MarketOffer(source="magnit", product_id=query, title=query, price_rub=50)]

    monkeypatch.delenv("MARKETPLACE_SOURCES", raising=False)
    monkeypatch.setenv("COMPARE_BASKET_CONCURRENCY", "1")
    monkeypatch.setattr(server, "SOURCES", dict.fromkeys(("magnit", "lenta"), object()))
    monkeypatch.setattr(server, "_SEARCH_IMPLS", {"magnit": priced, "lenta": unavailable})
    request = {"items": ["сыр", "молоко", "яблоки"], "sources": ["magnit", "lenta"]}
    async with Client(server.mcp) as client:
        first = (await client.call_tool("compare_basket", request)).structured_content
        assert calls == ["сыр"]
        assert first["complete"] is False and first["split_complete"] is True
        assert first["best_single_store"] == "magnit" and first["best_single_store_total_rub"] == 150
        assert all(row["sources_failed"] == ["lenta"] for row in first["items"])
        assert len([note for note in first["warnings"] if note.startswith("source_paused:") and "lenta" in note]) == 1
        await client.call_tool("compare_basket", request)
        assert calls == ["сыр", "сыр"]


@pytest.mark.req("R-COMPARE-BASKET.interruption", "R-CHALLENGE-ACTION")
async def test_parallel_first_wave_is_local_to_each_basket_and_only_pauses_the_affected_shop(monkeypatch):
    import asyncio

    attempts = []
    successful = []
    entered = asyncio.Event()

    async def blocked(query, limit):
        attempts.append(query)
        await asyncio.wait_for(entered.wait(), timeout=3)
        raise ChallengeRequiredError("verification", provider="lenta", challenge_type="captcha")

    async def healthy(query, limit):
        successful.append(query)
        entered.set()
        return [MarketOffer(source="metro", product_id=query, title=query, price_rub=42)]

    monkeypatch.setenv("COMPARE_BASKET_CONCURRENCY", "3")
    monkeypatch.delenv("MARKETPLACE_SOURCES", raising=False)
    monkeypatch.setattr(server, "_SEARCH_IMPLS", {"lenta": blocked, "metro": healthy})
    monkeypatch.setattr(server, "SOURCES", dict.fromkeys(("lenta", "metro"), object()))
    queries = [["яблоки", "молоко", "печенье"], ["тофу", "чай", "сыр"]]
    # Both independent users may start the store; neither fans a challenge out into three requests.
    results = await asyncio.gather(*(server.compare_basket(q, sources=["lenta", "metro"]) for q in queries))
    assert all(r.split_complete and not r.complete and r.best_single_store_total_rub == 126 for r in results)
    assert sorted(successful) == sorted(queries[0] + queries[1])
    assert len(attempts) == 2 and all(len(set(attempts) & set(q)) == 1 for q in queries)
    assert all(sum(w.startswith("source_paused:") for w in r.warnings) == 1 for r in results)
