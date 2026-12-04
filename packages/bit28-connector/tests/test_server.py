"""Offline tool-layer, error-classification, cache, selfcheck and hygiene tests for 28BIT.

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
from bit28_connector import __version__, server
from bit28_connector.settings import Bit28Settings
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


@pytest.mark.req("R-BIT28-CONNECTOR")
def test_version_and_registered_tools_and_annotations() -> None:
    pyproject = tomllib.loads((PACKAGE_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["version"] == server.SERVER_VERSION == __version__ == mcp_core.__version__

    tools = registered_tools(server.mcp)
    names = {tool.name for tool in tools}
    assert names == {"bit28_search", "bit28_card"}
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
        assert f"Full field list and error codes: `guide://bit28/{tool.name}`." in desc
        assert "## Return Format" not in desc and "## Error Format" not in desc
        for param, prop in tool.parameters.get("properties", {}).items():
            assert isinstance(prop.get("description"), str) and prop["description"].strip(), (
                f"{tool.name}.{param} lacks description"
            )


@pytest.mark.req("R-NO-PERSONAL-DATA", "R-BIT28-CONNECTOR")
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


@pytest.mark.req("R-BIT28-CONNECTOR")
def test_settings_proxy_is_masked_secret() -> None:
    settings = Bit28Settings(proxy="http://bob:topsecret@proxy.example:8080")
    assert "topsecret" not in repr(settings)
    assert "topsecret" not in str(settings.model_dump())
    assert settings.proxy.get_secret_value() == "http://bob:topsecret@proxy.example:8080"


@pytest.mark.req("R-BIT28-CONNECTOR")
def test_skill_files_are_byte_identical_and_valid() -> None:
    skill = REPO_ROOT / "skills" / "bit28-connector" / "SKILL.md"
    dsh_skill = REPO_ROOT / "dsh" / "skills" / "bit28-connector" / "SKILL.md"
    assert skill.read_bytes() == dsh_skill.read_bytes()

    text = skill.read_text(encoding="utf-8")
    front = yaml.safe_load(text.split("---", 2)[1])
    assert isinstance(front, dict)
    assert front["name"] == "bit28-connector"
    assert 60 <= len(front["description"]) <= 1024
    assert "never 0" in text.lower().replace("`", "")
    assert "RU_MARKETPLACE_MCP_FULL=1" in text
    for name in ("bit28_search", "bit28_card", "bit28_selfcheck"):
        assert name in text
    mentioned = set(re.findall(r"\bbit28_[a-z0-9_]+\b", text))
    assert mentioned <= {"bit28_search", "bit28_card", "bit28_selfcheck"}
    # Operator selfcheck must never appear as a callable bullet inside ## Tools.
    in_tools = False
    for line in text.splitlines():
        if line.startswith("#"):
            in_tools = line.lower().startswith("## tools")
        elif in_tools and re.match(r"^\s*[-*]\s+`?bit28_selfcheck\b", line):
            raise AssertionError("bit28_selfcheck must not be offered as a bullet inside ## Tools")


# ------------------------------------------------------------------ search ----


@pytest.mark.req("R-BIT28-CONNECTOR", "R-NO-FABRICATION")
async def test_bit28_search_returns_prices_and_honors_limit_and_page(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = stub_html(monkeypatch, {"/search/": load("search_9700x.html")})

    res = await server.bit28_search(query="Ryzen 7 9700X", page=1, limit=2)
    assert res.returned == 2
    assert res.total_available == 16
    assert res.meta.healthy is True
    assert any(w.startswith("info:cash_only_payment:") for w in res.meta.warnings)
    assert res.items[0].product_id == "27177"
    assert res.items[0].price_rub == 20990.0
    assert res.items[0].price_old_rub == 25820.0
    assert res.items[0].price_kind == "cash"
    assert "page=" not in calls[0]

    await server.bit28_search(query="Ryzen 7 9700X", page=2, limit=2)
    assert "page=2&query=" in calls[1]


@pytest.mark.req("R-BIT28-CONNECTOR")
async def test_bit28_search_empty_results_is_healthy(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_html(monkeypatch, {"/search/": load("search_empty.html")})

    res = await server.bit28_search(query="zzzzqwx9999nonexistent")
    assert res.returned == 0
    assert res.total_available == 0
    assert res.items == []
    assert res.meta.healthy is True
    assert any(w.startswith("info:no_results:") for w in res.meta.warnings)


@pytest.mark.req("R-BIT28-CONNECTOR")
async def test_bit28_search_rejects_bad_arguments() -> None:
    with pytest.raises(ToolError) as caught:
        await server.bit28_search(query="   ")
    assert error_payload(caught.value)["error"] == "bad_request"


# -------------------------------------------------------------------- card ----


@pytest.mark.req("R-BIT28-CONNECTOR", "R-NO-FABRICATION", "R-NO-PERSONAL-DATA")
async def test_bit28_card_by_slug_and_by_numeric_sku(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = stub_html(
        monkeypatch,
        {
            "/search/?query=29128": load("search_9700x.html"),
            "/protsessor-amd-ryzen-7-9700x-oem-100-000001404/": load("card_9700x.html"),
        },
    )

    card = await server.bit28_card("protsessor-amd-ryzen-7-9700x-oem-100-000001404")
    assert card.product_id == "27177"
    assert card.sku == "29128"
    assert card.price_rub == 20990.0
    assert card.price_old_rub == 25820.0
    assert card.price_kind == "cash"
    assert card.pickup_discount_rub == 100.0
    assert card.bonus_points == 70
    assert card.in_stock is True
    assert len(card.reviews) == 3
    assert card.meta.healthy is True
    assert len(calls) == 1

    no_rev = await server.bit28_card("29128", include_reviews=False)
    assert no_rev.product_id == "27177"
    assert no_rev.reviews == []
    assert any("/search/?query=29128" in c for c in calls)


@pytest.mark.req("R-BIT28-CONNECTOR", "R-NO-FABRICATION")
async def test_bit28_card_out_of_stock_returns_none_price_and_info_note(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_html(
        monkeypatch,
        {"/videokarta-sinotex-ninja-nf306ti86f-geforce-rtx-3060-ti-8gb_1/": load("card_oos.html")},
    )

    card = await server.bit28_card("videokarta-sinotex-ninja-nf306ti86f-geforce-rtx-3060-ti-8gb_1")
    assert card.in_stock is False
    assert card.price_rub is None
    assert card.price_kind is None
    assert card.meta.healthy is True
    assert any(w.startswith("info:out_of_stock:") for w in card.meta.warnings)


@pytest.mark.req("R-NAV-HOSTS.invariant", "R-BIT28-CONNECTOR")
async def test_bit28_card_rejects_foreign_urls_before_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    touched: list[str] = []

    async def boom(*args: Any, **kwargs: Any) -> Any:
        touched.append("called")
        raise AssertionError("transport must not be called")

    monkeypatch.setattr(httpx.AsyncClient, "send", boom)
    for bad in (
        "https://example.com/protsessor-amd-ryzen-7-9700x/",
        "https://28bit.ru@example.com/protsessor-amd-ryzen-7-9700x/",
        "https://28bit.ru/cart/",
        "file:///protsessor-amd-ryzen-7-9700x/",
    ):
        with pytest.raises(ToolError) as caught:
            await server.bit28_card(bad)
        assert error_payload(caught.value)["error"] == "bad_request"
    assert touched == []


# -------------------------------------------- HTTP errors & validated cache ---


@pytest.mark.req("R-CACHE-VALIDATED", "R-BIT28-CONNECTOR")
async def test_http_errors_and_validated_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    responses: list[tuple[int, str]] = [
        (429, "too many requests"),
        (404, "not found"),
        (200, "<html><head><title>Just a moment...</title></head><body>ddos-guard</body></html>"),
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
        await server.bit28_search("Ryzen 7 9700X")
    assert error_payload(e429.value)["error"] == "rate_limited"

    with pytest.raises(ToolError) as e404:
        await server.bit28_card("nonexistent-product-slug")
    assert error_payload(e404.value)["error"] == "not_found"

    with pytest.raises(ToolError) as echal:
        await server.bit28_search("Ryzen 7 9700X")
    assert error_payload(echal.value)["error"] == "challenge_required"

    ok1 = await server.bit28_search("Ryzen 7 9700X")
    assert ok1.returned == 3
    assert call_count == 4

    ok2 = await server.bit28_search("Ryzen 7 9700X")
    assert ok2.returned == 3
    assert call_count == 4  # cached after validation


# ------------------------------------------------------ tri-state selfcheck ---


@pytest.mark.req("R-SELFCHECK-GATES-PRICE", "R-BIT28-CONNECTOR")
async def test_selfcheck_healthy_and_priceless_drift(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_html(
        monkeypatch,
        {
            "/search/": load("search_9700x.html"),
            "/protsessor-amd-ryzen-7-9700x-oem-100-000001404/": load("card_9700x.html"),
        },
    )
    ok = await server.bit28_selfcheck()
    assert ok.status == "success"
    assert ok.checks["search"].state == "healthy"
    assert ok.checks["card"].state == "healthy"

    server._cache.clear()
    priceless = re.sub(
        r'(<div class="prices__price js-product-price">)[^<]*(?:<span[^>]*>[^<]*</span>)?(</div>)',
        r"\1no-price\2",
        load("search_9700x.html"),
    )
    stub_html(
        monkeypatch,
        {
            "/search/": priceless,
            "/protsessor-amd-ryzen-7-9700x-oem-100-000001404/": load("card_9700x.html"),
        },
    )
    drift = await server.bit28_selfcheck()
    assert drift.status == "drift_detected"
    assert drift.checks["search"].state == "drift"
    assert drift.checks["search"].model_dump().get("reason") == "no_prices"


@pytest.mark.req("R-SELFCHECK-ERROR-REASON", "R-BIT28-CONNECTOR")
@pytest.mark.parametrize(
    ("exc_factory", "expected_reason"),
    [
        (lambda: RateLimitedError("bit28", retry_after_s=45.0), "rate_limited"),
        (lambda: UpstreamTimeoutError("bit28 timeout", provider="bit28"), "timeout"),
        (lambda: TransportDownError("refused", provider="bit28", status_code=403), "blocked"),
    ],
)
async def test_selfcheck_preserves_inconclusive_error_reasons(
    monkeypatch: pytest.MonkeyPatch, exc_factory: Any, expected_reason: str
) -> None:
    async def fail_fetch(url: str, label: str, ctx: Any = None) -> str:
        raise_tool_error(exc_factory())
        raise AssertionError("unreachable")

    monkeypatch.setattr(server, "_fetch_html", fail_fetch)
    res = await server.bit28_selfcheck()
    assert res.status == "inconclusive"
    assert res.checks["search"].state == "inconclusive"
    assert res.checks["search"].model_dump().get("reason") == expected_reason
    assert res.checks["card"].state == "inconclusive"


@pytest.mark.req("R-BIT28-CONNECTOR")
async def test_transport_error_redacts_proxy_credentials_and_caps_body(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail_send(self: httpx.AsyncClient, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        raise httpx.ConnectError("failed via http://bob:secretpass@proxy.example:8080")

    monkeypatch.setattr(httpx.AsyncClient, "send", fail_send)
    monkeypatch.setattr(server._settings, "net_retries", 0)
    with pytest.raises(ToolError) as caught:
        await server.bit28_search("Ryzen 7 9700X")
    payload = error_payload(caught.value)
    assert payload["error"] == "transport_down"
    assert "secretpass" not in payload["message"]

    monkeypatch.setattr(server._settings, "max_body_bytes", 128)

    async def big_send(self: httpx.AsyncClient, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        return httpx.Response(200, content=b"x" * 1024, request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", big_send)
    with pytest.raises(ToolError) as big_err:
        await server.bit28_search("Ryzen 7 9700X")
    assert error_payload(big_err.value)["error"] == "transport_down"


@pytest.mark.req("R-CACHE-VALIDATED", "R-SELFCHECK-GATES-PRICE", "R-BIT28-CONNECTOR")
async def test_priceless_pages_not_cached_and_consecutive_selfchecks_bypass_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    healthy_search = load("search_9700x.html")
    priceless_search = re.sub(
        r'(<div class="prices__price js-product-price">)[^<]*(?:<span[^>]*>[^<]*</span>)?(</div>)',
        r"\1no-price\2",
        healthy_search,
    )
    healthy_card = load("card_9700x.html")
    priceless_card = healthy_card.replace("20 990", "no-price")

    # 1) Priceless in-stock search and card must NOT enter _cache; next healthy call recovers within TTL.
    queue = [priceless_search, healthy_search, priceless_card, healthy_card]

    async def fake_send(self: httpx.AsyncClient, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        return httpx.Response(200, text=queue.pop(0), request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", fake_send)

    bad_s = await server.bit28_search("Ryzen 7 9700X")
    assert bad_s.meta.healthy is False
    ok_s = await server.bit28_search("Ryzen 7 9700X")
    assert ok_s.meta.healthy is True
    assert ok_s.items[0].price_rub == 20990.0

    bad_c = await server.bit28_card("protsessor-amd-ryzen-7-9700x-oem-100-000001404")
    assert bad_c.meta.healthy is False
    ok_c = await server.bit28_card("protsessor-amd-ryzen-7-9700x-oem-100-000001404")
    assert ok_c.meta.healthy is True
    assert ok_c.price_rub == 20990.0

    # 2) Even with warm _cache, consecutive selfchecks (healthy -> priceless -> healthy) bypass _cache.
    sc_queue = [healthy_search, healthy_card, priceless_search, healthy_card, healthy_search, healthy_card]

    async def sc_send(self: httpx.AsyncClient, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        return httpx.Response(200, text=sc_queue.pop(0), request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", sc_send)
    first = await server.bit28_selfcheck()
    second = await server.bit28_selfcheck()
    third = await server.bit28_selfcheck()
    assert first.status == "success"
    assert second.status == "drift_detected"
    assert second.checks["search"].model_dump().get("reason") == "no_prices"
    assert third.status == "success"


@pytest.mark.req("R-BIT28-CONNECTOR", "R-SELFCHECK-ERROR-REASON")
async def test_httpx_read_timeout_maps_to_timeout_not_transport_down(monkeypatch: pytest.MonkeyPatch) -> None:
    async def timeout_send(self: httpx.AsyncClient, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        raise httpx.ReadTimeout("timed out via http://bob:secret@proxy.example:8080")

    monkeypatch.setattr(httpx.AsyncClient, "send", timeout_send)
    monkeypatch.setattr(server._settings, "net_retries", 0)

    with pytest.raises(ToolError) as caught:
        await server.bit28_search("Ryzen 7 9700X")
    payload = error_payload(caught.value)
    assert payload["error"] == "timeout"
    assert "secret" not in payload["message"]

    sc = await server.bit28_selfcheck()
    assert sc.status == "inconclusive"
    assert sc.checks["search"].model_dump().get("reason") == "timeout"
