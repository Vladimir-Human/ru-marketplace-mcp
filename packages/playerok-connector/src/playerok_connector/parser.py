"""Pure JSON parser and strict URL/currency/privacy validator for Playerok.com.

No network, no asyncio, no FastMCP, no filesystem I/O — pure functions tested
directly against trimmed, privacy-scrubbed live API responses.

Key Playerok semantics encoded here (verified live 2026-12-04):
  1. **Public Catalog REST API:** ``POST https://api.playerok.com/v1/catalog/items``
     accepts ``filter.searchQuery``, ``hasDiscount``, ``onlyOfficial``,
     ``page.size``, ``page.cursor`` and ``page.order`` (``PRICE_ASC``,
     ``PRICE_DESC``, ``SELLER_RATING_DESC``).
  2. **Public GraphQL Card API:** ``POST https://playerok.com/graphql`` answers
     ``query item($id: UUID, $slug: String)`` with full description,
     ``obtainingType``, ``attributes``, ``status`` (``ItemStatus`` enum) and
     aggregate seller stats.
  3. **Currency & Discount discipline:** ``price`` is current buyer price,
     ``rawPrice`` is original pre-discount price when strictly greater than
     ``price``. Non-RUB currency codes leave ``price_rub=None`` (populating
     ``price_native`` + ``currency``). Sold/inactive items clear stale promo
     fields (``old_price_rub=None``, ``discount_percent=None``).
  4. **C2C privacy (``R-NO-PERSONAL-DATA``):** ``seller.username``, ``seller.id``,
     ``seller.avatarUrl``, ``user.username`` and buyer reviews are NEVER read or
     returned. Unrated sellers (``testimonialCounter == 0`` or ``rating <= 0``)
     map ``seller_rating=None``, never ``0``.
"""
# START_MODULE_CONTRACT
# PURPOSE: Validate Playerok item identifiers/URLs and parse catalog REST search and GraphQL card JSON purely.
# SCOPE: Strict host/port/UUID/slug validation, currency/discount normalization, ItemStatus mapping and privacy exclusion.
# DEPENDS: stdlib collections.abc,math,re,typing,urllib.parse; mcp_core.kit,mcp_core.resilience; models_output.
# LINKS: M-PLAYEROK-PARSER; M-PLAYEROK; M-PLAYEROK-MODELS; M-RESILIENCE; M-KIT; R-PLAYEROK-CONNECTOR; R-NO-FABRICATION; R-NO-PERSONAL-DATA; R-INPUT-TRUST.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# extract_item_ref: Validate bare UUID/slug or strict playerok.com /products/<slug> URL (rejecting api.playerok.com).
# build_product_url: Build canonical https://playerok.com/products/<slug> URL.
# parse_item_prices: Enforce RUB-only price_rub, non-RUB price_native + currency and active-only discounts.
# map_item_status: Map Playerok ItemStatus enum onto (availability, in_stock).
# looks_like_wall_html: Detect DDoS-Guard/HTML refusal pages returned instead of JSON.
# parse_search_payload: Parse /v1/catalog/items JSON into PlayerokSearchItemOut list + cursor state.
# parse_card_payload: Parse GraphQL item JSON, strictly verify returned id/slug, clear stale OOS promo fields.
# END_MODULE_MAP

from __future__ import annotations

import math
import re
import urllib.parse
from collections.abc import Mapping
from typing import Any, Literal

from mcp_core import resilience as R
from mcp_core.kit import page_link

from playerok_connector.models_output import (
    PlayerokAttrOut,
    PlayerokCardResponse,
    PlayerokSearchItemOut,
)

# START_BLOCK_CONSTANTS_AND_VALIDATION
SITE_BASE = "https://playerok.com"
PAGE_HOSTS: tuple[str, ...] = ("playerok.com", "www.playerok.com")
IMAGE_HOSTS: tuple[str, ...] = ("i.playerok.com",)

SORT_OPTIONS: dict[str, str | None] = {
    "default": None,
    "price_asc": "PRICE_ASC",
    "price_desc": "PRICE_DESC",
    "rating_desc": "SELLER_RATING_DESC",
}

_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{2,200}$", re.IGNORECASE)
_PRODUCT_PATH_RE = re.compile(r"^/products/([a-z0-9][a-z0-9-]{2,200})/?$", re.IGNORECASE)
_YEAR_RE = re.compile(r"^(\d{4})-\d{2}-\d{2}")

