"""Pure HTML parser and strict URL/currency/privacy validator for FunPay.com.

No network, no asyncio, no FastMCP, no filesystem I/O — pure functions tested
directly against trimmed, privacy-scrubbed live captures using Python's stdlib
``html.parser`` (linear-time, ReDoS-free).

Key FunPay semantics encoded here (verified live 2026-12-04):
  1. **Game/section hierarchy:** ``POST /games/promoFilter`` returns JSON
     ``{"html": "..."}`` listing matching games and their ``/lots/<id>/`` and
     ``/chips/<id>/`` sections.
  2. **Per-unit currency clarity:** ``/chips/<id>/`` tables quote prices per
     unit (e.g. ``Цена/1кк`` in ``.tc-header .tc-price``). ``unit_label`` and
     ``delivery_type="Игровая валюта"`` keep currency quotes distinct from full
     game keys.
  3. **Currency discipline:** Only genuine RUB quotes (``₽`` / ``data-cy="rub"``)
     populate ``price_rub``. Non-RUB quotes (USD/EUR/UAH/KZT) populate
     ``price_native`` + ``currency`` and leave ``price_rub=None``.
  4. **C2C privacy (``R-NO-PERSONAL-DATA``):** Seller usernames, user ids,
     avatars, online status, profile links and buyer reviews are never read or
     returned; only aggregate ``seller_rating`` (``None`` for ``?``) and
     ``seller_review_count`` are parsed.
"""
# START_MODULE_CONTRACT
# PURPOSE: Validate FunPay inputs/URLs and parse promoFilter games, section tables and offer cards purely.
# SCOPE: Pure stdlib HTML parsing, strict host/port guards, currency separation, offer-id verification and privacy exclusion.
# DEPENDS: stdlib html,html.parser,json,re,typing,urllib.parse; mcp_core.kit,mcp_core.resilience; models_output.
# LINKS: M-FUNPAY-PARSER; M-FUNPAY; M-FUNPAY-MODELS; M-RESILIENCE; M-KIT; R-FUNPAY-CONNECTOR; R-NO-FABRICATION; R-NO-PERSONAL-DATA; R-INPUT-TRUST.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# extract_offer_ref: Validate bare/prefixed FunPay offer ids or strict funpay.com offer URLs.
# validate_section_id: Validate a positive FunPay section id.
# build_offer_url / build_section_url: Construct canonical https://funpay.com/... URLs from validated ids.
# parse_price_and_currency: Separate RUB price_rub from non-RUB price_native + currency; never fabricate 0.
# looks_like_wall_html: Detect anti-bot/Cloudflare/DDoS-Guard wall HTML without false positives.
# parse_promo_filter_games: Parse matched FunPay games and /lots/ + /chips/ sections from promoFilter HTML.
# select_section_for_query: Pick the best section and remaining filter tokens for a caller query.
# parse_section_page: Parse /lots/<id>/ or /chips/<id>/ SSR HTML rows with currency/privacy/unit clarity.
# filter_and_sort_items: Filter parsed section offers by text tokens/auto-delivery and apply explicit sort.
# parse_offer_card: Parse /lots/offer or /chips/offer HTML, verify offer id, map stock and aggregate rating.
# END_MODULE_MAP

from __future__ import annotations

import html as html_lib
import json
import re
import urllib.parse
from html.parser import HTMLParser
from typing import Any, Literal

from mcp_core import resilience as R
from mcp_core.kit import page_link

from funpay_connector.models_output import (
    FunpayGameMatchOut,
    FunpaySearchItemOut,
    FunpaySectionRefOut,
)

# START_BLOCK_CONSTANTS_AND_VALIDATION
SITE_BASE = "https://funpay.com"
ALLOWED_HOSTS: tuple[str, ...] = ("funpay.com", "www.funpay.com")
SORT_OPTIONS: frozenset[str] = frozenset({"default", "price_asc", "price_desc"})

