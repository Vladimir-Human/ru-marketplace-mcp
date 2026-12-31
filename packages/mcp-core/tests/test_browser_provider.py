"""Offline provider contracts; the cdp-marked case uses only a disposable loopback browser."""
# START_MODULE_CONTRACT
# PURPOSE: Verify source policy, capability negotiation, guarded native dispatch and isolation.
# SCOPE: Pure decisions, recorded I/O boundaries and one local, opt-in real Chromium scenario.
# DEPENDS: M-BROWSER-PROVIDER; M-PROVIDERS; M-PLAYWRIGHT-PROVIDER; M-CDP-SIM; pytest.
# LINKS: R-BROWSER-PROVIDER; R-NAV-HOSTS; R-CDP-REDIRECT-GUARD; R-OFFLINE.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# test_*: Exercise policy, single-dispatch, lifecycle and fail-closed behavior.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp_core.errors import TransportDownError
from mcp_core.sources import BY_NAME, SOURCES, source_route
from mcp_core.transport import chrome_cdp

URL = "https://www.dns-shop.ru/search/?q=display"
HOSTS = BY_NAME["dns"].page_hosts
PROVIDER = "MARKETPLACE_BROWSER_PROVIDER"
FALLBACK = "MARKETPLACE_BROWSER_FALLBACK"
STRATEGY = "MARKETPLACE_BROWSER_STRATEGY"


@pytest.fixture(autouse=True)
def no_user_browser(monkeypatch):
    """Prevent a bad switch from touching an operator browser, even during the simulator test."""
    for key in tuple(os.environ):
        if key.startswith("MARKETPLACE_BROWSER_") or key in {"CHROME_BINARY", "CHROME_NAV_TIMEOUT_MS"}:
            monkeypatch.delenv(key)

    def forbidden(*args, **kwargs):
        pytest.fail("unexpected CDP access")

    monkeypatch.setattr(chrome_cdp, "_playwright_page", forbidden)
    monkeypatch.setattr(chrome_cdp, "_raw_cdp_page", forbidden)
    monkeypatch.setattr(chrome_cdp, "_probe_cdp_port", forbidden)


@pytest.mark.req("R-BROWSER-PROVIDER", "R-CDP-CAPABILITY-TRUTH")
def test_registry_defaults_do_not_probe_or_change_http():
    from mcp_core.transport.providers import browser_diagnostics

    for spec in SOURCES:
        if spec.kind != "marketplace":
            continue
        status = browser_diagnostics(spec.name, env={})
        assert status["source"] == spec.name and status["strategy"] == "http_first"
        assert status["requires_login"] is spec.requires_login
        if source_route(spec.name, env={}) == "api":
            assert status["provider"] is None and status["required_capabilities"] == []
            assert status["route_order"] == ["http"]
        else:
            assert status["provider"] == "chrome_cdp" and status["available"] is None
            assert "navigate" in status["required_capabilities"]
            assert set(status["required_capabilities"]) <= set(status["capabilities"])
    assert browser_diagnostics("wildberries", env={"WB_DOM_FALLBACK": "0"})["provider"] is None


@pytest.mark.req("R-BROWSER-PROVIDER")
@pytest.mark.parametrize(
    ("strategy", "expected"),
    [
        ("http_first", ["http", "browser"]),
        ("browser_first", ["browser", "http"]),
        ("browser_only", ["browser"]),
        ("auto", ["http", "browser"]),
    ],
)
def test_route_priority_is_a_plan_not_a_refusal_retry(strategy, expected):
    from mcp_core.transport.providers import browser_diagnostics

    env = {STRATEGY: "browser_only", STRATEGY + "_OZON": strategy}
    assert browser_diagnostics("ozon", env=env, cdp_available=True)["route_order"] == expected
    assert browser_diagnostics("dns", env=env, cdp_available=True)["route_order"] == ["browser"]
    assert browser_diagnostics("magnit", env=env)["provider"] is None
    dry = browser_diagnostics("ozon", env=env, cdp_available=False)
    assert dry["route_order"] == ([] if strategy == "browser_only" else ["http"])


