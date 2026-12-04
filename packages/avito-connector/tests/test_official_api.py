"""Offline tests for opt-in read-only Avito Official OAuth2 API support.

Uses httpx.MockTransport to exercise documented 2025-2026 Avito API endpoints
(/token, /core/v1/accounts/self, /core/v1/items, /core/v1/accounts/{uid}/items/{id}/,
/ratings/v1/info), keyless default preservation, in-memory token caching, null-price
boundary, seller privacy (no email/phone/private person names), and secret redaction.
"""

from __future__ import annotations

import json
import logging

import httpx
import pytest
from avito_connector import server
from avito_connector.settings import AvitoSettings
from fastmcp.exceptions import ToolError

_CLIENT_ID = "avito_cid_665544"
_CLIENT_SECRET = "avito_csec_super_secret_998877"
_RUNTIME_TOKEN = "avito_runtime_bearer_tok_11223344"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for var in ("AVITO_CLIENT_ID", "AVITO_CLIENT_SECRET", "AVITO_API_MODE"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(server, "_cache", server.TTLCache(ttl_s=60, max_entries=64))

    async def _no_wait() -> None:
        return None

    async def _no_cdp(*args, **kwargs):
        raise RuntimeError("offline test: Avito web/CDP transport should not have been called")

    monkeypatch.setattr(server, "_polite_wait", _no_wait)
    monkeypatch.setattr(server, "_fetch_item_page", _no_cdp)
    monkeypatch.setattr(server, "_fetch", _no_cdp)


@pytest.mark.req("R-OFFICIAL-API-OPTIN.keyless-default")
async def test_avito_keyless_default_unchanged(monkeypatch):
    product = {
        "@type": "Product",
        "sku": "4612345678",
        "name": "Public Avito Phone",
        "offers": {"price": "19500", "priceCurrency": "RUB"},
    }
    html = '<script type="application/ld+json">' + json.dumps(product) + "</script>"

    async def _cdp_page(url, ctx):
        return 200, html, "cdp"

    monkeypatch.setattr(server, "_fetch_item_page", _cdp_page)
    res = await server.avito_card("4612345678")
    assert res.title == "Public Avito Phone"
    assert res.price_rub == 19500.0
    assert res.tier_used == "cdp"
    assert res.meta.source_tier == ""


@pytest.mark.req("R-OFFICIAL-API-OPTIN.honest-routing")
async def test_avito_official_mode_missing_creds_raises_auth_missing(monkeypatch):
    monkeypatch.setenv("AVITO_API_MODE", "official")
    with pytest.raises(ToolError) as excinfo:
        await server.avito_card("4612345678")
    err = json.loads(str(excinfo.value))
    assert err["error"] == "auth_missing"
    assert "AVITO_CLIENT_ID" in err["message"]
    assert "AVITO_CLIENT_SECRET" in err["message"]


@pytest.mark.req("R-OFFICIAL-API-OPTIN.honest-routing", "R-NO-FABRICATION", "R-NO-PERSONAL-DATA.avito")
async def test_avito_official_api_card_seller_and_search_with_oauth_cache(monkeypatch):
    from avito_connector import official_api

    official_api.clear_caches()
    monkeypatch.setenv("AVITO_CLIENT_ID", _CLIENT_ID)
    monkeypatch.setenv("AVITO_CLIENT_SECRET", _CLIENT_SECRET)
    monkeypatch.setenv("AVITO_API_MODE", "official")

    token_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal token_calls
        assert request.url.host == "api.avito.ru"
        if request.url.path == "/token":
            token_calls += 1
            body = request.content.decode("utf-8")
            assert "grant_type=client_credentials" in body
            assert f"client_id={_CLIENT_ID}" in body
            assert f"client_secret={_CLIENT_SECRET}" in body
            return httpx.Response(
                200, json={"access_token": _RUNTIME_TOKEN, "expires_in": 86400, "token_type": "Bearer"}
            )
        assert request.headers.get("Authorization") == f"Bearer {_RUNTIME_TOKEN}"
        if request.url.path == "/core/v1/accounts/self":
            return httpx.Response(
                200,
                json={
                    "id": 90012345,
                    "name": "TechStore LLC",
                    "profile_url": "https://www.avito.ru/brands/techstore",
                    "email": "private@example.com",
                    "phone": "+79990001122",
                },
            )
        if request.url.path == "/core/v1/items":
            return httpx.Response(
                200,
                json={
                    "meta": {"page": 1, "per_page": 100},
                    "resources": [
                        {
                            "id": 4612345678,
                            "title": "ThinkPad X1 Carbon",
                            "price": 75000,
                            "status": "active",
                            "url": "https://www.avito.ru/moskva/noutbuki/thinkpad_x1_4612345678",
                            "address": "Москва",
                            "category": {"id": 98, "name": "Ноутбуки"},
                        },
                        {
                            "id": 4612345679,
                            "title": "ThinkPad Free Listing",
                            "price": 0,
                            "status": "active",
                            "url": "https://www.avito.ru/moskva/noutbuki/thinkpad_free_4612345679",
                            "address": "Москва",
                        },
                        {
                            "id": 4612345680,
                            "title": "ThinkPad Old Inactive",
                            "price": 60000,
                            "status": "old",
                            "url": "https://www.avito.ru/moskva/noutbuki/thinkpad_old_4612345680",
                            "address": "Москва",
                        },
                    ],
                },
            )
        if request.url.path == "/core/v1/accounts/90012345/items/4612345678/":
            return httpx.Response(
                200,
                json={
                    "status": "active",
                    "url": "https://www.avito.ru/moskva/noutbuki/thinkpad_x1_4612345678",
                    "start_time": "2026-11-01T10:00:00Z",
                },
            )
        if request.url.path == "/ratings/v1/info":
            return httpx.Response(200, json={"isEnabled": True, "rating": {"score": 4.9, "reviewsCount": 42}})
        raise AssertionError(f"unexpected {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        monkeypatch.setattr(official_api, "_build_client", lambda **kw: client)
        card = await server.avito_card("4612345678", photos=2)
        seller = await server.avito_seller("https://www.avito.ru/brands/techstore")
        srch = await server.avito_search("thinkpad", include_inactive=False)

    # Token minted ONCE and reused in memory across all three tool calls
    assert token_calls == 1

    assert card.item_id == 4612345678
    assert card.title == "ThinkPad X1 Carbon"
    assert card.price_rub == 75000.0
    assert card.availability == "active"
    assert card.photos_status is None  # API does not expose photos; never claim none_on_page
    assert any("official_api_no_photos" in w for w in card.meta.warnings)
    assert card.tier_used == "official_api"
    assert card.meta.source_tier == "official_api"

    assert seller.tier_used == "official_api"
    assert seller.meta.source_tier == "official_api"
    assert seller.seller is not None
    assert seller.seller.name == "TechStore LLC"  # /brands/ company profile allowed
    assert seller.seller.rating_score == 4.9
    assert seller.seller.rating_count == 42
    dumped_seller = json.dumps(seller.model_dump(), ensure_ascii=False)
    assert "private@example.com" not in dumped_seller
    assert "+79990001122" not in dumped_seller

    assert srch.tier_used == "official_api"
    assert srch.meta.source_tier == "official_api"
    assert srch.count == 2
    assert srch.total_count is None  # one-page /core/v1/items scan has no upstream total
    assert srch.excluded_inactive == 1
    assert srch.items[0].price_rub == 75000.0
    assert srch.items[1].price_rub is None  # 0 must NEVER become 0.0
    assert any("official_api_seller_catalog_only" in w for w in srch.meta.warnings)
    assert any("official_api_partial_catalog" in w for w in srch.meta.warnings)


@pytest.mark.req("R-OFFICIAL-API-OPTIN.honest-routing", "R-OFFICIAL-API-OPTIN.secret-hygiene")
@pytest.mark.parametrize(
    ("status", "body", "expected_code"),
    [
        (401, f"invalid client_secret={_CLIENT_SECRET} {_CLIENT_ID}", "auth_missing"),
        (403, f"forbidden Bearer {_RUNTIME_TOKEN}", "permission_denied"),
        (500, f"upstream rejected raw {_RUNTIME_TOKEN} without prefix", "transport_down"),
        (429, "too many requests", "rate_limited"),
        (200, '{"unexpected": true}', "parser_drift"),
    ],
)
async def test_avito_official_errors_classify_and_redact(caplog, monkeypatch, status, body, expected_code):
    from avito_connector import official_api

    official_api.clear_caches()
    monkeypatch.setenv("AVITO_CLIENT_ID", _CLIENT_ID)
    monkeypatch.setenv("AVITO_CLIENT_SECRET", _CLIENT_SECRET)
    monkeypatch.setenv("AVITO_API_MODE", "official")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/token":
            if status == 401:
                return httpx.Response(401, text=body)
            return httpx.Response(200, json={"access_token": _RUNTIME_TOKEN, "expires_in": 3600})
        return httpx.Response(status, text=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        monkeypatch.setattr(official_api, "_build_client", lambda **kw: client)
        with caplog.at_level(logging.DEBUG), pytest.raises(ToolError) as excinfo:
            await server.avito_card("4612345678")

    err = json.loads(str(excinfo.value))
    assert err["error"] == expected_code
    for secret in (_CLIENT_ID, _CLIENT_SECRET, _RUNTIME_TOKEN):
        assert secret not in str(excinfo.value)
        assert secret not in caplog.text


@pytest.mark.req("R-OFFICIAL-API-OPTIN.secret-hygiene", "R-OFFICIAL-API-OPTIN.keyless-default")
async def test_avito_settings_ignores_dotenv_and_handles_mode_variants(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text(
        f"AVITO_CLIENT_ID={_CLIENT_ID}\nAVITO_CLIENT_SECRET={_CLIENT_SECRET}\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    settings = AvitoSettings()
    dumped = json.dumps(settings.model_dump(mode="json"))
    for secret in (_CLIENT_ID, _CLIENT_SECRET):
        assert secret not in repr(settings)
        assert secret not in dumped

    product = {
        "@type": "Product",
        "sku": "4612345678",
        "name": "Keyless Avito Phone",
        "offers": {"price": "19500", "priceCurrency": "RUB"},
    }
    html = '<script type="application/ld+json">' + json.dumps(product) + "</script>"

    async def _cdp_page(url, ctx):
        return 200, html, "cdp"

    monkeypatch.setattr(server, "_settings", settings)
    monkeypatch.setattr(server, "_fetch_item_page", _cdp_page)
    res = await server.avito_card("4612345678")
    assert res.meta.source_tier == ""

    # Uppercase and mistyped modes must never crash AvitoSettings() at startup.
    monkeypatch.setenv("AVITO_API_MODE", "OFFICIAL")
    assert AvitoSettings().api_mode == "OFFICIAL"
    monkeypatch.setenv("AVITO_API_MODE", "typo_mode")
    assert AvitoSettings().api_mode == "typo_mode"
    with pytest.raises(ToolError) as excinfo:
        await server.avito_card("4612345678")
    assert json.loads(str(excinfo.value))["error"] == "bad_request"


@pytest.mark.req("R-OFFICIAL-API-OPTIN.honest-routing")
async def test_avito_selfcheck_bypasses_official_mode(monkeypatch):
    from avito_connector import official_api

    official_api.clear_caches()
    monkeypatch.setenv("AVITO_CLIENT_ID", _CLIENT_ID)
    monkeypatch.setenv("AVITO_CLIENT_SECRET", _CLIENT_SECRET)
    monkeypatch.setenv("AVITO_API_MODE", "official")

    official_calls = 0

    def forbid_official(request: httpx.Request) -> httpx.Response:
        nonlocal official_calls
        official_calls += 1
        raise AssertionError("selfcheck must test web/CDP parsers, not official API")

    product = {
        "@type": "Product",
        "sku": "4612345678",
        "name": "Selfcheck Phone",
        "offers": {"price": "19500", "priceCurrency": "RUB"},
    }
    html = '<script type="application/ld+json">' + json.dumps(product) + "</script>"

    async def _public_search(url, ctx):
        return (
            200,
            json.dumps({"totalCount": 1, "items": [{"id": 4612345678, "title": "Selfcheck Phone", "price": 19500}]}),
            "curl_cffi",
        )

    async def _cdp_page(url, ctx):
        return 200, html, "cdp"

    monkeypatch.setattr(server, "_fetch", _public_search)
    monkeypatch.setattr(server, "_fetch_item_page", _cdp_page)
    async with httpx.AsyncClient(transport=httpx.MockTransport(forbid_official)) as client:
        monkeypatch.setattr(official_api, "_build_client", lambda **kw: client)
        res = await server.avito_selfcheck()

    assert official_calls == 0
    assert res.checks["card"].state == "healthy"


@pytest.mark.req("R-OFFICIAL-API-OPTIN.honest-routing", "R-NO-PERSONAL-DATA.avito")
async def test_avito_official_private_seller_name_is_nulled_and_auto_mode_falls_back(monkeypatch):
    from avito_connector import official_api

    official_api.clear_caches()
    monkeypatch.setenv("AVITO_CLIENT_ID", _CLIENT_ID)
    monkeypatch.setenv("AVITO_CLIENT_SECRET", _CLIENT_SECRET)
    monkeypatch.setenv("AVITO_API_MODE", "official")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/token":
            return httpx.Response(200, json={"access_token": _RUNTIME_TOKEN, "expires_in": 3600})
        if request.url.path == "/core/v1/accounts/self":
            return httpx.Response(
                200,
                json={
                    "id": 90099999,
                    "name": "Сергей Иванов",
                    "profile_url": "https://www.avito.ru/user/90099999/profile",
                    "email": "sergey@example.com",
                    "phone": "+79991112233",
                },
            )
        if request.url.path == "/ratings/v1/info":
            return httpx.Response(200, json={"isEnabled": True, "rating": {"score": 4.7, "reviewsCount": 5}})
        if request.url.path == "/core/v1/items":
            return httpx.Response(200, json={"meta": {"page": 1, "per_page": 100}, "resources": []})
        raise AssertionError(f"unexpected {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        monkeypatch.setattr(official_api, "_build_client", lambda **kw: client)
        seller = await server.avito_seller("https://www.avito.ru/user/90099999/profile")

    assert seller.seller is not None
    assert seller.seller.name is None  # private person name must stay null
    dumped = json.dumps(seller.model_dump(), ensure_ascii=False)
    assert "Сергей" not in dumped
    assert "sergey@example.com" not in dumped

    # Auto mode: third-party item falls back to CDP with info note; search stays public
    monkeypatch.setenv("AVITO_API_MODE", "auto")
    product = {
        "@type": "Product",
        "sku": "4699999999",
        "name": "Third-Party Ad",
        "offers": {"price": "5000", "priceCurrency": "RUB"},
    }
    html = '<script type="application/ld+json">' + json.dumps(product) + "</script>"

    async def _cdp_page(url, ctx):
        return 200, html, "cdp"

    async def _public_search(url, ctx):
        return (
            200,
            json.dumps({"totalCount": 1, "items": [{"id": 4699999999, "title": "Third-Party Ad", "price": 5000}]}),
            "curl_cffi",
        )

    monkeypatch.setattr(server, "_fetch_item_page", _cdp_page)
    monkeypatch.setattr(server, "_fetch", _public_search)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        monkeypatch.setattr(official_api, "_build_client", lambda **kw: client)
        card = await server.avito_card("4699999999")
        srch = await server.avito_search("thinkpad")

    assert card.tier_used == "cdp"
    assert card.meta.source_tier == ""
    assert any("official_api_fallback" in w for w in card.meta.warnings)
    assert srch.tier_used == "curl_cffi"
    assert srch.meta.source_tier == ""
    assert any("official_api_unsupported" in w for w in srch.meta.warnings)