_LOT_ID_RE = re.compile(r"^[1-9]\d{3,14}$")
_CHIP_ID_RE = re.compile(r"^[1-9]\d{0,14}(?:-\d{1,12}){2,5}$")
_SECTION_PATH_RE = re.compile(r"^/(?:(?:ru|en|uk)/)?(lots|chips)/([1-9]\d{0,9})/?$", re.IGNORECASE)
_OFFER_PATH_RE = re.compile(r"^/(?:(?:ru|en|uk)/)?(lots|chips)/offer/?$", re.IGNORECASE)
_DATA_OFFER_RE = re.compile(r"^(lot|chip):([0-9-]+)$", re.IGNORECASE)
_RATING_CLASS_RE = re.compile(r"\brating-([1-5])\b")
_LEADING_REVIEWS_RE = re.compile(r"(\d{1,9}(?:[ \u00a0\u202f\u2009]\d{1,3}){0,4})\s*отзыв", re.IGNORECASE)
_ZERO_STOCK_RE = re.compile(r"^\s*0+(?:[.,]0+)?(?:\s*(?:шт|ед|к|кк|k|kk|m|м|g|г|золота|кинар|монет)\.?\b|\s*$)", re.I)
_UNIT_HEADER_RE = re.compile(r"(?:цена|price)\s*/\s*([^\s<>]+)", re.IGNORECASE)
_CHIPS_STOCK_UNIT_RE = re.compile(r"^\s*\d[\d\s.,]*\s+(кк|kk|к|k|млн|тыс)\b", re.IGNORECASE)
_NOT_FOUND_RE = re.compile(r"предложение\s+не\s+найдено|страница\s+не\s+найдена|offer\s+not\s+found|ошибка\s+404", re.I)
_INACTIVE_RE = re.compile(
    r"предложение\s+(?:не\s+активно|недоступно|снято|закрыто|удалено)|продавец\s+заблокирован|"
    r"товар\s+закончился|нет\s+в\s+наличии|offer\s+is\s+(?:unavailable|closed|inactive)",
    re.IGNORECASE,
)

_WALL_MARKERS: tuple[str, ...] = (
    "cf-browser-verification",
    "challenge-platform",
    "__cf_chl_opt",
    "just a moment...",
    "ddos-guard",
    "qrator",
    "smartcaptcha",
    "проверка браузера",
    "доступ ограничен",
)

_CURRENCY_BY_CODE: dict[str, str] = {
    "rub": "RUB",
    "rur": "RUB",
    "₽": "RUB",
    "руб": "RUB",
    "руб.": "RUB",
    "usd": "USD",
    "$": "USD",
    "eur": "EUR",
    "€": "EUR",
    "uah": "UAH",
    "₴": "UAH",
    "грн": "UAH",
    "грн.": "UAH",
    "kzt": "KZT",
    "₸": "KZT",
}

_SECTION_KEYWORD_GROUPS: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    (("ключ", "keys", "key"), ("ключ", "key")),
    (("подар", "gift", "гифт"), ("подар", "gift")),
    (("оффлайн", "offline", "офлайн"), ("оффлайн", "offline", "офлайн")),
    (("пополн", "top-up", "topup", "баланс"), ("пополн", "top", "баланс")),
    (("аккаунт", "account", "акк"), ("аккаунт", "account")),
    (("подписк", "sub", "prime", "прайм"), ("подписк", "prime", "sub")),
    (("скин", "skin"), ("скин", "skin")),
    (("кейс", "case"), ("кейс", "case")),
    (("предмет", "item", "шмот"), ("предмет", "item")),
    (
        ("золот", "gold", "валют", "кинар", "аден", "серебр", "вирт", "монет", "коин"),
        ("золот", "кинар", "аден", "валют", "вирт", "монет", "серебр"),
    ),
    (("донат", "donate"), ("донат", "donate")),
    (("услуг", "service", "буст", "boost", "прокач"), ("услуг", "буст", "прокач", "service")),
    (("регион", "region"), ("регион", "region")),
)


def _has_control_chars(raw: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw)


def _has_control_or_space(raw: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F or ch.isspace() for ch in raw)


def _parse_allowed_url(raw: str, allowed_hosts: tuple[str, ...] = ALLOWED_HOSTS) -> urllib.parse.SplitResult | None:
    """Strictly parse and validate an HTTP(S) URL on ``allowed_hosts`` with standard ports only."""
    if _has_control_chars(raw):
        return None
    cleaned = raw.strip()
    if not cleaned or _has_control_or_space(cleaned) or "\\" in cleaned:
        return None
    if ".." in cleaned or "%2e" in cleaned.lower():
        return None
    if cleaned.startswith("//"):
        return None
    candidate = cleaned if "://" in cleaned else (f"https://{cleaned}" if not cleaned.startswith("/") else "")
    if not candidate:
        return None
    try:
        parts = urllib.parse.urlsplit(candidate)
    except ValueError:
        return None
    if parts.scheme not in {"http", "https"}:
        return None
    if "@" in parts.netloc or parts.username is not None or parts.password is not None:
        return None
    host_port = parts.netloc
    if ":" in host_port:
        raw_host, port_str = host_port.rsplit(":", 1)
        if not port_str.isdigit():
            return None
        port = int(port_str)
        if (parts.scheme == "https" and port != 443) or (parts.scheme == "http" and port != 80):
            return None
    else:
        raw_host = host_port
    if not raw_host or raw_host.startswith(".") or raw_host.endswith(".") or ".." in raw_host:
        return None
    if raw_host.lower() not in {h.lower() for h in allowed_hosts}:
        return None
    return parts


