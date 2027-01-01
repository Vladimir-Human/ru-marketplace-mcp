"""Red-first offline regression tests for early block/challenge detection and unblock handoff.

Every test exercises a real public connector tool, browser_handoff or CLI unblock
entry point with offline transport boundaries. No test imports the new shared helper
directly so the exact same file fails on pre-change code at the reported bug spots
(false parser_drift, redundant secondary requests, corrupted RateLimitedError
provider, cleaning-race failure, duplicate unblock tabs) and passes after the fix.
"""
# START_MODULE_CONTRACT
# PURPOSE: Prove R-EARLY-BLOCK-HANDOFF across all connectors, browser_handoff and unblock CLI.
# SCOPE: Offline fakes at transport/browser boundaries only; real connector/error/handoff/CLI logic.
# DEPENDS: pytest; FastMCP ToolError; workspace connectors; mcp_core errors/handoff; marketplace_connector cli.
# LINKS: M-CHALLENGE; M-ERRORS; M-BROWSER-HANDOFF; M-UNBLOCK; R-EARLY-BLOCK-HANDOFF.
# KEYWORDS: duplicate tab, late cancellation, refusal wall, parser drift.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _err: Parse a raised ToolError JSON envelope.
# test_avito_*: Early challenge/429 detection without false parser_drift or secondary fetch/photos.
# test_ozon_*: Early challenge/429 detection without false parser_drift or secondary composer fetch.
# test_dns_*: Early non-Qrator challenge detection without parser_drift or second render.
# test_citilink_*: Early challenge exit on 429 warmup home page without redundant retry navigation.
# test_aliexpress_*: Clean RateLimitedError provider, landing challenge early exit (0 popups), NavBlocked search.
# test_taobao_*: NavBlocked 429/punish mapping and Cloudflare/Qrator detection without polling.
# test_megamarket_*: Challenge HTML on address suggest stops search with 0 secondary requests.
# test_lamoda_*: GraphQL HTML challenge/refusal/429 and search NavBlocked classification.
# test_wb_dom_*: NavBlocked 429/challenge URL and Cloudflare DOM page exit with 0 reopen.
# test_yandex_*: Lowercase SmartCaptcha/Cloudflare/429 HTML maps to rate_limited, not parser_drift.
# test_cian_*: 200 HTML challenge, 429 rate_limited, card challenge title, selfcheck 200 captchaRequired.
# test_detmir_*: 200 challenge HTML maps to challenge_required with non-broken user_action.
# test_challenge_user_action_*: Non-unblock providers never emit broken `marketplace-mcp unblock <source>`.
# test_handoff_*: Cleanup ownership, waiting caller cancellation and challenge/reveal metadata.
# test_unblock_*: Reuse existing challenge tab when Chrome already running and surface rate-limited sources.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
import json
import re
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastmcp.exceptions import ToolError
from mcp_core.errors import ChallengeRequiredError
from mcp_core.transport import browser_handoff as handoff
from mcp_core.transport import chrome_cdp

CLOUDFLARE_HTML = (
    "<!DOCTYPE html><html><head><title>Just a moment...</title></head>"
    "<body><div id='cf-browser-verification'>Checking your browser</div>"
    "<script src='/cdn-cgi/challenge-platform/h/b/orchestrate/chl_page/v1'></script></body></html>"
)
SMARTCAPTCHA_HTML = (
    "<!DOCTYPE html><html><head><title>Ой! Подтвердите, что вы не робот</title></head>"
    "<body><div class='smartcaptcha'>Подтвердите, что вы не робот</div></body></html>"
)
RATE_LIMIT_HTML = (
    "<!DOCTYPE html><html><head><title>429 Too Many Requests</title></head>"
    "<body><h1>Too Many Requests</h1><p>Попробуйте позже.</p></body></html>"
)
SERVICEPIPE_HTML = (
    "<!DOCTYPE html><html><head><title>Проверка браузера</title></head>"
    "<body><div id='id_sp_challenge'>ServicePipe verification</div></body></html>"
)


def _err(excinfo: pytest.ExceptionInfo[ToolError]) -> dict:
    return json.loads(str(excinfo.value))


def _assert_challenge_meta(error: dict, *, provider: str, unblock_expected: bool = True) -> None:
    assert error["error"] == "challenge_required", error
    assert error["provider"] == provider, error
    assert error["requires_user_action"] is True, error
    assert error["retryable_now"] is False, error
    assert error["retry_when"] == "after_user_confirmation", error
    assert isinstance(error.get("challenge_type"), str) and error["challenge_type"], error
    assert isinstance(error.get("user_action"), str) and error["user_action"], error
    if unblock_expected:
        assert f"marketplace-mcp unblock {provider}" in error["user_action"], error


# ------------------------------------------------------------------ Avito ----


@pytest.mark.req("R-EARLY-BLOCK-HANDOFF.no-false-drift")
@pytest.mark.parametrize("html", [CLOUDFLARE_HTML, SMARTCAPTCHA_HTML], ids=["cloudflare", "smartcaptcha"])
async def test_avito_search_200_challenge_html_is_challenge_required_not_drift(monkeypatch, html):
    from avito_connector import server

    server._cache.clear()
    server._pacer.reset()

    async def fake_fetch(url, ctx):
        return 200, html, "cdp"

    monkeypatch.setattr(server, "_fetch", fake_fetch)
    with pytest.raises(ToolError) as excinfo:
        await server.avito_search("ноутбук")
    _assert_challenge_meta(_err(excinfo), provider="avito")


