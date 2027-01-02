"""Provider dispatch must not introduce an unmetered route in an operator live run."""
# START_MODULE_CONTRACT
# PURPOSE: Prove ledger admission and cold-call estimates for default and alternative browser providers.
# SCOPE: Offline, disposable file ledger; replace only the clock and browser/host boundaries.
# DEPENDS: M-LIVE-BUDGET; M-LIVE-AUDIT; M-LIVE-MATRIX; M-PROVIDERS; M-BROWSER-BRIDGE; M-PLAYWRIGHT-PROVIDER; pytest.
# LINKS: R-LIVE-BUDGET; R-LIVE-PAUSE; R-BROWSER-PROVIDER; R-BROWSER-BRIDGE; R-LIVE-MATRIX.guard; R-LIVE-AUDIT.plans; R-MEGAMARKET-ONE-LOAD.tab.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# rig: Record would-be outbound reads and use deterministic gap accounting.
# test_*: Check caps, pause survival, safe logs, unknown adapters, and installation rollback.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
import importlib
import json
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp_core.errors import RateLimitedError
from mcp_core.sources import BY_NAME
from mcp_core.transport import chrome_cdp
from mcp_core.transport.browser_bridge import AgentBrowserBridge
from mcp_core.transport.browser_provider import Capability, ProviderStatus
from mcp_core.transport.cdp_budget import NavigationBudget
from mcp_core.transport.dsh_provider import DshBrowserProvider
from mcp_core.transport.playwright_provider import PlaywrightProvider, _ReadPage
from mcp_core.transport.providers import read_public_snapshot, use_browser_provider
from playwright.async_api import Page

sys.path.insert(0, str(Path(__file__).parent))
import live_audit
import live_budget

PROVIDER = "MARKETPLACE_BROWSER_PROVIDER"
FALLBACK = "MARKETPLACE_BROWSER_FALLBACK"
DNS = "https://www.dns-shop.ru/search/?q=private-fixture-query"
CARD = "https://5ka.ru/product/--4333821/"


class Clock:
    def __init__(self):
        self.now = 1000.0
        self.waits = []

    async def sleep(self, delay):
        self.waits.append(delay)
        self.now += delay


@pytest.fixture
def rig(monkeypatch, tmp_path):
    live_budget.uninstall()
    for key in tuple(os.environ):
        if key.startswith("MARKETPLACE_BROWSER_"):
            monkeypatch.delenv(key)
    monkeypatch.setattr(chrome_cdp, "SCRAPING_PROFILE", str(tmp_path / "not-a-browser"))
    monkeypatch.setattr(chrome_cdp, "_find_chrome", lambda: "fixture")
    budget = NavigationBudget()
    monkeypatch.setattr(chrome_cdp, "navigation_budget", lambda: budget)
    clock = Clock()
    ledger = live_budget.Ledger(tmp_path / "ledger.json")
    calls = []

    def install(*, total=40, per_source=8):
        meter = live_budget.Budget(total, per_source, 3.0, ledger, clock=lambda: clock.now, sleep_async=clock.sleep)
        return live_budget.install(meter)

    async def evaluate(self, expression, arg=None):
        calls.append("evaluate")

    class OfflinePage:
        async def evaluate(self, expression, arg=None):
            return await Page.evaluate(self, expression, arg)

    @asynccontextmanager
    async def local(self, request):
        calls.append("isolated")
        page = OfflinePage()
        page.url = request.url
        yield _ReadPage(page, request.allowed_hosts)

    @asynccontextmanager
    async def cdp(url, wait, **options):
        calls.append("chrome")
        yield SimpleNamespace(url=url)

    monkeypatch.setattr(Page, "evaluate", evaluate)
    monkeypatch.setattr(PlaywrightProvider, "open_page", local)
    monkeypatch.setattr(chrome_cdp, "_playwright_page", cdp)
    monkeypatch.setattr(chrome_cdp, "_raw_cdp_page", lambda *a, **kw: pytest.fail("unplanned raw CDP"))
    yield SimpleNamespace(clock=clock, calls=calls, ledger=ledger, install=install)
    live_budget.uninstall()
    assert budget.snapshot()["in_flight"] == 0