def validate_section_id(section_id: int | str) -> int | None:
    """Validate a positive FunPay section id (1..9_999_999_999)."""
    if isinstance(section_id, bool):
        return None
    if isinstance(section_id, int):
        return section_id if 1 <= section_id <= 9_999_999_999 else None
    if isinstance(section_id, str):
        s = section_id.strip()
        if s.isdigit() and not s.startswith("0") and len(s) <= 10:
            return int(s)
    return None


def extract_offer_ref(
    raw: str,
    *,
    allowed_hosts: tuple[str, ...] = ALLOWED_HOSTS,
) -> tuple[Literal["lots", "chips"], str] | None:
    """Extract a validated ``('lots'|'chips', offer_id)`` pair from an id or FunPay URL."""
    if not isinstance(raw, str) or _has_control_chars(raw):
        return None
    cleaned = raw.strip()
    if not cleaned or _has_control_or_space(cleaned) or "\\" in cleaned:
        return None
    lower = cleaned.lower()
    if lower.startswith(("lot:", "lots:")):
        oid = cleaned.split(":", 1)[1]
        return ("lots", oid) if _LOT_ID_RE.fullmatch(oid) else None
    if lower.startswith(("chip:", "chips:")):
        oid = cleaned.split(":", 1)[1]
        return ("chips", oid) if _CHIP_ID_RE.fullmatch(oid) else None
    if _LOT_ID_RE.fullmatch(cleaned):
        return ("lots", cleaned)
    if _CHIP_ID_RE.fullmatch(cleaned):
        return ("chips", cleaned)
    parts: urllib.parse.SplitResult | None
    if cleaned.startswith("/") and not cleaned.startswith("//"):
        if ".." in cleaned or "%2e" in lower:
            return None
        parts = urllib.parse.urlsplit(cleaned)
    else:
        parts = _parse_allowed_url(cleaned, allowed_hosts)
        if parts is None:
            return None
    path_match = _OFFER_PATH_RE.fullmatch(parts.path)
    if not path_match:
        return None
    kind_raw = path_match.group(1).lower()
    kind: Literal["lots", "chips"] = "chips" if kind_raw == "chips" else "lots"
    qs = urllib.parse.parse_qs(parts.query, keep_blank_values=True)
    ids = qs.get("id")
    if not ids or len(ids) != 1:
        return None
    oid = ids[0].strip()
    if kind == "lots" and _LOT_ID_RE.fullmatch(oid):
        return ("lots", oid)
    if kind == "chips" and _CHIP_ID_RE.fullmatch(oid):
        return ("chips", oid)
    return None


def build_offer_url(offer_kind: Literal["lots", "chips"], offer_id: str) -> str:
    """Build canonical https://funpay.com/{lots|chips}/offer?id=<id> from validated inputs."""
    return f"{SITE_BASE}/{offer_kind}/offer?id={offer_id}"


def build_section_url(section_type: Literal["lots", "chips"], section_id: int) -> str:
    """Build canonical https://funpay.com/{lots|chips}/<id>/ from validated inputs."""
    return f"{SITE_BASE}/{section_type}/{section_id}/"


def detect_currency(text: str | None, *, hint: str | None = None) -> str | None:
    """Detect ISO-4217 currency code from visible glyphs/codes in ``text`` first, else ``hint``."""
    if text:
        lower = text.lower()
        if "₽" in text or re.search(r"\b(?:rub|rur|руб)\b", lower):
            return "RUB"
        if "$" in text or re.search(r"\busd\b", lower):
            return "USD"
        if "€" in text or re.search(r"\beur\b", lower):
            return "EUR"
        if "₴" in text or re.search(r"\b(?:uah|грн)\b", lower):
            return "UAH"
        if "₸" in text or re.search(r"\bkzt\b", lower):
            return "KZT"
    if hint:
        norm_hint = hint.strip().lower()
        if norm_hint in _CURRENCY_BY_CODE:
            return _CURRENCY_BY_CODE[norm_hint]
    return None


