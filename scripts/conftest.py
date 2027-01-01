"""Offline Playwright edges for live_check entry tests; never contact Chrome.

START_MODULE_CONTRACT
PURPOSE: Supply controllable driver/CDP lifecycle doubles without replacing preflight logic.
SCOPE: Driver lifecycle, browser access guard and observation doubles for live_check, audit and doctor tests.
DEPENDS: pytest; Playwright async API; stdlib os,tempfile,types; restore process environment/cache after each test.
LINKS: M-LIVE-CHECK, M-LIVE-AUDIT, R-OFFLINE, R-LIVE-PREFLIGHT, R-DOCTOR-EXIT-CODES.
START_MODULE_MAP
  OfflinePlaywright     lifecycle events, injected edge failures and environment snapshots
  offline_playwright    replace only the Playwright factory at its public edge
  deny_cdp_lookup       fail a test before contacting the browser discovery endpoint
  no_window             explicit unavailable visibility for simulated recording sessions
END_MODULE_MAP
END_MODULE_CONTRACT
"""

from __future__ import annotations

import os
import tempfile
from types import SimpleNamespace
from typing import Any

import pytest

# START_BLOCK_PLAYWRIGHT_EDGES


class OfflinePlaywright:
    def __init__(self) -> None:
        self.events: list[str] = []
        self.start_errors: list[Exception] = []
        self.connect_errors: list[Exception] = []
        self.environments: list[dict[str, str]] = []
        self.endpoints: list[tuple[str, float]] = []

    async def start(self) -> Any:
        self.events.append("driver.start")
        self.environments.append(dict(os.environ))
        if self.start_errors:
            raise self.start_errors.pop(0)
        return SimpleNamespace(chromium=SimpleNamespace(connect_over_cdp=self.connect), stop=self.stop)

    async def stop(self) -> None:
        self.events.append("driver.stop")

    async def connect(self, endpoint: str, *, timeout: float) -> Any:
        self.events.append("cdp.connect")
        self.endpoints.append((endpoint, timeout))
        if self.connect_errors:
            raise self.connect_errors.pop(0)
        return SimpleNamespace(close=self.close)

    async def close(self) -> None:
        self.events.append("cdp.disconnect")


@pytest.fixture
def offline_playwright(monkeypatch: pytest.MonkeyPatch) -> OfflinePlaywright:
    for name in ("TEMP", "TMP", "TMPDIR", "PLAYWRIGHT_NODEJS_PATH"):
        if name in os.environ:
            monkeypatch.setenv(name, os.environ[name])
        else:
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(tempfile, "tempdir", tempfile.tempdir)
    edge = OfflinePlaywright()
    monkeypatch.setattr(
        "playwright.async_api.async_playwright", lambda: SimpleNamespace(start=edge.start, __aexit__=edge.stop)
    )
    return edge


# END_BLOCK_PLAYWRIGHT_EDGES


@pytest.fixture
def deny_cdp_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    """An offline audit must not attach to an actual browser, even if it happens to be running."""
    from mcp_core.transport import chrome_cdp

    def unexpected(*args: Any, **kwargs: Any) -> None:
        pytest.fail("offline audit attempted an unmocked CDP request")

    monkeypatch.setattr(chrome_cdp, "_cdp_http_json", unexpected)


@pytest.fixture
def no_window(audit: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Recording tests have a fake MCP session and no browser observation."""

    async def unobserved() -> None:
        return None

    monkeypatch.setattr(audit, "_window_hidden", unobserved)
