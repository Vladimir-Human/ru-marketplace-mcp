import asyncio
import json
import time
import tomllib
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastmcp.exceptions import ToolError
from mcp_core.cache import TTLCache
from pydantic import SecretStr
from wb_connector import server


def _tool_error_payload(excinfo) -> dict:
    """raise_tool_error serializes a ConnectorError as JSON inside ToolError."""
    return json.loads(str(excinfo.value))


def test_server_version_matches_pyproject():
    pyproject = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text())
    assert pyproject["project"]["version"] == server.SERVER_VERSION


def test_basket_for_sku_uses_expected_boundaries():
    assert server._basket_for_sku(1) == "basket-01.wbbasket.ru"
    assert server._basket_for_sku(14_300_000) == "basket-01.wbbasket.ru"
    assert server._basket_for_sku(14_400_000) == "basket-02.wbbasket.ru"
    assert server._basket_for_sku(500_000_000) == "basket-27.wbbasket.ru"


def test_recover_search_ids_accepts_live_shapes():
    assert server._recover_search_ids(
        [
            123,
            " 456 ",
            {"id": "789"},
            {"nmId": 101112},
            {"nm_id": "131415"},
        ]
    ) == [123, 456, 789, 101112, 131415]


def test_recover_search_ids_skips_invalid_and_boolean_values():
    assert (
        server._recover_search_ids(
            [
                True,
                False,
                0,
                -1,
                "0",
                "-2",
                "+0",
                "",
                "abc",
                {"id": False},
                {"id": 0},
                {"id": "-3"},
                {"nmId": "+0"},
                {"id": "42x"},
                {"other": 7},
                None,
            ]
        )
        == []
    )


def test_recover_search_ids_rejects_non_lists():
    assert server._recover_search_ids(None) == []
    assert server._recover_search_ids({"id": 1}) == []


def test_wb_card_rejects_non_positive_nm_ids_before_network(monkeypatch):
    async def forbidden_wait():
        raise AssertionError("invalid nm_ids must not reach network path")

    async def scenario():
        monkeypatch.setattr(server, "_polite_wait", forbidden_wait)
        with pytest.raises(ToolError) as excinfo:
            await server.wb_card([-1, 0, 123])
        payload = _tool_error_payload(excinfo)
        assert payload["error"] == "bad_request"
        assert "positive integers" in payload["message"]

    asyncio.run(scenario())


def test_safe_get_text_has_wall_clock_timeout(monkeypatch):
    class SlowResponse:
        status_code = 200
        encoding = "utf-8"

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def aiter_bytes(self, chunk_size):
            await asyncio.sleep(10)
            yield b"{}"

    class FakeClient:
        def stream(self, method, url):
            return SlowResponse()

    async def scenario():
        monkeypatch.setattr(server, "WB_WALL_TIMEOUT", 0.01)
        monkeypatch.setattr(server, "_NET_RETRIES", 0)
        status, text, err = await server._safe_get_text(FakeClient(), "https://example.test")
        assert status == 0
        assert text is None
        assert "timeout" in err.lower()

    asyncio.run(scenario())


def test_safe_get_text_does_not_retry_after_wall_timeout(monkeypatch):
    calls = {"stream": 0}

    class SlowResponse:
        status_code = 200
        encoding = "utf-8"

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def aiter_bytes(self, chunk_size):
            await asyncio.sleep(10)
            yield b"{}"

    class FakeClient:
        def stream(self, method, url):
            calls["stream"] += 1
            return SlowResponse()

    async def scenario():
        monkeypatch.setattr(server, "WB_WALL_TIMEOUT", 0.01)
        monkeypatch.setattr(server, "_NET_RETRIES", 2)
        status, text, err = await server._safe_get_text(FakeClient(), "https://example.test")
        assert status == 0
        assert text is None
        assert "timeout" in err.lower()
        assert calls["stream"] == 1

    asyncio.run(scenario())


def test_safe_get_text_global_deadline_bounds_transport_retries(monkeypatch):
    calls = {"stream": 0, "sleep": []}

    class FakeClient:
        def stream(self, method, url):
            calls["stream"] += 1
            raise server.httpx.ConnectError("boom")

    async def fake_sleep(delay):
        calls["sleep"].append(delay)

    async def scenario():
        monkeypatch.setattr(server, "WB_WALL_TIMEOUT", 0.01)
        monkeypatch.setattr(server, "_NET_RETRIES", 2)
        monkeypatch.setattr(server, "_NET_BACKOFF_S", 0.8)
        monkeypatch.setattr(server.asyncio, "sleep", fake_sleep)
        status, text, err = await server._safe_get_text(FakeClient(), "https://example.test")
        assert status == 0
        assert text is None
        assert "timeout" in err.lower()
        assert calls["stream"] == 1
        assert calls["sleep"] == []

    asyncio.run(scenario())


def test_safe_get_text_retry_passes_through_polite_gate(monkeypatch):
    calls = {"stream": 0, "sleep": [], "polite": 0}

    class FakeClient:
        def stream(self, method, url):
            calls["stream"] += 1
            raise server.httpx.ConnectError("boom")

    async def fake_sleep(delay):
        calls["sleep"].append(delay)

    async def fake_polite_wait():
        calls["polite"] += 1

    async def scenario():
        monkeypatch.setattr(server, "WB_WALL_TIMEOUT", 10)
        monkeypatch.setattr(server, "_NET_RETRIES", 1)
        monkeypatch.setattr(server, "_NET_BACKOFF_S", 0.01)
        monkeypatch.setattr(server.asyncio, "sleep", fake_sleep)
        monkeypatch.setattr(server, "_polite_wait", fake_polite_wait)
        status, text, err = await server._safe_get_text(FakeClient(), "https://example.test")
        assert status == 0
        assert text is None
        assert "network" in err.lower()
        assert calls["stream"] == 2
        assert calls["sleep"] == [0.01]
        assert calls["polite"] == 1

    asyncio.run(scenario())


def test_safe_get_text_polite_retry_respects_global_deadline(monkeypatch):
    calls = {"stream": 0}

    class FakeClient:
        def stream(self, method, url):
            calls["stream"] += 1
            raise server.httpx.ConnectError("boom")

    async def fake_polite_wait():
        await asyncio.Future()

    async def scenario():
        monkeypatch.setattr(server, "WB_WALL_TIMEOUT", 0.01)
        monkeypatch.setattr(server, "_NET_RETRIES", 1)
        monkeypatch.setattr(server, "_NET_BACKOFF_S", 0)
        monkeypatch.setattr(server, "_polite_wait", fake_polite_wait)
        status, text, err = await server._safe_get_text(FakeClient(), "https://example.test")
        assert status == 0
        assert text is None
        assert "timeout" in err.lower()
        assert calls["stream"] == 1

    asyncio.run(scenario())


def test_safe_get_text_classifies_httpx_timeout_as_timeout(monkeypatch):
    class FakeClient:
        def stream(self, method, url):
            raise server.httpx.ReadTimeout("slow")

    async def scenario():
        monkeypatch.setattr(server, "WB_WALL_TIMEOUT", 10)
        monkeypatch.setattr(server, "_NET_RETRIES", 0)
        status, text, err = await server._safe_get_text(FakeClient(), "https://example.test")
        assert status == 0
        assert text is None
        assert err.startswith("timeout:")

    asyncio.run(scenario())


def test_safe_get_text_does_not_retry_http_status_errors(monkeypatch):
    calls = {"stream": 0, "sleep": 0, "polite": 0}

    class FakeClient:
        def stream(self, method, url):
            calls["stream"] += 1
            request = server.httpx.Request("GET", url)
            response = server.httpx.Response(429, request=request)
            raise server.httpx.HTTPStatusError("too many", request=request, response=response)

    async def fake_sleep(delay):
        calls["sleep"] += 1

    async def fake_polite_wait():
        calls["polite"] += 1

    async def scenario():
        monkeypatch.setattr(server, "_NET_RETRIES", 2)
        monkeypatch.setattr(server.asyncio, "sleep", fake_sleep)
        monkeypatch.setattr(server, "_polite_wait", fake_polite_wait)
        status, text, err = await server._safe_get_text(FakeClient(), "https://example.test")
        assert status == 429
        assert text is None
        assert err.startswith("http_status:")
        assert calls == {"stream": 1, "sleep": 0, "polite": 0}

    asyncio.run(scenario())


def test_wb_root_info_rejects_unusable_imt_id(monkeypatch):
    async def fake_safe_get_text(client, url):
        return 200, json.dumps({"imt_id": {"bad": "shape"}}), None

    async def no_wait():
        return None

    async def scenario():
        monkeypatch.setattr(server, "_safe_get_text", fake_safe_get_text)
        monkeypatch.setattr(server, "_polite_wait", no_wait)
        with pytest.raises(ToolError) as excinfo:
            await server.wb_root_info(123)
        payload = _tool_error_payload(excinfo)
        assert payload["error"] == "parser_drift"
        assert "imt_id unusable" in payload["message"]

    asyncio.run(scenario())


def test_wb_root_info_coerces_string_imt_id(monkeypatch):
    async def fake_safe_get_text(client, url):
        return 200, json.dumps({"data": {"imtId": "1002173489"}}), None

    async def no_wait():
        return None

    async def scenario():
        monkeypatch.setattr(server, "_safe_get_text", fake_safe_get_text)
        monkeypatch.setattr(server, "_polite_wait", no_wait)
        result = await server.wb_root_info(123)
        data = result.model_dump()
        assert data["imt_id"] == 1002173489
        assert data["meta"]["source"] == "wb_root_info"
        assert data["meta"]["healthy"] is True

    asyncio.run(scenario())


def test_wb_card_rejects_non_object_json(monkeypatch):
    async def fake_safe_get_text(client, url):
        return 200, "[]", None

    async def no_wait():
        return None

    async def scenario():
        monkeypatch.setattr(server, "_safe_get_text", fake_safe_get_text)
        monkeypatch.setattr(server, "_polite_wait", no_wait)
        with pytest.raises(ToolError) as excinfo:
            await server.wb_card([123])
        assert _tool_error_payload(excinfo)["error"] == "parser_drift"

    asyncio.run(scenario())


def test_kopeck_to_rub_rejects_non_ascii_digit():
    assert server._kopeck_to_rub("12²00") is None
    assert server._kopeck_to_rub("-12300") is None
    assert server._kopeck_to_rub("12abc00") is None
    assert server._kopeck_to_rub("12.00") is None
    assert server._kopeck_to_rub("12300") == 123.0


def test_kopeck_to_rub_never_returns_or_raises_on_non_finite_values():
    """json.loads admits Infinity by default, so a poisoned priceU cell can
    reach the numeric branch: inf passed the old `v > 0` filter and was paid
    out as an inf price, and a huge int made the /100 division raise
    OverflowError, aborting the whole tool. Same doctrine as coerce_price:
    never 0, never negative, never non-finite, never raises."""
    assert server._kopeck_to_rub(float("inf")) is None
    assert server._kopeck_to_rub(float("-inf")) is None
    assert server._kopeck_to_rub(float("nan")) is None
    assert server._kopeck_to_rub(10**400) is None
    assert server._kopeck_to_rub("9" * 400) is None