@pytest.mark.req("R-EARLY-BLOCK-HANDOFF.zero-secondary")
async def test_avito_cdp_fetch_stops_on_challenged_landing_without_api_fetch(monkeypatch):
    from avito_connector import server

    server._cache.clear()
    server._pacer.reset()
    evaluated: list[object] = []

    class ChallengedPage:
        url = "https://www.avito.ru/showcaptcha?retpath=/"

        async def evaluate(self, script, args=None):
            evaluated.append(args)
            raise AssertionError("must not call in-page fetch() on a challenge landing page")

    @asynccontextmanager
    async def fake_open_page(url, wait_ms=0, *, allowed_hosts=None):
        yield ChallengedPage()

    monkeypatch.setattr(server, "_sync_curl_get", lambda *a, **kw: (403, "denied"))
    monkeypatch.setattr(server, "open_page", fake_open_page)
    monkeypatch.setattr(server, "_min_gap", 0.0)

    with pytest.raises(ToolError) as excinfo:
        await server.avito_search("ноутбук")
    _assert_challenge_meta(_err(excinfo), provider="avito")
    assert evaluated == []


@pytest.mark.req("R-EARLY-BLOCK-HANDOFF.no-false-drift", "R-EARLY-BLOCK-HANDOFF.zero-secondary")
async def test_avito_card_challenge_html_stops_before_parser_and_photos(monkeypatch):
    from avito_connector import server

    photo_calls: list[str] = []

    async def fake_fetch_page(url, ctx):
        return 200, CLOUDFLARE_HTML, "cdp"

    def forbidden_photo(url):
        photo_calls.append(url)
        raise AssertionError("must not fetch listing photos on a challenge page")

    monkeypatch.setattr(server, "_fetch_item_page", fake_fetch_page)
    monkeypatch.setattr(server, "_sync_photo_get", forbidden_photo)

    with pytest.raises(ToolError) as excinfo:
        await server.avito_card("1234567890", photos=2)
    error = _err(excinfo)
    _assert_challenge_meta(error, provider="avito")
    assert error["challenge_type"] == "cloudflare"
    assert photo_calls == []


@pytest.mark.req("R-EARLY-BLOCK-HANDOFF.rate-limit")
async def test_avito_http_429_is_rate_limited(monkeypatch):
    from avito_connector import server

    server._cache.clear()
    server._pacer.reset()

    async def fake_fetch(url, ctx):
        return 429, "too-many-requests", "cdp"

    monkeypatch.setattr(server, "_fetch", fake_fetch)
    with pytest.raises(ToolError) as excinfo:
        await server.avito_search("ноутбук")
    error = _err(excinfo)
    assert error["error"] == "rate_limited"
    assert error["provider"] == "avito"
    assert error["status_code"] == 429


# ------------------------------------------------------------------- Ozon ----


@pytest.mark.req("R-EARLY-BLOCK-HANDOFF.no-false-drift")
@pytest.mark.parametrize("tool_kind", ["search", "card", "reviews"])
async def test_ozon_200_challenge_html_is_challenge_required_not_drift(monkeypatch, tool_kind):
    from ozon_connector import server

    server._cache.clear()

    async def fake_fetch_composer(path, ctx):
        return 200, CLOUDFLARE_HTML, "cdp"

    monkeypatch.setattr(server, "_fetch_composer", fake_fetch_composer)
    with pytest.raises(ToolError) as excinfo:
        if tool_kind == "search":
            await server.ozon_search("ноутбук")
        elif tool_kind == "card":
            await server.ozon_card("123456789")
        else:
            await server.ozon_reviews("123456789")
    error = _err(excinfo)
    _assert_challenge_meta(error, provider="ozon")
    assert error["challenge_type"] == "cloudflare"


@pytest.mark.req("R-EARLY-BLOCK-HANDOFF.rate-limit")
@pytest.mark.parametrize("tool_kind", ["search", "card", "reviews"])
async def test_ozon_http_429_is_rate_limited(monkeypatch, tool_kind):
    from ozon_connector import server

    server._cache.clear()

    async def fake_fetch_composer(path, ctx):
        return 429, RATE_LIMIT_HTML, "cdp"

    monkeypatch.setattr(server, "_fetch_composer", fake_fetch_composer)
    with pytest.raises(ToolError) as excinfo:
        if tool_kind == "search":
            await server.ozon_search("ноутбук")
        elif tool_kind == "card":
            await server.ozon_card("123456789")
        else:
            await server.ozon_reviews("123456789")
    error = _err(excinfo)
    assert error["error"] == "rate_limited"
    assert error["provider"] == "ozon"
    assert error["status_code"] == 429


@pytest.mark.req("R-EARLY-BLOCK-HANDOFF.zero-secondary")
async def test_ozon_cdp_fetch_stops_on_challenged_landing_without_composer_fetch(monkeypatch):
    from ozon_connector import server

    server._cache.clear()
    evaluated: list[object] = []

    class ChallengedPage:
        url = "https://www.ozon.ru/cdn-cgi/challenge-platform/h/b/orchestrate"

        async def evaluate(self, script, args=None):
            evaluated.append(args)
            raise AssertionError("must not fetch composer API from a challenged landing tab")

    @asynccontextmanager
    async def fake_open_page(url, *, allowed_hosts=None, **kwargs):
        yield ChallengedPage()

    async def refused_tier1(*a, **kw):
        return 403, "denied"

    monkeypatch.setattr(server, "_run_sync_bounded", refused_tier1)
    monkeypatch.setattr(server, "open_page", fake_open_page)
    monkeypatch.setattr(server, "_min_gap", 0.0)

    with pytest.raises(ToolError) as excinfo:
        await server.ozon_search("ноутбук")
    _assert_challenge_meta(_err(excinfo), provider="ozon")
    assert evaluated == []


# -------------------------------------------------------------------- DNS ----


