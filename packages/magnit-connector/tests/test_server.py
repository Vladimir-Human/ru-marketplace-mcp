"""Offline tool-layer tests for magnit_connector.server.

Only the HTTP transport seam (``server._send_request``) is faked; real JSON
fixtures, real parser, real validation, real caching, and real FastMCP tool
schemas run end-to-end.
"""

from __future__ import annotations

import copy
import json
import tomllib
from pathlib import Path
from typing import Any

import httpx
import mcp_core
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from magnit_connector import __version__, server
from mcp_core.pacing import host_cooldowns
from mcp_core.sources import MARKETPLACE_PRICE_WORDING

FIXTURES = Path(__file__).parent / "fixtures"


def load_text(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def error_payload(exc: ToolError) -> dict[str, Any]:
    return json.loads(str(exc))


@pytest.fixture(autouse=True)
def reset_state(monkeypatch: pytest.MonkeyPatch):
    server._cache.clear()
    host_cooldowns().clear("magnit.ru")
    monkeypatch.setattr(server._limiter, "min_gap_s", 0.0)
    yield
    server._cache.clear()
    host_cooldowns().clear("magnit.ru")


def stub_send(
    monkeypatch: pytest.MonkeyPatch,
    handler: Any,
) -> list[tuple[str, str, dict[str, Any] | None]]:
    calls: list[tuple[str, str, dict[str, Any] | None]] = []

    async def fake_send(
        client: Any,
        method: str,
        url: str,
        *,
        json_body: dict[str, Any] | None = None,
    ) -> tuple[int, str]:
        calls.append((method, url, json_body))
        return handler(method, url, json_body)

    monkeypatch.setattr(server, "_send_request", fake_send)
    return calls


@pytest.mark.req("R-TOOL-SCHEMA")
async def test_version_tools_annotations_and_guide_pointers() -> None:
    pyproject = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["version"] == server.SERVER_VERSION == __version__ == mcp_core.__version__

    async with Client(server.mcp) as client:
        tools = await client.list_tools()

    assert {t.name for t in tools} == {"magnit_search", "magnit_card"}
    for tool in tools:
        assert isinstance(tool.title, str) and tool.title.strip()
        assert tool.annotations is not None
        assert tool.annotations.title is None
        assert tool.annotations.readOnlyHint is True
        assert tool.annotations.destructiveHint is False
        assert tool.annotations.idempotentHint is True
        assert tool.annotations.openWorldHint is True
        desc = tool.description or ""
        assert len(desc) <= 1600
        assert f"Full field list and error codes: `guide://magnit/{tool.name}`." in desc
        assert "## Return Format" not in desc and "## Error Format" not in desc
        for param, prop in tool.inputSchema.get("properties", {}).items():
            assert isinstance(prop.get("description"), str) and prop["description"].strip(), f"{tool.name}.{param}"


@pytest.mark.req("R-MARKETPLACE-PRICE-WORDING")
def test_old_price_and_discount_descriptions_use_shared_wording() -> None:
    from magnit_connector.models_output import MagnitCardResponse, MagnitProduct

    for model in (MagnitProduct, MagnitCardResponse):
        for field_name in ("old_price_rub", "discount_percent"):
            desc = model.model_fields[field_name].description or ""
            assert MARKETPLACE_PRICE_WORDING in desc


@pytest.mark.req("R-NO-FABRICATION")
@pytest.mark.req("R-MAGNIT-CONNECTOR", "R-MAGNIT-CONNECTOR.prices")
async def test_magnit_search_real_fixture_and_caching(monkeypatch: pytest.MonkeyPatch) -> None:
    milk_text = load_text("search_milk.json")
    calls = stub_send(monkeypatch, lambda m, u, b: (200, milk_text))

    r1 = await server.magnit_search(query="молоко 3.2%", limit=10)
    assert r1.meta.healthy is True
    assert r1.returned == 4
    assert r1.total_available == 28
    assert r1.items[0].price_rub is None
    assert r1.items[0].card_price_rub == 92.99
    assert r1.items[1].price_rub == 169.99
    assert r1.items[1].card_price_rub is None
    assert len(calls) == 1

    # Second identical call hits validated TTL cache.
    r2 = await server.magnit_search(query="молоко 3.2%", limit=10)
    assert r2.returned == 4
    assert len(calls) == 1


@pytest.mark.req("R-NO-FABRICATION")
@pytest.mark.req("R-CACHE-VALIDATED")
@pytest.mark.req("R-MAGNIT-CONNECTOR", "R-MAGNIT-CONNECTOR.prices")
async def test_all_out_of_stock_search_is_healthy_and_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    oos_payload = copy.deepcopy(json.loads(load_text("search_milk.json")))
    for it in oos_payload["items"]:
        it["quantity"] = 0
    oos_text = json.dumps(oos_payload)
    calls = stub_send(monkeypatch, lambda m, u, b: (200, oos_text))

    first = await server.magnit_search(query="молоко оос", limit=10)
    assert first.meta.healthy is True
    assert "no_prices_on_page" not in first.meta.warnings
    assert any(w.startswith("info:all_out_of_stock") for w in first.meta.warnings)
    assert all(it.in_stock is False and it.price_rub is None and it.card_price_rub is None for it in first.items)
    assert len(calls) == 1

    second = await server.magnit_search(query="молоко оос", limit=10)
    assert second.meta.healthy is True
    assert len(calls) == 1


@pytest.mark.req("R-NO-FABRICATION")
async def test_magnit_search_empty_is_healthy_with_info_note(monkeypatch: pytest.MonkeyPatch) -> None:
    empty_text = load_text("search_empty.json")
    stub_send(monkeypatch, lambda m, u, b: (200, empty_text))

    resp = await server.magnit_search(query="zzzxqnonexistent998877")
    assert resp.items == []
    assert resp.total_available == 0
    assert resp.meta.healthy is True
    assert any(w.startswith("info:no_results") for w in resp.meta.warnings)


@pytest.mark.req("R-CACHE-VALIDATED")
@pytest.mark.req("R-MAGNIT-CONNECTOR", "R-MAGNIT-CONNECTOR.isolation")
async def test_priceless_search_is_never_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    bad_payload = copy.deepcopy(json.loads(load_text("search_milk.json")))
    for it in bad_payload["items"]:
        it["price"] = 0
    good_text = load_text("search_milk.json")
    replies = iter([(200, json.dumps(bad_payload)), (200, good_text)])
    calls = stub_send(monkeypatch, lambda m, u, b: next(replies))

    first = await server.magnit_search(query="молоко 3.2%", limit=10)
    assert first.meta.healthy is False
    assert all(it.price_rub is None and it.card_price_rub is None for it in first.items)

    second = await server.magnit_search(query="молоко 3.2%", limit=10)
    assert len(calls) == 2
    assert second.meta.healthy is True
    assert second.items[1].price_rub == 169.99


@pytest.mark.req("R-INPUT-TRUST")
@pytest.mark.req("R-MAGNIT-CONNECTOR", "R-MAGNIT-CONNECTOR.isolation")
async def test_magnit_card_rejects_foreign_url_and_mismatched_sku(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = stub_send(monkeypatch, lambda m, u, b: (200, load_text("card_coffee_regular.json")))
    for bad in ("https://evil.example/product/8000008410", "00000000", "file:///etc/passwd"):
        with pytest.raises(ToolError) as exc_info:
            await server.magnit_card(product_id_or_url=bad)
        assert error_payload(exc_info.value)["error"] == "bad_request"
    with pytest.raises(ToolError) as exc_info:
        await server.magnit_card(product_id_or_url="8000008410", store_code="../bad")
    assert error_payload(exc_info.value)["error"] == "bad_request"
    assert calls == []

    # Upstream returning a different SKU ID must raise parser_drift, never silently return wrong item.
    with pytest.raises(ToolError) as exc_info:
        await server.magnit_card(product_id_or_url="9999999999")
    assert error_payload(exc_info.value)["error"] == "parser_drift"


@pytest.mark.req("R-ERRORS")
@pytest.mark.req("R-MAGNIT-CONNECTOR", "R-MAGNIT-CONNECTOR.isolation")
async def test_timeout_caught_before_transport_error_and_status_mapping(monkeypatch: pytest.MonkeyPatch) -> None:
    def raise_timeout(m: str, u: str, b: Any) -> tuple[int, str]:
        raise httpx.ReadTimeout("timed out")

    stub_send(monkeypatch, raise_timeout)
    with pytest.raises(ToolError) as exc_info:
        await server.magnit_search(query="молоко")
    assert error_payload(exc_info.value)["error"] == "timeout"

    def raise_connect(m: str, u: str, b: Any) -> tuple[int, str]:
        raise httpx.ConnectError("connection reset")

    stub_send(monkeypatch, raise_connect)
    with pytest.raises(ToolError) as exc_info:
        await server.magnit_search(query="молоко")
    assert error_payload(exc_info.value)["error"] == "transport_down"

    stub_send(monkeypatch, lambda m, u, b: (429, "Too Many Requests"))
    with pytest.raises(ToolError) as exc_info:
        await server.magnit_search(query="молоко")
    assert error_payload(exc_info.value)["error"] == "rate_limited"

    stub_send(monkeypatch, lambda m, u, b: (422, '{"code":"goods_not_found","message":"goods not found"}'))
    with pytest.raises(ToolError) as exc_info:
        await server.magnit_card(product_id_or_url="9999999999")
    assert error_payload(exc_info.value)["error"] == "not_found"

    stub_send(
        monkeypatch,
        lambda m, u, b: (200, '<html><script src="https://servicepipe.tech/loaders/x.js"></script></html>'),
    )
    with pytest.raises(ToolError) as exc_info:
        await server.magnit_search(query="молоко")
    assert error_payload(exc_info.value)["error"] == "challenge_required"


@pytest.mark.req("R-CACHE-AND-FAULT-ISOLATION.cooldown-propagation")
@pytest.mark.req("R-MAGNIT-CONNECTOR", "R-MAGNIT-CONNECTOR.isolation")
async def test_headerless_429_records_default_host_cooldown() -> None:
    transport = httpx.MockTransport(lambda request: httpx.Response(429, text="Too Many Requests"))
    async with httpx.AsyncClient(transport=transport) as client:
        status, _text = await server._send_request(
            client, "GET", "https://magnit.ru/webgate/v2/goods/8000008410/stores/992301"
        )
    assert status == 429
    assert host_cooldowns().remaining("magnit.ru") > 0.0


@pytest.mark.req("R-DRIFT")
@pytest.mark.req("R-MAGNIT-CONNECTOR", "R-MAGNIT-CONNECTOR.isolation")
async def test_meta_warnings_are_bounded_preserving_health(monkeypatch: pytest.MonkeyPatch) -> None:
    milk_text = load_text("search_milk.json")
    stub_send(monkeypatch, lambda m, u, b: (200, milk_text))
    monkeypatch.setattr(server, "_validate_search_items", lambda rows: [f"drift_{i}: detail" for i in range(12)])

    resp = await server.magnit_search(query="молоко warnings", limit=10)
    assert resp.meta.healthy is False
    assert len(resp.meta.warnings) == 10
    assert any("warnings_truncated" in w for w in resp.meta.warnings)


@pytest.mark.req("R-SELFCHECK-GATES-PRICE")
@pytest.mark.req("R-MAGNIT-CONNECTOR", "R-MAGNIT-CONNECTOR.isolation")
async def test_selfcheck_tri_state_and_uncached(monkeypatch: pytest.MonkeyPatch) -> None:
    milk_text = load_text("search_milk.json")
    # Patch card fixture id to match the regular-priced milk item 1000169025 selected by selfcheck.
    card_payload = copy.deepcopy(json.loads(load_text("card_coffee_regular.json")))
    card_payload["id"] = "1000169025"
    card_text = json.dumps(card_payload)

    def ok_handler(m: str, u: str, b: Any) -> tuple[int, str]:
        if "/goods/search" in u:
            return 200, milk_text
        return 200, card_text

    # Populate cache first; selfcheck must bypass it.
    calls = stub_send(monkeypatch, ok_handler)
    await server.magnit_search(query="молоко 3.2%", limit=5)
    assert len(calls) == 1

    res_ok = await server.magnit_selfcheck()
    assert res_ok.status == "success"
    assert res_ok.checks["search"].state == "healthy"
    assert res_ok.checks["card"].state == "healthy"
    assert len(calls) == 3  # 1 cached search + 2 uncached selfcheck calls

    # Priceless search must report drift_detected via R.price_gate!
    stripped = copy.deepcopy(json.loads(milk_text))
    for it in stripped["items"]:
        it["price"] = 0
    stub_send(monkeypatch, lambda m, u, b: (200, json.dumps(stripped)))
    res_drift = await server.magnit_selfcheck()
    assert res_drift.status == "drift_detected"
    assert res_drift.checks["search"].state == "drift"
    assert res_drift.checks["search"].reason == "no_prices"

    # Rate limit must report inconclusive, not drift!
    stub_send(monkeypatch, lambda m, u, b: (429, "rate limit"))
    res_inc = await server.magnit_selfcheck()
    assert res_inc.status == "inconclusive"
    assert res_inc.checks["search"].state == "inconclusive"
    assert res_inc.checks["search"].reason == "rate_limited"
