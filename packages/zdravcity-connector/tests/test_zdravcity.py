"""Offline parser, server, cache, security and selfcheck tests for Zdravcity (zdravcity.ru)."""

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
from zdravcity_connector import parser, server

FIXTURES = pathlib.Path(__file__).resolve().parent / "fixtures"


def _read(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


@pytest.fixture(autouse=True)
def _reset_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "_cache", TTLCache(ttl_s=120.0, max_entries=64))
    monkeypatch.setattr(server, "_limiter", RateLimiter(min_gap_s=0.0))


@pytest.mark.req("R-ZDRAVCITY-CONNECTOR.prices")
def test_parse_search_captured_separates_order_and_booking_and_preserves_dosage() -> None:
    items, total, pages_count, region_label, warnings = parser.parse_search_html(_read("search_ibuprofen400_live.html"))
    assert warnings == []
    assert total == 73
    assert pages_count == 4
    assert region_label == "Москва и область"
    assert len(items) == 4

    # Item 0: warehouse orderable + booking
    first = items[0]
    assert first.sku == "348881"
    assert first.alias == "nekst-uno-jekspress-forte-kapsuly-400mg-20sht-0225578"
    assert first.dosage == "400мг"
    assert first.pack_count == 20
    assert first.active_substances == ["Ибупрофен"]
    assert first.price_rub == 342.0
    assert first.booking_price_rub == 360.0
    assert first.booking_only is False
    assert first.old_price_rub is None  # upstream priceOld=0 -> None, never 0!
    assert first.in_stock is True
    assert first.url == "https://zdravcity.ru/p_nekst-uno-jekspress-forte-kapsuly-400mg-20sht-0225578.html"

    # Item 1: booking-only (availableForOrder=False, hasOnlyBookingPrices=True)
    bookonly = items[1]
    assert bookonly.sku == "357487"
    assert bookonly.booking_only is True
    assert bookonly.price_rub is None
    assert bookonly.booking_price_rub == 179.0
    assert bookonly.in_stock is True

    # Item 2: discounted combination product with 2 MNNs
    combo = items[2]
    assert combo.sku == "222674"
    assert combo.price_rub == 317.0
    assert combo.old_price_rub == 458.75
    assert combo.booking_price_rub == 352.0
    assert combo.active_substances == ["Ибупрофен", "Парацетамол"]
    assert combo.dosage == "400мг+200мг"
    assert combo.pack_count == 20

    # Item 3: 50-pack distinct from 20-pack
    assert items[3].pack_count == 50
    assert items[3].price_rub == 209.0


@pytest.mark.req("R-ZDRAVCITY-CONNECTOR.prices")
def test_parse_search_empty_fixture_returns_zero_items() -> None:
    items, total, pages_count, _region, warnings = parser.parse_search_html(_read("search_empty_live.html"))
    assert items == []
    assert total == 0
    assert pages_count == 0
    assert warnings == []


@pytest.mark.req("R-ZDRAVCITY-CONNECTOR.prices")
def test_parse_card_captured_orderable_and_booking_only_and_no_pii() -> None:
    card, warnings = parser.parse_card_html(_read("card_nekst_348881_live.html"))
    assert warnings == []
    assert card.sku == "348881"
    assert card.price_rub == 342.0
    assert card.booking_price_rub == 360.0
    assert card.booking_only is False
    assert card.old_price_rub is None
    assert card.manufacturer == "Фармстандарт"
    assert card.country == "Российская Федерация"
    assert card.active_substances == ["Ибупрофен"]
    assert card.prescription_required is False
    assert card.is_vital is True
    assert card.in_stock is True
    assert len(card.reviews) == 1
    assert card.reviews[0].rating == 5.0
    assert card.reviews[0].text == "Быстро справляются с болью"
    assert "username" not in card.reviews[0].model_dump()

    book_card, _w2 = parser.parse_card_html(_read("card_bookonly_357487_live.html"))
    assert book_card.sku == "357487"
    assert book_card.booking_only is True
    assert book_card.price_rub is None
    assert book_card.booking_price_rub == 179.0
    assert book_card.rating is None


@pytest.mark.req("R-ZDRAVCITY-CONNECTOR.isolation")
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            "nekst-uno-jekspress-forte-kapsuly-400mg-20sht-0225578",
            "nekst-uno-jekspress-forte-kapsuly-400mg-20sht-0225578",
        ),
        (
            "https://zdravcity.ru/p_nekst-uno-jekspress-forte-kapsuly-400mg-20sht-0225578.html",
            "nekst-uno-jekspress-forte-kapsuly-400mg-20sht-0225578",
        ),
        (
            "https://www.zdravcity.ru/p_nekst-uno-jekspress-forte-kapsuly-400mg-20sht-0225578.html",
            "nekst-uno-jekspress-forte-kapsuly-400mg-20sht-0225578",
        ),
        ("https://example.com/p_foo.html", None),
        ("https://zdravcity.ru@example.com/p_foo.html", None),
        ("http://127.0.0.1:9222/json/version", None),
        ("file:///c:/windows/win.ini", None),
        ("https://zdravcity.ru/search/?what=test", None),
        ("https://zdravcity.ru/p_../cart.html", None),
    ],
)
def test_parse_product_input_validation(raw: str, expected: str | None) -> None:
    assert parser.parse_product_input(raw) == expected