@pytest.mark.req("R-EARLY-BLOCK-HANDOFF.no-false-drift", "R-EARLY-BLOCK-HANDOFF.zero-secondary")
async def test_dns_search_cloudflare_wall_is_challenge_required_without_second_render(monkeypatch):
    from dns_connector import server

    server._cache.clear()
    renders: list[str] = []

    async def fake_render(url, extract_js, wait_ms, ctx):
        renders.append(url)
        return {"items": [], "title": "Just a moment...", "qrator_wall": False}

    monkeypatch.setattr(server, "_cdp_render", fake_render)
    with pytest.raises(ToolError) as excinfo:
        await server.dns_search("ноутбук")
    error = _err(excinfo)
    _assert_challenge_meta(error, provider="dns")
    assert error["challenge_type"] == "cloudflare"
    assert len(renders) == 1


@pytest.mark.req("R-EARLY-BLOCK-HANDOFF.no-false-drift")
async def test_dns_nav_blocked_challenge_url_is_challenge_required(monkeypatch):
    from dns_connector import server

    server._cache.clear()

    async def fake_render(url, extract_js, wait_ms, ctx):
        raise server.NavBlocked(403, "https://www.dns-shop.ru/cdn-cgi/challenge-platform/check")

    monkeypatch.setattr(server, "_cdp_render", fake_render)
    with pytest.raises(ToolError) as excinfo:
        await server.dns_card("b7a1667f9b19ed20")
    _assert_challenge_meta(_err(excinfo), provider="dns")


# --------------------------------------------------------------- Citilink ----


@pytest.mark.req("R-EARLY-BLOCK-HANDOFF.zero-secondary", "R-EARLY-BLOCK-HANDOFF.no-false-drift")
async def test_citilink_429_warmup_stops_on_non_qrator_challenge_without_retry(monkeypatch):
    from citilink_connector import server

    server._cache.clear()
    navs: list[str] = []

    async def fake_render(url, extract_js, wait_ms):
        navs.append(url)
        if len(navs) == 1:
            raise server.NavBlocked(429, url)
        return {"title": "Just a moment...", "qrator_wall": False}

    monkeypatch.setattr(server, "_render", fake_render)
    with pytest.raises(ToolError) as excinfo:
        await server.citilink_search("ноутбук")
    error = _err(excinfo)
    _assert_challenge_meta(error, provider="citilink")
    assert error["challenge_type"] == "cloudflare"
    assert len(navs) == 2, f"warmup must not issue a third retry navigation after challenge home: {navs}"


# ------------------------------------------------------------- AliExpress ----


@pytest.mark.req("R-EARLY-BLOCK-HANDOFF.rate-limit")
async def test_aliexpress_card_429_sets_canonical_provider_and_retry_after(monkeypatch):
    from aliexpress_connector import server

    server._cache.clear()

    async def blocked_card(url, ctx):
        raise server.NavBlocked(429, url)

    monkeypatch.setattr(server, "_cdp_card", blocked_card)
    with pytest.raises(ToolError) as excinfo:
        await server.aliexpress_card("1005010003103368")
    error = _err(excinfo)
    assert error["error"] == "rate_limited"
    assert error["provider"] == "aliexpress"
    assert error["retry_after_s"] == 30.0


@pytest.mark.req("R-EARLY-BLOCK-HANDOFF.rate-limit", "R-EARLY-BLOCK-HANDOFF.no-false-drift")
@pytest.mark.parametrize(
    ("status", "url", "expected"),
    [
        (429, "https://aliexpress.ru/wholesale?SearchText=watch", "rate_limited"),
        (403, "https://aliexpress.ru/punish?x5secdata=abc", "challenge_required"),
    ],
)
async def test_aliexpress_search_nav_blocked_maps_429_and_punish(monkeypatch, status, url, expected):
    from aliexpress_connector import server

    server._cache.clear()

    async def blocked_search(target, ctx):
        raise server.NavBlocked(status, url)

    monkeypatch.setattr(server, "_cdp_render_search", blocked_search)
    with pytest.raises(ToolError) as excinfo:
        await server.aliexpress_search("часы")
    error = _err(excinfo)
    assert error["error"] == expected
    assert error["provider"] == "aliexpress"


@pytest.mark.req("R-EARLY-BLOCK-HANDOFF.zero-secondary")
async def test_aliexpress_card_stops_on_challenged_landing_without_opening_popup(monkeypatch):
    from aliexpress_connector import server

    server._cache.clear()
    popup_opened: list[str] = []

    class ChallengedLanding:
        url = "https://aliexpress.ru/punish?x5secdata=token"
        context = None

    @asynccontextmanager
    async def fake_open_page(url, **kwargs):
        yield ChallengedLanding()

    @asynccontextmanager
    async def forbidden_popup(opener, url, *, allowed_hosts):
        popup_opened.append(url)
        raise AssertionError("must not open an item popup from a challenged landing tab")
        yield

    monkeypatch.setattr(server, "open_page", fake_open_page)
    monkeypatch.setattr(server, "open_owned_popup", forbidden_popup)
    monkeypatch.setattr(server, "_min_gap", 0.0)

    with pytest.raises(ToolError) as excinfo:
        await server.aliexpress_card("1005010003103368")
    error = _err(excinfo)
    _assert_challenge_meta(error, provider="aliexpress")
    assert error["challenge_type"] == "x5sec"
    assert popup_opened == []


@pytest.mark.req("R-EARLY-BLOCK-HANDOFF.zero-secondary", "R-EARLY-BLOCK-HANDOFF.no-false-drift")
async def test_aliexpress_search_cloudflare_page_stops_after_one_navigation(monkeypatch):
    from aliexpress_connector import server

    server._cache.clear()
    opens: list[str] = []

    class CfPage:
        url = "https://aliexpress.ru/wholesale?SearchText=watch"

        async def evaluate(self, script):
            return json.dumps({"items": [], "punish": False, "page_title": "Just a moment..."})

    @asynccontextmanager
    async def fake_open_page(url, **kwargs):
        opens.append(url)
        yield CfPage()

    monkeypatch.setattr(server, "open_page", fake_open_page)
    monkeypatch.setattr(server, "_min_gap", 0.0)
    monkeypatch.setattr(server, "_SEARCH_RENDER_POLL_S", 0.0)

    with pytest.raises(ToolError) as excinfo:
        await server.aliexpress_search("часы")
    error = _err(excinfo)
    _assert_challenge_meta(error, provider="aliexpress")
    assert error["challenge_type"] == "cloudflare"
    assert len(opens) == 1, f"must not open a second search page after challenge: {opens}"


