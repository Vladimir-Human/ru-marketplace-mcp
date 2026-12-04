"""Offline tests for Price.ru MCP server tools, transport errors, validated cache and selfcheck."""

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
from priceru_connector import server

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
    assert names == {"priceru_search", "priceru_card"}
    assert "priceru_selfcheck" not in names  # CLI-only canary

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
        assert f"Full field list and error codes: `guide://priceru/{tool.name}`." in desc
        for pname, prop in tool.input_schema.get("properties", {}).items():
            assert isinstance(prop.get("description"), str) and prop["description"].strip(), pname


# ---------------------------------------------------------------------------
# Foreign URL & invalid input rejection BEFORE transport (R-NAV-HOSTS.invariant)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_input",
    [
        "https://example.com/kofevarki/delonghi/",
        "https://price.ru@example.com/kofevarki/delonghi/",
        "http://127.0.0.1:9222/json/version",
        "file:///c:/windows/win.ini",
        "ftp://price.ru/kofevarki/delonghi/",
        "//price.ru/kofevarki/delonghi/",
        "https://price.ru/search/?query=test",
        "offer:abc",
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
        await server.priceru_card(item_id_or_url=bad_input)
    assert json.loads(str(caught.value))["error"] == "bad_request"
    assert called is False


async def test_search_rejects_invalid_sort_and_region(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail_transport(*args: Any, **kwargs: Any) -> tuple[int, str]:
        raise AssertionError("transport must not be reached")

    monkeypatch.setattr(server, "_request_raw", fail_transport)
    with pytest.raises(ToolError) as exc1:
        await server.priceru_search(query="ноутбук", sort="invalid_sort")
    assert json.loads(str(exc1.value))["error"] == "bad_request"

    with pytest.raises(ToolError) as exc2:
        await server.priceru_search(query="ноутбук", region_id=0)
    assert json.loads(str(exc2.value))["error"] == "bad_request"


# ---------------------------------------------------------------------------
# Search & Card happy paths through real parser + FastMCP validation
# ---------------------------------------------------------------------------


async def test_search_tool_on_captured_dyson_fixture(monkeypatch: pytest.MonkeyPatch) -> None:
    fx = _load("search_dyson_live.json")

    async def fake_raw(method: str, url: str, **kwargs: Any) -> tuple[int, str]:
        assert method == "POST"
        assert url.endswith("/v4/search")
        return 200, json.dumps(fx)

    monkeypatch.setattr(server, "_request_raw", fake_raw)
    res = await server.priceru_search(query="пылесос dyson v15", limit=10)
    assert res.status == "success"
    assert res.total == 9
    assert res.count == 3
    assert res.meta.healthy is True
    assert res.items[0].item_type == "model"
    assert res.items[0].price_rub is None
    assert res.items[0].min_price_rub == 49990.0
    assert res.items[2].item_type == "offer"
    assert res.items[2].price_rub == 99990.0
    assert res.items[2].shop_name == "Регард"


async def test_search_limit_trims_items_and_matches_count(monkeypatch: pytest.MonkeyPatch) -> None:
    fx = _load("search_dyson_live.json")

    async def fake_raw(*args: Any, **kwargs: Any) -> tuple[int, str]:
        return 200, json.dumps(fx)

    monkeypatch.setattr(server, "_request_raw", fake_raw)
    res = await server.priceru_search(query="dyson", limit=2)
    assert res.total == 9
    assert res.count == len(res.items) == 2
    assert res.meta.healthy is True


async def test_search_tool_empty_is_healthy_with_info_note(monkeypatch: pytest.MonkeyPatch) -> None:
    fx = _load("search_empty_live.json")

    async def fake_raw(*args: Any, **kwargs: Any) -> tuple[int, str]:
        return 200, json.dumps(fx)

    monkeypatch.setattr(server, "_request_raw", fake_raw)
    res = await server.priceru_search(query="zzzznonexistent987654xyz")
    assert res.items == []
    assert res.total == 0
    assert res.meta.healthy is True
    assert any(w.startswith("info:") for w in res.meta.warnings)


async def test_card_tool_resolves_url_via_page_lookup_and_fetches_offers_and_reviews(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lookup_fx = _load("page_lookup_live.json")
    model_fx = _load("model_card_live.json")
    offers_fx = _load("model_offers_live.json")
    reviews_fx = _load("model_reviews_live.json")
    calls: list[tuple[str, str]] = []

    async def fake_raw(method: str, url: str, **kwargs: Any) -> tuple[int, str]:
        calls.append((method, url))
        if url.endswith("/site/page_lookup"):
            return 200, json.dumps(lookup_fx)
        if url.endswith("/models/131846"):
            return 200, json.dumps(model_fx)
        if url.endswith("/models/131846/offers"):
            return 200, json.dumps(offers_fx)
        if url.endswith("/models/131846/reviews"):
            return 200, json.dumps(reviews_fx)
        raise AssertionError(f"unexpected URL {url}")

    monkeypatch.setattr(server, "_request_raw", fake_raw)
    card = await server.priceru_card(
        item_id_or_url="https://price.ru/kofevarki-i-kofemashiny/delonghi-ecam-22.110/",
        include_reviews=True,
    )
    assert card.item_id == "131846"
    assert card.price_rub == 33157.0
    assert card.min_price_shop == "OnlyBt"
    assert len(card.offers) == 3
    assert len(card.reviews) == 3
    assert card.meta.healthy is True
    assert len(calls) == 4


async def test_card_tool_fetches_standalone_offer(monkeypatch: pytest.MonkeyPatch) -> None:
    search_fx = _load("search_dyson_live.json")
    offer_fx = search_fx["items"][2]

    async def fake_raw(method: str, url: str, **kwargs: Any) -> tuple[int, str]:
        assert url.endswith("/offers/2028144774")
        return 200, json.dumps(offer_fx)

    monkeypatch.setattr(server, "_request_raw", fake_raw)
    card = await server.priceru_card(item_id_or_url="offer:2028144774")
    assert card.item_type == "offer"
    assert card.price_rub == 99990.0
    assert card.min_price_shop == "Регард"


# ---------------------------------------------------------------------------
# Error classification & Validated cache (R-ERRORS, R-CACHE-VALIDATED)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "body", "expected_code"),
    [
        (429, "Too Many Requests", "rate_limited"),
        (404, '{"detail":"not found"}', "not_found"),
        (403, "Forbidden", "transport_down"),
        (418, "<html>DDoS-Guard</html>", "transport_down"),
        (502, "Bad Gateway", "transport_down"),
        (200, "<html><title>DDoS-Guard</title></html>", "transport_down"),
        (200, "not-json-at-all", "parser_drift"),
        (200, '{"unexpected": true}', "parser_drift"),
    ],
)
async def test_error_classification(
    status: int, body: str, expected_code: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_raw(*args: Any, **kwargs: Any) -> tuple[int, str]:
        return status, body

    monkeypatch.setattr(server, "_request_raw", fake_raw)
    with pytest.raises(ToolError) as caught:
        await server.priceru_search(query="ноутбук")
    assert json.loads(str(caught.value))["error"] == expected_code


async def test_rejected_response_never_poisons_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    good = _load("search_dyson_live.json")
    calls = 0

    async def fake_raw(*args: Any, **kwargs: Any) -> tuple[int, str]:
        nonlocal calls
        calls += 1
        if calls == 1:
            return 200, '{"broken": true}'
        return 200, json.dumps(good)

    monkeypatch.setattr(server, "_request_raw", fake_raw)
    with pytest.raises(ToolError) as caught:
        await server.priceru_search(query="dyson")
    assert json.loads(str(caught.value))["error"] == "parser_drift"
    assert len(server._cache) == 0

    second = await server.priceru_search(query="dyson")
    assert second.count == 3
    assert calls == 2
    assert len(server._cache) == 1

    third = await server.priceru_search(query="dyson")
    assert third.count == 3
    assert calls == 2  # Positive control: validated result came from cache


async def test_unhealthy_search_and_card_never_poison_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    good_search = _load("search_dyson_live.json")
    priceless_search = copy.deepcopy(good_search)
    for it in priceless_search["items"]:
        if isinstance(it.get("price_info"), dict):
            it["price_info"] = {"min": 0, "max": 0, "avg": 0, "last_price": None}
        if "price" in it:
            it["price"] = 0

    search_calls = 0

    async def fake_search(*args: Any, **kwargs: Any) -> tuple[int, str]:
        nonlocal search_calls
        search_calls += 1
        return 200, json.dumps(priceless_search if search_calls == 1 else good_search)

    monkeypatch.setattr(server, "_request_raw", fake_search)
    first = await server.priceru_search(query="dyson-unpriced")
    assert first.meta.healthy is False
    assert any(w.startswith("no_prices:") for w in first.meta.warnings)
    assert len(server._cache) == 0

    recovered = await server.priceru_search(query="dyson-unpriced")
    assert recovered.meta.healthy is True
    assert search_calls == 2
    assert len(server._cache) == 1

    # Card without concrete offers is unhealthy -> never cached; next call with offers recovers
    model_fx = _load("model_card_live.json")
    offers_fx = _load("model_offers_live.json")
    empty_offers = {"page": 1, "per_page": 20, "total": 0, "list": [], "offer_count": 0}
    card_offer_calls = 0

    async def fake_card(method: str, url: str, **kwargs: Any) -> tuple[int, str]:
        nonlocal card_offer_calls
        if url.endswith("/models/131846"):
            return 200, json.dumps(model_fx)
        card_offer_calls += 1
        return 200, json.dumps(empty_offers if card_offer_calls == 1 else offers_fx)

    monkeypatch.setattr(server, "_cache", TTLCache(ttl_s=120.0, max_entries=64))
    monkeypatch.setattr(server, "_request_raw", fake_card)
    c1 = await server.priceru_card(item_id_or_url="131846")
    assert c1.price_rub is None
    assert c1.meta.healthy is False
    assert len(server._cache) == 0

    c2 = await server.priceru_card(item_id_or_url="131846")
    assert c2.price_rub == 33157.0
    assert c2.meta.healthy is True
    assert card_offer_calls == 2
    assert len(server._cache) == 1


async def test_unpriced_standalone_offer_is_unhealthy_and_never_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    good_offer = _load("search_dyson_live.json")["items"][2]
    unpriced_offer = copy.deepcopy(good_offer)
    unpriced_offer["price"] = 0
    calls = 0

    async def fake_raw(method: str, url: str, **kwargs: Any) -> tuple[int, str]:
        nonlocal calls
        calls += 1
        assert url.endswith("/offers/2028144774")
        return 200, json.dumps(unpriced_offer if calls == 1 else good_offer)

    monkeypatch.setattr(server, "_request_raw", fake_raw)
    c1 = await server.priceru_card(item_id_or_url="offer:2028144774")
    assert c1.price_rub is None
    assert c1.in_stock is True
    assert c1.meta.healthy is False
    assert any(w.startswith("no_price:") for w in c1.meta.warnings)
    assert len(server._cache) == 0

    c2 = await server.priceru_card(item_id_or_url="offer:2028144774")
    assert c2.price_rub == 99990.0
    assert c2.meta.healthy is True
    assert calls == 2
    assert len(server._cache) == 1

    # Explicitly out-of-stock unpriced standalone offer is valid (not parser drift)
    oos_offer = copy.deepcopy(unpriced_offer)
    oos_offer["id"] = 2028144775
    oos_offer["availability"] = "нет в наличии"

    async def fake_oos(*args: Any, **kwargs: Any) -> tuple[int, str]:
        return 200, json.dumps(oos_offer)

    monkeypatch.setattr(server, "_request_raw", fake_oos)
    c_oos = await server.priceru_card(item_id_or_url="offer:2028144775")
    assert c_oos.price_rub is None
    assert c_oos.in_stock is False
    assert c_oos.meta.healthy is True


async def test_search_pagination_past_total_is_honest_empty_while_page1_is_drift(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    empty_with_total = {"categories": None, "items": [], "page": 5, "per_page": 10, "total": 9}

    async def fake_raw(*args: Any, **kwargs: Any) -> tuple[int, str]:
        return 200, json.dumps(empty_with_total)

    monkeypatch.setattr(server, "_request_raw", fake_raw)
    res_p5 = await server.priceru_search(query="dyson", page=5)
    assert res_p5.items == []
    assert res_p5.meta.healthy is True
    assert any(w.startswith("info:") for w in res_p5.meta.warnings)

    with pytest.raises(ToolError) as caught:
        await server.priceru_search(query="dyson", page=1)
    assert json.loads(str(caught.value))["error"] == "parser_drift"


# ---------------------------------------------------------------------------
# Tri-state selfcheck & price gate (R-SELFCHECK-GATES-PRICE)
# ---------------------------------------------------------------------------


async def test_selfcheck_healthy_on_captured_fixtures(monkeypatch: pytest.MonkeyPatch) -> None:
    search_fx = _load("search_dyson_live.json")
    model_fx = _load("model_card_live.json")
    offers_fx = _load("model_offers_live.json")

    async def fake_raw(method: str, url: str, **kwargs: Any) -> tuple[int, str]:
        if url.endswith("/v4/search"):
            return 200, json.dumps(search_fx)
        if "/offers" in url:
            return 200, json.dumps(offers_fx)
        return 200, json.dumps(model_fx)

    monkeypatch.setattr(server, "_request_raw", fake_raw)
    res = await server.priceru_selfcheck()
    assert res.status == "success"
    assert res.checks["search"].state == "healthy"
    assert res.checks["card"].state == "healthy"


async def test_selfcheck_priceless_listing_is_drift_no_prices(monkeypatch: pytest.MonkeyPatch) -> None:
    stripped = copy.deepcopy(_load("search_dyson_live.json"))
    for it in stripped["items"]:
        if isinstance(it.get("price_info"), dict):
            it["price_info"] = {"min": 0, "max": 0, "avg": 0, "last_price": None}
        if "price" in it:
            it["price"] = 0

    async def fake_raw(*args: Any, **kwargs: Any) -> tuple[int, str]:
        return 200, json.dumps(stripped)

    monkeypatch.setattr(server, "_request_raw", fake_raw)
    res = await server.priceru_selfcheck()
    assert res.status == "drift_detected"
    assert res.checks["search"].state == "drift"
    assert res.checks["search"].reason == "no_prices"


async def test_selfcheck_blocked_is_inconclusive_not_drift(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_raw(*args: Any, **kwargs: Any) -> tuple[int, str]:
        return 403, "Forbidden"

    monkeypatch.setattr(server, "_request_raw", fake_raw)
    res = await server.priceru_selfcheck()
    assert res.status == "inconclusive"
    assert res.checks["search"].state == "inconclusive"
    assert res.checks["search"].reason == "blocked"


@pytest.mark.parametrize(
    ("offers_body", "expected_reason"),
    [
        ({"broken": True}, "offers_shape_drift"),
        (
            {
                "page": 1,
                "per_page": 5,
                "total": 1,
                "list": [
                    {
                        "id": 999,
                        "title": "Кофеварка Delonghi ECAM 22.110",
                        "price": 0,
                        "availability": "в наличии",
                        "shop_info": {"name": "OnlyBt"},
                    }
                ],
            },
            "no_prices",
        ),
        ({"page": 1, "per_page": 5, "total": 0, "list": []}, "no_prices"),
    ],
)
async def test_selfcheck_offers_drift_is_not_masked_by_model_min_price(
    offers_body: dict[str, Any],
    expected_reason: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    search_fx = _load("search_dyson_live.json")
    model_fx = _load("model_card_live.json")

    async def fake_raw(method: str, url: str, **kwargs: Any) -> tuple[int, str]:
        if url.endswith("/v4/search"):
            return 200, json.dumps(search_fx)
        if "/offers" in url:
            return 200, json.dumps(offers_body)
        return 200, json.dumps(model_fx)

    monkeypatch.setattr(server, "_request_raw", fake_raw)
    res = await server.priceru_selfcheck()
    assert res.status == "drift_detected"
    assert res.checks["search"].state == "healthy"
    assert res.checks["card"].state == "drift"
    assert res.checks["card"].reason == expected_reason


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
        await server.priceru_search(query="ноутбук")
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
    status, _body = await server._request_raw("POST", f"{server.API_BASE}/search", json_body={}, label="priceru_search")
    assert status == 429
    assert hits == 1

    with pytest.raises(ToolError) as exc:
        await server._request_raw("POST", f"{server.API_BASE}/search", json_body={}, label="priceru_search")
    assert json.loads(str(exc.value))["error"] == "rate_limited"
    assert hits == 1, "active HostCooldowns window must fast-fail without hitting upstream"


@pytest.mark.req("R-SELFCHECK-GATES-PRICE")
async def test_selfcheck_gates_search_drift_warnings(monkeypatch: pytest.MonkeyPatch) -> None:
    bad_search = copy.deepcopy(_load("search_dyson_live.json"))
    bad_search["items"].append("not-a-dict-entry")

    async def fake_raw(method: str, url: str, **kwargs: Any) -> tuple[int, str]:
        if url.endswith("/v4/search"):
            return 200, json.dumps(bad_search)
        if "/offers" in url:
            return 200, json.dumps(_load("model_offers_live.json"))
        return 200, json.dumps(_load("model_card_live.json"))

    monkeypatch.setattr(server, "_request_raw", fake_raw)
    res = await server.priceru_selfcheck()
    assert res.status == "drift_detected"
    assert res.checks["search"].state == "drift"


@pytest.mark.req("R-NO-FABRICATION")
def test_model_card_never_picks_unavailable_offer_as_cheapest_price() -> None:
    model = copy.deepcopy(_load("model_card_live.json"))
    offers = copy.deepcopy(_load("model_offers_live.json"))
    for entry in offers.get("list") or []:
        if isinstance(entry, dict):
            entry["availability"] = "нет в наличии"
            entry["in_stock"] = False
    card, _warnings = server.parser.parse_model_card(model, offers)
    assert card.in_stock is False
    assert card.price_rub is None
    assert card.min_price_shop is None