def test_wb_card_rejects_missing_products_container(monkeypatch):
    async def fake_safe_get_text(client, url):
        return 200, json.dumps({"data": {}}), None

    async def no_wait():
        return None

    async def scenario():
        monkeypatch.setattr(server, "_safe_get_text", fake_safe_get_text)
        monkeypatch.setattr(server, "_polite_wait", no_wait)
        with pytest.raises(ToolError) as excinfo:
            await server.wb_card([123])
        payload = _tool_error_payload(excinfo)
        assert payload["error"] == "parser_drift"
        assert "products" in payload["message"]

    asyncio.run(scenario())


def test_wb_card_string_zero_quantity_is_not_in_stock(monkeypatch):
    async def fake_safe_get_text(client, url):
        return (
            200,
            json.dumps(
                {
                    "products": [
                        {
                            "id": 123,
                            "name": "x",
                            "brand": "b",
                            "sizes": [{"price": {"product": 10000, "basic": 12000}}],
                            "totalQuantity": "0",
                        }
                    ]
                }
            ),
            None,
        )

    async def no_wait():
        return None

    async def scenario():
        monkeypatch.setattr(server, "_safe_get_text", fake_safe_get_text)
        monkeypatch.setattr(server, "_polite_wait", no_wait)
        result = await server.wb_card([123])
        data = result.model_dump()
        assert data["count"] == 1
        assert data["items"][0]["in_stock"] is False
        assert data["meta"]["source"] == "wb_card"

    asyncio.run(scenario())


def test_wb_reviews_rejects_non_list_feedbacks(monkeypatch):
    async def fake_safe_get_text(client, url):
        return 200, json.dumps({"feedbacks": {"bad": "shape"}}), None

    async def no_wait():
        return None

    async def scenario():
        monkeypatch.setattr(server, "_safe_get_text", fake_safe_get_text)
        monkeypatch.setattr(server, "_polite_wait", no_wait)
        with pytest.raises(ToolError) as excinfo:
            await server.wb_reviews(server._SELFCHECK_IMT)
        payload = _tool_error_payload(excinfo)
        assert payload["error"] == "parser_drift"
        assert "feedbacks expected list" in payload["message"]

    asyncio.run(scenario())


def test_wb_reviews_reports_all_review_host_failures(monkeypatch):
    async def fake_safe_get_text(client, url):
        if "feedbacks2.wb.ru" in url:
            return 0, None, "timeout: feedbacks2"
        if "feedbacks1.wb.ru" in url:
            return 0, None, "timeout: feedbacks1"
        return 500, "", "unexpected url"

    async def no_wait():
        return None

    async def scenario():
        monkeypatch.setattr(server, "_safe_get_text", fake_safe_get_text)
        monkeypatch.setattr(server, "_polite_wait", no_wait)

        with pytest.raises(ToolError) as excinfo:
            await server.wb_reviews(server._SELFCHECK_IMT)

        payload = _tool_error_payload(excinfo)
        assert payload["error"] == "transport_down"
        assert payload["retryable"] is True
        assert "feedbacks2.wb.ru: timeout: feedbacks2" in payload["message"]
        assert "feedbacks1.wb.ru: timeout: feedbacks1" in payload["message"]

    asyncio.run(scenario())


def test_wb_search_reads_products_straight_from_v9(monkeypatch):
    """v9 returns fully-populated products, so one request is enough.

    The old two-step path (search-goods ids -> card/v4) served stale ids: for a
    query whose v9 results were all in stock, every id it returned was a delisted
    SKU with no price. v9 is now primary.
    """
    calls = []

    async def fake_safe_get_text(client, url):
        calls.append(url)
        return (
            200,
            json.dumps(
                {
                    "total": 42,
                    "products": [
                        {
                            "id": 123,
                            "name": "x",
                            "brand": "b",
                            "supplier": "s",
                            "totalQuantity": 57,
                            "sizes": [{"price": {"basic": 200000, "product": 150000}}],
                        }
                    ],
                }
            ),
            None,
        )

    async def no_wait():
        return None

    async def scenario():
        monkeypatch.setattr(server, "_safe_get_text", fake_safe_get_text)
        monkeypatch.setattr(server, "_polite_wait", no_wait)
        result = await server.wb_search("x")
        data = result.model_dump()
        assert data["count"] == 1
        assert data["items"][0]["nm_id"] == 123
        assert data["items"][0]["price_rub"] == 1500.0
        assert data["items"][0]["in_stock"] is True
        assert data["total_ids"] == 42
        # A single upstream call: no card/v4 enrichment round-trip.
        assert len(calls) == 1
        assert "v9/search" in calls[0]

    asyncio.run(scenario())


def test_wb_search_falls_back_to_legacy_path_when_v9_fails(monkeypatch):
    """A stale result beats no result — but the caller must be told."""
    calls = []

    async def fake_safe_get_text(client, url):
        calls.append(url)
        if "v9/search" in url:
            return 503, "", None
        if "search-goods" in url:
            return 200, json.dumps([{"nmId": "123"}]), None
        return (
            200,
            json.dumps({"products": [{"id": 123, "name": "x", "brand": "b", "sizes": [], "totalQuantity": 0}]}),
            None,
        )

    async def no_wait():
        return None

    async def scenario():
        monkeypatch.setattr(server, "_safe_get_text", fake_safe_get_text)
        monkeypatch.setattr(server, "_polite_wait", no_wait)
        result = await server.wb_search("x")
        data = result.model_dump()
        assert data["count"] == 1
        assert data["items"][0]["nm_id"] == 123
        assert any("fallback" in w for w in data["meta"]["warnings"])
        assert data["meta"]["healthy"] is False
        assert any("search-goods" in c for c in calls)

    asyncio.run(scenario())


def test_wb_search_warns_when_no_result_has_a_price(monkeypatch):
    """A page of delisted items is worse than an error if it looks like an answer."""

    async def fake_safe_get_text(client, url):
        return (
            200,
            json.dumps(
                {
                    "total": 5,
                    "products": [
                        {"id": 1, "name": "dead", "brand": "b", "sizes": [{"price": None}], "totalQuantity": 0}
                    ],
                }
            ),
            None,
        )

    async def no_wait():
        return None

    async def scenario():
        monkeypatch.setattr(server, "_safe_get_text", fake_safe_get_text)
        monkeypatch.setattr(server, "_polite_wait", no_wait)
        result = await server.wb_search("x")
        data = result.model_dump()
        assert data["items"][0]["price_rub"] is None
        assert any("no_prices" in w for w in data["meta"]["warnings"])

    asyncio.run(scenario())


@pytest.mark.parametrize("err", [None, "HTTP 429"])
def test_wb_search_rate_limit_is_surfaced_not_masked_by_fallback(monkeypatch, err):
    """A 429 from v9 must raise, not silently degrade to the stale-id path."""

    async def fake_safe_get_text(client, url):
        if "v9/search" in url:
            return 429, "", err
        raise AssertionError("a 429 must not trigger the fallback")

    async def no_wait():
        return None

    async def scenario():
        monkeypatch.setattr(server, "_safe_get_text", fake_safe_get_text)
        monkeypatch.setattr(server, "_polite_wait", no_wait)
        with pytest.raises(ToolError) as excinfo:
            await server.wb_search("x")
        payload = _tool_error_payload(excinfo)
        assert payload["error"] == "rate_limited"
        assert payload["retryable"] is True

    asyncio.run(scenario())


@pytest.mark.parametrize("status_code", [401, 403, 498])
def test_wb_search_v9_refusal_never_calls_legacy_path(monkeypatch, status_code):
    """#101: a refused primary search is an error, not stale legacy data."""
    calls = []

    async def fake_safe_get_text(client, url):
        calls.append(url)
        assert "v9/search" in url
        return status_code, "", None

    async def forbidden_fallback(*args, **kwargs):
        pytest.fail("a v9 refusal must not call the legacy path")

    async def no_wait():
        return None

    async def scenario():
        monkeypatch.setattr(server, "_safe_get_text", fake_safe_get_text)
        monkeypatch.setattr(server, "_polite_wait", no_wait)
        monkeypatch.setattr(server, "_search_via_search_goods", forbidden_fallback)
        monkeypatch.setattr(server._settings, "dom_fallback", False)
        with pytest.raises(ToolError) as excinfo:
            await server.wb_search("x")
        payload = _tool_error_payload(excinfo)
        assert payload["error"] == "transport_down"
        assert payload["provider"] == "wb"
        assert payload["status_code"] == status_code
        assert f"search.wb.ru v9 refused (HTTP {status_code})" in payload["message"]
        assert "not falling back to the stale legacy id path" in payload["message"]
        assert len(calls) == 1

    asyncio.run(scenario())


def test_wb_search_v9_html_wall_never_calls_legacy_path(monkeypatch):
    """#101: HTTP 200 does not make an anti-bot HTML wall a search answer."""
    wall = "<!doctype html><html><body>Angie: access denied</body></html>"
    assert server._is_edge_wall(wall)
    calls = []

    async def fake_safe_get_text(client, url):
        calls.append(url)
        assert "v9/search" in url
        return 200, wall, None

    async def forbidden_fallback(*args, **kwargs):
        pytest.fail("a v9 HTML wall must not call the legacy path")

    async def no_wait():
        return None

    async def scenario():
        monkeypatch.setattr(server, "_safe_get_text", fake_safe_get_text)
        monkeypatch.setattr(server, "_polite_wait", no_wait)
        monkeypatch.setattr(server, "_search_via_search_goods", forbidden_fallback)
        monkeypatch.setattr(server._settings, "dom_fallback", False)
        with pytest.raises(ToolError) as excinfo:
            await server.wb_search("x")
        payload = _tool_error_payload(excinfo)
        assert payload["error"] == "transport_down"
        assert payload["provider"] == "wb"
        assert payload["status_code"] == 200
        assert "search.wb.ru v9 refused (HTML wall, HTTP 200)" in payload["message"]
        assert "not falling back to the stale legacy id path" in payload["message"]
        assert len(calls) == 1

    asyncio.run(scenario())


def test_wb_search_v9_http_500_still_calls_legacy_path(monkeypatch):
    """#101: non-refusal failures must keep the existing fallback."""
    fallback_calls = []

    async def fake_safe_get_text(client, url):
        assert "v9/search" in url
        return 500, "", None

    async def fake_fallback(query, dest, page, ctx):
        fallback_calls.append((query, dest, page, ctx))
        return [{"id": 123, "name": "x", "brand": "b", "sizes": [], "totalQuantity": 0}], 42

    async def no_wait():
        return None

    async def scenario():
        monkeypatch.setattr(server, "_safe_get_text", fake_safe_get_text)
        monkeypatch.setattr(server, "_polite_wait", no_wait)
        monkeypatch.setattr(server, "_search_via_search_goods", fake_fallback)
        result = await server.wb_search("x")
        data = result.model_dump()
        assert fallback_calls == [("x", server.WB_DEFAULT_DEST, 1, None)]
        assert data["count"] == 1
        assert data["items"][0]["nm_id"] == 123
        assert data["total_ids"] == 42
        assert data["page_size"] == 30
        assert any("fallback" in warning for warning in data["meta"]["warnings"])

    asyncio.run(scenario())


