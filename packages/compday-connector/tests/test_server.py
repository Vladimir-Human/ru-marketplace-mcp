"""Offline tool-layer, error-classification, cache, selfcheck and hygiene tests for CompDay.

Fakes touch ONLY the HTTP transport seam (``_fetch_html`` or ``httpx.AsyncClient.send``)
so real parsers, validation, caching and FastMCP tool contracts execute verbatim.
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
import yaml
from compday_connector import __version__, server
from compday_connector.settings import CompdaySettings
from fastmcp.exceptions import ToolError
from fastmcp.tools import Tool
from mcp_core.errors import RateLimitedError, TransportDownError, UpstreamTimeoutError, raise_tool_error
from mcp_core.output_schema import registered_tools

FIXTURES = Path(__file__).parent / "fixtures"
PACKAGE_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = Path(__file__).resolve().parents[3]
SENSITIVE_RE = re.compile(
    r"user|author|name|phone|e_?mail|contact|reviewer|owner|^(?:seller|vendor|merchant|shop|agent|publisher)$|(?:^|_)inn$",
    re.IGNORECASE,
)


def load(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


@pytest.fixture(autouse=True)
def clear_cache() -> Any:
    server._cache.clear()
    yield
    server._cache.clear()


@pytest.fixture(autouse=True)
def no_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    """Zero out inter-request pacing so offline tests run instantly."""
    monkeypatch.setattr(server._limiter, "min_gap_s", 0.0)


def stub_html(monkeypatch: pytest.MonkeyPatch, mapping: dict[str, str]) -> list[str]:
    """Fake ONLY ``server._fetch_html`` by URL substring, returning real fixture HTML."""
    calls: list[str] = []

    async def fake_fetch(url: str, label: str, ctx: Any = None) -> str:
        calls.append(url)
        for needle, html in mapping.items():
            if needle in url:
                return html
        raise AssertionError(f"unexpected URL requested: {url}")

    monkeypatch.setattr(server, "_fetch_html", fake_fetch)
    return calls


def error_payload(exc: ToolError) -> dict[str, Any]:
    return json.loads(str(exc))


# ----------------------------------------------------------- contract & meta --


@pytest.mark.req("R-COMPDAY-CONNECTOR")
def test_version_and_registered_tools_and_annotations() -> None:
    pyproject = tomllib.loads((PACKAGE_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["version"] == server.SERVER_VERSION == __version__ == mcp_core.__version__

    tools = registered_tools(server.mcp)
    names = {tool.name for tool in tools}
    assert names == {"compday_search", "compday_card"}
    assert not any(name.endswith("_selfcheck") for name in names)

    for tool in tools:
        assert isinstance(tool.title, str) and tool.title.strip()
        assert tool.annotations is not None
        assert tool.annotations.title is None
        assert tool.annotations.readOnlyHint is True
        assert tool.annotations.destructiveHint is False
        assert tool.annotations.idempotentHint is True
        assert tool.annotations.openWorldHint is True
        desc = tool.description or ""
        assert len(desc.split("\n\n", 1)[0].strip()) >= 20
        assert len(desc) <= 1600
        assert f"Full field list and error codes: `guide://compday/{tool.name}`." in desc
        assert "## Return Format" not in desc and "## Error Format" not in desc
        for param, prop in tool.parameters.get("properties", {}).items():
            assert isinstance(prop.get("description"), str) and prop["description"].strip(), (
                f"{tool.name}.{param} lacks description"
            )


@pytest.mark.req("R-NO-PERSONAL-DATA", "R-COMPDAY-CONNECTOR")
def test_output_schemas_contain_no_personal_fields() -> None:
    def walk(schema: Any) -> list[str]:
        found: list[str] = []
        if isinstance(schema, dict):
            for key in schema.get("properties", {}):
                if SENSITIVE_RE.search(key):
                    found.append(key)
            for val in schema.values():
                found.extend(walk(val))
        elif isinstance(schema, list):
            for item in schema:
                found.extend(walk(item))
        return found

    for tool in registered_tools(server.mcp):
        original = Tool.from_function(tool.fn).output_schema
        assert original is not None
        assert walk(original) == []
        assert walk(tool.output_schema) == []


@pytest.mark.req("R-COMPDAY-CONNECTOR")
def test_settings_proxy_is_masked_secret() -> None:
    settings = CompdaySettings(proxy="http://alice:supersecret@proxy.example:8080")
    assert "supersecret" not in repr(settings)
    assert "supersecret" not in str(settings.model_dump())
    assert settings.proxy.get_secret_value() == "http://alice:supersecret@proxy.example:8080"


@pytest.mark.req("R-COMPDAY-CONNECTOR")
def test_skill_files_are_byte_identical_and_valid() -> None:
    skill = REPO_ROOT / "skills" / "compday-connector" / "SKILL.md"
    dsh_skill = REPO_ROOT / "dsh" / "skills" / "compday-connector" / "SKILL.md"
    assert skill.read_bytes() == dsh_skill.read_bytes()

    text = skill.read_text(encoding="utf-8")
    front = yaml.safe_load(text.split("---", 2)[1])
    assert isinstance(front, dict)
    assert front["name"] == "compday-connector"
    assert 60 <= len(front["description"]) <= 1024
    assert "never 0" in text.lower().replace("`", "")
    assert "RU_MARKETPLACE_MCP_FULL=1" in text
    for name in ("compday_search", "compday_card", "compday_selfcheck"):
        assert name in text
    mentioned = set(re.findall(r"\bcompday_[a-z0-9_]+\b", text))
    assert mentioned <= {"compday_search", "compday_card", "compday_selfcheck"}
    # Operator selfcheck must never appear as a callable bullet inside ## Tools.
    in_tools = False
    for line in text.splitlines():
        if line.startswith("#"):
            in_tools = line.lower().startswith("## tools")
        elif in_tools and re.match(r"^\s*[-*]\s+`?compday_selfcheck\b", line):
            raise AssertionError("compday_selfcheck must not be offered as a bullet inside ## Tools")


# ------------------------------------------------------------------ search ----


@pytest.mark.req("R-COMPDAY-CONNECTOR", "R-NO-FABRICATION")
async def test_compday_search_returns_cash_only_prices_and_slices_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_html(monkeypatch, {"/search/?q=": load("search_9700x.html")})

    page1 = await server.compday_search(query="Ryzen 7 9700X", page=1, limit=2)
    assert page1.returned == 2
    assert page1.total_available == 52
    assert page1.page == 1
    assert page1.page_count == 2
    assert page1.has_next_page is True
    assert page1.meta.healthy is True
    assert any(w.startswith("info:cash_only_search_prices:") for w in page1.meta.warnings)
    assert page1.items[0].product_id == "482304"
    assert page1.items[0].price_rub is None
    assert page1.items[0].price_cash_rub == 20490.0
    assert page1.items[0].price_kind == "cash"

    page2 = await server.compday_search(query="Ryzen 7 9700X", page=2, limit=2)
    assert page2.returned == 1
    assert page2.has_next_page is False
    assert page2.items[0].product_id == "398759"


@pytest.mark.req("R-COMPDAY-CONNECTOR")
async def test_compday_search_empty_results_is_healthy(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_html(monkeypatch, {"/search/?q=": load("search_empty.html")})

    res = await server.compday_search(query="xqjvpk8842")
    assert res.returned == 0
    assert res.total_available == 0
    assert res.items == []
    assert res.meta.healthy is True
    assert any(w.startswith("info:no_results:") for w in res.meta.warnings)


@pytest.mark.req("R-COMPDAY-CONNECTOR")
async def test_compday_search_rejects_bad_arguments() -> None:
    with pytest.raises(ToolError) as caught:
        await server.compday_search(query="   ")
    assert error_payload(caught.value)["error"] == "bad_request"


# -------------------------------------------------------------------- card ----


@pytest.mark.req("R-COMPDAY-CONNECTOR.prices")
@pytest.mark.parametrize("fragment", ["catName482304", "КОД ТОВАРА: 482304", '482304.htm"}</script>'])
async def test_card_rejects_disagreeing_sku_evidence(monkeypatch, fragment):
    good = load("card_482304.html")
    other = good.replace(fragment, fragment.replace("482304", "570621"), 1)
    assert other != good
    stub_html(monkeypatch, {"/482304.htm": other})
    with pytest.raises(ToolError) as caught:
        await server.compday_card("/komplektuyuszie/protsessory/482304.htm")
    assert error_payload(caught.value)["error"] == "parser_drift"


@pytest.mark.req("R-COMPDAY-CONNECTOR.prices")
async def test_search_does_not_follow_a_sibling_sku(monkeypatch):
    rows = load("search_9700x.html").replace("/482304.htm", "/570621.htm")
    calls = stub_html(monkeypatch, {"/search/": rows, "/570621.htm": load("card_570621.html")})
    result = await server.compday_search("Ryzen 7 9700X")
    assert result.items and all(item.product_id != "482304" for item in result.items)
    with pytest.raises(ToolError) as caught:
        await server.compday_card("482304")
    assert error_payload(caught.value)["error"] == "not_found"
    assert len(calls) == 2 and all("/search/" in url for url in calls)


@pytest.mark.req("R-COMPDAY-CONNECTOR", "R-NO-FABRICATION")
async def test_compday_card_by_url_and_by_bare_id(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = stub_html(
        monkeypatch,
        {
            "/search/?q=482304": load("search_9700x.html"),
            "/komplektuyuszie/protsessory/482304.htm": load("card_482304.html"),
        },
    )

    by_url = await server.compday_card("https://www.compday.ru/komplektuyuszie/protsessory/482304.htm")
    assert by_url.product_id == "482304"
    assert by_url.price_rub == 23881.0
    assert by_url.price_cash_rub == 20490.0
    assert by_url.price_kind == "regular"
    assert by_url.availability_text == "Сегодня"
    assert by_url.in_stock is True
    assert by_url.meta.healthy is True
    assert len(calls) == 1

    by_id = await server.compday_card("482304")
    assert by_id.product_id == "482304"
    assert by_id.price_rub == 23881.0
    assert any("/search/?q=482304" in c for c in calls)


@pytest.mark.req("R-NAV-HOSTS.invariant", "R-COMPDAY-CONNECTOR")
async def test_compday_card_rejects_foreign_urls_before_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    touched: list[str] = []

    async def boom(*args: Any, **kwargs: Any) -> Any:
        touched.append("called")
        raise AssertionError("transport must not be called")

    monkeypatch.setattr(httpx.AsyncClient, "send", boom)
    for bad in (
        "https://example.com/komplektuyuszie/protsessory/482304.htm",
        "https://www.compday.ru@example.com/komplektuyuszie/protsessory/482304.htm",
        "https://www.compday.ru/my/cart/482304.htm",
        "file:///komplektuyuszie/protsessory/482304.htm",
    ):
        with pytest.raises(ToolError) as caught:
            await server.compday_card(bad)
        assert error_payload(caught.value)["error"] == "bad_request"
    assert touched == []


@pytest.mark.req("R-COMPDAY-CONNECTOR", "R-NO-FABRICATION")
async def test_compday_card_cash_only_warns_and_keeps_price_rub_none(monkeypatch: pytest.MonkeyPatch) -> None:
    cash_only_html = load("card_482304.html").replace('<b class="card price" style="font-size: 28px">23 881</b>', "")
    stub_html(monkeypatch, {"/482304.htm": cash_only_html})

    card = await server.compday_card("/komplektuyuszie/protsessory/482304.htm")
    assert card.price_rub is None
    assert card.price_cash_rub == 20490.0
    assert card.meta.healthy is False
    assert any(w.startswith("no_card_price:") for w in card.meta.warnings)


# -------------------------------------------- HTTP errors & validated cache ---


@pytest.mark.req("R-CACHE-VALIDATED", "R-COMPDAY-CONNECTOR")
async def test_http_errors_and_validated_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    responses: list[tuple[int, str]] = [
        (429, "too many requests"),
        (404, "not found"),
        (200, "<html><head><title>Just a moment...</title></head><body>cf-challenge</body></html>"),
        (200, load("search_9700x.html")),
    ]
    call_count = 0

    async def fake_send(self: httpx.AsyncClient, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        status, body = responses.pop(0)
        return httpx.Response(status, text=body, request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", fake_send)

    with pytest.raises(ToolError) as e429:
        await server.compday_search("Ryzen 7 9700X")
    assert error_payload(e429.value)["error"] == "rate_limited"

    with pytest.raises(ToolError) as e404:
        await server.compday_card("/komplektuyuszie/protsessory/999999.htm")
    assert error_payload(e404.value)["error"] == "not_found"

    # Challenge page must raise challenge_required AND MUST NOT be cached.
    with pytest.raises(ToolError) as echal:
        await server.compday_search("Ryzen 7 9700X")
    assert error_payload(echal.value)["error"] == "challenge_required"

    # Next call reaches upstream again (proving challenge was NOT cached), succeeds, and caches.
    ok1 = await server.compday_search("Ryzen 7 9700X")
    assert ok1.returned == 3
    assert call_count == 4

    ok2 = await server.compday_search("Ryzen 7 9700X")
    assert ok2.returned == 3
    assert call_count == 4  # served from validated cache


# ------------------------------------------------------ tri-state selfcheck ---


@pytest.mark.req("R-SELFCHECK-GATES-PRICE", "R-COMPDAY-CONNECTOR")
async def test_selfcheck_healthy_and_priceless_drift(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_html(
        monkeypatch,
        {
            "/search/?q=": load("search_9700x.html"),
            "/komplektuyuszie/protsessory/482304.htm": load("card_482304.html"),
        },
    )
    ok = await server.compday_selfcheck()
    assert ok.status == "success"
    assert ok.checks["search"].state == "healthy"
    assert ok.checks["card"].state == "healthy"

    # Strip all search prices -> search MUST report drift with reason='no_prices' (R-SELFCHECK-GATES-PRICE).
    server._cache.clear()
    priceless = re.sub(r'(<b class="actual price"[^>]*>)[^<]*(</b>)', r"\1no-price\2", load("search_9700x.html"))
    stub_html(
        monkeypatch,
        {
            "/search/?q=": priceless,
            "/komplektuyuszie/protsessory/482304.htm": load("card_482304.html"),
        },
    )
    drift = await server.compday_selfcheck()
    assert drift.status == "drift_detected"
    assert drift.checks["search"].state == "drift"
    assert drift.checks["search"].model_dump().get("reason") == "no_prices"


@pytest.mark.req("R-SELFCHECK-ERROR-REASON", "R-COMPDAY-CONNECTOR")
@pytest.mark.parametrize(
    ("exc_factory", "expected_reason"),
    [
        (lambda: RateLimitedError("compday", retry_after_s=45.0), "rate_limited"),
        (lambda: UpstreamTimeoutError("compday timeout", provider="compday"), "timeout"),
        (lambda: TransportDownError("refused", provider="compday", status_code=403), "blocked"),
    ],
)
async def test_selfcheck_preserves_inconclusive_error_reasons(
    monkeypatch: pytest.MonkeyPatch, exc_factory: Any, expected_reason: str
) -> None:
    async def fail_fetch(url: str, label: str, ctx: Any = None) -> str:
        raise_tool_error(exc_factory())
        raise AssertionError("unreachable")

    monkeypatch.setattr(server, "_fetch_html", fail_fetch)
    res = await server.compday_selfcheck()
    assert res.status == "inconclusive"
    assert res.checks["search"].state == "inconclusive"
    assert res.checks["search"].model_dump().get("reason") == expected_reason
    assert res.checks["card"].state == "inconclusive"


@pytest.mark.req("R-COMPDAY-CONNECTOR")
async def test_transport_error_redacts_proxy_credentials_and_caps_body(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail_send(self: httpx.AsyncClient, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        raise httpx.ConnectError("failed via http://alice:secretpass@proxy.example:8080")

    monkeypatch.setattr(httpx.AsyncClient, "send", fail_send)
    monkeypatch.setattr(server._settings, "net_retries", 0)
    with pytest.raises(ToolError) as caught:
        await server.compday_search("Ryzen 7 9700X")
    payload = error_payload(caught.value)
    assert payload["error"] == "transport_down"
    assert "secretpass" not in payload["message"]

    # Oversized streamed body must abort as transport_down instead of buffering unbounded memory.
    monkeypatch.setattr(server._settings, "max_body_bytes", 128)

    async def big_send(self: httpx.AsyncClient, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        return httpx.Response(200, content=b"x" * 1024, request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", big_send)
    with pytest.raises(ToolError) as big_err:
        await server.compday_search("Ryzen 7 9700X")
    assert error_payload(big_err.value)["error"] == "transport_down"


@pytest.mark.req("R-CACHE-VALIDATED", "R-SELFCHECK-GATES-PRICE", "R-COMPDAY-CONNECTOR")
async def test_priceless_pages_not_cached_and_consecutive_selfchecks_bypass_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    healthy_search = load("search_9700x.html")
    priceless_search = re.sub(r'(<b class="actual price"[^>]*>)[^<]*(</b>)', r"\1no-price\2", healthy_search)
    healthy_card = load("card_482304.html")
    priceless_card = healthy_card.replace("23 881", "no-price").replace("20 490", "no-price")

    # 1) Priceless search and priceless card must NOT enter _cache; next healthy call recovers within TTL.
    queue = [priceless_search, healthy_search, priceless_card, healthy_card]

    async def fake_send(self: httpx.AsyncClient, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        return httpx.Response(200, text=queue.pop(0), request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", fake_send)

    bad_s = await server.compday_search("Ryzen 7 9700X")
    assert bad_s.meta.healthy is False
    ok_s = await server.compday_search("Ryzen 7 9700X")
    assert ok_s.meta.healthy is True
    assert ok_s.items[0].price_cash_rub == 20490.0

    bad_c = await server.compday_card("/komplektuyuszie/protsessory/482304.htm")
    assert bad_c.meta.healthy is False
    ok_c = await server.compday_card("/komplektuyuszie/protsessory/482304.htm")
    assert ok_c.meta.healthy is True
    assert ok_c.price_rub == 23881.0

    # 2) Even with warm _cache, consecutive selfchecks (healthy -> priceless -> healthy) bypass _cache.
    sc_queue = [healthy_search, healthy_card, priceless_search, healthy_card, healthy_search, healthy_card]

    async def sc_send(self: httpx.AsyncClient, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        return httpx.Response(200, text=sc_queue.pop(0), request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", sc_send)
    first = await server.compday_selfcheck()
    second = await server.compday_selfcheck()
    third = await server.compday_selfcheck()
    assert first.status == "success"
    assert second.status == "drift_detected"
    assert second.checks["search"].model_dump().get("reason") == "no_prices"
    assert third.status == "success"


@pytest.mark.req("R-COMPDAY-CONNECTOR", "R-SELFCHECK-ERROR-REASON")
async def test_httpx_read_timeout_maps_to_timeout_not_transport_down(monkeypatch: pytest.MonkeyPatch) -> None:
    async def timeout_send(self: httpx.AsyncClient, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        raise httpx.ReadTimeout("timed out via http://alice:secret@proxy.example:8080")

    monkeypatch.setattr(httpx.AsyncClient, "send", timeout_send)
    monkeypatch.setattr(server._settings, "net_retries", 0)

    with pytest.raises(ToolError) as caught:
        await server.compday_search("Ryzen 7 9700X")
    payload = error_payload(caught.value)
    assert payload["error"] == "timeout"
    assert "secret" not in payload["message"]

    sc = await server.compday_selfcheck()
    assert sc.status == "inconclusive"
    assert sc.checks["search"].model_dump().get("reason") == "timeout"


@pytest.mark.req("R-CACHE-VALIDATED", "R-SELFCHECK-GATES-PRICE", "R-COMPDAY-CONNECTOR")
async def test_no_card_price_is_neither_cached_nor_healthy_in_selfcheck(monkeypatch: pytest.MonkeyPatch) -> None:
    healthy_search = load("search_9700x.html")
    healthy_card = load("card_482304.html")
    cash_only_card = healthy_card.replace('<b class="card price" style="font-size: 28px">23 881</b>', "")

    # 1) Unhealthy cash-only card (no_card_price) must NOT poison _cache: next healthy card recovers within TTL.
    queue = [cash_only_card, healthy_card]

    async def card_send(self: httpx.AsyncClient, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        return httpx.Response(200, text=queue.pop(0), request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", card_send)
    degraded = await server.compday_card("/komplektuyuszie/protsessory/482304.htm")
    assert degraded.price_rub is None
    assert degraded.meta.healthy is False
    recovered = await server.compday_card("/komplektuyuszie/protsessory/482304.htm")
    assert recovered.price_rub == 23881.0
    assert recovered.meta.healthy is True

    # 2) compday_selfcheck must flag drift_detected when the card loses b.card.price (no_card_price).
    sc_queue = [healthy_search, cash_only_card]

    async def sc_send(self: httpx.AsyncClient, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        return httpx.Response(200, text=sc_queue.pop(0), request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", sc_send)
    sc = await server.compday_selfcheck()
    assert sc.status == "drift_detected"
    assert sc.checks["card"].state == "drift"
