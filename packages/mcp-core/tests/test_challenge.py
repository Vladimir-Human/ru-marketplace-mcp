"""Offline unit tests for shared early block/challenge detection (mcp_core.challenge)."""

from __future__ import annotations

import json

import pytest
from mcp_core.challenge import (
    BOT_CHECK_PATH,
    ChallengeMatch,
    classify_http_challenge,
    classify_nav_blocked,
    classify_non_json_response,
    detect_challenge_html,
    detect_challenge_json,
    detect_challenge_page_payload,
    detect_challenge_url,
    detect_rate_limit_html,
    on_bot_check_page,
)
from mcp_core.errors import ChallengeRequiredError, RateLimitedError
from mcp_core.transport.chrome_cdp import NavBlocked


@pytest.mark.req("R-EARLY-BLOCK-HANDOFF.no-false-drift")
@pytest.mark.parametrize(
    ("url", "expected_type"),
    [
        (f"https://www.lamoda.ru{BOT_CHECK_PATH}?back_location=/catalogsearch/", "bot_check"),
        ("https://megamarket.ru/xpvnsulc/?back_location=/", "bot_check"),
        ("https://www.cian.ru/xpvnsulc/?back_location=%2F", "bot_check"),
        ("https://aliexpress.ru/_____tmd_____/punish?x5secdata=abc", "x5sec"),
        ("https://s.taobao.com/search?x5secdata=xyz", "x5sec"),
        ("https://market.yandex.ru/showcaptcha?retpath=https%3A%2F%2Fmarket.yandex.ru", "smartcaptcha"),
        ("https://www.dns-shop.ru/cdn-cgi/challenge-platform/h/b/orchestrate", "cloudflare"),
    ],
)
def test_detect_challenge_url_identifies_known_interstitial_routes(url: str, expected_type: str) -> None:
    match = detect_challenge_url(url)
    assert isinstance(match, ChallengeMatch)
    assert match.challenge_type == expected_type
    assert match.reason


@pytest.mark.req("R-EARLY-BLOCK-HANDOFF.no-false-drift")
@pytest.mark.parametrize(
    "url",
    [
        "",
        None,
        123,
        "https://www.ozon.ru/search/?text=captcha+guide",
        "https://www.avito.ru/moskva/tovary/punishment-book-123456",
        "https://www.wildberries.ru/catalog/123456/detail.aspx",
        "https://www.dns-shop.ru/search/?q=qrator+router",
    ],
)
def test_detect_challenge_url_ignores_clean_catalog_urls(url: object) -> None:
    assert detect_challenge_url(url) is None
    assert on_bot_check_page(url) is False


@pytest.mark.req("R-EARLY-BLOCK-HANDOFF.no-false-drift")
@pytest.mark.parametrize(
    ("html", "expected_type"),
    [
        (
            "<!doctype html><html><head><title>Just a moment...</title></head>"
            "<body><div id='cf-browser-verification'>Checking your browser</div></body></html>",
            "cloudflare",
        ),
        (
            "<html><head><title>Вы не робот?</title></head>"
            "<body><script src='https://smartcaptcha.yandexcloud.net/captcha.js'></script></body></html>",
            "smartcaptcha",
        ),
        (
            "<!doctype html><html><head><title>Qrator</title></head>"
            "<body><script src='/qrator/challenge.js'></script></body></html>",
            "qrator",
        ),
        (
            "<html><head><title>Security</title></head><body><script>var x5secdata='abc';</script></body></html>",
            "x5sec",
        ),
        (
            "<html><head><title>Check</title></head><body><div id='id_sp_challenge'>x-sp-crid=1</div></body></html>",
            "servicepipe",
        ),
        (
            "<html><head><title>Check</title></head>"
            "<body><div id='id_captcha_frame_div'></div>"
            "<script src='https://servicepipe.tech/static/checkjs/loader.js'></script></body></html>",
            "servicepipe",
        ),
        (
            "<!doctype html><html><head><title>Проверка браузера</title></head>"
            "<body><p>Пожалуйста, подождите</p></body></html>",
            "captcha",
        ),
        (
            "<!doctype html><html><head><title>Security</title></head>"
            "<body><p>Please verify you are a human to continue.</p></body></html>",
            "captcha",
        ),
    ],
)
def test_detect_challenge_html_detects_vendor_and_generic_walls(html: str, expected_type: str) -> None:
    match = detect_challenge_html(html)
    assert match is not None
    assert match.challenge_type == expected_type


