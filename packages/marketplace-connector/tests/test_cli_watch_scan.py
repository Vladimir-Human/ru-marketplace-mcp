"""One-shot watchlist checks for external schedulers. Exercise real CLI parsing and SQLite.

START_MODULE_CONTRACT
PURPOSE: Make the scan callable with a local database and validate scheduler errors without echoing inputs.
SCOPE: Public CLI help and local handler; no schedule, notification or marketplace traffic.
DEPENDS: marketplace_connector.cli_watch_scan; compare_connector.server, isolation and watch_scan; mcp_core.errors, pacing, watchlist; pytest.
LINKS: M-CLI-WATCH-SCAN; R-GROCERY-WATCH.cli; R-GROCERY-WATCH.coverage; R-OFFER-FRESHNESS.verification.
KEYWORDS: one-shot, cooldown restart, typed refusal, retry deadline.
END_MODULE_CONTRACT
START_MODULE_MAP
  test_*: Help, no-storage default, bounded arguments and a real METRO capture.
  test_cli_retains_card_retry_after_*: Timed pauses survive a fresh process and expire without confirmation.
END_MODULE_MAP
"""

import json
from pathlib import Path

import pytest
from mcp_core.watchlist import add_watch


@pytest.fixture
def handler(monkeypatch):
    from compare_connector import server
    from compare_connector.watch_scan import run_watchlist_scan
    from marketplace_connector.cli_watch_scan import run_watch_scan_cli

    for name in ("MCP_PRICE_HISTORY_DB", "MARKETPLACE_PRICE_HISTORY_DB", "MCP_PRICE_HISTORY", "COMPARE_EUR_RUB_RATE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("MARKETPLACE_SOURCES", "metro,compare")
    monkeypatch.setenv("COMPARE_AUTO_CBR_FX", "0")
    # The unified registry exposes the same handler after integration. Exercise that exact function here.
    monkeypatch.setattr(server, "run_watchlist_scan", run_watchlist_scan, raising=False)
    return run_watch_scan_cli


@pytest.mark.req("R-GROCERY-WATCH.cli")
@pytest.mark.parametrize("args", [["--help"], ["watchlist", "--help"]])
def test_help_points_to_the_one_shot_watch_check(args, capsys):
    from marketplace_connector import cli

    assert cli.main(args) == 0
    output = capsys.readouterr()
    assert "marketplace-mcp watchlist check" in " ".join(output.out.split())
    assert not output.err


@pytest.mark.req("R-GROCERY-WATCH.cli")
def test_watchlist_check_help_explains_partial_batches_via_the_public_cli(capsys):
    from marketplace_connector import cli

    assert cli.main(["watchlist", "check", "--help"]) == 0
    output = capsys.readouterr()
    text = " ".join(output.out.split())
    assert "--watch-id" in text and "--options" in text
    assert "one batch" in text and "exit 1" in text
    assert "next_after_watch_id" in text and "after_watch_id" in text.split("next_after_watch_id", 1)[1]
    assert not output.err


@pytest.mark.req("R-GROCERY-WATCH.cli", "R-STDOUT")
def test_help_and_disabled_storage_are_safe_for_an_external_scheduler(handler, capsys):
    out, err, code = handler(["--help"])
    assert not err and code == 0 and "marketplace-mcp watchlist check" in out and "--watch-id" in out
    out, err, code = handler(["--json"])
    payload = json.loads(out)
    assert code == 1 and not err and payload["enabled"] is False and payload["events"] == []
    assert not capsys.readouterr().out


@pytest.mark.req("R-GROCERY-WATCH.cli", "R-INPUT-TRUST")
@pytest.mark.parametrize(
    "args",
    [
        ["--watch-id", "0"],
        ["--watch-id", str(2**63)],
        ["--watch-id", "private-label"],
        ["--private-label"],
        ["--options", "private-label"],
        ["--options", '{"current_best_rub":1}'],
        ["--options", '{"min_drop_pct":true}'],
    ],
)
def test_invalid_scheduler_inputs_never_echo_raw_input_and_do_not_create_storage(handler, tmp_path, args):
    target = tmp_path / "private-location" / "w.db"
    out, err, code = handler(["--db", str(target), *args])
    assert code == 2 and not out and err and "private" not in err and str(tmp_path) not in err
    assert not target.parent.exists()


@pytest.mark.req("R-GROCERY-WATCH.cli", "R-GROCERY-WATCH.storage")
def test_cli_check_runs_once_and_second_invocation_has_no_repeat(handler, tmp_path, monkeypatch, capsys):
    from compare_connector import server
    from metro_connector import server as metro

    fixture = Path(__file__).resolve().parents[2] / "metro-connector/tests/fixtures/search_milk_live.json"
    calls = []

    async def captured(method, url, *, json_body):
        calls.append(method)
        return 200, fixture.read_text(encoding="utf-8")

    monkeypatch.setattr(metro, "_request_raw", captured)
    monkeypatch.setattr(server, "SOURCES", {"metro": metro})
    path = tmp_path / "watch db.sqlite"
    saved = add_watch(path, query="молоко", target_price_rub=120, sources=["metro"]).watch
    options = {"product_id": "ekoniva-ultrapasterizovannoe-32-1l-bzmzh", "store_key": "10"}
    command = ["--watch-id", str(saved.watch_id), "--options", json.dumps(options), "--db", str(path), "--json"]
    out, err, code = handler(command)
    assert code == 0 and not err and str(path) not in out
    assert any(
        e["event_type"] == "target_price_reached" and e["current_price_rub"] == 119 for e in json.loads(out)["events"]
    )
    out, err, code = handler(command)
    assert code == 0 and not err and json.loads(out)["events"] == []
    assert calls == ["POST", "POST"] and not capsys.readouterr().out


@pytest.mark.req("R-GROCERY-WATCH.cli", "R-GROCERY-WATCH.coverage", "R-OFFER-FRESHNESS.verification")
@pytest.mark.parametrize(
    ("source", "delay", "target"), [("yandex_eda", 600, "store_1/12345"), ("pyaterochka", 60, "12345")]
)
def test_cli_retains_card_retry_after_across_process_cooldown_resets(
    handler, tmp_path, monkeypatch, source, delay, target
):
    from datetime import UTC, datetime, timedelta
    from functools import partial
    from types import SimpleNamespace

    from compare_connector import isolation, server
    from compare_connector.watch_scan import run_watchlist_scan
    from mcp_core.errors import RateLimitedError, raise_tool_error
    from mcp_core.pacing import HostCooldowns
    from pyaterochka_connector.models_output import PyaterochkaSearchItemOut, PyaterochkaSearchResponse
    from yandex_eda_connector.models_output import YandexEdaSearchItemOut, YandexEdaSearchResponse

    path = tmp_path / "watch.db"
    assert add_watch(path, query="кофе", sources=[source], target_price_rub=100).ok
    fields = {"product_id": "12345", "title": "Кофе 250 г", "price_rub": 80, "is_available": True}
    if source == "yandex_eda":
        item = YandexEdaSearchItemOut(place_slug="store_1", card_handle=target, in_stock=2, **fields)
        page = YandexEdaSearchResponse(items=[item], count=1)
    else:
        page = PyaterochkaSearchResponse(items=[PyaterochkaSearchItemOut(weight_g=250, **fields)], count=1)
    calls = []
    cooldowns = HostCooldowns()

    async def search(query, **kwargs):
        calls.append(query)
        return page

    async def card(product_id_or_url, **kwargs):
        calls.append(product_id_or_url)
        cooldowns.record_source(source, delay)
        raise_tool_error(RateLimitedError(source, retry_after_s=delay, message="private card detail"))

    now = datetime(2027, 1, 1, tzinfo=UTC)
    shop = SimpleNamespace(**{f"{source}_search": search, f"{source}_card": card})
    monkeypatch.setenv("MARKETPLACE_SOURCES", f"{source},compare")
    monkeypatch.setenv("MCP_PRICE_HISTORY", "0")
    monkeypatch.delenv("COMPARE_GROCERY_LOCATION", raising=False)
    monkeypatch.delenv("COMPARE_GROCERY_ZONES", raising=False)
    monkeypatch.setattr(server, "SOURCES", {source: shop})
    monkeypatch.setattr(isolation, "host_cooldowns", lambda: cooldowns)
    monkeypatch.setattr(server, "run_watchlist_scan", partial(run_watchlist_scan, clock=lambda: now))
    options = {"freshness": {"verify_before_recommendation": True}}

    def check():
        # A new invocation keeps only the opted-in SQLite database, not the previous process cooldown.
        cooldowns.reset()
        out, err, code = handler(["--db", str(path), "--options", json.dumps(options)])
        assert code == 1 and not err and "private card detail" not in out and str(path) not in out
        result = json.loads(out)
        assert not result["complete"] and not result["events"]
        return result["checks"][0]

    first = check()
    assert calls == ["кофе", target]
    deadline = now + timedelta(seconds=delay)
    now = deadline - timedelta(seconds=1)
    paused = check()
    assert calls == ["кофе", target]
    assert first["status"] == "inconclusive" and paused["status"] == "skipped"
    for row in (first, paused):
        assert row["source_errors"] == {source: "rate_limited"}
        pause = row["paused_sources"][source]
        assert pause["reason"] == "rate_limited" and pause["confirmation"] is None
        assert datetime.fromisoformat(pause["retry_at"]) == deadline
    now = deadline
    assert check()["status"] == "inconclusive"
    assert calls == ["кофе", target] * 2