# START_BLOCK_DEFAULT_CDP_FETCHES
@pytest.mark.req("R-LIVE-BUDGET", "R-BROWSER-PROVIDER")
@pytest.mark.parametrize("raw", [False, True], ids=["page", "raw"])
@pytest.mark.parametrize("cap", [1, 2], ids=["refused", "booked"])
@pytest.mark.parametrize(
    "source, arg, origin",
    [
        ("av", {"url": "/search?q=private-query"}, "https://av.ru/"),
        ("dixy", {"url": "/product/private-query/"}, "https://dixy.ru/"),
        ("goldapple", ["/front/api/search/autocomplete?q=private-query", 4096, 500], "https://goldapple.ru/"),
        ("petrovich", ["https://api.petrovich.ru/catalog/v5/private-query", 4096, 500], "https://api.petrovich.ru/"),
    ],
)
def test_default_cdp_reserves_catalog_fetch_before_sending(rig, monkeypatch, capsys, source, arg, origin, cap, raw):
    """Exercise the actual connector scripts on both transports, replacing only the browser edges."""
    server = importlib.import_module(BY_NAME[source].module)
    script = server._JS_FETCH if isinstance(arg, dict) else server._INPAGE_FETCH_JS
    page_type = chrome_cdp._RawCdpPage if raw else Page
    hook = "_raw_cdp_page" if raw else "_playwright_page"

    async def evaluate(page, expression, argument):
        assert (page.url, expression, argument) == (server.HOME_URL, script, arg)
        rig.calls.append(("fetch", rig.clock.now))

    @asynccontextmanager
    async def visit(url):
        rig.calls.append(("load", rig.clock.now))
        yield SimpleNamespace(url=url)

    monkeypatch.setattr(page_type, "evaluate", evaluate)
    monkeypatch.setattr(chrome_cdp, hook, visit)
    meter = rig.install(per_source=cap)

    async def run():
        async with getattr(chrome_cdp, hook)(server.HOME_URL) as page:
            if cap == 1:
                with pytest.raises(live_budget.BudgetExhausted, match=f"{source}: 1/1"):
                    await page_type.evaluate(page, script, arg)
            else:
                await page_type.evaluate(page, script, arg)

    asyncio.run(run())
    assert rig.calls == [("load", 1000.0), ("fetch", 1003.0)][:cap]
    assert meter.refused == ([source] if cap == 1 else [])
    entries = rig.ledger.load()
    assert [entry["group"] for entry in entries] == [source] * cap
    if cap == 2:
        assert (entries[1]["kind"], entries[1]["url"]) == ("in-page fetch", origin)
    assert "private-query" not in capsys.readouterr().err + str(entries)


@pytest.mark.req("R-LIVE-BUDGET")
@pytest.mark.parametrize("url", ["//another.example/path", "/\\another.example/path", "", None])
def test_default_cdp_refuses_ambiguous_fetch_arguments(rig, url):
    rig.install()
    page = SimpleNamespace(url="https://dixy.ru/")
    with pytest.raises(live_budget.BudgetExhausted):
        asyncio.run(Page.evaluate(page, "await fetch(args.url)", {"url": url}))
    assert rig.calls == [] and rig.ledger.load() == []


@pytest.mark.req("R-LIVE-MATRIX.guard", "R-LIVE-AUDIT.plans")
@pytest.mark.parametrize("source", ["av", "dixy", "goldapple", "petrovich"])
def test_default_cdp_forecasts_include_navigation_and_fetch(source):
    cases = live_audit.load_cases()
    group = list(cases["fixed_queries"]).index(source) // live_audit.PHASE_B_WIDTH + 1
    ids = {source: ["101", "102", "103"]}
    plan = live_audit.plan_run(cases, ids, {}, "B", group)
    offers = [call for call in plan if call["source"] == source]
    assert [call["costs"][source] for call in offers] == [2, 1, 2, 1]
    for kind in ("listing", "card"):
        expected = live_audit.live_matrix._expected_cost
        assert expected([], source, kind) == 2
        for measured in (0, 1, 2, 4):
            row = {"source": source, kind: {"requests": measured, "error_code": None}}
            assert expected([row], source, kind) == max(2, measured)


