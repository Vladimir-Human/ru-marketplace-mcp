"""Integration tests for Wave F2 CLI DX subcommands, MCP prompts, and compare_watchlist/intel hooks."""
# START_MODULE_CONTRACT
# PURPOSE: Verify end-to-end wiring of config/doctor --local/compare --format/watchlist CLI verbs, 6 MCP prompts across all 3 profiles, and compare_prices/compare_watchlist hooks.
# SCOPE: Offline tests using real cli.main, real FastMCP Client(mcp) sessions, and tmp_path SQLite only (zero network, zero live browser).
# DEPENDS: pytest; fastmcp.Client; marketplace_connector.cli,server; compare_connector.server,decision_server.
# LINKS: M-MARKETPLACE-CLI-DX; M-COMPARE-INTEL-HOOKS; M-MCP-PROMPTS; R-CLI-CLIENT-CONFIG; R-CLI-DOCTOR; R-MCP-PROMPTS; R-COMPARE-EXPORT; R-COMPARE-CODE-LOOKUP; R-COMPARE-QUERY-NORM; R-COMPARE-CONDITIONAL-SUMMARY; R-PRICE-WATCHLIST.
# END_MODULE_CONTRACT

from __future__ import annotations

import importlib
import json
from pathlib import Path

import pytest
from fastmcp import Client
from marketplace_connector import cli
from mcp_core.mcp_prompts import PROMPT_SPECS

EXPECTED_PROMPTS = [spec.name for spec in PROMPT_SPECS]


@pytest.mark.req("R-CLI-CLIENT-CONFIG.schemas")
def test_cli_config_renders_valid_json(capsys) -> None:
    rc = cli.main(["config", "--client", "cursor", "--profile", "compare", "--sources", "@hardware"])
    assert rc == 0
    out = capsys.readouterr().out
    body = "\n".join(line for line in out.splitlines() if not line.startswith("#"))
    parsed = json.loads(body)
    assert "mcpServers" in parsed