# ----------------------------------------------------------------- Taobao ----


@pytest.mark.req("R-EARLY-BLOCK-HANDOFF.rate-limit", "R-EARLY-BLOCK-HANDOFF.no-false-drift")
@pytest.mark.parametrize(
    ("status", "url", "expected"),
    [
        (429, "https://s.taobao.com/search?q=phone&page=1", "rate_limited"),
        (403, "https://s.taobao.com/punish?x5secdata=abc", "challenge_required"),
    ],
)
async def test_taobao_nav_blocked_maps_429_and_punish(monkeypatch, status, url, expected):
    from taobao_connector import server

    server._cache.clear()

    async def blocked(target, js, wait_ms, ctx):
        raise server.NavBlocked(status, url)

    monkeypatch.setattr(server, "_cdp_render", blocked)
    with pytest.raises(ToolError) as excinfo:
        await server.taobao_search("phone")
    error = _err(excinfo)
    assert error["error"] == expected
    assert error["provider"] == "taobao"


@pytest.mark.req("R-EARLY-BLOCK-HANDOFF.no-false-drift")
async def test_taobao_search_cloudflare_title_is_challenge_required_not_drift(monkeypatch):
    from taobao_connector import server

    server._cache.clear()

    async def fake_render(url, js, wait_ms, ctx):
        return {
            "items": [],
            "title": "Just a moment...",
            "anchors_total": 0,
            "login_anchors": 0,
            "grid_loading": False,
            "body_snippet": "",
        }

    monkeypatch.setattr(server, "_cdp_render", fake_render)
    with pytest.raises(ToolError) as excinfo:
        await server.taobao_search("phone")
    _assert_challenge_meta(_err(excinfo), provider="taobao")


# ------------------------------------------------------------- Megamarket ----


@pytest.mark.req("R-EARLY-BLOCK-HANDOFF.zero-secondary", "R-EARLY-BLOCK-HANDOFF.no-false-drift")
async def test_megamarket_search_challenge_html_on_address_suggest_fires_zero_secondary_requests(monkeypatch):
    from megamarket_connector import server

    server._cache.clear()
    server._address_cache.clear()
    server._search_params_cache.clear()
    server._pacer.reset()
    monkeypatch.setattr(server, "_USE_PROFILE_ADDRESS", False)
    requests: list[str] = []

    async def fake_cdp_post(api_path, body, ctx):
        requests.append(api_path)
        if api_path == "/addressSuggestService/address/suggest":
            return 200, SERVICEPIPE_HTML
        raise AssertionError(f"secondary request fired after challenge HTML: {api_path}")

    async def forbidden_redirect(url, ctx):
        requests.append(f"redirect:{url}")
        raise AssertionError("must not probe catalog redirect after address suggest returned challenge HTML")

    monkeypatch.setattr(server, "_cdp_post_json", fake_cdp_post)
    monkeypatch.setattr(server, "_final_catalog_url", forbidden_redirect)

    with pytest.raises(ToolError) as excinfo:
        await server.megamarket_search("телефон")
    error = _err(excinfo)
    _assert_challenge_meta(error, provider="megamarket")
    assert error["challenge_type"] == "servicepipe"
    assert requests == ["/addressSuggestService/address/suggest"]


# ----------------------------------------------------------------- Lamoda ----


@pytest.mark.req("R-EARLY-BLOCK-HANDOFF.no-false-drift", "R-EARLY-BLOCK-HANDOFF.zero-secondary")
async def test_lamoda_card_200_challenge_html_is_challenge_required_not_drift(monkeypatch):
    from lamoda_connector import server

    server._cache.clear()

    async def https_200_challenge(query, sku):
        return 200, CLOUDFLARE_HTML

    async def forbidden_cdp(query, ctx):
        raise AssertionError("must not open CDP on 200 challenge response")

    monkeypatch.setattr(server, "_graphql_via_https", https_200_challenge)
    monkeypatch.setattr(server, "_graphql_via_cdp", forbidden_cdp)
    monkeypatch.setattr(server, "_min_gap", 0.0)

    with pytest.raises(ToolError) as excinfo:
        await server.lamoda_card("MP002XM1RMM3")
    _assert_challenge_meta(_err(excinfo), provider="lamoda")


@pytest.mark.req("R-EARLY-BLOCK-HANDOFF.rate-limit", "R-EARLY-BLOCK-HANDOFF.zero-secondary")
async def test_lamoda_card_https_429_stops_as_rate_limited_without_cdp_fallback(monkeypatch):
    from lamoda_connector import server

    server._cache.clear()
    cdp_calls: list[str] = []

    async def https_429(query, sku):
        return 429, RATE_LIMIT_HTML

    async def forbidden_cdp(query, ctx):
        cdp_calls.append(query)
        raise AssertionError("must not open a CDP tab after HTTPS 429")

    monkeypatch.setattr(server, "_graphql_via_https", https_429)
    monkeypatch.setattr(server, "_graphql_via_cdp", forbidden_cdp)
    monkeypatch.setattr(server, "_min_gap", 0.0)

    with pytest.raises(ToolError) as excinfo:
        await server.lamoda_card("MP002XM1RMM3")
    error = _err(excinfo)
    assert error["error"] == "rate_limited"
    assert error["provider"] == "lamoda"
    assert cdp_calls == []


