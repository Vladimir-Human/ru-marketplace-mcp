"""Integration checks against the real navigation, render and local-doctor entry points."""
# START_MODULE_CONTRACT
# PURPOSE: Exercise source selection through connector entry points, not adapter helpers in isolation.
# SCOPE: Offline; a disposable lease directory, a captured catalog record and recording I/O ports.
# DEPENDS: M-PROVIDERS; M-CHROME-CDP; M-KIT; M-DOCTOR; M-TRACING; M-BROWSER-LIFECYCLE; pytest.
# LINKS: R-BROWSER-PROVIDER; R-BROWSER-BRIDGE; R-DSH-BROWSER; R-TRACING.stages; R-MANAGED-LIFECYCLE.shutdown.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# isolated: Deny unplanned I/O and keep all diagnostic and lease state in the test directory.
# PublicReader, LocalAdapter: Replace only the agent and direct browser boundaries.
# test_*: Check actual dispatch, refusal, tracing, cleanup and local diagnostics.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastmcp.exceptions import ToolError
from mcp_core import doctor, kit
from mcp_core.errors import ChallengeRequiredError, PermissionDeniedError, RateLimitedError, TransportDownError
from mcp_core.sources import BY_NAME
from mcp_core.tracing import metrics_snapshot, trace_call
from mcp_core.transport import cdp_port, chrome_cdp, lifecycle
from mcp_core.transport.browser_provider import Capability, ProviderStatus
from mcp_core.transport.cdp_budget import NavigationBudget
from mcp_core.transport.cdp_probe import CdpPortState, CdpProbe
from mcp_core.transport.dsh_provider import DshBrowserProvider
from mcp_core.transport.playwright_provider import PlaywrightProvider
from mcp_core.transport.providers import use_browser_provider

PROVIDER = "MARKETPLACE_BROWSER_PROVIDER"
FALLBACK = "MARKETPLACE_BROWSER_FALLBACK"
CARD = "https://5ka.ru/product/--4333821/"
DNS = "https://www.dns-shop.ru/search/?q=fixture-only"
HOSTS = BY_NAME["dns"].page_hosts
PRIVATE = "not-browser-metadata-8455"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("unexpected native browser access")

    for key in tuple(os.environ):
        if key.startswith(("MARKETPLACE_BROWSER_", "MCP_TRACE_")):
            monkeypatch.delenv(key)
    monkeypatch.setenv("CHROME_NAV_TIMEOUT_MS", "3500")
    monkeypatch.setenv("MCP_TRACE_DIR", str(tmp_path / "traces"))
    monkeypatch.setenv("MCP_TRACE_SAMPLE_RATE", "1")
    for key in ("TMPDIR", "TMP", "TEMP"):
        monkeypatch.setenv(key, str(tmp_path))
    profile = tmp_path / "managed-fixture"
    root = profile / lifecycle.STATE_DIR
    root.mkdir(parents=True)
    # The operation gate needs only a launch marker, not a running browser or a process identity.
    (root / lifecycle.LAUNCH).touch()
    monkeypatch.setattr(cdp_port, "default_profile_dir", lambda: profile)
    monkeypatch.setattr(chrome_cdp, "SCRAPING_PROFILE", str(profile))
    monkeypatch.setattr(chrome_cdp, "CDP_IS_LOOPBACK", True)
    for op in ("_playwright_page", "_raw_cdp_page", "_probe_cdp_port"):
        monkeypatch.setattr(chrome_cdp, op, forbidden)
    monkeypatch.setattr(PlaywrightProvider, "open_page", forbidden)
    monkeypatch.setattr(doctor, "probe_cdp_port", forbidden)
    budget = NavigationBudget(max_concurrent=1)
    monkeypatch.setattr(chrome_cdp, "navigation_budget", lambda: budget)
    yield SimpleNamespace(root=root, budget=budget)
    assert not list(root.glob("lease-*.json"))
    assert budget.snapshot()["in_flight"] == 0


def spans(folder):
    (path,) = (folder / "traces").glob("mcp-trace-*.json")
    text = path.read_text(encoding="utf-8")
    assert not any(value in text for value in (PRIVATE, "fixture-only", "5ka.ru", "4333821"))
    return json.loads(text)["spans"]


class LocalAdapter:
    name = "fixture"

    def __init__(self):
        self.events = []

    def status(self, source):
        return ProviderStatus(self.name, frozenset(Capability))

    @asynccontextmanager
    async def open_page(self, request):
        self.events.append((request.source, request.navigation_timeout_ms, request.wait_for_dom_parsed))
        try:
            yield SimpleNamespace(url=request.url)
        finally:
            self.events.append("closed")