@pytest.mark.req("R-BROWSER-PROVIDER", "R-CREDENTIALS")
def test_global_provider_override_and_capability_fallback(monkeypatch):
    from mcp_core.transport.providers import browser_diagnostics

    monkeypatch.setattr(chrome_cdp, "_find_chrome", lambda: "fixture-browser")
    env = {PROVIDER: "playwright", PROVIDER + "_DIXY": "chrome_cdp", FALLBACK: "chrome_cdp"}
    dns = browser_diagnostics("dns", env=env)
    assert dns["provider"] == "playwright" and "isolated_context" in dns["capabilities"]
    assert "persistent_session" not in dns["capabilities"]
    assert browser_diagnostics("dixy", env=env)["provider"] == "chrome_cdp"
    for source, capability in [
        ("taobao", "persistent_session"),
        ("aliexpress", "owned_popup"),
        ("perekrestok", "query_post"),
        ("lamoda", "manual_handoff"),
    ]:
        row = browser_diagnostics(source, env=env)
        assert row["provider"] == "chrome_cdp" and row["fallback_reason"] == "incompatible"
        assert capability in row["missing_capabilities"]
    env[FALLBACK + "_TAOBAO"] = ""
    assert browser_diagnostics("taobao", env=env)["provider"] is None
    monkeypatch.setattr(chrome_cdp, "_find_chrome", lambda: None)
    assert browser_diagnostics("dns", env=env)["fallback_reason"] == "unavailable"


@pytest.mark.req("R-BROWSER-PROVIDER", "R-DIAGNOSTIC-REDACTION")
@pytest.mark.parametrize("key", [PROVIDER, FALLBACK, STRATEGY])
async def test_unknown_configuration_neither_loads_nor_leaks(key, monkeypatch):
    from mcp_core.transport import providers

    private = "https://user:placeholder@outside.invalid/service?token=fixture"
    monkeypatch.setenv(key, private)
    row = providers.browser_diagnostics("dns")
    assert row["provider"] is None and row["reason"] == "invalid_configuration"
    with pytest.raises(TransportDownError) as caught:
        async with providers.open_provider_page(URL, 0, allowed_hosts=HOSTS):
            pytest.fail("invalid configuration must not navigate")
    assert "placeholder" not in json.dumps(row) + str(caught.value)


@pytest.mark.req("R-BROWSER-PROVIDER", "R-NAV-HOSTS", "R-CDP-NAV-TIMEOUT")
async def test_entry_denies_before_browser_access(monkeypatch):
    from mcp_core.transport import providers

    for url, hosts in [
        (URL, ()),
        (URL, ("5ka.ru",)),
        ("file:///test", HOSTS),
        ("https://user@www.dns-shop.ru/", HOSTS),
    ]:
        with pytest.raises((chrome_cdp.NavigationPolicyError, ValueError)):
            async with providers.open_provider_page(url, 0, allowed_hosts=hosts):
                pytest.fail("invalid host")
    for bad in [0, -1, False, 5e-324, float("nan"), float("inf")]:
        with pytest.raises(ValueError):
            async with providers.open_provider_page(URL, 0, allowed_hosts=HOSTS, navigation_timeout_ms=bad):
                pytest.fail("invalid navigation timeout")
    monkeypatch.setenv(PROVIDER + "_DNS", "dsh")
    with pytest.raises(TransportDownError):
        async with providers.open_provider_page(URL, 0, allowed_hosts=HOSTS):
            pytest.fail("a missing DSH bridge does not authorize Chrome")