@pytest.mark.req("R-EARLY-BLOCK-HANDOFF.no-false-drift")
@pytest.mark.parametrize(
    "body",
    [
        "",
        "not html at all",
        '{"items": [{"title": "Книга Just a moment Qrator SmartCaptcha x5sec"}]}',
        '[{"title": "Подтвердите, что вы не робот"}]',
        # Healthy Yandex page carries a passive captchaService container alongside product snippets.
        "<!doctype html><html><head><title>Яндекс Маркет</title></head>"
        '<body><div id="/content/captchaService"></div>'
        '<article data-zone-name="productSnippet">Sony WH-1000XM5</article></body></html>',
        # Healthy Avito item page with JSON-LD Product mentioning anti-bot words in seller text.
        "<!doctype html><html><head><title>Книга — Авито</title></head>"
        '<body><script type="application/ld+json">{"@type":"Product","name":"Verify you are human book"}</script>'
        "<p>Подтвердите, что вы не робот — роман</p></body></html>",
        # Lamoda refusal page is rate_limited, never challenge_required.
        "<!doctype html><html><head><title>Запрос отклонен</title></head>"
        "<body><h1>Запрос отклонен</h1><p>Попробуйте позже.</p></body></html>",
        # Passive Cloudflare JS-detection beacon on healthy pages must not trigger challenge_required.
        "<!doctype html><html><head><title>Каталог товаров</title></head>"
        "<body><script src='/cdn-cgi/challenge-platform/scripts/jsd/main.js'></script>"
        "<main>Товар 1 — 12 990 ₽</main></body></html>",
        # Passive ServicePipe loader script on healthy pages must not trigger challenge_required.
        "<!doctype html><html><head><title>ОнлайнТрейд — Каталог</title></head>"
        "<body><script src='https://servicepipe.tech/loaders/site.js'></script>"
        "<main>Процессор Intel Core i5 — 19 990 ₽</main></body></html>",
        # Healthy item page whose title contains a generic phrase ("Я не робот" / "Доступ ограничен").
        "<!doctype html><html><head><title>Книга «Я не робот» — купить</title></head>"
        '<body><script type="application/ld+json">{"@type":"Product","name":"Книга Я не робот"}</script>'
        "<p>Цена 790 ₽</p></body></html>",
        # Malformed truncated JSON must return None so real ParserDriftError stays parser_drift.
        '{"offers": [{"id": 1, "price": ',
    ],
)
def test_detect_challenge_html_avoids_false_positives(body: str) -> None:
    assert detect_challenge_html(body) is None


@pytest.mark.req("R-EARLY-BLOCK-HANDOFF.rate-limit")
@pytest.mark.parametrize(
    "html",
    [
        "<!doctype html><html><head><title>429 Too Many Requests</title></head><body>Slow down</body></html>",
        "<html><head><title>Слишком много запросов</title></head><body>Повторите позже</body></html>",
        "<!doctype html><html><head><title>Error</title></head><body><h1>429 Too Many Requests</h1></body></html>",
    ],
)
def test_detect_rate_limit_html_matches_429_pages(html: str) -> None:
    assert detect_rate_limit_html(html) is True


@pytest.mark.req("R-EARLY-BLOCK-HANDOFF.rate-limit")
@pytest.mark.parametrize(
    "body",
    [
        "",
        '{"error": "429 Too Many Requests"}',
        "plain 429 text without html",
        "<!doctype html><html><head><title>Пильный диск Makita 429 — купить</title></head>"
        "<body><h1>Пильный диск Makita 429</h1><p>1 290 ₽</p></body></html>",
        "<!doctype html><html><head><title>429 Too Many Requests — сборник</title></head>"
        '<body><script type="application/ld+json">{"@type":"Product","name":"Album"}</script></body></html>',
        "<!doctype html><html><head><title>Catalog</title></head>"
        '<body><article data-zone-name="productSnippet">Router 429 Too Many Requests Edition</article></body></html>',
    ],
)
def test_detect_rate_limit_html_ignores_json_and_healthy_catalogs(body: str) -> None:
    assert detect_rate_limit_html(body) is False


