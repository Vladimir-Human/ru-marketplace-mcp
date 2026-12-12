"""Shared early detection of anti-bot challenge pages and rate-limit walls.

One pure source of truth for every HTTP and CDP connector: detect challenge URLs,
HTML interstitials, rendered extractor challenge payloads and HTML 429 walls BEFORE
a response reaches any catalog parser or triggers secondary requests. Never solves,
automates or bypasses a challenge — only classifies it early so the operator can
clear it cleanly via browser handoff or ``marketplace-mcp unblock``.
"""
# START_MODULE_CONTRACT
# PURPOSE: Centralize positive-evidence challenge and rate-limit detection across HTTP and CDP connectors.
# SCOPE: Pure URL/HTML/payload classifiers and typed error builders; no network, no browser I/O, no CAPTCHA solving.
# DEPENDS: mcp_core.errors; stdlib collections,collections.abc,dataclasses,json,re,typing,urllib.parse.
# LINKS: M-CHALLENGE; M-ERRORS; M-KIT; M-SOURCES; R-EARLY-BLOCK-HANDOFF; R-CHALLENGE-ACTION; R-ERRORS.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# BOT_CHECK_PATH: Shared anti-bot interstitial path (/xpvnsulc/) used by Lamoda, Megamarket and Cian.
# ChallengeMatch: Canonical challenge_type and bounded diagnostic reason.
# on_bot_check_page: Return True when a URL path starts with BOT_CHECK_PATH.
# detect_challenge_url: Detect positive challenge routes (/xpvnsulc/, /punish, /showcaptcha, /cdn-cgi/challenge-platform, abt/captcha/cf_chl).
# detect_challenge_html: Detect Cloudflare, SmartCaptcha, Qrator, x5sec, ServicePipe and verify-human HTML walls.
# detect_rate_limit_html: Detect HTTP-429 / Too-Many-Requests HTML walls returned with HTTP 200 or 429.
# detect_challenge_json: Detect positive CAPTCHA URLs, challenge redirects or explicit flags in JSON error payloads.
# detect_challenge_page_payload: Detect positive challenge signals on rendered CDP extractor dict payloads.
# classify_non_json_response: Map non-JSON challenge or 429 HTML bodies to ChallengeRequiredError or RateLimitedError.
# classify_http_challenge: Map HTTP challenge HTML or JSON bodies to ChallengeRequiredError without leaking raw URLs/bodies.
# classify_nav_blocked: Map NavBlocked challenge URLs and optional 429 statuses to typed connector errors.
# END_MODULE_MAP

from __future__ import annotations

import json
import re
import urllib.parse
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from mcp_core.errors import ChallengeRequiredError, RateLimitedError

__all__ = [
    "BOT_CHECK_PATH",
    "ChallengeMatch",
    "classify_http_challenge",
    "classify_nav_blocked",
    "classify_non_json_response",
    "detect_challenge_html",
    "detect_challenge_json",
    "detect_challenge_page_payload",
    "detect_challenge_url",
    "detect_rate_limit_html",
    "on_bot_check_page",
]

# Lamoda, Megamarket and Cian put their anti-bot check (a picture slider a human
# passes) under this path and keep the wanted page in `back_location`.
BOT_CHECK_PATH = "/xpvnsulc/"

_HTML_PREFIX_LIMIT = 32_768
_TITLE_OPEN_RE = re.compile(r"<title\b[^<>]*>", re.IGNORECASE)
_TITLE_CLOSE_RE = re.compile(r"</title\s*>", re.IGNORECASE)
_BLOCK_OPEN_RE = re.compile(r"<(script|style|noscript)\b[^<>]*>", re.IGNORECASE)
_STRIP_TAGS_RE = re.compile(r"<[^<>]+>")
_HTML_LOOKALIKE_RE = re.compile(r"<!doctype\s+html|<html\b|<head\b|<title\b|<body\b", re.IGNORECASE)

