"""Independent, positive store evidence in a watch that also names unscoped grocers.

START_MODULE_CONTRACT
PURPOSE: A source that cannot report a branch is a coverage gap, not a veto on an independently known branch.
SCOPE: Native milk captures and typed domain observations. Only disposable SQLite files, never a live store.
DEPENDS: compare_connector.watch_scan, models_output, server; mcp_core.cache, grocery_location, watchlist.
LINKS: M-WATCH-SCAN; R-GROCERY-WATCH.coverage; R-GROCERY-WATCH.identity; R-GROCERY-WATCH.storage.
END_MODULE_CONTRACT
START_MODULE_MAP
  test_milk_*: Default and explicit source lists through public comparison.
  test_partial_*: No cross-listing history, disappearance, duplicate receipts or unsafe retries.
END_MODULE_MAP
"""

import asyncio
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest
from compare_connector import server
from compare_connector.models_output import CompareResponse, MarketOffer, OfferFreshness, SourceOutcome
from compare_connector.watch_scan import compare_watchlist_scan, run_watchlist_scan
from mcp_core.cache import TTLCache
from mcp_core.grocery_location import GROCERY_CAPABILITIES, LocationEvidence
from mcp_core.watchlist import add_watch, list_watches

from .test_image_url import _fixture

AT = datetime(2026, 12, 30, 12, tzinfo=UTC)
STORES = ["metro", "vkusvill"]


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "local.sqlite"
    monkeypatch.setenv("MARKETPLACE_PRICE_HISTORY_DB", str(path))
    monkeypatch.setenv("MARKETPLACE_SOURCES", "compare,metro,vkusvill")
    monkeypatch.setenv("MCP_PRICE_HISTORY", "0")
    monkeypatch.setenv("COMPARE_AUTO_CBR_FX", "0")
    for name in ("COMPARE_GROCERY_LOCATION", "MCP_PRICE_HISTORY_DB", "COMPARE_EUR_RUB_RATE"):
        monkeypatch.delenv(name, raising=False)
    return path


@pytest.mark.req("R-GROCERY-WATCH.coverage", "R-GROCERY-WATCH.identity", "R-GROCERY-WATCH.storage", "R-FIXTURES")
@pytest.mark.parametrize("sources", [None, STORES])
async def test_milk_with_no_branch_at_another_shop_reports_one_confirmed_target(db, monkeypatch, sources):
    from metro_connector import server as metro
    from vkusvill_connector import server as vkusvill

    calls = []

    async def milk(method, url, *, json_body):
        calls.append(("metro", json_body["variables"]["storeId"]))
        return 200, _fixture("metro", "search_milk_live.json").read_text(encoding="utf-8")

    async def unscoped(url, **kwargs):
        calls.append(("vkusvill", None))
        return _fixture("vkusvill", "search_milk.html").read_text(encoding="utf-8")

    monkeypatch.setattr(server, "SOURCES", {"metro": metro, "vkusvill": vkusvill})
    monkeypatch.setattr(metro, "_request_raw", milk)
    monkeypatch.setattr(metro, "_cache", TTLCache(ttl_s=600))
    monkeypatch.setattr(metro._settings, "store_id", 10)
    monkeypatch.setattr(vkusvill, "_fetch_html", unscoped)
    saved = server.compare_watchlist(action="add", query="молоко", target_price_rub=120, sources=sources)
    assert saved.ok and saved.watch
    first = await compare_watchlist_scan(watch_id=saved.watch.watch_id)
    assert not first.complete and "vkusvill" in first.checks[0].source_errors
    targets = [e for e in first.events if e.event_type == "target_price_reached"]
    assert [(e.source, e.store_key, e.current_price_rub) for e in targets] == [("metro", "10", 104)]
    assert all(e.product_id == "973ml-u-p-moloko-32-slavyanskie-kruzheva-bzmzh" for e in first.events)
    assert all(e.previous_price_rub is None and e.historical_min_rub is None for e in first.events)
    assert first.checks[0].matched == 1 and first.checks[0].warnings
    again = await compare_watchlist_scan()
    assert not again.complete and not again.events and again.checks[0].last_triggered_at == targets[0].observed_at
    assert calls.count(("metro", 10)) == 2 and calls.count(("vkusvill", None)) <= 2
    assert len(list_watches(db).watches) == 1
    with closing(sqlite3.connect(db)) as conn:
        states = conn.execute("SELECT state_json FROM price_watch_scan").fetchall()
        assert len(states) == 1 and targets[0].event_id in states[0][0]


