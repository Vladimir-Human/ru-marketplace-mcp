"""Offline parser, server, cache, security and selfcheck tests for Uteka (uteka.ru)."""

from __future__ import annotations

import json
import pathlib
from typing import Any

import httpx
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from mcp_core.cache import TTLCache
from mcp_core.transport.http_tier import RateLimiter
from uteka_connector import parser, server

FIXTURES = pathlib.Path(__file__).resolve().parent / "fixtures"


def _read(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


@pytest.fixture(autouse=True)
def _reset_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "_cache", TTLCache(ttl_s=120.0, max_entries=64))
    monkeypatch.setattr(server, "_limiter", RateLimiter(min_gap_s=0.0))


# ---------------------------------------------------------------------------
# Pure parser tests on real captured fixtures
# ---------------------------------------------------------------------------


@pytest.mark.req("R-UTEKA-CONNECTOR.prices")
def test_parse_search_captured_ibuprofen400_preserves_aggregator_and_dosage() -> None:
    items, total, min_all, max_all, warnings = parser.parse_search_html(_read("search_ibuprofen400_live.html"))
    assert warnings == []
    assert total == 76
    assert min_all == 53.0
    assert max_all == 682.0
    assert len(items) == 4

    first = items[0]
    assert first.product_id == "381556"
    assert first.slug == "ibuprofen-381556"
    assert "400 мг" in first.title and "20" in first.title
    assert first.dosage == "400 мг"
    assert first.pack_count == 20
    assert first.active_substance == "Ибупрофен"
    assert first.manufacturer == "Озон Фарм/Атолл"
    assert first.country == "Россия"
    assert first.prescription_required is False
    # Honest aggregator invariant: multi-pharmacy search rows NEVER set price_rub!
    assert first.price_rub is None
    assert first.min_price_rub == 61.0
    assert first.max_price_rub == 162.0
    assert first.avg_price_rub == 149.0
    assert first.pharmacy_count == 7566
    assert first.in_stock is True
    assert first.rating == 3.8
    assert first.review_count == 8
    assert first.url == "https://uteka.ru/product/ibuprofen-381556/"

    # Pack counts & combo dosages must not be conflated
    assert items[1].product_id == "414586"
    assert items[1].pack_count == 50
    assert items[1].min_price_rub == 173.0
    assert items[2].product_id == "435045"
    assert items[2].dosage == "400 мг+325 мг"
    assert items[2].pack_count == 10
    assert items[2].active_substance == "Ибупрофен + Парацетамол"


@pytest.mark.req("R-UTEKA-CONNECTOR.prices")
def test_parse_search_empty_fixture_returns_zero_items() -> None:
    items, total, _min_all, _max_all, warnings = parser.parse_search_html(_read("search_empty_live.html"))
    assert items == []
    assert total == 0
    assert warnings == []


@pytest.mark.req("R-UTEKA-CONNECTOR.prices")
def test_parse_card_captured_separates_chain_range_from_single_pharmacy_price() -> None:
    card, warnings = parser.parse_card_html(_read("card_ibuprofen_381556_live.html"), offers_limit=10)
    assert warnings == []
    assert card.product_id == "381556"
    assert card.dosage == "400 мг"
    assert card.pack_count == 20
    assert card.active_substance == "Ибупрофен"
    assert card.manufacturer == "Озон Фарм/Атолл"
    assert card.prescription_required is False
    assert card.min_price_rub == 61.0
    assert card.max_price_rub == 162.0
    assert card.avg_price_rub == 149.0
    assert card.cheapest_chain == "Сердце Столицы"
    assert len(card.partner_offers) == 5

    # Multi-branch chain ('Сердце Столицы': 26 pharmacies, hasOtherPrices=True) -> min_price_rub=61, price_rub=None!
    cheapest_partner = card.partner_offers[0]
    assert cheapest_partner.pharmacy_chain == "Сердце Столицы"
    assert cheapest_partner.min_price_rub == 61.0
    assert cheapest_partner.has_other_prices is True
    assert cheapest_partner.pharmacy_count == 26
    assert cheapest_partner.price_rub is None

    # Fixed single-pharmacy chain ('Живика': 1 pharmacy, hasOtherPrices=False) -> concrete price_rub=98.0!
    zhivika = next(p for p in card.partner_offers if p.pharmacy_chain == "Живика")
    assert zhivika.min_price_rub == 98.0
    assert zhivika.price_rub == 98.0
    assert zhivika.has_other_prices is False
    assert zhivika.pharmacy_count == 1
    assert card.price_rub == 98.0
    assert card.concrete_offer_chain == "Живика"


