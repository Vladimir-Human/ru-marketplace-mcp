"""Only explicitly granted, bounded public projections cross the host boundary."""
# START_MODULE_CONTRACT
# PURPOSE: Exercise the public reader contract against registered source policy, fixtures and permits.
# SCOPE: A recording host replaces only the absent owner service; no browser, tools, sockets or credentials.
# DEPENDS: M-BROWSER-BRIDGE; M-PROVIDERS; M-CDP-BUDGET; FastMCP; pytest.
# LINKS: R-BROWSER-BRIDGE; R-BROWSER-BRIDGE.cooldown; R-PYATEROCHKA-CONNECTOR.walls;
#        R-CHALLENGE-ACTION; R-CREDENTIALS; R-TRANSPORT.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# Reader: Record requests and hold or refuse a read at the provider boundary.
# test_reader_rate_limit_pauses_search_and_card_until_expiry: Follow a host pause across both operations.
# test_*: Check permissions, typed refusals, isolation, bounds and cancellation.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from urllib.parse import quote

import pytest
from fastmcp.exceptions import ToolError
from mcp_core.errors import (
    ChallengeRequiredError,
    PermissionDeniedError,
    RateLimitedError,
    TransportDownError,
    UpstreamTimeoutError,
)
from mcp_core.sources import BY_NAME
from mcp_core.transport import chrome_cdp
from mcp_core.transport.cdp_budget import NavigationBudget

QUERY = "молоко 3.2%"
SEARCH = "https://5ka.ru/search/?text=" + quote(QUERY, safe="")
CARD = "https://5ka.ru/product/--4333821/"
HOSTS = BY_NAME["pyaterochka"].hosts
FIXTURES = Path(__file__).resolve().parents[2] / "pyaterochka-connector/tests/fixtures"
PROVIDER = "MARKETPLACE_BROWSER_PROVIDER_PYATEROCHKA"
CAPS = ["navigate", "wait_for_dom", "dom_snapshot", "isolated_context", "manual_handoff"]


def product(kind):
    capture = json.loads((FIXTURES / f"{kind}_milk.json").read_text(encoding="utf-8"))
    row = capture["products"][0] if kind == "search" else capture
    return {key: row[key] for key in ("plu", "name", "uom", "is_available", "prices", "package_quantity")}


class Reader:
    """Host-owned boundary only: recorded public projections from existing captures."""

    def __init__(self, reply=None):
        self.requests = []
        self.reply = reply
        self.started = asyncio.Event()
        self.finished = asyncio.Event()
        self.hold = False

    def status(self):
        return {"status": "ready", "capabilities": [*CAPS, "javascript", "persistent_session"], "active_session": True}

    async def read(self, request):
        self.requests.append(request)
        self.started.set()
        try:
            if self.hold:
                await asyncio.Event().wait()
            if isinstance(self.reply, BaseException):
                raise self.reply
            return self.reply
        finally:
            self.finished.set()