# Positive URL path/query signatures for challenge interstitials.
_PUNISH_PATH_RE = re.compile(r"(?:^|/)punish(?:/|$|\?)", re.IGNORECASE)
_SHOWCAPTCHA_PATH_RE = re.compile(r"(?:^|/)showcaptcha(?:/|$)", re.IGNORECASE)
_CF_PATH_RE = re.compile(r"/cdn-cgi/challenge-platform(?:/|$)", re.IGNORECASE)
_OZON_ABT_PATH_RE = re.compile(
    r"^/(?:__ozon/)?abt[-_]?(?:complaints|challenge)(?:/|$)|^/abt/challenge(?:/|$)",
    re.IGNORECASE,
)
_GENERIC_CAPTCHA_PATH_RE = re.compile(r"/(?:api/)?(?:captcha|antibot|challenge)(?:/|$)", re.IGNORECASE)
_CATALOG_URL_PREFIXES = ("/product/", "/search", "/category/", "/brand/", "/seller/", "/catalog/")
_JSON_BODY_MAX_CHARS = 262_144
_CAPTCHA_URL_KEYS = frozenset({"captchaurl", "challengeurl", "verifyurl", "unblockurl", "antiboturl"})
_GENERIC_URL_KEYS = frozenset({"url", "redirecturl", "redirect", "location", "iframeurl", "actionurl", "href"})
_CHALLENGE_BOOL_KEYS = frozenset({"captcharequired", "iscaptcha", "needcaptcha"})
_CHALLENGE_CODE_KEYS = frozenset({"error", "code", "type"})
_CHALLENGE_CODES = frozenset({"captcha", "captcha_required", "challenge_required"})

# Positive challenge-only vendor HTML markup signatures (never bare "captcha",
# passive Cloudflare /scripts/jsd/main.js beacons, or passive ServicePipe loaders).
_CLOUDFLARE_HTML_RE = re.compile(
    r"cf-browser-verification|cf_chl_opt|/cdn-cgi/challenge-platform/h/[^\"'\s<>]*/orchestrate|"
    r"challenge-running|challenges\.cloudflare\.com/turnstile",
    re.IGNORECASE,
)
_SMARTCAPTCHA_HTML_RE = re.compile(
    r"smartcaptcha|/showcaptcha|checkbox_captcha|smartcaptcha\.yandexcloud\.net",
    re.IGNORECASE,
)
_QRATOR_HTML_RE = re.compile(
    r"qrator_jsid|<script\s[^<>]*?\bsrc=[\"'][^\"'<>]*qrator|\b(?:id|class)=[\"']qrator",
    re.IGNORECASE,
)
_X5SEC_HTML_RE = re.compile(r"x5secdata=|_____tmd_____/punish|rgv587_flag", re.IGNORECASE)
_SERVICEPIPE_HTML_RE = re.compile(
    r"x-sp-crid|id_sp_challenge|sp-challenge|id_captcha_frame_div|servicepipe\.tech/static/checkjs/",
    re.IGNORECASE,
)

# Vendor-specific document titles (safe before generic product/length guards).
_VENDOR_TITLE_PATTERNS: tuple[tuple[re.Pattern[str], str, str], ...] = (
    (
        re.compile(r"just\s+a\s+moment|attention\s+required!\s*\|\s*cloudflare", re.IGNORECASE),
        "cloudflare",
        "Cloudflare challenge title",
    ),
    (
        re.compile(r"\bsmartcaptcha\b", re.IGNORECASE),
        "smartcaptcha",
        "SmartCaptcha challenge title",
    ),
    (
        re.compile(r"\bqrator\b", re.IGNORECASE),
        "qrator",
        "Qrator challenge title",
    ),
    (
        re.compile(r"ddos-guard", re.IGNORECASE),
        "anti_bot",
        "DDoS-Guard challenge title",
    ),
)

# Generic human-check titles (checked only AFTER the product-page/price guard and short-body gate,
# and anchored so product/book/movie titles like "Книга «Я не робот» — купить" or
# "Доступ ограничен — сериал DVD — Авито" never false-positive).
_GENERIC_TITLE_PATTERNS: tuple[tuple[re.Pattern[str], str, str], ...] = (
    (
        re.compile(
            r"^\s*(?:ой[!.,]?\s+)?(?:вы\s+не\s+робот|робот\s+ли\s+вы)[?!.\s]*$",
            re.IGNORECASE,
        ),
        "smartcaptcha",
        "SmartCaptcha challenge title",
    ),
    (
        re.compile(
            r"^\s*(?:ой[!.,]?\s+)?(?:"
            r"доступ\s+ограничен(?:\s*[:\-—|]\s*проблема\s+с\s+ip)?|"
            r"проверка\s+браузера|подтвердите,\s*что\s+вы\s+не\s+робот|"
            r"проверка,\s*что\s+вы\s+не\s+робот|пройдите\s+проверку|я\s+не\s+робот|"
            r"verify\s+you\s+are\s+(?:a\s+)?human|are\s+you\s+(?:a\s+)?human|human\s+verification|"
            r"bot\s+protection"
            r")[?!.\s]*$",
            re.IGNORECASE,
        ),
        "captcha",
        "anti-bot verification title",
    ),
)

