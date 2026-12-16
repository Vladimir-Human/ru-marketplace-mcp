"""Offline tool-layer tests for the NIX MCP connector.

Only HTTP transport seams (``_ensure_anon_cookie``, ``_post_fast_search``,
``_get_bytes_with_retries``) are replaced; real fixtures, real cp1251 decoding,
real parsers, real validation, real caching, and real MCP client schemas run.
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
from mcp_core.errors import RateLimitedError
from mcp_core.output_schema import registered_tools
from mcp_core.pacing import host_cooldowns
from nix_connector import __version__, server

FIXTURES = Path(__file__).parent / "fixtures"


def load_text(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def error_payload(exc: ToolError) -> dict[str, Any]:
    return json.loads(str(exc))


@pytest.fixture(autouse=True)
def reset_state(monkeypatch: pytest.MonkeyPatch):
    server._cache.clear()
    host_cooldowns().reset()
    monkeypatch.setattr(server, "_anon_cookie", "")
    monkeypatch.setattr(server._limiter, "min_gap_s", 0.0)
    yield
    server._cache.clear()
    host_cooldowns().reset()


def stub_search(
    monkeypatch: pytest.MonkeyPatch,
    replies: list[tuple[int, str]],
    *,
    anon_cookie: str = "a" * 32,
) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    idx = 0

    async def fake_cookie(client: Any, *, force_refresh: bool = False) -> str:
        calls.append({"session_refresh": force_refresh})
        return anon_cookie

    async def fake_post(client: Any, s: str, query: str, page: int, store: str) -> tuple[int, str]:
        nonlocal idx
        calls.append({"cookie": s, "query": query, "page": page, "store": store})
        reply = replies[min(idx, len(replies) - 1)]
        idx += 1
        return reply

    monkeypatch.setattr(server, "_ensure_anon_cookie", fake_cookie)
    monkeypatch.setattr(server, "_post_fast_search", fake_post)
    return calls


def stub_get_bytes(
    monkeypatch: pytest.MonkeyPatch,
    mapping: dict[str, tuple[int, bytes, str, str]],
) -> list[str]:
    calls: list[str] = []

    async def fake_get(client: Any, url: str, **kwargs: Any) -> tuple[int, bytes, str, str]:
        calls.append(url)
        for needle, reply in mapping.items():
            if needle in url:
                return reply
        raise AssertionError(f"unexpected URL requested: {url}")

    monkeypatch.setattr(server, "_get_bytes_with_retries", fake_get)
    return calls


# ----------------------------------------------------------- contract/meta ----


@pytest.mark.req("R-TOOL-SCHEMA")
async def test_version_tools_annotations_and_guide_pointers() -> None:
    pyproject = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["version"] == server.SERVER_VERSION == __version__ == mcp_core.__version__

    async with Client(server.mcp) as client:
        tools = await client.list_tools()

    assert {t.name for t in tools} == {"nix_search", "nix_card"}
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
        assert f"Full field list and error codes: `guide://nix/{tool.name}`." in desc
        assert "## Return Format" not in desc and "## Error Format" not in desc
        for param, prop in tool.inputSchema.get("properties", {}).items():
            assert isinstance(prop.get("description"), str) and prop["description"].strip(), f"{tool.name}.{param}"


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
@pytest.mark.req("R-NIX-CONNECTOR", "R-NIX-CONNECTOR.isolation")
async def test_search_returns_parsed_items_from_real_fixture(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_search(monkeypatch, [(200, load_text("search_i5_14600k.json"))])

    res = await server.nix_search(query="i5-14600K", limit=10)

    assert res.returned == 3
    assert res.total_available == 35
    assert res.meta.healthy is True
    assert res.meta.extraction == "fast_search"
    assert res.items[0].price_rub == 28509.0
    assert res.items[0].superprice_rub == 27655.0
    assert res.items[1].price_rub == 162145.0
    assert res.items[1].superprice_rub is None


async def test_search_refreshes_expired_session_once_on_null_json(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = stub_search(monkeypatch, [(200, "null"), (200, load_text("search_i5_14600k.json"))])

    res = await server.nix_search(query="i5-14600K")

    assert res.returned == 3
    assert any(c.get("session_refresh") is True for c in calls)


async def test_search_empty_fixture_is_healthy(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_search(monkeypatch, [(200, load_text("search_empty.json"))])

    res = await server.nix_search(query="zzxxqq998877")

    assert res.returned == 0
    assert res.total_available == 0
    assert res.meta.healthy is True
    assert any(w.startswith("info:no_results:") for w in res.meta.warnings)


# -------------------------------------------------------------------- card ----


@pytest.mark.req("R-NO-FABRICATION")
async def test_card_resolves_numeric_id_and_decodes_cp1251_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    cp1251_bytes = load_text("card_i5_14600k.html").encode("cp1251", errors="replace")
    stub_get_bytes(
        monkeypatch,
        {
            "/goods.php?good_id=756942": (
                301,
                b"",
                "",
                "https://www.nix.ru/autocatalog/intel/CPU-Intel-Core-i5-14600K-LGA1700_756942.html",
            ),
            "/autocatalog/intel/CPU-Intel-Core-i5-14600K-LGA1700_756942.html": (
                200,
                cp1251_bytes,
                "windows-1251",
                "",
            ),
        },
    )

    card = await server.nix_card(good_id_or_url="756942")

    assert card.good_id == "756942"
    assert card.title == "Процессор Intel Core i5 14600K OEM (CM8071504821015)"
    assert card.price_rub == 28509.0
    assert card.superprice_rub == 27655.0
    assert card.corporate_price_rub == 29363.0
    assert card.in_stock is True
    assert card.meta.healthy is True


@pytest.mark.req("R-NIX-CONNECTOR", "R-NIX-CONNECTOR.prices", "R-NIX-CONNECTOR.isolation")
async def test_card_and_selfcheck_keep_superprice_separate_from_supply_dates(monkeypatch: pytest.MonkeyPatch) -> None:
    # Reorder two existing siblings in the pinned card: the price now precedes
    # the delivery time and prepayment tooltip instead of ending the offer div.
    html = load_text("card_i5_14600k.html")
    supply = html.index('<span class="goods-supply-type ')
    promo = html.index('<span class="superprice ', supply)
    end = html.index("</span></span>", promo) + len("</span></span>")
    html = html[:supply] + html[promo:end] + html[supply:promo] + html[end:]
    assert "10.12 c 18:00" in html[html.index('<span class="superprice ') :]
    stub_search(monkeypatch, [(200, load_text("search_i5_14600k.json"))])
    url = "https://www.nix.ru/autocatalog/intel/CPU-Intel-Core-i5-14600K-LGA1700_756942.html"
    calls = stub_get_bytes(monkeypatch, {url: (200, html.encode("cp1251", errors="replace"), "windows-1251", "")})

    card = await server.nix_card(good_id_or_url=url)
    check = await server.nix_selfcheck()
    assert (card.price_rub, card.superprice_rub, card.corporate_price_rub) == (28509.0, 27655.0, 29363.0)
    assert card.meta.healthy and not card.meta.warnings
    assert check.status == "success"
    assert check.checks["card"].state == "healthy"
    assert calls == [url, url]  # selfcheck must bypass the cached card


async def test_card_unknown_good_id_redirect_to_price_index_raises_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_get_bytes(
        monkeypatch,
        {"/goods.php?good_id=321164": (301, b"", "", "https://www.nix.ru/price/index.html")},
    )

    with pytest.raises(ToolError) as exc_info:
        await server.nix_card(good_id_or_url="321164")

    assert error_payload(exc_info.value)["error"] == "not_found"
    assert error_payload(exc_info.value)["retryable"] is False


@pytest.mark.req("R-INPUT-TRUST")
@pytest.mark.parametrize(
    "hostile",
    [
        "https://example.com/autocatalog/intel/CPU_756942.html",
        "http://127.0.0.1:9222/json/version",
        "https://www.nix.ru@example.com/autocatalog/intel/CPU_756942.html",
        "file:///autocatalog/intel/CPU_756942.html",
        "../../etc/passwd",
    ],
)
async def test_card_rejects_hostile_input_before_network(monkeypatch: pytest.MonkeyPatch, hostile: str) -> None:
    async def must_not_run(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("rejected input must never reach transport")

    monkeypatch.setattr(server, "_get_bytes_with_retries", must_not_run)

    with pytest.raises(ToolError) as exc_info:
        await server.nix_card(good_id_or_url=hostile)

    assert error_payload(exc_info.value)["error"] == "bad_request"


# --------------------------------------------------- errors & cache hygiene ----


@pytest.mark.req("R-CACHE-VALIDATED")
async def test_rejected_card_is_not_cached_and_recovered_card_is_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0
    good_bytes = load_text("card_i5_14600k.html").encode("cp1251", errors="replace")

    async def flaky_get(client: Any, url: str, **kwargs: Any) -> tuple[int, bytes, str, str]:
        nonlocal calls
        calls += 1
        return (
            (200, b"<html><body>broken</body></html>", "cp1251", "")
            if calls == 1
            else (200, good_bytes, "windows-1251", "")
        )

    monkeypatch.setattr(server, "_get_bytes_with_retries", flaky_get)
    url = "https://www.nix.ru/autocatalog/intel/CPU-Intel-Core-i5-14600K-LGA1700_756942.html"

    with pytest.raises(ToolError) as exc_info:
        await server.nix_card(good_id_or_url=url)
    assert error_payload(exc_info.value)["error"] == "parser_drift"
    assert len(server._cache) == 0

    recovered = await server.nix_card(good_id_or_url=url)
    assert recovered.price_rub == 28509.0
    assert calls == 2 and len(server._cache) == 1

    cached = await server.nix_card(good_id_or_url=url)
    assert cached.price_rub == 28509.0
    assert calls == 2


async def test_http_error_classification_429_502_and_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_search(monkeypatch, [(429, "limit")])
    with pytest.raises(ToolError) as e429:
        await server.nix_search(query="i5-14600K")
    assert error_payload(e429.value)["error"] == "rate_limited"
    assert error_payload(e429.value)["retryable"] is True

    stub_search(monkeypatch, [(502, "bad gateway")])
    with pytest.raises(ToolError) as e502:
        await server.nix_search(query="i5-14600K")
    assert error_payload(e502.value)["error"] == "transport_down"

    async def raise_timeout(*args: Any, **kwargs: Any) -> Any:
        raise httpx.ReadTimeout("")

    monkeypatch.setattr(server, "_post_fast_search", raise_timeout)
    with pytest.raises(ToolError) as eto:
        await server.nix_search(query="i5-14600K")
    payload = error_payload(eto.value)
    assert payload["error"] == "timeout"
    assert "ReadTimeout" in payload["message"]

    async def raise_connect(*args: Any, **kwargs: Any) -> Any:
        raise httpx.ConnectError("refused")

    monkeypatch.setattr(server, "_post_fast_search", raise_connect)
    with pytest.raises(ToolError) as econ:
        await server.nix_search(query="i5-14600K")
    assert error_payload(econ.value)["error"] == "transport_down"


# -------------------------------------------------------- tri-state selfcheck ----


@pytest.mark.req("R-SELFCHECK-GATES-PRICE")
async def test_selfcheck_tri_state_healthy_drift_and_inconclusive(monkeypatch: pytest.MonkeyPatch) -> None:
    card_bytes = load_text("card_i5_14600k.html").encode("cp1251", errors="replace")

    # 1) Healthy baseline
    stub_search(monkeypatch, [(200, load_text("search_i5_14600k.json"))])
    stub_get_bytes(monkeypatch, {"CPU-Intel-Core-i5-14600K-LGA1700_756942.html": (200, card_bytes, "windows-1251", "")})
    ok = await server.nix_selfcheck()
    assert ok.status == "success"
    assert ok.checks["search"].state == "healthy"
    assert ok.checks["card"].state == "healthy"
    assert ok.tool_count == 2

    # 2) Priceless listing -> drift_detected with reason="no_prices" (NO manual cache clear!)
    payload = json.loads(load_text("search_i5_14600k.json"))
    payload["goods"]["html"] = re.sub(r">(\d[\d&nbsp; ]{3,})<", ">no-price<", payload["goods"]["html"])
    stub_search(monkeypatch, [(200, json.dumps(payload, ensure_ascii=False))])
    drift = await server.nix_selfcheck()
    assert drift.status == "drift_detected"
    assert drift.checks["search"].state == "drift"
    assert drift.checks["search"].model_dump().get("reason") == "no_prices"
    assert len(server._cache) == 0

    # 3) Recovery back to healthy without clearing cache
    stub_search(monkeypatch, [(200, load_text("search_i5_14600k.json"))])
    stub_get_bytes(monkeypatch, {"CPU-Intel-Core-i5-14600K-LGA1700_756942.html": (200, card_bytes, "windows-1251", "")})
    recovered = await server.nix_selfcheck()
    assert recovered.status == "success"
    assert recovered.checks["search"].state == "healthy"
    assert len(server._cache) == 0

    # 4) Transport/429 block -> inconclusive (NEVER drift!)
    stub_search(monkeypatch, [(429, "rate limited")])
    inc = await server.nix_selfcheck()
    assert inc.status == "inconclusive"
    assert inc.checks["search"].state == "inconclusive"
    assert inc.checks["card"].state == "inconclusive"


@pytest.mark.req("R-CACHE-VALIDATED")
async def test_priceless_search_and_instock_card_never_poison_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    # 1) Priceless search returns healthy=False and does NOT enter _cache
    good_text = load_text("search_i5_14600k.json")
    bad_payload = json.loads(good_text)
    bad_payload["goods"]["html"] = re.sub(r">(\d[\d&nbsp; ]{3,})<", ">no-price<", bad_payload["goods"]["html"])
    bad_text = json.dumps(bad_payload, ensure_ascii=False)
    calls = 0

    async def fake_cookie(*args: Any, **kwargs: Any) -> str:
        return "test_cookie"

    async def flaky_search(*args: Any, **kwargs: Any) -> tuple[int, str]:
        nonlocal calls
        calls += 1
        return 200, (bad_text if calls == 1 else good_text)

    monkeypatch.setattr(server, "_ensure_anon_cookie", fake_cookie)
    monkeypatch.setattr(server, "_post_fast_search", flaky_search)

    bad_res = await server.nix_search(query="i5-14600K")
    assert bad_res.meta.healthy is False
    assert len(server._cache) == 0

    good_res = await server.nix_search(query="i5-14600K")
    assert good_res.meta.healthy is True
    assert good_res.items[0].price_rub == 28509.0
    assert calls == 2 and len(server._cache) == 1

    # 2) Priceless in-stock card returns healthy=False and does NOT enter _cache
    server._cache.clear()
    good_html = load_text("card_i5_14600k.html")
    priceless_html = re.sub(r"28(?:&nbsp;|[\s\u00a0])?509", "", good_html)
    good_bytes = good_html.encode("cp1251", errors="replace")
    priceless_bytes = priceless_html.encode("cp1251", errors="replace")
    card_calls = 0

    async def flaky_card(client: Any, url: str) -> tuple[int, bytes, str, str]:
        nonlocal card_calls
        card_calls += 1
        return 200, (priceless_bytes if card_calls == 1 else good_bytes), "windows-1251", ""

    monkeypatch.setattr(server, "_get_bytes_with_retries", flaky_card)
    url = "https://www.nix.ru/autocatalog/intel/CPU-Intel-Core-i5-14600K-LGA1700_756942.html"

    bad_card = await server.nix_card(good_id_or_url=url)
    assert bad_card.price_rub is None
    assert bad_card.meta.healthy is False
    assert len(server._cache) == 0

    ok_card = await server.nix_card(good_id_or_url=url)
    assert ok_card.price_rub == 28509.0
    assert ok_card.meta.healthy is True
    assert card_calls == 2 and len(server._cache) == 1

    # 3) Honest out-of-stock card without price (keeping #add_to_cart pc-component-used "Добавлено" div intact)
    server._cache.clear()
    oos_html = re.sub(
        r'<div\b[^>]*class=["\']price pc-component-non-used[^"\']*["\'][^>]*>.*?</div>',
        "",
        priceless_html,
        flags=re.S,
    ).replace("http://schema.org/InStock", "http://schema.org/OutOfStock")
    assert "pc-component-used" in oos_html and "Добавлено" in oos_html
    oos_bytes = oos_html.encode("cp1251", errors="replace")
    oos_calls = 0

    async def get_oos(client: Any, url: str) -> tuple[int, bytes, str, str]:
        nonlocal oos_calls
        oos_calls += 1
        return 200, oos_bytes, "windows-1251", ""

    monkeypatch.setattr(server, "_get_bytes_with_retries", get_oos)
    o1 = await server.nix_card(good_id_or_url=url)
    o2 = await server.nix_card(good_id_or_url=url)
    assert o1.in_stock is False and o1.price_rub is None and o1.meta.healthy is True
    assert o2.price_rub is None and oos_calls == 1 and len(server._cache) == 1


@pytest.mark.req("R-NIX-CONNECTOR.isolation", "R-NO-FABRICATION", "R-CACHE-VALIDATED")
@pytest.mark.parametrize(
    ("target", "status", "location"),
    [
        ("123456", 301, "https://www.nix.ru/autocatalog/intel/CPU_756942.html"),
        ("/goods.php?good_id=123456", 302, "/autocatalog/intel/CPU_756942.html?good_id=123456"),
    ],
)
async def test_card_rejects_a_different_product_before_following_redirect(
    monkeypatch: pytest.MonkeyPatch, target: str, status: int, location: str
) -> None:
    """Never fetch or cache another SKU under the requested numeric ID."""
    calls: list[str] = []
    lookup = f"{server.SITE_BASE}/goods.php?good_id=123456"

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if str(request.url) == lookup:
            return httpx.Response(status, headers={"Location": location})
        # A perfectly readable card for the wrong product must not make the lookup succeed.
        return httpx.Response(200, content=load_text("card_i5_14600k.html").encode("cp1251", errors="replace"))

    monkeypatch.setattr(server, "build_client", lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(respond)))
    async with Client(server.mcp) as client:
        for attempt in (1, 2):
            result = await client.call_tool("nix_card", {"good_id_or_url": target}, raise_on_error=False)
            assert calls == [lookup] * attempt
            assert result.is_error and json.loads(result.content[0].text)["error"] == "transport_down"
            assert len(server._cache) == 0


@pytest.mark.req("R-NIX-CONNECTOR.isolation", "R-CACHE-VALIDATED")
@pytest.mark.parametrize(
    "location", ["/autocatalog/intel/CPU_756942.html", "https://nix.ru/autocatalog/intel/CPU_756942.html?ref=card"]
)
async def test_card_accepts_matching_redirect_aliases_and_caches_the_card(
    monkeypatch: pytest.MonkeyPatch, location: str
) -> None:
    """Only the numeric suffix must match, not the hostname alias, slug or query string."""
    lookup = f"{server.SITE_BASE}/goods.php?good_id=756942"
    canonical = f"{server.SITE_BASE}/autocatalog/intel/CPU_756942.html"
    raw = load_text("card_i5_14600k.html").encode("cp1251", errors="replace")
    calls = stub_get_bytes(monkeypatch, {lookup: (302, b"", "", location), canonical: (200, raw, "windows-1251", "")})
    for target in ("756942", "/goods.php?good_id=756942"):
        card = await server.nix_card(good_id_or_url=target)
        assert card.good_id == "756942"
        assert card.url == f"{server.SITE_BASE}/autocatalog/intel/CPU-Intel-Core-i5-14600K-LGA1700_756942.html"
        assert card.price_rub == 28509.0 and card.in_stock is True and card.meta.healthy
    assert calls == [lookup, canonical]


@pytest.mark.req("R-NIX-CONNECTOR.isolation", "R-NO-FABRICATION", "R-CACHE-VALIDATED")
@pytest.mark.parametrize("mismatch", ["whole-card", "canonical", "cart-id", "offer-link", "http-link", "relative-link"])
async def test_card_rejects_conflicting_product_evidence_before_cache_and_recovers(
    monkeypatch: pytest.MonkeyPatch, mismatch: str
) -> None:
    """A conflicting HTTP 200 cannot become a healthy cache entry for the requested ID."""
    original = load_text("card_i5_14600k.html")
    url = f"{server.SITE_BASE}/autocatalog/intel/CPU-Intel-Core-i5-14600K-LGA1700_756942.html"
    other = url.replace("756942", "123456")
    if mismatch == "whole-card":
        changed = original.replace("756942", "123456")
    elif mismatch == "canonical":
        changed = original.replace(f'rel="canonical" href="{url}"', f"href='{other}' rel='canonical'", 1)
    elif mismatch == "cart-id":
        changed = original.replace('data-good_id="756942"', "data-good_id='123456'", 1)
    elif mismatch in ("http-link", "relative-link"):
        scheme = "http:" if mismatch == "http-link" else ""
        changed = original.replace(f'href="{url}"', f'href="{other.replace("https:", scheme)}"', 1)
    else:
        changed = original.replace(f'itemprop="url" href="{url}"', f'itemprop="url" href="{other}"', 1)
    assert changed != original
    replies = {url: (200, changed.encode("cp1251", errors="replace"), "windows-1251", "")}
    calls = stub_get_bytes(monkeypatch, replies)
    async with Client(server.mcp) as client:
        args = {"good_id_or_url": url}
        first = await client.call_tool("nix_card", args, raise_on_error=False)
        assert first.is_error and json.loads(first.content[0].text)["error"] == "parser_drift"
        assert len(server._cache) == 0
        replies[url] = (200, original.encode("cp1251", errors="replace"), "windows-1251", "")
        for _ in range(2):
            repaired = (await client.call_tool("nix_card", args)).structured_content
            assert repaired["good_id"] == "756942" and repaired["price_rub"] == 28509.0
            assert repaired["meta"]["healthy"] and repaired["in_stock"] is True
    assert calls == [url, url]


@pytest.mark.req("R-NIX-CONNECTOR.isolation")
async def test_card_ignores_replacement_ids_and_allows_missing_identity_markers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A replacement widget's data-good_id or a commented link is not the main product."""
    original = load_text("card_i5_14600k.html")
    url = f"{server.SITE_BASE}/autocatalog/intel/CPU_756942.html"
    changed = original.replace('rel="canonical"', 'rel="alternate"', 1).replace('itemprop="url"', 'itemprop="sku"', 1)
    changed = changed.replace('data-good_id="756942"', "", 1).replace('data-good_id="756942"', 'data-good_id="123456"')
    assert 'data-good_id="123456"' in changed
    changed = changed.replace(
        "</head>", '<!-- <link rel="canonical" href="/autocatalog/intel/CPU_123456.html"> --></head>'
    )
    stub_get_bytes(monkeypatch, {url: (200, changed.encode("cp1251", errors="replace"), "windows-1251", "")})
    card = await server.nix_card(good_id_or_url=url)
    assert card.good_id == "756942" and card.price_rub == 28509.0 and card.meta.healthy
    assert card.url == url


