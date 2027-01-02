"""Provider selection for an existing Ozon card must precede even a read-only attach."""

import os
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastmcp.exceptions import ToolError
from mcp_core.transport import chrome_cdp, providers
from mcp_core.transport.browser_provider import ProviderStatus
from ozon_connector import server

PROVIDER = "MARKETPLACE_BROWSER_PROVIDER_OZON"
FALLBACK = "MARKETPLACE_BROWSER_FALLBACK_OZON"


@pytest.fixture
def selected(monkeypatch):
    for key in tuple(os.environ):
        if key.startswith("MARKETPLACE_BROWSER_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("OZON_OPEN_CARD_SKU", "123")
    monkeypatch.setenv("OZON_API_MODE", "web")
    monkeypatch.setenv(PROVIDER, "playwright")
    monkeypatch.setattr(chrome_cdp, "CDP_IS_LOOPBACK", True)
    monkeypatch.setattr(chrome_cdp, "_find_chrome", lambda: "offline")

    def forbidden(*args, **kwargs):
        pytest.fail("unexpected navigation, startup or alternate transport")

    monkeypatch.setattr(chrome_cdp, "get_browser", forbidden)
    monkeypatch.setattr(chrome_cdp, "open_page", forbidden)
    monkeypatch.setattr(providers.PlaywrightProvider, "open_page", forbidden)
    monkeypatch.setattr(server, "_fetch_composer", forbidden)
    monkeypatch.setattr(server.official_api, "try_card", forbidden)

    @asynccontextmanager
    async def empty_browser():
        yield SimpleNamespace(contexts=[SimpleNamespace(pages=[])])

    attach = Mock(side_effect=empty_browser)
    monkeypatch.setattr(chrome_cdp, "_attach_browser", attach)
    return attach


@pytest.mark.req("R-BROWSER-PROVIDER", "R-OZON-SELLER.open-card")
@pytest.mark.parametrize("tool, arg", [(server.ozon_card, "123"), (server.ozon_seller, 42)])
async def test_isolated_provider_never_attaches_to_selected_card(selected, tool, arg):
    with pytest.raises(ToolError, match="transport_down"):
        await tool(arg)
    selected.assert_not_called()


@pytest.mark.req("R-BROWSER-PROVIDER", "R-OZON-SELLER.open-card")
async def test_explicit_native_fallback_is_selected_before_one_attach(selected, monkeypatch):
    monkeypatch.setenv(FALLBACK, "chrome_cdp")
    events = []

    def record(event, **fields):
        if event == "browser.provider.selected":
            events.append((fields["source"], fields["provider"], fields["fallback_reason"], selected.call_count))

    monkeypatch.setattr(providers, "log_event", record)
    with pytest.raises(ToolError, match="not_found"):
        await server.ozon_card("123")
    assert events == [("ozon", "chrome_cdp", "incompatible", 0)]
    selected.assert_called_once_with()


@pytest.mark.req("R-BROWSER-PROVIDER", "R-OZON-SELLER.open-card")
async def test_disabled_provider_forbids_even_explicit_fallback(selected, monkeypatch):
    monkeypatch.setenv(FALLBACK, "chrome_cdp")
    disabled = ProviderStatus("playwright", frozenset(), "disabled")
    monkeypatch.setattr(providers.PlaywrightProvider, "status", lambda self, source: disabled)
    with pytest.raises(ToolError, match="permission_denied"):
        await server.ozon_seller(42)
    selected.assert_not_called()