# Visible-text challenge phrases checked only on HTML pages without catalog/product markers
# or on empty rendered CDP pages (never overriding healthy product grids).
_VISIBLE_CHALLENGE_RE = re.compile(
    r"подтвердите,\s*что\s+вы\s+не\s+робот|проверка,\s*что\s+вы\s+не\s+робот|"
    r"доступ\s+с\s+вашего\s+ip-адреса\s+временно\s+ограничен|введите\s+символы\s+с\s+картинки|"
    r"please\s+verify\s+you\s+are\s+(?:a\s+)?human|verify\s+that\s+you\s+are\s+not\s+a\s+robot|"
    r"verify\s+you\s+are\s+(?:a\s+)?human|are\s+you\s+human|complete\s+the\s+security\s+check|"
    r"проверка\s+браузера|пройдите\s+проверку",
    re.IGNORECASE,
)
_PRODUCT_PAGE_GUARD_RE = re.compile(
    r'"@type"\s*:\s*"Product"|itemprop=["\'](?:price|offers)["\']|'
    r"data-nm-id=|catalog-product__name|data-zone-name=\"productSnippet\"|data-apiary=\"patch\"|"
    r"data-marker=[\"'](?:item-view/|seller-info)|"
    r"class=[\"'][^\"']*(?:x-product-card|product-card|product-buy|price-block)",
    re.IGNORECASE,
)
_PRICE_TEXT_RE = re.compile(r"\d[\d\s\u00a0\u202f]{0,12}\s*[₽¥]")
# Lamoda's refusal page ("Запрос отклонен") is a timed wait (rate_limited), never a human challenge.
_LAMODA_REFUSAL_RE = re.compile(r"запрос\s+отклон", re.IGNORECASE)

