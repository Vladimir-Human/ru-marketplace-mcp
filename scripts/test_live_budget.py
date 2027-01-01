"""The live budget proves its counting offline: fake transports, fake clock.

R-LIVE-BUDGET: 40 total, 8 per marketplace, 3 s between requests to one
marketplace, loopback excluded, both caps raise before sending, the Ozon
subprocess hand-off is counted, a renamed hook point fails loudly, two
installs share one ledger file, two processes share one ledger file, and the
pages a connector opens in the browser are counted too.

R-LIVE-PAUSE: a marketplace's own pause (retry_after_s) refuses requests there
until it ends, across reset and runs.

START_MODULE_CONTRACT
PURPOSE: Verify caps and durable marketplace pauses without live requests.
SCOPE: Ledger, reset, hooks and refusal messages under controlled clocks and transports.
DEPENDS: live_budget, live_check, pytest, httpx, stdlib.
LINKS: M-LIVE-BUDGET, M-LIVE-CHECK, R-LIVE-BUDGET, R-LIVE-PAUSE.
START_MODULE_MAP
  FakeClock, _budget   drive fresh budgets on a temporary ledger
  test_pause_deadline  exercise a tool reply, restart, shorter refusal, reset and expiry
END_MODULE_MAP
END_MODULE_CONTRACT
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parent))
import live_budget


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    async def async_sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture(autouse=True)
def _clean_installation() -> Any:
    live_budget.uninstall()
    yield
    live_budget.uninstall()


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


def _budget(
    tmp_path: Path,
    clock: FakeClock,
    *,
    total: int = 40,
    per_source: int = 8,
    gap_s: float = 3.0,
    ledger_path: Path | None = None,
) -> live_budget.Budget:
    path = ledger_path if ledger_path is not None else tmp_path / "live-budget.json"
    return live_budget.Budget(
        total,
        per_source,
        gap_s,
        live_budget.Ledger(path),
        clock=clock,
        sleep_sync=clock.sleep,
        sleep_async=clock.async_sleep,
    )


@pytest.fixture
def fake_http() -> list[str]:
    return []


@pytest.fixture
def client(fake_http: list[str]) -> Any:
    """Use real Client.send and budget hooks, but never construct a network transport."""

    def respond(request: httpx.Request) -> httpx.Response:
        fake_http.append(str(request.url))
        return httpx.Response(200)

    with httpx.Client(transport=httpx.MockTransport(respond)) as offline:
        yield offline


@pytest.mark.req("R-LIVE-BUDGET")
def test_counting_per_group_and_loopback_is_free(
    tmp_path: Path,
    clock: FakeClock,
    client: httpx.Client,
    fake_http: list[str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    live_budget.install(_budget(tmp_path, clock))

    client.send(httpx.Request("GET", "https://www.ozon.ru/product/1"))
    client.send(httpx.Request("GET", "https://card.wb.ru/cards/v4/detail"))
    client.send(httpx.Request("GET", "http://127.0.0.1:9222/json/list"))
    client.send(httpx.Request("GET", "http://localhost:9222/json/version"))

    entries = live_budget.Ledger(tmp_path / "live-budget.json").load()
    assert [entry["group"] for entry in entries] == ["ozon", "wildberries"]
    assert [entry["kind"] for entry in entries] == ["httpx", "httpx"]
    assert len(fake_http) == 4
    assert clock.sleeps == []

    lines = capsys.readouterr().err.splitlines()
    assert lines[0].startswith("[req 1/40] ozon 1/8 httpx https://www.ozon.ru/")
    assert lines[1].startswith("[req 2/40] wildberries 1/8 httpx https://card.wb.ru/")


@pytest.mark.req("R-LIVE-BUDGET")
def test_the_per_source_cap_raises_before_sending(
    tmp_path: Path, clock: FakeClock, client: httpx.Client, fake_http: list[str]
) -> None:
    live_budget.install(_budget(tmp_path, clock, per_source=1))

    client.send(httpx.Request("GET", "https://www.ozon.ru/one"))
    with pytest.raises(live_budget.BudgetExhausted, match="ozon: 1/1"):
        client.send(httpx.Request("GET", "https://www.ozon.ru/two"))

    assert len(fake_http) == 1
    assert len(live_budget.Ledger(tmp_path / "live-budget.json").load()) == 1


@pytest.mark.req("R-LIVE-BUDGET")
def test_a_refused_request_is_said_out_loud_and_counted(
    tmp_path: Path, clock: FakeClock, client: httpx.Client, fake_http: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    """A refusal the connector turns into transport_down must still be visible (live run 2026-10-30).

    Ozon's selfcheck needs up to 12 loads when its API refuses curl; the cap of 8
    refused the reviews checks and the doctor row read transport_down, as if Ozon
    had blocked the address. Before this, a refusal printed nothing.
    """
    budget = _budget(tmp_path, clock, per_source=1)
    live_budget.install(budget)

    client.send(httpx.Request("GET", "https://www.ozon.ru/one"))
    with pytest.raises(live_budget.BudgetExhausted):
        client.send(httpx.Request("GET", "https://www.ozon.ru/two"))

    assert budget.refused == ["ozon"]
    last = capsys.readouterr().err.splitlines()[-1]
    assert last.startswith("[refused] ozon httpx https://www.ozon.ru/two: live budget exhausted for ozon: 1/1")
    assert len(live_budget.Ledger(tmp_path / "live-budget.json").load()) == 1


@pytest.mark.req("R-LIVE-BUDGET")
def test_the_total_cap_raises_before_sending(
    tmp_path: Path, clock: FakeClock, client: httpx.Client, fake_http: list[str]
) -> None:
    live_budget.install(_budget(tmp_path, clock, total=1))

    client.send(httpx.Request("GET", "https://www.ozon.ru/one"))
    with pytest.raises(live_budget.BudgetExhausted, match="1/1 total"):
        client.send(httpx.Request("GET", "https://card.wb.ru/two"))

    assert len(fake_http) == 1


@pytest.mark.req("R-LIVE-BUDGET")
def test_a_request_too_soon_waits_out_the_gap(
    tmp_path: Path, clock: FakeClock, client: httpx.Client, fake_http: list[str]
) -> None:
    live_budget.install(_budget(tmp_path, clock))

    client.send(httpx.Request("GET", "https://www.ozon.ru/one"))
    client.send(httpx.Request("GET", "https://www.ozon.ru/two"))
    client.send(httpx.Request("GET", "https://www.ozon.ru/three"))

    assert clock.sleeps == [3.0, 3.0]
    assert len(fake_http) == 3


@pytest.mark.req("R-LIVE-BUDGET")
def test_the_ozon_subprocess_hook_is_counted(tmp_path: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch) -> None:
    import ozon_connector.server as ozon_server

    calls: list[Any] = []

    async def fake_bounded(func: Any, *args: Any, **kwargs: Any) -> str:
        calls.append((func, args, kwargs))
        return "from-child"

    monkeypatch.setattr(ozon_server, "_run_sync_bounded", fake_bounded)
    live_budget.install(_budget(tmp_path, clock))

    result = asyncio.run(
        ozon_server._run_sync_bounded(lambda: None, "https://api-seller.ozon.ru/v1/search", timeout_s=1)
    )

    assert result == "from-child"
    assert len(calls) == 1
    entries = live_budget.Ledger(tmp_path / "live-budget.json").load()
    assert [(entry["group"], entry["kind"]) for entry in entries] == [("ozon", "curl(subprocess)")]


@pytest.mark.req("R-LIVE-BUDGET")
def test_an_in_page_fetch_is_counted(tmp_path: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch) -> None:
    from playwright.async_api import Page

    async def fake_evaluate(self: Any, expression: str, arg: Any = None, *args: Any, **kwargs: Any) -> str:
        return "evaluated"

    monkeypatch.setattr(Page, "evaluate", fake_evaluate)
    live_budget.install(_budget(tmp_path, clock))

    plain = asyncio.run(Page.evaluate(object(), "document.title"))
    counted = asyncio.run(Page.evaluate(object(), "await fetch(args.url, {})", {"url": "https://www.ozon.ru/api"}))

    assert plain == "evaluated"
    assert counted == "evaluated"
    entries = live_budget.Ledger(tmp_path / "live-budget.json").load()
    assert [(entry["group"], entry["kind"]) for entry in entries] == [("ozon", "in-page fetch")]


@pytest.mark.req("R-LIVE-BUDGET")
@pytest.mark.parametrize(
    ("page_hook", "load_kind"),
    [("_playwright_page", "chrome-load"), ("_raw_cdp_page", "chrome-load(raw)")],
    ids=["playwright", "raw-cdp"],
)
@pytest.mark.parametrize("per_source", [8, 1], ids=["booked", "refused"])
def test_yandex_eda_card_fetch_is_reserved_before_evaluation(
    tmp_path: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch, page_hook: str, load_kind: str, per_source: int
) -> None:
    """The real generated card extractor reserves its relative POST separately from the navigation."""
    from mcp_core.kit import render_json
    from mcp_core.transport import chrome_cdp, providers
    from playwright.async_api import Page
    from yandex_eda_connector.parser import ALLOWED_HOSTS, RETAIL_NAV_URL, build_card_fetch_js

    js = build_card_fetch_js("test-shop", "test-product", lat=0, lon=0, max_body_bytes=1024)
    page_class = Page if page_hook == "_playwright_page" else chrome_cdp._RawCdpPage
    page = SimpleNamespace(url=RETAIL_NAV_URL)
    budget = _budget(tmp_path, clock, per_source=per_source)
    calls = []

    async def fake_evaluate(self: Any, expression: str, arg: Any = None) -> str:
        assert self is page
        calls.append((expression, arg, clock.sleeps.copy(), budget.ledger.load()))
        return "{}"

    async def no_snapshot(*args: Any, **kwargs: Any) -> None:
        return None

    @contextlib.asynccontextmanager
    async def fake_navigation(url: str, **options: Any) -> Any:
        assert url == RETAIL_NAV_URL
        page.evaluate = page_class.evaluate.__get__(page)
        yield page

    monkeypatch.setattr(page_class, "evaluate", fake_evaluate)
    monkeypatch.setattr(chrome_cdp, page_hook, fake_navigation)
    monkeypatch.setattr(providers, "read_public_snapshot", no_snapshot)
    live_budget.install(budget)
    monkeypatch.setattr(chrome_cdp, "open_page", getattr(chrome_cdp, page_hook))

    async def run() -> dict[str, Any]:
        return await render_json(
            RETAIL_NAV_URL,
            js,
            0,
            lock=asyncio.Lock(),
            wait=no_snapshot,
            max_body_bytes=1024,
            allowed_hosts=ALLOWED_HOSTS,
        )

    expected = [("yandex_eda", load_kind, RETAIL_NAV_URL)]
    if per_source == 1:
        with pytest.raises(live_budget.BudgetExhausted, match="yandex_eda: 1/1"):
            asyncio.run(run())
        assert calls == []
        entries = budget.ledger.load()
    else:
        assert asyncio.run(run()) == {}
        ((expr, arg, sleeps, entries),) = calls
        assert (expr, arg) == (js, None)
        expected.append(
            ("yandex_eda", "in-page fetch", "https://eda.yandex.ru/api/v2/menu/product?auto_translate=false")
        )

    assert [(row["group"], row["kind"], row["url"]) for row in entries] == expected
    if per_source != 1:
        assert sleeps == [3.0]


@pytest.mark.req("R-LIVE-BUDGET")
def test_yandex_eda_card_fetch_matching_is_narrow(
    tmp_path: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    from playwright.async_api import Page
    from yandex_eda_connector.parser import RETAIL_NAV_URL, build_card_fetch_js

    async def fake_evaluate(self: Any, expression: str, arg: Any = None) -> str:
        return "evaluated"

    monkeypatch.setattr(Page, "evaluate", fake_evaluate)
    budget = live_budget.install(_budget(tmp_path, clock))
    js = build_card_fetch_js("test-shop", "test-product", lat=0, lon=0, max_body_bytes=1024)
    eda_page = SimpleNamespace(url=RETAIL_NAV_URL)
    for page, expression in (
        (SimpleNamespace(url="https://eda.yandex.ru.example.test/"), js),
        (SimpleNamespace(url="http://eda.yandex.ru/"), js),
        (eda_page, js.replace("/api/v2/menu/product", "/api/v2/menu/other")),
        (eda_page, js.replace("method: 'POST'", "method: 'GET'")),
        (eda_page, f"() => {json.dumps(js)}"),
        (eda_page, "document.title"),
    ):
        assert asyncio.run(Page.evaluate(page, expression)) == "evaluated"
    assert budget.ledger.load() == []

    url = "https://eda.yandex.ru/explicit"
    assert asyncio.run(Page.evaluate(eda_page, js, {"url": url})) == "evaluated"
    assert asyncio.run(Page.evaluate(eda_page, js)) == "evaluated"
    assert [(row["kind"], row["url"]) for row in budget.ledger.load()] == [
        ("in-page fetch", url),
        ("in-page fetch", "https://eda.yandex.ru/api/v2/menu/product?auto_translate=false"),
    ]


@pytest.mark.req("R-LIVE-BUDGET")
def test_a_missing_hook_point_raises(tmp_path: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delattr(httpx.AsyncClient, "send", raising=False)

    with pytest.raises(AttributeError, match=r"httpx\.AsyncClient\.send"):
        live_budget.install(_budget(tmp_path, clock))

    assert live_budget.installed_budget() is None


def test_a_page_opened_with_window_open_is_counted(
    tmp_path: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The AliExpress opener loads the item page without a fetch (audit S3-F2).

    ``aliexpress_card`` opens the item tab with ``window.open(<json url>,
    '_blank')``: no ``fetch(`` in the expression, so the old hook counted
    nothing and the page load went past the budget.
    """
    from playwright.async_api import Page

    async def fake_evaluate(self: Any, expression: str, arg: Any = None, *args: Any, **kwargs: Any) -> str:
        return "evaluated"

    monkeypatch.setattr(Page, "evaluate", fake_evaluate)
    live_budget.install(_budget(tmp_path, clock))

    url = "https://www.aliexpress.ru/item/100500612345.html"
    opener = (
        "() => { try { window.open(" + json.dumps(url) + ", '_blank'); return 'opened'; } "
        "catch (e) { return 'error:' + String(e); } }"
    )
    asyncio.run(Page.evaluate(object(), opener))

    entries = live_budget.Ledger(tmp_path / "live-budget.json").load()
    assert [(entry["group"], entry["kind"], entry["url"]) for entry in entries] == [("aliexpress", "in-page open", url)]