@pytest.mark.req("R-BROWSER-PROVIDER", "R-CDP-NAV-TIMEOUT")
async def test_cdp_keeps_only_the_existing_attach_timeout_fallback(monkeypatch):
    from mcp_core.transport.providers import open_provider_page

    events = []
    monkeypatch.setenv("CHROME_NAV_TIMEOUT_MS", "900")

    @asynccontextmanager
    async def attach(url, wait_ms, **options):
        events.append((url, wait_ms, options))
        raise chrome_cdp._CdpConnectTimeout("no handshake")
        yield

    @asynccontextmanager
    async def raw(url, wait_ms, **options):
        events.append((url, wait_ms, options))
        try:
            yield SimpleNamespace(url=url)
        finally:
            events.append("closed")

    monkeypatch.setattr(chrome_cdp, "_playwright_page", attach)
    monkeypatch.setattr(chrome_cdp, "_raw_cdp_page", raw)
    async with open_provider_page(
        URL, 12, allowed_hosts=HOSTS, navigation_timeout_ms=321, wait_for_dom_parsed=True
    ) as page:
        assert page.url == URL
    options = {"navigation_timeout_ms": 321, "allowed_hosts": frozenset(HOSTS), "wait_for_dom_parsed": True}
    assert events == [(URL, 12, options), (URL, 12, options), "closed"]


@pytest.mark.req("R-BROWSER-PROVIDER", "R-EARLY-BLOCK-HANDOFF")
@pytest.mark.parametrize("failure", [chrome_cdp.NavBlocked(429), chrome_cdp.NavBlocked(403), TimeoutError()])
async def test_unavailable_fallback_may_switch_but_never_after_a_read(monkeypatch, failure):
    from mcp_core.transport.providers import open_provider_page

    attempts = []

    @asynccontextmanager
    async def refused(*args, **kwargs):
        attempts.append("primary")
        raise failure
        yield

    monkeypatch.setenv(PROVIDER, "dsh")
    monkeypatch.setenv(FALLBACK, "chrome_cdp,chrome_cdp,playwright")
    monkeypatch.setattr(chrome_cdp, "_playwright_page", refused)
    with pytest.raises(type(failure)) as caught:
        async with open_provider_page(URL, 0, allowed_hosts=HOSTS):
            pytest.fail("a refused document cannot be yielded")
    assert caught.value is failure and attempts == ["primary"]


@pytest.mark.req("R-BROWSER-PROVIDER", "R-NAV-HOSTS")
async def test_trusted_adapter_scope_does_not_leak_or_widen_policy(monkeypatch):
    from mcp_core.transport.browser_provider import Capability, ProviderStatus
    from mcp_core.transport.providers import browser_diagnostics, open_provider_page, use_browser_provider

    events = []

    class Reader:
        name = "fixture"

        def status(self, source):
            return ProviderStatus(self.name, frozenset(Capability))

        @asynccontextmanager
        async def open_page(self, request):
            events.append(request.source)
            try:
                yield SimpleNamespace(url="https://other.invalid/")
            finally:
                events.append("closed")

    monkeypatch.setenv(PROVIDER, "fixture")
    with use_browser_provider(Reader()):
        assert browser_diagnostics("dns")["provider"] == "fixture"
        with pytest.raises(chrome_cdp.NavigationPolicyError):
            async with open_provider_page(URL, 0, allowed_hosts=HOSTS):
                pytest.fail("a custom adapter may not return a foreign page")
        with pytest.raises((chrome_cdp.NavigationPolicyError, TransportDownError)):
            async with open_provider_page("https://5d.5ka.ru/", 0, allowed_hosts=BY_NAME["pyaterochka"].hosts):
                pytest.fail("a fetch host is not a page host")
    assert events == ["dns", "closed"]
    assert browser_diagnostics("dns")["provider"] is None


