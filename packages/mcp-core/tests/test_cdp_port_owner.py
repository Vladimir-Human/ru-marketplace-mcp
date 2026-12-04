"""Exercise CDP port ownership over real loopback HTTP, without Chrome."""

import asyncio
import json
import time
from contextlib import asynccontextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Event, Thread, Timer
from unittest.mock import Mock

import pytest
from mcp_core.errors import TransportDownError
from mcp_core.transport import chrome_cdp


@pytest.fixture
def endpoint(monkeypatch):
    reply: list = [404, b"", 0.0, None, None]

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            status, body, delay, arrived, gate = reply if self.path == "/json/version" else (404, b"", 0.0, None, None)
            if arrived is not None:
                arrived.set()
            if gate is not None:
                gate.wait(timeout=5.0)
            elif delay:
                time.sleep(delay)
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    with HTTPServer(("127.0.0.1", 0), Handler, bind_and_activate=False) as server:
        server.server_bind()  # Reserve a free port without listening until requested.
        host, port = server.server_address
        monkeypatch.setattr(chrome_cdp, "CDP_HOST", host)
        monkeypatch.setattr(chrome_cdp, "CDP_PORT", port)
        monkeypatch.setattr(chrome_cdp, "CDP_URL", f"http://{host}:{port}")
        monkeypatch.setattr(chrome_cdp, "CDP_IS_LOOPBACK", True)
        monkeypatch.setattr(chrome_cdp, "STEALTH", False)
        monkeypatch.setattr(chrome_cdp, "_AUTOSTART_LOCK", asyncio.Lock())
        monkeypatch.setattr(chrome_cdp, "_autostart_failure", None)
        worker = None

        def listen(status=404, body=b"", delay=0.0, *, arrived=None, gate=None):
            nonlocal worker
            reply[:] = [status, body, delay, arrived, gate]
            if worker is None:  # A later call only changes the answer.
                server.server_activate()
                worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
                worker.start()

        try:
            yield port, listen
        finally:
            if worker is not None:
                server.shutdown()
                worker.join()


def assert_held_port_advice(reason: str, port: int) -> None:
    assert str(port) in reason
    assert "another program" in reason.lower()
    assert "chrome://inspect" in reason
    assert "CHROME_CDP_PORT" in reason
    assert "stop the other listener" in reason


@pytest.mark.req("R-CDP-PORT-OWNER.start")
@pytest.mark.parametrize("status,body", [(404, b""), (200, b"{}"), (200, b"not JSON"), (200, b"[]")])
async def test_start_refuses_a_port_that_is_not_devtools(endpoint, monkeypatch, status, body):
    port, listen = endpoint
    listen(status, body)
    spawn = Mock(return_value=(False, "unexpected spawn"))
    monkeypatch.setattr(chrome_cdp, "_start_chrome_with_cdp", spawn)

    report = await chrome_cdp.start_browser()

    assert report["already_running"] is False, report
    assert report["ok"] is False and report["started"] is False
    spawn.assert_not_called()
    assert_held_port_advice(report["reason"], port)


@pytest.mark.req("R-CDP-PORT-OWNER.autostart")
async def test_connector_refuses_a_held_port_before_attachment(endpoint, monkeypatch, tmp_path):
    port, listen = endpoint
    listen()
    profile = str(tmp_path / "private-profile")
    monkeypatch.setattr(chrome_cdp, "SCRAPING_PROFILE", profile)
    spawn = Mock(return_value=(False, "unexpected spawn"))
    playwright = Mock(side_effect=AssertionError("tried to attach Playwright to the non-CDP listener"))
    monkeypatch.setattr(chrome_cdp, "_start_chrome_with_cdp", spawn)
    monkeypatch.setattr(chrome_cdp, "async_playwright", playwright)

    with pytest.raises(TransportDownError) as exc:
        async with chrome_cdp.get_browser():
            pytest.fail("a non-CDP listener yielded a browser")

    assert exc.value.code == "transport_down"
    assert_held_port_advice(str(exc.value), port)
    assert profile not in str(exc.value)
    spawn.assert_not_called()
    playwright.assert_not_called()