_INACTIVE_STATUSES: frozenset[str] = frozenset(
    {
        "EXPIRED",
        "CLOSED",
        "REMOVED",
        "DISCONTINUED",
        "BLOCKED",
        "DECLINED",
        "DRAFT",
        "MODERATION",
        "PENDING_APPROVAL",
        "PENDING_STATUS_PAYMENT",
    }
)

_CURRENCY_CODES: dict[str, str] = {
    "rub": "RUB",
    "rur": "RUB",
    "₽": "RUB",
    "usd": "USD",
    "$": "USD",
    "eur": "EUR",
    "€": "EUR",
    "uah": "UAH",
    "₴": "UAH",
    "kzt": "KZT",
    "₸": "KZT",
}

_WALL_MARKERS: tuple[str, ...] = (
    "<!doctype html",
    "<html",
    "ddos-guard",
    "cf-browser-verification",
    "just a moment...",
    "проверка браузера",
    "доступ ограничен",
    "access denied",
)


def _has_control_chars(raw: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw)


def _has_control_or_space(raw: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F or ch.isspace() for ch in raw)


def _parse_allowed_url(raw: str, allowed_hosts: tuple[str, ...] = PAGE_HOSTS) -> urllib.parse.SplitResult | None:
    """Strictly parse an HTTP(S) URL on ``allowed_hosts`` with standard ports only."""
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


def extract_item_ref(
    raw: str,
    *,
    allowed_hosts: tuple[str, ...] = PAGE_HOSTS,
) -> tuple[Literal["id", "slug"], str] | None:
    """Validate a Playerok UUID, product slug or strict ``https://playerok.com/products/<slug>`` URL.

    Strictly rejects fetch-only API hosts (``api.playerok.com``, ``sapi.playerok.com``),
    off-host URLs, userinfo, control chars, dot-edge hosts, traversal and non-standard ports.
    """
    if not isinstance(raw, str) or _has_control_chars(raw):
        return None
    cleaned = raw.strip()
    if not cleaned or _has_control_or_space(cleaned) or "\\" in cleaned:
        return None
    if _UUID_RE.fullmatch(cleaned):
        return ("id", cleaned.lower())
    if _SLUG_RE.fullmatch(cleaned) and "://" not in cleaned and "." not in cleaned and "/" not in cleaned:
        return ("slug", cleaned.lower())
    parts: urllib.parse.SplitResult | None
    if cleaned.startswith("/") and not cleaned.startswith("//"):
        if ".." in cleaned or "%2e" in cleaned.lower():
            return None
        parts = urllib.parse.urlsplit(cleaned)
    else:
        parts = _parse_allowed_url(cleaned, allowed_hosts)
        if parts is None:
            return None
    m = _PRODUCT_PATH_RE.fullmatch(parts.path)
    if not m:
        return None
    return ("slug", m.group(1).lower())


def build_product_url(slug: str) -> str:
    """Build canonical https://playerok.com/products/<slug> URL from a validated slug."""
    if not slug or not _SLUG_RE.fullmatch(slug):
        return ""
    return f"{SITE_BASE}/products/{slug}"


def looks_like_wall_html(body: str) -> bool:
    """Detect HTML DDoS-Guard/WAF refusal bodies returned instead of JSON."""
    head = body.lstrip()[:2000].lower()
    return any(marker in head for marker in _WALL_MARKERS)


# END_BLOCK_CONSTANTS_AND_VALIDATION


# START_BLOCK_NORMALIZATION
def _normalize_currency(raw: Any) -> str | None:
    if raw is None:
        return "RUB"
    if isinstance(raw, str):
        norm = raw.strip().lower()
        if not norm:
            return "RUB"
        return _CURRENCY_CODES.get(norm)
    return None


def parse_item_prices(
    raw_price: Any,
    raw_orig: Any,
    *,
    raw_currency: Any = None,
    inactive: bool = False,
) -> tuple[float | None, float | None, str | None, float | None, int | None]:
    """Return ``(price_rub, price_native, currency, old_price_rub, discount_percent)``.

    Enforces RUB-only ``price_rub``, non-RUB ``price_native`` + ``currency``,
    never-zero prices, and clears all prices & promo fields when ``inactive``.
    """
    if inactive:
        return None, None, None, None, None
    currency = _normalize_currency(raw_currency)
    if currency is None:
        return None, None, None, None, None
    current = R.coerce_price(raw_price)
    if current is None:
        return None, None, None, None, None
    price_rub = current if currency == "RUB" else None
    price_native = current

    old_price_rub: float | None = None
    discount_percent: int | None = None
    if currency == "RUB" and price_rub is not None:
        orig = R.coerce_price(raw_orig)
        if orig is not None and orig > price_rub and math.isfinite(orig):
            old_price_rub = orig
            pct = round((orig - price_rub) / orig * 100)
            if 1 <= pct <= 99:
                discount_percent = pct
    return price_rub, price_native, currency, old_price_rub, discount_percent