@pytest.mark.req("R-TOOL-SCHEMA")
async def test_mcp_tool_surface_annotations_and_guides() -> None:
    async with Client(server.mcp) as client:
        tools = await client.list_tools()
    names = {t.name for t in tools}
    assert names == {"zdravcity_search", "zdravcity_card"}
    assert "zdravcity_selfcheck" not in names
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
        assert f"Full field list and error codes: `guide://zdravcity/{tool.name}`." in desc


@pytest.mark.req("R-ZDRAVCITY-CONNECTOR.isolation")
async def test_search_uses_pagen1_and_caches_healthy(monkeypatch: pytest.MonkeyPatch) -> None:
    fx = _read("search_ibuprofen400_live.html")
    calls: list[dict[str, Any]] = []

    async def fake_raw(url: str, *, params: dict[str, Any] | None = None, label: str = "") -> tuple[int, str]:
        calls.append({"url": url, "params": params})
        return 200, fx

    monkeypatch.setattr(server, "_request_raw", fake_raw)
    r1 = await server.zdravcity_search(query="ибупрофен 400", page=1)
    r2 = await server.zdravcity_search(query="ибупрофен 400", page=1)
    assert r1.count == 4 and r1.meta.healthy is True and r2.count == 4
    assert len(calls) == 1
    assert calls[0]["params"] == {"what": "ибупрофен 400"}

    await server.zdravcity_search(query="ибупрофен 400", page=2)
    assert calls[1]["params"] == {"what": "ибупрофен 400", "PAGEN_1": 2}


@pytest.mark.req("R-CACHE-VALIDATED")
async def test_drift_response_never_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    good = _read("search_ibuprofen400_live.html")
    n = 0

    async def flaky_raw(*args: Any, **kwargs: Any) -> tuple[int, str]:
        nonlocal n
        n += 1
        return (200, "<html><body>no next data</body></html>") if n == 1 else (200, good)

    monkeypatch.setattr(server, "_request_raw", flaky_raw)
    with pytest.raises(ToolError) as exc:
        await server.zdravcity_search(query="ибупрофен 400")
    assert json.loads(str(exc.value))["error"] == "parser_drift"
    assert len(server._cache) == 0
    res = await server.zdravcity_search(query="ибупрофен 400")
    assert res.meta.healthy is True and len(server._cache) == 1 and n == 2


@pytest.mark.req("R-ERRORS")
async def test_timeout_mapped_to_timeout_not_transport_down(monkeypatch: pytest.MonkeyPatch) -> None:
    class _TimeoutClient:
        async def __aenter__(self) -> _TimeoutClient:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        def build_request(self, method: str, url: str, params: Any = None, headers: Any = None) -> httpx.Request:
            return httpx.Request(method, url, params=params, headers=headers)

        async def send(self, request: httpx.Request, stream: bool = False) -> httpx.Response:
            raise httpx.ReadTimeout("timed out", request=request)

    monkeypatch.setattr(server, "build_client", lambda **kw: _TimeoutClient())
    monkeypatch.setattr(server._settings, "net_retries", 0)
    with pytest.raises(ToolError) as exc:
        await server.zdravcity_search(query="ибупрофен 400")
    assert json.loads(str(exc.value))["error"] == "timeout"


@pytest.mark.req("R-SELFCHECK-GATES-PRICE")
async def test_selfcheck_uncached_and_price_gated(monkeypatch: pytest.MonkeyPatch) -> None:
    search_fx = _read("search_ibuprofen400_live.html")
    card_fx = _read("card_nekst_348881_live.html")
    calls = 0

    async def fake_raw(url: str, *, params: dict[str, Any] | None = None, label: str = "") -> tuple[int, str]:
        nonlocal calls
        calls += 1
        return (200, search_fx) if "/search/" in url else (200, card_fx)

    monkeypatch.setattr(server, "_request_raw", fake_raw)
    r1 = await server.zdravcity_selfcheck()
    assert r1.status == "success"
    assert r1.checks["search"].state == "healthy"
    assert r1.checks["card"].state == "healthy"
    assert len(server._cache) == 0
    await server.zdravcity_selfcheck()
    assert calls == 4

    # Strip all prices to 0 -> drift_detected(no_prices)
    stripped = (
        search_fx.replace('"price": 342', '"price": 0')
        .replace('"price": 360', '"price": 0')
        .replace('"price": 179', '"price": 0')
        .replace('"price": 317', '"price": 0')
        .replace('"price": 352', '"price": 0')
        .replace('"price": 209', '"price": 0')
        .replace('"price": 228', '"price": 0')
    )

    async def priceless(*args: Any, **kwargs: Any) -> tuple[int, str]:
        return 200, stripped

    monkeypatch.setattr(server, "_request_raw", priceless)
    r2 = await server.zdravcity_selfcheck()
    assert r2.status == "drift_detected"
    assert r2.checks["search"].reason == "no_prices"