@pytest.mark.req("R-CDP-PORT-OWNER.ready")
@pytest.mark.parametrize("already_running", [True, False], ids=["devtools", "free"])
async def test_devtools_is_reused_and_a_free_port_still_autostarts(endpoint, monkeypatch, already_running):
    port, listen = endpoint
    version = json.dumps({"webSocketDebuggerUrl": f"ws://127.0.0.1:{port}/devtools/browser/test"}).encode()

    def fake_spawn():
        listen(200, version)
        return True, "spawned test endpoint"

    spawn = Mock(side_effect=fake_spawn)
    monkeypatch.setattr(chrome_cdp, "_start_chrome_with_cdp", spawn)
    if already_running:
        listen(200, version)
        report = await chrome_cdp.start_browser()
        assert report["ok"] is True and report["already_running"] is True and report["started"] is False
        assert await chrome_cdp._ensure_cdp_running() == (True, "already running")
        spawn.assert_not_called()
    else:
        assert await chrome_cdp._ensure_cdp_running() == (True, "spawned test endpoint")
        spawn.assert_called_once_with()


@pytest.mark.req("R-CDP-PORT-OWNER.launch-wait")
@pytest.mark.parametrize("entry", ["autostart", "browser_start"])
async def test_a_chrome_still_starting_is_waited_for_not_reported_as_held(endpoint, monkeypatch, entry):
    port, listen = endpoint
    version = json.dumps({"webSocketDebuggerUrl": f"ws://127.0.0.1:{port}/devtools/browser/test"}).encode()

    def slow_chrome_spawn(**_kwargs):
        # The launched Chrome accepts connections before DevTools answers
        # (seen on a CI runner): 404 first, the version a second later.
        listen(404, b"")
        Timer(1.0, listen, args=(200, version)).start()
        return True, "spawned test endpoint"

    monkeypatch.setattr(chrome_cdp, "_start_chrome_with_cdp", Mock(side_effect=slow_chrome_spawn))
    if entry == "autostart":
        assert await chrome_cdp._ensure_cdp_running() == (True, "spawned test endpoint")
    else:
        report = await chrome_cdp.start_browser()
        assert report["ok"] is True and report["started"] is True and report["reason"] is None, report


@pytest.mark.req("R-CDP-PORT-OWNER.launch-wait")
async def test_a_launch_whose_port_never_answers_devtools_is_reported_as_a_slow_start(endpoint, monkeypatch):
    # The port was free before the launch, so a non-DevTools answer at the
    # deadline is that Chrome still starting, not another program.
    _port, listen = endpoint

    def spawn_that_never_gets_ready(**_kwargs):
        listen(404, b"")
        return True, "spawned test endpoint"

    monkeypatch.setattr(chrome_cdp, "_start_chrome_with_cdp", Mock(side_effect=spawn_that_never_gets_ready))
    monkeypatch.setattr(chrome_cdp, "_last_spawn", Mock(poll=Mock(return_value=None)))

    started = time.monotonic()
    ok, reason = await chrome_cdp._ensure_cdp_running(timeout_s=1.5)

    assert time.monotonic() - started >= 1.5  # it kept waiting instead of stopping at the first 404
    assert ok is False
    assert "may still be starting" in reason
    assert "another program holds" not in reason.lower()


@pytest.mark.req("R-CDP-PORT-OWNER.launch-wait")
async def test_a_call_arriving_while_another_call_starts_chrome_waits_for_that_launch(endpoint, monkeypatch):
    port, listen = endpoint
    version = json.dumps({"webSocketDebuggerUrl": f"ws://127.0.0.1:{port}/devtools/browser/test"}).encode()
    listen(404, b"")  # the Chrome another call launched: bound, DevTools not answering yet
    spawn = Mock(return_value=(False, "unexpected spawn"))
    monkeypatch.setattr(chrome_cdp, "_start_chrome_with_cdp", spawn)

    @asynccontextmanager
    async def attached_browser():
        yield "browser"

    monkeypatch.setattr(chrome_cdp, "_attach_browser", attached_browser)
    holding = asyncio.Event()

    async def other_call_starting_chrome():
        async with chrome_cdp._AUTOSTART_LOCK:
            holding.set()
            await asyncio.sleep(1.0)
            listen(200, version)

    other = asyncio.create_task(other_call_starting_chrome())
    await holding.wait()
    async with chrome_cdp.get_browser() as browser:
        assert browser == "browser"
    await other
    spawn.assert_not_called()


