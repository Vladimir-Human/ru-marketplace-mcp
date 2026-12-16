"""Offline tool-layer tests for the VkusVill MCP connector.

Only the HTTP transport function (``get_text_with_retries``) is replaced; real
trimmed HTML fixtures, real parsers, real validation, real caching, and real
FastMCP client schemas run end-to-end.
"""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path
from typing import Any

import httpx
import mcp_core
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from mcp_core.output_schema import registered_tools
from vkusvill_connector import __version__, server

FIXTURES = Path(__file__).parent / "fixtures"


def load(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def error_payload(exc: ToolError) -> dict[str, Any]:
    return json.loads(str(exc))


@pytest.fixture(autouse=True)
def reset_state(monkeypatch: pytest.MonkeyPatch):
    server._cache.clear()
    monkeypatch.setattr(server._limiter, "min_gap_s", 0.0)
    yield
    server._cache.clear()


def stub_get(
    monkeypatch: pytest.MonkeyPatch,
    replies: dict[str, tuple[int, str] | Exception],
) -> list[str]:
    """Narrow transport-only fake for ``server.get_text_with_retries``."""
    calls: list[str] = []

    async def fake_get(client: Any, url: str, **kwargs: Any) -> tuple[int, str]:
        calls.append(url)
        for needle, reply in replies.items():
            if needle in url:
                if isinstance(reply, Exception):
                    raise reply
                return reply
        raise AssertionError(f"unexpected get_text_with_retries URL: {url}")

    monkeypatch.setattr(server, "get_text_with_retries", fake_get)
    return calls


# ----------------------------------------------------------- contract/meta ----


@pytest.mark.req("R-TOOL-SCHEMA")
async def test_version_tools_annotations_and_guide_pointers() -> None:
    pyproject = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["version"] == server.SERVER_VERSION == __version__ == mcp_core.__version__

    async with Client(server.mcp) as client:
        tools = await client.list_tools()

    assert {t.name for t in tools} == {"vkusvill_search", "vkusvill_card"}
    for tool in tools:
        assert isinstance(tool.title, str) and tool.title.strip()
        assert tool.annotations is not None
        assert tool.annotations.readOnlyHint is True
        assert tool.annotations.destructiveHint is False
        assert tool.annotations.idempotentHint is True
        assert tool.annotations.openWorldHint is True
        desc = tool.description or ""
        assert len(desc) <= 1600
        assert f"Full field list and error codes: `guide://vkusvill/{tool.name}`." in desc
        assert "## Return Format" not in desc and "## Error Format" not in desc
        for param, prop in tool.inputSchema.get("properties", {}).items():
            assert isinstance(prop.get("description"), str) and prop["description"].strip(), f"{tool.name}.{param}"


@pytest.mark.req("R-MARKETPLACE-PRICE-WORDING")
def test_old_price_fields_include_shared_provenance_wording() -> None:
    from fastmcp.tools import Tool

    phrase = "as the marketplace shows it; not a verified previous price"
    found = 0
    for tool in registered_tools(server.mcp):
        schema = Tool.from_function(tool.fn).output_schema or {}
        blob = json.dumps(schema, ensure_ascii=False)
        assert '"old_price_rub"' in blob
        found += 1
        for defs in (schema.get("$defs") or {}).values():
            if "old_price_rub" in (defs.get("properties") or {}):
                assert phrase in defs["properties"]["old_price_rub"].get("description", "")
        if "old_price_rub" in (schema.get("properties") or {}):
            assert phrase in schema["properties"]["old_price_rub"].get("description", "")
    assert found == 2


@pytest.mark.req("R-NO-PERSONAL-DATA")
def test_output_schemas_contain_zero_personal_fields() -> None:
    from fastmcp.tools import Tool

    sensitive = re.compile(
        r"user|author|name|phone|e_?mail|contact|reviewer|owner|^(?:seller|vendor|merchant|shop|agent|publisher)$|(?:^|_)inn$",
        re.IGNORECASE,
    )
    hits: list[str] = []

    def walk(node: Any, prefix: str) -> None:
        if isinstance(node, dict):
            for fname in node.get("properties", {}):
                if sensitive.search(fname):
                    hits.append(f"{prefix}.{fname}")
            for k, v in node.items():
                if k in {"$defs", "definitions"} and isinstance(v, dict):
                    for dname, dbody in v.items():
                        walk(dbody, dname)
                else:
                    walk(v, prefix)
        elif isinstance(node, list):
            for item in node:
                walk(item, prefix)

    for tool in registered_tools(server.mcp):
        walk(Tool.from_function(tool.fn).output_schema, tool.name)
    assert hits == []


# ----------------------------------------------------------- vkusvill_search ----


@pytest.mark.req("R-VKUSVILL-CONNECTOR", "R-VKUSVILL-CONNECTOR.isolation")
async def test_search_returns_parsed_items_from_real_fixture_and_caches_valid_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = stub_get(monkeypatch, {"/search/?q=": (200, load("search_milk.html"))})

    res1 = await server.vkusvill_search(query="молоко 3.2%", page=1, limit=2)
    res2 = await server.vkusvill_search(query="молоко 3.2%", page=1, limit=2)

    assert len(calls) == 1  # second call served from validated TTL cache
    assert res1.returned == 2
    assert res1.total_available == 264
    assert res1.page_count == 11
    assert res1.has_next_page is True
    assert res1.meta.healthy is True
    assert res1.items[0].product_id == "49759"
    assert res1.items[0].price_rub == 115.0
    assert res1.items[0].volume_ml == 1000.0
    assert res2.items[0].product_id == "49759"


@pytest.mark.req("R-VKUSVILL-CONNECTOR", "R-VKUSVILL-CONNECTOR.empty")
async def test_search_empty_result_is_healthy_with_info_warning(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_get(monkeypatch, {"/search/?q=": (200, load("search_empty.html"))})

    res = await server.vkusvill_search(query="zzzxxyy99887766qqq")

    assert res.returned == 0
    assert res.items == []
    assert res.total_available == 0
    assert res.meta.healthy is True
    assert any(w.startswith("info:no_results:") for w in res.meta.warnings)


@pytest.mark.req("R-VKUSVILL-CONNECTOR", "R-VKUSVILL-CONNECTOR.prices")
async def test_search_discounts_keeps_single_unit_and_wholesale_separate(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_get(monkeypatch, {"/search/?q=": (200, load("search_discounts.html"))})

    res = await server.vkusvill_search(query="скидки", limit=5)

    assert res.meta.healthy is True
    assert res.returned == 3
    by_id = {item.product_id: item for item in res.items}
    assert by_id["92177"].price_rub == 82.0
    assert by_id["92177"].wholesale_price_rub == 72.0
    assert by_id["92177"].old_price_rub is None
    assert by_id["56687"].price_rub == 66.0
    assert by_id["56687"].old_price_rub == 110.0


@pytest.mark.req("R-INPUT-TRUST")
async def test_search_rejects_short_query_before_network(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = stub_get(monkeypatch, {})
    with pytest.raises(ToolError) as exc_info:
        await server.vkusvill_search(query=" ")
    assert error_payload(exc_info.value)["error"] == "bad_request"
    assert calls == []


# ------------------------------------------------------------- vkusvill_card ----


@pytest.mark.req("R-VKUSVILL-CONNECTOR", "R-VKUSVILL-CONNECTOR.isolation")
async def test_card_returns_real_milk_fixture_and_accepts_full_url(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = stub_get(monkeypatch, {"/goods/moloko-3-49759/": (200, load("card_milk.html"))})

    res = await server.vkusvill_card(slug_or_url="https://vkusvill.ru/goods/moloko-3-49759/")

    assert calls == ["https://vkusvill.ru/goods/moloko-3-49759/"]
    assert res.meta.healthy is True
    assert res.product_id == "49759"
    assert res.price_rub == 115.0
    assert res.volume_ml == 1000.0
    assert res.kcal_100g == 59.6


@pytest.mark.req("R-VKUSVILL-CONNECTOR", "R-VKUSVILL-CONNECTOR.prices")
async def test_card_orange_bulk_returns_single_unit_price_not_bulk(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_get(
        monkeypatch,
        {"/goods/syr-khrustyashchaya-motsarella-92177/": (200, load("card_orange_bulk.html"))},
    )

    res = await server.vkusvill_card(slug_or_url="syr-khrustyashchaya-motsarella-92177")

    assert res.meta.healthy is True
    assert res.price_rub == 82.0
    assert res.wholesale_price_rub == 72.0
    assert res.old_price_rub is None


@pytest.mark.req("R-INPUT-TRUST")
@pytest.mark.parametrize(
    "bad_input",
    [
        "https://evil.example/goods/moloko-3-49759/",
        "https://vkusvill.ru/goods/khity/",
        "49759",
        "../secret-1",
    ],
)
async def test_card_rejects_invalid_or_off_host_input_before_network(
    monkeypatch: pytest.MonkeyPatch, bad_input: str
) -> None:
    calls = stub_get(monkeypatch, {})
    with pytest.raises(ToolError) as exc_info:
        await server.vkusvill_card(slug_or_url=bad_input)
    assert error_payload(exc_info.value)["error"] == "bad_request"
    assert calls == []


# ----------------------------------------------------------- errors & cache ----


@pytest.mark.req("R-ERRORS")
async def test_timeout_caught_before_transport_error(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_get(monkeypatch, {"/search/?q=": httpx.ReadTimeout("timed out reading vkusvill.ru")})
    with pytest.raises(ToolError) as exc_info:
        await server.vkusvill_search(query="молоко")
    assert error_payload(exc_info.value)["error"] == "timeout"

    stub_get(monkeypatch, {"/search/?q=": httpx.ConnectError("connection reset")})
    with pytest.raises(ToolError) as exc_info2:
        await server.vkusvill_search(query="кефир")
    assert error_payload(exc_info2.value)["error"] == "transport_down"


@pytest.mark.req("R-ERRORS")
@pytest.mark.parametrize(
    ("status", "body", "expected_code"),
    [
        (429, "Too Many Requests", "rate_limited"),
        (404, "Страница не найдена", "not_found"),
        (401, '<script src="/__qrator/qauth_utm_v2d.js"></script>', "challenge_required"),
        (503, "Service Unavailable", "transport_down"),
        (200, "<html><body>Empty unrelated page</body></html>", "parser_drift"),
        (200, '<html><script src="/__qrator/qauth_utm_v2d.js"></script></html>', "challenge_required"),
    ],
)
async def test_http_and_parse_errors_map_to_distinct_codes(
    monkeypatch: pytest.MonkeyPatch, status: int, body: str, expected_code: str
) -> None:
    stub_get(monkeypatch, {"/goods/moloko-3-49759/": (status, body)})
    with pytest.raises(ToolError) as exc_info:
        await server.vkusvill_card(slug_or_url="moloko-3-49759")
    assert error_payload(exc_info.value)["error"] == expected_code


@pytest.mark.req("R-NO-FABRICATION")
@pytest.mark.req("R-VKUSVILL-CONNECTOR", "R-VKUSVILL-CONNECTOR.prices")
async def test_search_all_out_of_stock_is_healthy_and_clears_prices(monkeypatch: pytest.MonkeyPatch) -> None:
    oos_html = load("search_milk.html").replace("В корзину", "Нет в наличии")
    stub_get(monkeypatch, {"/search/?q=": (200, oos_html)})

    res = await server.vkusvill_search(query="молоко 3.2%", limit=5)

    assert res.returned == 3
    assert all(item.in_stock is False for item in res.items)
    assert all(item.price_rub is None and item.unit_price_rub is None for item in res.items)
    assert res.meta.healthy is True
    assert any(w.startswith("info:all_out_of_stock:") for w in res.meta.warnings)


@pytest.mark.req("R-NO-FABRICATION")
@pytest.mark.req("R-VKUSVILL-CONNECTOR", "R-VKUSVILL-CONNECTOR.prices")
async def test_card_out_of_stock_is_healthy_with_null_price_and_info_warning(monkeypatch: pytest.MonkeyPatch) -> None:
    oos_card = load("card_milk.html").replace("https://schema.org/InStock", "https://schema.org/OutOfStock", 1)
    stub_get(monkeypatch, {"/goods/moloko-3-49759/": (200, oos_card)})

    res = await server.vkusvill_card(slug_or_url="moloko-3-49759")

    assert res.in_stock is False
    assert res.price_rub is None
    assert res.unit_price_rub is None
    assert res.meta.healthy is True
    assert any(w.startswith("info:out_of_stock:") for w in res.meta.warnings)


@pytest.mark.req("R-CACHE-VALIDATED")
@pytest.mark.req("R-VKUSVILL-CONNECTOR", "R-VKUSVILL-CONNECTOR.isolation")
async def test_cart_stock_conflict_is_not_cached_and_recovers_on_mcp(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only the HTTP response is changed; the real MCP handler and TTL cache must recover."""
    path = "/goods/moloko-3-49759/"
    html = load("card_milk.html")
    replies = {path: (200, html.replace("В корзину", "Нет в наличии", 1))}
    calls = stub_get(monkeypatch, replies)
    args = {"slug_or_url": "moloko-3-49759"}
    async with Client(server.mcp) as client:
        first = (await client.call_tool("vkusvill_card", args)).structured_content
        assert first["in_stock"] is False and first["price_rub"] is None
        assert first["meta"]["healthy"] is False
        assert any(w.startswith("stock_conflict:") for w in first["meta"]["warnings"])
        replies[path] = (200, html)
        second = (await client.call_tool("vkusvill_card", args)).structured_content
        assert second["in_stock"] is True and second["price_rub"] == 115.0
        assert second["meta"]["healthy"] is True
        await client.call_tool("vkusvill_card", args)
    assert len(calls) == 2  # conflict rejected, repaired response cached


@pytest.mark.req("R-CACHE-VALIDATED")
async def test_warnings_are_bounded_by_resilience_bound_warnings(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_get(monkeypatch, {"/search/?q=": (200, load("search_milk.html"))})
    monkeypatch.setattr(server, "_search_warnings", lambda *a, **k: [f"warn_{i}: detail" for i in range(15)])

    res = await server.vkusvill_search(query="молоко 3.2%", limit=3)

    assert res.meta.healthy is False
    assert len(res.meta.warnings) == 10
    assert "warnings_truncated" in res.meta.warnings[-1]
    assert "suppressed" in res.meta.warnings[-1]

    stub_get(monkeypatch, {"/goods/moloko-3-49759/": (200, load("card_milk.html"))})
    monkeypatch.setattr(
        server, "_refused_price_warnings", lambda *a, **k: [f"card_warn_{i}: detail" for i in range(14)]
    )
    card = await server.vkusvill_card(slug_or_url="moloko-3-49759")
    assert card.meta.healthy is False
    assert len(card.meta.warnings) == 10
    assert "warnings_truncated" in card.meta.warnings[-1]


@pytest.mark.req("R-CACHE-VALIDATED")
async def test_priceless_or_unhealthy_pages_never_enter_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    broken_card = load("card_milk.html").replace("115&thinsp;", "0&thinsp;", 1)
    calls = stub_get(monkeypatch, {"/goods/moloko-3-49759/": (200, broken_card)})

    first = await server.vkusvill_card(slug_or_url="moloko-3-49759")
    second = await server.vkusvill_card(slug_or_url="moloko-3-49759")

    assert first.price_rub is None
    assert first.meta.healthy is False
    assert second.meta.healthy is False
    assert len(calls) == 2  # unhealthy card was NOT cached!


# -------------------------------------------------------------- selfcheck ----


@pytest.mark.req("R-SELFCHECK-GATES-PRICE")
async def test_selfcheck_bypasses_cache_chains_search_to_card_and_reports_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = stub_get(
        monkeypatch,
        {
            "/search/?q=": (200, load("search_milk.html")),
            "/goods/moloko-3-49759/": (200, load("card_milk.html")),
        },
    )

    # Warm cache first, then confirm selfcheck still hits the network for both search and card.
    await server.vkusvill_search(query=server._settings.selfcheck_query, page=1, limit=5)
    assert len(calls) == 1

    res = await server.vkusvill_selfcheck()

    assert len(calls) == 3  # bypassed cache for search + card
    assert res.status == "success"
    assert res.checks["search"].state == "healthy"
    assert res.checks["card"].state == "healthy"
    assert res.tool_count == 2


@pytest.mark.req("R-SELFCHECK-GATES-PRICE")
async def test_selfcheck_reports_drift_when_search_has_no_prices_or_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    priceless_search = re.sub(r"\d+&thinsp;", "0&thinsp;", load("search_milk.html"))
    stub_get(
        monkeypatch,
        {
            "/search/?q=": (200, priceless_search),
            "/goods/moloko-3-49759/": (200, load("card_milk.html")),
        },
    )
    res_no_price = await server.vkusvill_selfcheck()
    assert res_no_price.status == "drift_detected"
    assert res_no_price.checks["search"].state == "drift"
    assert res_no_price.checks["search"].reason == "no_prices"

    stub_get(monkeypatch, {"/search/?q=": (200, load("search_empty.html"))})
    res_empty = await server.vkusvill_selfcheck()
    assert res_empty.status == "drift_detected"
    assert res_empty.checks["search"].state == "drift"
    assert res_empty.checks["search"].reason == "empty_search"
    assert res_empty.checks["card"].state == "inconclusive"


@pytest.mark.req("R-DRIFT")
async def test_selfcheck_reports_inconclusive_on_transport_block(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_get(monkeypatch, {"/search/?q=": (429, "Too Many Requests")})

    res = await server.vkusvill_selfcheck()

    assert res.status == "inconclusive"
    assert res.checks["search"].state == "inconclusive"
    assert res.checks["card"].state == "inconclusive"


@pytest.mark.req("R-ERRORS", "R-VKUSVILL-CONNECTOR.isolation")
async def test_http_503_qrator_challenge_fails_fast_without_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    """A Qrator challenge served with HTTP 503 maps to challenge_required on the first try (no retries)."""
    hits = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal hits
        hits += 1
        return httpx.Response(503, text='<html><script src="/__qrator/qauth_utm_v2d.js"></script></html>')

    monkeypatch.setattr(server, "build_client", lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(server._settings, "net_retries", 2)
    monkeypatch.setattr(server._settings, "net_backoff_s", 0.0)
    with pytest.raises(ToolError) as exc_info:
        await server.vkusvill_card(slug_or_url="moloko-3-49759")
    assert error_payload(exc_info.value)["error"] == "challenge_required"
    assert hits == 1