@pytest.mark.parametrize("endpoint", ["search_goods", "fallback_enrich"])
@pytest.mark.parametrize(
    "status_code, body",
    [
        (401, ""),
        (403, ""),
        (200, "<!doctype html><html><body>Angie: access denied</body></html>"),
    ],
)
def test_wb_search_legacy_refusal_is_not_no_results(monkeypatch, endpoint, status_code, body):
    """#101: refused ids or enrichment must not look like a successful empty search."""
    calls = []

    async def fake_safe_get_text(client, url):
        calls.append(url)
        if "v9/search" in url:
            return 500, "", None
        if "search-goods" in url:
            if endpoint == "search_goods":
                return status_code, body, None
            return 200, json.dumps([123]), None
        assert "card.wb.ru/cards/v4/detail" in url
        assert endpoint == "fallback_enrich"
        return status_code, body, None

    async def no_wait():
        return None

    async def scenario():
        monkeypatch.setattr(server, "_safe_get_text", fake_safe_get_text)
        monkeypatch.setattr(server, "_polite_wait", no_wait)
        with pytest.raises(ToolError) as excinfo:
            await server.wb_search("x")
        payload = _tool_error_payload(excinfo)
        assert payload["error"] == "transport_down"
        assert payload["provider"] == "wb"
        assert payload["status_code"] == status_code
        expected_request = "search-goods ids" if endpoint == "search_goods" else "card.wb.ru enrichment"
        assert f"legacy {expected_request} request refused" in payload["message"]
        assert f"HTTP {status_code}" in payload["message"]
        if status_code == 200:
            assert "HTML wall" in payload["message"]
        assert len(calls) == (2 if endpoint == "search_goods" else 3)

    asyncio.run(scenario())


@pytest.mark.parametrize("endpoint", ["search_goods", "fallback_enrich"])
def test_wb_search_legacy_429_html_is_not_a_refusal(monkeypatch, endpoint):
    """A 429 carrying an HTML body is rate limiting, as on v9 — not a transport_down wall."""
    wall = "<!doctype html><html><body>Angie: too many requests</body></html>"

    async def fake_safe_get_text(client, url):
        if "v9/search" in url:
            return 500, "", None
        if "search-goods" in url:
            return (429, wall, None) if endpoint == "search_goods" else (200, json.dumps([123]), None)
        return 429, wall, None

    async def no_wait():
        return None

    async def scenario():
        monkeypatch.setattr(server, "_safe_get_text", fake_safe_get_text)
        monkeypatch.setattr(server, "_polite_wait", no_wait)
        with pytest.raises(ToolError) as excinfo:
            await server.wb_search("x")
        payload = _tool_error_payload(excinfo)
        assert payload["error"] == "rate_limited"
        assert payload["status_code"] == 429

    asyncio.run(scenario())


@pytest.mark.parametrize("endpoint", ["search_goods", "fallback_enrich"])
@pytest.mark.parametrize(
    "reply, expected",
    [
        ((500, "", None), "transport_down"),
        ((429, "", "HTTP 429"), "rate_limited"),
        ((None, None, "connection failed"), "transport_down"),
        ((200, "not JSON", None), "parser_drift"),
        ((200, "{}", None), "parser_drift"),
        ((200, "null", None), "parser_drift"),
        ((200, '{"products": [null]}', None), "parser_drift"),
    ],
)
def test_wb_search_failed_fallback_is_not_empty(monkeypatch, endpoint, reply, expected):
    async def fake_safe_get_text(client, url):
        if "v9/search" in url:
            return 500, "", None
        if "search-goods" in url and endpoint == "fallback_enrich":
            return 200, json.dumps([123]), None
        return reply

    async def no_wait():
        return None

    monkeypatch.setattr(server, "_safe_get_text", fake_safe_get_text)
    monkeypatch.setattr(server, "_polite_wait", no_wait)
    with pytest.raises(ToolError) as excinfo:
        asyncio.run(server.wb_search("x"))
    assert _tool_error_payload(excinfo)["error"] == expected


@pytest.mark.parametrize("endpoint", ["search_goods", "fallback_enrich"])
def test_wb_search_fallback_http_exception_is_not_empty(monkeypatch, endpoint):
    async def fake_safe_get_text(client, url):
        if "v9/search" in url:
            return 500, "", None
        if "search-goods" in url and endpoint == "fallback_enrich":
            return 200, json.dumps([123]), None
        raise httpx.ConnectError("connection failed")

    async def no_wait():
        return None

    monkeypatch.setattr(server, "_safe_get_text", fake_safe_get_text)
    monkeypatch.setattr(server, "_polite_wait", no_wait)
    with pytest.raises(ToolError) as excinfo:
        asyncio.run(server.wb_search("x"))
    assert _tool_error_payload(excinfo)["error"] == "transport_down"


@pytest.mark.parametrize("body", ["not JSON", "{}", '{"products": null}'])
def test_wb_search_primary_drift_survives_fallback_outage(monkeypatch, body):
    async def fake_safe_get_text(client, url):
        return (200, body, None) if "v9/search" in url else (500, "", None)

    async def no_wait():
        return None

    monkeypatch.setattr(server, "_safe_get_text", fake_safe_get_text)
    monkeypatch.setattr(server, "_polite_wait", no_wait)
    with pytest.raises(ToolError) as excinfo:
        asyncio.run(server.wb_search("x"))
    assert _tool_error_payload(excinfo)["error"] == "parser_drift"


def test_wb_search_unrecoverable_fallback_ids_without_positive_empty_are_drift(monkeypatch):
    async def fake_safe_get_text(client, url):
        return (500, "", None) if "v9/search" in url else (200, json.dumps([True, {"id": "²"}]), None)

    async def no_wait():
        return None

    monkeypatch.setattr(server, "_safe_get_text", fake_safe_get_text)
    monkeypatch.setattr(server, "_polite_wait", no_wait)
    with pytest.raises(ToolError) as excinfo:
        asyncio.run(server.wb_search("x"))
    assert _tool_error_payload(excinfo)["error"] == "parser_drift"


@pytest.mark.req("R-EMPTY-NOT-SUCCESS")
@pytest.mark.parametrize("body, total", [('{"products": [], "total": 0}', 0), ('{"products": []}', None)])
def test_wb_search_positive_empty_survives_fallback_failure(monkeypatch, body, total):
    """R-ITEM-HONESTY: v9's own empty list answers no_results, but the legacy
    fallback's death must leave a trace — the old code swallowed it and returned
    a bare WbNoResultsResponse with meta=None, indistinguishable from a verified
    "nothing found" (audit 2026-11-01)."""

    async def fake_safe_get_text(client, url):
        return (200, body, None) if "v9/search" in url else (500, "", None)

    async def no_wait():
        return None

    monkeypatch.setattr(server, "_safe_get_text", fake_safe_get_text)
    monkeypatch.setattr(server, "_polite_wait", no_wait)
    result = asyncio.run(server.wb_search("x"))
    assert result.status == "no_results"
    assert result.total_ids == total
    data = result.model_dump(mode="json")
    assert data["meta"]["healthy"] is False
    assert any(w.startswith("fallback_failed") for w in data["meta"]["warnings"])
    assert "HTTP 500" in data["meta"]["warnings"][0]


@pytest.mark.req("R-EMPTY-NOT-SUCCESS")
def test_wb_search_positive_empty_survives_a_tool_error_fallback(monkeypatch):
    """R-EMPTY-NOT-SUCCESS: the legacy path raises a plain ToolError on a
    refusal (through raise_tool_error), which the old ``except ConnectorError``
    did not catch — the ToolError escaped and a positively empty v9 answer died
    instead of returning the warned no_results. The warning names the fallback's
    own error code and message, not the raw JSON envelope."""

    async def rate_limited_fallback(query, dest, page, ctx):
        server.raise_tool_error(server.RateLimitedError("wb", retry_after_s=60.0))

    async def fake_safe_get_text(client, url):
        return 200, '{"products": [], "total": 0}', None

    async def no_wait():
        return None

    monkeypatch.setattr(server, "_safe_get_text", fake_safe_get_text)
    monkeypatch.setattr(server, "_polite_wait", no_wait)
    monkeypatch.setattr(server, "_search_via_search_goods", rate_limited_fallback)

    result = asyncio.run(server.wb_search("x"))

    assert result.status == "no_results"
    assert result.total_ids == 0
    data = result.model_dump(mode="json")
    assert data["meta"]["healthy"] is False
    warning = next(w for w in data["meta"]["warnings"] if w.startswith("fallback_failed"))
    assert "rate_limited" in warning
    assert "wb rate-limited" in warning


def test_wb_search_returns_no_results_when_both_paths_are_empty(monkeypatch):
    """Unrecoverable ids used to be parser_drift; with v9 primary they mean 'nothing'.

    v9 answering with an empty product list and the fallback yielding no usable
    ids is a legitimate no-results answer, not a broken parser.
    """

    async def fake_safe_get_text(client, url):
        if "v9/search" in url:
            return 200, json.dumps({"products": [], "total": 0}), None
        return 200, json.dumps([True, {"id": "²"}]), None

    async def no_wait():
        return None

    async def scenario():
        monkeypatch.setattr(server, "_safe_get_text", fake_safe_get_text)
        monkeypatch.setattr(server, "_polite_wait", no_wait)
        result = await server.wb_search("x")
        data = result.model_dump()
        assert data.get("count", 0) == 0 or data.get("items") in (None, [])

    asyncio.run(scenario())


def test_wb_search_empty_ids_returns_no_results_not_error(monkeypatch):
    async def fake_safe_get_text(client, url):
        return 200, json.dumps([]), None

    async def no_wait():
        return None

    async def scenario():
        monkeypatch.setattr(server, "_safe_get_text", fake_safe_get_text)
        monkeypatch.setattr(server, "_polite_wait", no_wait)
        result = await server.wb_search("zzz")
        assert isinstance(result, server.WbNoResultsResponse)
        data = result.model_dump()
        assert data["status"] == "no_results"
        assert data["query"] == "zzz"

    asyncio.run(scenario())


def test_wb_selfcheck_card_missing_products_container_is_drift(monkeypatch):
    async def fake_safe_get_text(client, url):
        if "card.wb.ru" in url:
            return 200, json.dumps({"data": {}}), None
        if "feedbacks2.wb.ru" in url:
            return 200, json.dumps({"feedbacks": [{"text": "ok", "productValuation": 5}]}), None
        if "search-goods.wildberries.ru" in url:
            return 200, json.dumps([server._SELFCHECK_NM]), None
        if "wbbasket.ru" in url:
            return 200, json.dumps({"imt_id": server._SELFCHECK_IMT}), None
        return 500, "", "unexpected url"

    async def no_wait():
        return None

    async def scenario():
        monkeypatch.setattr(server, "_safe_get_text", fake_safe_get_text)
        monkeypatch.setattr(server, "_polite_wait", no_wait)
        result = await server.wb_selfcheck()
        data = result.model_dump()
        assert data["checks"]["card"]["state"] == "drift"
        assert data["checks"]["card"]["reason"] == "schema_drift"

    asyncio.run(scenario())