@pytest.mark.req("R-INPUT-TRUST")
async def test_card_refuses_off_host_and_unexpected_redirects_as_transport_down(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stub_get_bytes(
        monkeypatch,
        {
            "good_id=756942": (302, b"", "utf-8", "https://evil.example/autocatalog/intel/CPU_756942.html"),
            "good_id=756943": (302, b"", "utf-8", "https://www.nix.ru/other/unexpected.html"),
            "good_id=321164": (301, b"", "utf-8", "https://www.nix.ru/price/index.html"),
        },
    )

    with pytest.raises(ToolError) as e_off:
        await server.nix_card(good_id_or_url="756942")
    p_off = error_payload(e_off.value)
    assert p_off["error"] == "transport_down"
    assert p_off["retryable"] is True

    with pytest.raises(ToolError) as e_unexp:
        await server.nix_card(good_id_or_url="756943")
    assert error_payload(e_unexp.value)["error"] == "transport_down"

    with pytest.raises(ToolError) as e_nf:
        await server.nix_card(good_id_or_url="321164")
    assert error_payload(e_nf.value)["error"] == "not_found"


@pytest.mark.req("R-SELFCHECK-GATES-PRICE")
async def test_selfcheck_empty_search_reports_empty_search_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_search(monkeypatch, [(200, load_text("search_empty.json"))])
    res = await server.nix_selfcheck()
    assert res.status == "drift_detected"
    assert res.checks["search"].state == "drift"
    assert res.checks["search"].model_dump().get("reason") == "empty_search"
    assert res.checks["card"].state == "inconclusive"


@pytest.mark.req("R-CACHE-AND-FAULT-ISOLATION.cooldown-propagation")
async def test_nix_http_helpers_respect_host_cooldowns(monkeypatch: pytest.MonkeyPatch) -> None:
    hits = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal hits
        hits += 1
        return httpx.Response(429, text="slow down", headers={"Retry-After": "30"})

    monkeypatch.setattr(server._settings, "net_retries", 0)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(RateLimitedError) as first:
            await server._get_bytes_with_retries(client, f"{server.SITE_BASE}/goods.php?good_id=1")
        assert first.value.retry_after_s is not None and 29 < first.value.retry_after_s <= 30
        assert hits == 1

        with pytest.raises(RateLimitedError):
            await server._post_fast_search(client, "cookie", "cpu", 1, "moscow")
        assert hits == 1, "active HostCooldowns window recorded by GET must fast-fail POST without hitting upstream"


@pytest.mark.req("R-NIX-CONNECTOR.retry-hint")
@pytest.mark.parametrize("header", ["30", None, "invalid"])
@pytest.mark.parametrize("mode", ["search", "bootstrap", "id", "url"])
async def test_first_429_reports_active_cooldown(monkeypatch: pytest.MonkeyPatch, header, mode) -> None:
    hits = []

    def handler(request: httpx.Request) -> httpx.Response:
        hits.append((request.method, request.url.path))
        return httpx.Response(429, headers={"Retry-After": header} if header is not None else {})

    monkeypatch.setattr(server, "build_client", lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    if mode == "search":
        monkeypatch.setattr(server, "_anon_cookie", "fixture-cookie")
    if mode in ("search", "bootstrap"):
        name, args = "nix_search", {"query": "cpu"}
    else:
        product = "321164" if mode == "id" else "https://www.nix.ru/autocatalog/cpu/Test_321164.html"
        name, args = "nix_card", {"good_id_or_url": product}
    async with Client(server.mcp) as client:
        for _ in range(2):
            res = await client.call_tool(name, args, raise_on_error=False)
            assert res.is_error
            payload = json.loads(res.content[0].text)
            assert payload["error"] == "rate_limited"
            delay = payload.get("retry_after_s", 0)
            if header == "30":
                assert 29 < delay <= 30, payload
            else:
                assert delay == 0, payload
    assert len(hits) == (1 if header == "30" else 2)


# --------------------------------------------------- live offers hydration ----


def _card_with_offers_wrapper(
    data_url: str,
    *,
    static_price: int = 24428,
    static_super: int = 23696,
    static_corp: int = 25160,
) -> str:
    html = load_text("card_i5_14600k.html")
    html = html.replace('content="28509"', f'content="{static_price}"')
    html = html.replace("28 509", f"{static_price:,}".replace(",", " "))
    html = html.replace("27 655", f"{static_super:,}".replace(",", " "))
    html = html.replace("29 363", f"{static_corp:,}".replace(",", " "))
    escaped = data_url.replace("&", "&amp;")
    wrapper = f'<div id="goods_offers" data-url="{escaped}" class="goods-supply-type-cheap">'
    marker = '<div id="goods_prices"'
    assert marker in html
    return html.replace(marker, wrapper + marker, 1)


def _live_offers_fragment(
    *,
    good_id: str = "756942",
    cheap_price: int = 24556,
    fast_price: int = 24591,
    super_price: int = 23820,
    corp_price: int = 25292,
    availability: str = "InStock",
) -> str:
    cheap_s = f"{cheap_price:,}".replace(",", " ")
    fast_s = f"{fast_price:,}".replace(",", " ")
    super_s = f"{super_price:,}".replace(",", " ")
    corp_s = f"{corp_price:,}".replace(",", " ")
    return (
        '<div id="goods_prices" itemprop="offers" itemscope itemtype="http://schema.org/Offer">'
        f'<meta id="meta_price" itemprop="price" content="{cheap_price}" />'
        '<meta itemprop="priceCurrency" content="RUB" />'
        f'<link itemprop="availability" href="http://schema.org/{availability}" />'
        f'<link itemprop="url" href="https://www.nix.ru/autocatalog/intel/CPU-Intel-Core-i5-14600K-LGA1700_{good_id}.html" />'
        f'<div id="add_to_cart" class="btn CanBeSold" data-good_id="{good_id}" data-offer-type="null">'
        f'<div class="price pc-component-non-used pc-component-inactive goods-supply-type-fast">'
        f'ЦЕНА: <span class="nowrap">{fast_s} руб.</span></div>'
        f'<div class="price pc-component-non-used pc-component-inactive goods-supply-type-cheap">'
        f'ЦЕНА: <span class="nowrap">{cheap_s} руб.</span></div>'
        '<div class="price pc-component-used">Добавлено</div>'
        f'<div class="price_bn pc-component-inactive goods-supply-type-cheap">'
        f'за б/н юрлицам: <span class="nowrap">{corp_s} руб.</span></div>'
        '<input class="type-of-supply-input" type="radio" name="contact" value="cheap" checked="" data-offer-type="null">'
        f'<input class="type-of-supply-input" type="radio" name="contact" value="fast" '
        f"data-offer-type='{{&quot;OfferID&quot;:1,&quot;PriceRUR&quot;:&quot;{fast_price}.00&quot;}}'>"
        "</div></div>"
        f'<div class="goods-offer-msk"><span class="superprice ">СУПЕРЦЕНА &mdash; '
        f'<span class="nowrap">{super_s} руб.</span></span></div>'
    )


@pytest.mark.req("R-NIX-CONNECTOR.prices", "R-CACHE-VALIDATED")
async def test_card_hydrates_live_offers_updating_prices_and_preserving_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When #goods_offers carries a valid data-url, nix_card hydrates live prices while preserving card metadata."""
    card_url = f"{server.SITE_BASE}/autocatalog/intel/CPU-Intel-Core-i5-14600K-LGA1700_756942.html"
    offers_url = f"{server.SITE_BASE}/goods.php?view=offers&good_id=756942&hash=deadbeef01"
    static_bytes = _card_with_offers_wrapper(offers_url).encode("cp1251", errors="replace")
    offers_bytes = _live_offers_fragment().encode("cp1251", errors="replace")
    seen: list[tuple[str, dict[str, str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((str(request.url), dict(request.headers)))
        if str(request.url) == card_url:
            return httpx.Response(
                200, content=static_bytes, headers={"Content-Type": "text/html; charset=windows-1251"}
            )
        if str(request.url) == offers_url:
            return httpx.Response(
                200, content=offers_bytes, headers={"Content-Type": "text/html; charset=windows-1251"}
            )
        raise AssertionError(f"unexpected request: {request.url}")

    monkeypatch.setattr(server, "build_client", lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(handler)))

    first = await server.nix_card(good_id_or_url=card_url)
    second = await server.nix_card(good_id_or_url=card_url)

    assert [u for u, _ in seen] == [card_url, offers_url]
    offers_headers = {k.lower(): v for k, v in seen[1][1].items()}
    assert offers_headers.get("referer") == card_url
    assert offers_headers.get("x-requested-with") == "XMLHttpRequest"
    for card in (first, second):
        assert card.good_id == "756942"
        assert card.price_rub == 24556.0
        assert card.superprice_rub == 23820.0
        assert card.corporate_price_rub == 25292.0
        assert card.in_stock is True
        assert card.title == "Процессор Intel Core i5 14600K OEM (CM8071504821015)"
        assert card.brand == "Intel"
        assert card.sku == "CM8071504821015"
        assert card.specs and card.image
        assert card.meta.healthy is True and not card.meta.warnings
    assert len(server._cache) == 1


@pytest.mark.req("R-NIX-CONNECTOR.isolation", "R-NAV-HOSTS")
@pytest.mark.parametrize(
    "bad_url",
    [
        "http://www.nix.ru/goods.php?view=offers&good_id=756942&hash=abc",
        "https://evil.example/goods.php?view=offers&good_id=756942&hash=abc",
        "https://www.nix.ru@evil.example/goods.php?view=offers&good_id=756942&hash=abc",
        "https://www.nix.ru:8443/goods.php?view=offers&good_id=756942&hash=abc",
        "https://www.nix.ru/other.php?view=offers&good_id=756942&hash=abc",
        "https://www.nix.ru/goods.php?view=card&good_id=756942&hash=abc",
        "https://www.nix.ru/goods.php?view=offers&good_id=999999&hash=abc",
        "https://www.nix.ru/goods.php?view=offers&hash=abc",
    ],
)
async def test_card_rejects_hostile_or_mismatched_offers_data_url_with_zero_extra_requests(
    monkeypatch: pytest.MonkeyPatch, bad_url: str
) -> None:
    """Invalid, off-host, wrong-path, or wrong-good_id #goods_offers URLs never trigger an HTTP call."""
    card_url = f"{server.SITE_BASE}/autocatalog/intel/CPU-Intel-Core-i5-14600K-LGA1700_756942.html"
    static_bytes = _card_with_offers_wrapper(bad_url).encode("cp1251", errors="replace")
    calls = stub_get_bytes(monkeypatch, {card_url: (200, static_bytes, "windows-1251", "")})

    card = await server.nix_card(good_id_or_url=card_url)

    assert calls == [card_url]
    assert card.price_rub == 24428.0


@pytest.mark.req("R-NIX-CONNECTOR.isolation", "R-NO-FABRICATION", "R-CACHE-VALIDATED")
async def test_card_refuses_mismatched_good_id_in_live_offers_and_skips_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A live offers fragment identifying another good_id raises parser_drift and never enters _cache."""
    card_url = f"{server.SITE_BASE}/autocatalog/intel/CPU-Intel-Core-i5-14600K-LGA1700_756942.html"
    offers_url = f"{server.SITE_BASE}/goods.php?view=offers&good_id=756942&hash=abc123"
    static_bytes = _card_with_offers_wrapper(offers_url).encode("cp1251", errors="replace")
    wrong_bytes = _live_offers_fragment(good_id="123456", cheap_price=9999).encode("cp1251", errors="replace")
    right_bytes = _live_offers_fragment(good_id="756942", cheap_price=24556).encode("cp1251", errors="replace")
    replies = {
        card_url: (200, static_bytes, "windows-1251", ""),
        offers_url: (200, wrong_bytes, "windows-1251", ""),
    }
    calls = stub_get_bytes(monkeypatch, replies)

    with pytest.raises(ToolError) as exc_info:
        await server.nix_card(good_id_or_url=card_url)
    assert error_payload(exc_info.value)["error"] == "parser_drift"
    assert len(server._cache) == 0

    replies[offers_url] = (200, right_bytes, "windows-1251", "")
    recovered = await server.nix_card(good_id_or_url=card_url)
    assert recovered.price_rub == 24556.0 and recovered.meta.healthy is True
    assert len(server._cache) == 1
    assert calls == [card_url, offers_url, card_url, offers_url]


@pytest.mark.req("R-NIX-CONNECTOR.retry-hint", "R-CACHE-VALIDATED")
async def test_card_propagates_429_cooldown_from_live_offers_without_serving_stale(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HTTP 429 on view=offers propagates RateLimitedError with Retry-After and never serves stale prices."""
    card_url = f"{server.SITE_BASE}/autocatalog/intel/CPU-Intel-Core-i5-14600K-LGA1700_756942.html"
    offers_url = f"{server.SITE_BASE}/goods.php?view=offers&good_id=756942&hash=abc123"
    static_bytes = _card_with_offers_wrapper(offers_url).encode("cp1251", errors="replace")
    hits: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hits.append(str(request.url))
        if str(request.url) == card_url:
            return httpx.Response(
                200, content=static_bytes, headers={"Content-Type": "text/html; charset=windows-1251"}
            )
        return httpx.Response(429, headers={"Retry-After": "30"})

    monkeypatch.setattr(server, "build_client", lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(handler)))

    async with Client(server.mcp) as client:
        first = await client.call_tool("nix_card", {"good_id_or_url": card_url}, raise_on_error=False)
        assert first.is_error
        payload = json.loads(first.content[0].text)
        assert payload["error"] == "rate_limited"
        assert 29 < payload.get("retry_after_s", 0) <= 30
        assert len(server._cache) == 0

        # Active host cooldown blocks a second request immediately without touching upstream.
        second = await client.call_tool("nix_card", {"good_id_or_url": card_url}, raise_on_error=False)
        assert second.is_error and json.loads(second.content[0].text)["error"] == "rate_limited"
    assert hits == [card_url, offers_url]


@pytest.mark.req("R-NIX-CONNECTOR.prices", "R-CACHE-VALIDATED")
@pytest.mark.parametrize("failure", ["http_502", "redirect_302", "empty_body", "connect_error"])
async def test_card_transient_live_offers_failure_warns_and_skips_cache(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """Transient view=offers failure keeps static prices with an explicit warning and skips cache."""
    card_url = f"{server.SITE_BASE}/autocatalog/intel/CPU-Intel-Core-i5-14600K-LGA1700_756942.html"
    offers_url = f"{server.SITE_BASE}/goods.php?view=offers&good_id=756942&hash=abc123"
    static_bytes = _card_with_offers_wrapper(offers_url).encode("cp1251", errors="replace")
    offers_bytes = _live_offers_fragment().encode("cp1251", errors="replace")
    monkeypatch.setattr(server._settings, "net_retries", 0)
    offers_attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal offers_attempts
        if str(request.url) == card_url:
            return httpx.Response(
                200, content=static_bytes, headers={"Content-Type": "text/html; charset=windows-1251"}
            )
        offers_attempts += 1
        if offers_attempts == 1:
            if failure == "http_502":
                return httpx.Response(502, text="bad gateway")
            if failure == "redirect_302":
                return httpx.Response(302, headers={"Location": "https://www.nix.ru/price/index.html"})
            if failure == "empty_body":
                return httpx.Response(200, content=b"")
            raise httpx.ConnectError("connection reset", request=request)
        return httpx.Response(200, content=offers_bytes, headers={"Content-Type": "text/html; charset=windows-1251"})

    monkeypatch.setattr(server, "build_client", lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(handler)))

    degraded = await server.nix_card(good_id_or_url=card_url)
    assert degraded.price_rub == 24428.0
    assert degraded.meta.healthy is False
    assert any("live_offers_unavailable" in w for w in degraded.meta.warnings)
    assert len(server._cache) == 0

    recovered = await server.nix_card(good_id_or_url=card_url)
    assert recovered.price_rub == 24556.0
    assert recovered.meta.healthy is True and not recovered.meta.warnings
    assert offers_attempts == 2 and len(server._cache) == 1


@pytest.mark.req("R-NIX-CONNECTOR.retry-hint", "R-CACHE-VALIDATED")
@pytest.mark.parametrize("status_code", [401, 403, 503])
async def test_card_raises_rate_limited_on_non_200_captcha_wall_from_live_offers(
    monkeypatch: pytest.MonkeyPatch, status_code: int
) -> None:
    """CAPTCHA walls returned with HTTP 401/403/503 on view=offers must raise rate_limited, never serve stale HTML."""
    card_url = f"{server.SITE_BASE}/autocatalog/intel/CPU-Intel-Core-i5-14600K-LGA1700_756942.html"
    offers_url = f"{server.SITE_BASE}/goods.php?view=offers&good_id=756942&hash=abc123"
    static_bytes = _card_with_offers_wrapper(offers_url).encode("cp1251", errors="replace")
    captcha_bytes = "<html><body><h1>Проверка браузера (Qrator)</h1></body></html>".encode("cp1251", errors="replace")
    monkeypatch.setattr(server._settings, "net_retries", 0)

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == card_url:
            return httpx.Response(
                200, content=static_bytes, headers={"Content-Type": "text/html; charset=windows-1251"}
            )
        return httpx.Response(
            status_code, content=captcha_bytes, headers={"Content-Type": "text/html; charset=windows-1251"}
        )

    monkeypatch.setattr(server, "build_client", lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(handler)))

    with pytest.raises(ToolError) as exc_info:
        await server.nix_card(good_id_or_url=card_url)
    payload = error_payload(exc_info.value)
    assert payload["error"] == "rate_limited"
    assert payload.get("retry_after_s") == 120.0
    assert len(server._cache) == 0