@pytest.fixture(autouse=True)
def budget(monkeypatch):
    for key in tuple(os.environ):
        if key.startswith("MARKETPLACE_BROWSER_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv(PROVIDER, "agent")
    monkeypatch.setenv("CHROME_NAV_TIMEOUT_MS", "4000")
    budget = NavigationBudget(max_concurrent=1)
    monkeypatch.setattr(chrome_cdp, "navigation_budget", lambda: budget)
    return budget


def grant(reader, *, enabled=True, sources=("pyaterochka",)):
    from mcp_core.transport.browser_bridge import AgentBrowserBridge
    from mcp_core.transport.providers import use_browser_provider

    return use_browser_provider(AgentBrowserBridge(reader, enabled=enabled, sources=sources))


async def snapshot(url=SEARCH, *, hosts=HOSTS, cap=8192, timeout=6.0):
    from mcp_core.transport.providers import read_public_snapshot

    return await read_public_snapshot(
        url, 0, allowed_hosts=hosts, max_body_bytes=cap, evaluate_timeout=timeout, wait_for_dom_parsed=True
    )


@pytest.mark.req("R-BROWSER-BRIDGE", "R-CREDENTIALS")
@pytest.mark.parametrize(("url", "operation", "value"), [(SEARCH, "search", QUERY), (CARD, "card", "4333821")])
async def test_only_catalog_fields_and_budgets_cross_the_boundary(url, operation, value, budget):
    from mcp_core.transport.providers import browser_diagnostics

    row = product(operation)
    payload = {"search_result": {"products": [row]}} if operation == "search" else {"product": row}
    reader = Reader({"status": "ok", "final_url": url, "snapshot": json.dumps(payload, ensure_ascii=False)})
    with grant(reader):
        status = browser_diagnostics("pyaterochka")
        assert status["provider"] == "agent" and status["active_session"] is True
        assert set(status["capabilities"]) == set(CAPS)
        assert not reader.requests
        assert json.loads(await snapshot(url)) == payload
    assert reader.requests == [
        {
            "version": 1,
            "source": "pyaterochka",
            "operation": operation,
            "value": value,
            "timeout_ms": 4000,
            "wait_ms": 0,
            "max_body_bytes": 8192,
        }
    ]
    assert row["plu"] == 4333821 and row["name"] == "Молоко Лебедяньмолоко 3.2% БЗМЖ"
    assert budget.snapshot()["in_flight"] == 0
    assert browser_diagnostics("pyaterochka")["provider"] is None


@pytest.mark.req("R-BROWSER-BRIDGE", "R-READ-ONLY")
@pytest.mark.parametrize(("enabled", "sources"), [(False, ("pyaterochka",)), (True, ()), (True, ("dixy",))])
async def test_no_implicit_grant_even_with_fallback(enabled, sources, monkeypatch):
    monkeypatch.setenv("MARKETPLACE_BROWSER_FALLBACK", "chrome_cdp")
    reader = Reader()
    with grant(reader, enabled=enabled, sources=sources), pytest.raises(PermissionDeniedError):
        await snapshot()
    assert not reader.requests


@pytest.mark.req("R-BROWSER-BRIDGE", "R-NAV-HOSTS", "R-INPUT-TRUST")
@pytest.mark.parametrize(
    "url",
    [
        "https://5ka.ru/profile/",
        "https://5ka.ru/basket/",
        "https://5d.5ka.ru/search/?text=milk",
        "https://5ka.ru/product/--0123/",
        "https://5ka.ru:444/search/?text=milk",
        "http://5ka.ru/search/?text=milk",
        "https://user@5ka.ru/search/?text=milk",
        SEARCH + "&access_token=not-public",
        SEARCH + "#private",
        "https://5ka.ru/search/?text=%00",
        "https://5ka.ru/search/?text=" + ("x" * 201),
    ],
)
async def test_rejects_non_catalog_reads_before_the_host(url):
    reader = Reader()
    with grant(reader), pytest.raises((chrome_cdp.NavigationPolicyError, PermissionDeniedError)):
        await snapshot(url)
    assert reader.requests == []


@pytest.mark.req("R-BROWSER-BRIDGE", "R-CHALLENGE-ACTION", "R-EARLY-BLOCK-HANDOFF")
async def test_challenge_stops_in_owner_control_without_a_second_call(monkeypatch):
    monkeypatch.setenv("MARKETPLACE_BROWSER_FALLBACK", "chrome_cdp")
    reader = Reader({"status": "challenge_required"})
    with grant(reader), pytest.raises(ChallengeRequiredError) as caught:
        await snapshot()
    data = caught.value.to_dict()
    assert data["requires_user_action"] is True and data["retryable_now"] is False
    assert data["retry_when"] == "after_user_confirmation" and data["provider"] == "pyaterochka"
    assert "unblock" not in data["user_action"] and "browser" in data["user_action"].lower()
    assert len(reader.requests) == 1


@pytest.mark.req("R-BROWSER-BRIDGE", "R-TRANSPORT")
async def test_rate_limit_records_the_real_budget_and_never_switches(monkeypatch, budget):
    monkeypatch.setenv("MARKETPLACE_BROWSER_FALLBACK", "chrome_cdp")
    reader = Reader({"status": "rate_limited", "retry_after_s": 71})
    with grant(reader), pytest.raises(RateLimitedError) as caught:
        await snapshot()
    assert caught.value.retry_after_s == 71 and len(reader.requests) == 1
    assert budget.snapshot()["in_flight"] == 0
    pause = budget.active_pause_for_hosts(HOSTS, source="pyaterochka")
    assert pause is not None and pause[0] == "5ka.ru" and 0 < pause[1] <= 71


@pytest.mark.req("R-BROWSER-BRIDGE.cooldown", "R-PYATEROCHKA-CONNECTOR.walls")
@pytest.mark.parametrize(
    ("advice", "seconds"),
    [
        ({}, 60.0),
        ({"retry_after_s": True}, 60.0),
        ({"retry_after_s": "71"}, 60.0),
        ({"retry_after_s": 0}, 60.0),
        ({"retry_after_s": float("nan")}, 60.0),
        ({"retry_after_s": 86401}, 60.0),
        ({"retry_after_s": 7.5}, 7.5),
        ({"retry_after_s": 71}, 71.0),
    ],
)
async def test_reader_rate_limit_pauses_search_and_card_until_expiry(advice, seconds, monkeypatch):
    now = 0.0
    budget = NavigationBudget(clock=lambda: now)
    monkeypatch.setattr(chrome_cdp, "navigation_budget", lambda: budget)
    reader = Reader({"status": "rate_limited", **advice})
    with grant(reader):
        with pytest.raises(RateLimitedError) as first:
            await snapshot(CARD)
        assert first.value.provider == "pyaterochka" and first.value.status_code == 429
        assert first.value.retry_after_s == seconds
        assert budget.active_pause_for_hosts(HOSTS, source="pyaterochka") == ("5ka.ru", seconds, 1)
        assert budget.snapshot()["in_flight"] == 0

        now = seconds / 2
        with pytest.raises(ToolError) as paused:
            await snapshot()
        error = json.loads(str(paused.value))
        assert error["error"] == "rate_limited" and error["retry_after_s"] == seconds / 2
        assert len(reader.requests) == 1

        now = seconds
        catalog = {"search_result": {"products": []}}
        reader.reply = {"status": "ok", "final_url": SEARCH, "snapshot": json.dumps(catalog)}
        assert json.loads(await snapshot()) == catalog
    assert [req["operation"] for req in reader.requests] == ["card", "search"]
    assert budget.active_pause_for_hosts(HOSTS, source="pyaterochka") is None
    assert budget.snapshot()["in_flight"] == 0


@pytest.mark.req("R-BROWSER-BRIDGE", "R-SECRET-REDACTION")
@pytest.mark.parametrize(
    "bad",
    [
        None,
        RuntimeError("Bearer private_fixture"),
        {"status": "ok", "final_url": SEARCH, "snapshot": "not JSON"},
        {"status": "ok", "final_url": SEARCH, "snapshot": "{}", "cookies": "private_fixture"},
        {
            "status": "ok",
            "final_url": SEARCH,
            "snapshot": json.dumps({"search_result": {"products": [{"token": "private_fixture"}]}}),
        },
        {
            "status": "ok",
            "final_url": SEARCH,
            "snapshot": json.dumps(
                {"search_result": {"products": [dict(product("search"), name="Cookie: private_fixture")]}}
            ),
        },
        {"status": "ok", "final_url": CARD, "snapshot": json.dumps({"product": product("card")})},
        {"status": "ok", "final_url": "https://outside.invalid/", "snapshot": "{}"},
        {"status": "ok", "final_url": SEARCH, "snapshot": "x" * 8193},
    ],
    ids=[
        "absent",
        "exception",
        "invalid_json",
        "cookies",
        "extra_key",
        "secret_text",
        "wrong_read",
        "foreign",
        "oversize",
    ],
)
async def test_no_unvalidated_response_or_secret_reaches_connector(bad, monkeypatch):
    monkeypatch.setenv("MARKETPLACE_BROWSER_FALLBACK", "chrome_cdp")
    reader = Reader(bad)
    with grant(reader), pytest.raises((TransportDownError, chrome_cdp.NavigationPolicyError)) as caught:
        await snapshot()
    assert "private_fixture" not in str(caught.value)
    assert len(reader.requests) == 1


@pytest.mark.req("R-BROWSER-BRIDGE", "R-TRANSPORT")
@pytest.mark.parametrize("cancel", [True, False])
async def test_cancel_and_timeout_release_the_host_and_its_permit(cancel, monkeypatch, budget):
    monkeypatch.setenv("MARKETPLACE_BROWSER_FALLBACK", "chrome_cdp")
    reader = Reader()
    reader.hold = True
    with grant(reader):
        async with asyncio.timeout(3):
            task = asyncio.create_task(snapshot(timeout=2 if cancel else 0.02))
            await reader.started.wait()
            if cancel:
                assert budget.snapshot()["in_flight"] == 1
                task.cancel()
            with pytest.raises(asyncio.CancelledError if cancel else UpstreamTimeoutError):
                await task
    assert reader.finished.is_set() and len(reader.requests) == 1
    assert reader.requests[0]["timeout_ms"] == (2000 if cancel else 20)
    assert budget.snapshot()["in_flight"] == 0


@pytest.mark.req("R-BROWSER-BRIDGE", "R-TRANSPORT")
async def test_a_queued_host_read_cannot_outlive_its_grant(monkeypatch, budget):
    held = await budget.acquire("5ka.ru")
    arrived = asyncio.Event()
    take = chrome_cdp._acquire_navigation_permit

    async def take_and_notify(host):
        arrived.set()
        return await take(host)

    monkeypatch.setattr(chrome_cdp, "_acquire_navigation_permit", take_and_notify)
    reader = Reader()
    async with asyncio.timeout(3):
        try:
            with grant(reader):
                pending = asyncio.create_task(snapshot())
                await arrived.wait()
        finally:
            held.release()
        with pytest.raises(PermissionDeniedError):
            await pending
    assert not reader.requests and budget.snapshot()["in_flight"] == 0


@pytest.mark.req("R-BROWSER-BRIDGE", "R-EARLY-BLOCK-HANDOFF")
async def test_challenge_flag_beats_a_success_label():
    reader = Reader({"status": "ok", "final_url": SEARCH, "snapshot": json.dumps({"servicepipe_wall": True})})
    with grant(reader), pytest.raises(ChallengeRequiredError):
        await snapshot()
    assert len(reader.requests) == 1