def test_wb_selfcheck_reviews_uses_feedbacks_fallback_host(monkeypatch):
    async def fake_safe_get_text(client, url):
        if "card.wb.ru" in url:
            return (
                200,
                json.dumps(
                    {
                        "products": [
                            {
                                "id": server._SELFCHECK_NM,
                                "name": "x",
                                "sizes": [{"price": {"product": 10000}}],
                                "reviewRating": 4.8,
                                "feedbacks": 1,
                                "totalQuantity": 1,
                            }
                        ]
                    }
                ),
                None,
            )
        if "feedbacks2.wb.ru" in url:
            return 0, None, "timeout: feedbacks2"
        if "feedbacks1.wb.ru" in url:
            return 200, json.dumps({"feedbacks": [{"text": "ok", "productValuation": 5}]}), None
        if "search-goods.wildberries.ru" in url:
            return 200, json.dumps([server._SELFCHECK_NM]), None
        if "wbbasket.ru" in url:
            return 200, json.dumps({"imt_id": server._SELFCHECK_IMT}), None
        return 500, "", "unexpected url"

    async def no_wait():
        return None

    async def scenario():
        monkeypatch.setattr(server, "_safe_get_text", fake_safe_get_text)
        monkeypatch.setattr(server, "_polite_wait", no_wait)

        result = await server.wb_selfcheck()
        data = result.model_dump()

        assert data["server_version"] == server.SERVER_VERSION
        assert isinstance(data["server_started_at"], str)
        assert data["server_started_at"].endswith("Z")
        datetime.fromisoformat(data["server_started_at"].replace("Z", "+00:00"))
        assert isinstance(data["process_id"], int)
        assert data["process_id"] > 0
        assert data["checks"]["reviews"]["state"] == "healthy"
        assert data["checks"]["reviews"]["with_text"] == 1

    asyncio.run(scenario())


def test_wb_search_handles_v9_shape_drift_by_falling_back(monkeypatch):
    """If v9's response shape moves, the legacy path still answers."""
    calls = []

    async def fake_safe_get_text(client, url):
        calls.append(url)
        if "v9/search" in url:
            return 200, json.dumps({"unexpected": "shape"}), None
        if "search-goods" in url:
            return 200, json.dumps([123]), None
        return (
            200,
            json.dumps({"products": [{"id": 123, "name": "y", "brand": "b", "sizes": [], "totalQuantity": 0}]}),
            None,
        )

    async def no_wait():
        return None

    async def scenario():
        monkeypatch.setattr(server, "_safe_get_text", fake_safe_get_text)
        monkeypatch.setattr(server, "_polite_wait", no_wait)
        result = await server.wb_search("x")
        data = result.model_dump()
        assert data["count"] == 1
        assert any("fallback" in w for w in data["meta"]["warnings"])

    asyncio.run(scenario())


def test_wb_search_string_zero_quantity_is_not_in_stock(monkeypatch):
    async def fake_safe_get_text(client, url):
        if "search-goods" in url:
            return 200, json.dumps([123]), None
        return (
            200,
            json.dumps(
                {
                    "products": [
                        {
                            "id": 123,
                            "name": "x",
                            "brand": "b",
                            "sizes": [{"price": {"product": 10000, "basic": 12000}}],
                            "totalQuantity": "0",
                        }
                    ]
                }
            ),
            None,
        )

    async def no_wait():
        return None

    async def scenario():
        monkeypatch.setattr(server, "_safe_get_text", fake_safe_get_text)
        monkeypatch.setattr(server, "_polite_wait", no_wait)
        result = await server.wb_search("x")
        data = result.model_dump()
        assert data["items"][0]["in_stock"] is False

    asyncio.run(scenario())


def test_wb_selfcheck_card_missing_total_quantity_is_drift(monkeypatch):
    async def fake_safe_get_text(client, url):
        if "card.wb.ru" in url:
            return (
                200,
                json.dumps(
                    {
                        "products": [
                            {
                                "id": server._SELFCHECK_NM,
                                "name": "x",
                                "sizes": [{"price": {"product": 10000, "basic": 12000}}],
                                "reviewRating": 4.5,
                                "feedbacks": 1,
                            }
                        ]
                    }
                ),
                None,
            )
        if "feedbacks2.wb.ru" in url:
            return 200, json.dumps({"feedbacks": [{"text": "ok", "productValuation": 5}]}), None
        if "search-goods.wildberries.ru" in url:
            return 200, json.dumps([server._SELFCHECK_NM]), None
        if "wbbasket.ru" in url:
            return 200, json.dumps({"imt_id": server._SELFCHECK_IMT}), None
        return 500, "", "unexpected url"

    async def no_wait():
        return None

    async def scenario():
        monkeypatch.setattr(server, "_safe_get_text", fake_safe_get_text)
        monkeypatch.setattr(server, "_polite_wait", no_wait)
        result = await server.wb_selfcheck()
        data = result.model_dump()
        assert data["checks"]["card"]["state"] == "drift"
        assert "totalQuantity" in data["checks"]["card"]["missing_fields"]

    asyncio.run(scenario())


def test_wb_selfcheck_reviews_missing_feedbacks_is_drift(monkeypatch):
    async def fake_safe_get_text(client, url):
        if "card.wb.ru" in url:
            return (
                200,
                json.dumps(
                    {
                        "products": [
                            {
                                "id": server._SELFCHECK_NM,
                                "name": "x",
                                "sizes": [{"price": {"product": 10000, "basic": 12000}}],
                                "reviewRating": 4.5,
                                "feedbacks": 1,
                                "totalQuantity": 1,
                            }
                        ]
                    }
                ),
                None,
            )
        if "feedbacks2.wb.ru" in url:
            return 200, json.dumps({}), None
        if "search-goods.wildberries.ru" in url:
            return 200, json.dumps([server._SELFCHECK_NM]), None
        if "wbbasket.ru" in url:
            return 200, json.dumps({"imt_id": server._SELFCHECK_IMT}), None
        return 500, "", "unexpected url"

    async def no_wait():
        return None

    async def scenario():
        monkeypatch.setattr(server, "_safe_get_text", fake_safe_get_text)
        monkeypatch.setattr(server, "_polite_wait", no_wait)
        result = await server.wb_selfcheck()
        data = result.model_dump()
        assert data["checks"]["reviews"]["state"] == "drift"
        assert data["checks"]["reviews"]["reason"] == "schema_drift"

    asyncio.run(scenario())


def test_wb_selfcheck_reviews_rating_can_appear_after_malformed_first_entry(monkeypatch):
    async def fake_safe_get_text(client, url):
        if "card.wb.ru" in url:
            return (
                200,
                json.dumps(
                    {
                        "products": [
                            {
                                "id": server._SELFCHECK_NM,
                                "name": "x",
                                "sizes": [{"price": {"product": 10000, "basic": 12000}}],
                                "reviewRating": 4.5,
                                "feedbacks": 1,
                                "totalQuantity": 1,
                            }
                        ]
                    }
                ),
                None,
            )
        if "feedbacks2.wb.ru" in url:
            return (
                200,
                json.dumps(
                    {
                        "feedbacks": [
                            {"text": "broken first"},
                            {"text": "ok", "productValuation": 5},
                        ]
                    }
                ),
                None,
            )
        if "search-goods.wildberries.ru" in url:
            return 200, json.dumps([server._SELFCHECK_NM]), None
        if "wbbasket.ru" in url:
            return 200, json.dumps({"imt_id": server._SELFCHECK_IMT}), None
        return 500, "", "unexpected url"

    async def no_wait():
        return None

    async def scenario():
        monkeypatch.setattr(server, "_safe_get_text", fake_safe_get_text)
        monkeypatch.setattr(server, "_polite_wait", no_wait)
        result = await server.wb_selfcheck()
        data = result.model_dump()
        assert data["checks"]["reviews"]["state"] == "healthy"
        assert data["checks"]["reviews"]["with_text"] == 2

    asyncio.run(scenario())


def test_wb_selfcheck_null_roots_are_drift(monkeypatch):
    async def no_wait():
        return None

    async def run_case(marker):
        async def fake_safe_get_text(client, url):
            if "card.wb.ru" in url:
                if marker == "card":
                    return 200, "null", None
                return (
                    200,
                    json.dumps(
                        {
                            "products": [
                                {
                                    "id": server._SELFCHECK_NM,
                                    "name": "x",
                                    "sizes": [{"price": {"product": 10000, "basic": 12000}}],
                                    "reviewRating": 4.5,
                                    "feedbacks": 1,
                                    "totalQuantity": 1,
                                }
                            ]
                        }
                    ),
                    None,
                )
            if "feedbacks2.wb.ru" in url:
                if marker == "reviews":
                    return 200, "null", None
                return 200, json.dumps({"feedbacks": [{"text": "ok", "productValuation": 5}]}), None
            if "search-goods.wildberries.ru" in url:
                if marker == "search_goods":
                    return 200, "null", None
                return 200, json.dumps([server._SELFCHECK_NM]), None
            if "wbbasket.ru" in url:
                return 200, json.dumps({"imt_id": server._SELFCHECK_IMT}), None
            return 500, "", "unexpected url"

        monkeypatch.setattr(server, "_safe_get_text", fake_safe_get_text)
        monkeypatch.setattr(server, "_polite_wait", no_wait)
        result = await server.wb_selfcheck()
        data = result.model_dump()
        assert data["checks"][marker]["state"] == "drift"

    asyncio.run(run_case("card"))
    asyncio.run(run_case("reviews"))
    asyncio.run(run_case("search_goods"))


def test_wb_selfcheck_reviews_200_invalid_json_is_drift(monkeypatch):
    async def fake_safe_get_text(client, url):
        if "card.wb.ru" in url:
            return (
                200,
                json.dumps(
                    {
                        "products": [
                            {
                                "id": server._SELFCHECK_NM,
                                "name": "x",
                                "sizes": [{"price": {"product": 10000, "basic": 12000}}],
                                "reviewRating": 4.5,
                                "feedbacks": 1,
                                "totalQuantity": 1,
                            }
                        ]
                    }
                ),
                None,
            )
        if "feedbacks2.wb.ru" in url:
            return 200, "{not-json", None
        if "search-goods.wildberries.ru" in url:
            return 200, json.dumps([server._SELFCHECK_NM]), None
        if "wbbasket.ru" in url:
            return 200, json.dumps({"imt_id": server._SELFCHECK_IMT}), None
        return 500, "", "unexpected url"

    async def no_wait():
        return None

    async def scenario():
        monkeypatch.setattr(server, "_safe_get_text", fake_safe_get_text)
        monkeypatch.setattr(server, "_polite_wait", no_wait)
        result = await server.wb_selfcheck()
        data = result.model_dump()
        assert data["checks"]["reviews"]["state"] == "drift"
        assert data["checks"]["reviews"]["reason"] == "parse_error"

    asyncio.run(scenario())


def test_wb_selfcheck_search_goods_200_invalid_json_is_drift(monkeypatch):
    async def fake_safe_get_text(client, url):
        if "card.wb.ru" in url:
            return (
                200,
                json.dumps(
                    {
                        "products": [
                            {
                                "id": server._SELFCHECK_NM,
                                "name": "x",
                                "sizes": [{"price": {"product": 10000, "basic": 12000}}],
                                "reviewRating": 4.5,
                                "feedbacks": 1,
                                "totalQuantity": 1,
                            }
                        ]
                    }
                ),
                None,
            )
        if "feedbacks2.wb.ru" in url:
            return 200, json.dumps({"feedbacks": [{"text": "ok", "productValuation": 5}]}), None
        if "search-goods.wildberries.ru" in url:
            return 200, "{not-json", None
        if "wbbasket.ru" in url:
            return 200, json.dumps({"imt_id": server._SELFCHECK_IMT}), None
        return 500, "", "unexpected url"

    async def no_wait():
        return None

    async def scenario():
        monkeypatch.setattr(server, "_safe_get_text", fake_safe_get_text)
        monkeypatch.setattr(server, "_polite_wait", no_wait)
        result = await server.wb_selfcheck()
        data = result.model_dump()
        assert data["checks"]["search_goods"]["state"] == "drift"
        assert data["checks"]["search_goods"]["reason"] == "parse_error"

    asyncio.run(scenario())


