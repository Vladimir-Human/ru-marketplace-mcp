"""Provider dispatch must not introduce an unmetered route in an operator live run."""
# START_MODULE_CONTRACT
# PURPOSE: Prove the existing ledger owns alternate navigation, projection and in-page request admission.
# SCOPE: Offline, disposable file ledger; replace only the clock and browser/host boundaries.
# DEPENDS: M-LIVE-BUDGET; M-PROVIDERS; M-BROWSER-BRIDGE; M-PLAYWRIGHT-PROVIDER; pytest.
# LINKS: R-LIVE-BUDGET; R-LIVE-PAUSE; R-BROWSER-PROVIDER; R-BROWSER-BRIDGE.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# rig: Record would-be outbound reads and use deterministic gap accounting.
# test_*: Check caps, pause survival, safe logs, unknown adapters, and installation rollback.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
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