@pytest.mark.req("R-CLI-DOCTOR.inventory", "R-CLI-DOCTOR.no-secrets-no-stdout")
def test_cli_doctor_local_json_returns_dynamic_inventory(monkeypatch, capsys) -> None:
    monkeypatch.setenv("WB_API_KEY", "super-secret-wb-token-value")
    rc = cli.main(["doctor", "--local", "--json", "--no-cdp"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "super-secret-wb-token-value" not in out
    report = json.loads(out)
    assert report["sources"]["total"] >= 20
    assert report["features"]["official_apis_configured"]["wildberries"] is True


@pytest.mark.req("R-COMPARE-EXPORT.compare-formats", "R-COMPARE-EXPORT.security-escaping")
@pytest.mark.parametrize("fmt", ["table", "markdown", "csv", "json"])
def test_cli_compare_from_json_exports_all_formats(tmp_path: Path, capsys, fmt: str) -> None:
    sample = {
        "query": "RTX 5070",
        "offers": [
            {
                "source": "regard",
                "product_id": "101",
                "title": '=HYPERLINK("http://evil") RTX 5070',
                "price_rub": 65000.0,
                "url": "https://www.regard.ru/product/101/rtx-5070",
                "in_stock": True,
            }
        ],
        "cheapest": {
            "source": "regard",
            "product_id": "101",
            "title": '=HYPERLINK("http://evil") RTX 5070',
            "price_rub": 65000.0,
            "url": "https://www.regard.ru/product/101/rtx-5070",
            "in_stock": True,
        },
        "source_outcomes": [{"source": "regard", "status": "ok", "offer_count": 1}],
        "warnings": [],
    }
    src = tmp_path / "compare.json"
    src.write_text(json.dumps(sample, ensure_ascii=False), encoding="utf-8")
    rc = cli.main(["compare", "--from-json", str(src), "--format", fmt])
    assert rc == 0
    out = capsys.readouterr().out
    assert "65" in out
    if fmt == "csv":
        assert "'=HYPERLINK" in out


@pytest.mark.req("R-PRICE-WATCHLIST.opt-in", "R-PRICE-WATCHLIST.crud-and-coexist")
def test_cli_watchlist_opt_in_and_crud(monkeypatch, tmp_path: Path, capsys) -> None:
    monkeypatch.delenv("MCP_PRICE_HISTORY_DB", raising=False)
    monkeypatch.delenv("MARKETPLACE_PRICE_HISTORY_DB", raising=False)
    rc = cli.main(["watchlist", "list", "--json"])
    assert rc == 0
    disabled = json.loads(capsys.readouterr().out)
    assert disabled["enabled"] is False
    assert disabled["watches"] == []

    db_file = tmp_path / "watches.sqlite"
    assert cli.main(["watchlist", "add", "RTX 5070", "--target", "60000", "--db", str(db_file), "--json"]) == 0
    added = json.loads(capsys.readouterr().out)
    watch_id = added["watch"]["watch_id"]
    assert db_file.exists()

    assert cli.main(["watchlist", "list", "--db", str(db_file), "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert [w["watch_id"] for w in listed["watches"]] == [watch_id]

    assert cli.main(["watchlist", "remove", str(watch_id), "--db", str(db_file), "--json"]) == 0
    removed = json.loads(capsys.readouterr().out)
    assert removed["removed"] is True


@pytest.mark.req("R-MCP-PROMPTS.fastmcp-register")
@pytest.mark.parametrize(
    "module_name",
    ["compare_connector.server", "compare_connector.decision_server", "marketplace_connector.server"],
)
async def test_all_profiles_advertise_exact_six_unique_prompts(module_name: str) -> None:
    module = importlib.import_module(module_name)
    async with Client(module.mcp) as client:
        prompts = await client.list_prompts()
        names = [p.name for p in prompts]
        assert len(names) == len(set(names)) == len(EXPECTED_PROMPTS), (module_name, names)
        assert set(names) == set(EXPECTED_PROMPTS), (module_name, names)
        result = await client.get_prompt("best_price_hunt", {"query": "iPhone 16 128"})
        assert result.messages
        text = getattr(result.messages[0].content, "text", "")
        assert "compare_prices" in text


@pytest.mark.req("R-PRICE-WATCHLIST.opt-in", "R-PRICE-WATCHLIST.crud-and-coexist", "R-PRICE-WATCHLIST.evaluate")
async def test_compare_watchlist_tool_list_crud_and_evaluate(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.delenv("MCP_PRICE_HISTORY_DB", raising=False)
    monkeypatch.delenv("MARKETPLACE_PRICE_HISTORY_DB", raising=False)
    compare = importlib.import_module("compare_connector.server")
    async with Client(compare.mcp) as client:
        listed = await client.call_tool("compare_watchlist", {"action": "list"})
        assert listed.structured_content is not None
        assert listed.structured_content["enabled"] is False
        assert listed.structured_content["watches"] == []

        db_file = tmp_path / "mcp_watch.sqlite"
        monkeypatch.setenv("MCP_PRICE_HISTORY_DB", str(db_file))
        added = await client.call_tool(
            "compare_watchlist",
            {"action": "add", "query": "Sony WH-1000XM5", "target_price_rub": 28000, "sources": ["ozon"]},
        )
        assert added.structured_content is not None
        assert added.structured_content["ok"] is True
        watch_id = added.structured_content["watch"]["watch_id"]

        listed2 = await client.call_tool("compare_watchlist", {"action": "list"})
        assert listed2.structured_content is not None
        assert [w["watch_id"] for w in listed2.structured_content["watches"]] == [watch_id]

        evaluated = await client.call_tool(
            "compare_watchlist",
            {
                "action": "evaluate",
                "watch_id": watch_id,
                "current_best_rub": 25990,
                "current_source": "ozon",
                "current_title": "Sony WH-1000XM5",
                "current_link": "https://www.ozon.ru/product/sony-wh-1000xm5-123/",
                "historical_min_rub": 27000,
            },
        )
        assert evaluated.structured_content is not None
        alert = evaluated.structured_content["alert"]
        assert alert["triggered"] is True
        assert set(alert["reasons"]) == {"below_target", "new_all_time_low"}

        removed = await client.call_tool("compare_watchlist", {"action": "remove", "watch_id": watch_id})
        assert removed.structured_content is not None
        assert removed.structured_content["removed"] is True