class PublicReader:
    def __init__(self, reply=None):
        self.requests = []
        self.reply = reply
        self.started = asyncio.Event()
        self.finished = asyncio.Event()

    def status(self):
        return {
            "provider": "dsh",
            "status": "ready",
            "capabilities": [item.value for item in Capability],
            "active_session": True,
            "private": PRIVATE,
        }

    async def read(self, request):
        self.requests.append(request)
        self.started.set()
        try:
            if self.reply == "hold":
                await asyncio.Event().wait()
            if self.reply is not None:
                return self.reply
            path = Path(__file__).resolve().parents[2] / "pyaterochka-connector/tests/fixtures/card_milk.json"
            row = json.loads(path.read_text(encoding="utf-8"))
            public = {k: row[k] for k in ("plu", "name", "uom", "prices", "is_available")}
            return {"status": "ok", "final_url": CARD, "snapshot": json.dumps({"product": public})}
        finally:
            self.finished.set()


def bind(reader):
    return use_browser_provider(DshBrowserProvider(reader, enabled=True, sources=("pyaterochka",)))


async def render(url=CARD, *, waits=None):
    lock = asyncio.Lock()

    async def paced():
        assert lock.locked()
        if waits is not None:
            waits.append("paced")

    return await kit.render_json(
        url,
        PRIVATE,
        100,
        lock=lock,
        wait=paced,
        max_body_bytes=8192,
        allowed_hosts=BY_NAME["pyaterochka"].hosts,
        wait_for_dom_parsed=True,
    )


@pytest.mark.req("R-BROWSER-PROVIDER", "R-MANAGED-LIFECYCLE.shutdown", "R-TRACING.stages")
async def test_direct_override_owns_its_page_not_the_managed_profile(isolated, monkeypatch, tmp_path):
    reader = LocalAdapter()
    monkeypatch.setenv(PROVIDER, "dsh")
    monkeypatch.setenv(PROVIDER + "_DNS", reader.name)
    (isolated.root / lifecycle.GATE).touch()
    with use_browser_provider(reader):
        async with trace_call("dns_search"):
            async with chrome_cdp.open_page(
                DNS, 0, allowed_hosts=HOSTS, navigation_timeout_ms=1700, wait_for_dom_parsed=True
            ) as page:
                assert page.url == DNS and not list(isolated.root.glob("lease-*.json"))
                assert isolated.budget.snapshot()["in_flight"] == 0
    assert reader.events == [("dns", 1700, True), "closed"]
    assert {r["stage"] for r in spans(tmp_path)} >= {"browser.navigate", "browser.session"}


@pytest.mark.req("R-BROWSER-PROVIDER", "R-MANAGED-LIFECYCLE.shutdown", "R-TRACING.stages")
async def test_explicit_fallback_preserves_cdp_lease_and_attach_fallback(monkeypatch, isolated, tmp_path):
    attempts = []
    monkeypatch.setenv(PROVIDER, "dsh")
    monkeypatch.setenv(FALLBACK, "chrome_cdp")

    @asynccontextmanager
    async def attach(*args, **kwargs):
        assert len(list(isolated.root.glob("lease-*.json"))) == 1
        attempts.append("attach")
        raise chrome_cdp._CdpConnectTimeout("no handshake")
        yield

    @asynccontextmanager
    async def raw(url, wait, **options):
        attempts.append("raw")
        assert isolated.budget.snapshot()["in_flight"] == 1
        try:
            yield SimpleNamespace(url=url)
        finally:
            assert len(list(isolated.root.glob("lease-*.json"))) == 1
            attempts.append("closed")

    monkeypatch.setattr(chrome_cdp, "_playwright_page", attach)
    monkeypatch.setattr(chrome_cdp, "_raw_cdp_page", raw)
    async with trace_call("dns_search"), chrome_cdp.open_page(DNS, 0, allowed_hosts=HOSTS):
        assert len(list(isolated.root.glob("lease-*.json"))) == 1
        assert isolated.budget.snapshot()["in_flight"] == 0
    assert attempts == ["attach", "raw", "closed"]
    assert [r["fallback"] for r in spans(tmp_path) if "fallback" in r] == ["unavailable"]
    (isolated.root / lifecycle.GATE).touch()
    with pytest.raises(TransportDownError, match="stopping"):
        async with chrome_cdp.open_page(DNS, 0, allowed_hosts=HOSTS):
            pytest.fail("a stopping browser cannot be leased")
    assert attempts == ["attach", "raw", "closed"]


@pytest.mark.req("R-BROWSER-PROVIDER", "R-DSH-BROWSER")
async def test_no_host_capability_no_default_cdp_access(monkeypatch):
    monkeypatch.setenv(PROVIDER + "_DNS", "dsh")
    with pytest.raises(TransportDownError, match="unavailable"):
        async with chrome_cdp.open_page(DNS, 0, allowed_hosts=HOSTS):
            pytest.fail("no fallback was authorized")