@pytest.mark.req("R-EARLY-BLOCK-HANDOFF.rate-limit", "R-EARLY-BLOCK-HANDOFF.no-false-drift")
@pytest.mark.parametrize(
    ("status", "url", "expected"),
    [
        (429, "https://www.lamoda.ru/catalogsearch/result/?q=nike", "rate_limited"),
        (403, "https://www.lamoda.ru/xpvnsulc/?back_location=https%3A%2F%2Fwww.lamoda.ru%2F", "challenge_required"),
    ],
)
async def test_lamoda_search_nav_blocked_maps_429_and_bot_check(monkeypatch, status, url, expected):
    from lamoda_connector import server

    server._cache.clear()

    async def blocked(query, ctx):
        raise server.NavBlocked(status, url)

    monkeypatch.setattr(server, "_cdp_render_search", blocked)
    with pytest.raises(ToolError) as excinfo:
        await server.lamoda_search("nike")
    error = _err(excinfo)
    assert error["error"] == expected
    assert error["provider"] == "lamoda"


# ----------------------------------------------------------- WB DOM fallback --


@pytest.mark.req("R-EARLY-BLOCK-HANDOFF.rate-limit", "R-EARLY-BLOCK-HANDOFF.no-false-drift")
@pytest.mark.parametrize(
    ("status", "url", "expected"),
    [
        (429, "https://www.wildberries.ru/catalog/0/search.aspx?search=tv", "rate_limited"),
        (403, "https://www.wildberries.ru/showcaptcha?retpath=/", "challenge_required"),
    ],
)
async def test_wb_dom_nav_blocked_maps_429_and_challenge_url(monkeypatch, status, url, expected):
    from wb_connector import dom_transport as dt

    dt._dom_cache.clear()

    @asynccontextmanager
    async def blocked_open(target, **kwargs):
        raise chrome_cdp.NavBlocked(status, url)
        yield

    monkeypatch.setattr(chrome_cdp, "open_page", blocked_open)
    monkeypatch.setattr(dt._settings, "dom_min_gap", 0.0)

    with pytest.raises(ToolError) as excinfo:
        await dt.render(dt.search_url("tv"), dt.SEARCH_EXTRACT_JS, "search")
    error = _err(excinfo)
    assert error["error"] == expected
    assert error["provider"] == "wb"
    if expected == "challenge_required":
        assert "marketplace-mcp unblock wb" not in error["user_action"]


@pytest.mark.req("R-EARLY-BLOCK-HANDOFF.zero-secondary", "R-EARLY-BLOCK-HANDOFF.no-false-drift")
async def test_wb_dom_cloudflare_title_stops_without_reopening_tab(monkeypatch):
    from wb_connector import dom_transport as dt

    dt._dom_cache.clear()
    opens: list[str] = []

    class CfPage:
        url = "https://www.wildberries.ru/catalog/0/search.aspx?search=tv"

        async def evaluate(self, script):
            if script == dt.PROBE_JS:
                return json.dumps({"state": "ok", "captcha": False, "tiles": 0, "priced": 0, "empty": False})
            return json.dumps({"title": "Just a moment...", "url": self.url, "tiles": []})

    @asynccontextmanager
    async def fake_open(target, **kwargs):
        opens.append(target)
        yield CfPage()

    monkeypatch.setattr(chrome_cdp, "open_page", fake_open)
    monkeypatch.setattr(dt._settings, "dom_min_gap", 0.0)
    monkeypatch.setattr(dt._settings, "dom_wait_s", 0.0)

    with pytest.raises(ToolError) as excinfo:
        await dt.render(dt.search_url("tv"), dt.SEARCH_EXTRACT_JS, "search")
    error = _err(excinfo)
    _assert_challenge_meta(error, provider="wb", unblock_expected=False)
    assert "marketplace-mcp unblock wb" not in error["user_action"]
    assert len(opens) == 1, f"must not reopen a second tab after Cloudflare wall: {opens}"


# ----------------------------------------------------------- Yandex Market ----


@pytest.mark.req("R-EARLY-BLOCK-HANDOFF.no-false-drift")
@pytest.mark.parametrize(
    "html",
    [
        "<html><head><title>Ой!</title></head><body><div class='smartcaptcha'>робот</div></body></html>",
        CLOUDFLARE_HTML,
        RATE_LIMIT_HTML,
    ],
    ids=["lowercase-smartcaptcha", "cloudflare", "rate-limit-html"],
)
async def test_yandex_search_challenge_or_rate_limit_html_is_rate_limited_not_drift(monkeypatch, html):
    from yandex_connector import server

    server._cache.clear()

    async def fake_get_text(client, url, **kwargs):
        return 200, html

    monkeypatch.setattr(server, "get_text_with_retries", fake_get_text)
    with pytest.raises(ToolError) as excinfo:
        await server.yandex_search("ноутбук")
    error = _err(excinfo)
    assert error["error"] == "rate_limited"
    assert error["provider"] == "yandex"


# -------------------------------------------------------------------- Cian ----


@pytest.mark.req("R-EARLY-BLOCK-HANDOFF.no-false-drift", "R-EARLY-BLOCK-HANDOFF.rate-limit")
async def test_cian_search_200_challenge_html_and_429_are_typed(monkeypatch):
    from cian_connector import server

    server._cache.clear()
    server._pacer.reset()

    async def fake_cf(query, ctx):
        return 200, CLOUDFLARE_HTML, "cdp"

    monkeypatch.setattr(server, "_fetch_search", fake_cf)
    with pytest.raises(ToolError) as excinfo:
        await server.cian_search("sale")
    _assert_challenge_meta(_err(excinfo), provider="cian")

    async def fake_429(query, ctx):
        return 429, "Too Many Requests", "cdp"

    monkeypatch.setattr(server, "_fetch_search", fake_429)
    with pytest.raises(ToolError) as excinfo:
        await server.cian_search("sale")
    error = _err(excinfo)
    assert error["error"] == "rate_limited"
    assert error["provider"] == "cian"
    assert error["status_code"] == 429


