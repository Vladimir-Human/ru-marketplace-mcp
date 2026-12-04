"""Offline tests for opt-in read-only Wildberries Official Seller API support.

Uses httpx.MockTransport (no accept-all mocks) to verify documented 2025-2026 WB
Content, Prices, and Feedbacks/Questions API shapes, keyless default preservation,
auto vs official vs web routing, null-price boundary, error classification, and
zero credential leakage.
"""

from __future__ import annotations

import json
import logging

import httpx
import pytest
from fastmcp.exceptions import ToolError
from wb_connector import server
from wb_connector.settings import WBSettings

_SECRET_TOKEN = "wb-live-secret-token-9988776655"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for var in ("WB_API_KEY", "WB_API_MODE"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(server, "_settings", server._settings.model_copy(update={"transport": "api"}))
    monkeypatch.setattr(server, "_cache", server.TTLCache(ttl_s=60, max_entries=64))

    async def _no_wait() -> None:
        return None

    async def _no_public_net(*args, **kwargs):
        raise RuntimeError("offline test: public WB transport should not have been called")

    monkeypatch.setattr(server, "_polite_wait", _no_wait)
    monkeypatch.setattr(server, "_safe_get_text", _no_public_net)


@pytest.mark.req("R-OFFICIAL-API-OPTIN.keyless-default")
async def test_wb_keyless_default_uses_public_web_api_without_official_calls(monkeypatch):
    official_called = False

    def _forbid_official(*args, **kwargs):
        nonlocal official_called
        official_called = True
        raise AssertionError("official client must not be called when WB_API_KEY is unset")

    monkeypatch.setattr(httpx.AsyncClient, "send", _forbid_official)

    async def _public_fetch(client, url, *args, **kwargs):
        assert "card.wb.ru" in url
        payload = {
            "products": [
                {
                    "id": 123456,
                    "name": "Public Desk Lamp",
                    "brand": "LightCo",
                    "supplier": "Shop",
                    "supplierId": 77,
                    "totalQuantity": 5,
                    "sizes": [{"price": {"product": 199000, "basic": 250000}}],
                }
            ]
        }
        return 200, json.dumps(payload), None

    monkeypatch.setattr(server, "_safe_get_text", _public_fetch)
    res = await server.wb_card([123456])

    assert not official_called
    assert res.count == 1
    assert res.items[0].price_rub == 1990.0
    assert res.meta.source_tier == ""


@pytest.mark.req("R-OFFICIAL-API-OPTIN.keyless-default")
async def test_wb_web_mode_ignores_set_api_key(monkeypatch):
    monkeypatch.setenv("WB_API_KEY", _SECRET_TOKEN)
    monkeypatch.setenv("WB_API_MODE", "web")

    async def _public_fetch(client, url, *args, **kwargs):
        assert "card.wb.ru" in url
        payload = {
            "products": [
                {
                    "id": 123456,
                    "name": "Public Lamp",
                    "brand": "LightCo",
                    "totalQuantity": 3,
                    "sizes": [{"price": {"product": 150000, "basic": 200000}}],
                }
            ]
        }
        return 200, json.dumps(payload), None

    monkeypatch.setattr(server, "_safe_get_text", _public_fetch)
    res = await server.wb_card([123456])
    assert res.meta.source_tier == ""
    assert res.items[0].price_rub == 1500.0


@pytest.mark.req("R-OFFICIAL-API-OPTIN.honest-routing")
async def test_wb_official_mode_without_key_raises_auth_missing(monkeypatch):
    monkeypatch.setenv("WB_API_MODE", "official")
    with pytest.raises(ToolError) as excinfo:
        await server.wb_card([123456])
    err = json.loads(str(excinfo.value))
    assert err["error"] == "auth_missing"
    assert "WB_API_KEY" in err["message"]


@pytest.mark.req("R-OFFICIAL-API-OPTIN.honest-routing", "R-NO-FABRICATION")
async def test_wb_card_official_api_merges_content_and_prices_and_preserves_null_price(monkeypatch):
    from wb_connector import official_api

    monkeypatch.setenv("WB_API_KEY", _SECRET_TOKEN)
    monkeypatch.setenv("WB_API_MODE", "official")

    seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("Authorization") == _SECRET_TOKEN
        seen.append((request.method, f"{request.url.host}{request.url.path}"))
        if request.url.host == "content-api.wildberries.ru":
            assert request.method == "POST"
            assert request.url.path == "/content/v2/get/cards/list"
            return httpx.Response(
                200,
                json={
                    "cards": [
                        {
                            "nmID": 1001,
                            "imtID": 9001,
                            "vendorCode": "SKU-1",
                            "brand": "DemoBrand",
                            "title": "Demo Kettle",
                            "subjectName": "Kettles",
                            "characteristics": [{"id": 1, "name": "Цвет", "value": ["чёрный"]}],
                        },
                        {
                            "nmID": 1002,
                            "imtID": 9002,
                            "vendorCode": "SKU-2",
                            "brand": "DemoBrand",
                            "title": "Unpriced Kettle",
                            "subjectName": "Kettles",
                        },
                    ],
                    "cursor": {"total": 2},
                },
            )
        if request.url.host == "discounts-prices-api.wildberries.ru":
            assert request.method == "GET"
            assert request.url.path == "/api/v2/list/goods/filter"
            return httpx.Response(
                200,
                json={
                    "data": {
                        "listGoods": [
                            {
                                "nmID": 1001,
                                "vendorCode": "SKU-1",
                                "currencyIsoCode4217": "RUB",
                                "discount": 20,
                                "sizes": [
                                    {
                                        "sizeID": 10,
                                        "price": 5000,
                                        "discountedPrice": 4000,
                                        "clubDiscountedPrice": 3800,
                                    }
                                ],
                            },
                            {
                                "nmID": 1002,
                                "vendorCode": "SKU-2",
                                "currencyIsoCode4217": "RUB",
                                "discount": 0,
                                "sizes": [{"sizeID": 11, "price": 0, "discountedPrice": 0}],
                            },
                        ]
                    },
                    "error": False,
                },
            )
        raise AssertionError(f"unexpected request {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        monkeypatch.setattr(official_api, "_build_client", lambda **kw: client)
        res = await server.wb_card([1001, 1002])

    assert ("POST", "content-api.wildberries.ru/content/v2/get/cards/list") in seen
    assert ("GET", "discounts-prices-api.wildberries.ru/api/v2/list/goods/filter") in seen
    assert res.meta.source_tier == "official_api"
    assert res.count == 2
    first, second = res.items
    assert first.nm_id == 1001
    assert first.name == "Demo Kettle"
    assert first.price_rub == 4000.0
    assert first.price_original_rub == 5000.0
    assert first.wallet_price_rub is None  # clubDiscountedPrice is WB Club, NEVER WB Wallet
    assert first.transport == "official_api"
    assert second.nm_id == 1002
    assert second.price_rub is None  # 0 must NEVER become 0.0
    assert second.in_stock is False


@pytest.mark.req("R-OFFICIAL-API-OPTIN.honest-routing")
async def test_wb_reviews_and_questions_official_api_strip_personal_names(monkeypatch):
    from wb_connector import official_api

    monkeypatch.setenv("WB_API_KEY", _SECRET_TOKEN)
    monkeypatch.setenv("WB_API_MODE", "official")

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("Authorization") == _SECRET_TOKEN
        assert request.url.host == "feedbacks-api.wildberries.ru"
        if request.url.path == "/api/v1/feedbacks":
            assert request.url.params.get("take") == "5000"
            answered = request.url.params.get("isAnswered") == "true"
            rows = (
                [
                    {
                        "id": "fb-1",
                        "userName": "Иван Петров",
                        "text": "Отличный товар",
                        "pros": "Тихий",
                        "cons": "",
                        "productValuation": 5,
                        "createdDate": "2026-11-01T10:00:00Z",
                        "productDetails": {"nmId": 1001, "imtId": 9001},
                    }
                ]
                if answered
                else []
            )
            return httpx.Response(200, json={"data": {"feedbacks": rows}, "error": False})
        if request.url.path == "/api/v1/questions":
            answered = request.url.params.get("isAnswered") == "true"
            rows = (
                [
                    {
                        "id": "q-1",
                        "text": "Какая длина кабеля?",
                        "createdDate": "2026-11-02T10:00:00Z",
                        "answer": {"text": "1.5 метра", "createDate": "2026-11-02T12:00:00Z"},
                        "productDetails": {"nmId": 1001, "imtId": 9001},
                    }
                ]
                if answered
                else []
            )
            return httpx.Response(200, json={"data": {"questions": rows}, "error": False})
        raise AssertionError(f"unexpected {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        monkeypatch.setattr(official_api, "_build_client", lambda **kw: client)
        reviews = await server.wb_reviews(9001, limit=10)
        questions = await server.wb_questions(9001, limit=10)

    assert reviews.meta.source_tier == "official_api"
    assert reviews.host_used == "feedbacks-api.wildberries.ru"
    assert reviews.feedback_count is None  # store-wide capped fetch is never reported as total
    assert any("official_api_partial_reviews" in w for w in reviews.meta.warnings)
    assert len(reviews.feedbacks) == 1
    assert reviews.feedbacks[0].rating == 5
    assert "Иван" not in json.dumps(reviews.model_dump(), ensure_ascii=False)

    assert questions.meta.source_tier == "official_api"
    assert questions.returned == 1
    assert questions.questions[0].answered is True
    assert questions.questions[0].nm_id == 1001


@pytest.mark.req("R-OFFICIAL-API-OPTIN.honest-routing")
async def test_wb_search_auto_mode_stays_public_and_official_mode_declares_seller_scope(monkeypatch):
    from wb_connector import official_api

    monkeypatch.setenv("WB_API_KEY", _SECRET_TOKEN)
    monkeypatch.setenv("WB_API_MODE", "auto")

    async def _public_search(client, url, *args, **kwargs):
        assert "search.wb.ru" in url
        return (
            200,
            json.dumps(
                {
                    "products": [
                        {
                            "id": 555,
                            "name": "Public Result",
                            "brand": "Pub",
                            "totalQuantity": 4,
                            "sizes": [{"price": {"product": 120000, "basic": 150000}}],
                        }
                    ],
                    "total": 1,
                }
            ),
            None,
        )

    monkeypatch.setattr(server, "_safe_get_text", _public_search)
    auto_res = await server.wb_search("чайник")
    assert auto_res.meta is not None
    assert auto_res.meta.source_tier == ""
    assert any("official_api_unsupported" in w for w in auto_res.meta.warnings)

    monkeypatch.setenv("WB_API_MODE", "official")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "content-api.wildberries.ru":
            body = json.loads(request.content.decode("utf-8"))
            assert body["settings"]["filter"]["textSearch"] == "чайник"
            return httpx.Response(
                200,
                json={
                    "cards": [{"nmID": 1001, "imtID": 9001, "brand": "Own", "title": "Чайник Own"}],
                    "cursor": {"total": 1},
                },
            )
        return httpx.Response(
            200,
            json={"data": {"listGoods": [{"nmID": 1001, "sizes": [{"price": 3000, "discountedPrice": 2500}]}]}},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        monkeypatch.setattr(official_api, "_build_client", lambda **kw: client)
        off_res = await server.wb_search("чайник")

    assert off_res.meta is not None
    assert off_res.meta.source_tier == "official_api"
    assert any("official_api_seller_catalog_only" in w for w in off_res.meta.warnings)
    assert off_res.items[0].price_rub == 2500.0


@pytest.mark.req("R-OFFICIAL-API-OPTIN.honest-routing", "R-OFFICIAL-API-OPTIN.secret-hygiene")
@pytest.mark.parametrize(
    ("status", "body", "expected_code"),
    [
        (401, f"bad token {_SECRET_TOKEN}", "auth_missing"),
        (403, f"scope missing {_SECRET_TOKEN}", "permission_denied"),
        (429, "slow down", "rate_limited"),
        (200, '{"unexpected": "shape"}', "parser_drift"),
    ],
)
async def test_wb_official_errors_classify_honestly_and_never_leak_token(
    caplog, monkeypatch, status, body, expected_code
):
    from wb_connector import official_api

    monkeypatch.setenv("WB_API_KEY", _SECRET_TOKEN)
    monkeypatch.setenv("WB_API_MODE", "official")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, text=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        monkeypatch.setattr(official_api, "_build_client", lambda **kw: client)
        with caplog.at_level(logging.DEBUG), pytest.raises(ToolError) as excinfo:
            await server.wb_card([1001])

    err = json.loads(str(excinfo.value))
    assert err["error"] == expected_code
    assert _SECRET_TOKEN not in str(excinfo.value)
    assert _SECRET_TOKEN not in caplog.text


@pytest.mark.req("R-OFFICIAL-API-OPTIN.secret-hygiene", "R-OFFICIAL-API-OPTIN.keyless-default")
async def test_wb_settings_ignores_dotenv_and_handles_mode_variants(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text(f"WB_API_KEY={_SECRET_TOKEN}\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    settings = WBSettings().model_copy(update={"transport": "api"})
    dumped = json.dumps(settings.model_dump(mode="json"))
    assert _SECRET_TOKEN not in repr(settings)
    assert _SECRET_TOKEN not in dumped

    async def _public_fetch(client, url, *args, **kwargs):
        return (
            200,
            json.dumps(
                {
                    "products": [
                        {
                            "id": 123456,
                            "name": "Keyless WB Lamp",
                            "brand": "LightCo",
                            "totalQuantity": 2,
                            "sizes": [{"price": {"product": 150000, "basic": 200000}}],
                        }
                    ]
                }
            ),
            None,
        )

    monkeypatch.setattr(server, "_settings", settings)
    monkeypatch.setattr(server, "_safe_get_text", _public_fetch)
    res = await server.wb_card([123456])
    assert res.meta.source_tier == ""

    # Uppercase and mistyped modes must never crash WBSettings() at startup.
    monkeypatch.setenv("WB_API_MODE", "OFFICIAL")
    assert WBSettings().api_mode == "OFFICIAL"
    monkeypatch.setenv("WB_API_MODE", "typo_mode")
    assert WBSettings().api_mode == "typo_mode"
    with pytest.raises(ToolError) as excinfo:
        await server.wb_card([123456])
    assert json.loads(str(excinfo.value))["error"] == "bad_request"


@pytest.mark.req("R-OFFICIAL-API-OPTIN.honest-routing")
async def test_wb_card_auto_mode_falls_back_to_public_web_for_third_party_sku(monkeypatch):
    from wb_connector import official_api

    monkeypatch.setenv("WB_API_KEY", _SECRET_TOKEN)
    monkeypatch.setenv("WB_API_MODE", "auto")

    def empty_cards(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"cards": [], "cursor": {"total": 0}})

    async def _public_fetch(client, url, *args, **kwargs):
        assert "card.wb.ru" in url
        payload = {
            "products": [
                {
                    "id": 777888,
                    "name": "Third-Party WB Item",
                    "brand": "Other",
                    "totalQuantity": 2,
                    "sizes": [{"price": {"product": 99900, "basic": 120000}}],
                }
            ]
        }
        return 200, json.dumps(payload), None

    monkeypatch.setattr(server, "_safe_get_text", _public_fetch)
    async with httpx.AsyncClient(transport=httpx.MockTransport(empty_cards)) as client:
        monkeypatch.setattr(official_api, "_build_client", lambda **kw: client)
        res = await server.wb_card([777888])

    assert res.meta.source_tier == ""
    assert res.items[0].price_rub == 999.0
    assert any("official_api_fallback" in w for w in res.meta.warnings)