def map_item_status(
    raw_status: Any,
) -> tuple[Literal["active", "sold", "inactive", "unknown"], bool | None, str | None]:
    """Map Playerok's upstream ``ItemStatus`` enum to ``(availability, in_stock, raw_upper)``."""
    if not isinstance(raw_status, str) or not raw_status.strip():
        return "unknown", None, None
    code = raw_status.strip().upper()
    if code == "APPROVED":
        return "active", True, code
    if code == "SOLD":
        return "sold", False, code
    if code in _INACTIVE_STATUSES:
        return "inactive", False, code
    return "unknown", None, code


def _seller_stats(
    seller_obj: Any, *, item_is_official: Any = None
) -> tuple[float | None, int | None, str | None, bool | None]:
    """Extract strictly non-personal aggregate seller stats (never username/id/avatar)."""
    if not isinstance(seller_obj, Mapping):
        is_off = item_is_official if isinstance(item_is_official, bool) else None
        return None, None, None, is_off
    review_count = R.coerce_int(seller_obj.get("testimonialCounter"))
    if review_count is not None and review_count < 0:
        review_count = None
    raw_rating = seller_obj.get("rating")
    rating = R.coerce_rating(raw_rating)
    # Playerok reports rating=0 when testimonialCounter == 0; treat as unrated (None, never 0).
    if review_count == 0 or (rating is not None and rating <= 0):
        rating = None
    since: str | None = None
    created = seller_obj.get("createdAt")
    if isinstance(created, str) and (m := _YEAR_RE.match(created.strip())):
        since = m.group(1)
    role = seller_obj.get("role")
    role_norm = role.strip().upper() if isinstance(role, str) and role.strip() else None
    is_official: bool | None
    if item_is_official is True or role_norm == "OFFICIAL_SELLER":
        is_official = True
    elif item_is_official is False or role_norm == "USER":
        is_official = False
    else:
        is_official = None
    return rating, review_count, since, is_official


def _safe_image_url(raw: Any) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    link = page_link(raw, "https://i.playerok.com", IMAGE_HOSTS)
    return link or None


def _parse_attributes(raw_attrs: Any) -> list[PlayerokAttrOut]:
    if not isinstance(raw_attrs, Mapping):
        return []
    out: list[PlayerokAttrOut] = []
    for k, v in raw_attrs.items():
        label = R.flatten_text(k)
        if not label or v is None:
            continue
        val = "true" if v is True else ("false" if v is False else R.flatten_text(v))
        if val:
            out.append(PlayerokAttrOut(label=label, value=val))
    return out


# END_BLOCK_NORMALIZATION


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


def _resolve_delivery_type(primary: str | None, *, title: str | None = None) -> str | None:
    label = R.flatten_text(primary)
    if title:
        norm = " ".join(title.split())
        for pattern, trap_label in _TRAP_PATTERNS:
            if pattern.search(norm):
                if not label or not any(tok in label.lower() for tok in _ALREADY_TRAP_LABELS):
                    return trap_label
                break
    return label


