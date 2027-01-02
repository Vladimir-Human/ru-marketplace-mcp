"""Integration tests for Wave F2 CLI DX subcommands, MCP prompts, and compare_watchlist/intel hooks."""
# START_MODULE_CONTRACT
# PURPOSE: Verify end-to-end wiring of config/doctor --local/compare --format/watchlist CLI verbs, 6 MCP prompts across all 3 profiles, and compare_prices/compare_watchlist hooks.
# SCOPE: Offline tests using real cli.main, real FastMCP Client(mcp) sessions, and tmp_path SQLite only (zero network, zero live browser).
# KEYWORDS: empty selection, dispatch limits, HTTP launch hints, source filter.
# DEPENDS: pytest; fastmcp.Client; marketplace_connector.cli,server; compare_connector.server,decision_server.
# LINKS: M-MARKETPLACE-CLI-DX; M-COMPARE-INTEL-HOOKS; M-MCP-PROMPTS; R-CLI-CLIENT-CONFIG; R-CLI-DOCTOR; R-MCP-PROMPTS; R-COMPARE-EXPORT; R-COMPARE-EXPORT.cli-input; R-COMPARE-CODE-LOOKUP; R-COMPARE-QUERY-NORM; R-COMPARE-CONDITIONAL-SUMMARY; R-PRICE-WATCHLIST.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# test_config_*: Separate HTTP server settings from client connections and reject empty source filters.
# cli_searches / test_compare_*: Observe actual dispatch and limits using an in-memory store.
# test_cli_*: Check CLI generation, local diagnostics, export formats and opt-in watch storage.
# END_MODULE_MAP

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


@pytest.mark.req("R-CLI-CLIENT-CONFIG.validation")
@pytest.mark.parametrize("value", ["", " , "])
def test_config_empty_selection_is_not_an_omitted_filter(value, capsys):
    args = ["config", "--client", "cursor", "--json"]
    assert cli.main(args) == 0
    assert "MARKETPLACE_SOURCES" not in json.loads(capsys.readouterr().out)["content"]

    assert cli.main([*args, f"--sources={value}"]) == 2
    output = capsys.readouterr()
    assert not output.out and "sources" in output.err


@pytest.mark.req("R-CLI-CLIENT-CONFIG.schemas", "R-CLI-CLIENT-CONFIG.no-live-secrets")
@pytest.mark.parametrize(
    ("host", "profile", "runner", "launch"),
    [
        ("cursor", "compare", "uv", "uv run compare-mcp --transport http"),
        ("codex", "decision", "uvx", "uvx --from ru-marketplace-mcp decision-mcp --transport http"),
        ("claude-code", "full", "pip", "marketplace-mcp serve"),
        ("vscode", "full", "docker", "marketplace-mcp serve --host 0.0.0.0"),
    ],
)
def test_config_http_server_hint_keeps_selection_out_of_client(host, profile, runner, launch, monkeypatch, capsys):
    monkeypatch.setenv("MCP_HTTP_AUTH_TOKEN", "synthetic-token-never-copy")
    connections = []
    for raw, selected in (("wb", "wildberries"), ("ozon", "ozon")):
        args = ["config", "--client", host, "--profile", profile, "--runner", runner, "--sources", raw]
        assert cli.main([*args, "--http-port=8123", "--cdp-port=9225", "--cors", "--json"]) == 0
        result = json.loads(capsys.readouterr().out)
        content = result["content"]
        connections.append(content)
        notes = "\n".join(result["notes"])
        assert "synthetic-token-never-copy" not in content + notes
        assert "http://127.0.0.1:8123/mcp" in content
        assert "MARKETPLACE_SOURCES" not in content and "CHROME_CDP_PORT" not in content
        assert f'MARKETPLACE_SOURCES="{selected}"' in notes
        assert 'CHROME_CDP_PORT="9225"' in notes
        assert f"{launch} --port 8123 --cors" in notes
        if runner == "docker":
            assert "docker run --rm -p 127.0.0.1:8123:8123" in notes
            for key in ("MCP_HTTP_AUTH_TOKEN", "MCP_HTTP_TENANT_ID", "MARKETPLACE_SOURCES", "CHROME_CDP_PORT"):
                assert f"-e {key} " in notes
    assert connections[0] == connections[1]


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