def test_wb_selfcheck_search_goods_nonpositive_ids_are_drift(monkeypatch):
    async def fake_safe_get_text(client, url):
        if "card.wb.ru" in url:
            return (
                200,
                json.dumps(
                    {
                        "products": [
                            {
                                "id": server._SELFCHECK_NM,
                                "name": "x",
                                "sizes": [{"price": {"product": 10000, "basic": 12000}}],
                                "reviewRating": 4.5,
                                "feedbacks": 1,
                                "totalQuantity": 1,
                            }
                        ]
                    }
                ),
                None,
            )
        if "feedbacks2.wb.ru" in url:
            return 200, json.dumps({"feedbacks": [{"text": "ok", "productValuation": 5}]}), None
        if "search-goods.wildberries.ru" in url:
            return 200, json.dumps([0, "-1", {"id": "+0"}]), None
        if "wbbasket.ru" in url:
            return 200, json.dumps({"imt_id": server._SELFCHECK_IMT}), None
        return 500, "", "unexpected url"

    async def no_wait():
        return None

    async def scenario():
        monkeypatch.setattr(server, "_safe_get_text", fake_safe_get_text)
        monkeypatch.setattr(server, "_polite_wait", no_wait)
        result = await server.wb_selfcheck()
        data = result.model_dump()
        assert data["checks"]["search_goods"]["state"] == "drift"

    asyncio.run(scenario())


def test_wb_selfcheck_card_product_non_object_is_drift(monkeypatch):
    async def fake_safe_get_text(client, url):
        if "card.wb.ru" in url:
            return 200, json.dumps({"products": [None]}), None
        if "feedbacks2.wb.ru" in url:
            return 200, json.dumps({"feedbacks": [{"text": "ok", "productValuation": 5}]}), None
        if "search-goods.wildberries.ru" in url:
            return 200, json.dumps([server._SELFCHECK_NM]), None
        if "wbbasket.ru" in url:
            return 200, json.dumps({"imt_id": server._SELFCHECK_IMT}), None
        return 500, "", "unexpected url"

    async def no_wait():
        return None

    async def scenario():
        monkeypatch.setattr(server, "_safe_get_text", fake_safe_get_text)
        monkeypatch.setattr(server, "_polite_wait", no_wait)
        result = await server.wb_selfcheck()
        data = result.model_dump()
        assert data["checks"]["card"]["state"] == "drift"
        assert data["checks"]["card"]["reason"] == "schema_drift"

    asyncio.run(scenario())


def test_wb_selfcheck_feedbacks_non_list_is_drift(monkeypatch):
    async def fake_safe_get_text(client, url):
        if "card.wb.ru" in url:
            return (
                200,
                json.dumps(
                    {
                        "products": [
                            {
                                "id": server._SELFCHECK_NM,
                                "name": "x",
                                "sizes": [{"price": {"product": 10000, "basic": 12000}}],
                                "reviewRating": 4.5,
                                "feedbacks": 1,
                                "totalQuantity": 1,
                            }
                        ]
                    }
                ),
                None,
            )
        if "feedbacks2.wb.ru" in url:
            return 200, json.dumps({"feedbacks": {"bad": "shape"}}), None
        if "search-goods.wildberries.ru" in url:
            return 200, json.dumps([server._SELFCHECK_NM]), None
        if "wbbasket.ru" in url:
            return 200, json.dumps({"imt_id": server._SELFCHECK_IMT}), None
        return 500, "", "unexpected url"

    async def no_wait():
        return None

    async def scenario():
        monkeypatch.setattr(server, "_safe_get_text", fake_safe_get_text)
        monkeypatch.setattr(server, "_polite_wait", no_wait)
        result = await server.wb_selfcheck()
        data = result.model_dump()
        assert data["checks"]["reviews"]["state"] == "drift"
        assert data["checks"]["reviews"]["reason"] == "schema_drift"

    asyncio.run(scenario())


def test_wb_selfcheck_rich_text_feedback_body_is_drift(monkeypatch):
    async def fake_safe_get_text(client, url):
        if "card.wb.ru" in url:
            return (
                200,
                json.dumps(
                    {
                        "products": [
                            {
                                "id": server._SELFCHECK_NM,
                                "name": "x",
                                "sizes": [{"price": {"product": 10000, "basic": 12000}}],
                                "reviewRating": 4.5,
                                "feedbacks": 1,
                                "totalQuantity": 1,
                            }
                        ]
                    }
                ),
                None,
            )
        if "feedbacks2.wb.ru" in url:
            return 200, json.dumps({"feedbacks": [{"text": {"rich": "object"}, "productValuation": 5}]}), None
        if "search-goods.wildberries.ru" in url:
            return 200, json.dumps([server._SELFCHECK_NM]), None
        if "wbbasket.ru" in url:
            return 200, json.dumps({"imt_id": server._SELFCHECK_IMT}), None
        return 500, "", "unexpected url"

    async def no_wait():
        return None

    async def scenario():
        monkeypatch.setattr(server, "_safe_get_text", fake_safe_get_text)
        monkeypatch.setattr(server, "_polite_wait", no_wait)
        result = await server.wb_selfcheck()
        data = result.model_dump()
        assert data["checks"]["reviews"]["state"] == "drift"
        assert data["checks"]["reviews"]["with_text"] == 0

    asyncio.run(scenario())


def _clear_wb_cache():
    server._cache.clear()


@pytest.mark.req("R-CACHE-VALIDATED")
def test_cache_serves_a_repeated_validated_read(monkeypatch):
    """An agent walks the same SKU repeatedly; the second look must not re-hit WB.

    The raw read stores nothing: the tool stores a response once it validated it.
    """
    calls = {"n": 0}

    class FakeResponse:
        status_code = 200
        encoding = "utf-8"

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def aiter_bytes(self, chunk_size):
            yield b'{"ok":true}'

    class FakeClient:
        def stream(self, method, url):
            calls["n"] += 1
            return FakeResponse()

    async def no_wait():
        return None

    async def scenario():
        _clear_wb_cache()
        monkeypatch.setattr(server, "_polite_wait", no_wait)
        url = "https://cache-hit.test/a"
        first = await server._safe_get_text(FakeClient(), url)
        await server._safe_get_text(FakeClient(), url)
        assert calls["n"] == 2, "a read no tool has validated is not replayed"
        server._cache_validated(url, first[1])
        second = await server._safe_get_text(FakeClient(), url)
        assert first == second == (200, '{"ok":true}', None)
        assert calls["n"] == 2, "a validated read must come from the cache"

    asyncio.run(scenario())
    _clear_wb_cache()


def test_cache_does_not_remember_a_transient_failure(monkeypatch):
    """Caching a blip would turn one bad moment into a TTL-long outage."""
    attempts = {"n": 0}

    class FailingResponse:
        status_code = 200
        encoding = "utf-8"

        async def __aenter__(self):
            raise httpx.ConnectError("refused")

        async def __aexit__(self, *args):
            return None

    class OkResponse:
        status_code = 200
        encoding = "utf-8"

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def aiter_bytes(self, chunk_size):
            yield b'{"recovered":true}'

    class FlakyClient:
        def stream(self, method, url):
            attempts["n"] += 1
            return FailingResponse() if attempts["n"] == 1 else OkResponse()

    async def no_wait():
        return None

    async def scenario():
        _clear_wb_cache()
        monkeypatch.setattr(server, "_polite_wait", no_wait)
        monkeypatch.setattr(server, "_NET_RETRIES", 0)
        url = "https://transient.test/a"
        status, text, err = await server._safe_get_text(FlakyClient(), url)
        assert err is not None and text is None
        # A retry after the blip must reach the network again, not replay the error.
        status, text, err = await server._safe_get_text(FlakyClient(), url)
        assert (status, text, err) == (200, '{"recovered":true}', None)
        assert attempts["n"] == 2

    asyncio.run(scenario())
    _clear_wb_cache()


def test_cache_does_not_remember_a_rate_limit(monkeypatch):
    """A cached 429 would keep reporting rate-limited after the limit lifted."""
    calls = {"n": 0}

    class RateLimited:
        status_code = 429
        encoding = "utf-8"

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def aiter_bytes(self, chunk_size):
            yield b"slow down"

    class FakeClient:
        def stream(self, method, url):
            calls["n"] += 1
            return RateLimited()

    async def no_wait():
        return None

    async def scenario():
        _clear_wb_cache()
        monkeypatch.setattr(server, "_polite_wait", no_wait)
        url = "https://ratelimited.test/a"
        assert (await server._safe_get_text(FakeClient(), url))[0] == 429
        assert (await server._safe_get_text(FakeClient(), url))[0] == 429
        assert calls["n"] == 2, "a 429 must never be served from cache"

    asyncio.run(scenario())
    _clear_wb_cache()


def test_cache_can_be_disabled_by_ttl_zero(monkeypatch):
    """WB_CACHE_TTL=0 means every read goes upstream."""
    calls = {"n": 0}

    class FakeResponse:
        status_code = 200
        encoding = "utf-8"

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def aiter_bytes(self, chunk_size):
            yield b"{}"

    class FakeClient:
        def stream(self, method, url):
            calls["n"] += 1
            return FakeResponse()

    async def no_wait():
        return None

    async def scenario():
        monkeypatch.setattr(server, "_polite_wait", no_wait)
        monkeypatch.setattr(server, "_cache", TTLCache(ttl_s=0))
        url = "https://nocache.test/a"
        await server._safe_get_text(FakeClient(), url)
        await server._safe_get_text(FakeClient(), url)
        assert calls["n"] == 2

    asyncio.run(scenario())