# START_BLOCK_PAYLOAD_PARSERS
def _parse_search_item(node: Mapping[str, Any]) -> PlayerokSearchItemOut | None:
    raw_id = node.get("id")
    raw_slug = node.get("slug")
    item_id = raw_id.strip().lower() if isinstance(raw_id, str) and _UUID_RE.fullmatch(raw_id.strip()) else ""
    slug = raw_slug.strip() if isinstance(raw_slug, str) and _SLUG_RE.fullmatch(raw_slug.strip()) else ""
    if not item_id and not slug:
        return None

    raw_status = node.get("status")
    avail, in_stock, _code = map_item_status(raw_status)
    inactive = avail in {"sold", "inactive"}
    if raw_status is None:
        in_stock = True  # Catalog search omits status on active approved items.

    price_rub, price_native, currency, old_price_rub, discount_pct = parse_item_prices(
        node.get("price"),
        node.get("rawPrice"),
        raw_currency=node.get("currency"),
        inactive=inactive,
    )

    raw_game = node.get("game")
    game_obj: Mapping[str, Any] = raw_game if isinstance(raw_game, Mapping) else {}
    raw_cat = node.get("category")
    cat_obj: Mapping[str, Any] = raw_cat if isinstance(raw_cat, Mapping) else {}
    raw_att = node.get("attachment")
    att_obj: Mapping[str, Any] = raw_att if isinstance(raw_att, Mapping) else {}
    rating, review_count, since, is_official = _seller_stats(
        node.get("seller"), item_is_official=node.get("isOfficial")
    )
    auto_dlv = node.get("isAutomated") if isinstance(node.get("isAutomated"), bool) else None
    deals = R.coerce_int(node.get("dealsCounter"))
    if deals is not None and deals < 0:
        deals = None

    title = R.flatten_text(node.get("name"))
    category_label = R.flatten_text(cat_obj.get("name"))
    return PlayerokSearchItemOut(
        item_id=item_id,
        slug=slug,
        title=title,
        price_rub=price_rub,
        price_native=price_native,
        currency=currency,
        old_price_rub=old_price_rub,
        discount_percent=discount_pct,
        game=R.flatten_text(game_obj.get("name")),
        game_slug=R.flatten_text(game_obj.get("slug")),
        game_type=R.flatten_text(game_obj.get("type")),
        category=category_label,
        category_slug=R.flatten_text(cat_obj.get("slug")),
        delivery_type=_resolve_delivery_type(category_label, title=title),
        auto_delivery=auto_dlv,
        is_official=is_official,
        is_verified=is_official,
        in_stock=in_stock,
        deals_count=deals,
        seller_rating=rating,
        seller_review_count=review_count,
        seller_since=since,
        url=build_product_url(slug),
        image_url=_safe_image_url(att_obj.get("url")),
    )


def parse_search_payload(payload: Any) -> tuple[list[PlayerokSearchItemOut], bool, str | None, list[str]]:
    """Parse ``POST https://api.playerok.com/v1/catalog/items`` JSON response.

    Raises ``ValueError`` when the top-level envelope or ``items`` list is missing/malformed.
    """
    if not isinstance(payload, Mapping):
        raise ValueError("catalog response is not a JSON object")
    raw_items = payload.get("items")
    if not isinstance(raw_items, list):
        raise ValueError("catalog response lacks 'items' array")
    has_next = payload.get("hasNextPage") is True
    raw_cursor = payload.get("endCursor")
    next_cursor = raw_cursor.strip() if isinstance(raw_cursor, str) and raw_cursor.strip() else None

    items: list[PlayerokSearchItemOut] = []
    warnings: list[str] = []
    skipped = 0
    for entry in raw_items:
        if not isinstance(entry, Mapping):
            skipped += 1
            continue
        parsed = _parse_search_item(entry)
        if parsed is None:
            skipped += 1
            continue
        items.append(parsed)
    if skipped and not items and raw_items:
        raise ValueError(f"all {skipped} catalog entries lacked valid id/slug")
    if skipped:
        warnings.append(f"info: skipped {skipped} malformed catalog item(s) without valid id/slug")
    return items, has_next, (next_cursor if has_next else None), warnings


def is_graphql_not_found(payload: Any) -> bool:
    """Detect Playerok GraphQL NOT_FOUND errors (code=NOT_FOUND / statusCode=404)."""
    if not isinstance(payload, Mapping):
        return False
    errors = payload.get("errors")
    if isinstance(errors, list):
        for err in errors:
            if not isinstance(err, Mapping):
                continue
            ext = err.get("extensions")
            if isinstance(ext, Mapping) and (ext.get("code") == "NOT_FOUND" or ext.get("statusCode") == 404):
                return True
    return False


