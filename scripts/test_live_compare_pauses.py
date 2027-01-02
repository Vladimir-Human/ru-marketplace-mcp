"""A compare call must publish and consume each marketplace pause independently.

START_MODULE_CONTRACT
PURPOSE: Check group attribution from one operator call through another ledger reader and a phase C plan.
SCOPE: Local temporary ledgers, fake tools, controlled clocks; no preflight, browser or live connection.
DEPENDS: live_check, live_budget, live_audit, test_live_audit fixtures, pytest, stdlib.
LINKS: M-LIVE-CHECK, M-LIVE-AUDIT, R-LIVE-PAUSE, R-LIVE-PAUSE.audit, R-LIVE-AUDIT.runner.
KEYWORDS: retry_after_s, timeout, source_paused, fresh ledger.
START_MODULE_MAP
  test_compare_call_*: Only newly booked groups, including mapped group names, inherit their own pauses.
  test_phase_c_*: Consult the ledger before spending, keep original plan and remaining sources intact.
  test_phase_c_preserves_and_replays_long_pauses: Match checkpoint and ledger expiry, including huge delays.
  test_phase_c_replays_timed_errors_*: Distinguish timed errors from untimed timeouts and cycle-long refusals.
END_MODULE_MAP
END_MODULE_CONTRACT
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import live_audit
import live_budget
import live_check
from test_live_audit import PausedSourceSession, inputs


# START_BLOCK_CALL
@pytest.mark.req("R-LIVE-PAUSE")
@pytest.mark.parametrize("raised", [False, True])
@pytest.mark.parametrize(
    ("source", "group", "host"),
    [
        ("lamoda", "lamoda", "www.lamoda.ru"),
        ("yandex_market", "yandex", "market.yandex.ru"),
        ("detsky_mir", "detmir", "detmir.ru"),
    ],
)
async def test_compare_call_keeps_only_its_own_booked_pauses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str, group: str, host: str, raised: bool
) -> None:
    path = tmp_path / "ledger.json"
    first = live_budget.Budget(40, 8, 3, live_budget.Ledger(path), clock=lambda: 1000.0)
    monkeypatch.setattr(live_budget, "_installation", live_budget._Installation(first, []))
    first.reserve("earlier", "https://megamarket.ru/")
    url = f"https://{host}/"
    answer = {
        "complete": False,
        "source_outcomes": [
            {"source": source, "status": "blocked", "error_code": "rate_limited", "retry_after_s": 60},
            {"source": "ozon", "status": "ok"},
            {"source": "megamarket", "retry_after_s": 900},
            {"source": source, "retry_after_s": 5},
            {"source": "ozon", "retry_after_s": True},
            {"source": group, "retry_after_s": "100"},
            {"source": [source], "retry_after_s": 900},
            None,
        ],
    }

    async def compare_prices() -> Any:
        first.reserve("fake", "https://www.ozon.ru/")
        first.reserve("fake", url)
        if raised:
            raise RuntimeError(json.dumps(answer))
        return answer

    tools = ModuleType("local_compare")
    monkeypatch.setattr(tools, "compare_prices", compare_prices, raising=False)
    monkeypatch.setitem(sys.modules, tools.__name__, tools)
    call = live_check._call_tool(tools.__name__, "compare_prices", {})
    if raised:
        with pytest.raises(RuntimeError, match="rate_limited"):
            await call
    else:
        assert await call is answer

    now = 1004.0
    later = live_budget.Budget(40, 8, 3, live_budget.Ledger(path), clock=lambda: now)
    pause = later.pause(group)
    assert pause is not None and pause["code"] == "rate_limited" and pause["until"] == 1060
    assert set(later.ledger.load_pauses()) == {group}
    with pytest.raises(live_budget.PauseActive):
        later.reserve("fake", url)
    assert len(later.ledger.load()) == 3
    assert later.reserve("fake", "https://www.ozon.ru/") == 0
    now = 1060.0
    assert later.reserve("fake", url) == 0


# END_BLOCK_CALL


# START_BLOCK_PLAN
@pytest.mark.req("R-LIVE-PAUSE", "R-LIVE-AUDIT.runner")
@pytest.mark.parametrize(
    ("source", "group", "bookings", "all_paused"),
    [("lamoda", "lamoda", 7, False), ("lamoda", "lamoda", 0, True), ("yandex_market", "yandex", 0, False)],
)
async def test_phase_c_reads_active_ledger_groups_before_forecast(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str, group: str, bookings: int, all_paused: bool
) -> None:
    cases, ids = inputs(live_audit)
    monkeypatch.setattr(live_audit, "REPO_ROOT", tmp_path)

    async def hidden() -> bool:
        return True

    monkeypatch.setattr(live_audit, "_window_hidden", hidden)
    path = tmp_path / "ledger.json"
    earlier = live_budget.Budget(40, 8, 3, live_budget.Ledger(path), clock=lambda: 1000.0)
    for _ in range(bookings):
        earlier.reserve("earlier", "https://www.lamoda.ru/")
    earlier.note_pause(group, 60, "rate_limited")
    earlier.note_pause("ozon", 60 if all_paused else 4, "rate_limited")
    later = live_budget.Budget(40, 8, 3, live_budget.Ledger(path), clock=lambda: 1004.0)
    session = PausedSourceSession(later)
    plan = live_audit.plan_run(cases, ids, {}, "C", 1)[0]
    names = ["ozon", source]
    call = {**plan, "args": {**plan["args"], "sources": names}, "costs": {"ozon": 1, group: 1}}
    original = json.dumps(call)
    (row,) = await live_audit.execute_plan([call], session, later, cases, tmp_path, "C", previous=[])
    expected = sorted(names) if all_paused else [source]
    assert json.dumps(call) == original
    assert row["dropped_sources"] == expected
    assert row["args"]["sources"] == ([] if all_paused else ["ozon"])
    assert row["requests"] == (0 if all_paused else 1)
    assert len(later.ledger.load()) == bookings + row["requests"]
    if all_paused:
        assert row["state"] == "skipped" and row["error_code"] == "source_paused" and not session.calls
    else:
        assert row["state"] == "healthy"
        assert session.calls == [("compare_prices", {**call["args"], "sources": ["ozon"]})]
    saved = json.loads((tmp_path / "audit.json").read_text(encoding="utf-8"))["calls"]
    assert saved[0]["dropped_sources"] == expected


@pytest.mark.req("R-LIVE-PAUSE.audit", "R-LIVE-AUDIT.runner")
@pytest.mark.parametrize("delay", [1e300, 10**400], ids=["large-float", "large-int"])
async def test_phase_c_preserves_and_replays_long_pauses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, delay: int | float
) -> None:
    cases, ids = inputs(live_audit)
    monkeypatch.setattr(live_audit, "REPO_ROOT", tmp_path)
    now: int | float = 1000.0

    def clock() -> int | float:
        return now

    async def hidden() -> bool:
        return True

    monkeypatch.setattr(live_audit, "time", SimpleNamespace(time=clock, monotonic=lambda: 0.0))
    monkeypatch.setattr(live_audit, "_window_hidden", hidden)

    class RefusalSession(PausedSourceSession):
        async def call_tool(self, tool: str, arguments: dict[str, Any]) -> Any:
            reply = await super().call_tool(tool, arguments)
            reply.structured_content["source_outcomes"] = [
                {"source": "ozon", "error_code": "rate_limited", "retry_after_s": delay}
            ]
            return reply

    plan = live_audit.plan_run(cases, ids, {}, "C", 1)[0]
    call = {**plan, "args": {**plan["args"], "sources": ["ozon"]}, "costs": {"ozon": 1}}
    first = live_budget.Budget(40, 8, 3, live_budget.Ledger(tmp_path / "first.json"), clock=clock)
    await live_audit.execute_plan([call], RefusalSession(first), first, cases, tmp_path / "run", "C")
    until = 1000 + int(delay)
    assert first.ledger.load_pauses()["ozon"]["until"] == until

    # A fresh ledger cannot mask an early expiry in the replayed audit row.
    previous = json.loads((tmp_path / "run" / "audit.json").read_text(encoding="utf-8"))["calls"]
    later = live_budget.Budget(40, 8, 3, live_budget.Ledger(tmp_path / "next.json"), clock=clock)
    session = PausedSourceSession(later)
    now = until - 1
    (blocked,) = await live_audit.execute_plan(
        [call], session, later, cases, tmp_path / "blocked", "C", previous=previous
    )
    assert blocked["error_code"] == "source_paused" and not session.calls and not later.ledger.load()
    now = until
    (allowed,) = await live_audit.execute_plan(
        [call], session, later, cases, tmp_path / "expiry", "C", previous=previous
    )
    assert allowed["requests"] == 1 and session.calls == [("compare_prices", call["args"])]


@pytest.mark.req("R-LIVE-PAUSE.audit", "R-LIVE-AUDIT.runner")
@pytest.mark.parametrize(
    ("now", "dropped"),
    [
        (1002.25, ["citilink", "megamarket", "ozon", "wildberries"]),
        (1002.5, ["citilink", "megamarket", "wildberries"]),
        (1003.0, ["megamarket", "wildberries"]),
    ],
)
async def test_phase_c_replays_timed_errors_without_inventing_timeout_delays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, now: float, dropped: list[str]
) -> None:
    """Only the saved comparison can protect these sources when the next run uses a fresh ledger."""
    cases, ids = inputs(live_audit)
    monkeypatch.setattr(live_audit, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(live_audit, "time", SimpleNamespace(time=lambda: now, monotonic=lambda: 0.0))

    async def unobserved() -> None:
        return None

    monkeypatch.setattr(live_audit, "_window_hidden", unobserved)
    outcomes = [
        {"source": "ozon", "status": "timeout", "error_code": "timeout", "retry_after_s": 2.5},
        {"source": "citilink", "status": "error", "error_code": "auth_missing", "retry_after_s": 3},
        {"source": "lamoda", "status": "timeout", "error_code": "timeout"},
        {"source": "avito", "status": "timeout", "error_code": "timeout", "retry_after_s": True},
        {"source": "megamarket", "status": "blocked", "error_code": "challenge_required", "retry_after_s": 1},
        {"source": "wildberries", "status": "blocked", "error_code": "rate_limited"},
    ]
    previous = {
        "source": "compare",
        "tool": "compare_prices",
        "finished_epoch": 1000.0,
        "result": {"source_outcomes": outcomes},
    }
    plan = live_audit.plan_run(cases, ids, {}, "C", 1)[0]
    names = [outcome["source"] for outcome in outcomes]
    args = {**plan["args"], "sources": names}
    call = {**plan, "args": args, "costs": {name: plan["costs"][name] for name in names}}
    budget = live_budget.Budget(40, 8, 3, live_budget.Ledger(tmp_path / "fresh.json"), clock=lambda: now)
    session = PausedSourceSession(budget)
    (row,) = await live_audit.execute_plan([call], session, budget, cases, tmp_path, "C", previous=[previous])
    remaining = [name for name in names if name not in dropped]
    assert row["dropped_sources"] == dropped
    assert session.calls == [("compare_prices", {**args, "sources": remaining})]
    assert row["requests"] == len(budget.ledger.load()) == len(remaining)


@pytest.mark.req("R-LIVE-PAUSE", "R-LIVE-AUDIT.runner")
def test_audit_keeps_the_comparison_code_for_the_correct_ledger_group(tmp_path: Path) -> None:
    budget = live_budget.Budget(40, 8, 3, live_budget.Ledger(tmp_path / "ledger.json"), clock=lambda: 1000.0)
    outcomes = [
        {"source": "yandex_market", "error_code": "rate_limited", "retry_after_s": 35},
        {"source": "lamoda", "error_code": "unrecognized detail", "retry_after_s": 62},
    ]
    row = {"source": "compare", "result": {"source_outcomes": outcomes}}
    live_audit._note_site_pauses(row, budget, live_audit.load_cases())
    pauses = budget.ledger.load_pauses()
    assert set(pauses) == {"yandex", "lamoda"}
    assert pauses["yandex"]["code"] == "rate_limited" and pauses["yandex"]["until"] == 1035
    assert pauses["lamoda"]["code"] == "error" and pauses["lamoda"]["until"] == 1062
    assert all("error" not in reply for reply in outcomes)


# END_BLOCK_PLAN