@pytest.mark.req("R-BROWSER-BRIDGE", "R-DSH-BROWSER", "R-TRACING.stages", "R-TRACING.privacy")
async def test_renderer_accepts_only_a_paced_projection_with_trace_and_no_script(monkeypatch, isolated, tmp_path):
    reader, waits = PublicReader(), []
    monkeypatch.setenv(PROVIDER + "_PYATEROCHKA", "dsh")
    (isolated.root / lifecycle.GATE).touch()
    with bind(reader):
        async with trace_call("pyaterochka_card"):
            data = await render(waits=waits)
    assert waits == ["paced"]
    assert data["product"]["prices"] == [{"value": "159.99", "placement_type": "regular_primary"}]
    assert reader.requests == [
        {
            "version": 1,
            "operation": "card",
            "value": "4333821",
            "source": "pyaterochka",
            "timeout_ms": 3500,
            "wait_ms": 100,
            "max_body_bytes": 8192,
        }
    ]
    rows = {r["stage"]: r for r in spans(tmp_path)}
    assert rows["browser.session"]["parent_span_id"] == rows["browser.render"]["span_id"]
    assert rows["browser.navigate"]["parent_span_id"] == rows["browser.session"]["span_id"]
    assert rows["extract"]["status"] == rows["result.validate"]["status"] == "ok"


@pytest.mark.req("R-BROWSER-BRIDGE", "R-EARLY-BLOCK-HANDOFF", "R-TRACING.stages")
@pytest.mark.parametrize(
    ("status", "error"),
    [
        ("challenge_required", ChallengeRequiredError),
        ("permission_denied", PermissionDeniedError),
        ("rate_limited", RateLimitedError),
    ],
)
async def test_host_refusal_stops_the_render_even_with_fallback(status, error, monkeypatch, tmp_path):
    monkeypatch.setenv(PROVIDER, "dsh")
    monkeypatch.setenv(FALLBACK, "chrome_cdp")
    reader = PublicReader({"status": status, "retry_after_s": 80})
    with bind(reader):
        with pytest.raises(error):
            async with trace_call("pyaterochka_card"):
                await render()
        if status == "rate_limited":
            with pytest.raises(ToolError, match="rate_limited"):
                await render()
    assert len(reader.requests) == 1
    rows = {r["stage"]: r for r in spans(tmp_path)}
    assert rows["browser.render"]["status"] == "blocked" and rows["browser.session"]["error_code"] == status
    assert "result.validate" not in rows


@pytest.mark.req("R-DSH-BROWSER", "R-TRACING.metrics", "R-TRANSPORT")
async def test_cancelled_reader_releases_budget_and_gauge(monkeypatch, isolated, tmp_path):
    reader = PublicReader("hold")
    monkeypatch.setenv(PROVIDER, "dsh")
    before = metrics_snapshot()["active_browser_sessions"]
    with bind(reader):
        async with asyncio.timeout(3), trace_call("pyaterochka_card"):
            task = asyncio.create_task(render())
            ready = asyncio.create_task(reader.started.wait())
            try:
                await asyncio.wait({ready, task}, return_when=asyncio.FIRST_COMPLETED)
                if task.done():
                    await task
                assert metrics_snapshot()["active_browser_sessions"] == before + 1
                assert isolated.budget.snapshot()["in_flight"] == 1
            finally:
                ready.cancel()
                task.cancel()
                await asyncio.gather(ready, task, return_exceptions=True)
            assert task.cancelled() and reader.finished.is_set()
    assert metrics_snapshot()["active_browser_sessions"] == before
    assert any(r["stage"] == "browser.session" and r["status"] == "cancelled" for r in spans(tmp_path))


@pytest.mark.req("R-BROWSER-BRIDGE", "R-READ-ONLY", "R-CREDENTIALS")
async def test_missing_public_reader_does_not_authorize_private_path_or_session(monkeypatch):
    monkeypatch.setenv(PROVIDER, "dsh")
    monkeypatch.setenv(FALLBACK, "chrome_cdp")
    with pytest.raises(PermissionDeniedError):
        await render("https://5ka.ru/profile/")
    monkeypatch.delenv(FALLBACK)
    adapter = LocalAdapter()
    monkeypatch.setenv(PROVIDER, adapter.name)
    with use_browser_provider(adapter), pytest.raises(TransportDownError, match="persistent_session"):
        async with chrome_cdp.open_page("https://www.taobao.com/", 0, allowed_hosts=BY_NAME["taobao"].page_hosts):
            pytest.fail("a self-advertised capability cannot grant a private browser session")
    assert not adapter.events