@pytest.mark.req("R-EARLY-BLOCK-HANDOFF.no-false-drift")
def test_detect_challenge_page_payload_respects_document_title_vs_product_title() -> None:
    # Card payload carries product name in `title` and document.title in `page_title`.
    product_with_trigger_name = {
        "url": "https://www.dns-shop.ru/product/abc/",
        "title": "Роутер Qrator Just a moment",
        "page_title": "Купить роутер в DNS",
        "body_snippet": "В наличии 12 990 ₽",
    }
    assert detect_challenge_page_payload(product_with_trigger_name, default_type="qrator") is None

    # Card payload whose document.title is actually a challenge page triggers immediately.
    challenged_card = {
        "url": "https://www.dns-shop.ru/product/abc/",
        "title": "",
        "page_title": "Just a moment...",
        "body_snippet": "",
    }
    match = detect_challenge_page_payload(challenged_card, default_type="qrator")
    assert match is not None
    assert match.challenge_type == "cloudflare"

    # Healthy search payload with extracted items never trips on body_snippet text.
    healthy_search = {
        "url": "https://www.wildberries.ru/catalog/0/search.aspx?search=book",
        "title": "Wildberries — Поиск",
        "items": [{"nm_id": 1, "title": "Please verify you are human"}],
        "body_snippet": "Please verify you are human",
    }
    assert detect_challenge_page_payload(healthy_search) is None

    # Empty search payload with challenge copy trips cleanly.
    challenged_search = {
        "url": "https://www.wildberries.ru/catalog/0/search.aspx?search=book",
        "title": "Wildberries",
        "items": [],
        "body_snippet": "Подтвердите, что вы не робот",
    }
    match2 = detect_challenge_page_payload(challenged_search)
    assert match2 is not None
    assert match2.challenge_type == "captcha"

    # Lamoda refusal snippet must not be classified as a challenge.
    lamoda_refusal = {
        "url": "https://www.lamoda.ru/catalogsearch/result/?q=nike",
        "title": "Lamoda",
        "items": [],
        "body_snippet": "Запрос отклонен. Повторите попытку позже.",
    }
    assert detect_challenge_page_payload(lamoda_refusal) is None


@pytest.mark.req("R-EARLY-BLOCK-HANDOFF.metadata")
def test_classify_non_json_response_distinguishes_challenge_rate_limit_and_drift() -> None:
    cf_err = classify_non_json_response(
        "<!doctype html><html><head><title>Just a moment...</title></head><body>cf_chl_opt</body></html>",
        provider="ozon",
        what="composer",
        tier="CDP",
    )
    assert isinstance(cf_err, ChallengeRequiredError)
    payload = cf_err.to_dict()
    assert cf_err.challenge_type == "cloudflare"
    assert cf_err.provider == "ozon"
    assert payload["retryable_now"] is False
    assert payload["requires_user_action"] is True
    assert payload["challenge_type"] == "cloudflare"
    assert payload["user_action"]

    rl_err = classify_non_json_response(
        "<html><head><title>429 Too Many Requests</title></head><body></body></html>",
        provider="avito",
        what="search",
        retry_after_s=45.0,
    )
    assert isinstance(rl_err, RateLimitedError)
    assert rl_err.provider == "avito"
    assert rl_err.retry_after_s == 45.0

    # Ordinary malformed JSON must return None so callers keep raising ParserDriftError.
    assert classify_non_json_response("{broken json", provider="ozon", what="composer") is None


@pytest.mark.req("R-EARLY-BLOCK-HANDOFF.metadata")
def test_classify_nav_blocked_handles_challenge_url_and_429_policy() -> None:
    challenge_exc = NavBlocked(403, "https://www.avito.ru/showcaptcha?ret=/")
    err = classify_nav_blocked(challenge_exc, provider="avito")
    assert isinstance(err, ChallengeRequiredError)
    assert err.challenge_type == "smartcaptcha"
    assert err.provider == "avito"

    rl_exc = NavBlocked(429, "https://www.citilink.ru/search/?text=ssd")
    rl_err = classify_nav_blocked(rl_exc, provider="citilink", retry_after_s=600.0)
    assert isinstance(rl_err, RateLimitedError)
    assert rl_err.provider == "citilink"
    assert rl_err.retry_after_s == 600.0

    # When allow_rate_limit=False (e.g. DNS / Ozon policy), 429 returns None for caller handling.
    assert classify_nav_blocked(rl_exc, provider="dns", allow_rate_limit=False) is None

    # Bare 403 on normal URL returns None so caller keeps its transport_down handling.
    bare_403 = NavBlocked(403, "https://www.ozon.ru/search/?text=phone")
    assert classify_nav_blocked(bare_403, provider="ozon") is None


