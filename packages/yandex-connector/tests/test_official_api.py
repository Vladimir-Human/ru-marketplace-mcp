"""Offline tests for opt-in read-only Yandex Market Partner API v2 support.

Uses httpx.MockTransport to verify documented 2025-2026 Partner API v2 endpoints
(/v2/campaigns, /v2/businesses/{businessId}/offer-mappings,
/v2/businesses/{businessId}/goods-feedback), keyless default preservation,
null-price boundary, honest scope warnings, and Api-Key redaction.
"""

from __future__ import annotations

import json
import logging

import httpx
import pytest
from fastmcp.exceptions import ToolError
from yandex_connector import server
from yandex_connector.settings import YandexSettings

_API_KEY = "ACMA:yandex-market-partner-secret-554433"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for var in (
        "YANDEX_MARKET_API_KEY",
        "YANDEX_API_KEY",
        "YANDEX_MARKET_BUSINESS_ID",
        "YANDEX_MARKET_API_MODE",
        "YANDEX_API_MODE",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(server, "_cache", server.TTLCache(ttl_s=60, max_entries=64))

    async def _no_ssr(*args, **kwargs):
        raise RuntimeError("offline test: Yandex SSR fetch should not have been called")

    monkeypatch.setattr(server, "_fetch_html", _no_ssr)


@pytest.mark.req("R-OFFICIAL-API-OPTIN.keyless-default")
async def test_yandex_keyless_default_keeps_ssr_path(monkeypatch):
    collections = {
        "price": {
            "p": {
                "mainPrice": {"price": {"value": 1900, "currency": "RUR"}},
                "oldPrices": [{"type": "regular", "price": {"value": 2100, "currency": "RUR"}}],
            }
        },
        "titleV2": {"t": {"title": "Public SSR Kettle"}},
        "allPrices": {"a": {"baobab": {"productId": "123456", "skuId": "sku1"}}},
    }
    html = '<html><noframes data-apiary="patch">' + json.dumps({"collections": collections}) + "</noframes></html>"

    async def _fake_html(url, label, ctx):
        return html

    monkeypatch.setattr(server, "_fetch_html", _fake_html)
    card = await server.yandex_card("123456", include_reviews=False)
    assert card.title == "Public SSR Kettle"
    assert card.price_rub == 2100.0
    assert card.meta.source_tier == ""
    assert card.meta.extraction == "ssr"


@pytest.mark.req("R-OFFICIAL-API-OPTIN.honest-routing")
async def test_yandex_official_mode_without_key_raises_auth_missing(monkeypatch):
    monkeypatch.setenv("YANDEX_MARKET_API_MODE", "official")
    with pytest.raises(ToolError) as excinfo:
        await server.yandex_card("123456")
    err = json.loads(str(excinfo.value))
    assert err["error"] == "auth_missing"
    assert "YANDEX_MARKET_API_KEY" in err["message"]


@pytest.mark.req("R-OFFICIAL-API-OPTIN.honest-routing", "R-NO-FABRICATION")
async def test_yandex_card_and_search_official_api_discover_business_and_parse_mappings(monkeypatch):
    from yandex_connector import official_api

    official_api.clear_caches()
    monkeypatch.setenv("YANDEX_MARKET_API_KEY", _API_KEY)
    monkeypatch.setenv("YANDEX_MARKET_API_MODE", "official")

    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.partner.market.yandex.ru"
        assert request.headers.get("Api-Key") == _API_KEY
        seen.append(f"{request.method} {request.url.path}")
        if request.url.path == "/v2/campaigns":
            return httpx.Response(
                200,
                json={
                    "campaigns": [{"id": 100, "domain": "shop.example", "business": {"id": 77701, "name": "DemoBiz"}}]
                },
            )
        if request.url.path == "/v2/businesses/77701/offer-mappings":
            assert request.url.params.get("limit") == "200"
            assert json.loads(request.content.decode("utf-8")) == {}
            page_token = request.url.params.get("page_token")
            if not page_token:
                return httpx.Response(
                    200,
                    json={
                        "status": "OK",
                        "result": {
                            "paging": {"nextPageToken": "tok-page-2"},
                            "offerMappings": [
                                {
                                    "offer": {
                                        "offerId": "SKU-77",
                                        "name": "Yandex Official Blender",
                                        "vendor": "BlendCo",
                                        "description": "600W glass jar",
                                        "pictures": ["https://avatars.mds.yandex.net/get-mpic/1/orig"],
                                        "basicPrice": {"value": 4500, "currencyId": "RUR", "discountBase": 5500},
                                    },
                                    "mapping": {
                                        "marketSku": 999888,
                                        "marketModelId": 123456,
                                        "marketModelName": "BlendCo Pro",
                                    },
                                },
                            ],
                        },
                    },
                )
            assert page_token == "tok-page-2"
            return httpx.Response(
                200,
                json={
                    "status": "OK",
                    "result": {
                        "offerMappings": [
                            {
                                "offer": {
                                    "offerId": "SKU-78",
                                    "name": "Zero Priced Blender",
                                    "vendor": "BlendCo",
                                    "basicPrice": {"value": 0, "currencyId": "RUR"},
                                },
                                "mapping": {"marketSku": 999889, "marketModelId": 123457},
                            }
                        ]
                    },
                },
            )
        if request.url.path == "/v2/businesses/77701/goods-feedback":
            assert json.loads(request.content.decode("utf-8")) == {"modelIds": [123456]}
            return httpx.Response(
                200,
                json={
                    "status": "OK",
                    "result": {
                        "feedbacks": [
                            {
                                "id": 1,
                                "createdAt": "2026-11-15T09:00:00Z",
                                "author": "Мария Иванова",
                                "statistics": {"rating": 5},
                                "description": {"advantages": "Мощный", "disadvantages": "Нет", "comment": "Супер"},
                                "identifiers": {"modelId": 123456},
                            }
                        ]
                    },
                },
            )
        raise AssertionError(f"unexpected {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        monkeypatch.setattr(official_api, "_build_client", lambda **kw: client)
        card = await server.yandex_card("123456", include_reviews=True)
        card_p2 = await server.yandex_card("123457", include_reviews=False)
        srch = await server.yandex_search("blender")

    assert "GET /v2/campaigns" in seen
    assert "POST /v2/businesses/77701/offer-mappings" in seen
    assert "POST /v2/businesses/77701/goods-feedback" in seen
    assert card.title == "Yandex Official Blender"
    assert card.price_rub == 4500.0
    assert card.price_before_discount_rub == 5500.0
    assert card.price_with_plus is None
    assert card.review_count is None  # capped feedback page is never reported as total
    assert card.meta.source_tier == "official_api"
    assert card.meta.extraction == "official_api"
    assert len(card.reviews) == 1
    assert card.reviews[0].rating == 5
    assert "Мария" not in json.dumps(card.model_dump(), ensure_ascii=False)
    assert card_p2.title == "Zero Priced Blender"
    assert card_p2.price_rub is None

    assert srch.meta.source_tier == "official_api"
    assert srch.meta.extraction == "official_api"
    assert srch.returned == 2
    assert srch.items[0].price_rub == 4500.0
    assert srch.items[1].price_rub is None  # 0 must NEVER become 0.0
    assert any("official_api_seller_catalog_only" in w for w in srch.meta.warnings)


@pytest.mark.req("R-OFFICIAL-API-OPTIN.honest-routing")
async def test_yandex_card_reviews_use_model_id_not_sku_and_skip_non_digit_offer_id(monkeypatch):
    from yandex_connector import official_api

    official_api.clear_caches()
    monkeypatch.setenv("YANDEX_MARKET_API_KEY", _API_KEY)
    monkeypatch.setenv("YANDEX_MARKET_BUSINESS_ID", "77701")
    monkeypatch.setenv("YANDEX_MARKET_API_MODE", "official")

    feedback_bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v2/businesses/77701/offer-mappings":
            return httpx.Response(
                200,
                json={
                    "status": "OK",
                    "result": {
                        "offerMappings": [
                            {
                                "offer": {
                                    "offerId": "SKU-WITH-MODEL",
                                    "name": "Mapped By SKU",
                                    "basicPrice": {"value": 3000, "currencyId": "RUR"},
                                },
                                "mapping": {"marketSku": 999001, "marketModelId": 555002},
                            },
                            {
                                "offer": {
                                    "offerId": "SKU-NOMODEL",
                                    "name": "Unmapped Offer",
                                    "basicPrice": {"value": 2500, "currencyId": "RUR"},
                                },
                                "mapping": {"marketSku": 999002},
                            },
                        ]
                    },
                },
            )
        if request.url.path == "/v2/businesses/77701/goods-feedback":
            body = json.loads(request.content.decode("utf-8"))
            feedback_bodies.append(body)
            return httpx.Response(200, json={"status": "OK", "result": {"feedbacks": []}})
        raise AssertionError(f"unexpected {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        monkeypatch.setattr(official_api, "_build_client", lambda **kw: client)
        by_sku = await server.yandex_card("999001", include_reviews=True)
        by_sku_no_model = await server.yandex_card("999002", include_reviews=True)
        by_offer_direct, _ = await official_api.try_card(server._settings, "SKU-NOMODEL", True, proxy=None)

    assert by_sku.title == "Mapped By SKU"
    assert feedback_bodies == [{"modelIds": [555002]}]  # marketModelId, NOT marketSku 999001
    assert by_sku_no_model.title == "Unmapped Offer"
    assert any("official_api_reviews_unavailable" in w for w in by_sku_no_model.meta.warnings)
    assert by_offer_direct is not None
    assert by_offer_direct.title == "Unmapped Offer"
    assert any("official_api_reviews_unavailable" in w for w in by_offer_direct.meta.warnings)


@pytest.mark.req("R-OFFICIAL-API-OPTIN.honest-routing", "R-OFFICIAL-API-OPTIN.secret-hygiene")
@pytest.mark.parametrize(
    ("status", "body", "expected_code"),
    [
        (401, f"invalid Api-Key: {_API_KEY}", "auth_missing"),
        (403, f"denied {_API_KEY}", "permission_denied"),
        (429, "limit exceeded", "rate_limited"),
        (200, '{"status": "OK", "result": "bad"}', "parser_drift"),
    ],
)
async def test_yandex_official_errors_classify_and_redact(caplog, monkeypatch, status, body, expected_code):
    from yandex_connector import official_api

    official_api.clear_caches()
    monkeypatch.setenv("YANDEX_MARKET_API_KEY", _API_KEY)
    monkeypatch.setenv("YANDEX_MARKET_BUSINESS_ID", "77701")
    monkeypatch.setenv("YANDEX_MARKET_API_MODE", "official")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(status, text=body))
    ) as client:
        monkeypatch.setattr(official_api, "_build_client", lambda **kw: client)
        with caplog.at_level(logging.DEBUG), pytest.raises(ToolError) as excinfo:
            await server.yandex_card("123456")

    err = json.loads(str(excinfo.value))
    assert err["error"] == expected_code
    assert _API_KEY not in str(excinfo.value)
    assert _API_KEY not in caplog.text


@pytest.mark.req("R-OFFICIAL-API-OPTIN.secret-hygiene", "R-OFFICIAL-API-OPTIN.keyless-default")
async def test_yandex_settings_ignores_dotenv_and_handles_mode_variants(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text(f"YANDEX_MARKET_API_KEY={_API_KEY}\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    settings = YandexSettings()
    dumped = json.dumps(settings.model_dump(mode="json"))
    assert _API_KEY not in repr(settings)
    assert _API_KEY not in dumped

    collections = {
        "price": {"p": {"mainPrice": {"price": {"value": 1900, "currency": "RUR"}}, "oldPrices": []}},
        "titleV2": {"t": {"title": "Keyless SSR Kettle"}},
        "allPrices": {"a": {"baobab": {"productId": "123456", "skuId": "sku1"}}},
    }
    html = '<html><noframes data-apiary="patch">' + json.dumps({"collections": collections}) + "</noframes></html>"

    async def _fake_html(url, label, ctx):
        return html

    monkeypatch.setattr(server, "_settings", settings)
    monkeypatch.setattr(server, "_fetch_html", _fake_html)
    card = await server.yandex_card("123456", include_reviews=False)
    assert card.meta.source_tier == ""

    # Uppercase and mistyped modes must never crash YandexSettings() at startup.
    monkeypatch.setenv("YANDEX_MARKET_API_MODE", "OFFICIAL")
    assert YandexSettings().api_mode == "OFFICIAL"
    monkeypatch.setenv("YANDEX_MARKET_API_MODE", "typo_mode")
    assert YandexSettings().api_mode == "typo_mode"
    with pytest.raises(ToolError) as excinfo:
        await server.yandex_card("123456", include_reviews=False)
    assert json.loads(str(excinfo.value))["error"] == "bad_request"


@pytest.mark.req("R-OFFICIAL-API-OPTIN.honest-routing")
async def test_yandex_selfcheck_bypasses_official_mode(monkeypatch):
    from yandex_connector import official_api

    official_api.clear_caches()
    monkeypatch.setenv("YANDEX_MARKET_API_KEY", _API_KEY)
    monkeypatch.setenv("YANDEX_MARKET_BUSINESS_ID", "77701")
    monkeypatch.setenv("YANDEX_MARKET_API_MODE", "official")

    official_calls = 0

    def forbid_official(request: httpx.Request) -> httpx.Response:
        nonlocal official_calls
        official_calls += 1
        raise AssertionError("selfcheck must test SSR parsers, not official API")

    ssr_calls: list[str] = []
    collections = {
        "price": {
            "p": {
                "mainPrice": {"price": {"value": 1900, "currency": "RUR"}},
                "oldPrices": [{"type": "regular", "price": {"value": 2100, "currency": "RUR"}}],
            }
        },
        "titleV2": {"t": {"title": "SSR Selfcheck Kettle"}},
        "allPrices": {"a": {"baobab": {"productId": "123456", "skuId": "sku1"}}},
    }
    html = '<html><noframes data-apiary="patch">' + json.dumps({"collections": collections}) + "</noframes></html>"

    async def _fake_html(url, label, ctx):
        ssr_calls.append(label)
        return html

    monkeypatch.setattr(server, "_fetch_html", _fake_html)
    async with httpx.AsyncClient(transport=httpx.MockTransport(forbid_official)) as client:
        monkeypatch.setattr(official_api, "_build_client", lambda **kw: client)
        res = await server.yandex_selfcheck()

    assert official_calls == 0
    assert "yandex_search" in ssr_calls
    assert res.checks["search"].state in {"healthy", "inconclusive", "drift"}


@pytest.mark.req("R-OFFICIAL-API-OPTIN.honest-routing")
async def test_yandex_auto_mode_falls_back_to_ssr_for_third_party_card_and_public_search(monkeypatch):
    from yandex_connector import official_api

    official_api.clear_caches()
    monkeypatch.setenv("YANDEX_MARKET_API_KEY", _API_KEY)
    monkeypatch.setenv("YANDEX_MARKET_BUSINESS_ID", "77701")
    monkeypatch.setenv("YANDEX_MARKET_API_MODE", "auto")

    collections = {
        "price": {
            "p": {
                "mainPrice": {"price": {"value": 1800, "currency": "RUR"}},
                "oldPrices": [{"type": "regular", "price": {"value": 2000, "currency": "RUR"}}],
            }
        },
        "titleV2": {"t": {"title": "Third-Party SSR Kettle"}},
        "allPrices": {"a": {"baobab": {"productId": "888888", "skuId": "sku8"}}},
    }
    card_html = '<html><noframes data-apiary="patch">' + json.dumps({"collections": collections}) + "</noframes></html>"

    async def _fake_html(url, label, ctx):
        return card_html

    monkeypatch.setattr(server, "_fetch_html", _fake_html)

    def empty_mappings(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "OK", "result": {"offerMappings": []}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(empty_mappings)) as client:
        monkeypatch.setattr(official_api, "_build_client", lambda **kw: client)
        card = await server.yandex_card("888888", include_reviews=False)

    assert card.title == "Third-Party SSR Kettle"
    assert card.meta.source_tier == ""
    assert any("official_api_fallback" in w for w in card.meta.warnings)
