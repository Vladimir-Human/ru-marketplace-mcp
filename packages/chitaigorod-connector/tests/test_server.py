"""Offline server, transport, cache, selfcheck, and schema tests for Chitai-gorod.

Transport fakes sit strictly at the HTTP seam (``get_text_with_retries`` and
``_bootstrap_guest_token``), so every test exercises real JSON decoding, real
``parser.py`` normalization, real resilience checks, and the real TTL cache.
"""

from __future__ import annotations

import copy
import json
import tomllib
from pathlib import Path
from typing import Any

import httpx
import mcp_core
import pytest
from chitaigorod_connector import server
from fastmcp import Client
from fastmcp.exceptions import ToolError
from mcp_core.output_schema import registered_tools
from mcp_core.pacing import host_cooldowns
from mcp_core.sources import MARKETPLACE_PRICE_WORDING
from mcp_core.transport.http_tier import BodyTooLargeError

FIXTURES = Path(__file__).parent / "fixtures"
PACKAGE_ROOT = Path(__file__).resolve().parents[1]


def load_text(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def load_json(name: str) -> Any:
    return json.loads(load_text(name))


def error_payload(err: ToolError) -> dict[str, Any]:
    return json.loads(str(err))


@pytest.fixture(autouse=True)
def reset_state(monkeypatch: pytest.MonkeyPatch):
    server._cache.clear()
    monkeypatch.setattr(server._limiter, "min_gap_s", 0.0)
    monkeypatch.setattr(server, "_guest_token", "Bearer fake-guest-jwt")
    monkeypatch.setattr(server, "_guest_token_exp", 9_999_999_999.0)
    yield
    server._cache.clear()


def stub_get(
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    body: str,
    *,
    captured: list[dict[str, Any]] | None = None,
) -> None:
    async def fake_get(client: Any, url: str, **kwargs: Any) -> tuple[int, str]:
        if captured is not None:
            captured.append({"url": url, "headers": kwargs.get("headers")})
        return status, body

    monkeypatch.setattr(server, "get_text_with_retries", fake_get)


# ----------------------------------------------------------- contract / wire --


@pytest.mark.req("R-CHITAIGOROD-CONNECTOR.tier1-books")
def test_version_and_mcp_contract() -> None:
    pyproject = tomllib.loads((PACKAGE_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["version"] == server.SERVER_VERSION == mcp_core.__version__

    tools = {tool.name: tool for tool in registered_tools(server.mcp)}
    assert set(tools) == {"chitaigorod_search", "chitaigorod_card"}
    for name, tool in tools.items():
        ann = tool.annotations
        assert ann is not None
        assert ann.readOnlyHint is True
        assert ann.destructiveHint is False
        assert ann.idempotentHint is True
        assert ann.openWorldHint is True
        assert f"guide://chitaigorod/{name}" in (tool.description or "")

    assert MARKETPLACE_PRICE_WORDING in (server.ChitaigorodCardResponse.model_fields["old_price_rub"].description or "")
    assert MARKETPLACE_PRICE_WORDING in (server.ChitaigorodProduct.model_fields["old_price_rub"].description or "")


# --------------------------------------------------------------- search tool --


@pytest.mark.req("R-CHITAIGOROD-CONNECTOR.tier1-books")
async def test_search_returns_parsed_books_and_caches_healthy(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []
    stub_get(monkeypatch, 200, load_text("search_master_live.json"), captured=calls)

    first = await server.chitaigorod_search(query="Мастер и Маргарита", page=1, limit=5, sort="relevance")
    assert first.returned == 5
    assert first.total_available == 306
    assert first.has_next_page is True
    assert first.meta.healthy is True
    assert first.meta.cached is False
    assert first.items[0].product_id == "2926100"
    assert first.items[0].price_rub == 319.0
    assert first.items[0].authors == ["Михаил Афанасьевич Булгаков"]
    assert len(calls) == 1
    assert "sortPreset=relevance" in calls[0]["url"]

    second = await server.chitaigorod_search(query="Мастер и Маргарита", page=1, limit=5, sort="relevance")
    assert second.meta.cached is True
    assert len(calls) == 1


@pytest.mark.req("R-CHITAIGOROD-CONNECTOR.tier1-books")
async def test_search_empty_result_is_healthy_not_error(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_get(monkeypatch, 200, load_text("search_empty_live.json"))
    res = await server.chitaigorod_search(query="zzzzzxq9918273notexist")
    assert res.returned == 0
    assert res.total_available == 0
    assert res.meta.healthy is True
    assert any("info:no_results" in w for w in res.meta.warnings)


@pytest.mark.req("R-CHITAIGOROD-CONNECTOR.tier1-books")
async def test_search_validates_query_and_sort(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []
    stub_get(monkeypatch, 200, load_text("search_master_live.json"), captured=calls)

    with pytest.raises(ToolError) as exc_q:
        await server.chitaigorod_search(query=" ")
    assert error_payload(exc_q.value)["error"] == "bad_request"

    with pytest.raises(ToolError) as exc_s:
        await server.chitaigorod_search(query="Дюна", sort="bogus")  # type: ignore[arg-type]
    assert error_payload(exc_s.value)["error"] == "bad_request"
    assert calls == []


# ----------------------------------------------------------------- card tool --


@pytest.mark.req("R-CHITAIGOROD-CONNECTOR.tier1-books")
async def test_card_accepts_numeric_id_and_url(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []
    stub_get(monkeypatch, 200, load_text("card_master_live.json"), captured=calls)

    res = await server.chitaigorod_card("2926100")
    assert res.product_id == "2926100"
    assert res.isbn == ["978-5-17-149175-8"]
    assert res.price_rub == 319.0
    assert res.old_price_rub == 389.0
    assert res.bonus_points == 47
    assert res.offline_min_price_rub == 359.0
    assert res.offline_shop_count == 78
    assert res.meta.healthy is True
    assert calls[0]["url"].endswith("/web/api/v1/products/slug/book-2926100")


@pytest.mark.req("R-NAV-HOSTS.invariant")
async def test_card_rejects_foreign_and_fetch_only_hosts_before_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []
    stub_get(monkeypatch, 200, load_text("card_master_live.json"), captured=calls)

    for bad in (
        "https://evil.example/product/master-i-margarita-2926100",
        "https://web-agr.chitai-gorod.ru/product/master-i-margarita-2926100",
        "not-a-valid-book",
    ):
        with pytest.raises(ToolError) as exc:
            await server.chitaigorod_card(bad)
        assert error_payload(exc.value)["error"] == "bad_request"
    assert calls == []


@pytest.mark.req("R-NO-FABRICATION")
async def test_card_out_of_stock_returns_none_price_and_healthy(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_get(monkeypatch, 200, load_text("card_out_of_stock_live.json"))
    res = await server.chitaigorod_card("2885923")
    assert res.in_stock is False
    assert res.price_rub is None
    assert res.old_price_rub is None
    assert res.meta.healthy is True
    assert any("info:out_of_stock" in w for w in res.meta.warnings)


@pytest.mark.req("R-CHITAIGOROD-CONNECTOR.tier1-books")
async def test_card_404_raises_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_get(monkeypatch, 404, load_text("card_not_found_live.json"))
    with pytest.raises(ToolError) as exc:
        await server.chitaigorod_card("999999999")
    assert error_payload(exc.value)["error"] == "not_found"


# ----------------------------------------- transport errors & token refresh --


@pytest.mark.req("R-CHITAIGOROD-CONNECTOR.tier1-books")
async def test_timeout_maps_to_timeout_before_transport_down(monkeypatch: pytest.MonkeyPatch) -> None:
    async def raise_timeout(client: Any, url: str, **kwargs: Any) -> tuple[int, str]:
        raise httpx.ReadTimeout("timed out")

    monkeypatch.setattr(server, "get_text_with_retries", raise_timeout)
    with pytest.raises(ToolError) as exc:
        await server.chitaigorod_search("Дюна")
    assert error_payload(exc.value)["error"] == "timeout"


@pytest.mark.req("R-CHITAIGOROD-CONNECTOR.tier1-books")
@pytest.mark.parametrize(
    ("exc_factory", "expected_code"),
    [
        (lambda: httpx.ConnectError("refused"), "transport_down"),
        (lambda: BodyTooLargeError(1024), "transport_down"),
    ],
)
async def test_transport_faults_classify_cleanly(
    monkeypatch: pytest.MonkeyPatch, exc_factory: Any, expected_code: str
) -> None:
    async def fail_get(client: Any, url: str, **kwargs: Any) -> tuple[int, str]:
        raise exc_factory()

    monkeypatch.setattr(server, "get_text_with_retries", fail_get)
    with pytest.raises(ToolError) as exc:
        await server.chitaigorod_search("Дюна")
    assert error_payload(exc.value)["error"] == expected_code


@pytest.mark.req("R-CHITAIGOROD-CONNECTOR.tier1-books")
async def test_401_refreshes_anonymous_guest_token_once(monkeypatch: pytest.MonkeyPatch) -> None:
    bootstraps = 0
    attempts = 0

    async def fake_bootstrap() -> str:
        nonlocal bootstraps
        bootstraps += 1
        return "Bearer refreshed-guest-jwt"

    async def fake_get(client: Any, url: str, **kwargs: Any) -> tuple[int, str]:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return 401, '{"message":"unauthorized"}'
        assert kwargs["headers"]["Authorization"] == "Bearer refreshed-guest-jwt"
        return 200, load_text("search_master_live.json")

    monkeypatch.setattr(server, "_bootstrap_guest_token", fake_bootstrap)
    monkeypatch.setattr(server, "get_text_with_retries", fake_get)

    res = await server.chitaigorod_search("Мастер и Маргарита")
    assert res.returned == 5
    assert bootstraps == 1
    assert attempts == 2


@pytest.mark.req("R-CHITAIGOROD-CONNECTOR.tier1-books")
async def test_429_and_waf_html_and_bad_json_classify_apart(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_get(monkeypatch, 429, "Too Many Requests")
    with pytest.raises(ToolError) as exc_429:
        await server.chitaigorod_search("Дюна")
    assert error_payload(exc_429.value)["error"] == "rate_limited"

    stub_get(monkeypatch, 200, "<html><title>DDoS-Guard</title>Checking your browser</html>")
    with pytest.raises(ToolError) as exc_waf:
        await server.chitaigorod_search("Дюна")
    assert error_payload(exc_waf.value)["error"] == "transport_down"

    stub_get(monkeypatch, 200, "not-json-at-all")
    with pytest.raises(ToolError) as exc_drift:
        await server.chitaigorod_search("Дюна")
    assert error_payload(exc_drift.value)["error"] == "parser_drift"


# --------------------------------------------------------- R-CACHE-VALIDATED --


@pytest.mark.req("R-CACHE-VALIDATED")
async def test_priceless_search_is_never_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    broken = copy.deepcopy(load_json("search_master_live.json"))
    for entry in broken["included"]:
        if entry.get("type") == "product":
            entry["attributes"]["price"] = 0
            entry["attributes"]["oldPrice"] = 0

    calls = 0

    async def fake_get(client: Any, url: str, **kwargs: Any) -> tuple[int, str]:
        nonlocal calls
        calls += 1
        if calls == 1:
            return 200, json.dumps(broken, ensure_ascii=False)
        return 200, load_text("search_master_live.json")

    monkeypatch.setattr(server, "get_text_with_retries", fake_get)

    bad = await server.chitaigorod_search("Мастер и Маргарита", limit=5)
    assert bad.meta.healthy is False
    assert any("no_prices_on_page" in w for w in bad.meta.warnings)

    good = await server.chitaigorod_search("Мастер и Маргарита", limit=5)
    assert good.meta.healthy is True
    assert good.meta.cached is False
    assert calls == 2


# --------------------------------------------------- R-SELFCHECK-GATES-PRICE --


@pytest.mark.req("R-SELFCHECK-GATES-PRICE")
async def test_selfcheck_healthy_priceless_drift_and_inconclusive(monkeypatch: pytest.MonkeyPatch) -> None:
    async def healthy_get(client: Any, url: str, **kwargs: Any) -> tuple[int, str]:
        if "/search/product" in url:
            return 200, load_text("search_master_live.json")
        return 200, load_text("card_master_live.json")

    monkeypatch.setattr(server, "get_text_with_retries", healthy_get)
    ok = await server.chitaigorod_selfcheck()
    assert ok.status == "success"
    assert ok.checks["search"].state == "healthy"
    assert ok.checks["card"].state == "healthy"

    # Strip all prices from search -> must report drift_detected with no_prices
    stripped = copy.deepcopy(load_json("search_master_live.json"))
    for entry in stripped["included"]:
        if entry.get("type") == "product":
            entry["attributes"]["price"] = 0
            entry["attributes"]["oldPrice"] = 0

    async def stripped_get(client: Any, url: str, **kwargs: Any) -> tuple[int, str]:
        if "/search/product" in url:
            return 200, json.dumps(stripped, ensure_ascii=False)
        return 200, load_text("card_master_live.json")

    monkeypatch.setattr(server, "get_text_with_retries", stripped_get)
    drift = await server.chitaigorod_selfcheck()
    assert drift.status == "drift_detected"
    assert drift.checks["search"].state == "drift"
    assert drift.checks["search"].model_dump().get("reason") == "no_prices"

    # Transport block -> inconclusive (never false drift)
    stub_get(monkeypatch, 429, "rate limited")
    inc = await server.chitaigorod_selfcheck()
    assert inc.status == "inconclusive"
    assert inc.checks["search"].state == "inconclusive"


@pytest.mark.req("R-CACHE-VALIDATED")
async def test_priceless_card_is_never_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    broken = copy.deepcopy(load_json("card_master_live.json"))
    broken["data"]["price"] = 0
    broken["data"]["oldPrice"] = 0
    calls = 0

    async def fake_get(client: Any, url: str, **kwargs: Any) -> tuple[int, str]:
        nonlocal calls
        calls += 1
        if calls == 1:
            return 200, json.dumps(broken, ensure_ascii=False)
        return 200, load_text("card_master_live.json")

    monkeypatch.setattr(server, "get_text_with_retries", fake_get)
    bad = await server.chitaigorod_card("2926100")
    assert bad.meta.healthy is False

    good = await server.chitaigorod_card("2926100")
    assert good.meta.healthy is True
    assert good.meta.cached is False
    assert calls == 2


@pytest.mark.req("R-CHITAIGOROD-CONNECTOR.tier1-books")
async def test_bootstrap_guest_token_reads_cookie_and_classifies_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    host_cooldowns().clear("www.chitai-gorod.ru")

    async def ok_head(self: Any, url: str, **kwargs: Any) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"set-cookie": "access-token=Bearer%20abc.def.ghi; Path=/"},
            request=httpx.Request("HEAD", url),
        )

    monkeypatch.setattr(httpx.AsyncClient, "head", ok_head)
    tok = await server._bootstrap_guest_token()
    assert tok == "Bearer abc.def.ghi"

    async def timeout_head(self: Any, url: str, **kwargs: Any) -> httpx.Response:
        raise httpx.ReadTimeout("head timed out")

    monkeypatch.setattr(httpx.AsyncClient, "head", timeout_head)
    with pytest.raises(ToolError) as exc_to:
        await server._bootstrap_guest_token()
    assert error_payload(exc_to.value)["error"] == "timeout"

    async def missing_cookie_head(self: Any, url: str, **kwargs: Any) -> httpx.Response:
        return httpx.Response(200, request=httpx.Request("HEAD", url))

    monkeypatch.setattr(httpx.AsyncClient, "head", missing_cookie_head)
    with pytest.raises(ToolError) as exc_mc:
        await server._bootstrap_guest_token()
    assert error_payload(exc_mc.value)["error"] == "transport_down"


@pytest.mark.req("R-CHITAIGOROD-CONNECTOR.tier1-books")
async def test_mcp_client_end_to_end_call(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_get(monkeypatch, 200, load_text("search_master_live.json"))
    async with Client(server.mcp) as client:
        res = await client.call_tool("chitaigorod_search", {"query": "Мастер и Маргарита", "limit": 5})
    assert res.structured_content is not None
    assert res.structured_content["returned"] == 5
    assert res.structured_content["items"][0]["price_rub"] == 319.0


@pytest.mark.req("R-CACHE-AND-FAULT-ISOLATION.cooldown-propagation")
async def test_bootstrap_guest_token_honors_retry_after_on_429(monkeypatch: pytest.MonkeyPatch) -> None:
    host_cooldowns().clear("www.chitai-gorod.ru")

    async def head_429(self: Any, url: str, **kwargs: Any) -> httpx.Response:
        return httpx.Response(429, headers={"retry-after": "17"}, request=httpx.Request("HEAD", url))

    monkeypatch.setattr(httpx.AsyncClient, "head", head_429)
    with pytest.raises(ToolError) as exc:
        await server._bootstrap_guest_token()
    payload = error_payload(exc.value)
    assert payload["error"] == "rate_limited"
    assert payload["retry_after_s"] == 17.0
    cd = host_cooldowns().active("www.chitai-gorod.ru")
    assert cd is not None
    assert 10.0 <= cd.remaining_s <= 17.5
    host_cooldowns().clear("www.chitai-gorod.ru")


@pytest.mark.req("R-CHITAIGOROD-CONNECTOR.tier1-books")
def test_card_city_scope_documented_honestly() -> None:
    from chitaigorod_connector.settings import ChitaigorodSettings

    city_desc = (ChitaigorodSettings.model_fields["city_id"].description or "").lower()
    assert "search" in city_desc
    assert "card" in city_desc or "moscow" in city_desc

    shop_desc = (server.ChitaigorodCardResponse.model_fields["offline_shop_count"].description or "").lower()
    assert "moscow" in shop_desc
    assert "configured city" not in shop_desc
