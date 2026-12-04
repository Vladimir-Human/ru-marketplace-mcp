"""Offline tool, redirect, cooldown, cache, selfcheck, and schema tests for WMCentre."""

from __future__ import annotations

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
from mcp.shared.exceptions import MCPDeprecationWarning
from mcp_core.output_schema import registered_tools
from mcp_core.pacing import host_cooldowns
from mcp_core.sources import MARKETPLACE_PRICE_WORDING
from mcp_core.transport.http_tier import BodyTooLargeError
from wmcentre_connector import server

FIXTURES = Path(__file__).parent / "fixtures"
REPO_ROOT = Path(__file__).resolve().parents[3]


def load_html(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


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


def stub_sequence(
    monkeypatch: pytest.MonkeyPatch,
    responses: list[tuple[int, str, str | None, float | None]],
    *,
    captured: list[str] | None = None,
) -> None:
    idx = 0

    async def fake_get(client: Any, url: str, **kwargs: Any) -> tuple[int, str, str | None, float | None]:
        nonlocal idx
        active = host_cooldowns().active(server.FETCH_HOST)
        if active is not None:
            from mcp_core.errors import RateLimitedError, raise_tool_error

            raise_tool_error(RateLimitedError("wmcentre", retry_after_s=active.remaining_s))
        if captured is not None:
            captured.append(url)
        pos = min(idx, len(responses) - 1)
        idx += 1
        return responses[pos]

    monkeypatch.setattr(server, "_get_html_once", fake_get)


# ----------------------------------------------------------- contract / wire --


@pytest.mark.req("R-WMCENTRE-CONNECTOR.hosts-identity")
def test_version_and_skills_parity() -> None:
    pyproject = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["version"] == server.SERVER_VERSION == mcp_core.__version__

    primary = REPO_ROOT / "skills" / "wmcentre-connector" / "SKILL.md"
    mirror = REPO_ROOT / "dsh" / "skills" / "wmcentre-connector" / "SKILL.md"
    assert primary.is_file() and mirror.is_file()
    raw = primary.read_bytes()
    assert raw == mirror.read_bytes()
    assert b"\r" not in raw
    text = raw.decode("utf-8")
    assert "never 0" in text.lower().replace("`", "")
    assert "RU_MARKETPLACE_MCP_FULL=1" in text
    assert {"wmcentre_search", "wmcentre_card", "wmcentre_selfcheck"} <= set(
        re.findall(r"\bwmcentre_[a-z0-9_]+\b", text)
    )


@pytest.mark.req("R-WMCENTRE-CONNECTOR.hosts-identity")
async def test_mcp_surface_annotations_and_schemas() -> None:
    async with Client(server.mcp) as client:
        tools = await client.list_tools()

    assert {t.name for t in tools} == {"wmcentre_search", "wmcentre_card"}
    for tool in tools:
        assert tool.annotations is not None
        assert tool.annotations.readOnlyHint is True
        assert tool.annotations.destructiveHint is False
        assert tool.annotations.idempotentHint is True
        assert tool.annotations.openWorldHint is True
        desc = tool.description or ""
        assert f"Full field list and error codes: `guide://wmcentre/{tool.name}`." in desc
        assert "## Return Format" not in desc

    checked_discount = 0
    for tool in registered_tools(server.mcp):
        schema = Tool.from_function(tool.fn).output_schema or {}
        text_dump = json.dumps(schema, ensure_ascii=False)
        if "old_price_rub" in text_dump:
            assert MARKETPLACE_PRICE_WORDING in text_dump
            checked_discount += 1
    assert checked_discount >= 2


@pytest.mark.req("R-WMCENTRE-CONNECTOR.prices-currency")
async def test_search_no_mcp_logging_deprecation(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_sequence(
        monkeypatch,
        [
            (301, "", "https://wmcentre.su/products/cyberpunk-2077", None),
            (200, load_html("search_cyberpunk_live.html"), None, None),
        ],
    )
    monkeypatch.setattr(server.mcp, "client_log_level", "debug")
    with warnings.catch_warnings():
        warnings.simplefilter("error", MCPDeprecationWarning)
        async with Client(server.mcp) as client:
            reply = await client.call_tool("wmcentre_search", {"query": "Cyberpunk 2077"})
            assert reply.structured_content is not None
            assert reply.structured_content["items"][0]["price_rub"] == 650.0


# ------------------------------------------------ search, card, currency --


@pytest.mark.req("R-WMCENTRE-CONNECTOR.prices-currency")
async def test_search_pagination_redirect_card_oos_and_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []
    stub_sequence(
        monkeypatch,
        [
            (301, "", "https://wmcentre.su/products/cyberpunk-2077", None),
            (200, load_html("search_cyberpunk_live.html"), None, None),
        ],
        captured=seen,
    )

    res = await server.wmcentre_search(query="Cyberpunk 2077", page=2, limit=5)
    assert seen == [
        "https://wmcentre.su/search?searchstr=Cyberpunk+2077",
        "https://wmcentre.su/products/cyberpunk-2077-p2",
    ]
    assert res.meta.healthy is True
    assert res.returned == 5
    assert res.items[0].price_rub == 650.0

    # Honest empty search stays healthy=True with info:no_results
    stub_sequence(
        monkeypatch,
        [
            (301, "", "https://wmcentre.su/products/zzzznonexistent99999", None),
            (200, load_html("search_empty_live.html"), None, None),
        ],
    )
    empty_res = await server.wmcentre_search(query="zzzznonexistent99999")
    assert empty_res.meta.healthy is True
    assert empty_res.returned == 0
    assert any(w.startswith("info:no_results:") for w in empty_res.meta.warnings)

    # Out-of-stock card keeps price_rub=None, healthy=True, cacheable
    oos_html = load_html("card_bastion_offline_live.html").replace(
        "http://schema.org/InStock", "http://schema.org/OutOfStock"
    )
    stub_sequence(monkeypatch, [(200, oos_html, None, None)])
    card_oos = await server.wmcentre_card(product_id_or_url="https://wmcentre.net/item/6482767")
    assert card_oos.in_stock is False
    assert card_oos.price_rub is None
    assert card_oos.meta.healthy is True
    assert any(w.startswith("info:out_of_stock:") for w in card_oos.meta.warnings)


@pytest.mark.req("R-WMCENTRE-CONNECTOR.delivery-clarity")
async def test_card_surfaces_offline_activation_and_feedback_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_sequence(
        monkeypatch,
        [
            (301, "", "https://wmcentre.su/item/cyberpunk-2077-ps4-rus-p3-aktivatsiya-3564688", None),
            (200, load_html("card_cyberpunk_ps4_live.html"), None, None),
        ],
    )
    card = await server.wmcentre_card(product_id_or_url="3564688")
    assert card.meta.healthy is True
    assert card.delivery_type == "offline_activation"
    assert card.price_rub == 650.0
    assert card.good_feedback == 7
    assert card.bad_feedback == 0
    assert card.seller_name == "MegaGame"


@pytest.mark.req("R-WMCENTRE-CONNECTOR.hosts-identity")
async def test_card_rejects_bad_urls_offhost_redirect_and_id_mismatch(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []
    stub_sequence(monkeypatch, [(200, load_html("card_bastion_offline_live.html"), None, None)], captured=seen)

    for bad in (
        "https://example.com/item/6482767",
        "https://wmcentre.su:8443/item/6482767",
        "https://wmcentre.su./item/6482767",
        "https://user:pass@wmcentre.net/item/6482767",
    ):
        with pytest.raises(ToolError) as exc:
            await server.wmcentre_card(product_id_or_url=bad)
        assert error_payload(exc.value)["error"] == "bad_request"
    assert seen == []

    # Off-host redirect refused -> transport_down
    stub_sequence(monkeypatch, [(302, "", "https://evil.example/item/6482767", None)])
    with pytest.raises(ToolError) as exc_redir:
        await server.wmcentre_card(product_id_or_url="6482767")
    assert error_payload(exc_redir.value)["error"] == "transport_down"

    # Returned card ID mismatch -> parser_drift and uncached
    stub_sequence(monkeypatch, [(200, load_html("card_bastion_offline_live.html"), None, None)])
    with pytest.raises(ToolError) as exc_m:
        await server.wmcentre_card(product_id_or_url="111222333")
    assert error_payload(exc_m.value)["error"] == "parser_drift"
    assert len(server._cache) == 0


# ------------------------------ errors, cooldowns, pacer, cache, selfcheck --


@pytest.mark.req("R-WMCENTRE-CONNECTOR.errors-cooldown-cache-selfcheck")
async def test_429_cooldown_fast_fail_and_200_recovery() -> None:
    attempts = 0

    def handler_429(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(429, text="Too Many Requests", headers={"Retry-After": "35"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler_429)) as client:
        status, _text, _loc, delay = await server._get_html_once(
            client,
            server.SEARCH_URL,
            max_bytes=10_000,
            retries=2,
            backoff_s=0.0,
        )
    assert status == 429
    assert delay == 35.0
    assert attempts == 1, "HTTP 429 must never be retried"
    assert server._pacer.consecutive_refusals == 1
    assert host_cooldowns().active(server.FETCH_HOST) is not None

    # Second call during active cooldown fast-fails with ZERO network I/O
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler_429)) as client:
        with pytest.raises(ToolError) as exc:
            await server._get_html_once(
                client,
                server.SEARCH_URL,
                max_bytes=10_000,
                retries=2,
                backoff_s=0.0,
            )
    assert error_payload(exc.value)["error"] == "rate_limited"
    assert attempts == 1


@pytest.mark.req("R-WMCENTRE-CONNECTOR.errors-cooldown-cache-selfcheck")
async def test_single_http_429_via_tool_records_refusal_and_cooldown_once(monkeypatch: pytest.MonkeyPatch) -> None:
    attempts = 0

    def handler_429(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(429, text="Too Many Requests", headers={"Retry-After": "35"})

    monkeypatch.setattr(
        server,
        "build_client",
        lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(handler_429)),
    )
    with pytest.raises(ToolError) as exc:
        await server.wmcentre_search(query="Cyberpunk 2077")
    err = error_payload(exc.value)
    assert err["error"] == "rate_limited"
    assert err["retry_after_s"] == 35.0
    assert attempts == 1
    assert server._pacer.consecutive_refusals == 1
    cd = host_cooldowns().active(server.FETCH_HOST)
    assert cd is not None
    assert cd.opens == 1

    with pytest.raises(ToolError) as exc2:
        await server.wmcentre_search(query="Cyberpunk 2077")
    assert error_payload(exc2.value)["error"] == "rate_limited"
    assert attempts == 1
    assert server._pacer.consecutive_refusals == 1
    cd2 = host_cooldowns().active(server.FETCH_HOST)
    assert cd2 is not None and cd2.opens == 1


@pytest.mark.req("R-WMCENTRE-CONNECTOR.errors-cooldown-cache-selfcheck")
async def test_error_classification_cache_and_selfcheck(monkeypatch: pytest.MonkeyPatch) -> None:
    # 429 without Retry-After defaults to 30.0s
    stub_sequence(monkeypatch, [(429, "Too Many Requests", None, None)])
    with pytest.raises(ToolError) as exc_429:
        await server.wmcentre_search(query="Cyberpunk 2077")
    err_429 = error_payload(exc_429.value)
    assert err_429["error"] == "rate_limited"
    assert err_429["retry_after_s"] == 30.0
    host_cooldowns().reset()

    # DDoS-Guard HTML on 200 -> transport_down (not drift)
    stub_sequence(monkeypatch, [(200, "<html><title>DDoS-Guard</title>Checking your browser</html>", None, None)])
    with pytest.raises(ToolError) as exc_waf:
        await server.wmcentre_search(query="Cyberpunk 2077")
    assert error_payload(exc_waf.value)["error"] == "transport_down"

    # Empty non-challenge HTML -> parser_drift
    stub_sequence(monkeypatch, [(200, "<html><body>completely changed markup</body></html>", None, None)])
    with pytest.raises(ToolError) as exc_drift:
        await server.wmcentre_search(query="Cyberpunk 2077")
    assert error_payload(exc_drift.value)["error"] == "parser_drift"

    # 404 card -> not_found
    stub_sequence(monkeypatch, [(404, "Not found", None, None)])
    with pytest.raises(ToolError) as exc_nf:
        await server.wmcentre_card(product_id_or_url="999999999")
    assert error_payload(exc_nf.value)["error"] == "not_found"

    # Timeout and BodyTooLargeError
    async def raise_to(*args: Any, **kwargs: Any) -> Any:
        raise httpx.ReadTimeout("timed out")

    monkeypatch.setattr(server, "_get_html_once", raise_to)
    with pytest.raises(ToolError) as exc_to:
        await server.wmcentre_search(query="Cyberpunk 2077")
    assert error_payload(exc_to.value)["error"] == "timeout"

    async def raise_cap(*args: Any, **kwargs: Any) -> Any:
        raise BodyTooLargeError(4_000_000)

    monkeypatch.setattr(server, "_get_html_once", raise_cap)
    with pytest.raises(ToolError) as exc_cap:
        await server.wmcentre_card(product_id_or_url="6482767")
    assert error_payload(exc_cap.value)["error"] == "transport_down"

    # Priceless search is unhealthy and never enters TTL cache
    priceless_html = re.sub(r"\d+\s*<span>₽</span>", "0 <span>₽</span>", load_html("search_cyberpunk_live.html"))
    stub_sequence(monkeypatch, [(200, priceless_html, None, None)])
    bad_res = await server.wmcentre_search(query="Cyberpunk 2077")
    assert bad_res.meta.healthy is False
    assert len(server._cache) == 0

    # Selfcheck chains search -> card, bypasses cache, and gates on R.price_gate
    search_html = load_html("search_cyberpunk_live.html")
    card_html = load_html("card_cyberpunk_ps4_live.html")

    async def fake_chain(client: Any, url: str, **kw: Any) -> tuple[int, str, str | None, float | None]:
        if "/item/3564688" in url:
            return 200, card_html, None, None
        return 200, search_html, None, None

    monkeypatch.setattr(server, "_get_html_once", fake_chain)
    sc1 = await server.wmcentre_selfcheck()
    assert sc1.status == "success"
    assert sc1.checks["search"].state == "healthy"
    assert sc1.checks["card"].state == "healthy"
    assert len(server._cache) == 0

    # Priceless search -> drift(no_prices) without cache replay
    stub_sequence(monkeypatch, [(200, priceless_html, None, None)])
    sc2 = await server.wmcentre_selfcheck()
    assert sc2.status == "drift_detected"
    assert sc2.checks["search"].state == "drift"
    assert sc2.checks["search"].model_dump().get("reason") == "no_prices"
