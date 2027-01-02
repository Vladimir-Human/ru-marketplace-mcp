"""A trusted WB DOM reader needs neither the Chrome profile nor its optional SDK."""

import asyncio
import json
import os
import subprocess
import sys
from contextlib import asynccontextmanager

import pytest


@pytest.mark.req("R-BROWSER-PROVIDER", "R-OFFLINE", "R-WB-DOM-NAVIGATION-RETRY")
def test_granted_wb_dom_reader_without_playwright():
    # conftest has already imported and guarded chrome_cdp in the pytest interpreter.
    subprocess.run([sys.executable, "-I", __file__], check=True, timeout=30)


async def _read_fixture():
    sys.modules["playwright"] = None
    os.environ.update(
        WB_TRANSPORT="dom",
        MARKETPLACE_BROWSER_PROVIDER_WILDBERRIES="fixture",
        MARKETPLACE_BROWSER_FALLBACK_WILDBERRIES="",
        MARKETPLACE_BROWSER_STRATEGY_WILDBERRIES="browser_only",
    )
    from mcp_core.errors import TransportDownError
    from mcp_core.transport import lifecycle
    from mcp_core.transport.browser_provider import PUBLIC_READ, Capability, ProviderStatus
    from mcp_core.transport.cdp_budget import budget_snapshot
    from mcp_core.transport.providers import browser_diagnostics, use_browser_provider
    from wb_connector import dom_transport as dom

    def forbidden():
        pytest.fail("A fixture reader must not acquire the managed Chrome profile")

    lifecycle.browser_operation = forbidden
    url = dom.card_url(12345678)
    lines = ["Артикул: 12345678", "1 234 ₽"]
    events = []

    class Reader:
        name = "fixture"

        def status(self, source):
            assert source == "wildberries"
            return ProviderStatus(self.name, PUBLIC_READ | {Capability.JAVASCRIPT})

        @asynccontextmanager
        async def open_page(self, request):
            assert request.url == url and request.allowed_hosts == frozenset(dom.ALLOWED_HOSTS)
            assert budget_snapshot()["in_flight"] == 1
            events.append("opened")
            self.url = request.url
            try:
                yield self
            finally:
                events.append("closed")

        async def evaluate(self, expression):
            assert budget_snapshot()["in_flight"] == 0
            if expression == dom.PROBE_JS:
                return json.dumps({"state": "ok", "sku": True, "rub": True, "store": True, "offers": True})
            assert expression == dom.CARD_EXTRACT_JS
            return json.dumps({"lines": lines})

    assert browser_diagnostics("wildberries")["provider"] is None
    with use_browser_provider(Reader()):
        data = await dom.render(url, dom.CARD_EXTRACT_JS, "card")
    assert data["lines"] == lines
    assert events == ["opened", "closed"]
    assert browser_diagnostics("wildberries")["provider"] is None

    await _check_unsupported_ui(Reader())

    # No SDK means unavailable, not permission to choose an unconfigured adapter.
    os.environ["MARKETPLACE_BROWSER_PROVIDER_WILDBERRIES"] = "chrome_cdp"
    assert browser_diagnostics("wildberries")["reason"] == "unavailable"
    with pytest.raises(TransportDownError, match="unavailable"):
        await dom.render(dom.card_url(23456789), dom.CARD_EXTRACT_JS, "card")


async def _check_unsupported_ui(page):
    from mcp_core.transport.chrome_cdp import capture_owned_viewport, reveal_owned_page

    with pytest.raises(TypeError, match="unsupported page implementation"):
        await capture_owned_viewport(page)
    assert await reveal_owned_page(page) is False


if __name__ == "__main__":
    asyncio.run(_read_fixture())