@pytest.fixture
def cli_searches(monkeypatch):
    """Keep the real compare and basket call paths; replace only the store search."""
    server = importlib.import_module("compare_connector.server")
    calls = []

    async def search(query, limit):
        calls.append((query, limit))
        return []

    monkeypatch.setenv("MARKETPLACE_SOURCES", "metro")
    monkeypatch.setenv("COMPARE_AUTO_CBR_FX", "0")
    for key in ("COMPARE_EUR_RUB_RATE", "MCP_PRICE_HISTORY", "MCP_PRICE_HISTORY_DB", "MARKETPLACE_PRICE_HISTORY_DB"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(server, "SOURCES", {"metro": object()})
    monkeypatch.setattr(server, "_SEARCH_IMPLS", {"metro": search})
    return calls


@pytest.mark.req("R-COMPARE-EXPORT.cli-input")
@pytest.mark.parametrize("option", ["--from-json=", "--from-json=  ", "--sources=", "--sources= , "])
@pytest.mark.parametrize("queries", [["чай"], ["--basket", "чай", "кофе"]])
def test_compare_empty_option_never_dispatches(queries, option, cli_searches, capsys):
    rc = cli.main(["compare", *queries, option])
    output = capsys.readouterr()
    assert cli_searches == []
    assert rc == 2 and not output.out and option.split("=")[0] in output.err


@pytest.mark.req("R-COMPARE-EXPORT.cli-input")
@pytest.mark.parametrize("mode", ["single", "basket", "lines"])
@pytest.mark.parametrize(("limit", "expected"), [(0, 2), (1, 0), (20, 0), (21, 2), (None, 0)])
def test_compare_limit_before_dispatch(mode, limit, expected, cli_searches, tmp_path, capsys):
    queries = ["чай"] if mode == "single" else ["чай", "кофе"]
    args = ["compare", "--format=json"]
    if mode == "lines":
        path = tmp_path / "basket.json"
        plan = {"items": [{"query": q, "quantity": 1, "unit": "package"} for q in queries]}
        path.write_text(json.dumps(plan), encoding="utf-8")
        args.extend(["--basket-lines", str(path)])
    else:
        if mode == "basket":
            args.append("--basket")
        args.extend(queries)
    if limit is not None:
        args.extend(["--sources=metro", f"--limit={limit}"])
    rc = cli.main(args)
    output = capsys.readouterr()
    if expected == 2:
        assert cli_searches == []
        assert not output.out and "--limit" in output.err
    else:
        assert sorted(cli_searches) == sorted((q, 5 if limit is None else limit) for q in queries)
        assert json.loads(output.out)
    assert rc == expected, output.err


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


@pytest.mark.req("R-PRICE-WATCHLIST.validation", "R-PRICE-WATCHLIST.crud-and-coexist")
@pytest.mark.parametrize("state", ["missing", "empty", "populated"])
def test_cli_watchlist_rejects_oversized_id_before_storage(tmp_path: Path, capsys, state) -> None:
    db = tmp_path / "watch.sqlite"
    flags = ["--db", str(db), "--json"]
    if state != "missing":
        assert cli.main(["watchlist", "add", "Тест NIX", "--target", "100", *flags]) == 0
        assert json.loads(capsys.readouterr().out)["watch"]["watch_id"] == 1
        if state == "empty":
            assert cli.main(["watchlist", "remove", "1", *flags]) == 0
            assert json.loads(capsys.readouterr().out)["removed"] is True

    before = {path.name: path.read_bytes() for path in tmp_path.iterdir() if path.is_file()}
    assert cli.main(["watchlist", "remove", str(2**63), *flags]) == 2
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err.strip() == "watchlist error: watch_id must be at most 9223372036854775807"
    assert {path.name: path.read_bytes() for path in tmp_path.iterdir() if path.is_file()} == before
    assert cli.main(["watchlist", "remove", str(2**63 - 1), *flags]) == 0
    assert json.loads(capsys.readouterr().out)["removed"] is False
    assert cli.main(["watchlist", "remove", "1", *flags]) == 0
    assert json.loads(capsys.readouterr().out)["removed"] is (state == "populated")
    assert db.exists() is (state != "missing")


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


@pytest.mark.req("R-NO-FABRICATION")
def test_sweep2_cli_redos_and_non_mapping_hardening(monkeypatch: pytest.MonkeyPatch) -> None:
    import time

    from apteka_connector import extract as apteka_extract
    from eapteka_connector import parser as eapteka_parser
    from funpay_connector import parser as funpay_parser
    from goldapple_connector import parser as goldapple_parser
    from marketplace_connector import cli, cli_dx
    from maxidom_connector import parser as maxidom_parser
    from pyaterochka_connector import parser as pyaterochka_parser
    from vkusvill_connector import parser as vkusvill_parser
    from vseinstrumenti_connector import extract as vse_extract

    # 1. cli_dx redacts secret tokens in compare error messages
    class _SecretBoom:
        async def compare_prices(self, **_kw: object) -> object:
            raise RuntimeError("proxy http://user:topsecret@127.0.0.1:8080 Bearer sk-live-secret-12345")

    monkeypatch.setattr(cli_dx, "importlib", type("_I", (), {"import_module": staticmethod(lambda _n: _SecretBoom())}))
    _out, err, code = cli_dx.run_compare_cli(["laptop"])
    assert code == 1
    assert "topsecret" not in err and "sk-live-secret-12345" not in err

    # 2. cli PROFILE_DETAILS, USAGE line count/pipe split, dynamic _probe_cdp
    assert "9 comparison tools" in cli.PROFILE_DETAILS["compare"]
    assert "10 tools" in cli.PROFILE_DETAILS["decision"]
    assert "123 tools" in cli.PROFILE_DETAILS["full"]
    assert len(cli.USAGE.splitlines()) <= 25
    assert " | " not in cli.USAGE

    # 3. Four E2E ReDoS fixes complete linearly on adversarial 4k inputs
    bomb = "1 " * 4000 + "я"
    t0 = time.perf_counter()
    assert maxidom_parser._PRICE_NUM_UNIT_RE.search(" " * 4000 + "100 ₽!") is None
    assert maxidom_parser._PRICE_NUM_UNIT_RE.search("1 " * 4000 + "₽!") is None
    vkusvill_parser.parse_weight_volume(bomb)
    eapteka_parser.parse_card_html(
        f'<div class="sec-item-alt"><h1>X</h1><div class="offer-card__tools"><div class="offer-tools__personal-price-wrap">{bomb}</div></div></div>',
        expected_id="123456",
    )
    assert funpay_parser._LEADING_REVIEWS_RE.search(bomb) is None
    assert (time.perf_counter() - t0) < 0.25

    # 4. Non-Mapping JSON payloads raise ValueError (never AttributeError) in all 4 connectors
    for bad in ([], None, "err", 123, True):
        with pytest.raises(ValueError):
            apteka_extract.search_items_from_payload(bad)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            apteka_extract.card_from_payload(bad, expected_id="6311fa7f67328a6d3bd4bf4b")  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            goldapple_parser.parse_search_payload(bad, query="x")  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            goldapple_parser.parse_card_payload(bad, requested_id="3216800006", tier="cdp")  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            pyaterochka_parser.parse_card_product(
                bad, requested_id="4333821", canonical_url="https://5ka.ru/", tier="cdp"
            )  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            vse_extract.card_from_payload(
                bad, requested_id="1712", fallback_url="https://www.vseinstrumenti.ru/", tier="cdp"
            )  # type: ignore[arg-type]