@pytest.mark.req("R-LIVE-MATRIX.guard", "R-LIVE-AUDIT.plans")
def test_default_cdp_compare_observation_cannot_underprice_the_next_read():
    cases = live_audit.load_cases()
    call = {"source": "compare", "args": {"sources": ["av", "dixy", "petrovich", "goldapple"]}}
    row = {"requests": 5, "requests_by_source": {"dixy": 1, "petrovich": 4}}
    measured = {}
    live_audit._observe_costs(call, row, cases, measured)
    assert [measured[name, "listing"] for name in call["args"]["sources"]] == [2, 2, 4, 2]
    assert row["requests"] == 5


# END_BLOCK_DEFAULT_CDP_FETCHES


# START_BLOCK_REPEATED_NAVIGATION
@pytest.mark.req("R-LIVE-BUDGET", "R-MEGAMARKET-ONE-LOAD.tab")
@pytest.mark.parametrize("raw", [False, True], ids=["page", "raw"])
@pytest.mark.parametrize("cap", [1, 2], ids=["refused", "booked"])
def test_same_tab_catalog_move_is_another_request_but_opening_is_counted_once(rig, monkeypatch, raw, cap):
    from megamarket_connector import server

    home = "https://megamarket.ru/"
    catalog = home + "catalog/?q=private-query"
    page_type = chrome_cdp._RawCdpPage if raw else Page
    move = "goto_and_status" if raw else "goto"
    hook = "_raw_cdp_page" if raw else "_playwright_page"

    async def wait(*args):
        pass

    async def goto(self, url, **options):
        self.url = url
        rig.calls.append((url, options, rig.clock.now))
        return 200 if raw else SimpleNamespace(status=200, headers={})

    @asynccontextmanager
    async def visit(url):
        page = SimpleNamespace(wait_for_timeout=wait)
        setattr(page, move, getattr(page_type, move).__get__(page))
        await getattr(page, move)(url)
        yield page

    monkeypatch.setattr(server, "_polite_wait", wait)
    monkeypatch.setattr(server, "asyncio", SimpleNamespace(sleep=wait))
    monkeypatch.setattr(page_type, move, goto)
    monkeypatch.setattr(chrome_cdp, hook, visit)
    meter = rig.install(per_source=cap)

    async def run():
        async with getattr(chrome_cdp, hook)(home) as page:
            if cap == 1:
                with pytest.raises(live_budget.BudgetExhausted, match="megamarket: 1/1"):
                    await server._navigate_catalog(page, catalog)
            else:
                assert await server._navigate_catalog(page, catalog) == catalog

    asyncio.run(run())
    options = {} if raw else {"wait_until": "domcontentloaded", "timeout": 20000}
    assert rig.calls == [(home, {}, 1000.0), (catalog, options, 1003.0)][:cap]
    assert meter.refused == (["megamarket"] if cap == 1 else [])
    rows = rig.ledger.load()
    assert [row["group"] for row in rows] == ["megamarket"] * cap
    assert "private-query" not in str(rows)


# END_BLOCK_REPEATED_NAVIGATION


class Reader:
    def __init__(self, calls):
        self.calls = calls
        self.limited = False

    def status(self):
        return {"provider": "dsh", "status": "ready", "capabilities": [cap.value for cap in Capability]}

    async def read(self, request):
        self.calls.append("reader")
        if self.limited:
            return {"status": "rate_limited", "retry_after_s": 71}
        path = Path(__file__).resolve().parents[1] / "packages/pyaterochka-connector/tests/fixtures/card_milk.json"
        row = json.loads(path.read_text(encoding="utf-8"))
        projection = {k: row[k] for k in ("plu", "name", "prices", "is_available", "uom")}
        return {"status": "ok", "final_url": CARD, "snapshot": json.dumps({"product": projection})}


async def projected():
    return await read_public_snapshot(CARD, 0, allowed_hosts=BY_NAME["pyaterochka"].page_hosts, max_body_bytes=8192)