@pytest.mark.req("R-DSH-BROWSER", "R-CLI-DOCTOR.cdp-safe", "R-CLI-DOCTOR.no-secrets-no-stdout")
def test_doctor_reuses_one_probe_and_exposes_only_safe_selected_metadata(tmp_path):
    calls, reader = [], PublicReader()

    def ready(host, port):
        calls.append((host, port))
        return CdpProbe(CdpPortState.READY, version="Chrome/fixture")

    env = {
        "MARKETPLACE_SOURCES": "dns,magnit,pyaterochka,taobao",
        PROVIDER: "dsh",
        FALLBACK: "chrome_cdp",
        "CHROME_CDP_PORT": "9300",
    }
    with bind(reader):
        report = doctor.run_doctor(env=env, profile_dir=tmp_path / "empty", cdp_probe_fn=ready)
    text = doctor.format_doctor_text(report)
    overview = json.loads(report.model_dump_json())["browser_providers"]
    assert set(overview) == {"dns", "pyaterochka", "taobao"}
    assert overview["pyaterochka"]["provider"] == "dsh" and overview["pyaterochka"]["active_session"] is True
    assert "javascript" not in overview["pyaterochka"]["capabilities"]
    assert overview["dns"]["provider"] == "chrome_cdp" and overview["dns"]["fallback_reason"] == "incompatible"
    assert "persistent_session" in overview["taobao"]["missing_capabilities"]
    assert calls == [("127.0.0.1", 9300)] and not reader.requests
    assert all(
        token in text for token in ("Browser providers", "dsh", "chrome_cdp", "incompatible", "persistent_session")
    )
    assert PRIVATE not in text + report.model_dump_json()


@pytest.mark.req("R-BROWSER-PROVIDER", "R-CLI-DOCTOR.inventory", "R-DIAGNOSTIC-REDACTION")
def test_no_probe_means_unverified_and_no_reader_means_unavailable(tmp_path):
    env = {
        "MARKETPLACE_SOURCES": "@grocery",
        PROVIDER + "_PYATEROCHKA": "dsh",
        PROVIDER + "_LENTA": "https://example.invalid/?token=" + PRIVATE,
    }
    report = doctor.run_doctor(check_cdp=False, env=env, profile_dir=tmp_path)
    rows = report.browser_providers
    assert rows["dixy"]["provider"] == "chrome_cdp" and rows["dixy"]["available"] is None
    assert rows["pyaterochka"]["reason"] == "unavailable" and rows["pyaterochka"]["provider"] is None
    assert rows["lenta"]["reason"] == "invalid_configuration" and "dns" not in rows
    assert PRIVATE not in report.model_dump_json() + doctor.format_doctor_text(report)


@pytest.mark.req("R-BROWSER-BRIDGE", "R-READ-ONLY")
async def test_direct_missing_reader_fallback_checks_the_same_public_operation(monkeypatch):
    monkeypatch.setenv(PROVIDER, "dsh")
    monkeypatch.setenv(FALLBACK, "chrome_cdp")
    with pytest.raises(PermissionDeniedError):
        async with chrome_cdp.open_page("https://5ka.ru/profile/", 0, allowed_hosts=BY_NAME["pyaterochka"].hosts):
            pytest.fail("direct dispatch may not broaden an authorized public read")


@pytest.mark.req("R-DSH-BROWSER", "R-TRACING.stages")
async def test_trace_does_not_label_a_refused_host_navigation_successful(tmp_path, monkeypatch):
    monkeypatch.setenv(PROVIDER, "dsh")
    with bind(PublicReader({"status": "challenge_required"})), pytest.raises(ChallengeRequiredError):
        async with trace_call("pyaterochka_card"):
            await render()
    (navigation,) = [row for row in spans(tmp_path) if row["stage"] == "browser.navigate"]
    assert navigation["status"] == "blocked" and navigation["error_code"] == "challenge_required"


@pytest.mark.req("R-DSH-BROWSER", "R-CLI-DOCTOR.inventory")
async def test_diagnostic_names_missing_isolation_and_refusal_names_the_provider(monkeypatch, tmp_path):
    class MissingIsolation(PublicReader):
        def status(self):
            info = super().status()
            info["capabilities"].remove("isolated_context")
            return info

    reader = MissingIsolation()
    monkeypatch.setenv(PROVIDER, "dsh")
    with bind(reader):
        with pytest.raises(TransportDownError, match=r"dsh.*isolated_context"):
            await render()
        report = doctor.run_doctor(
            check_cdp=False, env={PROVIDER: "dsh", "MARKETPLACE_SOURCES": "pyaterochka"}, profile_dir=tmp_path
        )
    assert not reader.requests
    assert report.browser_providers["pyaterochka"]["missing_capabilities"] == ["isolated_context"]
