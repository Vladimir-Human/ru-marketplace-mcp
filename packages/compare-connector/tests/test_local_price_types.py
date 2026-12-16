"""Regression: JSON booleans must never turn into a price or SQLite watch id."""

import pytest
from compare_connector import server
from fastmcp import Client

_WATCH = "compare_watchlist"
_HISTORY = "compare_price_history"
_ITEM = {"source": "nix", "product_id": "test"}
_EVALUATE = {"action": "evaluate", "current_best_rub": 80, "current_source": "nix"}


@pytest.fixture
def local_db(monkeypatch, tmp_path):
    db = tmp_path / "scratch.sqlite"
    monkeypatch.setenv("MARKETPLACE_PRICE_HISTORY_DB", str(db))
    monkeypatch.setenv("MCP_PRICE_HISTORY_DB", str(db))
    monkeypatch.setenv("MCP_PRICE_HISTORY", "1")
    return db


@pytest.mark.req("R-COMPARE-LOCAL-NUMBERS", "R-PRICE-WATCHLIST.validation")
@pytest.mark.parametrize("value", [True, False])
@pytest.mark.parametrize(
    ("name", "args", "field"),
    [
        (_WATCH, {"action": "add", "query": "Тест"}, "target_price_rub"),
        (_WATCH, {**_EVALUATE, "query": "Тест"}, "target_price_rub"),
        (_WATCH, _EVALUATE, "watch_id"),
        (_WATCH, {"action": "remove"}, "watch_id"),
        (_WATCH, {**_EVALUATE, "watch_id": 1}, "current_best_rub"),
        (_WATCH, {**_EVALUATE, "watch_id": 1}, "historical_min_rub"),
        (_HISTORY, _ITEM, "current_price_rub"),
        (_HISTORY, _ITEM, "claimed_old_price_rub"),
    ],
)
async def test_bool_fails_before_local_read_or_write(monkeypatch, local_db, name, args, field, value):
    calls = []

    def unexpected_dispatch(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("invalid argument reached the local data layer")

    monkeypatch.setattr(server, "run_watchlist_action", unexpected_dispatch)
    monkeypatch.setattr(server, "_compare_price_history_impl", unexpected_dispatch)
    async with Client(server.mcp) as client:
        result = await client.call_tool(name, {**args, field: value}, raise_on_error=False)
    assert not calls
    assert result.is_error and "bad_request" in result.content[0].text
    assert not local_db.exists()


@pytest.mark.req("R-COMPARE-LOCAL-NUMBERS", "R-PRICE-WATCHLIST.crud-and-coexist", "R-PRICE-WATCHLIST.evaluate")
async def test_boolean_remove_cannot_delete_watch_one(local_db):
    async with Client(server.mcp) as client:
        add = {"action": "add", "query": "Тест", "target_price_rub": 100, "sources": ["nix"]}
        written = await client.call_tool(_WATCH, add)
        watch = written.structured_content["watch"]
        assert local_db.is_file() and watch["watch_id"] == 1
        for value in (False, True):
            remove = {"action": "remove", "watch_id": value}
            result = await client.call_tool(_WATCH, remove, raise_on_error=False)
            listed = await client.call_tool(_WATCH, {})
            assert listed.structured_content["watches"] == [watch]
            assert result.is_error and "bad_request" in result.content[0].text
        evaluated = await client.call_tool(_WATCH, {**_EVALUATE, "watch_id": 1, "historical_min_rub": 125.0})
        assert evaluated.structured_content["alert"]["delta_to_target_rub"] == -20
        removed = await client.call_tool(_WATCH, {"action": "remove", "watch_id": 1})
        assert removed.structured_content["removed"] is True
        assert (await client.call_tool(_WATCH, {})).structured_content["watches"] == []


@pytest.mark.req("R-COMPARE-LOCAL-NUMBERS", "R-PRICE-WATCHLIST.validation")
@pytest.mark.parametrize("state", ["missing", "empty", "populated"])
@pytest.mark.parametrize("invalid", [2**63, str(2**63)])
async def test_oversized_watch_id_is_rejected_before_sqlite(monkeypatch, local_db, state, invalid):
    recorded = []
    async with Client(server.mcp) as client:
        if state != "missing":
            add = {"action": "add", "query": "Тест", "target_price_rub": 100}
            row = (await client.call_tool(_WATCH, add)).structured_content["watch"]
            assert row["watch_id"] == 1
            if state == "empty":
                await client.call_tool(_WATCH, {"action": "remove", "watch_id": "1"})
            else:
                recorded.append(row)
        assert local_db.exists() is (state != "missing")

        calls = []

        def unexpected_dispatch(*args, **kwargs):
            calls.append((args, kwargs))
            raise AssertionError("oversized watch_id reached the local data layer")

        with monkeypatch.context() as patch:
            patch.setattr(server, "run_watchlist_action", unexpected_dispatch)
            for action in ({"action": "remove"}, _EVALUATE):
                result = await client.call_tool(_WATCH, {**action, "watch_id": invalid}, raise_on_error=False)
                assert not calls
                assert result.is_error and "bad_request" in result.content[0].text
        for limit in (2**63 - 1, str(2**63 - 1)):
            result = await client.call_tool(_WATCH, {"action": "remove", "watch_id": limit})
            assert result.structured_content["removed"] is False
        assert (await client.call_tool(_WATCH, {})).structured_content["watches"] == recorded
        assert local_db.exists() is (state != "missing")


@pytest.mark.req("R-COMPARE-LOCAL-NUMBERS")
async def test_local_number_schema_and_coercible_prices_stay_compatible(local_db):
    async with Client(server.mcp) as client:
        schemas = {t.name: t.input_schema for t in await client.list_tools()}
        for name, fields in (
            (_HISTORY, ["current_price_rub", "claimed_old_price_rub"]),
            (_WATCH, ["target_price_rub", "current_best_rub", "historical_min_rub", "watch_id"]),
        ):
            for field in fields:
                numeric = (
                    {"minimum": 1, "type": "integer"}
                    if field == "watch_id"
                    else {"exclusiveMinimum": 0, "type": "number"}
                )
                assert schemas[name]["properties"][field]["anyOf"] == [numeric, {"type": "null"}]
                assert field not in schemas[name].get("required", [])
        for value in (100, 100.25, "100", None):
            result = await client.call_tool(_HISTORY, {**_ITEM, "current_price_rub": value})
            assert result.structured_content["analysis"]["current_price_rub"] == (float(value) if value else None)
            if value is not None:
                evaluated = await client.call_tool(_WATCH, {**_EVALUATE, "query": "Тест", "target_price_rub": value})
                assert evaluated.structured_content["alert"]["delta_to_target_rub"] == 80 - float(value)
        assert not local_db.exists()


@pytest.mark.req("R-COMPARE-LANDED-DUTY.validation", "R-COMPARE-LOCAL-NUMBERS")
@pytest.mark.parametrize("value", [True, False])
@pytest.mark.parametrize(
    ("tool_name", "base_args"),
    [
        ("compare_prices", {"query": "iphone 16", "sources": ["nix"]}),
        ("compare_basket", {"items": ["молоко", "хлеб"], "sources": ["nix"]}),
        ("compare_from_url", {"url": "https://www.nix.ru/autocatalog/intel/CPU_756942.html", "sources": ["nix"]}),
    ],
)
async def test_mcp_eur_rub_rate_rejects_bool_before_dispatch(monkeypatch, tool_name, base_args, value):
    """JSON booleans must never coerce to 1.0/0.0 EUR/RUB rate over MCP."""
    dispatched = []

    async def forbidden(*args, **kwargs):
        dispatched.append((args, kwargs))
        raise AssertionError("boolean eur_rub_rate reached comparison dispatch")

    monkeypatch.setattr(server, "_compare_prices_core", forbidden)
    monkeypatch.setattr(server, "_compare_from_url_impl", forbidden)
    async with Client(server.mcp) as client:
        schemas = {t.name: t.input_schema for t in await client.list_tools()}
        assert schemas[tool_name]["properties"]["eur_rub_rate"]["anyOf"] == [
            {"exclusiveMinimum": 0, "type": "number"},
            {"type": "null"},
        ]
        result = await client.call_tool(tool_name, {**base_args, "eur_rub_rate": value}, raise_on_error=False)
    assert not dispatched
    assert result.is_error and "bad_request" in result.content[0].text