def _offer(source, product, price, at, *, store="10", variant="whole"):
    return MarketOffer(
        source=source,
        store_key=store,
        product_id=product,
        variant_id=variant,
        title="Молоко 1 л",
        price_rub=price,
        in_stock=price is not None,
        freshness=OfferFreshness(data_origin="search_result", fetched_at=at, cache_hit=False),
    )


def _mixed(now, rows, *, other=80):
    scoped = LocationEvidence(
        capability="store_id",
        origin="connector",
        status="observed",
        price_scope="store",
        store_keys=["10"],
        selected_id="10",
    )
    unscoped = LocationEvidence(
        capability=GROCERY_CAPABILITIES["vkusvill"],
        origin="connector",
        status="unresolved",
        reason="location_unreported",
    )
    return CompareResponse(
        query="молоко",
        complete=True,
        sources_queried=STORES,
        sources_ok=STORES,
        source_outcomes=[
            SourceOutcome(
                source="metro", status="ok", observed_at=now.isoformat(), offers_returned=len(rows), location=scoped
            ),
            SourceOutcome(
                source="vkusvill", status="ok", observed_at=now.isoformat(), offers_returned=1, location=unscoped
            ),
        ],
        offers=[_offer("vkusvill", "cheaper", other, now, store=""), *rows],
        total_offers=1 + len(rows),
    )


async def _scan(db, result, now):
    async def supply(**kwargs):
        return result

    return await run_watchlist_scan(supply, db_path=db, clock=lambda: now)


@pytest.mark.req("R-GROCERY-WATCH.identity", "R-GROCERY-WATCH.coverage", "R-GROCERY-WATCH.transitions")
async def test_partial_search_never_infers_a_drop_or_disappearance_from_the_missing_branch(db):
    assert add_watch(db, query="молоко", target_price_rub=120, sources=STORES).ok
    first = await _scan(db, _mixed(AT, [_offer("metro", "chosen", 130, AT)]), AT)
    assert first.checks[0].matched == 1 and not first.events and not first.complete
    for hour, alternative in enumerate((None, "different"), start=1):
        now = AT + timedelta(hours=hour)
        rows = [_offer("metro", alternative, 65, now)] if alternative else []
        reply = await _scan(db, _mixed(now, rows, other=None), now)
        assert not reply.complete and not reply.events
    day = AT + timedelta(days=1)
    checked = await _scan(db, _mixed(day, [_offer("metro", "chosen", 110, day)], other=10), day)
    assert not checked.complete
    assert {e.event_type for e in checked.events} == {"target_price_reached", "historical_low", "price_drop"}
    assert all(
        e.previous_price_rub == 130 and e.current_price_rub == 110 and e.source == "metro" for e in checked.events
    )


@pytest.mark.req("R-GROCERY-WATCH.storage", "R-GROCERY-WATCH.coverage")
async def test_partial_search_preserves_the_lease_and_receipts_between_invocations(db):
    assert add_watch(db, query="молоко", target_price_rub=120).ok
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def supply(**kwargs):
        calls.append(tuple(kwargs["sources"]))
        entered.set()
        await asyncio.wait_for(release.wait(), timeout=5)
        return _mixed(AT, [_offer("metro", "milk", 115, AT)])

    async def scan():
        return await run_watchlist_scan(search=supply, db_path=db, clock=lambda: AT)

    pending = asyncio.create_task(scan())
    await asyncio.wait_for(entered.wait(), timeout=5)
    try:
        overlap = await scan()
        assert not overlap.events and not overlap.complete and len(calls) == 1
    finally:
        release.set()
        first = await pending
    assert not first.complete and [e.event_type for e in first.events] == ["target_price_reached"]
    after = await scan()
    assert not after.complete and not after.events and after.checks[0].last_triggered_at == AT