@pytest.mark.req("R-CDP-PORT-OWNER.launch-wait")
async def test_a_call_waiting_on_a_launch_that_never_gets_ready_gets_the_same_slow_start(endpoint, monkeypatch):
    # DeepSeek review 2026-12-02: the waiting call probed the starting Chrome's
    # 404 and raised "another program holds the port" instead.
    _port, listen = endpoint

    def spawn_that_never_gets_ready(**_kwargs):
        listen(404, b"")
        return True, "spawned test endpoint"

    spawn = Mock(side_effect=spawn_that_never_gets_ready)
    monkeypatch.setattr(chrome_cdp, "_start_chrome_with_cdp", spawn)
    monkeypatch.setattr(chrome_cdp, "_last_spawn", Mock(poll=Mock(return_value=None)))

    launcher, waiter = await asyncio.gather(
        chrome_cdp._ensure_cdp_running(timeout_s=1.5),
        chrome_cdp._ensure_cdp_running(timeout_s=1.5),
        return_exceptions=True,
    )

    # R-CDP-AUTOSTART-NEGATIVE-CACHE: the same failure and message, plus the age of the memory.
    assert launcher[0] is False and "may still be starting" in launcher[1]
    assert not isinstance(waiter, BaseException), waiter
    assert waiter[0] is False and waiter[1].startswith(launcher[1]), (launcher, waiter)
    spawn.assert_called_once()


async def _enter_get_browser():
    async with chrome_cdp.get_browser():
        pass


@pytest.mark.req("R-CDP-PORT-OWNER.off-loop")
@pytest.mark.parametrize(
    "call",
    [
        pytest.param(lambda: chrome_cdp.browser_status(), id="browser_status"),
        pytest.param(lambda: chrome_cdp.show_browser_window(), id="show_browser_window"),
        pytest.param(lambda: chrome_cdp.probe_session(timeout_s=3), id="probe_session"),
        pytest.param(lambda: chrome_cdp._ensure_cdp_running(), id="ensure_cdp_running"),
        pytest.param(lambda: chrome_cdp._wait_for_cdp_port(5), id="wait_for_cdp_port"),
        pytest.param(_enter_get_browser, id="get_browser"),
    ],
)
async def test_a_slow_devtools_answer_does_not_stall_other_coroutines(endpoint, monkeypatch, call):
    port, listen = endpoint
    version = json.dumps({"webSocketDebuggerUrl": f"ws://127.0.0.1:{port}/devtools/browser/test"}).encode()
    arrived = Event()
    gate = Event()
    listen(200, version, arrived=arrived, gate=gate)

    @asynccontextmanager
    async def attached_browser():
        yield "browser"

    monkeypatch.setattr(chrome_cdp, "_attach_browser", attached_browser)
    ticks = 0
    target_ticks = 20

    async def other_tool_call():
        nonlocal ticks
        loop = asyncio.get_running_loop()
        while ticks < target_ticks:
            tick_done: asyncio.Future[None] = loop.create_future()
            loop.call_soon(tick_done.set_result, None)
            await tick_done
            ticks += 1

    probe_task = asyncio.create_task(call())
    try:
        assert await asyncio.wait_for(asyncio.to_thread(arrived.wait, 5.0), timeout=5.0) is True
        await asyncio.wait_for(other_tool_call(), timeout=2.0)
        assert not probe_task.done(), "probe finished before DevTools gate opened"
    finally:
        gate.set()
    await asyncio.wait_for(probe_task, timeout=5.0)
    assert ticks == target_ticks


@pytest.mark.req("R-CDP-PORT-OWNER.slow-answer")
async def test_a_devtools_endpoint_answering_after_a_second_is_reused_not_held(endpoint, monkeypatch):
    # A Chrome busy starting up (CI runs 46970777685, 46975940879) answers
    # /json/version, only slowly; it is ours, not another program.
    port, listen = endpoint
    version = json.dumps({"webSocketDebuggerUrl": f"ws://127.0.0.1:{port}/devtools/browser/test"}).encode()
    listen(200, version, delay=1.0)
    spawn = Mock(return_value=(False, "unexpected spawn"))
    monkeypatch.setattr(chrome_cdp, "_start_chrome_with_cdp", spawn)

    assert await chrome_cdp._ensure_cdp_running() == (True, "already running")
    spawn.assert_not_called()