def parse_price_and_currency(
    raw_text: str | None,
    *,
    currency_hint: str | None = None,
) -> tuple[float | None, float | None, str | None]:
    """Parse ``(price_rub, price_native, currency)`` with strict RUB-only ``price_rub`` discipline.

    Non-RUB quotes populate ``price_native`` + ``currency`` and leave ``price_rub=None``.
    Missing, zero, decoy or unrecognized-currency quotes return ``(None, None, None)``.
    """
    if not isinstance(raw_text, str) or not raw_text.strip():
        return None, None, None
    currency = detect_currency(raw_text, hint=currency_hint)
    if currency is None:
        return None, None, None
    amount = R.coerce_price(raw_text)
    if amount is None:
        return None, None, None
    if currency == "RUB":
        return amount, amount, "RUB"
    return None, amount, currency


def looks_like_wall_html(body: str) -> bool:
    """Detect genuine WAF/anti-bot wall HTML without flagging normal FunPay pages."""
    head = body.lstrip()[:4000].lower()
    if "funpay" in head and ('class="promo-game' in head or 'class="tc-item' in head or "data-app-data=" in head):
        return False
    return any(marker in head for marker in _WALL_MARKERS)


# END_BLOCK_CONSTANTS_AND_VALIDATION


# START_BLOCK_HTML_HELPERS
def _classes(attrs: dict[str, str | None]) -> set[str]:
    raw = attrs.get("class") or ""
    return {tok for tok in raw.split() if tok}


def _clean_text(parts: list[str]) -> str | None:
    joined = html_lib.unescape("".join(parts))
    return R.flatten_text(joined)


def _extract_breadcrumbs(json_ld_blocks: list[str]) -> tuple[str | None, str | None]:
    """Read (game, category) from FunPay's schema.org BreadcrumbList JSON-LD."""
    for raw in json_ld_blocks:
        try:
            parsed = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            continue
        nodes = parsed if isinstance(parsed, list) else [parsed]
        for node in nodes:
            if not isinstance(node, dict) or node.get("@type") != "BreadcrumbList":
                continue
            elems = node.get("itemListElement")
            if not isinstance(elems, list):
                continue
            names: list[str] = []
            for item in elems:
                if not isinstance(item, dict):
                    continue
                label = R.flatten_text(item.get("name"))
                if not label and isinstance(item.get("item"), dict):
                    label = R.flatten_text(item["item"].get("name"))
                if label:
                    names.append(label)
            if len(names) >= 2:
                return names[0], names[1]
            if len(names) == 1:
                return names[0], None
    return None, None


def _parse_section_link(href: str | None) -> tuple[Literal["lots", "chips"], int, str] | None:
    if not isinstance(href, str) or not href.strip():
        return None
    norm = page_link(href, SITE_BASE, ALLOWED_HOSTS)
    if not norm:
        return None
    parts = _parse_allowed_url(norm, ALLOWED_HOSTS)
    if parts is None:
        return None
    m = _SECTION_PATH_RE.fullmatch(parts.path)
    if not m:
        return None
    sec_type: Literal["lots", "chips"] = "chips" if m.group(1).lower() == "chips" else "lots"
    sec_id = validate_section_id(m.group(2))
    if sec_id is None:
        return None
    return sec_type, sec_id, build_section_url(sec_type, sec_id)


def _parse_review_count(text: str | None) -> int | None:
    if not text:
        return None
    if m := _LEADING_REVIEWS_RE.search(text):
        return R.coerce_count(m.group(1))
    return R.coerce_count(text)


# END_BLOCK_HTML_HELPERS


