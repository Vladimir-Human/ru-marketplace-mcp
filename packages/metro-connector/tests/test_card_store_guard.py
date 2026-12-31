"""Offline Metro card guard: the requested store is not the stock row behind a quote."""

import json
from pathlib import Path
from typing import Any

import pytest
from mcp_core.cache import TTLCache
from metro_connector import server


@pytest.fixture
def replay(monkeypatch: pytest.MonkeyPatch) -> tuple[dict[str, Any], list[int]]:
    raw = json.loads((Path(__file__).parent / "fixtures/card_milk_tiers_live.json").read_text(encoding="utf-8"))
    stock = raw["data"]["search"]["products"]["products"][0]["stocks"][0]
    assert stock["store_id"] == 10
    requests: list[int] = []

    async def fetch(method: str, url: str, *, json_body: dict[str, Any]) -> tuple[int, str]:
        requests.append(json_body["variables"]["storeId"])
        return 200, json.dumps(raw)

    monkeypatch.setattr(server, "_request_raw", fetch)
    monkeypatch.setattr(server, "_cache", TTLCache(ttl_s=60))
    return stock, requests


@pytest.mark.req("R-GROCERY-LOCATION.evidence", "R-NO-FABRICATION", "R-METRO-CONNECTOR.prices")
@pytest.mark.parametrize("unavailable", [False, True])
async def test_other_store_cannot_supply_price_or_availability(replay, unavailable):
    stock, _ = replay
    if unavailable:
        stock["eshop_availability"] = False
    card = await server.metro_card("116033", store_id=11)
    assert not card.meta.healthy
    assert any(w.startswith("store_mismatch:") for w in card.meta.warnings)
    assert card.store_id == 11 and card.quoted_store_id == 10
    assert "quoted_store_id" not in card.model_dump()
    assert card.article == "116033" and card.title
    assert card.price_rub is None and card.old_price_rub is None and card.unit_price_rub is None
    assert card.offline_price_rub is None and card.wholesale_price_rub is None and not card.wholesale_tiers
    assert card.in_stock is None and card.stock_qty is None and not card.availability


@pytest.mark.req("R-GROCERY-LOCATION.evidence", "R-CACHE-VALIDATED", "R-METRO-CONNECTOR.isolation")
async def test_only_matching_store_card_is_reused_after_conflict(replay):
    stock, requests = replay
    await server.metro_card("116033", store_id=11)
    assert len(server._cache) == 0
    stock["store_id"] = 11
    for _ in range(2):
        card = await server.metro_card("116033", store_id=11)
        assert card.meta.healthy and card.quoted_store_id == 11
        assert card.price_rub == 119 and card.in_stock is True
    assert requests == [11, 11]


@pytest.mark.req("R-GROCERY-LOCATION.evidence", "R-NO-FABRICATION")
async def test_missing_stock_node_is_not_a_conflict_or_proof_of_selection(replay):
    stock, _ = replay
    del stock["store_id"]
    missing = await server.metro_card("116033", store_id=11)
    assert missing.meta.healthy and missing.quoted_store_id is None and missing.price_rub == 119
    assert not any(w.startswith("store_mismatch:") for w in missing.meta.warnings)
    stock["store_id"] = 10
    conflict = await server.metro_card("116033", store_id=12)
    assert not conflict.meta.healthy and conflict.price_rub is None
