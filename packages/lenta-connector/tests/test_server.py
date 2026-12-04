"""Offline tool-layer tests for lenta_connector.server.

Only the CDP in-page API fetch seam (``server._cdp_api_call``) is faked; real
captured fixtures, real parser, real validation, real TTL caching, and real
FastMCP tool schemas run end-to-end.
"""

from __future__ import annotations

import copy
import json
import tomllib
from pathlib import Path
from typing import Any

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from lenta_connector import __version__, server
from mcp_core.errors import ChallengeRequiredError, RateLimitedError, UpstreamTimeoutError, raise_tool_error
from mcp_core.sources import MARKETPLACE_PRICE_WORDING

FIXTURES = Path(__file__).parent / "fixtures"


def load_text(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def error_payload(exc: ToolError) -> dict[str, Any]:
    return json.loads(str(exc))


@pytest.fixture(autouse=True)
def reset_state(monkeypatch: pytest.MonkeyPatch):
    server._cache.clear()
    monkeypatch.setattr(server, "_min_gap", 0.0)
    yield
    server._cache.clear()


def stub_cdp(
    monkeypatch: pytest.MonkeyPatch,
    handler: Any,
) -> list[tuple[str, str, dict[str, Any] | None]]:
    calls: list[tuple[str, str, dict[str, Any] | None]] = []

    async def fake_cdp(
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
    ) -> tuple[int, str, str]:
        calls.append((method, path, body))
        return handler(method, path, body)

    monkeypatch.setattr(server, "_cdp_api_call", fake_cdp)
    return calls


@pytest.mark.req("R-TOOL-SCHEMA")
async def test_version_tools_annotations_and_guide_pointers() -> None:
    pyproject = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["version"] == server.SERVER_VERSION == __version__ == "2.12.0"

    async with Client(server.mcp) as client:
        tools = await client.list_tools()

    assert {t.name for t in tools} == {"lenta_search", "lenta_card"}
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
        assert f"Full field list and error codes: `guide://lenta/{tool.name}`." in desc
        assert "## Return Format" not in desc and "## Error Format" not in desc
        for param, prop in tool.inputSchema.get("properties", {}).items():
            assert isinstance(prop.get("description"), str) and prop["description"].strip(), f"{tool.name}.{param}"


@pytest.mark.req("R-MARKETPLACE-PRICE-WORDING")
def test_old_price_and_discount_descriptions_use_shared_wording() -> None:
    from lenta_connector.models_output import LentaCardResponse, LentaProduct

    for model in (LentaProduct, LentaCardResponse):
        for field_name in ("old_price_rub", "discount_percent"):
            desc = model.model_fields[field_name].description or ""
            assert MARKETPLACE_PRICE_WORDING in desc


@pytest.mark.req("R-NO-FABRICATION")
async def test_lenta_search_real_fixture_and_caching(monkeypatch: pytest.MonkeyPatch) -> None:
    milk_text = load_text("search_milk.json")
    calls = stub_cdp(monkeypatch, lambda m, p, b: (200, milk_text, "moscow"))

    r1 = await server.lenta_search(query="молоко 3.2%", limit=10)
    assert r1.meta.healthy is True
    assert r1.region == "moscow"
    assert r1.total_available == 57
    assert r1.returned == 3
    assert r1.items[0].price_rub == 284.29
    assert r1.items[0].card_price_rub == 229.99
    assert r1.items[1].in_stock is False
    assert r1.items[1].price_rub is None
    assert len(calls) == 1

    r2 = await server.lenta_search(query="молоко 3.2%", limit=10)
    assert r2.returned == 3
    assert len(calls) == 1


@pytest.mark.req("R-NO-FABRICATION")
async def test_lenta_search_empty_is_healthy_with_info_note(monkeypatch: pytest.MonkeyPatch) -> None:
    empty_text = load_text("search_empty.json")
    stub_cdp(monkeypatch, lambda m, p, b: (200, empty_text, "moscow"))

    resp = await server.lenta_search(query="zzzxqnonexistent998877")
    assert resp.items == []
    assert resp.total_available == 0
    assert resp.meta.healthy is True
    assert any(w.startswith("info:no_results") for w in resp.meta.warnings)


@pytest.mark.req("R-CACHE-VALIDATED")
async def test_priceless_search_is_never_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    bad_payload = copy.deepcopy(json.loads(load_text("search_milk.json")))
    for it in bad_payload["items"]:
        it["prices"]["priceRegular"] = 0
        it["prices"]["price"] = 0
    good_text = load_text("search_milk.json")
    replies = iter([(200, json.dumps(bad_payload), "moscow"), (200, good_text, "moscow")])
    calls = stub_cdp(monkeypatch, lambda m, p, b: next(replies))

    first = await server.lenta_search(query="молоко 3.2%", limit=10)
    assert first.meta.healthy is False
    assert all(it.price_rub is None for it in first.items)

    second = await server.lenta_search(query="молоко 3.2%", limit=10)
    assert len(calls) == 2
    assert second.meta.healthy is True
    assert second.items[0].price_rub == 284.29


@pytest.mark.req("R-INPUT-TRUST")
async def test_lenta_card_rejects_foreign_url_before_cdp(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = stub_cdp(monkeypatch, lambda m, p, b: (200, load_text("card_milk.json"), "moscow"))
    for bad in ("https://evil.example/product/moloko-359472/", "000000", "file:///etc/passwd"):
        with pytest.raises(ToolError) as exc_info:
            await server.lenta_card(product_id_or_url=bad)
        assert error_payload(exc_info.value)["error"] == "bad_request"
    assert calls == []


@pytest.mark.req("R-ERRORS")
async def test_lenta_error_mapping(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_cdp(monkeypatch, lambda m, p, b: (404, '{"message":"Товар не найден"}', "moscow"))
    with pytest.raises(ToolError) as exc_info:
        await server.lenta_card(product_id_or_url="999999999")
    assert error_payload(exc_info.value)["error"] == "not_found"

    stub_cdp(monkeypatch, lambda m, p, b: (429, "Too many requests", "moscow"))
    with pytest.raises(ToolError) as exc_info:
        await server.lenta_search(query="молоко")
    assert error_payload(exc_info.value)["error"] == "rate_limited"

    stub_cdp(monkeypatch, lambda m, p, b: (401, '<script src="/__qrator/qauth.js"></script>', "moscow"))
    with pytest.raises(ToolError) as exc_info:
        await server.lenta_search(query="молоко")
    assert error_payload(exc_info.value)["error"] == "challenge_required"

    def raise_timeout(m: str, p: str, b: Any) -> tuple[int, str, str]:
        raise_tool_error(UpstreamTimeoutError("lenta_search: timed out", provider="lenta"))
        raise AssertionError("unreachable")

    stub_cdp(monkeypatch, raise_timeout)
    with pytest.raises(ToolError) as exc_info:
        await server.lenta_search(query="молоко")
    assert error_payload(exc_info.value)["error"] == "timeout"


@pytest.mark.req("R-SELFCHECK-GATES-PRICE")
async def test_lenta_selfcheck_tri_state_and_uncached(monkeypatch: pytest.MonkeyPatch) -> None:
    milk_text = load_text("search_milk.json")
    card_text = load_text("card_milk.json")

    def ok_handler(m: str, p: str, b: Any) -> tuple[int, str, str]:
        if p.endswith("/catalog/items"):
            return 200, milk_text, "moscow"
        return 200, card_text, "moscow"

    calls = stub_cdp(monkeypatch, ok_handler)
    await server.lenta_search(query="молоко 3.2%", limit=5)
    assert len(calls) == 1

    res_ok = await server.lenta_selfcheck()
    assert res_ok.status == "success"
    assert res_ok.checks["search"].state == "healthy"
    assert res_ok.checks["card"].state == "healthy"
    assert len(calls) == 3

    # Priceless search -> drift_detected via R.price_gate!
    stripped = copy.deepcopy(json.loads(milk_text))
    for it in stripped["items"]:
        it["prices"]["priceRegular"] = 0
        it["prices"]["price"] = 0
    stub_cdp(monkeypatch, lambda m, p, b: (200, json.dumps(stripped), "moscow"))
    res_drift = await server.lenta_selfcheck()
    assert res_drift.status == "drift_detected"
    assert res_drift.checks["search"].state == "drift"
    assert res_drift.checks["search"].reason == "no_prices"

    # Challenge or rate limit -> inconclusive!
    def raise_challenge(m: str, p: str, b: Any) -> tuple[int, str, str]:
        raise_tool_error(ChallengeRequiredError("Qrator challenge did not clear", provider="lenta"))
        raise AssertionError("unreachable")

    stub_cdp(monkeypatch, raise_challenge)
    res_inc = await server.lenta_selfcheck()
    assert res_inc.status == "inconclusive"
    assert res_inc.checks["search"].state == "inconclusive"
    assert res_inc.checks["search"].reason == "challenge_required"

    def raise_rl(m: str, p: str, b: Any) -> tuple[int, str, str]:
        raise_tool_error(RateLimitedError("lenta"))
        raise AssertionError("unreachable")

    stub_cdp(monkeypatch, raise_rl)
    res_rl = await server.lenta_selfcheck()
    assert res_rl.status == "inconclusive"
    assert res_rl.checks["search"].reason == "rate_limited"