# START_BLOCK_PROMO_FILTER_PARSER
class _PromoGamesParser(HTMLParser):
    """Stream-parse ``.promo-game-item`` blocks from FunPay promoFilter or homepage HTML."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.games: list[FunpayGameMatchOut] = []
        self._in_item_depth = 0
        self._in_title_depth = 0
        self._in_list_depth = 0
        self._in_link = False
        self._link_href: str | None = None
        self._link_text: list[str] = []
        self._cur_game_id: int | None = None
        self._cur_game: str | None = None
        self._cur_default_href: str | None = None
        self._cur_sections: list[FunpaySectionRefOut] = []
        self._seen_sections: set[tuple[str, int]] = set()

    def handle_starttag(self, tag: str, attrs_list: list[tuple[str, str | None]]) -> None:
        attrs = dict(attrs_list)
        cls = _classes(attrs)
        if tag == "div" and "promo-game-item" in cls and self._in_item_depth == 0:
            self._in_item_depth = 1
            self._cur_game_id = None
            self._cur_game = None
            self._cur_default_href = None
            self._cur_sections = []
            self._seen_sections = set()
            return
        if self._in_item_depth > 0:
            if tag == "div":
                self._in_item_depth += 1
            if tag == "div" and "game-title" in cls and self._in_title_depth == 0:
                self._in_title_depth = 1
                self._cur_game_id = R.coerce_int(attrs.get("data-id"))
            elif self._in_title_depth > 0 and tag == "div":
                self._in_title_depth += 1
            if tag == "ul" and "list-inline" in cls and self._in_list_depth == 0:
                self._in_list_depth = 1
                if self._cur_game_id is None:
                    self._cur_game_id = R.coerce_int(attrs.get("data-id"))
            elif self._in_list_depth > 0 and tag == "ul":
                self._in_list_depth += 1
            if tag == "a" and (self._in_title_depth > 0 or self._in_list_depth > 0):
                self._in_link = True
                self._link_href = attrs.get("href")
                self._link_text = []

    def handle_data(self, data: str) -> None:
        if self._in_link:
            self._link_text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if self._in_item_depth == 0:
            return
        if tag == "a" and self._in_link:
            label = _clean_text(self._link_text)
            if self._in_title_depth > 0:
                self._cur_game = label
                self._cur_default_href = self._link_href
            elif self._in_list_depth > 0 and label:
                parsed = _parse_section_link(self._link_href)
                if parsed is not None:
                    sec_type, sec_id, sec_url = parsed
                    key = (sec_type, sec_id)
                    if key not in self._seen_sections:
                        self._seen_sections.add(key)
                        self._cur_sections.append(
                            FunpaySectionRefOut(
                                section_id=sec_id,
                                section_type=sec_type,
                                category=label,
                                url=sec_url,
                            )
                        )
            self._in_link = False
            self._link_href = None
            self._link_text = []
        if tag == "div" and self._in_title_depth > 0:
            self._in_title_depth -= 1
        if tag == "ul" and self._in_list_depth > 0:
            self._in_list_depth -= 1
        if tag == "div":
            self._in_item_depth -= 1
            if self._in_item_depth == 0:
                self._flush_game()

    def _flush_game(self) -> None:
        if not self._cur_game:
            return
        if not self._cur_sections and self._cur_default_href:
            parsed = _parse_section_link(self._cur_default_href)
            if parsed is not None:
                sec_type, sec_id, sec_url = parsed
                self._cur_sections.append(
                    FunpaySectionRefOut(
                        section_id=sec_id,
                        section_type=sec_type,
                        category="Предложения",
                        url=sec_url,
                    )
                )
        if self._cur_sections:
            self.games.append(
                FunpayGameMatchOut(
                    game_id=self._cur_game_id,
                    game=self._cur_game,
                    sections=list(self._cur_sections),
                )
            )


def parse_promo_filter_games(html_text: str) -> list[FunpayGameMatchOut]:
    """Parse FunPay games and sections from ``promoFilter`` HTML (empty HTML -> ``[]``)."""
    if not html_text or not html_text.strip():
        return []
    parser = _PromoGamesParser()
    parser.feed(html_text)
    parser.close()
    return parser.games


def _tokens(text: str) -> list[str]:
    return [tok for tok in re.findall(r"[0-9a-zа-яё]+", text.lower()) if len(tok) >= 2]


def select_section_for_query(
    games: list[FunpayGameMatchOut],
    query: str,
) -> tuple[FunpayGameMatchOut, FunpaySectionRefOut, list[str]]:
    """Pick the best matching game/section for ``query`` and return leftover filter tokens."""
    q_lower = query.strip().lower()
    q_tokens = _tokens(q_lower)

    best_game = games[0]
    best_game_score = -1
    for game in games:
        g_lower = game.game.lower()
        score = 0
        if g_lower == q_lower:
            score += 100
        elif g_lower in q_lower:
            score += 50 + len(g_lower)
        else:
            g_toks = set(_tokens(g_lower))
            score += sum(10 for tok in q_tokens if tok in g_toks)
        if score > best_game_score:
            best_game_score = score
            best_game = game

    chosen_section = best_game.sections[0]
    matched_section_tokens: set[str] = set()
    best_sec_score = -1
    for sec in best_game.sections:
        cat_lower = sec.category.lower()
        sec_score = 0
        local_matched: set[str] = set()
        for q_keys, cat_keys in _SECTION_KEYWORD_GROUPS:
            hit_q = [tok for tok in q_tokens if any(tok.startswith(k) for k in q_keys)]
            if hit_q and any(ck in cat_lower for ck in cat_keys):
                sec_score += 40
                local_matched.update(hit_q)
        for tok in q_tokens:
            if tok in cat_lower:
                sec_score += 20
                local_matched.add(tok)
        if sec_score > best_sec_score:
            best_sec_score = sec_score
            chosen_section = sec
            matched_section_tokens = local_matched

    game_toks = set(_tokens(best_game.game))
    remaining = [tok for tok in q_tokens if tok not in game_toks and tok not in matched_section_tokens]
    return best_game, chosen_section, remaining


# END_BLOCK_PROMO_FILTER_PARSER


# START_BLOCK_SECTION_TABLE_PARSER
class _SectionTableParser(HTMLParser):
    """Stream-parse a FunPay ``/lots/<id>/`` or ``/chips/<id>/`` SSR table without personal data."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.json_ld: list[str] = []
        self.h1_text: str | None = None
        self.has_table_container = False
        self.price_header_text: str | None = None
        self.raw_rows: list[dict[str, Any]] = []

        self._in_json_ld = False
        self._json_ld_buf: list[str] = []
        self._in_h1 = False
        self._h1_buf: list[str] = []
        self._in_header_depth = 0
        self._in_header_price_depth = 0
        self._header_price_buf: list[str] = []

        self._row: dict[str, Any] | None = None
        self._row_a_depth = 0
        self._capture_field: str | None = None
        self._capture_depth = 0
        self._capture_buf: list[str] = []

    def handle_starttag(self, tag: str, attrs_list: list[tuple[str, str | None]]) -> None:
        attrs = dict(attrs_list)
        cls = _classes(attrs)
        if tag == "script" and (attrs.get("type") or "").lower() == "application/ld+json":
            self._in_json_ld = True
            self._json_ld_buf = []
            return
        if tag == "h1" and self.h1_text is None:
            self._in_h1 = True
            self._h1_buf = []
            return
        if tag == "div" and "tc" in cls:
            self.has_table_container = True
        if tag == "div" and "tc-header" in cls and self._in_header_depth == 0:
            self._in_header_depth = 1
            return
        if self._in_header_depth > 0:
            if tag == "div":
                self._in_header_depth += 1
                if "tc-price" in cls and self._in_header_price_depth == 0:
                    self._in_header_price_depth = 1
                    self._header_price_buf = []
                elif self._in_header_price_depth > 0:
                    self._in_header_price_depth += 1
            return
        if tag == "a" and "tc-item" in cls and self._row is None:
            self.has_table_container = True
            self._row_a_depth = 1
            self._row = {
                "href": attrs.get("href") or "",
                "data_auto": attrs.get("data-auto"),
                "data_f_type": attrs.get("data-f-type"),
                "data_f_method": attrs.get("data-f-method"),
                "data_f_region": attrs.get("data-f-region") or attrs.get("data-f-region2"),
                "auto_icon": False,
                "desc": None,
                "server": None,
                "side": None,
                "amount": None,
                "price_text": None,
                "rating_class": None,
                "review_count_text": None,
                "reviews_text": None,
            }
            return
        if self._row is not None:
            if tag == "a":
                self._row_a_depth += 1
            self._start_in_row(tag, cls)

    def _start_in_row(self, tag: str, cls: set[str]) -> None:
        assert self._row is not None
        if "auto-dlv-icon" in cls:
            self._row["auto_icon"] = True
        if "rating-stars" in cls:
            for c in cls:
                if _RATING_CLASS_RE.fullmatch(c):
                    self._row["rating_class"] = c
        if self._capture_field is not None:
            if tag in {"div", "span"}:
                self._capture_depth += 1
            return
        field_map = (
            ("tc-desc-text", "desc"),
            ("tc-server", "server"),
            ("tc-side", "side"),
            ("tc-amount", "amount"),
            ("tc-price", "price_text"),
            ("rating-mini-count", "review_count_text"),
            ("media-user-reviews", "reviews_text"),
        )
        for css_cls, field in field_map:
            if css_cls in cls and self._row.get(field) is None:
                self._capture_field = field
                self._capture_depth = 1
                self._capture_buf = []
                return

    def handle_data(self, data: str) -> None:
        if self._in_json_ld:
            self._json_ld_buf.append(data)
        elif self._in_h1:
            self._h1_buf.append(data)
        elif self._in_header_price_depth > 0:
            self._header_price_buf.append(data)
        elif self._capture_field is not None:
            self._capture_buf.append(data)

    def handle_endtag(self, tag: str) -> None:
        if self._in_json_ld and tag == "script":
            self.json_ld.append("".join(self._json_ld_buf))
            self._in_json_ld = False
            self._json_ld_buf = []
            return
        if self._in_h1 and tag == "h1":
            self.h1_text = _clean_text(self._h1_buf)
            self._in_h1 = False
            self._h1_buf = []
            return
        if self._in_header_depth > 0 and tag == "div":
            if self._in_header_price_depth > 0:
                self._in_header_price_depth -= 1
                if self._in_header_price_depth == 0:
                    self.price_header_text = _clean_text(self._header_price_buf)
            self._in_header_depth -= 1
            return
        if self._row is None:
            return
        if self._capture_field is not None and tag in {"div", "span"}:
            self._capture_depth -= 1
            if self._capture_depth == 0:
                self._row[self._capture_field] = _clean_text(self._capture_buf)
                self._capture_field = None
                self._capture_buf = []
        if tag == "a":
            self._row_a_depth -= 1
            if self._row_a_depth == 0:
                self.raw_rows.append(self._row)
                self._row = None
                self._capture_field = None
                self._capture_depth = 0
                self._capture_buf = []


