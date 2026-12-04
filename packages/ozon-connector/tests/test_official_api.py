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
        req_body = json.loads(request.content.decode("utf-8"))
        if request.url.path == "/v3/product/info/list":
            assert req_body == {"sku": [123456789]}
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": 55501,
                            "name": "Ozon Official Mouse",
                            "offer_id": "M-01",
                            "price": "0.0000",
                            "old_price": "3990.0000",
                            "stocks": {"present": 7, "reserved": 0},
                            "sources": [{"sku": 123456789}],
                        }
                    ]
                },
            )
        if request.url.path == "/v5/product/info/prices":
            assert req_body == {"filter": {"product_id": ["55501"], "visibility": "ALL"}, "limit": 100}
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "product_id": 55501,
                            "offer_id": "M-01",
                            "price": {
                                "price": "1000.0000",
                                "old_price": "3990.0000",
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
    assert res.price == 1000.0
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
                json={"items": [{"id": 55502, "name": "Unpriced Item", "price": "0.0000", "stocks": {"present": 0}}]},
            )
        return httpx.Response(
            200,
            json={"items": [{"product_id": 55502, "price": {"price": "0.0000", "old_price": ""}}], "total": 1},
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
        req_body = json.loads(request.content.decode("utf-8"))
        if request.url.path == "/v1/review/list":
            # Ozon /v1/review/list sort_dir orders by published_at; must stay DESC even for sort="worst".
            assert req_body["sort_dir"] == "DESC"
            assert req_body["limit"] == 100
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
                            "photos_amount": 2,
                        },
                        {
                            "id": "r3",
                            "sku": 123456789,
                            "rating": 2,
                            "text": "Noisy wheel",
                            "published_at": "2026-11-08T08:00:00Z",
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
            assert req_body == {"filter": {"visibility": "ALL"}, "limit": 100}
            return httpx.Response(
                200,
                json={"result": {"items": [{"product_id": 55501, "offer_id": "M-01"}], "total": 1, "last_id": ""}},
            )
        if request.url.path == "/v3/product/info/list":
            assert req_body == {"product_id": [55501]}
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": 55501,
                            "name": "Ozon Official Mouse",
                            "offer_id": "M-01",
                            "price": "2990.0000",
                            "old_price": "3500.0000",
                            "sources": [{"sku": 123456789}],
                        }
                    ]
                },
            )
        raise AssertionError(f"unexpected {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        monkeypatch.setattr(official_api, "_build_client", lambda **kw: client)
        rev = await server.ozon_reviews("123456789", limit=10, sort="worst")
        srch = await server.ozon_search("mouse")

    assert rev.meta.source_tier == "official_api"
    assert rev.returned == 2
    assert rev.own_reviews == 2
    assert rev.reviews_count is None  # one-page store pool is never reported as product total
    assert [r.score for r in rev.reviews] == [2, 5]
    assert rev.reviews[0].item_id == 123456789
    assert rev.reviews[0].useful is None
    assert rev.reviews[0].photos is None  # omitted photos_amount stays None, never 0
    assert rev.reviews[1].photos == 2
    assert any("official_api_partial_reviews" in w for w in rev.meta.warnings)

    assert srch.meta.source_tier == "official_api"
    assert srch.count == 1
    assert srch.items[0].price == 2990.0
    assert srch.items[0].price_original == 3500.0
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


@pytest.mark.req("R-OFFICIAL-API-OPTIN.secret-hygiene", "R-OFFICIAL-API-OPTIN.keyless-default")
async def test_ozon_settings_ignores_dotenv_and_handles_mode_variants(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text(f"OZON_CLIENT_ID={_CLIENT_ID}\nOZON_API_KEY={_API_KEY}\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    settings = OzonSettings()
    dumped = json.dumps(settings.model_dump(mode="json"))
    for secret in (_CLIENT_ID, _API_KEY):
        assert secret not in repr(settings)
        assert secret not in dumped

    async def _composer(path, ctx):
        widgets = {
            "webPrice-1": json.dumps({"price": "2 490 ₽", "isAvailable": True}),
            "webProductHeading-1": json.dumps({"title": "Keyless Ozon Item"}),
        }
        return 200, json.dumps({"widgetStates": widgets}), "curl_cffi"

    monkeypatch.setattr(server, "_settings", settings)
    monkeypatch.setattr(server, "_fetch_composer", _composer)
    res = await server.ozon_card("123456789")
    assert res.meta.source_tier == ""

    # Uppercase and mistyped OZON_API_MODE must never crash OzonSettings() at startup.
    monkeypatch.setenv("OZON_API_MODE", "OFFICIAL")
    assert OzonSettings().api_mode == "OFFICIAL"
    monkeypatch.setenv("OZON_API_MODE", "typo_mode")
    assert OzonSettings().api_mode == "typo_mode"
    with pytest.raises(ToolError) as excinfo:
        await server.ozon_card("123456789")
    assert json.loads(str(excinfo.value))["error"] == "bad_request"