@pytest.mark.req("R-NO-FABRICATION")
def test_parse_search_zero_or_oos_prices_become_none() -> None:
    html = (
        _read("search_ibuprofen400_live.html")
        .replace(", 61,", ", 0,")
        .replace(", 162,", ", 0,")
        .replace(", 149,", ", 0,")
    )
    # Zero prices must never become 0.0
    items, _total, _mn, _mx, _warns = parser.parse_search_html(html)
    assert items[0].min_price_rub is None
    assert items[0].max_price_rub is None
    assert items[0].avg_price_rub is None
    assert items[0].price_rub is None


@pytest.mark.req("R-UTEKA-CONNECTOR.isolation")
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("381556", ("id", "381556")),
        ("https://uteka.ru/product/ibuprofen-381556/", ("slug", "ibuprofen-381556")),
        ("https://www.uteka.ru/product/ibuprofen-381556", ("slug", "ibuprofen-381556")),
        ("uteka.ru/product/381556/", ("id", "381556")),
        ("0", None),
        ("00381556", None),
        ("https://example.com/product/ibuprofen-381556/", None),
        ("https://uteka.ru@example.com/product/ibuprofen-381556/", None),
        ("http://127.0.0.1:9222/json/version", None),
        ("file:///c:/windows/win.ini", None),
        ("https://uteka.ru/product/../cart/", None),
        ("https://uteka.ru/search/?query=test", None),
    ],
)
def test_parse_product_input_validation(raw: str, expected: tuple[str, str] | None) -> None:
    assert parser.parse_product_input(raw) == expected


# ---------------------------------------------------------------------------
# MCP surface, annotations, guide pointers, transport errors, cache & selfcheck
# ---------------------------------------------------------------------------


@pytest.mark.req("R-TOOL-SCHEMA")
async def test_mcp_tool_surface_annotations_and_guides() -> None:
    async with Client(server.mcp) as client:
        tools = await client.list_tools()
    names = {t.name for t in tools}
    assert names == {"uteka_search", "uteka_card"}
    assert "uteka_selfcheck" not in names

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
        assert f"Full field list and error codes: `guide://uteka/{tool.name}`." in desc


@pytest.mark.req("R-UTEKA-CONNECTOR.isolation")
async def test_search_passes_zero_based_page_and_caches_healthy(monkeypatch: pytest.MonkeyPatch) -> None:
    fx = _read("search_ibuprofen400_live.html")
    calls: list[dict[str, Any]] = []

    async def fake_raw(url: str, *, params: dict[str, Any] | None = None, label: str = "") -> tuple[int, str, str]:
        calls.append({"url": url, "params": params})
        return 200, fx, ""

    monkeypatch.setattr(server, "_request_raw", fake_raw)
    res1 = await server.uteka_search(query="ибупрофен 400", page=1, limit=10)
    res2 = await server.uteka_search(query="ибупрофен 400", page=1, limit=10)
    assert res1.count == 4 and res1.meta.healthy is True
    assert res2.count == 4
    assert len(calls) == 1  # cached!
    assert "page" not in (calls[0]["params"] or {})

    # Page 2 -> upstream 0-based page=1
    await server.uteka_search(query="ибупрофен 400", page=2, limit=10)
    assert calls[1]["params"] == {"query": "ибупрофен 400", "page": 1}


@pytest.mark.req("R-UTEKA-CONNECTOR.isolation")
async def test_card_follows_single_same_host_redirect_and_rejects_offhost(monkeypatch: pytest.MonkeyPatch) -> None:
    card_fx = _read("card_ibuprofen_381556_live.html")
    seen: list[str] = []

    async def fake_raw(url: str, *, params: dict[str, Any] | None = None, label: str = "") -> tuple[int, str, str]:
        seen.append(url)
        if url == "https://uteka.ru/product/381556/":
            return 301, "", "/product/ibuprofen-381556/"
        if url == "https://uteka.ru/product/ibuprofen-381556/":
            return 200, card_fx, ""
        raise AssertionError(f"unexpected url {url}")

    monkeypatch.setattr(server, "_request_raw", fake_raw)
    card = await server.uteka_card(product_id_or_url="381556")
    assert card.product_id == "381556"
    assert card.min_price_rub == 61.0
    assert seen == ["https://uteka.ru/product/381556/", "https://uteka.ru/product/ibuprofen-381556/"]

    # Off-host redirect must fail as transport_down
    monkeypatch.setattr(server, "_cache", TTLCache(ttl_s=120.0, max_entries=64))

    async def evil_redirect(url: str, *, params: dict[str, Any] | None = None, label: str = "") -> tuple[int, str, str]:
        return 301, "", "https://evil.example/product/ibuprofen-381556/"

    monkeypatch.setattr(server, "_request_raw", evil_redirect)
    with pytest.raises(ToolError) as exc:
        await server.uteka_card(product_id_or_url="381556")
    assert json.loads(str(exc.value))["error"] == "transport_down"