def test_proxy_prefers_the_connector_specific_variable(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://generic:8080")
    monkeypatch.setattr(server._settings, "proxy", SecretStr("http://explicit:9090"))
    assert server._proxy() == "http://explicit:9090"


def test_proxy_falls_back_to_standard_variables(monkeypatch):
    monkeypatch.setattr(server._settings, "proxy", SecretStr(""))
    monkeypatch.delenv("WB_PROXY", raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "http://generic:8080")
    assert server._proxy() == "http://generic:8080"


def test_client_is_built_without_following_redirects():
    """WB answers some datacenter requests with a self-referential 307."""
    client = server._wb_client()
    assert client.follow_redirects is False


# ------------------------------------------------------------- wb_questions ----


def _questions_payload(count, items):
    return 200, json.dumps({"questions": items, "count": count, "err": None}), None


def _question(qid, text, answer_text=None, nm_id=5535526, name="покупатель"):
    raw = {
        "id": qid,
        "text": text,
        "createdDate": "2026-06-30T10:10:26.155795075Z",
        "nmId": nm_id,
        "wbUserDetails": {"name": name, "country": "ru"},
    }
    if answer_text is not None:
        raw["answer"] = {"text": answer_text, "createDate": "2026-07-01T09:00:00Z", "supplierId": 1}
    return raw


def _patch_questions(monkeypatch, responder):
    async def no_wait():
        return None

    monkeypatch.setattr(server, "_polite_wait", no_wait)
    monkeypatch.setattr(server, "_safe_get_text", responder)


def test_questions_returns_pairs_and_marks_answered(monkeypatch):
    async def responder(client, url):
        assert "imtId=1002173489" in url
        # take and skip are mandatory upstream; omitting either yields a silent empty.
        assert "take=30" in url and "skip=0" in url
        return _questions_payload(
            2,
            [
                _question("q1", "10 ампер или 16 ампер?", "Максимальный ток 10 А"),
                _question("q2", "есть ли гарантия?"),
            ],
        )

    async def scenario():
        _patch_questions(monkeypatch, responder)
        result = await server.wb_questions(imt_id=1002173489, limit=10)

        assert result.total_available == 2
        assert result.returned == 2
        assert result.answered_count == 1
        first, second = result.questions
        assert first.answered is True
        assert first.answer_text == "Максимальный ток 10 А"
        assert first.nm_id == 5535526
        assert second.answered is False
        assert second.answer_text == ""
        assert second.answer_date is None

    asyncio.run(scenario())


def test_questions_treats_null_questions_as_empty(monkeypatch):
    """A product nobody has asked about returns questions: null, not []."""

    async def responder(client, url):
        return 200, json.dumps({"questions": None, "count": 0, "err": None}), None

    async def scenario():
        _patch_questions(monkeypatch, responder)
        result = await server.wb_questions(imt_id=12027820)

        assert result.returned == 0
        assert result.total_available == 0
        assert result.has_more is False
        assert result.meta.healthy is True

    asyncio.run(scenario())


def test_questions_paginates_past_the_upstream_take_cap(monkeypatch):
    """take is capped at 30 upstream, so limit=45 must walk two pages."""
    seen_skips = []

    async def responder(client, url):
        skip = int(url.split("skip=")[1])
        seen_skips.append(skip)
        items = [_question(f"q{skip + i}", f"вопрос {skip + i}") for i in range(30)]
        return _questions_payload(70, items)

    async def scenario():
        _patch_questions(monkeypatch, responder)
        result = await server.wb_questions(imt_id=1, limit=45)

        assert seen_skips == [0, 30]
        assert result.returned == 45
        assert len({q.question_id for q in result.questions}) == 45
        assert result.has_more is True

    asyncio.run(scenario())


def test_questions_stops_at_a_short_page(monkeypatch):
    """A page smaller than the cap means the pool is exhausted."""
    calls = {"n": 0}

    async def responder(client, url):
        calls["n"] += 1
        return _questions_payload(5, [_question(f"q{i}", f"вопрос {i}") for i in range(5)])

    async def scenario():
        _patch_questions(monkeypatch, responder)
        result = await server.wb_questions(imt_id=1, limit=100)

        assert calls["n"] == 1, "a short page must not trigger another request"
        assert result.returned == 5
        assert result.has_more is False

    asyncio.run(scenario())


def test_questions_answered_only_keeps_filling_across_pages(monkeypatch):
    """Filtering after fetching must not silently shrink the caller's result."""

    async def responder(client, url):
        skip = int(url.split("skip=")[1])
        # Page 1 is mostly unanswered; the answers live on page 2.
        if skip == 0:
            items = [_question(f"a{i}", "без ответа") for i in range(29)]
            items.append(_question("answered-1", "с ответом", "да"))
        else:
            items = [_question(f"b{i}", "с ответом", "да") for i in range(30)]
        return _questions_payload(60, items)

    async def scenario():
        _patch_questions(monkeypatch, responder)
        result = await server.wb_questions(imt_id=1, limit=5, answered_only=True)

        assert result.returned == 5
        assert all(q.answered for q in result.questions)

    asyncio.run(scenario())


def test_questions_warns_when_nothing_is_answered_yet(monkeypatch):
    async def responder(client, url):
        return _questions_payload(3, [_question(f"q{i}", "без ответа") for i in range(3)])

    async def scenario():
        _patch_questions(monkeypatch, responder)
        result = await server.wb_questions(imt_id=1, limit=10, answered_only=True)

        assert result.returned == 0
        assert result.meta.healthy is False
        assert any("seller answer" in w for w in result.meta.warnings)

    asyncio.run(scenario())


def test_questions_collapses_newlines_in_answers(monkeypatch):
    """Seller answers contain literal newlines, which break single-line rendering."""

    async def responder(client, url):
        return _questions_payload(1, [_question("q1", "вопрос\nв две строки", "ответ\nв\tдве строки")])

    async def scenario():
        _patch_questions(monkeypatch, responder)
        result = await server.wb_questions(imt_id=1)

        question = result.questions[0]
        assert question.text == "вопрос в две строки"
        assert question.answer_text == "ответ в две строки"

    asyncio.run(scenario())


def test_questions_raises_drift_when_count_is_missing(monkeypatch):
    """A missing count means the contract changed; a zero count is legitimate."""

    async def responder(client, url):
        return 200, json.dumps({"questions": []}), None

    async def scenario():
        _patch_questions(monkeypatch, responder)
        with pytest.raises(ToolError) as excinfo:
            await server.wb_questions(imt_id=1)
        payload = _tool_error_payload(excinfo)
        assert payload["error"] == "parser_drift"

    asyncio.run(scenario())


def test_questions_raises_drift_when_questions_is_not_a_list(monkeypatch):
    async def responder(client, url):
        return 200, json.dumps({"questions": {"unexpected": "dict"}, "count": 1}), None

    async def scenario():
        _patch_questions(monkeypatch, responder)
        with pytest.raises(ToolError) as excinfo:
            await server.wb_questions(imt_id=1)
        assert _tool_error_payload(excinfo)["error"] == "parser_drift"

    asyncio.run(scenario())


def test_questions_surfaces_rate_limiting(monkeypatch):
    async def responder(client, url):
        return 429, "", None

    async def scenario():
        _patch_questions(monkeypatch, responder)
        with pytest.raises(ToolError) as excinfo:
            await server.wb_questions(imt_id=1)
        assert _tool_error_payload(excinfo)["error"] == "rate_limited"

    asyncio.run(scenario())


def test_questions_rejects_an_out_of_range_limit(monkeypatch):
    async def forbidden(client, url):
        raise AssertionError("validation must happen before any network call")

    async def scenario():
        _patch_questions(monkeypatch, forbidden)
        with pytest.raises(ToolError) as excinfo:
            await server.wb_questions(imt_id=1, limit=500)
        assert _tool_error_payload(excinfo)["error"] == "bad_request"

    asyncio.run(scenario())


def test_questions_uses_the_dedicated_host_not_a_feedbacks_mirror(monkeypatch):
    """feedbacks*.wb.ru answers any questions-ish path with a misleading empty stub."""
    seen = {}

    async def responder(client, url):
        seen["url"] = url
        return _questions_payload(0, None)

    async def scenario():
        _patch_questions(monkeypatch, responder)
        await server.wb_questions(imt_id=1)

        assert "questions.wildberries.ru" in seen["url"]
        assert "feedbacks" not in seen["url"]

    asyncio.run(scenario())


def test_questions_is_registered_as_a_tool():
    async def scenario():
        names = {tool.name for tool in await server.mcp.list_tools()}
        assert "wb_questions" in names
        # The v1.0.0 contract must remain intact alongside the addition.
        assert {
            "wb_search",
            "wb_card",
            "wb_root_info",
            "wb_reviews",
            "wb_seller",
            "wb_categories",
        } <= names
        assert "wb_selfcheck" not in names, "selfcheck moved out of the MCP surface (CLI doctor only)"

    asyncio.run(scenario())


# ------------------------------------------------- wb_category_products ----


def _catalog_payload(count=2, start=1000):
    products = [
        {
            "id": start + i,
            "name": f"товар {i}",
            "brand": "БРЕНД",
            "supplier": "продавец",
            "supplierId": 7,
            "reviewRating": 4.5,
            "feedbacks": 10,
            "totalQuantity": 5,
            "sizes": [{"price": {"product": 150000, "basic": 200000}}],
        }
        for i in range(count)
    ]
    return 200, json.dumps({"data": {"products": products}}), None


def test_category_products_lists_a_page(monkeypatch):
    seen = {}

    async def responder(client, url):
        seen["url"] = url
        return _catalog_payload(count=3)

    async def scenario():
        _patch_questions(monkeypatch, responder)
        result = await server.wb_category_products(shard="electronic58", query="cat=9845")

        assert "catalog.wb.ru/catalog/electronic58/v4/catalog" in seen["url"]
        assert "cat=9845" in seen["url"]
        assert "dest=" in seen["url"] and "appType=1" in seen["url"]
        assert result.count == 3
        assert result.shard == "electronic58"
        assert result.dest == server.WB_DEFAULT_DEST
        first = result.items[0]
        assert first.nm_id == 1000
        assert first.price_rub == 1500.0
        assert first.price_original_rub == 2000.0
        assert first.in_stock is True

    asyncio.run(scenario())


def test_category_products_refuses_the_blackhole_shard_without_a_request(monkeypatch):
    """An empty list would claim the category has no products, which is false."""

    async def forbidden(client, url):
        raise AssertionError("an unlistable category must not cost a request")

    async def scenario():
        _patch_questions(monkeypatch, forbidden)
        with pytest.raises(ToolError) as excinfo:
            await server.wb_category_products(shard="blackhole", query="cat=9455")
        payload = _tool_error_payload(excinfo)
        assert payload["error"] == "bad_request"
        assert "not directly listable" in payload["message"]
        # The message has to point somewhere useful, not just refuse.
        assert "wb_search" in payload["message"] or "wb_categories" in payload["message"]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "bad_query",
    [
        "cat=1&extra=2",  # smuggling a second parameter
        "../../etc/passwd",
        "cat=abc",  # non-numeric selector
        "cat=",  # empty value
        "",
    ],
)
def test_category_products_rejects_an_unsafe_selector(monkeypatch, bad_query):
    """The selector is appended to an outbound URL, so it is validated not trusted."""

    async def forbidden(client, url):
        raise AssertionError(f"{bad_query!r} must be rejected before any network call")

    async def scenario():
        _patch_questions(monkeypatch, forbidden)
        with pytest.raises(ToolError) as excinfo:
            await server.wb_category_products(shard="electronic58", query=bad_query)
        assert _tool_error_payload(excinfo)["error"] == "bad_request"

    asyncio.run(scenario())


@pytest.mark.parametrize("bad_shard", ["", "has spaces", "shard/../evil", "a"])
def test_category_products_rejects_an_unsafe_shard(monkeypatch, bad_shard):
    async def forbidden(client, url):
        raise AssertionError("must be rejected before any network call")

    async def scenario():
        _patch_questions(monkeypatch, forbidden)
        with pytest.raises(ToolError) as excinfo:
            await server.wb_category_products(shard=bad_shard, query="cat=9845")
        assert _tool_error_payload(excinfo)["error"] == "bad_request"

    asyncio.run(scenario())


def test_category_products_rejects_an_unknown_sort(monkeypatch):
    async def forbidden(client, url):
        raise AssertionError("must be rejected before any network call")

    async def scenario():
        _patch_questions(monkeypatch, forbidden)
        with pytest.raises(ToolError) as excinfo:
            await server.wb_category_products(shard="electronic58", query="cat=9845", sort="cheapest")
        assert _tool_error_payload(excinfo)["error"] == "bad_request"

    asyncio.run(scenario())


def test_category_products_maps_a_404_to_not_found(monkeypatch):
    """A real shard answering 404 means a stale selector, not a dead connector."""

    async def responder(client, url):
        return 404, "", None

    async def scenario():
        _patch_questions(monkeypatch, responder)
        with pytest.raises(ToolError) as excinfo:
            await server.wb_category_products(shard="electronic58", query="cat=9845")
        payload = _tool_error_payload(excinfo)
        assert payload["error"] == "not_found"
        assert "wb_categories" in payload["message"]

    asyncio.run(scenario())


