"""Offline cache isolation through the real projection dispatcher and catalog parsers."""

# START_MODULE_CONTRACT
# PURPOSE: Ensure one public reader never supplies a different grant or the native page cache.
# SCOPE: Synthetic approved product fields, empty lists, one test-only page seam and no real browser.
# DEPENDS: mcp_core browser providers and TTL cache, pyaterochka server, pytest.
# LINKS: R-PYATEROCHKA-CONNECTOR.cache; R-BROWSER-PROVIDER; R-DSH-BROWSER; R-BROWSER-BRIDGE.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# Reader: Return one controlled public projection and track actual reads.
# test_*: Check grant lifetime, empty responses, disabled TTL and native cache boundaries.
# END_MODULE_MAP

import asyncio
import json
from contextlib import ExitStack

import pytest
from fastmcp.exceptions import ToolError
from mcp_core.cache import TTLCache
from mcp_core.transport import chrome_cdp
from mcp_core.transport.cdp_budget import NavigationBudget
from mcp_core.transport.dsh_provider import DshBrowserProvider
from mcp_core.transport.providers import use_browser_provider
from pyaterochka_connector import server

PRIMARY = "MARKETPLACE_BROWSER_PROVIDER_PYATEROCHKA"


class Reader:
    def __init__(self, price):
        self.price = price
        self.calls = []
        self.state = "ready"

    def status(self):
        return {
            "provider": "dsh",
            "status": self.state,
            "capabilities": ["navigate", "wait_for_dom", "dom_snapshot", "isolated_context", "manual_handoff"],
        }

    async def read(self, request):
        self.calls.append(request["operation"])
        item = {"plu": 123456, "name": "Кофе", "is_available": True, "uom": "шт"}
        if request["operation"] == "search":
            item["prices"] = {"regular": self.price}
            data = {"search_result": {"products": [item] if self.price is not None else []}}
            url = "https://5ka.ru/search/?text=milk"
        else:
            item["prices"] = [{"placement_type": "regular_primary", "value": self.price}]
            data = {"product": item}
            url = "https://5ka.ru/product/--123456/"
        return {"status": "ok", "final_url": url, "snapshot": json.dumps(data)}

    def bind(self):
        return use_browser_provider(DshBrowserProvider(self, enabled=True, sources=("pyaterochka",)))


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    def no_browser(*args, **kwargs):
        pytest.fail("a public reader must not open a browser")

    monkeypatch.setenv(PRIMARY, "dsh")
    monkeypatch.delenv("MARKETPLACE_BROWSER_FALLBACK_PYATEROCHKA", raising=False)
    monkeypatch.setattr(chrome_cdp, "open_page", no_browser)
    budget = NavigationBudget(max_concurrent=1)
    monkeypatch.setattr(chrome_cdp, "navigation_budget", lambda: budget)
    monkeypatch.setattr(server, "_min_gap", 0.0)
    monkeypatch.setattr(server, "_cache", TTLCache(ttl_s=120))


async def _read(kind):
    if kind == "card":
        row = await server.pyaterochka_card("123456")
        return row.tier_used, row.price_rub
    result = await server.pyaterochka_search("milk")
    return result.tier_used, result.items[0].price_rub if result.count else None


@pytest.mark.parametrize("kind", ["search", "card"])
@pytest.mark.parametrize("ttl", [0, 120])
@pytest.mark.req("R-PYATEROCHKA-CONNECTOR.cache", "R-BROWSER-PROVIDER", "R-DSH-BROWSER")
async def test_readers_own_their_cache_and_report_the_real_tier(monkeypatch, kind, ttl):
    monkeypatch.setattr(server, "_cache", TTLCache(ttl_s=ttl))
    first = Reader(None if kind == "search" else 90)
    second = Reader(120)
    with first.bind():
        initial = await _read(kind)
        again = await _read(kind)
    with second.bind():
        other = await _read(kind)
        hit = await _read(kind)
    assert first.calls == second.calls == [kind] * (1 if ttl else 2)
    assert initial == ("snapshot", first.price) and other == ("snapshot", 120)
    assert again == ("cache" if ttl else "snapshot", first.price)
    assert hit == ("cache" if ttl else "snapshot", 120)