@pytest.mark.req("R-EARLY-BLOCK-HANDOFF.no-false-drift", "R-EARLY-BLOCK-HANDOFF.zero-secondary")
async def test_cian_card_challenge_title_and_selfcheck_200_captcha_are_not_drift(monkeypatch):
    from cian_connector import server

    server._cache.clear()
    card_calls: list[int] = []

    async def fake_card_challenge(offer_id, ctx):
        return (
            200,
            json.dumps(
                {"kind": "no_config", "title": "Just a moment...", "url": "https://www.cian.ru/sale/flat/100000001/"}
            ),
            "cdp",
        )

    monkeypatch.setattr(server, "_fetch_card", fake_card_challenge)
    with pytest.raises(ToolError) as excinfo:
        await server.cian_card("100000001")
    _assert_challenge_meta(_err(excinfo), provider="cian")

    captcha_body = json.dumps({"errors": [{"code": "captchaRequired", "message": "Captcha required"}]})

    async def fake_search_200_captcha(query, ctx):
        return 200, captcha_body, "cdp"

    async def forbidden_card(offer_id, ctx):
        card_calls.append(offer_id)
        raise AssertionError("selfcheck must not fetch a card when search returned captchaRequired")

    monkeypatch.setattr(server, "_fetch_search", fake_search_200_captcha)
    monkeypatch.setattr(server, "_fetch_card", forbidden_card)
    report = await server.cian_selfcheck()
    assert report.status == "inconclusive"
    assert report.checks["search"].state == "inconclusive"
    assert report.checks["search"].reason == "challenge_required"
    assert card_calls == []


@pytest.mark.req("R-EARLY-BLOCK-HANDOFF.no-false-drift", "R-EARLY-BLOCK-HANDOFF.unblock")
async def test_selfchecks_classify_200_challenge_html_and_card_wall_as_challenge_required(monkeypatch):
    from avito_connector import server as avito_server
    from cian_connector import server as cian_server
    from ozon_connector import server as ozon_server

    avito_server._cache.clear()
    ozon_server._cache.clear()
    cian_server._cache.clear()

    async def fake_avito_fetch(url, ctx):
        return 200, SMARTCAPTCHA_HTML, "cdp"

    monkeypatch.setattr(avito_server, "_fetch", fake_avito_fetch)
    avito_report = await avito_server.avito_selfcheck()
    assert avito_report.status == "inconclusive"
    assert avito_report.checks["search"].reason == "challenge_required"

    async def fake_ozon_fetch(path, ctx):
        return 200, CLOUDFLARE_HTML, "cdp"

    monkeypatch.setattr(ozon_server, "_fetch_composer", fake_ozon_fetch)
    ozon_report = await ozon_server.ozon_selfcheck()
    assert ozon_report.status == "inconclusive"
    assert ozon_report.checks["search"].reason == "challenge_required"

    # Cian selfcheck: card probe landing on a challenge page must be inconclusive/challenge_required, never drift.
    fixture = (
        Path(__file__).resolve().parents[3] / "cian-connector" / "tests" / "fixtures" / "search_sale_live.json"
    ).read_text(encoding="utf-8")

    async def fake_cian_search(query, ctx):
        return 200, fixture, "cdp"

    async def fake_cian_card_challenge(offer_id, ctx):
        return (
            200,
            json.dumps({"kind": "no_config", "title": "", "url": "https://www.cian.ru/xpvnsulc/?back_location=/"}),
            "cdp",
        )

    monkeypatch.setattr(cian_server, "_fetch_search", fake_cian_search)
    monkeypatch.setattr(cian_server, "_fetch_card", fake_cian_card_challenge)
    cian_report = await cian_server.cian_selfcheck()
    assert cian_report.status == "inconclusive"
    assert cian_report.checks["search"].state == "healthy"
    assert cian_report.checks["card"].state == "inconclusive"
    assert cian_report.checks["card"].reason == "challenge_required"


# -------------------------------------------------------------- Detsky Mir ----


@pytest.mark.req("R-EARLY-BLOCK-HANDOFF.no-false-drift", "R-EARLY-BLOCK-HANDOFF.metadata")
async def test_detmir_200_challenge_html_is_challenge_required_with_honest_action(monkeypatch):
    from detmir_connector import server

    server._cache.clear()

    async def fake_get_text(client, url, **kwargs):
        return 200, CLOUDFLARE_HTML

    monkeypatch.setattr(server, "get_text_with_retries", fake_get_text)
    with pytest.raises(ToolError) as excinfo:
        await server.detmir_card(123456)
    error = _err(excinfo)
    _assert_challenge_meta(error, provider="detmir", unblock_expected=False)
    assert "marketplace-mcp unblock detmir" not in error["user_action"]


# ----------------------------------------------------------- Error metadata ---


@pytest.mark.req("R-EARLY-BLOCK-HANDOFF.metadata")
@pytest.mark.parametrize("provider", ["wb", "wildberries", "yandex", "yandex_market", "detmir", "detsky_mir"])
def test_challenge_required_never_recommends_unblock_cli_for_non_unblock_providers(provider):
    payload = ChallengeRequiredError("challenge wall", provider=provider, challenge_type="cloudflare").to_dict()
    assert payload["requires_user_action"] is True
    assert payload["retryable_now"] is False
    assert payload["challenge_type"] == "cloudflare"
    assert "marketplace-mcp unblock" not in payload["user_action"]


# --------------------------------------------------------- Browser handoff ----


