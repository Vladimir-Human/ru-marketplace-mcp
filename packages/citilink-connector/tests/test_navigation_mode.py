"""Citilink public tool navigation wiring and HTTP 429 error taxonomy only."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from citilink_connector import server
from mcp_core.errors import ToolError
from mcp_core.transport import chrome_cdp


@pytest.fixture
def tool_navigation(monkeypatch):
    state = SimpleNamespace(calls=[], status=None, waits=0)
    server._cache._data.clear()

    async def wait():
        state.waits += 1

    async def evaluate(expression):
        # Stop before parsing: this is a navigation shell test, not invented data.
        raise ToolError("extraction reached")

    @asynccontextmanager
    async def open_page(url, *, wait_ms, **options):
        state.calls.append((url, wait_ms, options))
        if state.status is not None:
            raise chrome_cdp.NavBlocked(state.status, url)
        yield SimpleNamespace(evaluate=evaluate)

    monkeypatch.setattr(server, "_polite_wait", wait)
    monkeypatch.setattr(chrome_cdp, "open_page", open_page)
    return state


@pytest.mark.req("R-CDP-NAV-TIMEOUT.dom-parsed")
@pytest.mark.parametrize("tool", ["search", "card"])
async def test_citilink_tools_opt_in_without_changing_settle_delay(tool_navigation, tool):
    with pytest.raises(ToolError, match="extraction reached"):
        if tool == "search":
            await server.citilink_search("laptop")
        else:
            await server.citilink_card("laptop-2169270")
    assert tool_navigation.waits == 1
    assert len(tool_navigation.calls) == 1
    url, wait_ms, options = tool_navigation.calls[0]
    assert url == (
        f"{server.SEARCH_URL}?text=laptop" if tool == "search" else f"{server.SITE_BASE}/product/laptop-2169270/"
    )
    assert wait_ms == 8000
    assert options.get("wait_for_dom_parsed") is True
    assert not server._cache._data


@pytest.mark.req("R-CDP-NAV-TIMEOUT.qrator-429")
@pytest.mark.parametrize("tool", ["search", "card"])
async def test_citilink_429_returns_rate_limited_with_retry_delay(tool_navigation, tool):
    tool_navigation.status = 429
    start = asyncio.get_running_loop().time()
    with pytest.raises(ToolError) as caught:
        async with asyncio.timeout(12):
            if tool == "search":
                await server.citilink_search("laptop")
            else:
                await server.citilink_card("laptop-2169270")
    assert asyncio.get_running_loop().time() - start < 12
    error = json.loads(str(caught.value))
    assert error["error"] == "rate_limited"
    assert error["retry_after_s"] == 600.0  # issue #342: 4.3 min did not clear a 429, 6.7 min did
    assert error["provider"] == "citilink"
    assert error["status_code"] == 429
    assert error["retryable"] is True
    # The 429, then one home page view that is refused too (R-CITILINK-429-WARMUP): no retry follows.
    assert [url for url, *_ in tool_navigation.calls][1:] == [f"{server.SITE_BASE}/"]
    assert not server._cache._data


@pytest.mark.req("R-CDP-NAV-TIMEOUT.dom-parsed")
@pytest.mark.req("R-CDP-NAV-TIMEOUT.qrator-429")
@pytest.mark.parametrize("tool", ["search", "card"])
@pytest.mark.parametrize("status", [200, 429])
async def test_public_citilink_never_waits_for_missing_domcontentloaded(monkeypatch, tool, status):
    """Real connector/kit/open_page; only browser I/O is replaced."""
    calls = []
    server._cache._data.clear()

    class Page:
        url = server.SITE_BASE

        async def goto(self, url, *, wait_until, timeout):
            calls.append(("goto", wait_until))
            self.url = url
            if wait_until == "domcontentloaded":
                raise chrome_cdp._PlaywrightTimeoutError("DOMContentLoaded never fired despite interactive DOM")
            return SimpleNamespace(status=status)

        async def wait_for_function(self, expression, *, timeout):
            calls.append(("parsed",))
            assert "interactive" in expression and "complete" in expression

        async def wait_for_timeout(self, ms):
            calls.append(("settled", ms))

        async def evaluate(self, expression):
            raise ToolError("extraction reached")

        async def close(self):
            calls.append(("closed",))

    @asynccontextmanager
    async def context():
        yield SimpleNamespace()

    async def new_tab(ctx):
        return Page()

    async def wait():
        pass

    monkeypatch.setattr(server, "_polite_wait", wait)
    monkeypatch.setattr(chrome_cdp, "STEALTH", False)
    monkeypatch.setattr(chrome_cdp, "get_context", context)
    monkeypatch.setattr(chrome_cdp, "_new_tab", new_tab)
    with pytest.raises(ToolError) as caught:
        async with asyncio.timeout(12):
            if tool == "search":
                await server.citilink_search("laptop")
            else:
                await server.citilink_card("laptop-2169270")
    if status == 200:
        assert str(caught.value) == "extraction reached"
        assert calls == [("goto", "commit"), ("parsed",), ("settled", 8000), ("closed",)]
    else:
        assert json.loads(str(caught.value))["error"] == "rate_limited"
        # The page and the home page view (R-CITILINK-429-WARMUP) are each refused at commit.
        assert calls == [("goto", "commit"), ("closed",)] * 2
    assert not server._cache._data


# ------------------------------------------------- R-CITILINK-429-WARMUP ----
# The home page view is a real render_json call; only the browser tab is scripted.
HOME_OK = {"title": "Ситилинк", "qrator_wall": False}
HOME_WALL = {"title": "Доступ ограничен", "qrator_wall": True}


@pytest.fixture
def scripted_navigation(monkeypatch):
    """Each navigation takes the next step: an int is a refused main document, a dict the page's
    payload, "reach" a page whose extraction stops the test (no invented product data)."""
    state = SimpleNamespace(script=[], urls=[])
    server._cache._data.clear()

    async def wait():
        pass

    @asynccontextmanager
    async def open_page(url, *, wait_ms, **options):
        state.urls.append((url, wait_ms))
        assert state.script, f"navigation beyond the script: {url}"
        step = state.script.pop(0)
        if isinstance(step, int):
            raise chrome_cdp.NavBlocked(step, url)

        async def evaluate(expression):
            if step == "reach":
                raise ToolError("extraction reached")
            return json.dumps(step)

        yield SimpleNamespace(evaluate=evaluate)

    monkeypatch.setattr(server, "_polite_wait", wait)
    monkeypatch.setattr(chrome_cdp, "open_page", open_page)
    return state


async def _call(tool):
    if tool == "search":
        return await server.citilink_search("laptop")
    return await server.citilink_card("laptop-2169270")


def _target(tool):
    return f"{server.SEARCH_URL}?text=laptop" if tool == "search" else f"{server.SITE_BASE}/product/laptop-2169270/"


@pytest.mark.req("R-CITILINK-429-WARMUP.once")
@pytest.mark.parametrize("tool", ["search", "card"])
async def test_citilink_429_views_the_home_page_once_then_retries(scripted_navigation, tool):
    scripted_navigation.script = [429, HOME_OK, "reach"]
    with pytest.raises(ToolError, match="extraction reached"):
        await _call(tool)
    home = (f"{server.SITE_BASE}/", 5000)
    assert scripted_navigation.urls == [(_target(tool), 8000), home, (_target(tool), 8000)]


@pytest.mark.req("R-CITILINK-429-WARMUP.once")
@pytest.mark.parametrize("tool", ["search", "card"])
@pytest.mark.parametrize("script", [[429, 429], [429, HOME_OK, 429]], ids=["home-429", "retry-429"])
async def test_citilink_429_that_outlasts_the_warm_up_is_rate_limited(scripted_navigation, tool, script):
    scripted_navigation.script = list(script)
    with pytest.raises(ToolError) as caught:
        await _call(tool)
    error = json.loads(str(caught.value))
    assert (error["error"], error["status_code"], error["retry_after_s"]) == ("rate_limited", 429, 600.0)
    assert len(scripted_navigation.urls) == len(script)
    assert not server._cache._data


@pytest.mark.req("R-CITILINK-429-WARMUP.other-outcomes")
@pytest.mark.parametrize("tool", ["search", "card"])
async def test_citilink_qrator_wall_on_the_home_page_asks_for_the_check(scripted_navigation, tool):
    scripted_navigation.script = [429, HOME_WALL]
    with pytest.raises(ToolError) as caught:
        await _call(tool)
    error = json.loads(str(caught.value))
    assert (error["error"], error["provider"]) == ("challenge_required", "citilink")
    assert len(scripted_navigation.urls) == 2
    assert not server._cache._data


@pytest.mark.req("R-CITILINK-429-WARMUP.other-outcomes")
@pytest.mark.parametrize("tool", ["search", "card"])
@pytest.mark.parametrize(
    "script", [["reach"], [403], [429, 403], [429, HOME_OK, 403]], ids=["loads", "first-403", "home-403", "retry-403"]
)
async def test_citilink_only_a_429_starts_the_warm_up(scripted_navigation, tool, script):
    scripted_navigation.script = list(script)
    with pytest.raises(ToolError) as caught:
        await _call(tool)
    if script == ["reach"]:
        assert str(caught.value) == "extraction reached"
    else:
        error = json.loads(str(caught.value))
        assert error["error"] == "transport_down" and "HTTP 403" in error["message"]
    assert len(scripted_navigation.urls) == len(script)