def test_category_products_reports_has_more_on_a_full_page(monkeypatch):
    async def responder(client, url):
        return _catalog_payload(count=server.WB_CATEGORY_PAGE_SIZE)

    async def scenario():
        _patch_questions(monkeypatch, responder)
        result = await server.wb_category_products(shard="electronic58", query="cat=9845")
        assert result.count == server.WB_CATEGORY_PAGE_SIZE
        assert result.has_more is True

    asyncio.run(scenario())


def test_category_products_reports_no_more_on_a_short_page(monkeypatch):
    async def responder(client, url):
        return _catalog_payload(count=7)

    async def scenario():
        _patch_questions(monkeypatch, responder)
        result = await server.wb_category_products(shard="electronic58", query="cat=9845")
        assert result.has_more is False

    asyncio.run(scenario())


def test_category_products_honours_an_explicit_region(monkeypatch):
    seen = {}

    async def responder(client, url):
        seen["url"] = url
        return _catalog_payload()

    async def scenario():
        _patch_questions(monkeypatch, responder)
        result = await server.wb_category_products(shard="electronic58", query="cat=9845", dest="-1123300")
        assert "dest=-1123300" in seen["url"]
        assert result.dest == "-1123300"

    asyncio.run(scenario())


def test_category_products_raises_drift_on_an_unexpected_payload(monkeypatch):
    async def responder(client, url):
        return 200, json.dumps({"data": {"products": "not a list"}}), None

    async def scenario():
        _patch_questions(monkeypatch, responder)
        with pytest.raises(ToolError) as excinfo:
            await server.wb_category_products(shard="electronic58", query="cat=9845")
        assert _tool_error_payload(excinfo)["error"] == "parser_drift"

    asyncio.run(scenario())


def test_category_products_treats_cloudflare_html_as_transport_down(monkeypatch):
    async def responder(client, url):
        return 200, "<html><body>Attention Required</body></html>", None

    async def scenario():
        _patch_questions(monkeypatch, responder)
        with pytest.raises(ToolError) as excinfo:
            await server.wb_category_products(shard="electronic58", query="cat=9845")
        assert _tool_error_payload(excinfo)["error"] == "transport_down"

    asyncio.run(scenario())


def test_category_item_shape_matches_wb_card(monkeypatch):
    """A category walk and a text search must be directly comparable."""

    async def responder(client, url):
        return _catalog_payload(count=1)

    async def scenario():
        _patch_questions(monkeypatch, responder)
        result = await server.wb_category_products(shard="electronic58", query="cat=9845")
        assert set(result.items[0].model_dump()) == set(server.WbCardItem().model_dump())

    asyncio.run(scenario())


def test_card_item_dict_never_calls_an_unpriced_listing_in_stock():
    """A quantity with no price is unsellable; calling it available would rank it cheapest."""
    mapped = server._card_item_dict({"id": 1, "totalQuantity": 10, "sizes": [{"price": {}}]})
    assert mapped["price_rub"] is None
    assert mapped["in_stock"] is False


def test_category_products_is_registered_and_v1_tools_are_intact():
    async def scenario():
        names = {tool.name for tool in await server.mcp.list_tools()}
        assert "wb_category_products" in names
        assert {
            "wb_search",
            "wb_card",
            "wb_root_info",
            "wb_reviews",
            "wb_seller",
            "wb_categories",
        } <= names
        assert "wb_selfcheck" not in names, "selfcheck moved out of the MCP surface (CLI doctor only)"

    asyncio.run(scenario())


# ---------------------------------------------------------------- stock honesty ----


def test_missing_quantity_is_flagged_rather_than_read_as_out_of_stock():
    """in_stock=False is ambiguous, so an unreported quantity must be visible.

    WbCardItem.in_stock stays a plain bool for wire-compatibility with 1.1.0,
    which means "WB did not report a quantity" and "WB reports zero left"
    collapse to the same False. Without this warning a caller cannot tell the
    two apart and will skip a product that may well be available.
    """
    items = [
        {"nm_id": 1, "name": "Товар", "price_rub": 100.0, "total_quantity": None, "in_stock": False},
        {"nm_id": 2, "name": "Товар", "price_rub": 200.0, "total_quantity": None, "in_stock": False},
    ]

    warnings = server._aggregate_offer_warnings(items)

    assert any(w.startswith("stock_unknown") for w in warnings), warnings


def test_known_quantities_produce_no_stock_warning():
    items = [
        {"nm_id": 1, "name": "Товар", "price_rub": 100.0, "total_quantity": 5, "in_stock": True},
        {"nm_id": 2, "name": "Товар", "price_rub": 200.0, "total_quantity": 0, "in_stock": False},
    ]

    warnings = server._aggregate_offer_warnings(items)

    assert not any(w.startswith("stock_unknown") for w in warnings), warnings


# --- WB's TLS-fingerprint gate ------------------------------------------------
#
# card.wb.ru, search.wb.ru and catalog.wb.ru answer httpx's handshake with a 403
# HTML page while serving curl_cffi a 200 for the identical URL. These pin which
# hosts take which transport, because getting the split wrong is silent: a gated
# host on httpx makes wb_card fail outright and wb_search degrade to the stale
# legacy ids, which look like an answer.

_GATED_URLS = {
    "card": "https://card.wb.ru/cards/v4/detail?appType=1&curr=rub&dest=-1257786&locale=ru&nm=5535522",
    "search": "https://search.wb.ru/exactmatch/ru/common/v9/search?appType=1&query=x&resultset=catalog",
    "catalog": "https://catalog.wb.ru/catalog/electronic17/v4/catalog?appType=1&subject=515",
}

_UNGATED_URLS = {
    # Same apex as the gated hosts and deliberately NOT impersonated: the split is
    # a host list, not a suffix rule, and this is the case that proves it.
    "feedbacks": "https://feedbacks2.wb.ru/feedbacks/v2/1002173489",
    "search_goods": "https://search-goods.wildberries.ru/search?query=x&dest=-1257786",
    "basket": "https://basket-01.wbbasket.ru/vol55/part5535/5535522/info/ru/card.json",
}


@pytest.mark.parametrize("url", sorted(_GATED_URLS.values()))
def test_gated_hosts_read_through_the_impersonated_transport(monkeypatch, url):
    seen = []

    async def fake_impersonated(target):
        seen.append(target)
        return 200, '{"products": []}', None

    async def forbidden_budgeted(*args, **kwargs):
        raise AssertionError("a gated host must not use the default client")

    async def scenario():
        _clear_wb_cache()
        monkeypatch.setattr(server, "_impersonated_get_text", fake_impersonated)
        monkeypatch.setattr(server, "get_text_budgeted", forbidden_budgeted)
        status, text, err = await server._safe_get_text(object(), url)
        assert (status, text, err) == (200, '{"products": []}', None)
        assert seen == [url]

    asyncio.run(scenario())
    _clear_wb_cache()


@pytest.mark.parametrize("url", sorted(_UNGATED_URLS.values()))
def test_ungated_hosts_keep_the_budgeted_transport(monkeypatch, url):
    seen = []

    async def fake_budgeted(client, target, **kwargs):
        seen.append(target)
        return 200, "[]", None

    async def forbidden_impersonation(target):
        raise AssertionError("an ungated host must keep the retry/budget path")

    async def scenario():
        _clear_wb_cache()
        monkeypatch.setattr(server, "get_text_budgeted", fake_budgeted)
        monkeypatch.setattr(server, "_impersonated_get_text", forbidden_impersonation)
        status, text, err = await server._safe_get_text(object(), url)
        assert (status, text, err) == (200, "[]", None)
        assert seen == [url]

    asyncio.run(scenario())
    _clear_wb_cache()


class _FakeCurlResponse:
    """A curl_cffi response as the streaming reader sees it."""

    def __init__(self, status_code: int, body: bytes, content_type: str = "application/json") -> None:
        self.status_code = status_code
        self.headers = {"content-type": content_type}
        self._body = body

    def iter_content(self, chunk_size: int = 0):
        return [self._body]


def test_impersonated_refusal_stays_a_transport_error(monkeypatch):
    """A refusal through the impersonated path is still a block, never drift."""

    async def no_wait():
        return None

    async def scenario():
        _clear_wb_cache()
        body = b"<html><title>403 Forbidden</title><hr><center>Angie</center></html>"
        monkeypatch.setattr(
            server,
            "curl_requests",
            SimpleNamespace(get=lambda url, **kw: _FakeCurlResponse(403, body, "text/html")),
        )

        # Both transports are stubbed, because the gated hosts now fall back:
        # without this the fallback would make a real request.
        async def fake_budgeted(client, target, **kwargs):
            return 403, body.decode(), None

        monkeypatch.setattr(server, "get_text_budgeted", fake_budgeted)
        monkeypatch.setattr(server, "_polite_wait", no_wait)
        # The API verdict itself is under test, not the page fallback.
        monkeypatch.setattr(server._settings, "dom_fallback", False)
        with pytest.raises(ToolError) as excinfo:
            await server.wb_card([5535522])
        payload = _tool_error_payload(excinfo)
        assert payload["error"] == "transport_down"

    asyncio.run(scenario())
    _clear_wb_cache()


def test_impersonated_timeout_uses_the_shared_error_vocabulary(monkeypatch):
    def slow_get(url, **kwargs):
        time.sleep(5)
        raise AssertionError("unreachable: the wall clock should fire first")

    async def scenario():
        _clear_wb_cache()
        monkeypatch.setattr(server, "curl_requests", SimpleNamespace(get=slow_get))
        monkeypatch.setattr(server, "WB_WALL_TIMEOUT", 0.01)
        status, text, err = await server._impersonated_get_text(_GATED_URLS["card"])
        assert (status, text) == (0, None)
        assert err.startswith("timeout:")

    asyncio.run(scenario())
    _clear_wb_cache()


def test_impersonated_body_cap_refuses_an_oversized_payload(monkeypatch):
    """A body past the cap must be refused, and the reader must stop there.

    ``pulled`` is the point of this test: if the reader materialised the whole
    body first and compared lengths afterwards, every chunk would be pulled and
    the cap would bound nothing.
    """
    pulled: list[int] = []

    class Grower(_FakeCurlResponse):
        def iter_content(self, chunk_size: int = 0):
            for index in range(64):
                pulled.append(index)
                yield b"x" * 1024

    async def scenario():
        _clear_wb_cache()
        monkeypatch.setattr(server, "curl_requests", SimpleNamespace(get=lambda url, **kw: Grower(200, b"")))
        monkeypatch.setattr(server, "MAX_BODY_BYTES", 4096)
        status, text, err = await server._impersonated_get_text(_GATED_URLS["card"])
        assert status == 200
        assert text is None
        assert "exceeded" in err
        assert len(pulled) <= 6, f"the reader drained the body instead of stopping at the cap ({len(pulled)} chunks)"

    asyncio.run(scenario())
    _clear_wb_cache()


# ------------------------------------------- refusal accounting and the canary ----

_MARKER_REFUSAL_STREAK = "5 refusals in a row"


class _RecordingPacer:
    """Stands in for the real Pacer so a test can see what it was told."""

    def __init__(self, hint: str = "") -> None:
        self.events: list[str] = []
        self._hint = hint

    def record_refusal(self) -> None:
        self.events.append("refusal")

    def record_success(self) -> None:
        self.events.append("success")

    def rotation_hint(self) -> str:
        return self._hint

    async def wait(self, min_gap: float | None = None) -> None:
        return None


