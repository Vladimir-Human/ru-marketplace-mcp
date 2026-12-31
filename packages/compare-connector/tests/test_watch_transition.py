"""Exercise saved promotion transitions through the public scan, not an injected verdict.

START_MODULE_CONTRACT
PURPOSE: Check that only an explicit regular quote seeds or rearms promotion-only watch history.
SCOPE: Local SQLite, real comparison and METRO parser, simulated HTTP replies.
DEPENDS: compare_connector.watch_scan, mcp_core.watchlist, METRO, pytest.
LINKS: M-WATCH-SCAN; R-GROCERY-WATCH.promotions; R-GROCERY-WATCH.transitions; R-GROCERY-WATCH.coverage.
END_MODULE_CONTRACT
START_MODULE_MAP
  scan: Supply one fresh single-pack quote per invocation.
  test_*: Distinguish a second campaign from an improvement after a coverage gap.
END_MODULE_MAP
"""

import json

import pytest
from compare_connector import server
from compare_connector.watch_scan import compare_watchlist_scan
from mcp_core.watchlist import add_watch

from .test_image_url import _fixture

SLUG = "ekoniva-ultrapasterizovannoe-32-1l-bzmzh"
REGULAR = {"price": 1000, "is_promo": False}
SALE = {"price": 900, "is_promo": True, "old_price": 1000}
LOWER = {"price": 800, "is_promo": True, "old_price": 1000}


@pytest.fixture
def scan(monkeypatch, tmp_path):
    from metro_connector import server as metro

    monkeypatch.setenv("MARKETPLACE_SOURCES", "compare,metro")
    monkeypatch.setenv("COMPARE_AUTO_CBR_FX", "0")
    monkeypatch.setenv("MCP_PRICE_HISTORY_DB", str(tmp_path / "watch.sqlite"))
    for key in ("MARKETPLACE_PRICE_HISTORY_DB", "COMPARE_GROCERY_LOCATION", "COMPARE_EUR_RUB_RATE"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(metro._settings, "store_id", 10)
    monkeypatch.setattr(server, "SOURCES", {"metro": metro})
    watch = add_watch(None, query="молоко", sources=["metro"], target_price_rub=950).watch
    assert watch
    payload = json.loads(_fixture("metro", "search_milk_live.json").read_text(encoding="utf-8"))
    products = payload["data"]["search"]["products"]["products"]
    stock = next(p for p in products if p["slug"] == SLUG)["stocks"][0]
    calls = []

    async def replay(method, url, *, json_body):
        calls.append((method, json_body["variables"]["storeId"]))
        return 200, json.dumps(payload)

    monkeypatch.setattr(metro, "_request_raw", replay)

    async def check(prices, *, history_only=True):
        stock["prices"] = prices
        options = {"product_id": SLUG, "store_key": "10", "promotions_only": True, "history_only": history_only}
        answer = await compare_watchlist_scan(watch_id=watch.watch_id, options=options)
        assert calls == [("POST", 10)]
        calls.clear()
        return answer

    return check


@pytest.mark.req("R-GROCERY-WATCH.promotions", "R-GROCERY-WATCH.transitions", "R-FIXTURES")
@pytest.mark.parametrize("history_only", [True, False])
async def test_public_scan_rearms_only_after_confirmed_regular_price(scan, history_only):
    results = [await scan(prices, history_only=history_only) for prices in (REGULAR, SALE, REGULAR, LOWER)]
    assert [r.checks[0].warnings for r in results] == [[], [], [], []]
    assert all(r.complete for r in results)
    assert [[e.event_type for e in r.events] for r in results] == [[], ["promotion_started"], [], ["promotion_started"]]
    first, second = results[1].events[0], results[3].events[0]
    assert (first.current_price_rub, first.historical_min_rub) == (900, 1000)
    assert (second.current_price_rub, second.previous_price_rub, second.historical_min_rub) == (800, 1000, 900)
    assert first.event_id != second.event_id


@pytest.mark.req("R-GROCERY-WATCH.promotions", "R-GROCERY-WATCH.coverage", "R-FIXTURES")
@pytest.mark.parametrize(
    "missing",
    [
        {},
        {"is_promo": None},
        {"is_promo": 0},
        {"is_promo": True},
        {"is_promo": False, "old_price": 1200},
        {"is_promo": False, "discount": 20},
        {"is_promo": False, "old_price": False},
        {"is_promo": False, "discount": False},
    ],
)
async def test_unproven_regular_price_preserves_campaign_and_verified_price(scan, missing):
    initial = await scan(REGULAR)
    assert initial.complete and not initial.events
    started = await scan(SALE)
    assert [e.event_type for e in started.events] == ["promotion_started"]
    gap = await scan({"price": 1000, **missing})
    assert not gap.complete and not gap.events
    assert gap.checks[0].warnings == ["promotion_evidence_missing"]
    improved = await scan(LOWER)
    assert improved.complete and [e.event_type for e in improved.events] == ["promotion_improved"]
    assert improved.events[0].previous_price_rub == 900