_TRAP_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"(?<!не\s)(?<!без\s)(?<!not\s)(?:офф?лайн[\s-]*активац\w*|offline[\s-]*activat\w*|\bофф?лайн\b|\boffline\b)",
            re.IGNORECASE,
        ),
        "Оффлайн активация",
    ),
    (
        re.compile(
            r"(?<!не\s)(?<!not\s)(?:общ(?:ий|его|ему|им|ая|ую|ие)\s+аккаунт\w*|shared\s+account\w*)",
            re.IGNORECASE,
        ),
        "Общий аккаунт",
    ),
    (
        re.compile(
            r"(?<!не\s)(?<!без\s)(?<!not\s)(?:\bаренд[ауыеой]\b|\bпрокат[ауе]?\b|\brental\b)",
            re.IGNORECASE,
        ),
        "Аренда",
    ),
)

_ALREADY_TRAP_LABELS: tuple[str, ...] = ("оффлайн", "офлайн", "offline", "общий аккаунт", "shared", "аренд", "rental")


def _detect_trap_delivery_cue(*texts: str | None) -> str | None:
    """Detect non-negated offline/shared-account/rental cues in seller titles."""
    for text in texts:
        if not text:
            continue
        norm = " ".join(text.split())
        for pattern, label in _TRAP_PATTERNS:
            if pattern.search(norm):
                return label
    return None


