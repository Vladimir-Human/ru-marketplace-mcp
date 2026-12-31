"""Offline Pyaterochka selection across page and public projection adapters."""
# START_MODULE_CONTRACT
# PURPOSE: Keep diagnostics and render preflight aligned without granting implicit fallback.
# SCOPE: Synthetic provider advertisements and a single in-memory search projection.
# DEPENDS: M-PROVIDERS; M-BROWSER-PROVIDER; M-DSH-PROVIDER; M-KIT; M-CHROME-CDP; M-CDP-BUDGET; M-SOURCES; pytest.
# LINKS: R-BROWSER-PROVIDER; R-DSH-BROWSER.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# Direct, Reader: Guard the page boundary and record projected reads.
# test_*: Check explicit fallback, direct requirements and refusal before access.
# END_MODULE_MAP

import asyncio

import pytest
from mcp_core.kit import render_json
from mcp_core.sources import BY_NAME
from mcp_core.transport import chrome_cdp
from mcp_core.transport.browser_provider import PUBLIC_READ, Capability, ProviderStatus
from mcp_core.transport.cdp_budget import NavigationBudget
from mcp_core.transport.dsh_provider import DshBrowserProvider
from mcp_core.transport.providers import browser_diagnostics, use_browser_provider

SOURCE = "pyaterochka"
PRIMARY = "MARKETPLACE_BROWSER_PROVIDER_PYATEROCHKA"
FALLBACK = "MARKETPLACE_BROWSER_FALLBACK_PYATEROCHKA"


class Direct:
    name = "direct"

    def __init__(self, capabilities=PUBLIC_READ):
        self.capabilities = capabilities

    def status(self, source):
        return ProviderStatus(self.name, self.capabilities)

    def open_page(self, request):
        pytest.fail("no direct browser access expected")


class Reader:
    def __init__(self):
        self.calls = []

    def status(self):
        return {
            "provider": "dsh",
            "status": "ready",
            "capabilities": ["navigate", "wait_for_dom", "dom_snapshot", "isolated_context", "manual_handoff"],
        }

    async def read(self, request):
        self.calls.append(request)
        return {
            "status": "ok",
            "final_url": "https://5ka.ru/search/?text=milk",
            "snapshot": '{"search_result":{"products":[]}}',
        }


@pytest.mark.req("R-BROWSER-PROVIDER", "R-DSH-BROWSER")
async def test_render_uses_explicit_projection_before_requesting_a_live_page(monkeypatch):
    async def paced():
        assert not reader.calls

    monkeypatch.setenv(PRIMARY, "direct")
    monkeypatch.setenv(FALLBACK, "dsh")
    monkeypatch.setenv("MARKETPLACE_BROWSER_STRATEGY_PYATEROCHKA", "auto")
    monkeypatch.setenv("CHROME_NAV_TIMEOUT_MS", "3500")
    budget = NavigationBudget(max_concurrent=1)
    monkeypatch.setattr(chrome_cdp, "navigation_budget", lambda: budget)
    reader = Reader()
    bridge = DshBrowserProvider(reader, enabled=True, sources=(SOURCE,))
    with use_browser_provider(Direct()), use_browser_provider(bridge):
        row = browser_diagnostics(SOURCE)
        assert not reader.calls
        result = await render_json(
            "https://5ka.ru/search/?text=milk",
            "fixture extractor",
            0,
            lock=asyncio.Lock(),
            wait=paced,
            allowed_hosts=BY_NAME[SOURCE].page_hosts,
            max_body_bytes=1024,
        )
    assert row["provider"] == "dsh" and row["fallback_reason"] == "incompatible"
    assert row["missing_capabilities"] == ["javascript"]
    assert row["required_capabilities"] == sorted(reader.status()["capabilities"])
    assert result == {"search_result": {"products": []}}
    (request,) = reader.calls
    assert request["operation"] == "search" and request["value"] == "milk"


@pytest.mark.req("R-BROWSER-PROVIDER")
@pytest.mark.parametrize("scriptable", [False, True])
def test_direct_requires_javascript_even_when_a_reader_is_bound_but_not_configured(scriptable):
    capabilities = PUBLIC_READ | {Capability.JAVASCRIPT} if scriptable else PUBLIC_READ
    reader = Reader()
    bridge = DshBrowserProvider(reader, enabled=True, sources=(SOURCE,))
    with use_browser_provider(Direct(capabilities)), use_browser_provider(bridge):
        row = browser_diagnostics(SOURCE, env={PRIMARY: "direct"})
    assert row["provider"] == ("direct" if scriptable else None)
    assert row["available"] is scriptable
    assert row["missing_capabilities"] == ([] if scriptable else ["javascript"])
    assert row["required_capabilities"] == ["dom_snapshot", "javascript", "navigate", "wait_for_dom"]
    assert not reader.calls


@pytest.mark.req("R-BROWSER-PROVIDER", "R-DSH-BROWSER")
def test_disabled_projection_stops_before_a_later_explicit_fallback():
    reader = Reader()
    env = {PRIMARY: "direct", FALLBACK: "dsh,chrome_cdp"}
    with use_browser_provider(Direct()), use_browser_provider(DshBrowserProvider(reader)):
        row = browser_diagnostics(SOURCE, env=env, cdp_available=True)
    assert row["provider"] is None and row["reason"] == "disabled"
    assert not reader.calls