@pytest.mark.req("R-LIVE-BUDGET", "R-BROWSER-PROVIDER")
def test_isolated_load_and_explicit_cdp_fallback_share_one_total(rig, monkeypatch, capsys):
    monkeypatch.setenv(PROVIDER, "dsh")
    monkeypatch.setenv(PROVIDER + "_DNS", "playwright")
    monkeypatch.setenv(FALLBACK, "chrome_cdp")
    meter = rig.install(total=2)
    assert live_budget.install(meter) is meter

    async def run():
        async with chrome_cdp.open_page(DNS, 0, allowed_hosts=BY_NAME["dns"].page_hosts):
            pass
        async with chrome_cdp.open_page("https://www.citilink.ru/", 0, allowed_hosts=BY_NAME["citilink"].page_hosts):
            pass
        with pytest.raises(live_budget.BudgetExhausted, match="2/2 total"):
            async with chrome_cdp.open_page(DNS, 0, allowed_hosts=BY_NAME["dns"].page_hosts):
                pytest.fail("over-cap browser launch")

    asyncio.run(run())
    assert rig.calls == ["isolated", "chrome"] and meter.refused == ["dns"]
    assert [(r["group"], r["kind"]) for r in rig.ledger.load()] == [
        ("dns", "playwright-load"),
        ("citilink", "chrome-load"),
    ]
    err = capsys.readouterr().err
    assert "[req 2/2] citilink 1/8 chrome-load https://www.citilink.ru/" in err
    assert "[refused] dns playwright-load" in err and "private-fixture-query" not in err + str(rig.ledger.load())


@pytest.mark.req("R-LIVE-BUDGET", "R-BROWSER-PROVIDER")
@pytest.mark.parametrize("arg", [{"url": "/catalog/"}, ["/catalog/", 4096, 500], {"url": "https://dixy.ru/catalog/"}])
def test_same_origin_fetch_costs_one_more_request_not_two(rig, monkeypatch, arg):
    monkeypatch.setenv(PROVIDER, "playwright")
    meter = rig.install(per_source=2)

    async def run():
        async with chrome_cdp.open_page("https://dixy.ru/", 0, allowed_hosts=BY_NAME["dixy"].page_hosts) as page:
            await page.evaluate("document.title")
            await page.evaluate("await fetch(args.url)", arg)
            with pytest.raises(live_budget.BudgetExhausted, match="dixy: 2/2"):
                await page.evaluate("await fetch(args.url)", arg)

    asyncio.run(run())
    assert rig.calls == ["isolated", "evaluate", "evaluate"] and meter.refused == ["dixy"]
    assert [e["kind"] for e in rig.ledger.load()] == ["playwright-load", "in-page fetch"]
    assert rig.clock.waits == [3.0]


@pytest.mark.req("R-LIVE-BUDGET", "R-BROWSER-BRIDGE", "R-DSH-BROWSER")
@pytest.mark.parametrize("provider", [AgentBrowserBridge, DshBrowserProvider])
def test_controlled_read_charges_before_its_only_owner_call(rig, monkeypatch, provider, capsys):
    monkeypatch.setenv(PROVIDER, provider.name)
    monkeypatch.setenv(FALLBACK, "chrome_cdp")
    meter = rig.install(per_source=2)
    reader = Reader(rig.calls)
    with use_browser_provider(provider(reader, enabled=True, sources=("pyaterochka",))):
        for _ in range(2):
            assert json.loads(asyncio.run(projected()))["product"]["plu"] == 4333821
        with pytest.raises(live_budget.BudgetExhausted, match="pyaterochka: 2/2"):
            asyncio.run(projected())
    assert rig.clock.waits == [3.0] and rig.calls == ["reader", "reader"]
    assert meter.refused == ["pyaterochka"] and [r["kind"] for r in rig.ledger.load()] == ["browser-bridge"] * 2
    assert "4333821" not in capsys.readouterr().err + str(rig.ledger.load())