# Full rate-limit phrases only (never bare "429", which appears in SKUs/models like "Makita 429").
_RATE_LIMIT_PHRASE_RE = re.compile(
    r"\b429\b\s+too\s+many\s+requests|too\s+many\s+requests|слишком\s+много\s+запросов|превышен\s+лимит\s+запросов",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ChallengeMatch:
    """Positive evidence that an upstream URL, HTML body or rendered page is a challenge wall."""

    challenge_type: str
    reason: str


# START_BLOCK_URL_DETECTION


def on_bot_check_page(url: object) -> bool:
    """Whether ``url`` is the shared anti-bot check page (/xpvnsulc/) rather than the page asked for."""
    if not isinstance(url, str) or not url:
        return False
    try:
        return urllib.parse.urlsplit(url).path.startswith(BOT_CHECK_PATH)
    except ValueError:
        return False


def detect_challenge_url(url: object) -> ChallengeMatch | None:
    """Detect positive anti-bot challenge routes from a URL alone."""
    if not isinstance(url, str) or not url.strip():
        return None
    try:
        parts = urllib.parse.urlsplit(url.strip())
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    path = parts.path or ""
    query = parts.query or ""
    if host == "challenges.cloudflare.com":
        return ChallengeMatch("cloudflare", "Cloudflare challenge host")
    if host.startswith("captcha."):
        return ChallengeMatch("captcha", "CAPTCHA challenge host")
    if path.startswith(BOT_CHECK_PATH):
        return ChallengeMatch("bot_check", "bot-check interstitial (/xpvnsulc/)")
    if _PUNISH_PATH_RE.search(path) or "x5secdata=" in query.lower():
        return ChallengeMatch("x5sec", "x5sec challenge URL")
    if _SHOWCAPTCHA_PATH_RE.search(path):
        return ChallengeMatch("smartcaptcha", "SmartCaptcha URL (/showcaptcha)")
    if _CF_PATH_RE.search(path):
        return ChallengeMatch("cloudflare", "Cloudflare challenge URL")
    for key, _ in urllib.parse.parse_qsl(query, keep_blank_values=True):
        key_low = key.lower()
        if key_low.startswith("__cf_chl_"):
            return ChallengeMatch("cloudflare", "Cloudflare challenge query parameter")
        if key_low == "abt_att":
            return ChallengeMatch("captcha", "Ozon anti-bot challenge URL parameter")
    if not path.lower().startswith(_CATALOG_URL_PREFIXES):
        if _OZON_ABT_PATH_RE.search(path):
            return ChallengeMatch("captcha", "Ozon anti-bot challenge URL")
        if _GENERIC_CAPTCHA_PATH_RE.search(path):
            return ChallengeMatch("captcha", "anti-bot challenge URL")
    return None


# END_BLOCK_URL_DETECTION
# START_BLOCK_HTML_DETECTION


def _extract_title(html: str) -> str:
    open_m = _TITLE_OPEN_RE.search(html)
    if not open_m:
        return ""
    close_m = _TITLE_CLOSE_RE.search(html, open_m.end())
    if not close_m:
        return ""
    return re.sub(r"\s+", " ", html[open_m.end() : close_m.start()]).strip()


def _strip_blocks(html: str) -> str:
    lower = html.lower()
    out: list[str] = []
    cursor = 0
    missing_close: set[str] = set()
    for open_m in _BLOCK_OPEN_RE.finditer(html):
        if open_m.start() < cursor:
            continue
        tag = open_m.group(1).lower()
        if tag in missing_close:
            continue
        close_idx = lower.find(f"</{tag}", open_m.end())
        if close_idx < 0:
            missing_close.add(tag)
            continue
        close_end = html.find(">", close_idx)
        if close_end < 0:
            missing_close.add(tag)
            continue
        out.append(html[cursor : open_m.start()])
        out.append(" ")
        cursor = close_end + 1
    out.append(html[cursor:])
    return "".join(out)


def _visible_html_text(html: str) -> str:
    cleaned = _strip_blocks(html)
    return re.sub(r"\s+", " ", _STRIP_TAGS_RE.sub(" ", cleaned)).strip()


def _match_title(
    title: str,
    *,
    default_type: str = "captcha",
    include_generic: bool = True,
) -> ChallengeMatch | None:
    if not title:
        return None
    patterns = (*_VENDOR_TITLE_PATTERNS, *_GENERIC_TITLE_PATTERNS) if include_generic else _VENDOR_TITLE_PATTERNS
    for pattern, kind, reason in patterns:
        if pattern.search(title):
            resolved = default_type if kind == "captcha" and default_type != "captcha" else kind
            return ChallengeMatch(resolved, reason)
    return None


def detect_challenge_html(body: str | None, *, url: str = "") -> ChallengeMatch | None:
    """Detect a challenge interstitial from a URL or HTML response body.

    JSON payloads return None immediately so listing titles or API fields never trigger
    HTML heuristics. Vendor markup checks require challenge-only markers (excluding
    passive beacons/loaders), and generic titles run only after the product-page guard
    and short-visible-text gate so healthy product pages never false-positive.
    """
    if url_match := detect_challenge_url(url):
        return url_match
    if not isinstance(body, str) or not body.strip():
        return None
    head = body[:_HTML_PREFIX_LIMIT]
    stripped = head.lstrip()
    if stripped.startswith(("{", "[")):
        return None
    if not _HTML_LOOKALIKE_RE.search(head[:4096]):
        return None

    title = _extract_title(head)
    if _CLOUDFLARE_HTML_RE.search(head):
        return ChallengeMatch("cloudflare", "Cloudflare challenge HTML")
    if _SMARTCAPTCHA_HTML_RE.search(head):
        return ChallengeMatch("smartcaptcha", "SmartCaptcha challenge HTML")
    if _X5SEC_HTML_RE.search(head):
        return ChallengeMatch("x5sec", "x5sec challenge HTML")
    if _SERVICEPIPE_HTML_RE.search(head):
        return ChallengeMatch("servicepipe", "ServicePipe challenge HTML")
    if "qrator" in head.lower() and _QRATOR_HTML_RE.search(head):
        return ChallengeMatch("qrator", "Qrator challenge HTML")

    if (title_match := _match_title(title, include_generic=False)) and not _LAMODA_REFUSAL_RE.search(title):
        return title_match

    if _PRODUCT_PAGE_GUARD_RE.search(head):
        return None
    visible = _visible_html_text(head)
    if len(visible) >= 2000 or _LAMODA_REFUSAL_RE.search(visible) or _PRICE_TEXT_RE.search(visible):
        return None
    if (title_match := _match_title(title, include_generic=True)) and not _LAMODA_REFUSAL_RE.search(title):
        return title_match
    if visible and _VISIBLE_CHALLENGE_RE.search(visible):
        return ChallengeMatch("captcha", "anti-bot verification copy in HTML")
    return None


def detect_rate_limit_html(body: str | None) -> bool:
    """Detect an HTML 429 / Too-Many-Requests wall page (never matches JSON or healthy catalogs)."""
    if not isinstance(body, str) or not body.strip():
        return False
    head = body[:_HTML_PREFIX_LIMIT]
    stripped = head.lstrip()
    if stripped.startswith(("{", "[")):
        return False
    if not _HTML_LOOKALIKE_RE.search(head[:4096]):
        return False
    if _PRODUCT_PAGE_GUARD_RE.search(head):
        return False
    visible = _visible_html_text(head)
    if len(visible) >= 2000 or _PRICE_TEXT_RE.search(visible):
        return False
    title = _extract_title(head)
    if title and _RATE_LIMIT_PHRASE_RE.search(title):
        return True
    return bool(visible and _RATE_LIMIT_PHRASE_RE.search(visible))


# END_BLOCK_HTML_DETECTION
# START_BLOCK_PAYLOAD_AND_ERRORS


def detect_challenge_json(data: object) -> ChallengeMatch | None:
    """Detect positive CAPTCHA URLs or challenge flags inside a parsed JSON error body.

    Non-empty ``widgetStates`` or ``items`` immediately return None so real catalog
    responses never false-positive. Walk depth and container count stay strictly bounded.
    """
    if not isinstance(data, Mapping):
        return None
    widget_states = data.get("widgetStates")
    if isinstance(widget_states, Mapping) and widget_states:
        return None
    items = data.get("items")
    if isinstance(items, list) and items:
        return None

    queue: deque[tuple[object, int]] = deque([(data, 0)])
    visited = 0
    seen_ids: set[int] = set()
    while queue and visited < 64:
        node, depth = queue.popleft()
        if id(node) in seen_ids:
            continue
        seen_ids.add(id(node))
        visited += 1
        if isinstance(node, Mapping):
            for key, val in node.items():
                if isinstance(key, str):
                    norm_key = key.lower().replace("_", "").replace("-", "")
                    raw_key = key.lower()
                    if isinstance(val, str):
                        text = val.strip()
                        is_url = text.startswith(("http://", "https://", "/"))
                        if norm_key in _CAPTCHA_URL_KEYS and is_url:
                            matched = detect_challenge_url(text)
                            kind = matched.challenge_type if matched else "captcha"
                            return ChallengeMatch(kind, "CAPTCHA URL in JSON response")
                        if norm_key in _GENERIC_URL_KEYS and is_url and (matched := detect_challenge_url(text)):
                            return matched
                        if raw_key in _CHALLENGE_CODE_KEYS and text.lower() in _CHALLENGE_CODES:
                            return ChallengeMatch("captcha", "challenge flag in JSON response")
                    elif norm_key in _CHALLENGE_BOOL_KEYS and val is True:
                        return ChallengeMatch("captcha", "challenge flag in JSON response")
                if depth < 4 and isinstance(val, (Mapping, Sequence)) and not isinstance(val, (str, bytes, bytearray)):
                    queue.append((val, depth + 1))
        elif isinstance(node, Sequence) and not isinstance(node, (str, bytes, bytearray)) and depth < 4:
            for item in node:
                if isinstance(item, (Mapping, Sequence)) and not isinstance(item, (str, bytes, bytearray)):
                    queue.append((item, depth + 1))
    return None


def detect_challenge_page_payload(
    data: Mapping[str, Any],
    *,
    url: str = "",
    default_type: str = "captcha",
) -> ChallengeMatch | None:
    """Detect positive challenge evidence on a rendered CDP extractor payload dict.

    Honours document-title separation: card payloads carry product names in ``title`` and
    document.title in ``page_title``, so only ``page_title`` is inspected when present.
    Generic titles and body snippets are consulted only when no items/product were extracted.
    """
    if not isinstance(data, Mapping):
        return detect_challenge_url(url) if url else None
    page_url = url or str(data.get("url") or "")
    if url_match := detect_challenge_url(page_url):
        return url_match
    if data.get("qrator_wall") is True:
        return ChallengeMatch("qrator", "Qrator challenge markup")
    if data.get("punish") is True:
        return ChallengeMatch("x5sec", "x5sec challenge page")

    title_field = "page_title" if "page_title" in data else "title"
    doc_title = str(data.get(title_field) or "")
    if title_match := _match_title(doc_title, default_type=default_type):
        return title_match

    items = data.get("items")
    if isinstance(items, list) and items:
        return None
    snippet_field = "challenge_snippet" if "page_title" in data and "challenge_snippet" in data else "body_snippet"
    snippet = data.get(snippet_field)
    if not isinstance(snippet, str) or not snippet.strip() or _LAMODA_REFUSAL_RE.search(snippet):
        return None
    if _SMARTCAPTCHA_HTML_RE.search(snippet):
        return ChallengeMatch("smartcaptcha", "SmartCaptcha text in rendered page")
    if _CLOUDFLARE_HTML_RE.search(snippet):
        return ChallengeMatch("cloudflare", "Cloudflare text in rendered page")
    if _X5SEC_HTML_RE.search(snippet):
        return ChallengeMatch("x5sec", "x5sec marker in rendered page")
    if _VISIBLE_CHALLENGE_RE.search(snippet):
        return ChallengeMatch(default_type, "anti-bot verification copy in rendered page")
    return None


def classify_non_json_response(
    body: str,
    *,
    provider: str,
    what: str,
    tier: str = "",
    url: str = "",
    status_code: int | None = None,
    retry_after_s: float | None = None,
    user_action: str | None = None,
) -> ChallengeRequiredError | RateLimitedError | None:
    """Classify a non-JSON body on a JSON endpoint as challenge_required or rate_limited.

    Returns None for ordinary malformed JSON so real parser drift stays ParserDriftError.
    """
    if status_code == 429 or detect_rate_limit_html(body):
        return RateLimitedError(provider, retry_after_s=retry_after_s)
    match = detect_challenge_html(body, url=url)
    if match is None:
        return None
    via = f" via {tier}" if tier else ""
    return ChallengeRequiredError(
        f"{provider} returned a {match.challenge_type} challenge page instead of {what} JSON{via} ({match.reason}).",
        provider=provider,
        challenge_type=match.challenge_type,
        user_action=user_action,
    )


def classify_http_challenge(
    status_code: int,
    body: str,
    *,
    provider: str,
    what: str,
    tier: str = "",
    url: str = "",
    user_action: str | None = None,
) -> ChallengeRequiredError | None:
    """Classify an HTTP block body (HTML or JSON) as ChallengeRequiredError when positive evidence matches.

    Never includes the raw response body or raw challenge/CAPTCHA URL in the error message.
    """
    match = detect_challenge_url(url) if url else None
    if match is None and isinstance(body, str) and body.strip():
        stripped = body.lstrip()
        if stripped.startswith("{") and len(body) <= _JSON_BODY_MAX_CHARS:
            try:
                parsed = json.loads(body)
            except ValueError:
                parsed = None
            match = detect_challenge_json(parsed) if parsed is not None else None
        else:
            match = detect_challenge_html(body, url=url)
    if match is None:
        return None
    via = f" via {tier}" if tier else ""
    return ChallengeRequiredError(
        f"{provider} returned HTTP {status_code} with a {match.challenge_type} challenge for {what}{via} ({match.reason}).",
        provider=provider,
        challenge_type=match.challenge_type,
        user_action=user_action,
    )


def classify_nav_blocked(
    exc: Exception,
    *,
    provider: str,
    retry_after_s: float | None = None,
    allow_rate_limit: bool = True,
    user_action: str | None = None,
) -> ChallengeRequiredError | RateLimitedError | None:
    """Classify a CDP NavBlocked error when its URL is a challenge or status is 429."""
    final_url = str(getattr(exc, "final_url", "") or "")
    status = getattr(exc, "status", None)
    if match := detect_challenge_url(final_url):
        return ChallengeRequiredError(
            f"{provider} navigation landed on a {match.challenge_type} challenge ({match.reason}).",
            provider=provider,
            challenge_type=match.challenge_type,
            user_action=user_action,
        )
    if allow_rate_limit and status == 429:
        return RateLimitedError(provider, retry_after_s=retry_after_s)
    return None


# END_BLOCK_PAYLOAD_AND_ERRORS