@pytest.mark.req("R-EARLY-BLOCK-HANDOFF.handoff")
async def test_handoff_cleaning_lease_waits_for_cleanup_and_opens_fresh_page(monkeypatch):
    monkeypatch.setenv("CHROME_CHALLENGE_HANDOFF_S", "30")
    monkeypatch.setattr(chrome_cdp, "HEADLESS", False)
    pages: list[SimpleNamespace] = []
    release_cleanup = asyncio.Event()
    cleanup_entered = asyncio.Event()

    @asynccontextmanager
    async def open_page(url, wait_ms=0, *, allowed_hosts=None):
        page = SimpleNamespace(url=url, closed=False, idx=len(pages))
        pages.append(page)
        try:
            yield page
        finally:
            if page.idx == 0:
                cleanup_entered.set()
                await release_cleanup.wait()
            page.closed = True

    monkeypatch.setattr(chrome_cdp, "open_page", open_page)
    monkeypatch.setattr(chrome_cdp, "reveal_owned_page", AsyncMock(return_value=True))
    monkeypatch.setattr(chrome_cdp, "_hide_chrome_windows", lambda: None)
    try:
        first_payload, expiry = await handoff.read_with_handoff(
            url="https://shop.test/search?q=a",
            wait_ms=0,
            scope="session-clean",
            operation="search",
            read=AsyncMock(return_value={"challenge": "cloudflare"}),
            challenge=lambda p: p.get("challenge"),
            allowed_hosts={"shop.test"},
        )
        assert expiry is not None and first_payload["challenge"] == "cloudflare"
        diag = handoff.handoff_diagnostics()
        assert diag["leases"][0]["challenge_type"] == "cloudflare"
        assert diag["leases"][0]["revealed"] is True

        # Cancel the lease worker so it enters open_page.__aexit__ (cleaning=True, busy=False)
        # while still occupying _leases[key].
        lease = next(iter(handoff._leases.values()))
        assert lease.task is not None
        lease.task.cancel()
        await cleanup_entered.wait()
        assert lease.cleaning is True and lease.busy is False

        fresh_task = asyncio.create_task(
            handoff.read_with_handoff(
                url="https://shop.test/search?q=a",
                wait_ms=0,
                scope="session-clean",
                operation="search",
                read=AsyncMock(return_value={"products": ["fresh"]}),
                challenge=lambda p: p.get("challenge"),
                allowed_hosts={"shop.test"},
            )
        )
        # Let fresh_task advance into waiting for the cleaning lease before releasing cleanup.
        for _ in range(5):
            await asyncio.sleep(0)
        assert not fresh_task.done(), "fresh read must wait for cleaning lease teardown instead of failing early"
        assert len(pages) == 1, "fresh page must not open until the cleaning lease finishes closing"
        release_cleanup.set()
        payload, next_expiry = await asyncio.wait_for(fresh_task, timeout=2.0)
        assert payload == {"products": ["fresh"]}
        assert next_expiry is None
        assert len(pages) == 2 and all(p.closed for p in pages)
    finally:
        release_cleanup.set()
        await handoff.close_handoffs()


@pytest.mark.req("R-EARLY-BLOCK-HANDOFF.handoff")
async def test_handoff_cancelled_waiter_does_not_replace_cleaning_lease(monkeypatch, tmp_path):
    monkeypatch.setenv("CHROME_CHALLENGE_HANDOFF_S", "30")
    monkeypatch.setattr(chrome_cdp, "SCRAPING_PROFILE", str(tmp_path / "test-browser"))
    monkeypatch.setattr(chrome_cdp, "HEADLESS", False)
    monkeypatch.setattr(chrome_cdp, "STEALTH", False)
    monkeypatch.setattr(chrome_cdp, "reveal_owned_page", AsyncMock(return_value=True))
    closing = asyncio.Event()
    release = asyncio.Event()
    waiting = asyncio.Event()
    pages = []

    @asynccontextmanager
    async def open_page(url, wait_ms=0, *, allowed_hosts=None):
        page = SimpleNamespace(url=url, closed=False)
        pages.append(page)
        try:
            yield page
        finally:
            if page is pages[0]:
                closing.set()
                await release.wait()
            page.closed = True

    stop = handoff._stop

    async def observe_stop(lease):
        waiting.set()
        await stop(lease)

    monkeypatch.setattr(chrome_cdp, "open_page", open_page)
    monkeypatch.setattr(handoff, "_stop", observe_stop)
    operation = {"url": "https://shop.test/fixture", "scope": "cancel-clean", "operation": "search"}
    key = handoff._key(**operation)

    def call(reader):
        return handoff.read_with_handoff(
            **operation, wait_ms=0, read=reader, challenge=lambda p: p.get("challenge"), allowed_hosts={"shop.test"}
        )

    async with asyncio.timeout(2):
        _, expiry = await call(AsyncMock(return_value={"challenge": "cloudflare"}))
        assert expiry is not None
        lease = handoff._leases[key]
        worker = lease.task
        assert worker is not None
        try:
            worker.cancel()
            await closing.wait()
            reader = AsyncMock(return_value={"products": ["fresh"]})
            waiter = asyncio.create_task(call(reader))
            await waiting.wait()
            waiter.cancel()
            await asyncio.gather(waiter, return_exceptions=True)
            assert (waiter.cancelled(), len(pages), pages[0].closed) == (True, 1, False)
            assert handoff._leases.get(key) is lease and not worker.done()
            reader.assert_not_called()
        finally:
            release.set()
            await asyncio.gather(worker, return_exceptions=True)
        assert pages[0].closed and lease.requests.empty()
        assert key not in handoff._leases


# ------------------------------------ Negative Fixture Controls (No False Blocks) ----


