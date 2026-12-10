"""Offline contracts for the public Ozon seller lookup."""

import json
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest
from fastmcp.exceptions import ToolError
from ozon_connector import server
from ozon_connector.seller import card_seller_id


def disclosure(*lines: str) -> str:
    return json.dumps(
        {
            "widgetStates": {
                "textBlock-1": json.dumps({"body": [{"items": [{"textAtom": {"text": line}} for line in lines]}]}),
            }
        }
    )


@pytest.mark.req("R-OZON-SELLER")
@pytest.mark.parametrize("seller", [{"link": "/seller/store-567/"}, {"id": 42, "sellerId": 43}, {"id": True}])
def test_card_does_not_guess_missing_or_conflicting_seller_id(seller):
    assert card_seller_id(seller) is None


@pytest.mark.req("R-OZON-SELLER", "R-OZON-SELLER.disclosure")
async def test_card_id_round_trips_to_public_seller(monkeypatch):
    monkeypatch.setenv("OZON_API_MODE", "web")
    card = {
        "widgetStates": {
            "webProductHeading-1": json.dumps(
                {
                    "title": "Sample product",
                    "seller": {"name": "Store", "id": "3007480"},
                }
            )
        }
    }
    fetch = AsyncMock(
        side_effect=[
            (200, json.dumps(card), "curl_cffi"),
            (
                200,
                disclosure(
                    "ООО Ромашка<br>ИНН: 0123456789",
                    "КПП 012345678, ОГРН 0123456789012",
                    "Адрес: 12345",
                    "user@example.com",
                    "Название магазина: Store",
                ),
                "cdp",
            ),
        ]
    )
    monkeypatch.setattr(server, "_fetch_composer", fetch)
    product = await server.ozon_card("123")
    assert product.seller is not None and product.seller.seller_id == 3007480
    result = await server.ozon_seller(product.seller.seller_id)
    assert [call.args[0] for call in fetch.await_args_list] == [
        "/product/123/",
        "/modal/shop-in-shop-info?seller_id=3007480",
    ]
    assert (result.name, result.full_name, result.inn, result.kpp, result.ogrn) == (
        "Store",
        "ООО Ромашка",
        "0123456789",
        "012345678",
        "0123456789012",
    )
    assert result.tier_used == "cdp"
    assert "example.com" not in result.model_dump_json()
    assert "Адрес" not in result.model_dump_json()


@pytest.mark.req("R-OZON-SELLER")
@pytest.mark.parametrize(
    ("lines", "foreign", "healthy"),
    [
        (("Полное наименование: Export Ltd", "USCC 91440300MA5G0ABCDE"), {"uscc": "91440300MA5G0ABCDE"}, True),
        (("ООО Ромашка", "0123456789"), {}, True),
        (("ООО Ромашка", "ИНН 0123456789", "ИНН 1123456789"), {}, False),
        (("ООО Ромашка", "ИНН 123"), {}, False),
    ],
)
async def test_return_only_labelled_format_valid_codes(monkeypatch, lines, foreign, healthy):
    monkeypatch.setenv("OZON_API_MODE", "web")
    monkeypatch.setattr(server, "_fetch_composer", AsyncMock(return_value=(200, disclosure(*lines), "cdp")))
    result = await server.ozon_seller(42)
    assert result.inn is None
    assert result.foreign_codes == foreign
    assert result.meta.healthy is healthy


@pytest.mark.req("R-OZON-SELLER")
@pytest.mark.parametrize(
    ("status", "body", "code"),
    [
        (404, "", "not_found"),
        (429, "", "rate_limited"),
        (0, "", "transport_down"),
        (200, "private@example.com", "parser_drift"),
        (200, '{"widgetStates":{}}', "parser_drift"),
    ],
)
async def test_seller_errors_are_distinct_and_have_no_body_preview(monkeypatch, status, body, code):
    monkeypatch.setenv("OZON_API_MODE", "web")
    monkeypatch.setattr(server, "_fetch_composer", AsyncMock(return_value=(status, body, "cdp")))
    with pytest.raises(ToolError) as exc:
        await server.ozon_seller(42)
    assert code in str(exc.value)
    assert "private@example.com" not in str(exc.value)


@pytest.mark.req("R-OZON-SELLER")
async def test_invalid_ids_and_official_mode_do_not_fetch(monkeypatch):
    fetch = AsyncMock()
    monkeypatch.setattr(server, "_fetch_composer", fetch)
    monkeypatch.setenv("OZON_API_MODE", "web")
    for seller_id in (0, -1, True, "42", 2**63):
        with pytest.raises(ToolError, match="bad_request"):
            await server.ozon_seller(seller_id)
    monkeypatch.setenv("OZON_API_MODE", "official")
    with pytest.raises(ToolError, match="public storefront"):
        await server.ozon_seller(42)
    fetch.assert_not_awaited()


@pytest.mark.req("R-OZON-SELLER")
async def test_transport_uses_fixed_endpoint_and_does_not_cache_modal(monkeypatch):
    requested = []

    async def fake_get(fetch, url, proxy, *, timeout_s):
        requested.append(url)
        return 200, disclosure("ООО Ромашка", "ИНН 0123456789")

    monkeypatch.setenv("OZON_API_MODE", "web")
    monkeypatch.setattr(server, "_run_sync_bounded", fake_get)
    cdp = AsyncMock(side_effect=AssertionError("offline test must not open Chrome"))
    monkeypatch.setattr(server, "_cdp_fetch_json", cdp)
    monkeypatch.setattr(server, "_polite_wait", AsyncMock())
    for _ in range(2):
        assert (await server.ozon_seller(42)).inn == "0123456789"
    assert len(requested) == 2
    cdp.assert_not_awaited()
    for url in requested:
        parsed = urlsplit(url)
        assert (parsed.scheme, parsed.netloc, parsed.path) == (
            "https",
            "www.ozon.ru",
            "/api/entrypoint-api.bx/page/json/v2",
        )
        assert parse_qs(parsed.query) == {"url": ["/modal/shop-in-shop-info?seller_id=42"]}