@pytest.mark.req("R-ZDRAVCITY-CONNECTOR.prices")
def test_dosage_percent_extraction() -> None:
    assert parser.parse_title_pharmacy_facts("Гидрокортизон мазь 1%")[0] == "1%"
    assert parser.parse_title_pharmacy_facts("Диклофенак гель 5% 50 г")[0] == "5%"
    assert parser.parse_title_pharmacy_facts("Хлоргексидин раствор 0,05% 100 мл")[0] == "0,05%"


@pytest.mark.req("R-ZDRAVCITY-CONNECTOR.isolation")
async def test_card_oos_healthy_unrated_none_alias_mismatch_and_all_oos_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. OOS card (prices=[]) + unrated card (reviewsCount=0, rating=5) -> healthy info:out_of_stock, rating=None
    oos_card_payload = {
        "props": {
            "pageProps": {
                "productV2": {
                    "attributes": {
                        "sku": "0123456",
                        "alias": "gidrokortizon-maz-1-0123456",
                        "name": "Гидрокортизон мазь 1% 10 г",
                        "rating": 5,
                        "reviewsCount": 0,
                        "mnns": [{"title": "Гидрокортизон"}],
                    },
                    "prices": [],
                    "reviews": [],
                }
            }
        }
    }
    oos_card_html = f'<script id="__NEXT_DATA__">{json.dumps(oos_card_payload)}</script>'
    card, warnings = parser.parse_card_html(oos_card_html, expected_alias="gidrokortizon-maz-1-0123456")
    assert card.in_stock is False
    assert card.price_rub is None
    assert card.booking_price_rub is None
    assert card.rating is None
    assert not any(w.startswith("no_price:") for w in warnings)
    assert any(w.startswith("info:out_of_stock") for w in warnings)

    # 2. Alias mismatch on zdravcity_card must raise parser_drift
    nekst_fx = _read("card_nekst_348881_live.html")

    async def fake_card_raw(*args: Any, **kwargs: Any) -> tuple[int, str]:
        return 200, nekst_fx

    monkeypatch.setattr(server, "_request_raw", fake_card_raw)
    with pytest.raises(ToolError) as exc:
        await server.zdravcity_card(alias_or_url="completely-different-alias-999")
    assert json.loads(str(exc.value))["error"] == "parser_drift"

    # 3. All-OOS search page must be healthy with info:all_out_of_stock
    oos_search_payload = {
        "props": {
            "pageProps": {
                "total": 1,
                "pagination": {"pagesCount": 1},
                "products": [
                    {
                        "sku": "0123456",
                        "alias": "gidrokortizon-maz-1-0123456",
                        "name": "Гидрокортизон мазь 1% 10 г",
                        "availableForOrder": False,
                        "availableForBooking": False,
                        "maxQuantity": 0,
                        "price": 99,
                        "prices": [],
                    }
                ],
            }
        }
    }
    oos_search_html = f'<script id="__NEXT_DATA__">{json.dumps(oos_search_payload)}</script>'

    async def fake_oos_search(*args: Any, **kwargs: Any) -> tuple[int, str]:
        return 200, oos_search_html

    monkeypatch.setattr(server, "_request_raw", fake_oos_search)
    res = await server.zdravcity_search(query="редкая мазь")
    assert res.count == 1
    assert res.items[0].in_stock is False
    assert res.items[0].price_rub is None
    assert res.meta.healthy is True
    assert any(w.startswith("info:all_out_of_stock") for w in res.meta.warnings)


@pytest.mark.req("R-ZDRAVCITY-CONNECTOR.isolation")
async def test_card_drifted_price_keys_not_masked_as_oos(monkeypatch: pytest.MonkeyPatch) -> None:
    """Missing maxQuantity or renamed price keys must raise no_price drift, never healthy OOS."""
    for label, prices in (
        ("missing_max_qty", [{"priceTypeID": "1", "price": "broken_drift", "deliveries": ["courier"]}]),
        ("drifted_keys", [{"priceTypeID": "1", "cost": 342}]),
    ):
        payload = {
            "props": {
                "pageProps": {
                    "productV2": {
                        "attributes": {
                            "sku": "0123456",
                            "alias": f"drift-case-{label}",
                            "name": "Ибупрофен 400 мг таблетки №20",
                            "mnns": [{"title": "Ибупрофен"}],
                        },
                        "prices": prices,
                        "reviews": [],
                    }
                }
            }
        }
        html = f'<script id="__NEXT_DATA__">{json.dumps(payload)}</script>'

        async def fake_raw(*args: Any, _html: str = html, **kwargs: Any) -> tuple[int, str]:
            return 200, _html

        monkeypatch.setattr(server, "_request_raw", fake_raw)
        resp = await server.zdravcity_card(alias_or_url=f"drift-case-{label}")
        assert resp.meta.healthy is False, label
        assert any(w.startswith("no_price:") for w in resp.meta.warnings), (label, resp.meta.warnings)
        assert not any(w.startswith("info:out_of_stock") for w in resp.meta.warnings), label
        assert len(server._cache) == 0, label
