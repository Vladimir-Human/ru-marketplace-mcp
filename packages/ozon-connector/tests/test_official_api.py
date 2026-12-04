"""Offline tests for opt-in read-only Ozon Seller API support.

Uses httpx.MockTransport to exercise documented 2025-2026 Ozon Seller API
endpoints (/v3/product/info/list, /v5/product/info/prices, /v3/product/list,
/v1/review/list), keyless default preservation, null-price boundary, honest error
classification, and strict Client-Id/Api-Key redaction.
"""

from __future__ import annotations

import json
import logging

import httpx
import pytest
from fastmcp.exceptions import ToolError
from ozon_connector import server
from ozon_connector.settings import OzonSettings
from pydantic import SecretStr

_CLIENT_ID = "88442211"
_API_KEY = "ozon-live-secret-api-key-776655"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for var in ("OZON_CLIENT_ID", "OZON_API_KEY", "OZON_API_MODE"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(server, "_cache", server.TTLCache(ttl_s=60, max_entries=64))

    async def _no_wait() -> None:
        return None

    async def _no_composer(*args, **kwargs):
        raise RuntimeError("offline test: Ozon web/CDP composer should not have been called")

    monkeypatch.setattr(server, "_polite_wait", _no_wait)
    monkeypatch.setattr(server, "_fetch_composer", _no_composer)


@pytest.mark.req("R-OFFICIAL-API-OPTIN.keyless-default")
async def test_ozon_keyless_default_unchanged(monkeypatch):
    async def _composer(path, ctx):
        widgets = {
            "webPrice-1": json.dumps({"price": "2 490 ₽", "originalPrice": "3 000 ₽", "isAvailable": True}),
            "webProductHeading-1": json.dumps({"title": "Public Ozon Item"}),
        }
        return 200, json.dumps({"widgetStates": widgets}), "curl_cffi"

    monkeypatch.setattr(server, "_fetch_composer", _composer)
    res = await server.ozon_card("123456789")
    assert res.price == 2490.0
    assert res.tier_used == "curl_cffi"
    assert res.meta.source_tier == ""


@pytest.mark.req("R-OFFICIAL-API-OPTIN.honest-routing")
async def test_ozon_official_mode_missing_creds_raises_auth_missing(monkeypatch):
    monkeypatch.setenv("OZON_API_MODE", "official")
    with pytest.raises(ToolError) as excinfo:
        await server.ozon_card("123456789")
    err = json.loads(str(excinfo.value))
    assert err["error"] == "auth_missing"
    assert "OZON_CLIENT_ID" in err["message"]
    assert "OZON_API_KEY" in err["message"]


@pytest.mark.req("R-OFFICIAL-API-OPTIN.honest-routing", "R-NO-FABRICATION")
async def test_ozon_card_official_api_reads_v3_info_and_v5_prices(monkeypatch):
    from ozon_connector import official_api

    monkeypatch.setenv("OZON_CLIENT_ID", _CLIENT_ID)
    monkeypatch.setenv("OZON_API_KEY", _API_KEY)
    monkeypatch.setenv("OZON_API_MODE", "official")

    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api-seller.ozon.ru"
        assert request.headers.get("Client-Id") == _CLIENT_ID
        assert request.headers.get("Api-Key") == _API_KEY
        seen.append(request.url.path)
        if request.url.path == "/v3/product/info/list":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": 55501,
                            "name": "Ozon Official Mouse",
                            "offer_id": "M-01",
                            "price": "0",
                            "old_price": "3990.00",
                            "stocks": {"present": 7, "reserved": 0},
                            "sources": [{"sku": 123456789}],
                        }
                    ]
                },
            )
        if request.url.path == "/v5/product/info/prices":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "product_id": 55501,
                            "offer_id": "M-01",
                            "price": {
                                "price": "2990.00",
                                "old_price": "3990.00",
                                "currency_code": "RUB",
                            },
                        }
                    ],
                    "cursor": "",
                    "total": 1,
                },
            )
        raise AssertionError(f"unexpected {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        monkeypatch.setattr(official_api, "_build_client", lambda **kw: client)
        res = await server.ozon_card("123456789")

    assert seen == ["/v3/product/info/list", "/v5/product/info/prices"]
    assert res.title == "Ozon Official Mouse"
    assert res.price == 2990.0
    assert res.price_original == 3990.0
    assert res.card_price is None
    assert res.is_available is True
    assert res.tier_used == "official_api"
    assert res.meta.source_tier == "official_api"


@pytest.mark.req("R-OFFICIAL-API-OPTIN.honest-routing", "R-NO-FABRICATION")
async def test_ozon_card_official_api_zero_price_stays_none(monkeypatch):
    from ozon_connector import official_api

    monkeypatch.setenv("OZON_CLIENT_ID", _CLIENT_ID)
    monkeypatch.setenv("OZON_API_KEY", _API_KEY)
    monkeypatch.setenv("OZON_API_MODE", "official")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v3/product/info/list":
            return httpx.Response(
                200,
                json={"items": [{"id": 55502, "name": "Unpriced Item", "price": "0.00", "stocks": {"present": 0}}]},
            )
        return httpx.Response(
            200,
            json={"items": [{"product_id": 55502, "price": {"price": "0.00", "old_price": ""}}], "total": 1},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        monkeypatch.setattr(official_api, "_build_client", lambda **kw: client)
        res = await server.ozon_card("123456789")

    assert res.price is None
    assert res.price_original is None
    assert res.is_available is False


@pytest.mark.req("R-OFFICIAL-API-OPTIN.honest-routing")
async def test_ozon_reviews_and_search_official_and_auto_fallback(monkeypatch):
    from ozon_connector import official_api

    monkeypatch.setenv("OZON_CLIENT_ID", _CLIENT_ID)
    monkeypatch.setenv("OZON_API_KEY", _API_KEY)
    monkeypatch.setenv("OZON_API_MODE", "official")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/review/list":
            return httpx.Response(
                200,
                json={
                    "reviews": [
                        {
                            "id": "r1",
                            "sku": 123456789,
                            "rating": 5,
                            "text": "Good build",
                            "published_at": "2026-11-10T08:00:00Z",
                            "likes_amount": 3,
                            "photos_amount": 1,
                        },
                        {
                            "id": "r2",
                            "sku": 999999999,
                            "rating": 1,
                            "text": "Other SKU",
                            "published_at": "2026-11-09T08:00:00Z",
                        },
                    ],
                    "has_next": False,
                    "last_id": "",
                },
            )
        if request.url.path == "/v3/product/list":
            return httpx.Response(
                200,
                json={"result": {"items": [{"product_id": 55501, "offer_id": "M-01"}], "total": 1, "last_id": ""}},
            )
        if request.url.path == "/v3/product/info/list":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": 55501,
                            "name": "Ozon Official Mouse",
                            "offer_id": "M-01",
                            "price": "2990",
                            "old_price": "3500",
                            "sources": [{"sku": 123456789}],
                        }
                    ]
                },
            )
        raise AssertionError(f"unexpected {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        monkeypatch.setattr(official_api, "_build_client", lambda **kw: client)
        rev = await server.ozon_reviews("123456789", limit=10)
        srch = await server.ozon_search("mouse")

    assert rev.meta.source_tier == "official_api"
    assert rev.returned == 1
    assert rev.own_reviews == 1
    assert rev.reviews[0].item_id == 123456789

    assert srch.meta.source_tier == "official_api"
    assert srch.count == 1
    assert srch.items[0].price == 2990.0
    assert any("official_api_seller_catalog_only" in w for w in srch.meta.warnings)

    # Auto mode: card not in seller catalog falls back to web composer
    monkeypatch.setenv("OZON_API_MODE", "auto")

    def empty_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"items": []})

    async def _composer(path, ctx):
        widgets = {
            "webPrice-1": json.dumps({"price": "1 500 ₽", "isAvailable": True}),
            "webProductHeading-1": json.dumps({"title": "Third-Party Item"}),
        }
        return 200, json.dumps({"widgetStates": widgets}), "curl_cffi"

    monkeypatch.setattr(server, "_fetch_composer", _composer)
    async with httpx.AsyncClient(transport=httpx.MockTransport(empty_handler)) as client:
        monkeypatch.setattr(official_api, "_build_client", lambda **kw: client)
        card = await server.ozon_card("987654321")

    assert card.title == "Third-Party Item"
    assert card.meta.source_tier == ""
    assert any("official_api_fallback" in w for w in card.meta.warnings)