@pytest.mark.req("R-CACHE-VALIDATED")
async def test_unhealthy_or_drift_response_never_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    good = _read("search_ibuprofen400_live.html")
    n = 0

    async def flaky_raw(*args: Any, **kwargs: Any) -> tuple[int, str, str]:
        nonlocal n
        n += 1
        if n == 1:
            return 200, "<html><body>broken</body></html>", ""
        return 200, good, ""

    monkeypatch.setattr(server, "_request_raw", flaky_raw)
    with pytest.raises(ToolError) as exc:
        await server.uteka_search(query="ибупрофен 400")
    assert json.loads(str(exc.value))["error"] == "parser_drift"
    assert len(server._cache) == 0

    res = await server.uteka_search(query="ибупрофен 400")
    assert res.meta.healthy is True
    assert len(server._cache) == 1
    assert n == 2


@pytest.mark.req("R-ERRORS")
async def test_timeout_mapped_to_timeout_not_transport_down(monkeypatch: pytest.MonkeyPatch) -> None:
    class _TimeoutClient:
        async def __aenter__(self) -> _TimeoutClient:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        def build_request(self, method: str, url: str, params: Any = None) -> httpx.Request:
            return httpx.Request(method, url, params=params)

        async def send(self, request: httpx.Request, stream: bool = False) -> httpx.Response:
            raise httpx.ReadTimeout("timed out", request=request)

    monkeypatch.setattr(server, "build_client", lambda **kw: _TimeoutClient())
    monkeypatch.setattr(server._settings, "net_retries", 0)
    with pytest.raises(ToolError) as exc:
        await server.uteka_search(query="ибупрофен 400")
    assert json.loads(str(exc.value))["error"] == "timeout"


@pytest.mark.req("R-SELFCHECK-GATES-PRICE")
async def test_selfcheck_bypasses_cache_and_gates_on_prices(monkeypatch: pytest.MonkeyPatch) -> None:
    search_fx = _read("search_ibuprofen400_live.html")
    card_fx = _read("card_ibuprofen_381556_live.html")
    calls = 0

    async def fake_raw(url: str, *, params: dict[str, Any] | None = None, label: str = "") -> tuple[int, str, str]:
        nonlocal calls
        calls += 1
        if "/search/" in url:
            return 200, search_fx, ""
        return 200, card_fx, ""

    monkeypatch.setattr(server, "_request_raw", fake_raw)
    r1 = await server.uteka_selfcheck()
    assert r1.status == "success"
    assert r1.checks["search"].state == "healthy"
    assert r1.checks["card"].state == "healthy"
    assert len(server._cache) == 0  # uncached!
    r2 = await server.uteka_selfcheck()
    assert r2.status == "success"
    assert calls == 4  # both runs hit transport

    # Priceless search must fail selfcheck as drift_detected(no_prices)!
    stripped = (
        search_fx.replace(", 61,", ", 0,").replace(", 173,", ", 0,").replace(", 139,", ", 0,").replace(", 114,", ", 0,")
    )

    async def priceless_raw(url: str, *, params: dict[str, Any] | None = None, label: str = "") -> tuple[int, str, str]:
        return 200, stripped, ""

    monkeypatch.setattr(server, "_request_raw", priceless_raw)
    r3 = await server.uteka_selfcheck()
    assert r3.status == "drift_detected"
    assert r3.checks["search"].state == "drift"
    assert r3.checks["search"].reason == "no_prices"


@pytest.mark.req("R-UTEKA-CONNECTOR.prices")
def test_decode_nuxt_devalue_preserves_booleans_without_int_index_collision() -> None:
    """Bool values must never be dereferenced as integer indices 0/1 or collide in cache."""
    assert parser.decode_nuxt_devalue([{"flag": True, "off": False}, "X"]) == {"flag": True, "off": False}
    assert parser.decode_nuxt_devalue([{"items": 1}, [True, False]]) == {"items": [True, False]}