@pytest.mark.req("R-GROCERY-WATCH.coverage", "R-GROCERY-WATCH.identity", "R-OFFER-FRESHNESS.observation")
@pytest.mark.parametrize(
    "issue", ["unknown_variant", "repeated_sku", "stale", "missing_source", "truncated", "challenge", "wrong_branch"]
)
async def test_partial_store_exclusion_keeps_all_other_guards(db, issue):
    assert add_watch(db, query="молоко", target_price_rub=120, sources=STORES).ok
    row = _offer("metro", "milk", 105, AT)
    candidate = _mixed(AT, [row])
    if issue in {"unknown_variant", "repeated_sku"}:
        conflict = row.model_copy(update={"variant_id": "skim" if issue == "unknown_variant" else row.variant_id})
        candidate.offers.append(conflict)
        candidate.total_offers += 1
        candidate.source_outcomes[0].offers_returned += 1
    elif issue == "stale":
        row.freshness.fetched_at = AT - timedelta(hours=1)
    elif issue == "missing_source":
        candidate.source_outcomes.pop()
    elif issue == "truncated":
        candidate.total_offers += 1
    elif issue == "challenge":
        candidate.source_outcomes[1].requires_user_action = True
    elif issue == "wrong_branch":
        row.store_key = "11"
    rejected = await _scan(db, candidate, AT)
    assert not rejected.complete and not rejected.events
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM price_watch_scan").fetchone() == (0,)
    # A separate control avoids lifting any human-only pause from the negative case.
    fresh = db.with_name("fresh.db")
    assert add_watch(fresh, query="молоко", target_price_rub=120, sources=STORES).ok
    allowed = await _scan(fresh, _mixed(AT, [_offer("metro", "milk", 105, AT)]), AT)
    assert [e.event_type for e in allowed.events] == ["target_price_reached"]
    assert allowed.events[0].previous_price_rub is None


@pytest.mark.req("R-GROCERY-WATCH.coverage", "R-GROCERY-WATCH.storage", "R-INTERFACE-GUARDS.output-size")
async def test_unrestricted_milk_watch_covers_the_registry_without_a_truncated_answer_or_duplicate_search(
    db, monkeypatch
):
    from compare_connector.decide import ResponseOptions, build_response
    from mcp_core.sources import CATEGORY_PRESETS

    monkeypatch.delenv("MARKETPLACE_SOURCES")
    assert add_watch(db, query="молоко", target_price_rub=120).ok
    points = {
        "metro": "10",
        "globus": "5011",
        "magnit": "992301",
        "auchan": "18",
        "lenta": "124",
        "yandex_eda": "shop_1",
    }
    searched = []
    omitted = []

    async def full(*, query, sources, per_source_limit, **options):
        batches = []
        for source in sources:
            searched.append(source)
            key = points.get(source, "")
            place = LocationEvidence(
                capability=GROCERY_CAPABILITIES[source],
                origin="connector",
                status="observed" if key else "unresolved",
                store_keys=[key] if key else [],
                price_scope="store" if key else "unknown",
            )
            rows = []
            for i in range(per_source_limit):
                pid = f"{key}/milk{i}" if source == "yandex_eda" else f"milk{i}"
                rows.append(_offer(source, pid, 110 + i, AT, store=key))
            outcome = SourceOutcome(
                source=source, status="ok", offers_returned=len(rows), location=place, observed_at=AT.isoformat()
            )
            batches.append((outcome, rows))
        answer = build_response(query, batches, ResponseOptions(active=sources, missing=[]))
        omitted.append(answer.total_offers - len(answer.offers))
        return answer

    result = await run_watchlist_scan(full, db_path=db, clock=lambda: AT)
    assert sorted(searched) == sorted(CATEGORY_PRESETS["grocery"])
    assert not any(omitted)
    assert not result.complete and result.checks[0].matched == len(points)
    assert {e.source: e.store_key for e in result.events} == points
    assert len(result.events) == len(points) and all(e.current_price_rub == 110 for e in result.events)
    assert set(result.checks[0].source_errors) == set(searched) - set(points)


