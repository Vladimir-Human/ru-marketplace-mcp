"""Public wb_card validation and cache recovery against the captured v4 card."""

# START_MODULE_CONTRACT
# PURPOSE: Prove request and response integrity via FastMCP, retaining parsing and cache behavior.
# SCOPE: Offline HTTP fixture only; invalid batches, wrong SKU, unpriced positive stock and healthy controls.
# DEPENDS: FastMCP Client; httpx; WB; captured card_v4_live.json.
# LINKS: M-WB; R-WB-CARD-INTEGRITY; R-WB-CARD-COOLDOWN; R-CACHE-VALIDATED.recovery; R-SCHEMA-LIMITS.
# END_MODULE_CONTRACT

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastmcp import Client
from mcp.types import TextContent
from mcp_core import pacing
from mcp_core.cache import TTLCache
from wb_connector import server


@pytest.fixture
def card_api(monkeypatch):
    fixture = Path(__file__).parent / "fixtures" / "card_v4_live.json"
    products = json.loads(fixture.read_text(encoding="utf-8"))["products"]
    captured_id = products[0]["id"]
    hits = []

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        if request.url.host == "search.wb.ru":
            assert request.url.path.endswith("/v9/search")
            return httpx.Response(200, json={"products": [], "total": 0})
        if request.url.host == "search-goods.wildberries.ru":
            assert request.url.path == "/search"
            return httpx.Response(200, json=[captured_id])
        assert request.url.host == "card.wb.ru" and request.url.path == "/cards/v4/detail"
        hits.append(request.url.params["nm"])
        return httpx.Response(200, json={"products": products})

    async def fake_impersonated_read(url):
        response = respond(httpx.Request("GET", url))
        return response.status_code, response.text, None

    monkeypatch.setenv("WB_API_MODE", "web")
    monkeypatch.setattr(server, "_settings", server._settings.model_copy(update={"transport": "api"}))
    monkeypatch.setattr(server, "_min_gap", 0)
    monkeypatch.setattr(server, "_pacer", pacing.Pacer(0))
    monkeypatch.setattr(server, "_cache", TTLCache(ttl_s=300, max_entries=16))
    monkeypatch.setattr(server, "_wb_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(respond)))
    monkeypatch.setattr(server, "_impersonated_get_text", fake_impersonated_read)
    return products, hits


async def _call(client, nm_ids, *, error=None):
    answer = await client.call_tool_mcp("wb_card", {"nm_ids": nm_ids})
    assert isinstance(answer.content[0], TextContent)
    assert answer.is_error is (error is not None), answer.content[0].text
    payload = json.loads(answer.content[0].text)
    if error is not None:
        assert payload["error"] == error
    return payload


def _ids(payload):
    assert payload["count"] == len(payload["items"])
    return [item["nm_id"] for item in payload["items"]]


def _assert_drift(payload, warning):
    assert payload["meta"]["healthy"] is False
    assert any(w.startswith(f"{warning}:") for w in payload["meta"]["warnings"])


@pytest.mark.req("R-WB-CARD-INTEGRITY.input", "R-SCHEMA-LIMITS")
@pytest.mark.parametrize("nm_ids", [[True], [False], [1280469586, True], [False, 1280469586]])
async def test_wb_card_rejects_json_boolean_ids_before_io(card_api, nm_ids):
    _, hits = card_api
    async with Client(server.mcp) as client:
        await _call(client, nm_ids, error="bad_request")
    assert hits == []


@pytest.mark.req("R-WB-CARD-INTEGRITY.input")
@pytest.mark.parametrize("to_wire", [int, str, float])
async def test_wb_card_keeps_preexisting_integral_input_coercion(card_api, to_wire):
    products, hits = card_api
    nm_id = products[0]["id"]
    async with Client(server.mcp) as client:
        schema = next(tool.inputSchema for tool in await client.list_tools() if tool.name == "wb_card")
        assert schema["properties"]["nm_ids"]["items"] == {"exclusiveMinimum": 0, "type": "integer"}
        payload = await _call(client, [to_wire(nm_id)])
    assert _ids(payload) == [nm_id]
    assert payload["meta"]["healthy"] is True
    assert hits == [str(nm_id)]


@pytest.mark.req("R-WB-CARD-INTEGRITY.price", "R-CACHE-VALIDATED.recovery")
@pytest.mark.parametrize("amount", [0, True, None], ids=["zero", "boolean", "missing"])
async def test_wb_card_positive_stock_without_price_recovers(card_api, amount):
    products, hits = card_api
    nm_id = products[0]["id"]
    price = products[0]["sizes"][0]["price"]
    original = price.pop("product")
    if amount is not None:
        price["product"] = amount

    async with Client(server.mcp) as client:
        broken = await _call(client, [nm_id])
        _assert_drift(broken, "price_missing")
        assert _ids(broken) == [nm_id]
        item = broken["items"][0]
        assert item["total_quantity"] == 26
        assert item["in_stock"] is False and item["price_rub"] is None
        price["product"] = original
        repaired = await _call(client, [nm_id])
        assert repaired["meta"]["healthy"] is True
        assert repaired["items"][0]["in_stock"] is True
        assert repaired["items"][0]["price_rub"] == 54676
        price.clear()
        assert await _call(client, [nm_id]) == repaired
    assert hits == [str(nm_id)] * 2


@pytest.mark.req("R-WB-CARD-INTEGRITY.price", "R-CACHE-VALIDATED.recovery")
async def test_wb_card_partial_price_drift_does_not_drop_good_rows_or_poison_batch(card_api):
    products, hits = card_api
    ids = list(range(products[0]["id"], products[0]["id"] + 4))
    products[:] = [{**deepcopy(products[0]), "id": nm_id} for nm_id in reversed(ids)]
    price = products[2]["sizes"][0]["price"]
    original = price.pop("product")

    async with Client(server.mcp) as client:
        broken = await _call(client, ids)
        _assert_drift(broken, "price_missing")
        assert _ids(broken) == list(reversed(ids))
        assert [item["price_rub"] for item in broken["items"]] == [54676, 54676, None, 54676]
        price["product"] = original
        repaired = await _call(client, ids)
        assert repaired["meta"]["healthy"] is True
        assert [item["price_rub"] for item in repaired["items"]] == [54676] * 4
        products.clear()
        assert await _call(client, ids) == repaired
    assert hits == [";".join(map(str, ids))] * 2


@pytest.mark.req("R-WB-CARD-INTEGRITY.price")
@pytest.mark.parametrize("control", ["sold-out", "legacy-price", "no-original"])
async def test_wb_card_preserves_healthy_price_controls(card_api, control):
    products, hits = card_api
    p = products[0]
    price = p["sizes"][0]["price"]
    if control == "sold-out":
        p["totalQuantity"] = 0
        price.clear()
    elif control == "legacy-price":
        p["salePriceU"] = price.pop("product")
        price.clear()
    else:
        price.pop("basic")

    async with Client(server.mcp) as client:
        outcome = await _call(client, [p["id"]])
        assert outcome["meta"]["healthy"] is True and not outcome["meta"]["warnings"]
        item = outcome["items"][0]
        assert item["price_original_rub"] is None
        expected_price = None if control == "sold-out" else 54676
        assert item["price_rub"] == expected_price
        assert item["in_stock"] is (control != "sold-out")
        assert await _call(client, [p["id"]]) == outcome
    assert hits == [str(p["id"])]


@pytest.mark.req("R-WB-CARD-INTEGRITY.identity", "R-CACHE-VALIDATED.recovery")
@pytest.mark.parametrize("wrong_id", [1280469586, True, None], ids=["other-sku", "boolean", "missing"])
async def test_wb_card_all_wrong_identities_rejected_then_refetched(card_api, wrong_id):
    products, hits = card_api
    nm_id = 1 if wrong_id is True else products[0]["id"] + 37
    if wrong_id is None:
        products[0].pop("id")
    else:
        products[0]["id"] = wrong_id

    async with Client(server.mcp) as client:
        answer = await _call(client, [nm_id], error="parser_drift")
        assert answer["provider"] == "wb" and "card_id_mismatch" in answer["message"]
        products[0]["id"] = nm_id
        repaired = await _call(client, [nm_id])
        assert repaired["meta"]["healthy"] is True
        assert _ids(repaired) == [nm_id]
        products[0]["id"] = wrong_id
        assert await _call(client, [nm_id]) == repaired
    assert hits == [str(nm_id)] * 2


@pytest.mark.req("R-WB-CARD-INTEGRITY.identity", "R-CACHE-VALIDATED.recovery")
async def test_wb_card_wrong_row_dropped_without_penalizing_requested_subset(card_api):
    products, hits = card_api
    start = products[0]["id"]
    wanted = [start, start + 1, start + 2]
    wrong_id = start + 3
    template = products[0]
    products[:] = [{**template, "id": nm_id} for nm_id in (str(wanted[2]), wrong_id, wanted[0])]

    async with Client(server.mcp) as client:
        partial = await _call(client, wanted)
        _assert_drift(partial, "card_id_mismatch")
        assert _ids(partial) == [wanted[2], wanted[0]]
        products.pop(1)
        repaired = await _call(client, wanted)
        assert _ids(repaired) == [wanted[2], wanted[0]]
        assert repaired["meta"]["healthy"] is True and not repaired["meta"]["warnings"]
        products.clear()
        assert await _call(client, wanted) == repaired
    assert hits == [";".join(map(str, wanted))] * 2


@pytest.mark.req("R-WB-CARD-INTEGRITY.shared-cache", "R-CACHE-VALIDATED.recovery")
@pytest.mark.parametrize("initial", ["wrong-id", "missing-price", "healthy"])
async def test_wb_legacy_search_cannot_seed_unhealthy_cards_in_the_shared_cache(card_api, initial):
    products, hits = card_api
    product = products[0]
    nm_id = product["id"]
    price = product["sizes"][0]["price"]
    if initial == "wrong-id":
        product["id"] += 1
    if initial == "missing-price":
        amount = price.pop("product")

    async with Client(server.mcp) as client:
        reply = await client.call_tool_mcp("wb_search", {"query": "Tecno"})
        assert not reply.is_error and hits == [str(nm_id)]
        if initial == "wrong-id":
            product["id"] = nm_id
        if initial == "missing-price":
            price["product"] = amount
        recovered = await _call(client, [nm_id])
        assert recovered["meta"]["healthy"] is True
        assert _ids(recovered) == [nm_id] and recovered["items"][0]["price_rub"] == 54676
        assert await _call(client, [nm_id]) == recovered
    assert hits == [str(nm_id)] * (1 if initial == "healthy" else 2)


@pytest.mark.req("R-WB-CARD-COOLDOWN")
@pytest.mark.parametrize(
    ("first_path", "header", "delay"),
    [("curl", "40", 40), ("httpx-fallback", "40", 40), ("curl", None, 30), ("curl", "Infinity", 30)],
)
async def test_wb_card_honors_retry_after_without_fetch_or_dom_fallback(monkeypatch, first_path, header, delay):
    fixture = Path(__file__).parent / "fixtures" / "card_v4_live.json"
    raw = fixture.read_bytes()
    nm_id = json.loads(raw)["products"][0]["id"]
    now = 1000.0
    repaired = False
    hits = []

    def respond(transport, request):
        assert request.method == "GET" and request.url.host == "card.wb.ru"
        hits.append(transport)
        if repaired:
            return httpx.Response(200, content=raw)
        if first_path == "httpx-fallback" and transport == "curl":
            return httpx.Response(403, content=b"<html>refusal</html>")
        assert transport == ("curl" if first_path == "curl" else "httpx")
        # A 429 remains a cooldown even if its body looks like a browser wall.
        headers = {"Retry-After": header} if header is not None else {}
        return httpx.Response(429, headers=headers, content=b"<html>wait</html>")

    def curl_get(url, **kwargs):
        assert kwargs["stream"] and not kwargs["allow_redirects"]
        response = respond("curl", httpx.Request("GET", url))
        return SimpleNamespace(
            status_code=response.status_code,
            headers=response.headers,
            iter_content=lambda: iter([response.content]),
            close=response.close,
        )

    monkeypatch.setenv("WB_API_MODE", "web")
    monkeypatch.setattr(pacing, "_SHARED_COOLDOWNS", pacing.HostCooldowns(clock=lambda: now))
    monkeypatch.setattr(
        server, "_settings", server._settings.model_copy(update={"transport": "api", "dom_fallback": True})
    )
    monkeypatch.setattr(server, "_min_gap", 0)
    monkeypatch.setattr(server, "_pacer", pacing.Pacer(0))
    monkeypatch.setattr(server, "_cache", TTLCache(ttl_s=300, max_entries=16))
    transport = httpx.MockTransport(lambda request: respond("httpx", request))
    monkeypatch.setattr(server, "_wb_client", lambda: httpx.AsyncClient(transport=transport, trust_env=False))
    monkeypatch.setattr(server.curl_requests, "get", curl_get)

    async with Client(server.mcp) as client:
        first = await _call(client, [nm_id], error="rate_limited")
        assert first["provider"] == "wb" and first["retry_after_s"] == delay
        initial_hits = ["curl", "httpx"] if first_path == "httpx-fallback" else ["curl"]
        assert hits == initial_hits
        now += 10
        for ids in ([nm_id], [nm_id + 1]):
            paused = await _call(client, ids, error="rate_limited")
            assert paused["provider"] == "wb" and paused["retry_after_s"] == delay - 10
            assert hits == initial_hits
        now += delay - 10
        repaired = True
        healthy = await _call(client, [nm_id])
        assert healthy["meta"]["healthy"] is True and healthy["items"][0]["price_rub"] == 54676
        assert await _call(client, [nm_id]) == healthy
        assert hits == [*initial_hits, "curl"]
