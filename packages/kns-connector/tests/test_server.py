"""Offline tool-layer tests for the KNS MCP connector.

Only HTTP transport functions (``_get_with_location`` / ``get_text_with_retries``)
are replaced; real HTML fixtures, real parsers, real validation, real caching,
and real MCP client schemas run end-to-end.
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
from kns_connector import __version__, server
from mcp_core.errors import RateLimitedError
from mcp_core.output_schema import registered_tools
from mcp_core.pacing import host_cooldowns

FIXTURES = Path(__file__).parent / "fixtures"


def load(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def error_payload(exc: ToolError) -> dict[str, Any]:
    return json.loads(str(exc))


@pytest.fixture(autouse=True)
def reset_state(monkeypatch: pytest.MonkeyPatch):
    server._cache.clear()
    host_cooldowns().reset()
    monkeypatch.setattr(server._limiter, "min_gap_s", 0.0)
    yield
    server._cache.clear()
    host_cooldowns().reset()


def stub_transport(
    monkeypatch: pytest.MonkeyPatch,
    *,
    loc_replies: dict[str, tuple[int, str, str]] | None = None,
    get_replies: dict[str, tuple[int, str]] | None = None,
) -> list[str]:
    calls: list[str] = []

    async def fake_loc(client: Any, url: str) -> tuple[int, str, str]:
        calls.append(url)
        for needle, reply in (loc_replies or {}).items():
            if needle in url:
                return reply
        raise AssertionError(f"unexpected _get_with_location URL: {url}")

    async def fake_get(client: Any, url: str, **kwargs: Any) -> tuple[int, str]:
        calls.append(url)
        for needle, reply in (get_replies or {}).items():
            if needle in url:
                return reply
        raise AssertionError(f"unexpected get_text_with_retries URL: {url}")

    if loc_replies is not None:
        monkeypatch.setattr(server, "_get_with_location", fake_loc)
    if get_replies is not None:
        monkeypatch.setattr(server, "get_text_with_retries", fake_get)
    return calls


# ----------------------------------------------------------- contract/meta ----


@pytest.mark.req("R-TOOL-SCHEMA")
async def test_version_tools_annotations_and_guide_pointers() -> None:
    pyproject = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["version"] == server.SERVER_VERSION == __version__ == mcp_core.__version__

    async with Client(server.mcp) as client:
        tools = await client.list_tools()

    assert {t.name for t in tools} == {"kns_search", "kns_card"}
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
        assert f"Full field list and error codes: `guide://kns/{tool.name}`." in desc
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


# ------------------------------------------------------------------ search ----


@pytest.mark.req("R-NO-FABRICATION")
@pytest.mark.req("R-KNS-CONNECTOR", "R-KNS-CONNECTOR.isolation")
async def test_search_returns_parsed_items_from_real_fixture(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_transport(monkeypatch, loc_replies={"/search.aspx": (200, load("search_i5_14600k.html"), "")})

    res = await server.kns_search(query="i5-14600K", limit=2)

    assert res.returned == 2
    assert res.total_available == 18
    assert res.meta.healthy is True
    assert res.meta.extraction == "search_html"
    assert res.items[0].price_rub == 22725.0
    assert res.items[0].club_price_rub == 22611.0
    assert res.items[0].old_price_rub == 24997.0


@pytest.mark.req("R-NO-FABRICATION")
async def test_search_empty_fixture_is_healthy_and_drops_promo_items(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_transport(monkeypatch, loc_replies={"/search.aspx": (200, load("search_empty.html"), "")})

    res = await server.kns_search(query="zzxxqq998877")

    assert res.returned == 0
    assert res.items == []
    assert res.total_available == 0
    assert res.meta.healthy is True
    assert any(w.startswith("info:no_results:") for w in res.meta.warnings)


async def test_search_follows_same_host_product_redirect_and_wraps_card(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_transport(
        monkeypatch,
        loc_replies={
            "/search.aspx": (301, "", "https://www.kns.ru/product/processor-intel-core-i5-14600kf-oem/"),
        },
        get_replies={"/product/processor-intel-core-i5-14600kf-oem/": (200, load("card_i5_14600kf.html"))},
    )

    res = await server.kns_search(query="i5-14600KF")

    assert res.returned == 1
    assert res.total_available == 1
    assert res.meta.healthy is True
    assert res.items[0].price_rub == 22725.0
    assert any(w.startswith("info:redirected_to_product:") for w in res.meta.warnings)


async def test_search_follows_same_host_catalog_redirect_with_pagination(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = stub_transport(
        monkeypatch,
        loc_replies={
            "/search.aspx": (
                301,
                "",
                "https://www.kns.ru/catalog/komplektuyuschie/materinskie-platy/_chipset_amd-b850/",
            ),
        },
        get_replies={"/page2/": (200, load("search_i5_14600k.html"))},
    )

    res = await server.kns_search(query="B850", page=2)

    assert res.returned == 3
    assert res.meta.extraction == "catalog_redirect"
    assert any(c.endswith("/_chipset_amd-b850/page2/") for c in calls)


@pytest.mark.req("R-INPUT-TRUST")
async def test_search_refuses_off_host_redirect(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_transport(
        monkeypatch,
        loc_replies={"/search.aspx": (301, "", "https://evil.example/product/foo/")},
        get_replies={},
    )

    with pytest.raises(ToolError) as exc_info:
        await server.kns_search(query="B850")

    assert error_payload(exc_info.value)["error"] == "transport_down"


# -------------------------------------------------------------------- card ----


@pytest.mark.req("R-NO-FABRICATION")
async def test_card_parses_real_capture_and_sold_out_capture(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_transport(
        monkeypatch,
        get_replies={
            "processor-intel-core-i5-14600kf-oem": (200, load("card_i5_14600kf.html")),
            "materinskaya-plata-msi-b850m-gaming-plus-wifi6e": (200, load("card_sold_out.html")),
        },
    )

    c1 = await server.kns_card(slug_or_url="processor-intel-core-i5-14600kf-oem")
    assert c1.price_rub == 22725.0
    assert c1.club_price_rub == 22611.0
    assert c1.in_stock is True
    assert c1.meta.healthy is True

    c2 = await server.kns_card(
        slug_or_url="https://www.kns.ru/product/materinskaya-plata-msi-b850m-gaming-plus-wifi6e/"
    )
    assert c2.price_rub == 19377.0
    assert c2.in_stock is False
    assert c2.meta.healthy is True


@pytest.mark.req("R-INPUT-TRUST")
@pytest.mark.parametrize(
    "hostile",
    [
        "https://example.com/product/123456789/",
        "http://127.0.0.1:9222/json/version",
        "https://www.kns.ru@example.com/product/foo/",
        "file:///product/123456789/",
        "../../etc/passwd",
    ],
)
async def test_card_rejects_hostile_input_before_network(monkeypatch: pytest.MonkeyPatch, hostile: str) -> None:
    async def must_not_run(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("rejected input must never reach transport")

    monkeypatch.setattr(server, "get_text_with_retries", must_not_run)

    with pytest.raises(ToolError) as exc_info:
        await server.kns_card(slug_or_url=hostile)

    assert error_payload(exc_info.value)["error"] == "bad_request"


# --------------------------------------------------- errors & cache hygiene ----


@pytest.mark.req("R-CACHE-VALIDATED")
async def test_rejected_card_is_not_cached_and_recovered_card_is_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    async def flaky_get(client: Any, url: str, **kwargs: Any) -> tuple[int, str]:
        nonlocal calls
        calls += 1
        return 200, ("<html><body>broken</body></html>" if calls == 1 else load("card_i5_14600kf.html"))

    monkeypatch.setattr(server, "get_text_with_retries", flaky_get)

    with pytest.raises(ToolError) as exc_info:
        await server.kns_card(slug_or_url="processor-intel-core-i5-14600kf-oem")
    assert error_payload(exc_info.value)["error"] == "parser_drift"
    assert len(server._cache) == 0

    recovered = await server.kns_card(slug_or_url="processor-intel-core-i5-14600kf-oem")
    assert recovered.price_rub == 22725.0
    assert calls == 2 and len(server._cache) == 1

    cached = await server.kns_card(slug_or_url="processor-intel-core-i5-14600kf-oem")
    assert cached.price_rub == 22725.0
    assert calls == 2


async def test_http_error_classification_429_404_502_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_transport(
        monkeypatch,
        get_replies={
            "/product/a/": (429, "slow down"),
            "/product/b/": (404, "missing"),
            "/product/c/": (502, "bad gw"),
        },
    )

    with pytest.raises(ToolError) as e429:
        await server.kns_card(slug_or_url="a")
    assert error_payload(e429.value)["error"] == "rate_limited"
    assert error_payload(e429.value)["retryable"] is True

    with pytest.raises(ToolError) as e404:
        await server.kns_card(slug_or_url="b")
    assert error_payload(e404.value)["error"] == "not_found"
    assert error_payload(e404.value)["retryable"] is False

    with pytest.raises(ToolError) as e502:
        await server.kns_card(slug_or_url="c")
    assert error_payload(e502.value)["error"] == "transport_down"
    assert error_payload(e502.value)["retryable"] is True

    async def raise_timeout(client: Any, url: str, **kwargs: Any) -> tuple[int, str]:
        raise httpx.ReadTimeout("")

    monkeypatch.setattr(server, "get_text_with_retries", raise_timeout)
    with pytest.raises(ToolError) as eto:
        await server.kns_card(slug_or_url="d")
    payload = error_payload(eto.value)
    assert payload["error"] == "timeout"
    assert "ReadTimeout" in payload["message"]

    async def raise_connect(client: Any, url: str, **kwargs: Any) -> tuple[int, str]:
        raise httpx.ConnectError("refused")

    monkeypatch.setattr(server, "get_text_with_retries", raise_connect)
    with pytest.raises(ToolError) as econ:
        await server.kns_card(slug_or_url="e")
    assert error_payload(econ.value)["error"] == "transport_down"


# -------------------------------------------------------- tri-state selfcheck ----


@pytest.mark.req("R-SELFCHECK-GATES-PRICE")
async def test_selfcheck_tri_state_healthy_drift_and_inconclusive(monkeypatch: pytest.MonkeyPatch) -> None:
    # 1) Healthy baseline
    stub_transport(
        monkeypatch,
        loc_replies={"/search.aspx": (200, load("search_i5_14600k.html"), "")},
        get_replies={"/product/processor-intel-core-i5-14600kf-oem/": (200, load("card_i5_14600kf.html"))},
    )
    ok = await server.kns_selfcheck()
    assert ok.status == "success"
    assert ok.checks["search"].state == "healthy"
    assert ok.checks["card"].state == "healthy"
    assert ok.tool_count == 2

    # 2) Priceless listing -> drift_detected with reason="no_prices" (NO manual cache clear!)
    stripped = re.sub(
        r'(<span class="fs-24 fw-bold goods-price1">)[^<]+(</span>)', r"\1no-price\2", load("search_i5_14600k.html")
    )
    stub_transport(
        monkeypatch,
        loc_replies={"/search.aspx": (200, stripped, "")},
        get_replies={"/product/processor-intel-core-i5-14600kf-oem/": (200, load("card_i5_14600kf.html"))},
    )
    drift = await server.kns_selfcheck()
    assert drift.status == "drift_detected"
    assert drift.checks["search"].state == "drift"
    assert drift.checks["search"].model_dump().get("reason") == "no_prices"
    assert len(server._cache) == 0

    # 3) Recovery back to healthy without clearing cache
    stub_transport(
        monkeypatch,
        loc_replies={"/search.aspx": (200, load("search_i5_14600k.html"), "")},
        get_replies={"/product/processor-intel-core-i5-14600kf-oem/": (200, load("card_i5_14600kf.html"))},
    )
    recovered = await server.kns_selfcheck()
    assert recovered.status == "success"
    assert recovered.checks["search"].state == "healthy"
    assert len(server._cache) == 0

    # 4) Transport/429 block -> inconclusive (NEVER drift!)
    stub_transport(monkeypatch, loc_replies={"/search.aspx": (429, "limit", "")})
    inc = await server.kns_selfcheck()
    assert inc.status == "inconclusive"
    assert inc.checks["search"].state == "inconclusive"
    assert inc.checks["card"].state == "inconclusive"


@pytest.mark.req("R-CACHE-VALIDATED")
async def test_priceless_search_and_instock_card_never_poison_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    # 1) Priceless search returns healthy=False and does NOT enter _cache
    good_search = load("search_i5_14600k.html")
    priceless_search = re.sub(
        r'(<span class="fs-24 fw-bold goods-price1">)[^<]+(</span>)', r"\1no-price\2", good_search
    )
    search_calls = 0

    async def flaky_search(client: Any, url: str) -> tuple[int, str, str]:
        nonlocal search_calls
        search_calls += 1
        return 200, (priceless_search if search_calls == 1 else good_search), ""

    monkeypatch.setattr(server, "_get_with_location", flaky_search)
    bad_res = await server.kns_search(query="i5-14600K")
    assert bad_res.meta.healthy is False
    assert len(server._cache) == 0

    good_res = await server.kns_search(query="i5-14600K")
    assert good_res.meta.healthy is True
    assert good_res.items[0].price_rub == 22725.0
    assert search_calls == 2 and len(server._cache) == 1

    # 2) Priceless in-stock card returns healthy=False and does NOT enter _cache
    server._cache.clear()
    good_card = load("card_i5_14600kf.html")
    priceless_card = re.sub(r"22[\s\u00a0]?725", "", good_card)
    card_calls = 0

    async def flaky_card(client: Any, url: str, **kwargs: Any) -> tuple[int, str]:
        nonlocal card_calls
        card_calls += 1
        return 200, (priceless_card if card_calls == 1 else good_card)

    monkeypatch.setattr(server, "get_text_with_retries", flaky_card)
    bad_card = await server.kns_card(slug_or_url="processor-intel-core-i5-14600kf-oem")
    assert bad_card.price_rub is None
    assert bad_card.meta.healthy is False
    assert len(server._cache) == 0

    ok_card = await server.kns_card(slug_or_url="processor-intel-core-i5-14600kf-oem")
    assert ok_card.price_rub == 22725.0
    assert ok_card.meta.healthy is True
    assert card_calls == 2 and len(server._cache) == 1

    # 3) Honest out-of-stock card without price stays healthy=True and IS cached
    server._cache.clear()
    oos_card = re.sub(r"19[\s\u00a0]?377", "", load("card_sold_out.html"))
    oos_calls = 0

    async def get_oos(client: Any, url: str, **kwargs: Any) -> tuple[int, str]:
        nonlocal oos_calls
        oos_calls += 1
        return 200, oos_card

    monkeypatch.setattr(server, "get_text_with_retries", get_oos)
    o1 = await server.kns_card(slug_or_url="materinskaya-plata-msi-b850m-gaming-plus-wifi6e")
    o2 = await server.kns_card(slug_or_url="materinskaya-plata-msi-b850m-gaming-plus-wifi6e")
    assert o1.in_stock is False and o1.price_rub is None and o1.meta.healthy is True
    assert o2.price_rub is None and oos_calls == 1 and len(server._cache) == 1


@pytest.mark.req("R-SELFCHECK-GATES-PRICE")
async def test_selfcheck_empty_search_reports_empty_search_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_transport(monkeypatch, loc_replies={"/search.aspx": (200, load("search_empty.html"), "")})
    res = await server.kns_selfcheck()
    assert res.status == "drift_detected"
    assert res.checks["search"].state == "drift"
    assert res.checks["search"].model_dump().get("reason") == "empty_search"
    assert res.checks["card"].state == "inconclusive"


@pytest.mark.req("R-CACHE-VALIDATED")
async def test_search_redirect_to_oos_vs_instock_priceless_card_cache_consistency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1) 301 -> /product/... to honest OOS priceless card: healthy=True AND cached
    oos_card = re.sub(r"19[\s\u00a0]?377", "", load("card_sold_out.html"))
    oos_fetches = 0

    async def redir_oos(client: Any, url: str) -> tuple[int, str, str]:
        return 301, "", "https://www.kns.ru/product/materinskaya-plata-msi-b850m-gaming-plus-wifi6e/"

    async def get_oos(client: Any, url: str, **kwargs: Any) -> tuple[int, str]:
        nonlocal oos_fetches
        oos_fetches += 1
        return 200, oos_card

    monkeypatch.setattr(server, "_get_with_location", redir_oos)
    monkeypatch.setattr(server, "get_text_with_retries", get_oos)

    r1 = await server.kns_search(query="msi b850m")
    r2 = await server.kns_search(query="msi b850m")
    assert r1.meta.extraction == "card_html"
    assert r1.items[0].in_stock is False and r1.items[0].price_rub is None
    assert r1.meta.healthy is True
    assert any(w.startswith("info:out_of_stock_no_price:") for w in r1.meta.warnings)
    assert oos_fetches == 1 and len(server._cache) == 1
    assert r2.meta.healthy is True

    # 2) 301 -> /product/... to in-stock priceless card: healthy=False, NOT cached, recovers on retry
    server._cache.clear()
    good_card = load("card_i5_14600kf.html")
    priceless_instock = re.sub(r"22[\s\u00a0]?725", "", good_card)
    card_calls = 0

    async def redir_instock(client: Any, url: str) -> tuple[int, str, str]:
        return 301, "", "https://www.kns.ru/product/processor-intel-core-i5-14600kf-oem/"

    async def flaky_card(client: Any, url: str, **kwargs: Any) -> tuple[int, str]:
        nonlocal card_calls
        card_calls += 1
        return 200, (priceless_instock if card_calls == 1 else good_card)

    monkeypatch.setattr(server, "_get_with_location", redir_instock)
    monkeypatch.setattr(server, "get_text_with_retries", flaky_card)

    bad = await server.kns_search(query="i5 14600KF")
    assert bad.meta.healthy is False
    assert bad.items[0].price_rub is None
    assert len(server._cache) == 0

    ok = await server.kns_search(query="i5 14600KF")
    assert ok.meta.healthy is True
    assert ok.items[0].price_rub == 22725.0
    assert card_calls == 2 and len(server._cache) == 1


@pytest.mark.req("R-CACHE-AND-FAULT-ISOLATION.cooldown-propagation")
async def test_get_with_location_respects_host_cooldowns(monkeypatch: pytest.MonkeyPatch) -> None:
    hits = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal hits
        hits += 1
        return httpx.Response(429, text="slow down", headers={"Retry-After": "30"})

    monkeypatch.setattr(server._settings, "net_retries", 0)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        status, _text, _loc = await server._get_with_location(client, f"{server.SITE_BASE}/search.aspx?s_word=cpu")
        assert status == 429
        assert hits == 1

        with pytest.raises(RateLimitedError):
            await server._get_with_location(client, f"{server.SITE_BASE}/search.aspx?s_word=gpu")
        assert hits == 1, "active HostCooldowns window must fast-fail without hitting upstream"