def test_a_window_open_of_another_scheme_is_not_counted(
    tmp_path: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only http(s) pages are marketplace requests (audit S3-F2)."""
    from playwright.async_api import Page

    async def fake_evaluate(self: Any, expression: str, arg: Any = None, *args: Any, **kwargs: Any) -> str:
        return "evaluated"

    monkeypatch.setattr(Page, "evaluate", fake_evaluate)
    live_budget.install(_budget(tmp_path, clock))

    asyncio.run(Page.evaluate(object(), "() => { window.open(\"about:blank\", '_blank'); }"))

    assert live_budget.Ledger(tmp_path / "live-budget.json").load() == []


def test_every_tab_opened_in_the_browser_is_booked_first(
    tmp_path: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``open_tabs`` loads pages outside the hooked page context (audit S3-F3)."""
    from mcp_core.transport import chrome_cdp

    opened: list[list[str]] = []

    async def fake_open_tabs(urls: list[str]) -> dict[str, Any]:
        opened.append(list(urls))
        return {"ok": True, "target_ids": [], "reason": None}

    monkeypatch.setattr(chrome_cdp, "open_tabs", fake_open_tabs)
    live_budget.install(_budget(tmp_path, clock))

    asyncio.run(chrome_cdp.open_tabs(["https://www.ozon.ru/a", "https://www.ozon.ru/b"]))

    assert opened == [["https://www.ozon.ru/a", "https://www.ozon.ru/b"]]
    entries = live_budget.Ledger(tmp_path / "live-budget.json").load()
    assert [(entry["group"], entry["kind"]) for entry in entries] == [
        ("ozon", "chrome-tab"),
        ("ozon", "chrome-tab"),
    ]


def test_a_refused_run_opens_no_tab_at_all(tmp_path: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch) -> None:
    """The cap is checked before the first tab opens (audit S3-F3)."""
    from mcp_core.transport import chrome_cdp

    opened: list[list[str]] = []

    async def fake_open_tabs(urls: list[str]) -> dict[str, Any]:
        opened.append(list(urls))
        return {"ok": True, "target_ids": [], "reason": None}

    monkeypatch.setattr(chrome_cdp, "open_tabs", fake_open_tabs)
    live_budget.install(_budget(tmp_path, clock, per_source=1))

    with pytest.raises(live_budget.BudgetExhausted, match="ozon: 1/1"):
        asyncio.run(chrome_cdp.open_tabs(["https://www.ozon.ru/a", "https://www.ozon.ru/b"]))

    assert opened == []


@pytest.mark.req("R-LIVE-BUDGET")
def test_two_installs_share_one_ledger_file(
    tmp_path: Path, clock: FakeClock, client: httpx.Client, fake_http: list[str]
) -> None:
    path = tmp_path / "shared.json"

    live_budget.install(_budget(tmp_path, clock, ledger_path=path))
    client.send(httpx.Request("GET", "https://www.ozon.ru/one"))
    live_budget.uninstall()

    live_budget.install(_budget(tmp_path, clock, ledger_path=path))
    client.send(httpx.Request("GET", "https://card.wb.ru/two"))

    entries = json.loads(path.read_text(encoding="utf-8"))["entries"]
    assert [(entry["group"], entry["kind"]) for entry in entries] == [("ozon", "httpx"), ("wildberries", "httpx")]
    assert len(fake_http) == 2


@pytest.mark.req("R-LIVE-BUDGET")
@pytest.mark.parametrize(
    ("setting", "value"),
    [("TOTAL", "41"), ("PER_SOURCE", "9"), ("GAP_S", "2.999"), ("GAP_S", "nan"), ("GAP_S", "inf")],
)
@pytest.mark.parametrize("explicit", [True, False])
def test_install_never_weakens_live_limits(tmp_path, monkeypatch, setting, value, explicit):
    name = "LIVE_BUDGET_" + setting
    path = tmp_path / "ledger.json"
    monkeypatch.setenv("LIVE_BUDGET_LEDGER", str(path))
    monkeypatch.setenv(name, value)
    monkeypatch.setattr(live_budget, "_install_httpx", lambda *_: pytest.fail("limits must precede hooks"))
    with pytest.raises(ValueError, match=name):
        live_budget.install(live_budget.Budget.from_env() if explicit else None)
    assert live_budget.installed_budget() is None and not path.exists()


@pytest.mark.req("R-LIVE-BUDGET")
@pytest.mark.parametrize("limits", [(40, 8, 3), (7, 2, 4.5)])
def test_install_preserves_stricter_live_limits(tmp_path, monkeypatch, limits):
    monkeypatch.setenv("LIVE_BUDGET_LEDGER", str(tmp_path / "ledger.json"))
    for name, value in zip(("TOTAL", "PER_SOURCE", "GAP_S"), limits, strict=True):
        monkeypatch.setenv("LIVE_BUDGET_" + name, str(value))
    active = live_budget.install()
    assert (active.total, active.per_source, active.gap_s) == limits


@pytest.mark.req("R-LIVE-BUDGET")
def test_limits_and_ledger_path_come_from_the_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LIVE_BUDGET_TOTAL", "7")
    monkeypatch.setenv("LIVE_BUDGET_PER_SOURCE", "3")
    monkeypatch.setenv("LIVE_BUDGET_GAP_S", "1.5")
    monkeypatch.setenv("LIVE_BUDGET_LEDGER", str(tmp_path / "env.json"))

    budget = live_budget.Budget.from_env()

    assert (budget.total, budget.per_source, budget.gap_s) == (7, 3, 1.5)
    assert budget.ledger.path == tmp_path / "env.json"


def test_a_bad_environment_limit_fails_loudly(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LIVE_BUDGET_TOTAL", "forty")

    with pytest.raises(ValueError, match="LIVE_BUDGET_TOTAL"):
        live_budget.Budget.from_env()


@pytest.mark.req("R-LIVE-BUDGET")
def test_reset_archives_the_ledger_and_the_next_request_starts_a_new_run(
    tmp_path: Path, clock: FakeClock, client: httpx.Client, fake_http: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    import live_check

    ledger_path = tmp_path / ".live-budget.json"
    budget = _budget(tmp_path, clock, per_source=1, ledger_path=ledger_path)
    live_budget.install(budget)
    client.send(httpx.Request("GET", "https://www.ozon.ru/a"))
    with pytest.raises(live_budget.BudgetExhausted, match=r"live_check.py reset"):
        client.send(httpx.Request("GET", "https://www.ozon.ru/b"))
    before = ledger_path.read_bytes()

    clock.now += budget.gap_s
    assert live_check._reset(budget) == 0

    assert not ledger_path.exists()
    archived = list(tmp_path.glob(".live-budget-*.json"))
    assert len(archived) == 1
    assert archived[0].read_bytes() == before
    client.send(httpx.Request("GET", "https://www.ozon.ru/c"))
    assert [entry["url"] for entry in budget.ledger.load()] == ["https://www.ozon.ru/c"]
    assert "archived the previous run" in capsys.readouterr().out


@pytest.mark.req("R-LIVE-BUDGET")
@pytest.mark.parametrize(("gap", "required"), [(1.0, 3.0), (3.0, 3.0), (5.0, 5.0)])
def test_reset_waits_for_the_latest_booking_not_the_last_row(
    tmp_path: Path, clock: FakeClock, gap: float, required: float
) -> None:
    import live_check

    path = tmp_path / ".live-budget.json"
    budget = _budget(tmp_path, clock, gap_s=gap, ledger_path=path)
    budget.reserve("mock", "https://www.nix.ru/first")
    budget.reserve("mock", "https://www.nix.ru/queued")
    budget.reserve("mock", "https://www.ozon.ru/other")
    before = path.read_bytes()
    boundary = clock.now + gap + required
    clock.now = boundary - 0.001
    assert live_check._reset(budget) == 3
    assert path.read_bytes() == before
    assert not list(tmp_path.glob(".live-budget-*.json"))
    clock.now = boundary
    assert live_check._reset(budget) == 0
    assert not path.exists()
    assert [item.read_bytes() for item in tmp_path.glob(".live-budget-*.json")] == [before]


@pytest.mark.req("R-LIVE-BUDGET")
def test_reset_never_replaces_an_existing_archive(
    tmp_path: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    import live_check

    class FrozenDateTime(dt.datetime):
        @classmethod
        def now(cls, tz: dt.tzinfo | None = None) -> dt.datetime:
            return cls.fromtimestamp(clock.now, tz)

    monkeypatch.setattr(live_check, "dt", SimpleNamespace(datetime=FrozenDateTime, UTC=dt.UTC))
    path = tmp_path / ".live-budget.json"
    budget = _budget(tmp_path, clock, ledger_path=path)
    budget.reserve("mock", "https://www.nix.ru/first")
    clock.now += budget.gap_s
    before = path.read_bytes()
    stamp = FrozenDateTime.now(dt.UTC).strftime("%Y%m%dT%H%M%SZ")
    earlier = tmp_path / f".live-budget-{stamp}.json"
    earlier.write_bytes(b"older archive")
    result = live_check._reset(budget)
    assert earlier.read_bytes() == b"older archive"
    assert path.read_bytes() == before
    assert result == 4


@pytest.mark.req("R-LIVE-BUDGET")
def test_reset_archive_is_independent_when_removing_active_name_fails(
    tmp_path: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    import live_check

    path = tmp_path / ".live-budget.json"
    budget = _budget(tmp_path, clock, ledger_path=path)
    budget.reserve("mock", "https://www.nix.ru/first")
    clock.now += budget.gap_s
    before = path.read_bytes()
    unlink = Path.unlink

    def deny_active(target: Path, missing_ok: bool = False) -> None:
        if target == path:
            raise PermissionError("active ledger busy")
        unlink(target, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", deny_active)
    assert live_check._reset(budget) == 4
    (archive,) = tmp_path.glob(".live-budget-*.json")
    assert set(tmp_path.iterdir()) == {path, archive}
    assert path.read_bytes() == archive.read_bytes() == before
    path.write_bytes(b"later in-place update")
    assert archive.read_bytes() == before
    assert not archive.samefile(path)


@pytest.mark.req("R-LIVE-BUDGET")
@pytest.mark.parametrize("failure", ["fsync", "truncated", "unsupported"])
def test_reset_keeps_active_after_failed_archive_copy(
    tmp_path: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    import live_check

    path = tmp_path / ".live-budget.json"
    budget = _budget(tmp_path, clock, ledger_path=path)
    budget.reserve("mock", "https://www.nix.ru/first")
    clock.now += budget.gap_s
    before = path.read_bytes()

    def fail(*args: Any) -> None:
        raise OSError("archive storage unavailable")

    if failure == "unsupported":
        monkeypatch.setattr(Path, "hardlink_to", fail)
    elif failure == "truncated":
        monkeypatch.setattr(os, "fsync", lambda fd: os.ftruncate(fd, 0))
    else:
        monkeypatch.setattr(os, "fsync", fail)
    assert live_check._reset(budget) == 4
    assert list(tmp_path.iterdir()) == [path]
    assert path.read_bytes() == before


@pytest.mark.req("R-LIVE-BUDGET")
def test_reset_cli_honours_the_booking_lock(tmp_path: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch) -> None:
    import live_check

    path = tmp_path / ".live-budget.json"
    _budget(tmp_path, clock, ledger_path=path).reserve("mock", "https://www.nix.ru/first")
    before = path.read_bytes()
    lock = path.with_name(path.name + ".lock")
    lock.write_bytes(b"another operator")
    monkeypatch.setattr(live_budget, "LOCK_TIMEOUT_S", 0.0)
    monkeypatch.setenv("LIVE_BUDGET_LEDGER", str(path))
    assert live_check.main(["reset"]) == 3
    assert lock.read_bytes() == b"another operator"
    assert path.read_bytes() == before
    assert not list(tmp_path.glob(".live-budget-*.json"))


@pytest.mark.req("R-LIVE-BUDGET")
@pytest.mark.req("R-LIVE-PAUSE")
@pytest.mark.parametrize(
    ("entry", "pauses"),
    [
        ({"group": "nix"}, {}),
        ({"group": "nix", "t": True}, {}),
        ({"group": "nix", "t": float("nan")}, {}),
        ({"group": "nix", "t": "10"}, {}),
        ({"t": 100}, {}),
        ({"group": "nix", "t": 100}, {"nix": {"until": float("nan")}}),
        ({"group": "nix", "t": 100}, {"nix": {}}),
    ],
)
def test_reset_keeps_uncertain_ledger_or_pauses(
    tmp_path: Path, clock: FakeClock, entry: dict[str, Any], pauses: dict[str, Any]
) -> None:
    import live_check

    budget = _budget(tmp_path, clock)
    budget.ledger.save([entry])
    budget.ledger.save_pauses(pauses)
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    assert live_check._reset(budget) == 4
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before


# A second process that books into the same ledger file: it announces itself,
# waits for the start signal and then books its own entries.
_BOOK_SNIPPET = """
import os
import sys
import time

sys.path.insert(0, os.environ["LIVE_BUDGET_SCRIPTS"])
import live_budget

# One ready file per child: two appends to one file are not atomic on Windows.
with open(os.environ["LIVE_BUDGET_READY"] + "." + str(os.getpid()), "w", encoding="utf-8") as stream:
    stream.write("ready\\n")

signal = os.environ["LIVE_BUDGET_SIGNAL"]
deadline = time.time() + 60
while not os.path.exists(signal):
    if time.time() > deadline:
        raise SystemExit("the start signal never arrived")
    time.sleep(0.01)

budget = live_budget.Budget.from_env()
for index in range(int(os.environ["LIVE_BUDGET_ENTRIES"])):
    budget.reserve_sync("httpx", "https://www.ozon.ru/item/" + str(index))
"""


def test_two_processes_share_one_ledger_without_losing_bookings(tmp_path: Path) -> None:
    """Two live runs in parallel must not overwrite each other's bookings.

    ``pytest -m live`` and ``scripts/live_check.py`` are separate processes
    with one ledger file between them: without a lock around the
    read-check-append-save, the second save drops the first one's entries.
    """
    script = tmp_path / "book.py"
    script.write_text(_BOOK_SNIPPET, encoding="utf-8")
    ledger = tmp_path / "live-budget.json"
    ready = tmp_path / "ready"
    signal = tmp_path / "go"
    env = dict(os.environ)
    env.update(
        {
            "LIVE_BUDGET_SCRIPTS": str(Path(__file__).parent),
            "LIVE_BUDGET_LEDGER": str(ledger),
            "LIVE_BUDGET_TOTAL": "100",
            "LIVE_BUDGET_PER_SOURCE": "100",
            "LIVE_BUDGET_GAP_S": "0.001",
            "LIVE_BUDGET_ENTRIES": "10",
            "LIVE_BUDGET_READY": str(ready),
            "LIVE_BUDGET_SIGNAL": str(signal),
        }
    )
    log_path = tmp_path / "children.log"
    with log_path.open("w", encoding="utf-8") as log:
        procs = [
            subprocess.Popen([sys.executable, str(script)], env=env, stdout=log, stderr=subprocess.STDOUT)
            for _ in range(2)
        ]
        try:
            deadline = time.time() + 60
            while len(list(tmp_path.glob(ready.name + ".*"))) < 2:
                assert time.time() < deadline, "the booking processes never reached the barrier"
                time.sleep(0.05)
            signal.write_text("go", encoding="utf-8")
            for proc in procs:
                proc.wait(timeout=60)
        finally:
            for proc in procs:
                if proc.poll() is None:
                    proc.kill()

    output = log_path.read_text(encoding="utf-8")
    assert [proc.returncode for proc in procs] == [0, 0], output
    entries = json.loads(ledger.read_text(encoding="utf-8"))["entries"]
    assert len(entries) == 20
    assert not ledger.with_name(ledger.name + ".lock").exists()


def test_a_ledger_locked_by_another_run_is_not_written_over(
    tmp_path: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lock file is honoured: a second run waits instead of overwriting."""
    ledger = tmp_path / "live-budget.json"
    lock = ledger.with_name(ledger.name + ".lock")
    lock.write_text("4242\n", encoding="utf-8")
    monkeypatch.setattr(live_budget, "LOCK_TIMEOUT_S", 0.2)
    budget = _budget(tmp_path, clock, ledger_path=ledger)

    with pytest.raises(live_budget.BudgetExhausted, match="locked by another run"):
        budget.reserve("httpx", "https://www.ozon.ru/one")

    assert not ledger.exists()
    assert lock.exists()


def test_an_abandoned_lock_file_does_not_stop_the_run(
    tmp_path: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lock older than a minute belongs to a process that died."""
    ledger = tmp_path / "live-budget.json"
    lock = ledger.with_name(ledger.name + ".lock")
    lock.write_text("4242\n", encoding="utf-8")
    stale = time.time() - live_budget.LOCK_STALE_S - 1
    os.utime(lock, (stale, stale))
    budget = _budget(tmp_path, clock, ledger_path=ledger)

    budget.reserve("httpx", "https://www.ozon.ru/one")

    assert len(budget.ledger.load()) == 1
    assert not lock.exists()


@pytest.mark.req("R-LIVE-BUDGET")
@pytest.mark.parametrize("denied", [True, False], ids=["denied", "still-present"])
def test_stale_lock_cleanup_cannot_spin(monkeypatch: pytest.MonkeyPatch, denied: bool) -> None:
    """A denied cleanup or stale lock still present after cleanup cannot restart the deadline."""
    ledger = Path("live-budget.json")
    lock = ledger.with_name(ledger.name + ".lock")
    attempts: list[Path] = []

    def busy(path: Path, flags: int) -> None:
        assert path == lock
        raise FileExistsError

    def cleanup(path: Path) -> None:
        attempts.append(path)
        assert attempts == [lock], "retried stale lock removal after deadline"
        if denied:
            raise PermissionError("read-only ledger directory")

    fs = SimpleNamespace(open=busy, unlink=cleanup, O_CREAT=os.O_CREAT, O_EXCL=os.O_EXCL, O_WRONLY=os.O_WRONLY)
    monkeypatch.setattr(live_budget, "os", fs)
    monkeypatch.setattr(live_budget, "_lock_is_stale", lambda path: True)
    monkeypatch.setattr(live_budget, "LOCK_TIMEOUT_S", 0.0)
    with (
        pytest.raises(live_budget.BudgetExhausted, match="PermissionError" if denied else "locked by another run"),
        live_budget._ledger_lock(ledger),
    ):
        pytest.fail("entered the critical section without owning the lock")
    assert attempts == [lock]


@pytest.mark.req("R-LIVE-BUDGET")
def test_a_lock_file_another_process_is_deleting_is_waited_out(
    tmp_path: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CI, windows-latest py3.13, 2026-11-17: while another process deletes the lock file,
    Windows answers the exclusive create with PermissionError, not FileExistsError.
    That is a busy lock to wait out, not a crash of the run."""
    ledger = tmp_path / "live-budget.json"
    real_open = os.open
    lock_opens: list[str] = []

    def deleting_elsewhere(path, flags, *args):
        if str(path).endswith(".lock"):
            lock_opens.append(str(path))
            if len(lock_opens) == 1:
                raise PermissionError(13, "Permission denied", str(path))
        return real_open(path, flags, *args)

    monkeypatch.setattr(live_budget.os, "open", deleting_elsewhere)
    monkeypatch.setattr(live_budget, "LOCK_RETRY_S", 0)
    budget = _budget(tmp_path, clock, ledger_path=ledger)

    budget.reserve("httpx", "https://www.ozon.ru/one")

    assert len(budget.ledger.load()) == 1
    assert len(lock_opens) == 2


@pytest.mark.req("R-LIVE-BUDGET")
def test_a_lock_file_that_cannot_be_created_stops_the_run_after_the_wait(
    tmp_path: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A PermissionError that never clears is bounded by the same wait and named in the refusal."""
    ledger = tmp_path / "live-budget.json"
    real_open = os.open

    def never(path, flags, *args):
        if str(path).endswith(".lock"):
            raise PermissionError(13, "Permission denied", str(path))
        return real_open(path, flags, *args)

    monkeypatch.setattr(live_budget.os, "open", never)
    monkeypatch.setattr(live_budget, "LOCK_TIMEOUT_S", 0.2)
    budget = _budget(tmp_path, clock, ledger_path=ledger)

    with pytest.raises(live_budget.BudgetExhausted, match="PermissionError"):
        budget.reserve("httpx", "https://www.ozon.ru/one")

    assert not ledger.exists()


@pytest.mark.req("R-LIVE-BUDGET")
def test_a_raw_cdp_popup_is_booked_before_it_opens(
    tmp_path: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review #195 P2: the raw popup opens with ``opener._send(window.open)``,
    past the ``_RawCdpPage.evaluate`` hook, so its page load was never counted.
    Connectors import ``open_owned_popup`` by name; it delegates at call time to
    ``_raw_owned_popup``, which the budget wraps."""
    import contextlib

    from mcp_core.transport import chrome_cdp

    opened: list[str] = []

    @contextlib.asynccontextmanager
    async def fake_raw_owned_popup(opener: Any, url: str, *, allowed_hosts: Any) -> Any:
        opened.append(url)
        yield "popup"

    monkeypatch.setattr(chrome_cdp, "_raw_owned_popup", fake_raw_owned_popup)
    live_budget.install(_budget(tmp_path, clock))

    async def run() -> None:
        async with chrome_cdp.open_owned_popup(object(), url, allowed_hosts={"aliexpress.ru"}) as page:
            assert page == "popup"

    url = "https://aliexpress.ru/item/100500612345.html"
    asyncio.run(run())

    assert opened == [url]
    entries = live_budget.Ledger(tmp_path / "live-budget.json").load()
    assert [(entry["group"], entry["kind"], entry["url"]) for entry in entries] == [
        ("aliexpress", "chrome-popup(raw)", url)
    ]


@pytest.mark.req("R-LIVE-BUDGET")
def test_a_refused_run_opens_no_raw_popup(tmp_path: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch) -> None:
    import contextlib

    from mcp_core.transport import chrome_cdp

    opened: list[str] = []

    @contextlib.asynccontextmanager
    async def fake_raw_owned_popup(opener: Any, url: str, *, allowed_hosts: Any) -> Any:
        opened.append(url)
        yield "popup"

    monkeypatch.setattr(chrome_cdp, "_raw_owned_popup", fake_raw_owned_popup)
    live_budget.install(_budget(tmp_path, clock, total=0))

    async def run() -> None:
        async with chrome_cdp.open_owned_popup(
            object(), "https://aliexpress.ru/item/1.html", allowed_hosts={"aliexpress.ru"}
        ):
            pass

    with pytest.raises(live_budget.BudgetExhausted):
        asyncio.run(run())
    assert opened == []


# START_BLOCK_PAUSE_TESTS


def _seed_pause(ledger_path: Path, group: str, until: float, *, code: str = "rate_limited") -> None:
    """The pause file next to the ledger, as an earlier run of live_check.py left it."""
    path = ledger_path.with_name(f"{ledger_path.stem}-pauses{ledger_path.suffix}")
    pause = {
        "until": until,
        "until_utc": "2026-11-17 16:51:36",
        "since_utc": "2026-11-17 16:31:36",
        "code": code,
        "retry_after_s": 1200.0,
    }
    path.write_text(json.dumps({"pauses": {group: pause}}), encoding="utf-8")


@pytest.mark.req("R-LIVE-PAUSE")
def test_a_marketplace_pause_refuses_requests_there_until_it_ends(
    tmp_path: Path, clock: FakeClock, client: httpx.Client, fake_http: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    """A rerun 17 minutes after a 1200 s retry_after went out anyway (2026-11-17); the budget now says no."""
    budget = _budget(tmp_path, clock)
    _seed_pause(budget.ledger.path, "megamarket", clock.now + 1200)
    live_budget.install(budget)

    with pytest.raises(live_budget.BudgetExhausted, match=r"no request before 2026-11-17 16:51:36 UTC") as refused:
        client.send(httpx.Request("GET", "https://megamarket.ru/catalog/?q=1"))
    assert type(refused.value).__name__ == "PauseActive"
    client.send(httpx.Request("GET", "https://www.ozon.ru/one"))
    assert fake_http == ["https://www.ozon.ru/one"]
    assert budget.paused == ["megamarket"]
    assert budget.refused == []
    assert "[refused] megamarket httpx https://megamarket.ru/" in capsys.readouterr().err

    clock.now += 1200
    client.send(httpx.Request("GET", "https://megamarket.ru/catalog/?q=2"))
    assert fake_http[-1] == "https://megamarket.ru/catalog/?q=2"
    assert [entry["group"] for entry in budget.ledger.load()] == ["ozon", "megamarket"]


@pytest.mark.req("R-LIVE-PAUSE", "R-LIVE-BUDGET")
@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("pause_s", [3, 45])
def test_pause_added_during_wait_prevents_dispatch_but_keeps_the_booking(tmp_path, clock, asynchronous, pause_s):
    other = _budget(tmp_path, clock)
    sent = []

    def interrupted_wait(seconds):
        other.note_pause("ozon", pause_s, "rate_limited")
        clock.sleep(seconds)

    async def interrupted_async(seconds):
        interrupted_wait(seconds)

    def send(request):
        sent.append(str(request.url))
        return httpx.Response(200)

    url = "https://www.ozon.ru/product/1"
    meter = live_budget.Budget(
        40, 8, 3, other.ledger, clock=clock, sleep_sync=interrupted_wait, sleep_async=interrupted_async
    )
    meter.reserve("mock", url)
    live_budget.install(meter)

    async def request_async():
        async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:
            await client.get(url)

    def request():
        if asynchronous:
            asyncio.run(request_async())
        else:
            with httpx.Client(transport=httpx.MockTransport(send)) as client:
                client.get(url)

    if pause_s > meter.gap_s:
        with pytest.raises(live_budget.PauseActive, match="rate_limited"):
            request()
        assert not sent and meter.paused == ["ozon"] and not meter.refused
    else:
        request()
        assert sent == [url] and not meter.paused
    assert clock.sleeps == [3] and len(meter.ledger.load()) == 2


@pytest.mark.req("R-LIVE-PAUSE")
def test_a_noted_pause_outlives_reset_and_binds_the_next_run(
    tmp_path: Path, clock: FakeClock, client: httpx.Client, fake_http: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    import live_check

    ledger_path = tmp_path / ".live-budget.json"
    first = _budget(tmp_path, clock, ledger_path=ledger_path)
    live_budget.install(first)
    client.send(httpx.Request("GET", "https://www.lamoda.ru/catalogsearch/result/?q=1"))
    first.note_pause("lamoda", 1200.0, "transport_down")
    first.note_pause("lamoda", 30.0, "rate_limited")  # a shorter pause never cuts a longer one
    first.note_pause("ozon", float("inf"), "rate_limited")  # no end is no pause the budget can keep

    clock.now += first.gap_s
    assert live_check._reset(first) == 0
    out = capsys.readouterr().out
    assert "paused by the marketplace: lamoda answered transport_down; no request before" in out
    assert "ozon" not in out
    live_budget.uninstall()

    second = _budget(tmp_path, clock, ledger_path=ledger_path)
    live_budget.install(second)
    clock.now += 1199 - first.gap_s
    with pytest.raises(live_budget.PauseActive, match=r"lamoda answered transport_down with retry_after_s 1200\.0"):
        client.send(httpx.Request("GET", "https://www.lamoda.ru/c/1"))
    clock.now += 1
    client.send(httpx.Request("GET", "https://www.lamoda.ru/c/2"))
    assert fake_http == ["https://www.lamoda.ru/catalogsearch/result/?q=1", "https://www.lamoda.ru/c/2"]


@pytest.mark.req("R-LIVE-PAUSE.deadline")
@pytest.mark.parametrize(
    ("delay", "until"),
    [(2.5, 1002.5), (10**12, 10**12 + 1000), (1e300, int(1e300) + 1000), (10**400, 10**400 + 1000)],
    ids=["fractional", "outside-calendar", "large-float", "large-int"],
)
def test_pause_deadline(tmp_path: Path, clock: FakeClock, capsys: pytest.CaptureFixture[str], delay, until) -> None:
    import live_check

    url = "https://www.nix.ru/item"
    first = _budget(tmp_path, clock)
    clock.now -= first.gap_s
    first.reserve("mock", url)
    clock.now += first.gap_s
    live_check._note_pauses(first, 0, {"error": "rate_limited", "retry_after_s": delay})
    reopened = _budget(tmp_path, clock)
    reopened.note_pause("nix", 1, "timeout")
    assert live_check._reset(reopened) == 0
    end = "1970-01-01 00:16:42.5" if delay == 2.5 else f"Unix timestamp {until} s"
    notice = f"no request before {end} UTC"
    assert f"nix answered rate_limited; {notice}" in capsys.readouterr().out

    later = _budget(tmp_path, clock)
    clock.now = until - 1
    pause = later.pause("nix")
    assert pause is not None and pause["retry_after_s"] == delay and pause["until"] == until
    with pytest.raises(live_budget.PauseActive) as refused:
        later.reserve("mock", url)
    assert notice in str(refused.value) and not later.ledger.load()
    clock.now = until
    assert later.pause("nix") is None
    assert later.reserve("mock", url) == 0


@pytest.mark.req("R-LIVE-PAUSE.direct")
def test_direct_pause_filters_invalid_delays(tmp_path: Path, clock: FakeClock) -> None:
    budget = _budget(tmp_path, clock)
    for invalid in (0, -1, float("nan"), float("inf"), True, "1"):
        budget.note_pause("nix", invalid, "timeout")
        assert not budget.ledger.load_pauses()


@pytest.mark.req("R-LIVE-PAUSE.deadline")
def test_pause_deadline_cannot_round_down_to_now(tmp_path: Path, clock: FakeClock) -> None:
    _budget(tmp_path, clock).note_pause("nix", 1e-20, "rate_limited")
    with pytest.raises(live_budget.PauseActive):
        _budget(tmp_path, clock).reserve("mock", "https://www.nix.ru/item")


@pytest.mark.req("R-LIVE-PAUSE")
@pytest.mark.parametrize(
    "payload,expected",
    [
        ({"error": "rate_limited", "status_code": 429, "retry_after_s": 1200}, ("rate_limited", 1200.0)),
        ({"error": "transport_down", "retry_after_s": 30.5}, ("transport_down", 30.5)),
        ({"retry_after_s": 5}, ("error", 5.0)),
        ({"error": "rate_limited", "retry_after_s": 0}, None),
        ({"error": "rate_limited", "retry_after_s": -1}, None),
        ({"error": "rate_limited", "retry_after_s": float("inf")}, None),
        ({"error": "rate_limited", "retry_after_s": float("nan")}, None),
        ({"error": "rate_limited", "retry_after_s": True}, None),
        ({"error": "rate_limited", "retry_after_s": "1200"}, None),
        ({"error": "rate_limited"}, None),
        ([{"retry_after_s": 5}], None),
        (None, None),
    ],
)
def test_retry_after_reads_only_a_positive_finite_pause(payload: Any, expected: Any) -> None:
    assert live_budget.retry_after(payload) == expected


@pytest.mark.req("R-LIVE-BUDGET")
def test_reset_archives_empty_entries_ledger(tmp_path: Path, clock: FakeClock) -> None:
    """An existing ledger file with an empty entries list resets cleanly instead of failing on max()."""
    import live_check

    path = tmp_path / ".live-budget.json"
    budget = _budget(tmp_path, clock, ledger_path=path)
    budget.ledger.save([])
    before = path.read_bytes()

    assert live_check._reset(budget) == 0
    assert not path.exists()
    archived = list(tmp_path.glob(".live-budget-*.json"))
    assert len(archived) == 1 and archived[0].read_bytes() == before


@pytest.mark.req("R-LIVE-BUDGET")
def test_reset_parses_single_snapshot_without_double_read_toctou(
    tmp_path: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_reset validates entries parsed directly from the single snapshot bytes, never re-reading via ledger.load."""
    import live_check

    path = tmp_path / ".live-budget.json"
    budget = _budget(tmp_path, clock, ledger_path=path)
    budget.reserve("mock", "https://www.nix.ru/first")
    clock.now += budget.gap_s
    before = path.read_bytes()

    def forbid_second_read() -> list[dict[str, Any]]:
        raise AssertionError("double-read TOCTOU: _reset must parse the already-read snapshot bytes")

    monkeypatch.setattr(budget.ledger, "load", forbid_second_read)

    assert live_check._reset(budget) == 0
    assert not path.exists()
    archived = list(tmp_path.glob(".live-budget-*.json"))
    assert len(archived) == 1 and archived[0].read_bytes() == before


@pytest.mark.req("R-LIVE-BUDGET")
def test_archive_snapshot_tolerates_missing_stage_in_finally(
    tmp_path: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Missing staging file during finally cleanup must not mask an OSError with FileNotFoundError."""
    import live_check

    path = tmp_path / ".live-budget.json"
    budget = _budget(tmp_path, clock, ledger_path=path)
    budget.reserve("mock", "https://www.nix.ru/first")
    clock.now += budget.gap_s
    original = path.lstat()
    snapshot = path.read_bytes()
    archived = tmp_path / ".live-budget-20261216T000000Z.json"

    def vanish_then_fail(self: Path, target: Path) -> None:
        target.unlink()
        raise PermissionError("simulated hardlink failure after stage vanished")

    monkeypatch.setattr(Path, "hardlink_to", vanish_then_fail)

    with pytest.raises(PermissionError, match="simulated hardlink failure"):
        live_check._archive_snapshot(path, archived, original, snapshot)


# END_BLOCK_PAUSE_TESTS
