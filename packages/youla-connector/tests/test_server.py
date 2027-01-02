"""Offline tests for Youla.ru MCP server tools, transport errors, validated cache and selfcheck.

START_MODULE_CONTRACT
PURPOSE: Verify read-only Youla public tools and selfcheck with local transport replies.
SCOPE: Input validation, listing identity, cache recovery, errors and price health.
DEPENDS: pytest; FastMCP; httpx; mcp_core.cache,offer_context,pacing; youla_connector.server.
LINKS: M-YOULA; R-YOULA-CONNECTOR; R-CACHE-VALIDATED.recovery; R-SELFCHECK-GATES-PRICE.
END_MODULE_CONTRACT
START_MODULE_MAP
_reset_state: Isolate the cache, limiter and host cooldowns.
test_card_rejects_foreign_listing_before_cache: Verify identity, recovery and reuse through youla_card.
test_selfcheck_*: Check diagnostics separately from the public cache.
END_MODULE_MAP
"""

from __future__ import annotations

import copy
import json
import pathlib
from typing import Any

import httpx
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from mcp_core.cache import TTLCache
from mcp_core.pacing import host_cooldowns
from mcp_core.transport.http_tier import RateLimiter
from youla_connector import server

FIXTURES = pathlib.Path(__file__).resolve().parent / "fixtures"


def _load(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


@pytest.fixture(autouse=True)
def _reset_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "_cache", TTLCache(ttl_s=120.0, max_entries=64))
    monkeypatch.setattr(server, "_limiter", RateLimiter(min_gap_s=0.0))
    host_cooldowns().reset()


# ---------------------------------------------------------------------------
# MCP surface, annotations, docstrings & guide pointer conformance
# ---------------------------------------------------------------------------


async def test_mcp_tool_surface_annotations_and_guides() -> None:
    async with Client(server.mcp) as client:
        tools = await client.list_tools()
    names = {t.name for t in tools}
    assert names == {"youla_search", "youla_card"}
    assert "youla_selfcheck" not in names  # CLI-only canary

    for tool in tools:
        assert isinstance(tool.title, str) and tool.title.strip()
        assert tool.annotations is not None
        assert tool.annotations.title is None
        assert tool.annotations.readOnlyHint is True
        assert tool.annotations.destructiveHint is False
        assert tool.annotations.idempotentHint is True
        assert tool.annotations.openWorldHint is True
        desc = tool.description or ""
        assert len(desc) <= 1_600
        assert "## Return Format" not in desc
        assert "## Error Format" not in desc
        assert f"Full field list and error codes: `guide://youla/{tool.name}`." in desc
        for pname, prop in tool.input_schema.get("properties", {}).items():
            assert isinstance(prop.get("description"), str) and prop["description"].strip(), pname


