"""Fixture port for the optional DSH public reader, not a real DSH browser."""
# START_MODULE_CONTRACT
# PURPOSE: Ensure an explicit DSH binding, not just a provider name, is required for reads.
# SCOPE: Pure diagnostics and in-process ownership/cancellation boundary; no DSH profile access.
# DEPENDS: M-DSH-PROVIDER; M-PROVIDERS; pytest.
# LINKS: R-DSH-BROWSER; R-BROWSER-BRIDGE; R-CREDENTIALS.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# Port: Inert endpoint for the DSH companion contract.
# test_*: Absence, advertisement, explicit opt-in, status minimization and concurrent task scopes.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import pytest
from mcp_core.errors import PermissionDeniedError, TransportDownError
from mcp_core.sources import BY_NAME

ENV = {"MARKETPLACE_BROWSER_PROVIDER": "dsh", "MARKETPLACE_BROWSER_FALLBACK": "chrome_cdp"}
CAPS = ["navigate", "wait_for_dom", "dom_snapshot", "isolated_context", "manual_handoff"]
CARD = "https://5ka.ru/product/--4333821/"


class Port:
    """Same public methods as the project companion. It has no generic tool interface."""

    def __init__(self, status="ready", *, capabilities=CAPS):
        self.advertisement = {
            "provider": "dsh",
            "status": status,
            "capabilities": capabilities,
            "active_session": False,
            "private": "fixture-not-diagnostic",
        }
        self.calls = []

    def status(self):
        return dict(self.advertisement)

    async def read(self, request):
        self.calls.append(request)
        capture = Path(__file__).resolve().parents[2] / "pyaterochka-connector/tests/fixtures/card_milk.json"
        product = json.loads(capture.read_text(encoding="utf-8"))
        selected = {k: product[k] for k in ("plu", "name", "prices", "is_available", "uom")}
        return {"status": "ok", "final_url": CARD, "snapshot": json.dumps({"product": selected})}


@pytest.fixture(autouse=True)
def config(monkeypatch):
    for key in tuple(os.environ):
        if key.startswith("MARKETPLACE_BROWSER_"):
            monkeypatch.delenv(key)
    for key, value in ENV.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("CHROME_NAV_TIMEOUT_MS", "20000")


async def read_card():
    from mcp_core.transport.providers import read_public_snapshot

    return await read_public_snapshot(
        CARD,
        500,
        allowed_hosts=BY_NAME["pyaterochka"].page_hosts,
        max_body_bytes=8192,
        evaluate_timeout=8.0,
        wait_for_dom_parsed=True,
    )


@pytest.mark.req("R-DSH-BROWSER", "R-BROWSER-PROVIDER")
async def test_no_reader_is_not_an_available_browser(monkeypatch):
    from mcp_core.transport.providers import browser_diagnostics

    row = browser_diagnostics("pyaterochka", cdp_available=True)
    assert row["provider"] == "chrome_cdp" and row["fallback_reason"] == "unavailable"
    assert row["providers"]["dsh"]["available"] is False and await read_card() is None
    monkeypatch.delenv("MARKETPLACE_BROWSER_FALLBACK")
    with pytest.raises(TransportDownError):
        await read_card()


@pytest.mark.req("R-DSH-BROWSER", "R-CREDENTIALS")
async def test_port_and_explicit_source_consent_are_both_required():
    from mcp_core.transport.dsh_provider import DshBrowserProvider
    from mcp_core.transport.providers import use_browser_provider

    port = Port()
    with use_browser_provider(DshBrowserProvider(port)), pytest.raises(PermissionDeniedError):
        await read_card()
    assert port.calls == []


@pytest.mark.req("R-DSH-BROWSER", "R-DIAGNOSTIC-REDACTION")
@pytest.mark.parametrize("port", [Port("unavailable"), Port(capabilities=["navigate", "javascript"])])
async def test_incompatible_or_unavailable_reader_falls_back_before_any_read(port):
    from mcp_core.transport.dsh_provider import DshBrowserProvider
    from mcp_core.transport.providers import browser_diagnostics, use_browser_provider

    with use_browser_provider(DshBrowserProvider(port, enabled=True, sources=("pyaterochka",))):
        selected = browser_diagnostics("pyaterochka")
        assert selected["provider"] == "chrome_cdp"
        assert selected["fallback_reason"] == (
            "unavailable" if port.advertisement["status"] == "unavailable" else "incompatible"
        )
        assert "fixture-not-diagnostic" not in json.dumps(selected)
        assert await read_card() is None
    assert not port.calls


@pytest.mark.req("R-DSH-BROWSER", "R-BROWSER-BRIDGE")
async def test_reader_available_only_to_the_explicitly_bound_task():
    from mcp_core.transport.dsh_provider import DshBrowserProvider
    from mcp_core.transport.providers import browser_diagnostics, use_browser_provider

    port = Port()
    gate = asyncio.Event()

    async def sibling():
        await gate.wait()
        return await read_card()

    outside = asyncio.create_task(sibling())
    with use_browser_provider(DshBrowserProvider(port, enabled=True, sources=("pyaterochka",))):
        row = browser_diagnostics("pyaterochka")
        assert row["provider"] == "dsh" and row["active_session"] is False
        assert not port.calls and "fixture-not-diagnostic" not in json.dumps(row)
        gate.set()
        raw = await read_card()
        assert json.loads(raw)["product"]["prices"] == [{"value": "159.99", "placement_type": "regular_primary"}]
        assert await outside is None
    assert await read_card() is None
    assert port.calls == [
        {
            "version": 1,
            "source": "pyaterochka",
            "operation": "card",
            "value": "4333821",
            "timeout_ms": 8000,
            "wait_ms": 500,
            "max_body_bytes": 8192,
        }
    ]


@pytest.mark.req("R-DSH-BROWSER", "R-BROWSER-BRIDGE")
def test_an_advertisement_without_a_reader_method_is_not_a_browser():
    from types import SimpleNamespace

    from mcp_core.transport.dsh_provider import DshBrowserProvider
    from mcp_core.transport.providers import browser_diagnostics, use_browser_provider

    status_only = SimpleNamespace(status=Port().status)
    with use_browser_provider(DshBrowserProvider(status_only, enabled=True, sources=("pyaterochka",))):
        info = browser_diagnostics("pyaterochka")
    assert info["provider"] == "chrome_cdp" and info["fallback_reason"] == "unavailable"