@pytest.mark.req("R-GROCERY-WATCH.coverage", "R-OFFER-FRESHNESS.verification")
async def test_disjoint_pages_cannot_swap_sources_or_multiply_requested_card_checks():
    from compare_connector.watch_groups import grouped_comparison

    calls = []
    sources = ["metro", "lenta", "globus", "auchan"]

    async def crossed(names):
        calls.append(names)
        # The union is complete, but one group returned another group’s source.
        wrong = [{"metro": "auchan", "auchan": "metro"}.get(n, n) for n in names]
        return CompareResponse(
            query="молоко",
            complete=True,
            sources_queried=wrong,
            sources_ok=wrong,
            source_outcomes=[SourceOutcome(source=n, status="ok") for n in wrong],
        )

    gap = await grouped_comparison(sources, crossed, allow_groups=True)
    assert not gap.complete and len(calls) > 1
    calls.clear()
    await grouped_comparison(sources, crossed, allow_groups=False)
    assert calls == [sources]


@pytest.mark.req("R-GROCERY-WATCH.coverage", "R-CHALLENGE-ACTION")
async def test_group_error_keeps_an_independent_challenge_without_echoing_raw_text():
    from compare_connector.watch_groups import grouped_comparison

    sources = ["metro", "lenta", "globus", "auchan"]

    async def unavailable(names):
        if "metro" in names:
            raise RuntimeError("private-input")
        return CompareResponse(
            query="молоко",
            sources_queried=names,
            source_outcomes=[
                SourceOutcome(source=name, status="blocked", error_code="challenge_required", requires_user_action=True)
                for name in names
            ],
        )

    gap = await grouped_comparison(sources, unavailable, allow_groups=True)
    by_source = {o.source: o for o in gap.source_outcomes}
    assert not gap.complete and set(by_source) == set(sources)
    assert by_source["auchan"].requires_user_action and by_source["metro"].status == "error"
    assert "private-input" not in gap.model_dump_json()


@pytest.mark.req("R-GROCERY-WATCH.coverage", "R-OFFER-FRESHNESS.policy", "R-INTERFACE-GUARDS.output-size")
async def test_host_qualifies_one_whole_pool_before_size_cut_without_duplicating_sources(db, monkeypatch):
    points = {
        "metro": "10",
        "globus": "5011",
        "magnit": "992301",
        "auchan": "18",
        "lenta": "124",
        "yandex_eda": "shop_1",
    }
    names = [*points, "vkusvill"]
    monkeypatch.setenv("MARKETPLACE_SOURCES", ",".join(["compare", *names]))
    monkeypatch.setattr(server, "SOURCES", dict.fromkeys(names, object()))
    assert add_watch(db, query="молоко", target_price_rub=120).ok
    core = server._compare_prices_core
    requests, comparisons = [], []

    async def listing(name, query, limit):
        requests.append((name, limit))
        shop = points.get(name, "")
        location = LocationEvidence(
            capability=GROCERY_CAPABILITIES[name],
            origin="connector",
            status="observed" if shop else "unresolved",
            price_scope="store" if shop else "unknown",
            store_keys=[shop] if shop else [],
        )
        now = datetime.now(UTC)
        rows = []
        for i in range(limit):
            sku = f"{shop}/milk{i}" if name == "yandex_eda" else f"milk{i}"
            rows.append(_offer(name, sku, 114 - i, now, store=shop))
        return SourceOutcome(
            source=name, status="ok", observed_at=now.isoformat(), offers_returned=len(rows), location=location
        ), rows

    async def record_comparison(*args, **kwargs):
        comparisons.append((kwargs["fit_answer"], server.shopping.current().freshness.max_age_s))
        return await core(*args, **kwargs)

    monkeypatch.setattr(server, "_run_source", listing)
    monkeypatch.setattr(server, "_compare_prices_core", record_comparison)
    result = await compare_watchlist_scan(options={"freshness": {"max_age_s": 60, "require_fresh": True}})
    assert comparisons == [(False, 60)]
    assert sorted(requests) == sorted((name, 5) for name in names)
    assert not result.complete and set(result.checks[0].source_errors) == {"vkusvill"}
    assert {e.source: e.store_key for e in result.events} == points
    assert all(e.current_price_rub == 110 for e in result.events)
    assert server.shopping.current().freshness is None