@pytest.mark.req("R-EARLY-BLOCK-HANDOFF.http-403-challenge", "R-EARLY-BLOCK-HANDOFF.no-false-drift")
@pytest.mark.parametrize(
    ("url", "expected_type"),
    [
        ("https://challenges.cloudflare.com/turnstile/v0/api.js", "cloudflare"),
        ("https://captcha.ozon.ru/check?foo=1", "captcha"),
        ("https://www.ozon.ru/?__cf_chl_tk=abc123", "cloudflare"),
        ("https://www.ozon.ru/abt?abt_att=1", "captcha"),
        ("https://www.ozon.ru/__ozon/abt-complaints/v1/verify", "captcha"),
        ("https://www.ozon.ru/abt/challenge/step", "captcha"),
        ("https://www.ozon.ru/api/captcha/init", "captcha"),
        ("https://www.ozon.ru/antibot/check", "captcha"),
    ],
)
def test_detect_challenge_url_handles_cf_and_ozon_abt_routes(url: str, expected_type: str) -> None:
    match = detect_challenge_url(url)
    assert match is not None
    assert match.challenge_type == expected_type


@pytest.mark.req("R-EARLY-BLOCK-HANDOFF.http-403-challenge", "R-EARLY-BLOCK-HANDOFF.no-false-drift")
@pytest.mark.parametrize(
    "url",
    [
        "https://www.ozon.ru/search/?text=captcha",
        "https://www.ozon.ru/product/captcha-book-123/",
        "https://www.ozon.ru/seller/captcha-store-123/",
        "https://www.ozon.ru/category/antibot-123/",
        "https://www.ozon.ru/brand/challenge-456/",
    ],
)
def test_detect_challenge_url_guards_catalog_routes(url: str) -> None:
    assert detect_challenge_url(url) is None


@pytest.mark.req("R-EARLY-BLOCK-HANDOFF.http-403-challenge", "R-EARLY-BLOCK-HANDOFF.no-false-drift")
def test_detect_challenge_json_positive_and_negative_controls() -> None:
    assert detect_challenge_json({"captchaUrl": "https://www.ozon.ru/verify?token=secret"}) is not None
    nested = {"error": {"challenge_url": "https://challenges.cloudflare.com/cdn-cgi/l/chk"}}
    m_nested = detect_challenge_json(nested)
    assert m_nested is not None and m_nested.challenge_type == "cloudflare"
    assert detect_challenge_json({"url": "https://www.ozon.ru/__ozon/abt-complaints/"}) is not None
    assert detect_challenge_json({"captchaRequired": True}) is not None
    assert detect_challenge_json({"code": "challenge_required"}) is not None

    # Negative guards: live widget payloads, plain 403 objects, false flags, non-mappings.
    assert detect_challenge_json({"widgetStates": {"tileGridDesktop-1": "{}"}, "captchaUrl": "https://x.test"}) is None
    assert detect_challenge_json({"items": [{"sku": 1}], "captchaRequired": True}) is None
    assert detect_challenge_json({"error": "forbidden", "message": "Access denied"}) is None
    assert detect_challenge_json({"captchaRequired": False, "captchaUrl": ""}) is None
    assert detect_challenge_json("not-a-dict") is None


@pytest.mark.req("R-EARLY-BLOCK-HANDOFF.http-403-challenge")
def test_classify_http_challenge_redacts_urls_and_ignores_bare_403() -> None:
    secret_url = "https://www.ozon.ru/__ozon/abt-complaints/?abt_att=secret_tok_999"
    json_body = f'{{"error": "blocked", "captchaUrl": "{secret_url}"}}'
    err = classify_http_challenge(403, json_body, provider="ozon", what="search", tier="cdp")
    assert isinstance(err, ChallengeRequiredError)
    assert err.provider == "ozon"
    assert err.challenge_type == "captcha"
    msg_json = json.dumps(err.to_dict())
    assert "secret_tok_999" not in msg_json
    assert "abt-complaints" not in msg_json

    html_body = "<!doctype html><html><head><title>Just a moment...</title></head><body>cf_chl_opt</body></html>"
    html_err = classify_http_challenge(403, html_body, provider="ozon", what="search", tier="cdp")
    assert isinstance(html_err, ChallengeRequiredError)
    assert html_err.challenge_type == "cloudflare"
    assert "cf_chl_opt" not in json.dumps(html_err.to_dict())

    assert classify_http_challenge(403, '{"error": "forbidden"}', provider="ozon", what="search", tier="cdp") is None
    assert classify_http_challenge(403, "", provider="ozon", what="search", tier="cdp") is None
