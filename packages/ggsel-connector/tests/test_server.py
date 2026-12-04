"""Offline tool, cooldown, cache, selfcheck, and schema tests for GGSel."""

from __future__ import annotations

import copy
import json
import re
import tomllib
import warnings
from pathlib import Path
from typing import Any

import httpx
import mcp_core
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from fastmcp.tools import Tool
from ggsel_connector import server
from mcp.shared.exceptions import MCPDeprecationWarning
from mcp_core.output_schema import registered_tools
from mcp_core.pacing import host_cooldowns
from mcp_core.sources import MARKETPLACE_PRICE_WORDING
from mcp_core.transport.http_tier import BodyTooLargeError

FIXTURES = Path(__file__).parent / "fixtures"
REPO_ROOT = Path(__file__).resolve().parents[3]


def load_text(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def load_json(name: str) -> Any:
    return json.loads(load_text(name))


def error_payload(err: ToolError) -> dict[str, Any]:
    return json.loads(str(err))


@pytest.fixture(autouse=True)
def clear_state(monkeypatch: pytest.MonkeyPatch) -> None:
    server._cache.clear()
    server._pacer.reset()
    host_cooldowns().reset()
    monkeypatch.setattr(server, "_min_gap", 0.0)
    yield
    server._cache.clear()
    server._pacer.reset()
    host_cooldowns().reset()


def stub_request(
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    body: str,
    *,
    retry_after: float | None = None,
    captured: list[dict[str, Any]] | None = None,
) -> None:
    async def fake_req(
        client: Any,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> tuple[int, str, float | None]:
        active = host_cooldowns().active(server.API_HOST)
        if active is not None:
            from mcp_core.errors import RateLimitedError, raise_tool_error

            raise_tool_error(RateLimitedError("ggsel", retry_after_s=active.remaining_s))
        if captured is not None:
            captured.append({"method": method, "url": url, "params": params, "json": json_body})
        return status, body, retry_after

    monkeypatch.setattr(server, "_request_text_with_retries", fake_req)


# ----------------------------------------------------------- contract / wire --


@pytest.mark.req("R-GGSEL-CONNECTOR.hosts-identity")
def test_version_and_skills_parity() -> None:
    pyproject = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["version"] == server.SERVER_VERSION == mcp_core.__version__

    primary = REPO_ROOT / "skills" / "ggsel-connector" / "SKILL.md"
    mirror = REPO_ROOT / "dsh" / "skills" / "ggsel-connector" / "SKILL.md"
    assert primary.is_file() and mirror.is_file()
    raw = primary.read_bytes()
    assert raw == mirror.read_bytes()
    assert b"\r" not in raw
    text = raw.decode("utf-8")
    assert "never 0" in text.lower().replace("`", "")
    assert "RU_MARKETPLACE_MCP_FULL=1" in text
    assert {"ggsel_search", "ggsel_card", "ggsel_selfcheck"} <= set(re.findall(r"\bggsel_[a-z0-9_]+\b", text))


@pytest.mark.req("R-GGSEL-CONNECTOR.hosts-identity")
async def test_mcp_surface_annotations_and_schemas() -> None:
    async with Client(server.mcp) as client:
        tools = await client.list_tools()

    assert {t.name for t in tools} == {"ggsel_search", "ggsel_card"}
    for tool in tools:
        assert tool.annotations is not None
        assert tool.annotations.readOnlyHint is True
        assert tool.annotations.destructiveHint is False
        assert tool.annotations.idempotentHint is True
        assert tool.annotations.openWorldHint is True
        desc = tool.description or ""
        assert f"Full field list and error codes: `guide://ggsel/{tool.name}`." in desc
        assert "## Return Format" not in desc

    checked_discount = 0
    for tool in registered_tools(server.mcp):
        schema = Tool.from_function(tool.fn).output_schema or {}
        text_dump = json.dumps(schema, ensure_ascii=False)
        if "old_price_rub" in text_dump:
            assert MARKETPLACE_PRICE_WORDING in text_dump
            checked_discount += 1
    assert checked_discount >= 2


@pytest.mark.req("R-GGSEL-CONNECTOR.prices-currency")
async def test_search_no_mcp_logging_deprecation(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_request(monkeypatch, 200, load_text("search_cyberpunk_live.json"))
    monkeypatch.setattr(server.mcp, "client_log_level", "debug")
    with warnings.catch_warnings():
        warnings.simplefilter("error", MCPDeprecationWarning)
        async with Client(server.mcp) as client:
            reply = await client.call_tool("ggsel_search", {"query": "Cyberpunk 2077"})
            assert reply.structured_content is not None
            assert reply.structured_content["items"][0]["price_rub"] == 851.0


# ------------------------------------------------ search, card, currency --


@pytest.mark.req("R-GGSEL-CONNECTOR.prices-currency")
async def test_search_card_currencies_all_oos_and_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[dict[str, Any]] = []
    stub_request(monkeypatch, 200, load_text("search_cyberpunk_live.json"), captured=seen)

    res = await server.ggsel_search(query="Cyberpunk 2077", limit=5, sort="price_asc", currency="RUB")
    assert res.meta.healthy is True
    assert res.returned == 5
    assert res.has_next_page is True
    assert res.next_cursor is not None
    assert res.items[0].price_rub == 851.0
    assert seen[0]["json"]["sort"] == "sortByPriceUp"

    # Non-RUB USD card stays healthy with price_rub=None
    stub_request(monkeypatch, 200, load_text("card_cyberpunk_live.json"))
    card_usd = await server.ggsel_card(product_id_or_url="https://ggsel.net/catalog/product/3992406", currency="USD")
    assert card_usd.meta.healthy is True
    assert card_usd.price_rub is None
    assert card_usd.price_native == 10.27
    assert card_usd.currency == "USD"

    # All-inactive search stays healthy=True with info:all_out_of_stock
    all_oos = copy.deepcopy(load_json("search_cyberpunk_live.json"))
    for it in all_oos["data"]["items"]:
        it["is_active"] = False
    stub_request(monkeypatch, 200, json.dumps(all_oos))
    oos_res = await server.ggsel_search(query="Cyberpunk OOS", limit=5)
    assert oos_res.meta.healthy is True
    assert all(it.price_rub is None and it.old_price_rub is None for it in oos_res.items)
    assert any(w.startswith("info:all_out_of_stock:") for w in oos_res.meta.warnings)

    # Honest empty search stays healthy=True with info:no_results
    stub_request(monkeypatch, 200, load_text("search_empty_live.json"))
    empty_res = await server.ggsel_search(query="zzzznonexistent99999")
    assert empty_res.meta.healthy is True
    assert empty_res.returned == 0
    assert empty_res.has_next_page is False
    assert any(w.startswith("info:no_results:") for w in empty_res.meta.warnings)


@pytest.mark.req("R-GGSEL-CONNECTOR.delivery-clarity")
async def test_search_asc_and_card_surface_delivery_traps(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_request(monkeypatch, 200, load_text("search_cyberpunk_asc_live.json"))
    res = await server.ggsel_search(query="Cyberpunk 2077", sort="price_asc", limit=5)
    assert res.meta.healthy is True
    assert res.items[0].delivery_type == "shared_account"
    assert res.items[3].delivery_type == "offline_activation"

    stub_request(monkeypatch, 200, load_text("card_shared_account_live.json"))
    card = await server.ggsel_card(product_id_or_url="104192897")
    assert card.delivery_type == "shared_account"
    assert card.price_rub == 90.0


@pytest.mark.req("R-GGSEL-CONNECTOR.hosts-identity")
async def test_card_rejects_bad_urls_and_mismatched_id(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[dict[str, Any]] = []
    stub_request(monkeypatch, 200, load_text("card_cyberpunk_live.json"), captured=seen)

    for bad in (
        "https://api.ggsel.com/goods/3992406",
        "https://ggsel.net:8443/catalog/product/3992406",
        "https://ggsel.net./catalog/product/3992406",
        "https://user:pass@ggsel.net/catalog/product/3992406",
    ):
        with pytest.raises(ToolError) as exc:
            await server.ggsel_card(product_id_or_url=bad)
        assert error_payload(exc.value)["error"] == "bad_request"
    assert seen == []

    # Returned card ID mismatch -> parser_drift and NEVER cached
    with pytest.raises(ToolError) as exc_m:
        await server.ggsel_card(product_id_or_url="111222333")
    assert error_payload(exc_m.value)["error"] == "parser_drift"
    assert len(server._cache) == 0


# ------------------------------ errors, cooldowns, pacer, cache, selfcheck --


@pytest.mark.req("R-GGSEL-CONNECTOR.errors-cooldown-cache-selfcheck")
async def test_429_cooldown_fast_fail_and_200_recovery() -> None:
    attempts = 0

    def handler_429(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(429, text="Too Many Requests", headers={"Retry-After": "40"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler_429)) as client:
        status, _text, delay = await server._request_text_with_retries(
            client,
            "POST",
            server.SEARCH_ENDPOINT,
            json_body={"search_term": "Cyberpunk"},
            max_bytes=10_000,
            retries=2,
            backoff_s=0.0,
        )
    assert status == 429
    assert delay == 40.0
    assert attempts == 1, "HTTP 429 must never be retried"
    assert server._pacer.consecutive_refusals == 1
    assert host_cooldowns().active(server.API_HOST) is not None

    # Fast-fail during active cooldown with ZERO network I/O
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler_429)) as client:
        with pytest.raises(ToolError) as exc:
            await server._request_text_with_retries(
                client,
                "POST",
                server.SEARCH_ENDPOINT,
                json_body={"search_term": "Cyberpunk"},
                max_bytes=10_000,
                retries=2,
                backoff_s=0.0,
            )
    assert error_payload(exc.value)["error"] == "rate_limited"
    assert attempts == 1

    # Valid 200 clears cooldown and resets pacer
    server._decode_json_body(load_text("search_empty_live.json"), "ggsel_search", 200)
    assert server._pacer.consecutive_refusals == 0
    assert host_cooldowns().active(server.API_HOST) is None


@pytest.mark.req("R-GGSEL-CONNECTOR.errors-cooldown-cache-selfcheck")
async def test_single_http_429_via_tool_records_refusal_and_cooldown_once(monkeypatch: pytest.MonkeyPatch) -> None:
    attempts = 0

    def handler_429(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(429, text="Too Many Requests", headers={"Retry-After": "40"})

    monkeypatch.setattr(
        server,
        "build_client",
        lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(handler_429)),
    )
    with pytest.raises(ToolError) as exc:
        await server.ggsel_search(query="Cyberpunk 2077")
    err = error_payload(exc.value)
    assert err["error"] == "rate_limited"
    assert err["retry_after_s"] == 40.0
    assert attempts == 1
    assert server._pacer.consecutive_refusals == 1
    cd = host_cooldowns().active(server.API_HOST)
    assert cd is not None
    assert cd.opens == 1

    with pytest.raises(ToolError) as exc2:
        await server.ggsel_search(query="Cyberpunk 2077")
    assert error_payload(exc2.value)["error"] == "rate_limited"
    assert attempts == 1
    assert server._pacer.consecutive_refusals == 1
    cd2 = host_cooldowns().active(server.API_HOST)
    assert cd2 is not None and cd2.opens == 1


@pytest.mark.req("R-GGSEL-CONNECTOR.errors-cooldown-cache-selfcheck")
async def test_error_classification_cache_and_selfcheck(monkeypatch: pytest.MonkeyPatch) -> None:
    # 429 without Retry-After defaults to 30.0s
    stub_request(monkeypatch, 429, "Too Many Requests", retry_after=None)
    with pytest.raises(ToolError) as exc_429:
        await server.ggsel_search(query="Cyberpunk 2077")
    err_429 = error_payload(exc_429.value)
    assert err_429["error"] == "rate_limited"
    assert err_429["retry_after_s"] == 30.0
    host_cooldowns().reset()

    # WAF HTML on 200 -> transport_down (not drift)
    stub_request(monkeypatch, 200, "<html>Qrator verification</html>")
    with pytest.raises(ToolError) as exc_waf:
        await server.ggsel_search(query="Cyberpunk 2077")
    assert error_payload(exc_waf.value)["error"] == "transport_down"

    # Non-JSON non-challenge -> parser_drift
    stub_request(monkeypatch, 200, "<html><body>broken</body></html>")
    with pytest.raises(ToolError) as exc_drift:
        await server.ggsel_search(query="Cyberpunk 2077")
    assert error_payload(exc_drift.value)["error"] == "parser_drift"

    # 404 card -> not_found, uncached
    stub_request(monkeypatch, 404, '{"success":false,"data":[],"message":"not found"}')
    with pytest.raises(ToolError) as exc_nf:
        await server.ggsel_card(product_id_or_url="999999999")
    assert error_payload(exc_nf.value)["error"] == "not_found"
    assert len(server._cache) == 0

    # Timeout and BodyTooLargeError
    async def raise_to(*args: Any, **kwargs: Any) -> Any:
        raise httpx.ReadTimeout("timed out")

    monkeypatch.setattr(server, "_request_text_with_retries", raise_to)
    with pytest.raises(ToolError) as exc_to:
        await server.ggsel_search(query="Cyberpunk 2077")
    assert error_payload(exc_to.value)["error"] == "timeout"

    async def raise_cap(*args: Any, **kwargs: Any) -> Any:
        raise BodyTooLargeError(4_000_000)

    monkeypatch.setattr(server, "_request_text_with_retries", raise_cap)
    with pytest.raises(ToolError) as exc_cap:
        await server.ggsel_card(product_id_or_url="3992406")
    assert error_payload(exc_cap.value)["error"] == "transport_down"

    # Priceless active search is unhealthy and never cached
    priceless = copy.deepcopy(load_json("search_cyberpunk_live.json"))
    for it in priceless["data"]["items"]:
        it["price_wmr"] = "0"
        it["price_wmz"] = "0"
        it["price_wme"] = "0"
    stub_request(monkeypatch, 200, json.dumps(priceless))
    bad_res = await server.ggsel_search(query="Cyberpunk 2077")
    assert bad_res.meta.healthy is False
    assert len(server._cache) == 0

    # Selfcheck chains search -> card, bypasses cache, and gates on R.price_gate
    search_body = load_text("search_cyberpunk_live.json")
    card_body = load_text("card_cyberpunk_live.json")

    async def fake_chain(client: Any, method: str, url: str, **kw: Any) -> tuple[int, str, float | None]:
        if "/goods/3992406" in url:
            return 200, card_body, None
        return 200, search_body, None

    monkeypatch.setattr(server, "_request_text_with_retries", fake_chain)
    sc1 = await server.ggsel_selfcheck()
    assert sc1.status == "success"
    assert sc1.checks["search"].state == "healthy"
    assert sc1.checks["card"].state == "healthy"
    assert len(server._cache) == 0

    stub_request(monkeypatch, 200, json.dumps(priceless))
    sc2 = await server.ggsel_selfcheck()
    assert sc2.status == "drift_detected"
    assert sc2.checks["search"].state == "drift"
    assert sc2.checks["search"].model_dump().get("reason") == "no_prices"