def _infer_delivery_type(
    raw_method: str | None,
    *,
    section_type: Literal["lots", "chips"],
    category: str | None,
    title: str | None = None,
) -> str | None:
    method = R.flatten_text(raw_method)
    if section_type == "chips":
        return method or "Игровая валюта"
    if category:
        cat_low = category.lower()
        if "оффлайн" in cat_low or "offline" in cat_low or "офлайн" in cat_low:
            return method or "Оффлайн активация"
    trap = _detect_trap_delivery_cue(title)
    if trap is not None and (not method or not any(tok in method.lower() for tok in _ALREADY_TRAP_LABELS)):
        return trap
    return method


def _row_to_search_item(
    row: dict[str, Any],
    *,
    section_id: int,
    section_type: Literal["lots", "chips"],
    game: str | None,
    category: str | None,
    unit_label: str | None,
) -> FunpaySearchItemOut | None:
    ref = extract_offer_ref(row.get("href") or "")
    if ref is None:
        return None
    offer_kind, offer_id = ref
    server = R.flatten_text(row.get("server"))
    side = R.flatten_text(row.get("side"))
    title = R.flatten_text(row.get("desc"))
    if not title and offer_kind == "chips":
        parts = [p for p in (category, game, server, side) if p]
        title = " — ".join(parts) if parts else f"FunPay chips {offer_id}"

    stock_amount = R.flatten_text(row.get("amount"))
    in_stock: bool | None = not (stock_amount and _ZERO_STOCK_RE.match(stock_amount))
    if in_stock is False:
        price_rub, price_native, currency = None, None, None
    else:
        price_rub, price_native, currency = parse_price_and_currency(row.get("price_text"))

    rating: float | None = None
    rating_cls = row.get("rating_class")
    if isinstance(rating_cls, str) and (m := _RATING_CLASS_RE.fullmatch(rating_cls)):
        rating = R.coerce_rating(m.group(1))
    review_count = _parse_review_count(row.get("review_count_text")) or _parse_review_count(row.get("reviews_text"))

    auto_dlv = bool(row.get("data_auto") == "1" or row.get("auto_icon") is True)
    delivery_type = _infer_delivery_type(
        row.get("data_f_method"), section_type=section_type, category=category, title=title
    )
    return FunpaySearchItemOut(
        offer_id=offer_id,
        offer_kind=offer_kind,
        title=title,
        price_rub=price_rub,
        price_native=price_native,
        currency=currency,
        unit_label=unit_label if offer_kind == "chips" else None,
        game=game,
        category=category,
        section_id=section_id,
        section_type=section_type,
        offer_type=R.flatten_text(row.get("data_f_type")),
        delivery_type=delivery_type,
        auto_delivery=auto_dlv,
        server=server,
        side=side,
        region=R.flatten_text(row.get("data_f_region")),
        stock_amount=stock_amount,
        in_stock=in_stock,
        seller_rating=rating,
        seller_review_count=review_count,
        is_verified=None,
        url=build_offer_url(offer_kind, offer_id),
    )