@pytest.mark.req("R-LIVE-PAUSE", "R-BROWSER-BRIDGE")
def test_bridge_rate_limit_stops_even_a_fresh_install(rig, monkeypatch):
    monkeypatch.setenv(PROVIDER, "dsh")
    reader = Reader(rig.calls)
    reader.limited = True
    rig.install()
    with use_browser_provider(DshBrowserProvider(reader, enabled=True, sources=("pyaterochka",))):
        with pytest.raises(RateLimitedError):
            asyncio.run(projected())
        live_budget.uninstall()
        reset = NavigationBudget()
        monkeypatch.setattr(chrome_cdp, "navigation_budget", lambda: reset)
        reader.limited = False
        fresh = rig.install()
        with pytest.raises(live_budget.PauseActive, match="retry_after_s 71"):
            asyncio.run(projected())
        assert len(rig.ledger.load()) == 1 and fresh.paused == ["pyaterochka"]
        rig.clock.now += 72
        asyncio.run(projected())
    assert rig.calls == ["reader", "reader"] and len(rig.ledger.load()) == 2


@pytest.mark.req("R-LIVE-BUDGET", "R-BROWSER-PROVIDER")
def test_uninstrumented_adapter_is_not_live_capable(rig, monkeypatch):
    class Unknown:
        name = "unmetered"

        def status(self, source):
            return ProviderStatus(self.name, frozenset(Capability))

        @asynccontextmanager
        async def open_page(self, request):
            rig.calls.append("unknown")
            yield SimpleNamespace(url=request.url)

    monkeypatch.setenv(PROVIDER, "unmetered")
    meter = rig.install()

    async def run():
        with use_browser_provider(Unknown()):
            async with chrome_cdp.open_page(DNS, 0, allowed_hosts=BY_NAME["dns"].page_hosts):
                pytest.fail("unsupported adapter must be refused before it gets the URL")

    with pytest.raises(live_budget.BudgetExhausted, match="unsupported"):
        asyncio.run(run())
    assert meter.refused == ["dns"] and not rig.calls and not rig.ledger.load()


@pytest.mark.req("R-LIVE-BUDGET")
@pytest.mark.parametrize(
    ("owner", "attribute"), [(PlaywrightProvider, "open_page"), (AgentBrowserBridge, "read_public_page")]
)
def test_missing_provider_hook_rolls_back_legacy_hooks(rig, monkeypatch, owner, attribute):
    legacy, evaluate = chrome_cdp._playwright_page, Page.evaluate
    monkeypatch.delattr(owner, attribute)
    with pytest.raises(AttributeError, match=attribute):
        rig.install()
    assert live_budget.installed_budget() is None
    assert legacy is chrome_cdp._playwright_page and evaluate is Page.evaluate


@pytest.mark.req("R-LIVE-BUDGET", "R-BROWSER-BRIDGE")
def test_disabled_consent_never_spends_the_readers_budget(rig):
    from mcp_core.errors import PermissionDeniedError

    rig.install()
    denied = DshBrowserProvider(Reader(rig.calls), enabled=False)
    with pytest.raises(PermissionDeniedError):
        asyncio.run(denied.read_public_page("pyaterochka", CARD, wait_ms=0, timeout_ms=1000, max_body_bytes=8192))
    assert not rig.ledger.load() and not rig.calls


@pytest.mark.req("R-LIVE-BUDGET", "R-BROWSER-BRIDGE")
def test_expired_grant_cannot_be_used_after_the_budget_gap(rig, monkeypatch):
    from mcp_core.errors import PermissionDeniedError

    monkeypatch.setenv(PROVIDER, "dsh")
    waiting, release = asyncio.Event(), asyncio.Event()

    async def delay(seconds):
        assert seconds == 3
        waiting.set()
        await release.wait()

    rig.clock.sleep = delay
    rig.install()
    reader = DshBrowserProvider(Reader(rig.calls), enabled=True, sources=("pyaterochka",))

    async def run():
        async with asyncio.timeout(3):
            with use_browser_provider(reader):
                await projected()
                queued = asyncio.create_task(projected())
                await waiting.wait()
            release.set()
            with pytest.raises(PermissionDeniedError):
                await queued

    asyncio.run(run())
    assert rig.calls == ["reader"]