@pytest.mark.parametrize(
    ("status", "expected"),
    [(401, "refusal"), (403, "refusal"), (429, "refusal"), (200, "success"), (500, None)],
)
def test_refusals_reach_the_pacer_and_other_statuses_do_not(monkeypatch, status, expected):
    """The pacer is told about refusals — and only about refusals.

    Nothing in this connector used to call ``record_refusal``, so the longer
    post-refusal gap and the rotation hint could never fire for the one source
    that answers 403.
    """
    pacer = _RecordingPacer()

    async def fake_budgeted(client, target, **kwargs):
        return status, "body", None

    async def scenario():
        _clear_wb_cache()
        monkeypatch.setattr(server, "get_text_budgeted", fake_budgeted)
        monkeypatch.setattr(server, "_pacer", pacer)
        await server._safe_get_text(object(), _UNGATED_URLS["feedbacks"])
        assert (pacer.events or [None])[-1] == expected

    asyncio.run(scenario())
    _clear_wb_cache()


def test_a_transient_fault_is_not_counted_as_a_refusal(monkeypatch):
    """A timeout is our problem or the network's, not a signal to slow down."""
    pacer = _RecordingPacer()

    async def fake_budgeted(client, target, **kwargs):
        return 0, None, "timeout: no response within 15s"

    async def scenario():
        _clear_wb_cache()
        monkeypatch.setattr(server, "get_text_budgeted", fake_budgeted)
        monkeypatch.setattr(server, "_pacer", pacer)
        await server._safe_get_text(object(), _UNGATED_URLS["feedbacks"])
        assert pacer.events == []

    asyncio.run(scenario())
    _clear_wb_cache()


def test_a_refusal_streak_reaches_the_operator(monkeypatch):
    """Once refusals stop looking like bad luck, the error must say so.

    ``_safe_get_text`` is stubbed rather than the transport beneath it: ``card.wb.ru``
    is an impersonated host, so stubbing only ``get_text_budgeted`` would let this
    test make a real request.
    """
    pacer = _RecordingPacer(hint=f"{_MARKER_REFUSAL_STREAK} — this is a standing block, not a blip.")

    async def no_wait():
        return None

    async def fake_safe_get_text(client, url):
        return 403, "<html>blocked</html>", None

    async def scenario():
        _clear_wb_cache()
        monkeypatch.setattr(server, "_safe_get_text", fake_safe_get_text)
        monkeypatch.setattr(server, "_pacer", pacer)
        monkeypatch.setattr(server, "_polite_wait", no_wait)
        monkeypatch.setattr(server._settings, "dom_fallback", False)
        with pytest.raises(ToolError) as excinfo:
            await server.wb_card([5535522])
        payload = _tool_error_payload(excinfo)
        assert _MARKER_REFUSAL_STREAK in payload["message"]

    asyncio.run(scenario())
    _clear_wb_cache()


def _healthy_selfcheck_responder(v9_response):
    """Every canary probe healthy except v9, which answers with ``v9_response``."""

    async def responder(client, url):
        if "card.wb.ru" in url:
            return (
                200,
                json.dumps(
                    {
                        "products": [
                            {
                                "id": server._SELFCHECK_NM,
                                "name": "x",
                                "sizes": [{"price": {"product": 10000, "basic": 12000}}],
                                "reviewRating": 4.5,
                                "feedbacks": 1,
                                "totalQuantity": 1,
                            }
                        ]
                    }
                ),
                None,
            )
        if "feedbacks2.wb.ru" in url:
            return 200, json.dumps({"feedbacks": [{"text": "ok", "productValuation": 5}]}), None
        if "search-goods.wildberries.ru" in url:
            return 200, json.dumps([server._SELFCHECK_NM]), None
        if "search.wb.ru" in url:
            return v9_response
        if "wbbasket.ru" in url:
            return 200, json.dumps({"imt_id": server._SELFCHECK_IMT}), None
        return 500, "", "unexpected url"

    return responder


@pytest.mark.parametrize(
    ("v9_response", "expected_state"),
    [
        ((403, "", None), "inconclusive"),
        ((429, "", None), "inconclusive"),
        ((0, None, "timeout: no response within 15s"), "inconclusive"),
        ((200, "not json", None), "drift"),
        ((200, json.dumps({"products": []}), None), "drift"),
        ((200, json.dumps({"products": [{"name": "x"}]}), None), "drift"),
        # R-SHAPE-DRIFT-WARNING (2026-11-01): a v9 product without its name and
        # totalQuantity families is structural drift, so this once-healthy
        # minimal product is now drift; the realistic product below is healthy.
        ((200, json.dumps({"products": [{"id": 1, "salePriceU": 1000}]}), None), "drift"),
        (
            (
                200,
                json.dumps({"products": [{"id": 1, "name": "x", "salePriceU": 1000, "totalQuantity": 3}]}),
                None,
            ),
            "healthy",
        ),
    ],
)
def test_the_canary_sees_the_primary_search_path(monkeypatch, v9_response, expected_state):
    """A refused v9 must show up: the fallback used to answer in its place.

    When v9 was refused, wb_search fell through to the legacy id list and
    returned unrelated products with prices attached, while this canary stayed
    green because its other probe reads search-goods and never touched v9.
    A product that lost a whole parser-critical key family is drift, not a
    healthy answer (R-SHAPE-DRIFT-WARNING).
    """

    async def no_wait():
        return None

    async def scenario():
        monkeypatch.setattr(server, "_safe_get_text", _healthy_selfcheck_responder(v9_response))
        monkeypatch.setattr(server, "_polite_wait", no_wait)
        data = (await server.wb_selfcheck()).model_dump()
        assert data["checks"]["search_v9"]["state"] == expected_state
        return data

    data = asyncio.run(scenario())
    if expected_state == "inconclusive" and v9_response[0] in (401, 403, 429):
        notes = " ".join(data["checks"]["search_v9"]["notes"])
        assert "primary search path" in notes, "an operator must be able to see WHICH path was refused"


def _canary_search_v9(monkeypatch, v9_body: dict) -> dict:
    async def no_wait():
        return None

    async def scenario():
        monkeypatch.setattr(server, "_safe_get_text", _healthy_selfcheck_responder((200, json.dumps(v9_body), None)))
        monkeypatch.setattr(server, "_polite_wait", no_wait)
        return (await server.wb_selfcheck()).model_dump()["checks"]["search_v9"]

    return asyncio.run(scenario())


def _live_v9() -> dict:
    return json.loads((Path(__file__).parent / "fixtures" / "search_v9_live.json").read_text(encoding="utf-8"))


@pytest.mark.req("R-SELFCHECK-GATES-PRICE")
def test_the_canary_counts_prices_the_way_the_search_tool_reads_them(monkeypatch):
    """The captured v9 page keeps prices in sizes[].price; all three are priced."""
    check = _canary_search_v9(monkeypatch, _live_v9())
    assert check["state"] == "healthy"
    assert check["priced"] == 3


@pytest.mark.req("R-SELFCHECK-GATES-PRICE")
def test_the_canary_is_drift_when_identified_products_carry_no_price(monkeypatch):
    body = _live_v9()
    # The price family stays (so this is not shape drift); every value is unreadable.
    for product in body["products"]:
        for size in product.get("sizes") or []:
            size["price"] = dict.fromkeys(size["price"], 0)
    check = _canary_search_v9(monkeypatch, body)
    assert check["state"] == "drift"
    assert check["reason"] == "no_prices"


@pytest.mark.req("R-SELFCHECK-GATES-PRICE")
def test_the_canary_is_drift_when_two_identified_products_carry_no_price(monkeypatch):
    """Even a short listing must not certify prices the search tool cannot read."""
    body = _live_v9()
    body["products"] = body["products"][:2]
    assert len(body["products"]) == 2
    for product in body["products"]:
        for size in product.get("sizes") or []:
            size["price"] = dict.fromkeys(size["price"], 0)
    check = _canary_search_v9(monkeypatch, body)
    assert check["recovered_ids"] == 2
    assert check["priced"] == 0
    assert check["state"] == "drift"
    assert check["reason"] == "no_prices"


def test_an_edge_wall_is_not_a_success_and_is_not_cached(monkeypatch):
    """A wall served with HTTP 200 is a refusal, and must never reach the cache.

    A cached wall would keep failing for the whole TTL — the failure mode the
    cache's own docstring names — and the pacer would never hear about the block.
    """
    pacer = _RecordingPacer()

    async def fake_budgeted(client, target, **kwargs):
        return 200, "<html><title>blocked</title><center>Angie</center></html>", None

    async def scenario():
        _clear_wb_cache()
        monkeypatch.setattr(server, "get_text_budgeted", fake_budgeted)
        monkeypatch.setattr(server, "_pacer", pacer)
        url = _UNGATED_URLS["feedbacks"]
        status, _text, _err = await server._safe_get_text(object(), url)
        assert status == 200, "the status is passed through untouched"
        assert pacer.events == ["refusal"], "a wall is a refusal, not a success"
        assert server._cache.get(url) is None, "a wall must not be cached"

    asyncio.run(scenario())
    _clear_wb_cache()


@pytest.mark.parametrize(
    ("impersonated_result", "budgeted_result", "expected"),
    [
        # impersonation produced no status at all -> the fallback answers
        ((0, None, "timeout: no response within 15.0s"), (200, "body", None), (200, "body", None)),
        # impersonation got a wall page with HTTP 200 -> not a read, fall back
        ((200, "<html>wall</html>", None), (200, "body", None), (200, "body", None)),
        # impersonation got a real status, the fallback got nothing -> keep the status
        ((403, "<html>wall</html>", None), (0, None, "timeout: x"), (403, "<html>wall</html>", None)),
        # both refused -> the refusal is reported, not swallowed
        ((403, "<html>wall</html>", None), (403, "<html>wall</html>", None), (403, "<html>wall</html>", None)),
    ],
)
def test_a_gated_host_falls_back_when_impersonation_fails(monkeypatch, impersonated_result, budgeted_result, expected):
    """Preferring impersonation must not mean depending on it.

    Measured on 2026-09-21: from one address the impersonated path timed out on
    the primary search endpoint while the shared client answered it with 130 KB,
    and from the next address card.wb.ru refused both. A host list cannot encode
    that, so the gated hosts try impersonation and then fall back once.
    """

    async def fake_impersonated(url):
        return impersonated_result

    async def fake_budgeted(client, target, **kwargs):
        return budgeted_result

    async def scenario():
        _clear_wb_cache()
        monkeypatch.setattr(server, "_impersonated_get_text", fake_impersonated)
        monkeypatch.setattr(server, "get_text_budgeted", fake_budgeted)
        result = await server._safe_get_text(object(), _GATED_URLS["card"])
        assert result == expected

    asyncio.run(scenario())
    _clear_wb_cache()


def test_a_canary_probe_cannot_be_answered_from_its_own_cache(monkeypatch):
    """`search_v9: healthy` must describe a read that just happened.

    Every probe uses a fixed URL, and a cached 200 was observed satisfying a probe
    while a live request to the same endpoint was timing out.
    """
    calls: list[str] = []

    async def fake_safe_get_text(client, url):
        calls.append(url)
        return 200, "live body", None

    async def scenario():
        _clear_wb_cache()
        monkeypatch.setattr(server, "_safe_get_text", fake_safe_get_text)
        url = _GATED_URLS["card"]
        server._cache.set(url, (200, "stale body", None))
        _status, text, _err = await server._fresh_get_text(object(), url)
        assert text == "live body", "the probe was answered from the cache"
        assert calls == [url]

    asyncio.run(scenario())
    _clear_wb_cache()