@pytest.mark.req("R-EARLY-BLOCK-HANDOFF.no-false-drift", "R-EARLY-BLOCK-HANDOFF.rate-limit")
@pytest.mark.parametrize(
    "mutated_title",
    [
        "Пильный диск Makita 429 — купить на Авито",
        "Книга «Я не робот» — купить на Авито",
        "Доступ ограничен — сериал DVD — Авито",
    ],
)
async def test_avito_card_healthy_fixture_with_trigger_title_stays_healthy(monkeypatch, mutated_title):
    from avito_connector import server

    server._cache.clear()
    server._pacer.record_success()
    raw = (
        Path(__file__).resolve().parents[3] / "avito-connector" / "tests" / "fixtures" / "item_page_7924452716.html"
    ).read_text(encoding="utf-8")
    mutated = re.sub(r"<title>.*?</title>", f"<title>{mutated_title}</title>", raw, count=1, flags=re.S)
    assert mutated != raw

    @asynccontextmanager
    async def fake_open_page(url, wait_ms=0, *, allowed_hosts=None):
        page = SimpleNamespace(
            url=url,
            content=AsyncMock(return_value=mutated),
            evaluate=AsyncMock(return_value=None),
        )
        yield page

    monkeypatch.setattr(server, "open_page", fake_open_page)
    monkeypatch.setattr(server, "_polite_wait", AsyncMock())

    card = await server.avito_card("https://www.avito.ru/moskva/telefony/iphone_15_128_gb_sim_esim_7924452716")
    assert card.title
    assert card.price_rub is not None
    assert card.meta.healthy is True
    assert server._pacer.consecutive_refusals == 0


@pytest.mark.req("R-EARLY-BLOCK-HANDOFF.no-false-drift", "R-EARLY-BLOCK-HANDOFF.rate-limit")
@pytest.mark.parametrize(
    "mutated_title",
    [
        "Пильный диск Makita 429 — купить на Яндекс Маркете",
        "Книга «Я не робот» — купить на Яндекс Маркете",
        "Доступ ограничен — сериал DVD — Яндекс Маркет",
    ],
)
async def test_yandex_search_and_card_healthy_fixtures_with_trigger_title_stay_healthy(monkeypatch, mutated_title):
    from yandex_connector import server

    server._cache.clear()
    fixtures = Path(__file__).resolve().parents[3] / "yandex-connector" / "tests" / "fixtures"
    search_html = (fixtures / "search_iphone.html").read_text(encoding="utf-8")
    card_html = (fixtures / "card_washer.html").read_text(encoding="utf-8")
    head = f"<html><head><title>{mutated_title}</title></head>"
    mutated_search = search_html.replace("<html>", head, 1)
    mutated_card = card_html.replace("<html>", head, 1)

    async def fake_get_text_with_retries(client, url, **kw):
        return (200, mutated_search if "/search" in url else mutated_card)

    monkeypatch.setattr(server, "get_text_with_retries", fake_get_text_with_retries)

    search = await server.yandex_search("429")
    assert search.items
    assert any(it.price_rub is not None for it in search.items)
    assert search.meta.healthy is True

    card = await server.yandex_card("763970960")
    assert card.title
    assert card.price_rub is not None
    assert card.meta.healthy is True


# ------------------------------------------------------------ Unblock CLI ----


@pytest.mark.req("R-EARLY-BLOCK-HANDOFF.unblock")
def test_unblock_reuses_existing_challenge_tab_when_chrome_already_running(monkeypatch, capsys):
    from marketplace_connector import cli, unblock

    created_tabs: list[str] = []
    shown_targets: list[str | None] = []

    async def fake_start(*, visible: bool = True) -> dict:
        return {"ok": True, "started": False, "already_running": True, "host": "127.0.0.1", "port": 9222}

    async def fake_open_tabs(urls: list[str]) -> dict:
        created_tabs.extend(urls)
        return {"ok": True, "target_ids": [f"new-{i}" for i in range(len(urls))], "reason": None}

    async def fake_show(*, target_id: str | None = None) -> dict:
        shown_targets.append(target_id)
        return {"ok": True, "reachable": True, "target_id": target_id}

    async def healthy_check(name: str, module: str, tool: str):
        return name, "success", "search:healthy", {"search": {"state": "healthy"}}

    monkeypatch.setattr(chrome_cdp, "start_browser", fake_start)
    monkeypatch.setattr(chrome_cdp, "open_tabs", fake_open_tabs)
    monkeypatch.setattr(chrome_cdp, "show_browser_window", fake_show)
    monkeypatch.setattr(
        chrome_cdp,
        "_cdp_http_json",
        lambda path, *, timeout_s=3.0: [
            {"id": "existing-ozon-challenge", "type": "page", "url": "https://www.ozon.ru/cdn-cgi/challenge-platform/x"}
        ],
    )
    monkeypatch.setattr(cli, "_run_one_selfcheck", healthy_check)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False)
    monkeypatch.setattr(cli.time, "sleep", lambda _s: None)
    monkeypatch.setattr(cli, "_probe_cdp", lambda: (True, "Chrome CDP: reachable."))

    assert cli.cmd_unblock(["ozon", "--wait", "0"]) == 0
    assert created_tabs == [], "must reuse the already-open challenge tab instead of creating a duplicate"
    assert shown_targets == ["existing-ozon-challenge"]
    out = capsys.readouterr().out
    assert f"{unblock.UNBLOCK_PAGES['ozon']} (reused existing tab)" in out


@pytest.mark.req("R-EARLY-BLOCK-HANDOFF.unblock")
def test_unblock_auto_pick_reports_skipped_rate_limited_sources(monkeypatch, capsys):
    from marketplace_connector import cli

    def discovery(only: set[str] | None):
        return [
            (
                "citilink",
                "inconclusive",
                "search:rate_limited",
                {"search": {"state": "inconclusive", "reason": "rate_limited", "retry_after_s": 600.0}},
            )
        ]

    monkeypatch.setattr(cli, "_run_selfchecks", discovery)
    monkeypatch.setattr(chrome_cdp, "start_browser", lambda **kw: (_ for _ in ()).throw(AssertionError("no browser")))

    assert cli.cmd_unblock(["--wait", "0"]) == 0
    out = capsys.readouterr().out
    assert "nothing to unblock" in out
    assert "citilink" in out
    assert "600" in out
