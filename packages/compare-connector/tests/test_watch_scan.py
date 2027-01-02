"""Scan saved watches, integrating an offline METRO replay and explicitly controlled comparison outcomes.

START_MODULE_CONTRACT
PURPOSE: Verify the fresh-search workflow, conservative coverage checks and atomic opt-in publication.
SCOPE: Temporary SQLite only. The METRO transport returns its pinned capture; domain cases use typed results.
DEPENDS: compare_connector, mcp_core.watchlist, mcp_core.price_history, METRO, FastMCP, pytest.
LINKS: M-WATCH-SCAN; M-WATCH-MODELS; R-GROCERY-WATCH; R-PRICE-WATCHLIST.
KEYWORDS: unpublished page, temporary SQLite, retry receipt.
END_MODULE_CONTRACT
START_MODULE_MAP
  test_*: Compatibility, freshness, failures, permission to query, restart, concurrency, events.
  test_cancellation_*: A cancelled page leaves its first event available to the first successful retry.
END_MODULE_MAP
"""

import asyncio
import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from compare_connector.models_output import CompareResponse, MarketOffer, SaleTerms, SourceOutcome
from mcp_core.price_history import query_observations, record_observations
from mcp_core.watchlist import add_watch, list_watches, remove_watch

BASE = datetime(2026, 12, 10, 10, tzinfo=UTC)
LINK = "https://online.metro-cc.ru/products/beans"


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    for name in ("MCP_PRICE_HISTORY_DB", "MARKETPLACE_PRICE_HISTORY_DB", "MCP_PRICE_HISTORY", "COMPARE_EUR_RUB_RATE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("MARKETPLACE_SOURCES", "metro,lenta,compare")
    monkeypatch.setenv("COMPARE_AUTO_CBR_FX", "0")


def _save(path, **fields):
    args = {"query": "Кофе", "sources": ["metro"], "target_price_rub": 700, "note": "private-note"}
    item = add_watch(path, **(args | fields)).watch
    assert item
    return item


def _response(price=680, *, now=BASE, query="Кофе", **fields):
    args = {
        "source": "metro",
        "store_key": "10",
        "product_id": "beans",
        "variant_id": "a",
        "title": "Кофе Бренд 500 г",
        "brand": "Бренд",
        "url": LINK,
        "price_kind": "regular",
        "price_rub": price,
        "in_stock": price is not None,
        "sale_terms": SaleTerms(weight_g=500, category="Кофе"),
    }
    row = MarketOffer(**(args | fields))
    outcome = SourceOutcome(source="metro", status="ok", offers_returned=1, observed_at=now.isoformat(), region="R1")
    return CompareResponse(
        query=query,
        complete=True,
        sources_ok=["metro"],
        sources_queried=["metro"],
        total_offers=1,
        offers=[row],
        source_outcomes=[outcome],
    )


async def _run(path, reply, *, now=BASE, **kwargs):
    from compare_connector.watch_scan import run_watchlist_scan

    async def search(**request):
        return reply

    return await run_watchlist_scan(search=search, db_path=path, clock=lambda: now, **kwargs)


@pytest.mark.req("R-GROCERY-WATCH.identity", "R-COMPARE-GROCERY-DEALS.request", "R-NO-FABRICATION")
@pytest.mark.parametrize(
    ("query", "wrong_title"),
    [
        ("кофе", "Напиток без кофе 250 г"),
        ("Кофе без сахара", "Кофе с добавлением сахара без молока 250 г"),
    ],
)
async def test_text_watch_rejects_wrong_negation_without_consuming_the_target_event(tmp_path, query, wrong_title):
    path = tmp_path / "watch.db"
    _save(path, query=query, target_price_rub=85)
    pack = SaleTerms(weight_g=250)
    wrong = await _run(path, _response(80, query=query, title=wrong_title, sale_terms=pack))
    assert [event.event_type for event in wrong.events] == []
    assert wrong.checks[0].status == "inconclusive"
    assert wrong.checks[0].warnings == ["no_verified_listing"]

    later = BASE + timedelta(minutes=1)
    correct = await _run(
        path,
        _response(80, query=query, title="Кофе без сахара 250 г", sale_terms=pack, now=later),
        now=later,
    )
    assert correct.complete
    assert [event.event_type for event in correct.events] == ["target_price_reached"]


@pytest.mark.req("R-GROCERY-WATCH.identity", "R-COMPARE-GROCERY-DEALS.request", "R-NO-FABRICATION")
@pytest.mark.parametrize("wrong_title", ["Кофе 250 г", "Кофе 5×50 г", "Кофе 2×125 г / 5×50 г"])
async def test_text_watch_requires_the_requested_multipack_before_triggering(tmp_path, wrong_title):
    path = tmp_path / "watch.db"
    query = "кофе 2×125 г"
    _save(path, query=query, target_price_rub=90)
    larger = await _run(path, _response(80, query=query, title="Кофе 300 г", sale_terms=SaleTerms(weight_g=300)))
    assert not larger.events and larger.checks[0].status == "inconclusive"

    pack = SaleTerms(weight_g=250)
    wrong = await _run(path, _response(80, query=query, title=wrong_title, sale_terms=pack))
    assert [event.event_type for event in wrong.events] == []
    assert wrong.checks[0].status == "inconclusive"
    assert wrong.checks[0].warnings == ["no_verified_listing"]

    later = BASE + timedelta(minutes=1)
    correct = await _run(
        path,
        _response(80, query=query, title="Кофе 125 г × 2", sale_terms=pack, now=later),
        now=later,
    )
    assert correct.complete
    assert [event.event_type for event in correct.events] == ["target_price_reached"]


@pytest.mark.req("R-GROCERY-WATCH.storage", "R-PRICE-WATCHLIST.opt-in")
async def test_disabled_and_empty_databases_do_not_write_or_dispatch(tmp_path):
    from compare_connector.watch_scan import run_watchlist_scan

    async def never(**request):
        pytest.fail("an empty watchlist must not contact a store")

    off = await run_watchlist_scan(search=never)
    empty = await run_watchlist_scan(search=never, db_path=tmp_path / "absent" / "w.db")
    assert not off.enabled and not off.complete and not off.events and off.warnings
    assert empty.enabled and empty.complete and not empty.checks
    assert not list(tmp_path.iterdir())
    bad = tmp_path / "private-location.db"
    bad.write_bytes(b"invalid SQLite")
    broken = await run_watchlist_scan(search=never, db_path=bad)
    assert not broken.complete and broken.warnings and bad.name not in broken.model_dump_json()


@pytest.mark.req("R-GROCERY-WATCH.storage", "R-PRICE-WATCHLIST.crud-and-coexist", "R-GROCERY-WATCH.transitions")
async def test_old_database_survives_migration_and_restart_without_storing_text_or_mixing_unscoped_prices(tmp_path):
    path = tmp_path / "w.db"
    saved = _save(path, url=LINK)
    rows = [
        {
            "source": "metro",
            "product_id": "beans",
            "variant_id": "a",
            "price_rub": price,
            "in_stock": True,
            "observed_at": (BASE + timedelta(minutes=minute)).isoformat(),
        }
        for minute, price in ((-1, 1200), (0, 680), (1, 100))
    ]
    assert record_observations(rows, db_path=path, now=BASE) == 3
    first = await _run(path, _response(), watch_id=saved.watch_id)
    assert first.complete and first.checks[0].status == "checked"
    assert [e.event_type for e in first.events] == ["target_price_reached"]
    assert first.events[0].historical_min_rub is None
    assert first.events[0].url == LINK and first.events[0].store_key == "10"
    assert "private-note" not in first.model_dump_json()
    # Each invocation must reopen SQLite. No Python session state is passed to the next invocation.
    again_at = BASE + timedelta(hours=1)
    again = await _run(path, _response(now=again_at), now=again_at)
    assert again.complete and not again.events
    assert again.checks[0].last_triggered_at == BASE and again.checks[0].last_evaluated_at == again_at
    lower_at = BASE + timedelta(hours=2)
    lower = await _run(path, _response(600, now=lower_at), now=lower_at)
    assert {e.event_type for e in lower.events} == {"price_drop", "historical_low"}
    assert all(e.historical_min_rub == 680 and e.previous_price_rub == 680 for e in lower.events)
    assert list_watches(path).watches == (saved,)
    assert [r.price_rub for r in query_observations("metro", "beans", variant_id="a", db_path=path)[2]] == [
        1200,
        680,
        100,
    ]
    with closing(sqlite3.connect(path)) as db:
        stored = str(db.execute("SELECT * FROM price_watch_scan").fetchall())
        assert first.events[0].event_id in stored
        assert not any(text in stored for text in ("private-note", "Кофе", "beans", LINK))
    assert remove_watch(path, saved.watch_id).removed
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT COUNT(*) FROM price_watch_scan").fetchone() == (0,)


@pytest.mark.req("R-GROCERY-WATCH.storage", "R-GROCERY-WATCH.coverage")
async def test_overlapping_calls_do_not_repeat_a_search_and_delete_during_io_cannot_publish(tmp_path):
    from compare_connector.watch_scan import run_watchlist_scan

    path = tmp_path / "w.db"
    item = _save(path)
    entered = asyncio.Event()
    resume = asyncio.Event()
    calls = []

    async def waiting(**request):
        calls.append(request["query"])
        entered.set()
        await asyncio.wait_for(resume.wait(), timeout=5)
        return _response()

    async def scan():
        return await run_watchlist_scan(search=waiting, db_path=path, clock=lambda: BASE)

    active = asyncio.create_task(scan())
    await asyncio.wait_for(entered.wait(), timeout=5)
    try:
        overlap = await scan()
        assert not overlap.complete and not overlap.events and calls == [item.query]
        assert remove_watch(path, item.watch_id).removed
    finally:
        resume.set()
        stopped = await active
    assert not stopped.complete and not stopped.events
    replacement = _save(path)
    accepted = await scan()
    assert [event.watch_id for event in accepted.events] == [replacement.watch_id]


@pytest.mark.req("R-GROCERY-WATCH.storage", "R-GROCERY-WATCH.transitions")
@pytest.mark.parametrize("interrupted", [False, True])
async def test_cancellation_before_page_return_does_not_consume_an_earlier_event(tmp_path, interrupted):
    from compare_connector.watch_scan import run_watchlist_scan

    path = tmp_path / "batch.db"
    first = _save(path)
    second = _save(path, query="Кофе запас")
    stamp = BASE
    entered = asyncio.Event()
    calls = []

    async def search(**request):
        query = request["query"]
        calls.append(query)
        if interrupted and len(calls) == 2:
            entered.set()
            await asyncio.Event().wait()
        if query == second.query:
            return _response(790, now=stamp, query=query, title="Кофе запас 500 г", product_id="other", url="")
        return _response(680, now=stamp)

    async def scan():
        return await run_watchlist_scan(search, db_path=path, clock=lambda: stamp)

    def receipt():
        with closing(sqlite3.connect(path)) as db:
            row = db.execute("SELECT state_json FROM price_watch_scan WHERE watch_id = ?", (first.watch_id,)).fetchone()
        return json.loads(row[0])["receipts"]["target_price_reached"]["event_id"] if row else None

    pages = []
    if interrupted:
        pending = asyncio.create_task(scan())
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            # The lease must not hold a write transaction during the second search.
            with closing(sqlite3.connect(path, timeout=0)) as db:
                db.execute("BEGIN IMMEDIATE")
        finally:
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
    else:
        pages.append(await scan())
    before_retry = receipt()
    for _ in range(2):
        stamp += timedelta(seconds=15)
        pages.append(await scan())

    assert calls == [first.query, second.query] * 3
    assert all(page.complete and not page.warnings and page.next_after_watch_id is None for page in pages)
    assert all([check.status for check in page.checks] == ["checked", "checked"] for page in pages)
    assert [(e.watch_id, e.event_type) for e in pages[0].events] == [(first.watch_id, "target_price_reached")]
    assert not any(page.events for page in pages[1:])
    assert receipt() == pages[0].events[0].event_id
    assert before_retry == (None if interrupted else receipt())


@pytest.mark.req("R-GROCERY-WATCH.identity", "R-GROCERY-WATCH.coverage", "R-NO-FABRICATION")
@pytest.mark.parametrize(
    "bad",
    [
        "partial",
        "missing_outcome",
        "wrong_source",
        "unhealthy",
        "stale",
        "cached",
        "future",
        "stamp",
        "empty",
        "truncated",
        "missing_price",
        "unrelated",
        "variant",
        "product",
        "url",
        "pack",
        "size_conflict",
        "ambiguous",
        "stock",
        "store",
        "unknown_store",
        "region",
        "conditional",
        "currency",
        "query",
        "brand",
        "duplicate",
    ],
)
async def test_insufficient_evidence_never_changes_stock_or_the_price_baseline(tmp_path, bad):
    path = tmp_path / "w.db"
    _save(path, url=LINK)
    opts = {
        "product_id": "beans",
        "variant_id": "a",
        "store_key": "10",
        "region": "R1",
        "brand": "Бренд",
        "package_size": "500 г",
        "category": "Кофе",
        "required_attributes": {"type": "Кофе"},
    }
    assert (await _run(path, _response(1000), options=opts)).complete
    now = BASE + timedelta(hours=1)
    response = _response(400, now=now)
    row, outcome = response.offers[0], response.source_outcomes[0]
    match bad:
        case "partial":
            response.complete = False
        case "missing_outcome":
            response.source_outcomes.clear()
        case "wrong_source":
            response.sources_ok = ["lenta"]
        case "unhealthy":
            outcome.warnings = ["parser_drift"]
        case "stale":
            outcome.observed_at = BASE.isoformat()
        case "cached":
            outcome.warnings = ["info:stale_cache: unavailable"]
        case "future":
            outcome.observed_at = (now + timedelta(hours=1)).isoformat()
        case "stamp":
            outcome.observed_at = ""
        case "empty":
            response.offers.clear()
            outcome.offers_returned = response.total_offers = 0
        case "truncated":
            response.total_offers = 2
        case "missing_price":
            row.price_rub = None
        case "unrelated":
            row.title = "Чай 500 г"
        case "variant":
            row.variant_id = "b"
        case "product":
            row.product_id = "other"
        case "url":
            row.url = "https://example.invalid/products/beans"
        case "pack":
            row.title = "Кофе Бренд 250 г"
        case "size_conflict":
            row.sale_terms = SaleTerms(weight_g=250, category="Кофе")
        case "ambiguous":
            row.title = "Кофе Бренд 400–500 г"
        case "stock":
            row.in_stock = None
        case "store":
            row.store_key = "11"
        case "unknown_store":
            row.store_key = ""
        case "region":
            outcome.region = "R2"
        case "conditional":
            row.price_kind = "card"
        case "currency":
            row.currency = "eur"
        case "query":
            response.query = "Сыр"
        case "brand":
            row.brand = "Другая марка"
        case "duplicate":
            response.offers.append(row.model_copy(update={"in_stock": False, "price_rub": None}))
            outcome.offers_returned = response.total_offers = 2
    failed = await _run(path, response, options=opts, now=now)
    assert not failed.complete and failed.checks[0].status == "inconclusive" and not failed.events
    after = now + timedelta(hours=1)
    checked = await _run(path, _response(600, now=after), now=after, options=opts)
    assert {e.event_type for e in checked.events} == {"target_price_reached", "price_drop", "historical_low"}
    assert all(e.historical_min_rub == 1000 for e in checked.events)


@pytest.mark.req("R-GROCERY-WATCH.coverage", "R-CHALLENGE-ACTION")
@pytest.mark.parametrize("code", ["challenge_required", "rate_limited"])
async def test_pause_skips_further_requests_and_survives_restart_without_stopping_healthy_stores(tmp_path, code):
    from compare_connector.watch_scan import run_watchlist_scan

    path = tmp_path / "w.db"
    first = _save(path, sources=["metro", "lenta"])
    second = _save(path, sources=["lenta"])
    other = _save(path)
    calls = []
    stamp = BASE

    async def mixed(**request):
        calls.append(request["sources"])
        result = _response(now=stamp)
        if "lenta" in request["sources"]:
            result.complete = False
            result.sources_queried.append("lenta")
            result.source_outcomes.append(
                SourceOutcome(
                    source="lenta",
                    status="blocked",
                    error_code=code,
                    retry_after_s=600,
                    requires_user_action=code == "challenge_required",
                    detail="private-detail",
                )
            )
        return result

    async def check():
        return await run_watchlist_scan(search=mixed, db_path=path, clock=lambda: stamp)

    batch = await check()
    assert not batch.complete and [e.watch_id for e in batch.events] == [other.watch_id]
    checks = {c.watch_id: c for c in batch.checks}
    assert checks[first.watch_id].status == "inconclusive" and checks[first.watch_id].source_errors["lenta"] == code
    assert checks[second.watch_id].status == "skipped" and checks[other.watch_id].status == "checked"
    assert sum("lenta" in call for call in calls) == 1 and "private-detail" not in batch.model_dump_json()
    stamp += timedelta(minutes=5)
    assert not (await check()).events
    assert sum("lenta" in call for call in calls) == 1
    stamp += timedelta(hours=1)
    await check()
    assert sum("lenta" in call for call in calls) == (1 if code == "challenge_required" else 2)


@pytest.mark.req("R-GROCERY-WATCH.identity", "R-GROCERY-WATCH.transitions")
async def test_unit_target_uses_confirmed_pack_and_never_falls_back_to_package(tmp_path):
    path = tmp_path / "w.db"
    _save(path, sort_by="unit_price", target_price_rub=1000)
    assert not (await _run(path, _response(490))).complete
    assert not (await _run(path, _response(490), options={"unit": "l"})).events
    high = await _run(path, _response(560), options={"unit": "kg"})
    assert high.complete and not high.events
    now = BASE + timedelta(hours=1)
    low = await _run(path, _response(500, now=now), now=now, options={"unit": "kg"})
    hit = next(e for e in low.events if e.event_type == "target_price_reached")
    assert hit.current_price_rub == 500 and hit.unit_price_rub == hit.target_price_rub == 1000
    assert hit.target_unit == "kg"


@pytest.mark.req("R-GROCERY-WATCH.promotions", "R-GROCERY-WATCH.transitions")
async def test_deals_need_same_listing_same_store_current_confirmation_and_do_not_replace_stock(tmp_path):
    from compare_connector.watch_models import WatchPromotion

    path = tmp_path / "w.db"
    _save(path)
    opts = {"promotions_only": True}
    sale = WatchPromotion(
        source="metro",
        store_key="10",
        product_id="beans",
        variant_id="a",
        observed_at=BASE.isoformat(),
        fresh=True,
        promotion_type="discount",
        price_rub=800,
        old_price_rub=1000,
        eligibility="eligible",
    )
    for mismatch in ({"variant_id": "b"}, {"store_key": "2"}, {"fresh": False}, {"price_rub": 100}):
        wrong = sale.model_copy(update=mismatch)
        refused = await _run(path, _response(800), promotions=lambda *_, info=wrong: info, options=opts)
        assert not refused.events and not refused.complete
    first = await _run(path, _response(800), promotions=lambda *_: sale, options=opts)
    assert [e.event_type for e in first.events] == ["promotion_started"]
    then = BASE + timedelta(hours=1)
    out = await _run(path, _response(None, now=then), now=then)
    assert [e.event_type for e in out.events] == ["offer_disappeared"]
    later = then + timedelta(hours=1)
    back = await _run(path, _response(800, now=later), now=later)
    assert [e.event_type for e in back.events] == ["back_in_stock"]


@pytest.mark.req("R-GROCERY-WATCH.coverage", "R-GROCERY-WATCH.identity")
async def test_bad_inputs_and_unselected_sources_fail_before_dispatch(tmp_path, monkeypatch):
    from compare_connector.watch_scan import run_watchlist_scan
    from mcp_core.errors import BadRequestError

    path = tmp_path / "w.db"
    item = _save(path)

    async def never(**request):
        pytest.fail("a rejected request must not reach any source")

    for request in (
        {"watch_id": True},
        {"watch_id": 2**63},
        {"options": {"min_drop_pct": True}},
        {"options": {"min_drop_rub": float("nan")}},
        {"options": {"current_best_rub": 1}},
        {"options": {"unit": "g"}},
        {"options": {"package_size": "0-500 g"}},
    ):
        with pytest.raises(BadRequestError):
            await run_watchlist_scan(search=never, db_path=path, **request)
    with closing(sqlite3.connect(path)) as db:
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name = ?", ("price_watch_scan",)).fetchall()
    monkeypatch.setenv("MARKETPLACE_SOURCES", "lenta,compare")
    result = await run_watchlist_scan(search=never, db_path=path)
    assert not result.complete and not result.events and result.checks[0].watch_id == item.watch_id


@pytest.mark.req("R-GROCERY-WATCH.coverage", "R-TOOL-SCHEMA", "R-PRICE-WATCHLIST.evaluate")
async def test_real_search_and_capture_through_the_same_tool_without_manual_prices(tmp_path, monkeypatch):
    from compare_connector import server
    from compare_connector.watch_scan import compare_watchlist_scan
    from fastmcp import Client, FastMCP
    from metro_connector import server as metro

    # Registration is local to this test. Only the HTTP boundary is replaced, not the parser,
    # public compare_prices, whitelist, target evaluator, SQLite or adapter.
    async def captured(method, url, *, json_body):
        calls.append((method, json_body["variables"]["storeId"], metro._BYPASS_CACHE.get()))
        return 200, fixture.read_text(encoding="utf-8")

    calls = []
    fixture = Path(__file__).resolve().parents[2] / "metro-connector/tests/fixtures/search_milk_live.json"
    monkeypatch.setattr(metro, "_request_raw", captured)
    monkeypatch.setattr(server, "SOURCES", {"metro": metro})
    monkeypatch.setenv("MCP_PRICE_HISTORY_DB", str(tmp_path / "local.db"))
    slug = "ekoniva-ultrapasterizovannoe-32-1l-bzmzh"
    watch = _save(None, query="молоко", target_price_rub=120, url=f"https://online.metro-cc.ru/products/{slug}")
    mcp = FastMCP("watch-replay")
    mcp.tool(compare_watchlist_scan)
    async with Client(mcp) as client:
        for bad in ({"watch_id": True}, {"watch_id": 2**63}, {"options": {"current_best_rub": 1}}):
            invalid = await client.call_tool("compare_watchlist_scan", bad, raise_on_error=False)
            assert invalid.is_error and invalid.structured_content is None
        assert not calls
        request = {"watch_id": watch.watch_id, "options": {"product_id": slug, "store_key": "10"}}
        first = (await client.call_tool("compare_watchlist_scan", request)).structured_content
        assert first["complete"]
        target = [event for event in first["events"] if event["event_type"] == "target_price_reached"]
        assert len(target) == 1 and target[0]["product_id"] == slug
        assert target[0]["current_price_rub"] == 119 and target[0]["store_key"] == "10"
        repeat = (await client.call_tool("compare_watchlist_scan", request)).structured_content
        assert repeat["complete"] and not repeat["events"]
    assert calls == [("POST", 10, True), ("POST", 10, True)] and not metro._BYPASS_CACHE.get()
    assert len(query_observations("metro", slug)[2]) == 2
    old = server.compare_watchlist(
        action="evaluate", watch_id=watch.watch_id, current_best_rub=119, current_source="metro"
    )
    assert old.alert.triggered and list_watches().watches == (watch,)


@pytest.mark.req("R-GROCERY-WATCH.coverage", "R-GROCERY-WATCH.storage")
async def test_event_budget_stops_reading_after_the_first_watch_that_does_not_fit(tmp_path):
    from compare_connector.watch_scan import run_watchlist_scan

    path = tmp_path / "page.db"
    labels = ["арабика", "робуста", "крема", "мокко", "бразилия", "кения", "куба", "лунго", "эспрессо", "капучино"]
    watches = [_save(path, query=f"Кофе {label}") for label in labels]
    calls = []

    async def search(query, **kwargs):
        calls.append(query)
        result = _response(query=query, title=f"{query} Бренд 500 г")
        row = result.offers[0]
        result.offers = [
            row.model_copy(update={"product_id": f"beans{i}", "url": f"{LINK}/{i}/" + "beans-" * 90}) for i in range(5)
        ]
        result.total_offers = result.source_outcomes[0].offers_returned = len(result.offers)
        return result

    cursor = None
    published = []
    for _ in watches:
        calls.clear()
        page = await run_watchlist_scan(
            search=search, db_path=path, clock=lambda: BASE, options={"brand": "Бренд", "after_watch_id": cursor}
        )
        assert page.checks and all(c.status == "checked" and c.matched == 5 for c in page.checks)
        assert len(json.dumps(page.model_dump(mode="json"), ensure_ascii=False)) <= 40_000
        assert len(calls) <= len(page.checks) + 1  # At most one read to learn that the next watch does not fit.
        published.extend(e.watch_id for e in page.events)
        if page.next_after_watch_id is None:
            assert page.complete and cursor is not None
            break
        assert page.next_after_watch_id == page.checks[-1].watch_id and not page.complete
        cursor = page.next_after_watch_id
    assert published == [watch.watch_id for watch in watches for _ in range(5)]


@pytest.mark.req("R-GROCERY-WATCH.coverage", "R-GROCERY-WATCH.storage")
async def test_batch_cursor_can_continue_without_hiding_unpublished_events(tmp_path):
    path = tmp_path / "w.db"
    items = [_save(path) for _ in range(12)]
    page = await _run(path, _response())
    assert not page.complete and page.next_after_watch_id == page.checks[-1].watch_id
    second = await _run(path, _response(), options={"after_watch_id": page.next_after_watch_id})
    assert second.complete and second.next_after_watch_id is None
    assert [e.watch_id for e in page.events + second.events] == [i.watch_id for i in items]
    assert all(len(json.dumps(batch.model_dump(mode="json"), ensure_ascii=False)) <= 40000 for batch in (page, second))


@pytest.mark.req("R-GROCERY-WATCH.identity", "R-GROCERY-WATCH.transitions")
async def test_adding_an_exact_filter_does_not_turn_a_previous_event_into_a_new_one(tmp_path):
    path = tmp_path / "w.db"
    _save(path)
    start = await _run(path, _response())
    assert [e.event_type for e in start.events] == ["target_price_reached"]
    later = BASE + timedelta(days=1)
    filtered = await _run(path, _response(now=later), options={"brand": "Бренд"}, now=later)
    assert filtered.complete and not filtered.events and filtered.checks[0].last_triggered_at == BASE


@pytest.mark.req("R-GROCERY-WATCH.identity", "R-GROCERY-WATCH.coverage")
@pytest.mark.parametrize("conflict", ["native_id", "variant", "brand", "origin", "unknown_freshness"])
async def test_absent_variant_id_is_not_permission_to_ignore_other_identity_evidence(tmp_path, conflict):
    path = tmp_path / "w.db"
    _save(path)
    first = _response(800, variant_id="")
    first.offers[0].identity.variant_attributes = {"type": "arabica"}
    assert (await _run(path, first)).complete
    later = BASE + timedelta(hours=1)
    next_reply = _response(680, now=later, variant_id="")
    ident = next_reply.offers[0].identity
    ident.variant_attributes = {"type": "arabica"}
    if conflict == "native_id":
        ident.native_product_id = "other"
    elif conflict == "variant":
        ident.variant_attributes["type"] = "robusta"
    elif conflict == "brand":
        ident.brand = "Другой бренд"
    elif conflict == "origin":
        ident.source = "lenta"
    else:
        next_reply.source_outcomes[0].warnings.append("info:cache_hit")
    change = await _run(path, next_reply, now=later)
    assert not change.complete and not change.events


@pytest.mark.req("R-GROCERY-WATCH.coverage", "R-GROCERY-WATCH.storage")
async def test_unknown_callback_failure_cools_down_and_corrupt_pause_does_not_expose_its_text(tmp_path):
    from compare_connector.watch_scan import run_watchlist_scan

    path = tmp_path / "w.db"
    _save(path)
    _save(path, query="Чай")
    calls = []

    async def failure(**request):
        calls.append(request["query"])
        raise RuntimeError("private-callback-text")

    answer = await run_watchlist_scan(search=failure, db_path=path, clock=lambda: BASE)
    assert not answer.complete and not answer.events and len(calls) == 1
    assert [c.status for c in answer.checks] == ["error", "skipped"]
    assert "private-callback-text" not in answer.model_dump_json()
    with closing(sqlite3.connect(path)) as db:
        db.execute("UPDATE price_watch_pause SET reason = ?", ("private-corrupt-text",))
        db.commit()
    again = await run_watchlist_scan(search=failure, db_path=path, clock=lambda: BASE)
    assert not again.complete and not again.events and len(calls) == 1
    assert "private-corrupt-text" not in again.model_dump_json()


@pytest.mark.req("R-GROCERY-WATCH.promotions", "R-GROCERY-WATCH.storage")
async def test_confirmed_regular_period_rearms_even_when_only_confirmed_promotions_are_wanted(tmp_path):
    from compare_connector.watch_models import NoPromotion, WatchPromotion

    path = tmp_path / "w.db"
    _save(path)
    opts = {"promotions_only": True, "history_only": True}
    for hour, price in enumerate((1000, 900, 1000, 800)):
        observed = BASE + timedelta(hours=hour)
        identity = {
            "source": "metro",
            "store_key": "10",
            "product_id": "beans",
            "variant_id": "a",
            "fresh": True,
            "observed_at": observed.isoformat(),
        }
        fact = (
            NoPromotion(**identity)
            if price == 1000
            else WatchPromotion(
                **identity,
                promotion_type="discount",
                eligibility="eligible",
                price_rub=price,
                old_price_rub=1000,
            )
        )
        result = await _run(
            path, _response(price, now=observed), now=observed, promotions=lambda *_, value=fact: value, options=opts
        )
        assert result.complete
        assert [e.event_type for e in result.events] == ([] if price == 1000 else ["promotion_started"])


@pytest.mark.req("R-GROCERY-WATCH.coverage", "R-CHALLENGE-ACTION")
async def test_human_confirmation_cannot_shorten_a_server_pause_or_authorize_a_later_challenge(tmp_path):
    from compare_connector.watch_scan import run_watchlist_scan

    path = tmp_path / "w.db"
    _save(path)
    attempts = []

    async def blocked(**request):
        attempts.append(request["sources"])
        result = _response()
        result.source_outcomes = [
            SourceOutcome(
                source="metro",
                status="blocked",
                error_code="challenge_required",
                requires_user_action=True,
                retry_after_s=600,
            )
        ]
        result.complete = False
        return result

    async def check(minute, confirmed=None):
        result = await run_watchlist_scan(
            search=blocked,
            db_path=path,
            clock=lambda: BASE + timedelta(minutes=minute),
            options={"confirmed_pauses": confirmed or {}},
        )
        assert not result.complete and not result.events
        return result.checks[0].paused_sources["metro"].confirmation

    pause = await check(0)
    assert pause and await check(1, {"metro": pause}) == pause and len(attempts) == 1
    assert await check(11) == pause and len(attempts) == 1
    fresh = await check(12, {"metro": pause})
    assert fresh and fresh != pause and len(attempts) == 2
    assert await check(30, {"metro": pause}) == fresh and len(attempts) == 2


@pytest.mark.req("R-GROCERY-WATCH.coverage", "R-GROCERY-WATCH.promotions")
async def test_a_failing_promotion_adapter_cannot_leak_text_or_abort_a_sibling_watch(tmp_path):
    from compare_connector.watch_scan import run_watchlist_scan

    path = tmp_path / "w.db"
    _save(path)
    other = _save(path, query="Чай")

    async def search(**request):
        label = request["query"]
        return _response(query=label, title=f"{label} 500 г", sale_terms=SaleTerms(weight_g=500))

    def promotions(row, outcome, opts):
        if row.title.startswith("Кофе"):
            raise RuntimeError("private-promotion-error")
        return None

    result = await run_watchlist_scan(search=search, promotions=promotions, db_path=path, clock=lambda: BASE)
    assert not result.complete and [e.watch_id for e in result.events] == [other.watch_id]
    assert "private-promotion-error" not in result.model_dump_json()


@pytest.mark.req("R-GROCERY-WATCH.coverage", "R-GROCERY-WATCH.identity")
@pytest.mark.parametrize("gap", ["missing_reply", "conflicting_currency", "conflicting_availability"])
async def test_missing_response_or_contradictory_native_evidence_never_publishes(tmp_path, gap):
    from compare_connector.identity import OfferEvidence

    path = tmp_path / "w.db"
    _save(path)
    reply = _response()
    if gap == "missing_reply":
        reply = None
    elif gap == "conflicting_currency":
        reply.offers[0].evidence = OfferEvidence(source="metro", currency="eur")
    else:
        reply.offers[0].evidence = OfferEvidence(source="metro", availability="out_of_stock")
    result = await _run(path, reply)
    assert not result.complete and not result.events and result.checks[0].status in {"inconclusive", "error"}
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT COUNT(*) FROM price_watch_scan").fetchone() == (0,)