@pytest.mark.req("R-OFFICIAL-API-OPTIN.honest-routing", "R-OFFICIAL-API-OPTIN.secret-hygiene")
@pytest.mark.parametrize(
    ("status", "body", "expected_code"),
    [
        (401, f"invalid Api-Key: {_API_KEY} Client-Id: {_CLIENT_ID}", "auth_missing"),
        (403, f"forbidden {_API_KEY}", "permission_denied"),
        (429, "rate limit", "rate_limited"),
        (200, '{"broken": 1}', "parser_drift"),
    ],
)
async def test_ozon_official_errors_redact_credentials(caplog, monkeypatch, status, body, expected_code):
    from ozon_connector import official_api

    monkeypatch.setenv("OZON_CLIENT_ID", _CLIENT_ID)
    monkeypatch.setenv("OZON_API_KEY", _API_KEY)
    monkeypatch.setenv("OZON_API_MODE", "official")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(status, text=body))
    ) as client:
        monkeypatch.setattr(official_api, "_build_client", lambda **kw: client)
        with caplog.at_level(logging.DEBUG), pytest.raises(ToolError) as excinfo:
            await server.ozon_card("123456789")

    err = json.loads(str(excinfo.value))
    assert err["error"] == expected_code
    assert _API_KEY not in str(excinfo.value)
    assert _CLIENT_ID not in str(excinfo.value)
    assert _API_KEY not in caplog.text
    assert _CLIENT_ID not in caplog.text


@pytest.mark.req("R-OFFICIAL-API-OPTIN.secret-hygiene")
def test_ozon_settings_masks_credentials():
    settings = OzonSettings(client_id=SecretStr(_CLIENT_ID), api_key=SecretStr(_API_KEY))
    assert settings.client_id.get_secret_value() == _CLIENT_ID
    assert settings.api_key.get_secret_value() == _API_KEY
    dumped = json.dumps(settings.model_dump(mode="json"))
    assert "**********" in dumped
    for secret in (_CLIENT_ID, _API_KEY):
        assert secret not in repr(settings)
        assert secret not in str(settings)
        assert secret not in dumped