@pytest.mark.cdp
@pytest.mark.req("R-BROWSER-PROVIDER", "R-CDP-REDIRECT-GUARD", "R-OFFLINE")
async def test_playwright_isolated_real_page_and_blocked_hop(tmp_path, monkeypatch):
    """Use a real local browser, not the operator profile. All names map to the fixture listener."""
    from mcp_core.transport.providers import open_provider_page
    from playwright.async_api import BrowserType

    monkeypatch.syspath_prepend(str(Path(__file__).parent))
    from sim.chrome import simulator_flags
    from sim.fixture_server import FixtureServer, Reply

    for name in ("TEMP", "TMP", "TMPDIR"):
        monkeypatch.setenv(name, str(tmp_path))
    monkeypatch.setenv(PROVIDER, "playwright")
    real_launch = BrowserType.launch
    launched = []
    with FixtureServer() as origin:
        flags = simulator_flags(origin.port)
        origin.route(
            "www.dns-shop.ru",
            "/search/",
            Reply("dns_search"),
            Reply(None, 302, headers=(("Location", "https://off-policy.invalid/blocked"),)),
            Reply(None, 429, stall_body=True),
        )

        async def launch(self, **options):
            if options.get("args") or not options.get("headless") or not options.get("chromium_sandbox"):
                raise AssertionError("not an isolated launch")
            browser = await real_launch(self, args=list(flags), **options)
            launched.append(browser)
            try:
                session = await browser.new_browser_cdp_session()
                args = (await session.send("Browser.getBrowserCommandLine"))["arguments"]
                await session.detach()
                profiles = [Path(a.split("=", 1)[1]) for a in args if a.startswith("--user-data-dir=")]
                if (
                    not set(flags) <= set(args)
                    or "--remote-debugging-pipe" not in args
                    or len(profiles) != 1
                    or not profiles[0].resolve().is_relative_to(tmp_path.resolve())
                ):
                    raise AssertionError("unverified browser identity")
                return browser
            except BaseException:
                await browser.close()
                raise

        monkeypatch.setattr(BrowserType, "launch", launch)
        async with asyncio.timeout(60):
            async with open_provider_page(URL, 0, allowed_hosts=HOSTS, wait_for_dom_parsed=True) as page:
                assert page.url == URL
                result = await page.evaluate("() => document.querySelector('.catalog-product').dataset.id")
                assert result == "b7a1667f9b19ed20"
            with pytest.raises(chrome_cdp.NavigationPolicyError):
                async with open_provider_page(URL, 0, allowed_hosts=HOSTS):
                    pytest.fail("off-policy redirect")
            with pytest.raises(chrome_cdp.NavBlocked) as caught:
                async with open_provider_page(URL, 0, allowed_hosts=HOSTS):
                    pytest.fail("429 response")
            assert caught.value.status == 429
        assert len(launched) == 3 and not any(b.is_connected() for b in launched)
        assert all(entry.peer == "127.0.0.1" and entry.host != "off-policy.invalid" for entry in origin.requests)
        assert [r.status for r in origin.requests if r.path == "/search/"] == [200, 302, 429]

        # Refusals with no body also have a status even when goto itself rejects.
        import threading

        arrived = threading.Event()
        origin.route(
            "www.dns-shop.ru",
            "/search/",
            Reply(None, 403),
            Reply(None, hang=True),
            Reply(None, hang=True, arrived=arrived),
        )
        async with asyncio.timeout(45):
            with pytest.raises(chrome_cdp.NavBlocked) as refused:
                async with open_provider_page(URL, 0, allowed_hosts=HOSTS):
                    pytest.fail("a 403 is not a readable page")
            assert refused.value.status == 403
            with pytest.raises(TimeoutError):
                async with open_provider_page(URL, 0, allowed_hosts=HOSTS, navigation_timeout_ms=2000):
                    pytest.fail("a stalled document cannot be returned")

            async def pending():
                async with open_provider_page(URL, 0, allowed_hosts=HOSTS):
                    pytest.fail("a cancelled operation cannot yield")

            task = asyncio.create_task(pending())
            try:
                assert await asyncio.to_thread(arrived.wait, 10)
            finally:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
        assert len(launched) == 6 and not any(b.is_connected() for b in launched)
        assert [r.status for r in origin.requests if r.path == "/search/"][-3:] == [403, None, None]


@pytest.mark.req("R-BROWSER-PROVIDER", "R-NAV-HOSTS")
async def test_cdp_adapter_cannot_be_used_to_skip_the_host_guard():
    from mcp_core.transport.browser_provider import BrowserRequest
    from mcp_core.transport.providers import ChromeCDPProvider

    with pytest.raises(chrome_cdp.NavigationPolicyError):
        request = BrowserRequest("dns", "https://wrong.invalid/", frozenset(HOSTS), 500, 0)
        async with ChromeCDPProvider().open_page(request):
            pytest.fail("calling the adapter directly must not bypass the host policy")