def parse_section_page(
    html_text: str,
    *,
    section_id: int,
    section_type: Literal["lots", "chips"],
) -> tuple[list[FunpaySearchItemOut], str | None, str | None, str | None, bool]:
    """Parse one FunPay ``/lots/<id>/`` or ``/chips/<id>/`` SSR page.

    Returns ``(items, game, category, unit_label, has_table_container)``.
    Raises ``ValueError`` when the page is neither a FunPay section table nor
    an empty section container (parser drift).
    """
    if not html_text or not html_text.strip():
        raise ValueError("empty HTML body on section page")
    parser = _SectionTableParser()
    parser.feed(html_text)
    parser.close()

    game, category = _extract_breadcrumbs(parser.json_ld)
    if not category and parser.h1_text:
        category = parser.h1_text

    unit_label: str | None = None
    if parser.price_header_text and (m := _UNIT_HEADER_RE.search(parser.price_header_text)):
        unit_label = R.flatten_text(m.group(1))

    if not parser.has_table_container and not parser.raw_rows and not game and not parser.h1_text:
        raise ValueError("FunPay section HTML lacks .tc table container and breadcrumb metadata")

    items: list[FunpaySearchItemOut] = []
    seen: set[str] = set()
    for row in parser.raw_rows:
        item = _row_to_search_item(
            row,
            section_id=section_id,
            section_type=section_type,
            game=game,
            category=category,
            unit_label=unit_label,
        )
        if item is not None and item.offer_id not in seen:
            seen.add(item.offer_id)
            items.append(item)
    return items, game, category, unit_label, parser.has_table_container


def filter_and_sort_items(
    items: list[FunpaySearchItemOut],
    *,
    filter_tokens: list[str] | None = None,
    auto_delivery_only: bool = False,
    sort: str = "default",
) -> list[FunpaySearchItemOut]:
    """Filter section offers by tokens/auto-delivery and apply explicit deterministic sort."""
    out = list(items)
    if auto_delivery_only:
        out = [it for it in out if it.auto_delivery is True]
    if filter_tokens:
        norm_tokens = [tok.lower() for tok in filter_tokens if tok.strip()]
        if norm_tokens:
            matched: list[FunpaySearchItemOut] = []
            for it in out:
                haystack = " ".join(
                    p.lower()
                    for p in (
                        it.title,
                        it.server,
                        it.side,
                        it.region,
                        it.delivery_type,
                        it.offer_type,
                        it.game,
                        it.category,
                    )
                    if p
                )
                if all(tok in haystack for tok in norm_tokens):
                    matched.append(it)
            out = matched
    if sort == "price_asc":
        # Keep RUB quotes sorted together first; group non-RUB by ISO currency so EUR/USD/RUB never mix raw numbers.
        out.sort(
            key=lambda it: (
                0 if it.price_rub is not None else (1 if it.price_native is not None else 2),
                "" if it.price_rub is not None else (it.currency or ""),
                it.price_rub if it.price_rub is not None else (it.price_native if it.price_native is not None else 0.0),
            )
        )
    elif sort == "price_desc":
        out.sort(
            key=lambda it: (
                0 if it.price_rub is not None else (1 if it.price_native is not None else 2),
                "" if it.price_rub is not None else (it.currency or ""),
                -(
                    it.price_rub
                    if it.price_rub is not None
                    else (it.price_native if it.price_native is not None else 0.0)
                ),
            )
        )
    return out


# END_BLOCK_SECTION_TABLE_PARSER

# Re-export offer card parsing from dedicated module to stay well under arch file caps.
from funpay_connector.card_parser import (  # noqa: E402
    is_card_not_found as is_card_not_found,
)
from funpay_connector.card_parser import (  # noqa: E402
    parse_offer_card as parse_offer_card,
)
