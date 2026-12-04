"""Offline tool-layer tests for the Auchan MCP connector.

Only the HTTP transport seam (``_request_raw`` or ``httpx.MockTransport``) is
replaced; real captured JSON fixtures, real parsers, real validation, real TTL
caching, and real MCP client schemas run end-to-end.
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
from auchan_connector import __version__, server
from fastmcp import Client
from fastmcp.exceptions import ToolError
from mcp_core.output_schema import registered_tools
from mcp_core.transport import BodyTooLargeError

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
    replies: dict[str, tuple[int, str]] | list[tuple[int, str]],
) -> list[tuple[str, str, Any]]:
    calls: list[tuple[str, str, Any]] = []
    seq = list(replies) if isinstance(replies, list) else None

    async def fake_raw(method: str, url: str, *, json_body: Any = None) -> tuple[int, str]:
        calls.append((method, url, json_body))
        if seq is not None:
            return seq[min(len(calls) - 1, len(seq) - 1)]
        assert isinstance(replies, dict)
        for needle, reply in replies.items():
            if needle in url:
                return reply
        raise AssertionError(f"unexpected URL: {url}")

    monkeypatch.setattr(server, "_request_raw", fake_raw)
    return calls


# ----------------------------------------------------------- contract/meta ----


@pytest.mark.req("R-TOOL-SCHEMA")
async def test_version_tools_annotations_and_guide_pointers() -> None:
    pyproject = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["version"] == server.SERVER_VERSION == __version__ == mcp_core.__version__

    async with Client(server.mcp) as client:
        tools = await client.list_tools()

    assert {t.name for t in tools} == {"auchan_search", "auchan_card"}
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
        assert f"Full field list and error codes: `guide://auchan/{tool.name}`." in desc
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
def test_output_models_contain_no_sensitive_personal_field_names() -> None:
    from fastmcp.tools import Tool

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


@pytest.mark.req("R-AUCHAN-CONNECTOR")
def test_skills_parity_and_byte_identity() -> None:
    s1 = REPO_ROOT / "skills/auchan-connector/SKILL.md"
    s2 = REPO_ROOT / "dsh/skills/auchan-connector/SKILL.md"
    assert s1.exists() and s2.exists()
    assert s1.read_bytes() == s2.read_bytes()
    text = s1.read_text(encoding="utf-8")
    for name in ("auchan_search", "auchan_card", "auchan_selfcheck"):
        assert name in text


# ------------------------------------------------------------------ search ----


@pytest.mark.req("R-NO-FABRICATION", "R-AUCHAN-CONNECTOR", "R-AUCHAN-CONNECTOR.prices")
async def test_search_returns_parsed_items_from_real_fixture(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = stub_raw(monkeypatch, {"/v1/search": (200, load_text("search_milk_live.json"))})
    res = await server.auchan_search(query="молоко 3.2%", limit=6)
    assert len(calls) == 1
    assert calls[0][0] == "POST"
    assert "merchantId=3" in calls[0][1]
    assert "perPage=60" in calls[0][1]
    assert calls[0][2] == {"query": "молоко 3.2%"}
    assert res.returned == 6
    assert res.total_available == 160
    assert res.meta.healthy is True
    assert any(w.startswith("info:per_100g_pricing:") for w in res.meta.warnings)
    by_code = {it.code: it for it in res.items}
    assert by_code["moloko-mu-u-ultrapasterizovannoe-3-2-925-ml"].price_rub == 133.99
    assert by_code["moloko-mu-u-ultrapasterizovannoe-3-2-925-ml"].card_price_rub == 99.99
    assert by_code["syr_toplenoe_molochko_45_radvkusa"].price_rub is None
    assert by_code["syr_toplenoe_molochko_45_radvkusa"].price_per_100g_rub == 89.99


@pytest.mark.req("R-AUCHAN-CONNECTOR")
async def test_search_empty_is_healthy_with_info_note(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_raw(monkeypatch, {"/v1/search": (200, load_text("search_empty_live.json"))})
    res = await server.auchan_search(query="zzz_nonexistent_product_99999")
    assert res.returned == 0
    assert res.items == []
    assert res.meta.healthy is True
    assert any(w.startswith("info:no_results:") for w in res.meta.warnings)


@pytest.mark.req("R-INPUT-TRUST", "R-AUCHAN-CONNECTOR.isolation")
async def test_search_rejects_short_query_and_bad_merchant_id(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = stub_raw(monkeypatch, {})
    with pytest.raises(ToolError) as exc1:
        await server.auchan_search(query=" ")
    assert error_payload(exc1.value)["error"] == "bad_request"
    with pytest.raises(ToolError) as exc2:
        await server.auchan_search(query="молоко", merchant_id=0)
    assert error_payload(exc2.value)["error"] == "bad_request"
    assert calls == []


# -------------------------------------------------------------------- card ----


@pytest.mark.req("R-NO-FABRICATION", "R-AUCHAN-CONNECTOR", "R-AUCHAN-CONNECTOR.prices")
async def test_card_real_fixtures_regular_pl_and_deli(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_raw(
        monkeypatch,
        {
            "moloko-m-ultrapasterizovannoe-3-2-950-g": (200, load_text("card_milk_live.json")),
            "moloko-mu-u-ultrapasterizovannoe-3-2-925-ml": (200, load_text("card_pl_discount_live.json")),
            "syr_toplenoe_molochko_45_radvkusa": (200, load_text("card_cheese_100g_live.json")),
        },
    )
    c1 = await server.auchan_card("https://www.auchan.ru/product/moloko-m-ultrapasterizovannoe-3-2-950-g/")
    assert c1.price_rub == 119.99
    assert c1.meta.healthy is True
    assert c1.nutrition is not None and c1.nutrition.calories_kcal == 59.0

    c2 = await server.auchan_card("moloko-mu-u-ultrapasterizovannoe-3-2-925-ml")
    assert c2.price_rub == 133.99
    assert c2.card_price_rub == 99.99
    assert c2.meta.healthy is True

    c3 = await server.auchan_card("syr_toplenoe_molochko_45_radvkusa")
    assert c3.price_rub is None
    assert c3.price_per_100g_rub == 89.99
    assert c3.unit_price_rub == 899.9
    assert c3.meta.healthy is True
    assert any(w.startswith("info:per_100g_pricing:") for w in c3.meta.warnings)


@pytest.mark.req("R-NAV-HOSTS.invariant", "R-AUCHAN-CONNECTOR.isolation")
async def test_card_rejects_foreign_urls_before_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = stub_raw(monkeypatch, {})
    for bad in [
        "https://evil.example/product/moloko-123/",
        "https://www.auchan.ru@evil.example/product/moloko-123/",
        "http://127.0.0.1:9222/json/version",
        "file:///product/123/",
        "0000",
    ]:
        with pytest.raises(ToolError) as exc:
            await server.auchan_card(bad)
        assert error_payload(exc.value)["error"] == "bad_request"
    assert calls == []


# ---------------------------------------------------- errors & retry rules ----


@pytest.mark.req("R-ERRORS", "R-AUCHAN-CONNECTOR.isolation")
async def test_timeout_transport_429_404_waf_and_drift_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    async def raise_timeout(*args: Any, **kwargs: Any) -> Any:
        raise httpx.ReadTimeout("slow upstream")

    monkeypatch.setattr(server, "_request_raw", raise_timeout)
    with pytest.raises(ToolError) as exc_t:
        await server.auchan_search(query="молоко")
    assert error_payload(exc_t.value)["error"] == "timeout"

    async def raise_body_cap(*args: Any, **kwargs: Any) -> Any:
        raise BodyTooLargeError("too large")

    monkeypatch.setattr(server, "_request_raw", raise_body_cap)
    with pytest.raises(ToolError) as exc_b:
        await server.auchan_search(query="молоко")
    assert error_payload(exc_b.value)["error"] == "transport_down"

    stub_raw(monkeypatch, {"/v1/search": (429, "rate limited")})
    with pytest.raises(ToolError) as exc_429:
        await server.auchan_search(query="молоко")
    assert error_payload(exc_429.value)["error"] == "rate_limited"

    stub_raw(monkeypatch, {"/v1/catalog/product-detail": (404, '{"message":"product not found"}')})
    with pytest.raises(ToolError) as exc_404:
        await server.auchan_card("missing-slug-123")
    assert error_payload(exc_404.value)["error"] == "not_found"

    stub_raw(monkeypatch, {"/v1/search": (401, '<script src="/__qrator/qauth.js"></script>')})
    with pytest.raises(ToolError) as exc_waf:
        await server.auchan_search(query="молоко")
    assert error_payload(exc_waf.value)["error"] == "transport_down"

    stub_raw(monkeypatch, {"/v1/search": (200, "{}")})
    with pytest.raises(ToolError) as exc_drift:
        await server.auchan_search(query="молоко")
    assert error_payload(exc_drift.value)["error"] == "parser_drift"


@pytest.mark.req("R-TRANSPORT", "R-AUCHAN-CONNECTOR.isolation")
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
    status, _text = await server._request_raw("GET", "https://www.auchan.ru/v1/catalog/product-detail?code=x")
    assert status == 429
    assert len(hits) == 1
    # Second request during active cooldown fast-fails before touching transport
    with pytest.raises(ToolError) as exc_cd:
        await server._request_raw("GET", "https://www.auchan.ru/v1/catalog/product-detail?code=x")
    assert error_payload(exc_cd.value)["error"] == "rate_limited"
    assert len(hits) == 1
    from mcp_core.pacing import host_cooldowns

    host_cooldowns().reset()

    hits.clear()

    def handler_503(request: httpx.Request) -> httpx.Response:
        hits.append(len(hits) + 1)
        if len(hits) == 1:
            return httpx.Response(503, text="busy")
        return httpx.Response(200, text='{"ok":true}')

    monkeypatch.setattr(
        server,
        "build_client",
        lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(handler_503)),
    )
    status2, text2 = await server._request_raw("GET", "https://www.auchan.ru/v1/catalog/product-detail?code=x")
    assert status2 == 200
    assert text2 == '{"ok":true}'
    assert len(hits) == 2


# -------------------------------------------------------- R-CACHE-VALIDATED ---


@pytest.mark.req("R-CACHE-VALIDATED", "R-AUCHAN-CONNECTOR.isolation")
async def test_rejected_and_priceless_responses_never_poison_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    good = load_text("card_milk_live.json")
    priceless_obj = load_json("card_milk_live.json")
    priceless_obj["price"] = {"value": 0, "currency": "RUB", "per": "item"}
    priceless = json.dumps(priceless_obj, ensure_ascii=False)

    calls = stub_raw(monkeypatch, [(200, "{}"), (200, priceless), (200, good), (200, good)])
    with pytest.raises(ToolError) as exc:
        await server.auchan_card("moloko-m-ultrapasterizovannoe-3-2-950-g")
    assert error_payload(exc.value)["error"] == "parser_drift"
    assert len(server._cache) == 0

    bad_card = await server.auchan_card("moloko-m-ultrapasterizovannoe-3-2-950-g")
    assert bad_card.price_rub is None
    assert bad_card.meta.healthy is False
    assert len(server._cache) == 0

    ok1 = await server.auchan_card("moloko-m-ultrapasterizovannoe-3-2-950-g")
    assert ok1.price_rub == 119.99
    assert ok1.meta.healthy is True
    assert len(server._cache) == 1

    ok2 = await server.auchan_card("moloko-m-ultrapasterizovannoe-3-2-950-g")
    assert ok2.price_rub == 119.99
    assert len(calls) == 3  # 4th call served from validated cache


# --------------------------------------------------------------- selfcheck ----


@pytest.mark.req("R-SELFCHECK-GATES-PRICE", "R-AUCHAN-CONNECTOR.isolation")
async def test_selfcheck_success_chains_search_into_card_and_bypasses_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = stub_raw(
        monkeypatch,
        {
            "/v1/search": (200, load_text("search_milk_live.json")),
            "/v1/catalog/product-detail": (200, load_text("card_milk_live.json")),
        },
    )
    res1 = await server.auchan_selfcheck()
    res2 = await server.auchan_selfcheck()
    assert res1.status == "success"
    assert res1.checks["search"].state == "healthy"
    assert res1.checks["card"].state == "healthy"
    assert res2.status == "success"
    assert len(calls) == 4  # never cached


@pytest.mark.req("R-SELFCHECK-GATES-PRICE", "R-AUCHAN-CONNECTOR.isolation")
async def test_selfcheck_priceless_listing_is_drift_no_prices(monkeypatch: pytest.MonkeyPatch) -> None:
    stripped = copy.deepcopy(load_json("search_milk_live.json"))
    for prod in stripped["items"][0]["products"]:
        prod["price"] = {"value": 0, "currency": "RUB", "per": "item"}
        prod["oldPrice"] = None
    stub_raw(
        monkeypatch,
        {
            "/v1/search": (200, json.dumps(stripped, ensure_ascii=False)),
            "/v1/catalog/product-detail": (200, load_text("card_milk_live.json")),
        },
    )
    res = await server.auchan_selfcheck()
    assert res.status == "drift_detected"
    assert res.checks["search"].state == "drift"
    assert res.checks["search"].reason == "no_prices"


@pytest.mark.req("R-SELFCHECK-GATES-PRICE", "R-AUCHAN-CONNECTOR.isolation")
async def test_selfcheck_waf_block_is_inconclusive_never_healthy(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_raw(monkeypatch, {"/v1/search": (401, '<script src="/__qrator/qauth.js"></script>')})
    res = await server.auchan_selfcheck()
    assert res.status == "inconclusive"
    assert res.checks["search"].state == "inconclusive"
    assert res.checks["card"].state == "inconclusive"


@pytest.mark.req("R-ERRORS", "R-CACHE-VALIDATED", "R-AUCHAN-CONNECTOR.isolation")
async def test_card_oos_card_only_and_http_error_variants(monkeypatch: pytest.MonkeyPatch) -> None:
    oos = copy.deepcopy(load_json("card_milk_live.json"))
    oos["stock"] = {"qty": 0, "not_available": True}
    stub_raw(monkeypatch, {"/v1/catalog/product-detail": (200, json.dumps(oos, ensure_ascii=False))})
    res_oos = await server.auchan_card("moloko-m-ultrapasterizovannoe-3-2-950-g")
    assert res_oos.in_stock is False
    assert res_oos.price_rub is None
    assert res_oos.meta.healthy is True
    assert any(w.startswith("info:out_of_stock_no_price:") for w in res_oos.meta.warnings)

    server._cache.clear()
    card_only = copy.deepcopy(load_json("card_pl_discount_live.json"))
    card_only["oldPrice"] = None
    co_calls = stub_raw(monkeypatch, {"/v1/catalog/product-detail": (200, json.dumps(card_only, ensure_ascii=False))})
    res_co = await server.auchan_card("moloko-mu-u-ultrapasterizovannoe-3-2-925-ml")
    assert res_co.price_rub is None
    assert res_co.card_price_rub == 99.99
    assert res_co.meta.healthy is True
    assert any(w.startswith("info:card_only_price:") for w in res_co.meta.warnings)
    res_co2 = await server.auchan_card("moloko-mu-u-ultrapasterizovannoe-3-2-925-ml")
    assert res_co2.card_price_rub == 99.99
    assert len(co_calls) == 1  # healthy card-only response caches cleanly

    # Card-only per-100g deli card stays healthy with info:card_only_price and price_rub=None
    server._cache.clear()
    deli_co = copy.deepcopy(load_json("card_cheese_100g_live.json"))
    deli_co["price"] = {"value": 85.0, "currency": "RUB", "per": "weight_100g"}
    deli_co["oldPrice"] = None
    deli_co["discount"] = {"is_pl_discount": True, "size": 10}
    stub_raw(monkeypatch, {"/v1/catalog/product-detail": (200, json.dumps(deli_co, ensure_ascii=False))})
    res_deli_co = await server.auchan_card("syr_toplenoe_molochko_45_radvkusa")
    assert res_deli_co.price_rub is None
    assert res_deli_co.price_per_100g_rub is None
    assert res_deli_co.card_price_per_100g_rub == 85.0
    assert res_deli_co.meta.healthy is True
    assert any(w.startswith("info:card_only_price:") for w in res_deli_co.meta.warnings)

    # All card-only search page stays healthy with info:card_only_price (never false-alarms no_prices_on_page)
    server._cache.clear()
    all_co = copy.deepcopy(load_json("search_milk_live.json"))
    for prod in all_co["items"][0]["products"]:
        prod["price"] = {"value": 99.99, "currency": "RUB", "per": "item"}
        prod["oldPrice"] = None
        prod["discount"] = {"is_pl_discount": True, "size": 20}
    stub_raw(monkeypatch, {"/v1/search": (200, json.dumps(all_co, ensure_ascii=False))})
    res_all_co = await server.auchan_search(query="молоко 3.2%")
    assert res_all_co.meta.healthy is True
    assert all(it.price_rub is None and it.card_price_rub == 99.99 for it in res_all_co.items)
    assert any(w.startswith("info:card_only_price:") for w in res_all_co.meta.warnings)

    # Wrong-SKU card payload from upstream raises ParserDriftError and never caches
    server._cache.clear()
    stub_raw(monkeypatch, {"/v1/catalog/product-detail": (200, load_text("card_pl_discount_live.json"))})
    with pytest.raises(ToolError) as exc_mismatch:
        await server.auchan_card("totally-different-slug")
    assert error_payload(exc_mismatch.value)["error"] == "parser_drift"
    assert len(server._cache) == 0

    # limit=1 followed by limit=5 against perPage-honoring stub returns 1 then 5 cleanly
    server._cache.clear()
    full_search = load_json("search_milk_live.json")

    async def perpage_raw(method: str, url: str, *, json_body: Any = None) -> tuple[int, str]:
        import urllib.parse

        qs = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        pp = int(qs.get("perPage", ["60"])[0])
        sliced = copy.deepcopy(full_search)
        sliced["items"][0]["products"] = sliced["items"][0]["products"][:pp]
        return 200, json.dumps(sliced, ensure_ascii=False)

    monkeypatch.setattr(server, "_request_raw", perpage_raw)
    r1 = await server.auchan_search(query="молоко 3.2%", limit=1)
    r5 = await server.auchan_search(query="молоко 3.2%", limit=5)
    assert r1.returned == 1
    assert r5.returned == 5

    for status, body, expected_err in [
        (502, "bad gateway", "transport_down"),
        (200, "   ", "transport_down"),
        (200, "not-json", "parser_drift"),
        (200, '<script src="/__qrator/qauth.js"></script>', "transport_down"),
    ]:
        server._cache.clear()
        stub_raw(monkeypatch, {"/v1/search": (status, body)})
        with pytest.raises(ToolError) as exc:
            await server.auchan_search(query="молоко")
        assert error_payload(exc.value)["error"] == expected_err

    # Selfcheck on empty search reports drift(empty_search)
    stub_raw(monkeypatch, {"/v1/search": (200, load_text("search_empty_live.json"))})
    sc_empty = await server.auchan_selfcheck()
    assert sc_empty.status == "drift_detected"
    assert sc_empty.checks["search"].reason == "empty_search"

    # Honest all-OOS search stays healthy with info:all_out_of_stock and price_rub=None
    server._cache.clear()
    all_oos = copy.deepcopy(load_json("search_milk_live.json"))
    for prod in all_oos["items"][0]["products"]:
        prod["stock"] = {"qty": 0, "not_available": True}
    stub_raw(monkeypatch, {"/v1/search": (200, json.dumps(all_oos, ensure_ascii=False))})
    res_all_oos = await server.auchan_search(query="молоко 3.2%")
    assert res_all_oos.meta.healthy is True
    assert all(it.price_rub is None and it.in_stock is False for it in res_all_oos.items)
    assert any(w.startswith("info:all_out_of_stock:") for w in res_all_oos.meta.warnings)