@pytest.mark.req("R-BROWSER-PROVIDER", "R-INPUT-TRUST")
def test_same_origin_get_does_not_cover_a_distinct_registered_api_host(monkeypatch):
    from mcp_core.transport.providers import browser_diagnostics

    monkeypatch.setattr(chrome_cdp, "_find_chrome", lambda: "fixture-browser")
    env = {PROVIDER: "playwright", FALLBACK: "chrome_cdp"}
    assert browser_diagnostics("dixy", env=env)["provider"] == "playwright"
    row = browser_diagnostics("petrovich", env=env)
    assert row["provider"] == "chrome_cdp" and "registered_api_fetch" in row["missing_capabilities"]


@pytest.mark.req("R-BROWSER-PROVIDER", "R-DIAGNOSTIC-REDACTION")
def test_untrusted_status_cannot_escape_or_grant_a_fallback():
    from mcp_core.transport.browser_provider import ProviderStatus
    from mcp_core.transport.providers import browser_diagnostics, use_browser_provider

    class Invalid:
        name = "fixture"

        def status(self, source):
            return ProviderStatus(self.name, frozenset(), "private_fixture", "not-a-boolean")

    with use_browser_provider(Invalid()):
        row = browser_diagnostics("dns", env={PROVIDER: "fixture", FALLBACK: "chrome_cdp"})
    assert row["provider"] is None and row["reason"] == "failed"
    assert "private_fixture" not in json.dumps(row)


@pytest.mark.req("R-BROWSER-PROVIDER", "R-NAV-HOSTS")
async def test_an_exact_subdomain_policy_cannot_drop_a_source_override(monkeypatch):
    from mcp_core.transport.browser_provider import source_for_policy
    from mcp_core.transport.providers import open_provider_page

    policy = {"www.dns-shop.ru"}
    assert source_for_policy(policy) == "dns"
    assert source_for_policy({"dns-shop.ru.other.invalid"}) is None
    monkeypatch.setenv(PROVIDER + "_DNS", "dsh")
    with pytest.raises(TransportDownError):
        async with open_provider_page(URL, 0, allowed_hosts=policy):
            pytest.fail("do not silently drop the per-source selector")


@pytest.mark.req("R-BROWSER-PROVIDER", "R-OZON-CHROME-COMPAT")
async def test_direct_provider_keeps_the_stricter_ozon_final_origin(monkeypatch):
    from mcp_core.transport.providers import open_provider_page

    @asynccontextmanager
    async def downgraded(*args, **kwargs):
        yield SimpleNamespace(url="http://www.ozon.ru/")

    monkeypatch.setattr(chrome_cdp, "_playwright_page", downgraded)
    with pytest.raises(chrome_cdp.NavigationPolicyError):
        async with open_provider_page(
            "https://www.ozon.ru/", 0, allowed_hosts=BY_NAME["ozon"].page_hosts, ozon_windows_compat=True
        ):
            pytest.fail("a host match alone must not authorize the compatibility origin")


@pytest.mark.req("R-BROWSER-PROVIDER", "R-CREDENTIALS")
async def test_isolated_adapter_itself_denies_unregistered_or_privileged_reads(monkeypatch):
    from mcp_core.transport.browser_provider import BrowserRequest
    from mcp_core.transport.playwright_provider import PlaywrightProvider

    adapter = PlaywrightProvider()
    monkeypatch.setattr(adapter, "_executable", lambda: pytest.fail("unexpected browser lookup"))
    for source, url, hosts in [
        ("dns", "https://other.invalid/", {"other.invalid"}),
        ("taobao", "https://www.taobao.com/", BY_NAME["taobao"].page_hosts),
    ]:
        with pytest.raises((TransportDownError, chrome_cdp.NavigationPolicyError)):
            request = BrowserRequest(source, url, frozenset(hosts), 500, 0)
            async with adapter.open_page(request):
                pytest.fail("an unregistered or login-required source is incompatible")