@pytest.mark.req("R-UTEKA-CONNECTOR.isolation")
async def test_429_forwards_retry_after_and_records_default_cooldown(monkeypatch: pytest.MonkeyPatch) -> None:
    from mcp_core.pacing import host_cooldowns

    host_cooldowns().clear("uteka.ru")
    calls = 0

    def _make_client(headers: dict[str, str]):
        class _Client429:
            async def __aenter__(self) -> _Client429:
                return self

            async def __aexit__(self, *args: Any) -> None:
                return None

            def build_request(self, method: str, url: str, params: Any = None) -> httpx.Request:
                return httpx.Request(method, url, params=params)

            async def send(self, request: httpx.Request, stream: bool = False) -> httpx.Response:
                nonlocal calls
                calls += 1
                return httpx.Response(429, headers=headers, content=b"slow down", request=request)

        return _Client429()

    monkeypatch.setattr(server._settings, "net_retries", 0)
    monkeypatch.setattr(server, "build_client", lambda **kw: _make_client({"Retry-After": "45"}))
    with pytest.raises(ToolError) as exc1:
        await server.uteka_search(query="ибупрофен")
    payload1 = json.loads(str(exc1.value))
    assert payload1["error"] == "rate_limited"
    assert payload1["retry_after_s"] == 45.0
    assert calls == 1

    # Cooldown must fast-fail next request without hitting build_client.send
    with pytest.raises(ToolError) as exc2:
        await server.uteka_search(query="нурофен")
    assert json.loads(str(exc2.value))["error"] == "rate_limited"
    assert calls == 1

    # Headerless 429 must still record a default cooldown and report positive retry_after_s
    host_cooldowns().clear("uteka.ru")
    monkeypatch.setattr(server, "build_client", lambda **kw: _make_client({}))
    with pytest.raises(ToolError) as exc3:
        await server.uteka_search(query="парацетамол")
    payload3 = json.loads(str(exc3.value))
    assert payload3["error"] == "rate_limited"
    assert isinstance(payload3.get("retry_after_s"), (int, float)) and payload3["retry_after_s"] > 0
    assert host_cooldowns().active("uteka.ru") is not None
    host_cooldowns().clear("uteka.ru")


@pytest.mark.req("R-UTEKA-CONNECTOR.isolation")
async def test_card_rejects_mismatched_product_id_and_all_oos_search_is_healthy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    card_fx = _read("card_ibuprofen_381556_live.html")

    async def fake_card_raw(url: str, *, params: dict[str, Any] | None = None, label: str = "") -> tuple[int, str, str]:
        return 200, card_fx, ""

    monkeypatch.setattr(server, "_request_raw", fake_card_raw)
    with pytest.raises(ToolError) as exc:
        await server.uteka_card(product_id_or_url="https://uteka.ru/product/wrong-item-999999/")
    assert json.loads(str(exc.value))["error"] == "parser_drift"

    # All-OOS search page must be healthy with info:all_out_of_stock (not unhealthy no_prices)
    oos_payload = json.dumps(
        [
            {"pinia": 1},
            {"productList": 2},
            {"products": 3, "totalCount": 9},
            [4],
            {"productId": 5, "title": 6, "alias": 7, "isAvailable": 10, "minPrice": 8},
            381556,
            "Ибупрофен 400 мг №20",
            "ibuprofen",
            99,
            1,
            False,
        ]
    )
    oos_html = f'<script id="__NUXT_DATA__">{oos_payload}</script>'

    async def fake_oos_raw(*args: Any, **kwargs: Any) -> tuple[int, str, str]:
        return 200, oos_html, ""

    monkeypatch.setattr(server, "_request_raw", fake_oos_raw)
    res = await server.uteka_search(query="редкий препарат")
    assert res.count == 1
    assert res.items[0].in_stock is False
    assert res.items[0].min_price_rub is None
    assert res.meta.healthy is True
    assert any(w.startswith("info:all_out_of_stock") for w in res.meta.warnings)


@pytest.mark.req("R-UTEKA-CONNECTOR.prices")
def test_decode_nuxt_devalue_handles_negative_sentinels() -> None:
    decoded = parser.decode_nuxt_devalue(
        [
            {"undef": -1, "hole": -2, "nan": -3, "pinf": -4, "ninf": -5, "nzero": -6, "ok": 1},
            "value",
        ]
    )
    assert decoded == {
        "undef": None,
        "hole": None,
        "nan": None,
        "pinf": None,
        "ninf": None,
        "nzero": 0.0,
        "ok": "value",
    }
    with pytest.raises(ValueError, match="index out of range"):
        parser.decode_nuxt_devalue([{"bad": -7}])