@pytest.mark.parametrize("kind", ["search", "card"])
@pytest.mark.req("R-PYATEROCHKA-CONNECTOR.cache", "R-BROWSER-PROVIDER", "R-DSH-BROWSER")
async def test_rebinding_same_adapter_does_not_reuse_prior_grant(kind):
    reader = Reader(91)
    adapter = DshBrowserProvider(reader, enabled=True, sources=("pyaterochka",))
    with use_browser_provider(adapter):
        assert (await _read(kind))[1] == 91
    reader.price = 101
    with use_browser_provider(adapter):
        assert (await _read(kind))[1] == 101
    assert reader.calls == [kind, kind]


@pytest.mark.parametrize("kind", ["search", "card"])
@pytest.mark.parametrize("revocation", ["scope_exit", "reader_disabled"])
@pytest.mark.req("R-BROWSER-BRIDGE", "R-DSH-BROWSER", "R-PYATEROCHKA-CONNECTOR.cache")
async def test_revocation_during_read_discards_only_the_late_success(monkeypatch, kind, revocation):
    reader = Reader(123)
    started = asyncio.Event()
    resume = asyncio.Event()
    read = reader.read

    async def held(request):
        result = await read(request)
        started.set()
        await resume.wait()
        return result

    monkeypatch.setattr(reader, "read", held)
    budget = chrome_cdp.navigation_budget()
    async with asyncio.timeout(3):
        with ExitStack() as scope:
            scope.enter_context(reader.bind())
            pending = asyncio.create_task(_read(kind))
            await started.wait()
            assert budget.snapshot()["in_flight"] == 1
            if revocation == "scope_exit":
                scope.close()
            else:
                reader.state = "disabled"
            # A concurrent refusal must not be cleared by this unusable reply.
            budget.record_cooldown("5ka.ru", 60)
            resume.set()
            with pytest.raises(ToolError) as exc:
                await pending
    assert json.loads(str(exc.value))["error"] == "permission_denied"
    assert reader.calls == [kind] and len(server._cache) == 0
    assert budget.snapshot()["in_flight"] == 0
    assert budget.active_pause_for_hosts(("5ka.ru",), source="pyaterochka") is not None


@pytest.mark.req("R-PYATEROCHKA-CONNECTOR.cache", "R-BROWSER-PROVIDER", "R-DSH-BROWSER")
async def test_inactive_reader_cannot_serve_an_old_cache_hit():
    reader = Reader(91)
    with reader.bind():
        assert (await _read("search"))[1] == 91
        reader.state = "disabled"
        with pytest.raises(ToolError) as exc:
            await _read("search")
    assert json.loads(str(exc.value))["error"] == "permission_denied"
    assert reader.calls == ["search"]


@pytest.mark.req("R-PYATEROCHKA-CONNECTOR.cache", "R-BROWSER-PROVIDER", "R-DSH-BROWSER")
async def test_native_page_and_reader_do_not_override_each_other(monkeypatch):
    from contextlib import asynccontextmanager

    pages = []

    class Page:
        async def evaluate(self, expression):
            return json.dumps({"search_result": {"products": []}})

    @asynccontextmanager
    async def page(url, **kwargs):
        pages.append(url)
        yield Page()

    monkeypatch.setattr(chrome_cdp, "open_page", page)
    monkeypatch.setenv(PRIMARY, "chrome_cdp")
    assert await _read("search") == ("cdp", None)
    reader = Reader(100)
    with reader.bind():
        monkeypatch.setenv(PRIMARY, "dsh")
        assert await _read("search") == ("snapshot", 100)
        monkeypatch.setenv(PRIMARY, "chrome_cdp")
        assert await _read("search") == ("cache", None)
    assert pages == ["https://5ka.ru/search/?text=milk"] and reader.calls == ["search"]


@pytest.mark.req("R-PYATEROCHKA-CONNECTOR.cache", "R-BROWSER-PROVIDER", "R-DSH-BROWSER")
async def test_wire_keeps_the_string_tier_and_proves_the_channel():
    from fastmcp import Client

    reader = Reader(123)
    with reader.bind():
        async with Client(server.mcp) as client:
            for tool, arguments in (
                ("pyaterochka_search", {"query": "milk"}),
                ("pyaterochka_card", {"product_id_or_url": "123456"}),
            ):
                for expected in ("snapshot", "cache"):
                    reply = await client.call_tool_mcp(tool, arguments)
                    assert not reply.is_error
                    row = json.loads(reply.content[0].text)
                    assert row["tier_used"] == expected
                    assert reply.structured_content in (row, {"result": row})
    assert reader.calls == ["search", "card"]