# ---------------------------------------------------------------------------
# Foreign URL & invalid input rejection BEFORE transport (R-NAV-HOSTS.invariant)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_input",
    [
        "https://example.com/moskva/item-69ee08d398da3b020102cd9d",
        "https://youla.ru@example.com/p69ee08d398da3b020102cd9d",
        "http://127.0.0.1:9222/p69ee08d398da3b020102cd9d",
        "file:///p69ee08d398da3b020102cd9d",
        "ftp://youla.ru/p69ee08d398da3b020102cd9d",
        "//youla.ru/p69ee08d398da3b020102cd9d",
        "https://youla.ru/user/69ee08d398da3b020102cd9d",
        "not-a-hex-id",
    ],
)
async def test_card_rejects_foreign_and_malformed_before_transport(
    bad_input: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    called = False

    async def fail_transport(*args: Any, **kwargs: Any) -> tuple[int, str]:
        nonlocal called
        called = True
        raise AssertionError("transport must not be reached")

    monkeypatch.setattr(server, "_request_raw", fail_transport)
    with pytest.raises(ToolError) as caught:
        await server.youla_card(item_id_or_url=bad_input)
    assert json.loads(str(caught.value))["error"] == "bad_request"
    assert called is False


async def test_search_rejects_invalid_city_and_sort(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail_transport(*args: Any, **kwargs: Any) -> tuple[int, str]:
        raise AssertionError("transport must not be reached")

    monkeypatch.setattr(server, "_request_raw", fail_transport)
    with pytest.raises(ToolError) as exc1:
        await server.youla_search(query="ноутбук", city_id="not-24-hex")
    assert json.loads(str(exc1.value))["error"] == "bad_request"

    with pytest.raises(ToolError) as exc2:
        await server.youla_search(query="ноутбук", sort="bogus")
    assert json.loads(str(exc2.value))["error"] == "bad_request"


# ---------------------------------------------------------------------------
# Search & Card happy paths through real parser + FastMCP validation
# ---------------------------------------------------------------------------


async def test_search_tool_on_captured_laptop_fixture(monkeypatch: pytest.MonkeyPatch) -> None:
    fx = _load("search_laptop_live.json")

    async def fake_raw(method: str, url: str, **kwargs: Any) -> tuple[int, str]:
        assert method == "POST"
        assert url == server.GRAPHQL_URL
        return 200, json.dumps(fx)

    monkeypatch.setattr(server, "_request_raw", fake_raw)
    res = await server.youla_search(query="ноутбук")
    assert res.status == "success"
    assert res.count == 3
    assert res.has_next_page is True
    assert res.next_cursor is not None
    assert res.items[0].price_rub == 87000.0
    assert res.meta.healthy is True


async def test_search_tool_empty_result_item_is_healthy(monkeypatch: pytest.MonkeyPatch) -> None:
    fx = _load("search_empty_live.json")

    async def fake_raw(*args: Any, **kwargs: Any) -> tuple[int, str]:
        return 200, json.dumps(fx)

    monkeypatch.setattr(server, "_request_raw", fake_raw)
    res = await server.youla_search(query="кофемашина delonghi")
    assert res.items == []
    assert res.has_next_page is False
    assert res.meta.healthy is True
    assert any(w.startswith("info:") for w in res.meta.warnings)


async def test_search_tool_empty_without_marker_raises_parser_drift(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_raw(*args: Any, **kwargs: Any) -> tuple[int, str]:
        return 200, json.dumps({"data": {"feed": {"items": [], "pageInfo": {"cursor": "", "hasNextPage": False}}}})

    monkeypatch.setattr(server, "_request_raw", fake_raw)
    with pytest.raises(ToolError) as caught:
        await server.youla_search(query="ноутбук")
    assert json.loads(str(caught.value))["error"] == "parser_drift"


async def test_card_tool_on_captured_dyson_fixture(monkeypatch: pytest.MonkeyPatch) -> None:
    fx = _load("card_dyson_live.json")

    async def fake_raw(method: str, url: str, **kwargs: Any) -> tuple[int, str]:
        assert method == "GET"
        assert url.endswith("/69ee08d398da3b020102cd9d")
        return 200, json.dumps(fx)

    monkeypatch.setattr(server, "_request_raw", fake_raw)
    card = await server.youla_card(item_id_or_url="https://youla.ru/p69ee08d398da3b020102cd9d")
    assert card.item_id == "69ee08d398da3b020102cd9d"
    assert card.price_rub == 45000.0
    assert card.condition == "Б/у"
    assert card.availability == "active"
    assert card.seller is not None and card.seller.shop_name is None
    assert card.meta.healthy is True


# ---------------------------------------------------------------------------
# Error classification & Validated cache (R-ERRORS, R-CACHE-VALIDATED)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "body", "expected_code"),
    [
        (429, "Too Many Requests", "rate_limited"),
        (404, '{"status":404,"detail":"No product found"}', "not_found"),
        (403, "Forbidden", "transport_down"),
        (502, "Bad Gateway", "transport_down"),
        (200, "<html><title>Access Denied</title></html>", "transport_down"),
        (200, "not-json", "parser_drift"),
        (200, '{"errors":[{"message":"bad query"}]}', "parser_drift"),
    ],
)
async def test_error_classification(
    status: int, body: str, expected_code: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_raw(*args: Any, **kwargs: Any) -> tuple[int, str]:
        return status, body

    monkeypatch.setattr(server, "_request_raw", fake_raw)
    with pytest.raises(ToolError) as caught:
        await server.youla_search(query="ноутбук")
    assert json.loads(str(caught.value))["error"] == expected_code


@pytest.mark.req("R-YOULA-CONNECTOR", "R-CACHE-VALIDATED.recovery", "R-OFFER-FRESHNESS.cache")
@pytest.mark.parametrize("refresh", [False, True], ids=["cold", "refresh"])
async def test_card_rejects_foreign_listing_before_cache(refresh: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    """A well-formed listing for another ID must neither escape nor replace a verified card."""
    from mcp_core.offer_context import observe_offers

    requested = "ab" * 12
    ref = f"https://youla.ru/p{requested}"
    matching = {"id": requested.upper(), "name": "ACME X100", "price": 4500000, "is_published": True}
    listing = matching
    calls: list[str] = []

    async def fake_raw(method: str, url: str, **kwargs: Any) -> tuple[int, str]:
        assert method == "GET"
        calls.append(url)
        return 200, json.dumps({"data": listing})

    monkeypatch.setattr(server, "_request_raw", fake_raw)
    if refresh:
        assert (await server.youla_card(ref)).price_rub == 45000.0

    listing = {"id": "cd" * 12, "name": "ACME X200", "price": 468800, "is_published": True}
    with observe_offers(refresh=refresh), pytest.raises(ToolError) as caught:
        await server.youla_card(ref)
    error = json.loads(str(caught.value))
    assert error["error"] == "parser_drift" and error["retryable"] is False
    assert error["provider"] == "youla"

    listing = matching
    recovered = await server.youla_card(ref)
    assert recovered.item_id == requested and recovered.price_rub == 45000.0
    assert recovered.meta.healthy is True
    assert (await server.youla_card(requested)).item_id == requested
    assert calls == [f"{server.CARD_API_BASE}/{requested}"] * 2
    assert server._cache.stats.expirations == 0


async def test_rejected_response_never_poisons_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    good = _load("search_laptop_live.json")
    calls = 0

    async def fake_raw(*args: Any, **kwargs: Any) -> tuple[int, str]:
        nonlocal calls
        calls += 1
        if calls == 1:
            return 200, '{"data": {}}'
        return 200, json.dumps(good)

    monkeypatch.setattr(server, "_request_raw", fake_raw)
    with pytest.raises(ToolError) as caught:
        await server.youla_search(query="ноутбук")
    assert json.loads(str(caught.value))["error"] == "parser_drift"
    assert len(server._cache) == 0

    second = await server.youla_search(query="ноутбук")
    assert second.count == 3
    assert calls == 2
    assert len(server._cache) == 1

    third = await server.youla_search(query="ноутбук")
    assert third.count == 3
    assert calls == 2  # Positive control: validated result served from cache


async def test_unhealthy_search_and_card_never_poison_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    good_search = _load("search_laptop_live.json")
    free_search = _load("search_free_live.json")
    search_calls = 0

    async def fake_search(*args: Any, **kwargs: Any) -> tuple[int, str]:
        nonlocal search_calls
        search_calls += 1
        return 200, json.dumps(free_search if search_calls == 1 else good_search)

    monkeypatch.setattr(server, "_request_raw", fake_search)
    first = await server.youla_search(query="ноутбук-free")
    assert first.meta.healthy is False
    assert any(w.startswith("no_prices:") for w in first.meta.warnings)
    assert len(server._cache) == 0

    recovered = await server.youla_search(query="ноутбук-free")
    assert recovered.meta.healthy is True
    assert search_calls == 2
    assert len(server._cache) == 1

    # Card with conflicting discount is unhealthy -> never cached; next valid card recovers
    good_card = _load("card_discounted_live.json")
    bad_card = copy.deepcopy(good_card)
    bad_card["data"]["price"] = 400000
    bad_card["data"]["discounted_price"] = 500000
    bad_card["data"]["discount"] = 10
    card_calls = 0

    async def fake_card(*args: Any, **kwargs: Any) -> tuple[int, str]:
        nonlocal card_calls
        card_calls += 1
        return 200, json.dumps(bad_card if card_calls == 1 else good_card)

    monkeypatch.setattr(server, "_cache", TTLCache(ttl_s=120.0, max_entries=64))
    monkeypatch.setattr(server, "_request_raw", fake_card)
    c1 = await server.youla_card(item_id_or_url="6a295d93d18c7942350059e4")
    assert c1.price_rub is None
    assert c1.meta.healthy is False
    assert len(server._cache) == 0

    c2 = await server.youla_card(item_id_or_url="6a295d93d18c7942350059e4")
    assert c2.price_rub == 4688.0
    assert c2.meta.healthy is True
    assert card_calls == 2
    assert len(server._cache) == 1


async def test_search_cursor_past_end_is_honest_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    exhausted = {"data": {"feed": {"items": [], "pageInfo": {"cursor": "", "hasNextPage": False}}}}

    async def fake_raw(*args: Any, **kwargs: Any) -> tuple[int, str]:
        return 200, json.dumps(exhausted)

    monkeypatch.setattr(server, "_request_raw", fake_raw)
    res = await server.youla_search(query="ноутбук", cursor='{"page":99}')
    assert res.items == []
    assert res.has_next_page is False
    assert res.meta.healthy is True
    assert any(w.startswith("info:") for w in res.meta.warnings)


# ---------------------------------------------------------------------------
# Tri-state selfcheck & price gate (R-SELFCHECK-GATES-PRICE)
# ---------------------------------------------------------------------------


async def test_selfcheck_healthy_on_captured_fixtures(monkeypatch: pytest.MonkeyPatch) -> None:
    search_fx = _load("search_laptop_live.json")
    card_fx = _load("card_dyson_live.json")

    async def fake_raw(method: str, url: str, **kwargs: Any) -> tuple[int, str]:
        if url == server.GRAPHQL_URL:
            return 200, json.dumps(search_fx)
        return 200, json.dumps(card_fx)

    monkeypatch.setattr(server, "_request_raw", fake_raw)
    res = await server.youla_selfcheck()
    assert res.status == "success"
    assert res.checks["search"].state == "healthy"
    assert res.checks["card"].state == "healthy"


async def test_selfcheck_priceless_listing_is_drift_no_prices(monkeypatch: pytest.MonkeyPatch) -> None:
    stripped = copy.deepcopy(_load("search_laptop_live.json"))
    for entry in stripped["data"]["feed"]["items"]:
        prod = entry.get("product")
        if isinstance(prod, dict) and isinstance(prod.get("price"), dict):
            prod["price"] = {
                "origPrice": {"price": 0},
                "realPrice": {"price": 0},
                "realPriceText": "Бесплатно",
                "discount": 0,
            }

    async def fake_raw(*args: Any, **kwargs: Any) -> tuple[int, str]:
        return 200, json.dumps(stripped)

    monkeypatch.setattr(server, "_request_raw", fake_raw)
    res = await server.youla_selfcheck()
    assert res.status == "drift_detected"
    assert res.checks["search"].state == "drift"
    assert res.checks["search"].reason == "no_prices"


async def test_selfcheck_blocked_is_inconclusive_not_drift(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_raw(*args: Any, **kwargs: Any) -> tuple[int, str]:
        return 429, "Too Many Requests"

    monkeypatch.setattr(server, "_request_raw", fake_raw)
    res = await server.youla_selfcheck()
    assert res.status == "inconclusive"
    assert res.checks["search"].state == "inconclusive"
    assert res.checks["search"].reason == "rate_limited"


async def test_request_raw_timeout_maps_to_timeout_error(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FailingClient:
        async def __aenter__(self) -> _FailingClient:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        def build_request(self, *args: Any, **kwargs: Any) -> Any:
            return object()

        async def send(self, *args: Any, **kwargs: Any) -> Any:
            raise httpx.ReadTimeout("timed out")

    monkeypatch.setattr(server, "build_client", lambda **kwargs: _FailingClient())
    monkeypatch.setattr(server._settings, "net_retries", 0)
    with pytest.raises(ToolError) as caught:
        await server.youla_search(query="ноутбук")
    assert json.loads(str(caught.value))["error"] == "timeout"


@pytest.mark.req("R-CACHE-AND-FAULT-ISOLATION.cooldown-propagation")
async def test_request_raw_respects_host_cooldowns(monkeypatch: pytest.MonkeyPatch) -> None:
    hits = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal hits
        hits += 1
        return httpx.Response(429, text="slow down", headers={"Retry-After": "30"})

    monkeypatch.setattr(
        server,
        "build_client",
        lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(handler), headers=kwargs.get("headers")),
    )
    monkeypatch.setattr(server._settings, "net_retries", 0)
    status, _body = await server._request_raw("POST", server.GRAPHQL_URL, json_body={}, label="youla_search")
    assert status == 429
    assert hits == 1

    with pytest.raises(ToolError) as exc:
        await server._request_raw("POST", server.GRAPHQL_URL, json_body={}, label="youla_search")
    assert json.loads(str(exc.value))["error"] == "rate_limited"
    assert hits == 1, "active HostCooldowns window must fast-fail without hitting upstream"


@pytest.mark.req("R-SELFCHECK-GATES-PRICE")
async def test_selfcheck_gates_priceless_card_and_search_drift_warnings(monkeypatch: pytest.MonkeyPatch) -> None:
    search_fx = _load("search_laptop_live.json")
    priceless_card = copy.deepcopy(_load("card_dyson_live.json"))
    priceless_card["data"]["price"] = 0
    priceless_card["data"]["discounted_price"] = 0
    priceless_card["data"]["price_with_discount_seller"] = 0
    priceless_card["data"]["is_published"] = True
    priceless_card["data"]["is_sold"] = False
    priceless_card["data"]["is_archived"] = False

    async def fake_raw(method: str, url: str, **kwargs: Any) -> tuple[int, str]:
        if url == server.GRAPHQL_URL:
            return 200, json.dumps(search_fx)
        return 200, json.dumps(priceless_card)

    monkeypatch.setattr(server, "_request_raw", fake_raw)
    res = await server.youla_selfcheck()
    assert res.status == "drift_detected"
    assert res.checks["search"].state == "healthy"
    assert res.checks["card"].state == "drift"
    assert res.checks["card"].reason == "no_prices"

    # Search drift warnings (e.g. skipped invalid listing id) must also fail search selfcheck.
    bad_search = copy.deepcopy(search_fx)
    bad_search["data"]["feed"]["items"].append({"__typename": "ProductItem", "product": {"id": "not-valid-hex"}})

    async def fake_raw_warn(method: str, url: str, **kwargs: Any) -> tuple[int, str]:
        if url == server.GRAPHQL_URL:
            return 200, json.dumps(bad_search)
        return 200, json.dumps(_load("card_dyson_live.json"))

    monkeypatch.setattr(server, "_request_raw", fake_raw_warn)
    res_warn = await server.youla_selfcheck()
    assert res_warn.status == "drift_detected"
    assert res_warn.checks["search"].state == "drift"
