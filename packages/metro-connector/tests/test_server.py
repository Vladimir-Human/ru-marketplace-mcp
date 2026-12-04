"""Offline tool-layer tests for the Metro Cash & Carry MCP connector.

Only the HTTP transport seam (``_request_raw`` or ``httpx.MockTransport``) is
replaced; real captured GraphQL JSON fixtures, real parsers, real validation,
real TTL caching, and real MCP client schemas run end-to-end.
"""

from __future__ import annotations

import copy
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
from mcp_core.transport import BodyTooLargeError
from metro_connector import __version__, server

FIXTURES = Path(__file__).parent / "fixtures"
REPO_ROOT = Path(__file__).resolve().parents[3]


def load_text(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def load_json(name: str) -> Any:
    return json.loads(load_text(name))


def error_payload(exc: ToolError) -> dict[str, Any]:
    return json.loads(str(exc))


@pytest.fixture(autouse=True)
def reset_state(monkeypatch: pytest.MonkeyPatch):
    server._cache.clear()
    monkeypatch.setattr(server._limiter, "min_gap_s", 0.0)
    yield
    server._cache.clear()


def stub_raw(
    monkeypatch: pytest.MonkeyPatch,
    replies: list[tuple[int, str]] | Any,
) -> list[tuple[str, str, Any]]:
    calls: list[tuple[str, str, Any]] = []
    seq = list(replies) if isinstance(replies, list) else None

    async def fake_raw(method: str, url: str, *, json_body: Any = None) -> tuple[int, str]:
        calls.append((method, url, json_body))
        if seq is not None:
            return seq[min(len(calls) - 1, len(seq) - 1)]
        return replies(method, url, json_body)

    monkeypatch.setattr(server, "_request_raw", fake_raw)
    return calls


# ----------------------------------------------------------- contract/meta ----


@pytest.mark.req("R-TOOL-SCHEMA")
async def test_version_tools_annotations_and_guide_pointers() -> None:
    pyproject = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["version"] == server.SERVER_VERSION == __version__ == mcp_core.__version__

    async with Client(server.mcp) as client:
        tools = await client.list_tools()

    assert {t.name for t in tools} == {"metro_search", "metro_card"}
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
        assert f"Full field list and error codes: `guide://metro/{tool.name}`." in desc
        assert "## Return Format" not in desc and "## Error Format" not in desc
        for param, prop in tool.inputSchema.get("properties", {}).items():
            assert isinstance(prop.get("description"), str) and prop["description"].strip(), f"{tool.name}.{param}"


@pytest.mark.req("R-MARKETPLACE-PRICE-WORDING")
def test_discount_fields_include_shared_provenance_wording() -> None:
    from fastmcp.tools import Tool

    phrase = "as the marketplace shows it; not a verified previous price"
    found = 0
    for tool in registered_tools(server.mcp):
        schema = Tool.from_function(tool.fn).output_schema or {}
        blob = json.dumps(schema, ensure_ascii=False)
        for field in ("old_price_rub", "discount_percent"):
            assert f'"{field}"' in blob
            found += 1
        for defs in (schema.get("$defs") or {}).values():
            for field in ("old_price_rub", "discount_percent"):
                if field in (defs.get("properties") or {}):
                    assert phrase in defs["properties"][field].get("description", "")
        for field in ("old_price_rub", "discount_percent"):
            if field in (schema.get("properties") or {}):
                assert phrase in schema["properties"][field].get("description", "")
    assert found >= 4


@pytest.mark.req("R-NO-PERSONAL-DATA")
def test_output_models_and_graphql_queries_exclude_personal_fields() -> None:
    from fastmcp.tools import Tool

    for forbidden in ("phone", "user_name", "partner_name"):
        assert forbidden not in server._CARD_QUERY
        assert forbidden not in server._SEARCH_QUERY

    sensitive = re.compile(
        r"user|author|name|phone|e_?mail|contact|reviewer|owner|^(?:seller|vendor|merchant|shop|agent|publisher)$|(?:^|_)inn$",
        re.IGNORECASE,
    )
    for tool in registered_tools(server.mcp):
        schema = Tool.from_function(tool.fn).output_schema or {}
        stack: list[Any] = [schema]
        while stack:
            node = stack.pop()
            if isinstance(node, dict):
                for prop_name in node.get("properties", {}):
                    assert not sensitive.search(prop_name), f"{tool.name}: sensitive field {prop_name!r}"
                stack.extend(node.values())
            elif isinstance(node, list):
                stack.extend(node)


@pytest.mark.req("R-METRO-CONNECTOR")
def test_skills_parity_and_byte_identity() -> None:
    s1 = REPO_ROOT / "skills/metro-connector/SKILL.md"
    s2 = REPO_ROOT / "dsh/skills/metro-connector/SKILL.md"
    assert s1.exists() and s2.exists()
    assert s1.read_bytes() == s2.read_bytes()
    text = s1.read_text(encoding="utf-8")
    for name in ("metro_search", "metro_card", "metro_selfcheck"):
        assert name in text


# ------------------------------------------------------------------ search ----


@pytest.mark.req("R-NO-FABRICATION", "R-METRO-CONNECTOR", "R-METRO-CONNECTOR.prices")
async def test_search_returns_parsed_items_with_wholesale_tiers(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = stub_raw(monkeypatch, [(200, load_text("search_milk_live.json"))])
    res = await server.metro_search(query="молоко 3.2%", page=1, limit=4, sort="price_asc")
    assert len(calls) == 1
    assert calls[0][0] == "POST"
    assert calls[0][1] == server.GRAPHQL_URL
    assert calls[0][2]["variables"] == {"text": "молоко 3.2%", "storeId": 10, "from": 0, "size": 4, "sort": "priceAsc"}
    assert res.returned == 4
    assert res.total_available == 32
    assert res.has_next_page is True
    assert res.meta.healthy is True
    assert res.items[1].price_rub == 119.0
    assert res.items[1].wholesale_price_rub == 102.0
    assert res.items[1].wholesale_min_qty == 12.0


@pytest.mark.req("R-METRO-CONNECTOR")
async def test_search_empty_is_healthy_with_info_note(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_raw(monkeypatch, [(200, load_text("search_empty_live.json"))])
    res = await server.metro_search(query="zzz_nonexistent_product_99999")
    assert res.returned == 0
    assert res.has_next_page is False
    assert res.meta.healthy is True
    assert any(w.startswith("info:no_results:") for w in res.meta.warnings)


@pytest.mark.req("R-INPUT-TRUST", "R-METRO-CONNECTOR.isolation")
async def test_search_rejects_bad_query_sort_and_store_id(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = stub_raw(monkeypatch, [])
    for kwargs in [
        {"query": " "},
        {"query": "молоко", "sort": "bogus"},
        {"query": "молоко", "store_id": 0},
    ]:
        with pytest.raises(ToolError) as exc:
            await server.metro_search(**kwargs)
        assert error_payload(exc.value)["error"] == "bad_request"
    assert calls == []


# -------------------------------------------------------------------- card ----


@pytest.mark.req("R-NO-FABRICATION", "R-METRO-CONNECTOR", "R-METRO-CONNECTOR.prices")
async def test_card_by_slug_and_article_from_real_fixtures(monkeypatch: pytest.MonkeyPatch) -> None:
    def responder(method: str, url: str, body: dict[str, Any]) -> tuple[int, str]:
        vars_ = body["variables"]
        if vars_["field"] == "slug":
            return 200, load_text("card_milk_tiers_live.json")
        return 200, load_text("card_cheese_weight_live.json")

    calls = stub_raw(monkeypatch, responder)
    c1 = await server.metro_card("https://online.metro-cc.ru/products/3-2-prof-line-ekoniva-bzmzh-1l")
    assert c1.article == "116033"
    assert c1.price_rub == 119.0
    assert c1.wholesale_price_rub == 102.0
    assert c1.rating_count == 26
    assert c1.review_count == 11
    assert c1.meta.healthy is True

    c2 = await server.metro_card("82834")
    assert c2.slug == "400g-syr-maasdam-45-excelsior-bzmzh"
    assert c2.price_rub == 507.6
    assert c2.unit_price_rub == 1269.0
    assert c2.weight_g == 400
    assert c2.meta.healthy is True
    assert len(calls) == 2


@pytest.mark.req("R-NAV-HOSTS.invariant", "R-METRO-CONNECTOR.isolation")
async def test_card_rejects_fetch_only_and_foreign_urls_before_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = stub_raw(monkeypatch, [])
    for bad in [
        "https://supergraph.metro-cc.ru/products/3-2-prof-line-ekoniva-bzmzh-1l",
        "https://supergraph.metro-cc.ru/slug_1234567890",
        "https://api.metro-cc.ru/products/116033",
        "https://evil.example/products/116033",
        "https://online.metro-cc.ru@evil.example/products/116033",
        "http://127.0.0.1:9222/json/version",
        "file:///products/116033",
        "0000",
    ]:
        with pytest.raises(ToolError) as exc:
            await server.metro_card(bad)
        assert error_payload(exc.value)["error"] == "bad_request"
    assert calls == []


# ---------------------------------------------------- errors & retry rules ----


@pytest.mark.req("R-ERRORS", "R-METRO-CONNECTOR.isolation")
async def test_timeout_transport_429_not_found_and_drift_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    async def raise_timeout(*args: Any, **kwargs: Any) -> Any:
        raise httpx.ReadTimeout("slow graphql")

    monkeypatch.setattr(server, "_request_raw", raise_timeout)
    with pytest.raises(ToolError) as exc_t:
        await server.metro_search(query="молоко")
    assert error_payload(exc_t.value)["error"] == "timeout"

    async def raise_cap(*args: Any, **kwargs: Any) -> Any:
        raise BodyTooLargeError("too large")

    monkeypatch.setattr(server, "_request_raw", raise_cap)
    with pytest.raises(ToolError) as exc_b:
        await server.metro_search(query="молоко")
    assert error_payload(exc_b.value)["error"] == "transport_down"

    stub_raw(monkeypatch, [(429, "rate limited")])
    with pytest.raises(ToolError) as exc_429:
        await server.metro_search(query="молоко")
    assert error_payload(exc_429.value)["error"] == "rate_limited"

    stub_raw(monkeypatch, [(200, '{"data":{"search":{"products":{"total":0,"products":[]}}}}')])
    with pytest.raises(ToolError) as exc_404:
        await server.metro_card("nonexistent-slug-99999")
    assert error_payload(exc_404.value)["error"] == "not_found"

    stub_raw(monkeypatch, [(200, '{"errors":[{"message":"schema changed"}]}')])
    with pytest.raises(ToolError) as exc_drift:
        await server.metro_search(query="молоко")
    assert error_payload(exc_drift.value)["error"] == "parser_drift"


@pytest.mark.req("R-TRANSPORT", "R-METRO-CONNECTOR.isolation")
async def test_request_raw_never_retries_429_and_retries_503(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server._settings, "net_backoff_s", 0.0)
    hits: list[int] = []

    def handler_429(request: httpx.Request) -> httpx.Response:
        hits.append(429)
        return httpx.Response(429, headers={"Retry-After": "45"}, text="slow down")

    monkeypatch.setattr(
        server,
        "build_client",
        lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(handler_429)),
    )
    status, _ = await server._request_raw("POST", server.GRAPHQL_URL, json_body={"query": "{version}"})
    assert status == 429
    assert len(hits) == 1
    with pytest.raises(ToolError) as exc_cd:
        await server._request_raw("POST", server.GRAPHQL_URL, json_body={"query": "{version}"})
    assert error_payload(exc_cd.value)["error"] == "rate_limited"
    assert len(hits) == 1
    from mcp_core.pacing import host_cooldowns

    host_cooldowns().reset()

    hits.clear()

    def handler_503(request: httpx.Request) -> httpx.Response:
        hits.append(len(hits) + 1)
        if len(hits) == 1:
            return httpx.Response(503, text="busy")
        return httpx.Response(200, text='{"data":{}}')

    monkeypatch.setattr(
        server,
        "build_client",
        lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(handler_503)),
    )
    status2, text2 = await server._request_raw("POST", server.GRAPHQL_URL, json_body={"query": "{version}"})
    assert status2 == 200
    assert text2 == '{"data":{}}'
    assert len(hits) == 2


# -------------------------------------------------------- R-CACHE-VALIDATED ---


@pytest.mark.req("R-CACHE-VALIDATED", "R-METRO-CONNECTOR.isolation")
async def test_rejected_and_priceless_responses_never_poison_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    good = load_text("card_milk_tiers_live.json")
    priceless_obj = load_json("card_milk_tiers_live.json")
    priceless_obj["data"]["search"]["products"]["products"][0]["stocks"][0]["prices"]["price"] = 0
    priceless = json.dumps(priceless_obj, ensure_ascii=False)

    calls = stub_raw(
        monkeypatch,
        [(200, '{"errors":[{"message":"boom"}]}'), (200, priceless), (200, good), (200, good)],
    )
    with pytest.raises(ToolError) as exc:
        await server.metro_card("3-2-prof-line-ekoniva-bzmzh-1l")
    assert error_payload(exc.value)["error"] == "parser_drift"
    assert len(server._cache) == 0

    bad_card = await server.metro_card("3-2-prof-line-ekoniva-bzmzh-1l")
    assert bad_card.price_rub is None
    assert bad_card.meta.healthy is False
    assert len(server._cache) == 0

    ok1 = await server.metro_card("3-2-prof-line-ekoniva-bzmzh-1l")
    assert ok1.price_rub == 119.0
    assert ok1.meta.healthy is True
    assert len(server._cache) == 1

    ok2 = await server.metro_card("3-2-prof-line-ekoniva-bzmzh-1l")
    assert ok2.price_rub == 119.0
    assert len(calls) == 3


# --------------------------------------------------------------- selfcheck ----


@pytest.mark.req("R-SELFCHECK-GATES-PRICE", "R-METRO-CONNECTOR.isolation")
async def test_selfcheck_success_chains_search_into_card_and_bypasses_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    # Align first search hit with card_milk_tiers_live.json (article 116033) so strict SKU match succeeds.
    search_aligned = copy.deepcopy(load_json("search_milk_live.json"))
    search_aligned["data"]["search"]["products"]["products"] = search_aligned["data"]["search"]["products"]["products"][
        1:
    ]
    search_text = json.dumps(search_aligned, ensure_ascii=False)

    def responder(method: str, url: str, body: dict[str, Any]) -> tuple[int, str]:
        if "fieldFilters" in body["query"]:
            return 200, load_text("card_milk_tiers_live.json")
        return 200, search_text

    calls = stub_raw(monkeypatch, responder)
    res1 = await server.metro_selfcheck()
    res2 = await server.metro_selfcheck()
    assert res1.status == "success"
    assert res1.checks["search"].state == "healthy"
    assert res1.checks["card"].state == "healthy"
    assert res2.status == "success"
    assert len(calls) == 4


@pytest.mark.req("R-SELFCHECK-GATES-PRICE", "R-METRO-CONNECTOR.isolation")
async def test_selfcheck_priceless_listing_is_drift_no_prices(monkeypatch: pytest.MonkeyPatch) -> None:
    stripped = copy.deepcopy(load_json("search_milk_live.json"))
    for prod in stripped["data"]["search"]["products"]["products"]:
        for st in prod.get("stocks") or []:
            st["prices"]["price"] = 0

    def responder(method: str, url: str, body: dict[str, Any]) -> tuple[int, str]:
        if "fieldFilters" in body["query"]:
            return 200, load_text("card_milk_tiers_live.json")
        return 200, json.dumps(stripped, ensure_ascii=False)

    stub_raw(monkeypatch, responder)
    res = await server.metro_selfcheck()
    assert res.status == "drift_detected"
    assert res.checks["search"].state == "drift"
    assert res.checks["search"].reason == "no_prices"


@pytest.mark.req("R-SELFCHECK-GATES-PRICE", "R-METRO-CONNECTOR.isolation")
async def test_selfcheck_transport_block_is_inconclusive_never_healthy(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_raw(monkeypatch, [(403, "blocked")])
    res = await server.metro_selfcheck()
    assert res.status == "inconclusive"
    assert res.checks["search"].state == "inconclusive"
    assert res.checks["card"].state == "inconclusive"


@pytest.mark.req("R-ERRORS", "R-CACHE-VALIDATED", "R-METRO-CONNECTOR.isolation")
async def test_card_oos_http_errors_and_selfcheck_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    oos = copy.deepcopy(load_json("card_milk_tiers_live.json"))
    oos["data"]["search"]["products"]["products"][0]["stocks"][0]["eshop_availability"] = False
    stub_raw(monkeypatch, [(200, json.dumps(oos, ensure_ascii=False))])
    res_oos = await server.metro_card("116033")
    assert res_oos.in_stock is False
    assert res_oos.price_rub is None
    assert res_oos.meta.healthy is True
    assert any(w.startswith("info:out_of_stock_no_price:") for w in res_oos.meta.warnings)

    for status, body, expected_err in [
        (502, "bad gateway", "transport_down"),
        (418, "teapot", "transport_down"),
        (200, "   ", "transport_down"),
        (200, "not-json", "parser_drift"),
    ]:
        server._cache.clear()
        stub_raw(monkeypatch, [(status, body)])
        with pytest.raises(ToolError) as exc:
            await server.metro_search(query="молоко")
        assert error_payload(exc.value)["error"] == expected_err

    stub_raw(monkeypatch, [(200, load_text("search_empty_live.json"))])
    sc_empty = await server.metro_selfcheck()
    assert sc_empty.status == "drift_detected"
    assert sc_empty.checks["search"].reason == "empty_search"

    # Honest all-OOS search stays healthy with info:all_out_of_stock and price_rub=None
    server._cache.clear()
    all_oos = copy.deepcopy(load_json("search_milk_live.json"))
    for prod in all_oos["data"]["search"]["products"]["products"]:
        prod["stocks"][0]["eshop_availability"] = False
    stub_raw(monkeypatch, [(200, json.dumps(all_oos, ensure_ascii=False))])
    res_all_oos = await server.metro_search(query="молоко 3.2%")
    assert res_all_oos.meta.healthy is True
    assert all(it.price_rub is None and it.in_stock is False for it in res_all_oos.items)
    assert any(w.startswith("info:all_out_of_stock:") for w in res_all_oos.meta.warnings)

    # Wrong-SKU card payload from upstream raises ParserDriftError and never caches
    server._cache.clear()
    stub_raw(monkeypatch, [(200, load_text("card_milk_tiers_live.json"))])
    with pytest.raises(ToolError) as exc_mismatch:
        await server.metro_card("9999999")
    assert error_payload(exc_mismatch.value)["error"] == "parser_drift"
    assert len(server._cache) == 0