def parse_card_payload(
    payload: Any,
    *,
    requested_kind: Literal["id", "slug"],
    requested_value: str,
) -> tuple[PlayerokCardResponse, list[str]]:
    """Parse Playerok GraphQL ``item`` response and strictly verify returned id/slug.

    Raises ``ValueError`` (mapped to ``ParserDriftError``, uncached) on missing
    ``data.item``, GraphQL errors, or returned id/slug mismatch.
    """
    if not isinstance(payload, Mapping):
        raise ValueError("GraphQL card payload is not a JSON object")
    errors = payload.get("errors")
    if isinstance(errors, list) and errors:
        first_msg = errors[0].get("message") if isinstance(errors[0], Mapping) else str(errors[0])
        raise ValueError(f"GraphQL returned error: {first_msg}")
    data = payload.get("data")
    if not isinstance(data, Mapping):
        raise ValueError("GraphQL card payload lacks 'data' object")
    item = data.get("item")
    if not isinstance(item, Mapping):
        raise ValueError("GraphQL card payload lacks 'data.item' object")

    raw_id = item.get("id")
    raw_slug = item.get("slug")
    ret_id = raw_id.strip().lower() if isinstance(raw_id, str) and _UUID_RE.fullmatch(raw_id.strip()) else ""
    ret_slug = raw_slug.strip() if isinstance(raw_slug, str) and _SLUG_RE.fullmatch(raw_slug.strip()) else ""

    if requested_kind == "id":
        if not ret_id or ret_id != requested_value.lower():
            raise ValueError(f"returned item id {ret_id!r} does not match requested id {requested_value!r}")
    else:
        if not ret_slug or ret_slug.lower() != requested_value.lower():
            raise ValueError(f"returned item slug {ret_slug!r} does not match requested slug {requested_value!r}")

    avail, in_stock, upstream_status = map_item_status(item.get("status"))
    inactive = avail in {"sold", "inactive"}
    price_rub, price_native, currency, old_price_rub, discount_pct = parse_item_prices(
        item.get("price"),
        item.get("rawPrice"),
        raw_currency=item.get("currency"),
        inactive=inactive,
    )

    raw_game = item.get("game")
    game_obj: Mapping[str, Any] = raw_game if isinstance(raw_game, Mapping) else {}
    raw_cat = item.get("category")
    cat_obj: Mapping[str, Any] = raw_cat if isinstance(raw_cat, Mapping) else {}
    raw_obt = item.get("obtainingType")
    obt_obj: Mapping[str, Any] = raw_obt if isinstance(raw_obt, Mapping) else {}
    rating, review_count, since, is_official = _seller_stats(item.get("user"))
    auto_dlv = item.get("isAutomated") if isinstance(item.get("isAutomated"), bool) else None
    raw_attachments = item.get("attachments")
    attachments: list[Any] = raw_attachments if isinstance(raw_attachments, list) else []

    title = R.flatten_text(item.get("name"))
    raw_desc = item.get("description")
    description = raw_desc.strip() if isinstance(raw_desc, str) and raw_desc.strip() else None
    delivery_type = _resolve_delivery_type(
        R.flatten_text(obt_obj.get("name")) or R.flatten_text(cat_obj.get("name")), title=title
    )
    delivery_note = R.flatten_text(obt_obj.get("description"))

    warnings: list[str] = []
    if inactive:
        warnings.append(f"info: {avail}: Playerok listing is {avail}; price cleared")
    if currency is not None and currency != "RUB":
        warnings.append(f"info: non_rub_currency: Playerok quoted this listing in {currency}; price_rub left null")
    elif in_stock is True and price_rub is None and price_native is None:
        warnings.append("instock_no_price: active Playerok listing has no readable price")
    if title is None:
        warnings.append("title_missing: Playerok card has no readable title")

    card = PlayerokCardResponse(
        status="success",
        item_id=ret_id,
        slug=ret_slug,
        title=title,
        description=description,
        price_rub=price_rub,
        price_native=price_native,
        currency=currency,
        old_price_rub=old_price_rub,
        discount_percent=discount_pct,
        game=R.flatten_text(game_obj.get("name")),
        game_slug=R.flatten_text(game_obj.get("slug")),
        game_type=R.flatten_text(game_obj.get("type")),
        category=R.flatten_text(cat_obj.get("name")),
        category_slug=R.flatten_text(cat_obj.get("slug")),
        delivery_type=delivery_type,
        delivery_note=delivery_note,
        auto_delivery=auto_dlv,
        is_official=is_official,
        is_verified=is_official,
        availability=avail,
        in_stock=in_stock,
        upstream_status=upstream_status,
        seller_rating=rating,
        seller_review_count=review_count,
        seller_since=since,
        posted_at=R.flatten_text(item.get("createdAt")),
        approved_at=R.flatten_text(item.get("approvalDate")),
        images=len(attachments),
        attributes=_parse_attributes(item.get("attributes")),
        url=build_product_url(ret_slug),
    )
    return card, warnings


# END_BLOCK_PAYLOAD_PARSERS
