"""Extract product data from Yandex Market's server-rendered state.

Yandex Market has no reachable JSON API: ``/api/resolve`` answers 403, the
internal product endpoint speaks gRPC, and the old public Content API is dead.
What it does serve — to ordinary clients, without a captcha — is a fully
server-rendered page carrying its own widget state as JSON. This module reads
that state.

The state arrives as a series of ``<noframes data-apiary="patch">`` blocks
holding normalised entity *collections* (``offer``, ``product``, ``shop``,
``vendor``, ``productSnippet``, ``reviews``) keyed by id. Two shapes exist, and
the difference matters:

**Search pages** nest one big collection bundle inside a single lazy-loader
widget, under a generated path key. That key is garbage
(``/content/page/fancyPage/.../lazyGenerator``) and must never be hardcoded — it
is located by scanning for the bundle that actually holds products.

**Product pages** spread collections across dozens of small top-level patches,
which are merged. The merge must not let a later empty value clobber an earlier
populated one; that single rule is the difference between reading 13 reviews and
reading none.

No HTML parser on purpose — the payload is JSON once located, so a parsing
dependency would buy nothing here. The one non-stdlib import is the shared
money parser (``mcp_core.resilience.coerce_price``): every price this module
reads goes through it, so an ambiguous display string ('1 999 2 999') is
refused instead of being concatenated into a fabricated price.

Verified against live pages Jul 2026 (search, cards across categories, empty
results, pagination, A/B duplicates) and re-verified live Sep 2026 (search
price semantics against the product card for the same offer).

**Hollow frames.** Live-verified 2026-09-13 (residential RU IP): Yandex can
serve a product page as an empty frame — ``pageId: market:product`` with every
product collection empty, no schema.org Product and no captcha marker — while
the product is alive in search, and the same URL shows SmartCaptcha to a real
browser. ``parse_card`` reports that page as ``EMPTY_PRODUCT_SHELL``: degraded
serving, never parser drift (the field families did not change shape; they are
absent). The same day, search pages arrived without the widget-state bundle at
all, readable only through the schema.org fallback.

**Zone blobs (first screen).** Since 2026-09-12/13 the anonymous search page
no longer embeds the product *collections* — Yandex moved them to client-side
lazy loading — but the first screen of snippets is still server-rendered as
DOM, and every ``<div data-zone-name="productSnippet">`` carries its own
analytics payload in an HTML-escaped ``data-zone-data`` attribute: marketSku,
oskuId, title, the base price, ``additionalPrices`` (``withDiscount`` =
everyday, ``yaBank`` = Plus), vendor/shop ids, rating and availability. That
is the same ``baobabPayload`` the collections used to carry, minus the joins.
``parse_zone_items`` reads it (live capture 2026-09-13, 8 snippets on the
anonymous page, 19 in a hydrated browser DOM), and ``parse_search`` uses it
whenever the collections are missing — before the thinner schema.org fallback.
"""

# START_MODULE_CONTRACT
# PURPOSE: Parse Yandex SSR product/card data without review author identity.
# SCOPE: Pure fixture-tested state extraction; retain product, shop, price and review facts.
# DEPENDS: stdlib; mcp_core.challenge, kit, resilience, sources.
# LINKS: M-YANDEX; R-NO-PERSONAL-DATA.removed; R-YANDEX-MONEY-PARSING; R-YANDEX-HONEST-EMPTY.
# KEYWORDS: productShowPlace, productSnippetId, withDiscount, yaBank.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# parse_search: Select search results and preserve the page order and metadata.
# _collection_items: Join ordered places to snippets and offers, retaining refused price details.
# parse_card: Extract a native product card.
# parse_reviews: Extract review content, ratings, dates, votes and photos, never author names.
# END_MODULE_MAP

from __future__ import annotations

import html as _html
import json
import math
import re
from collections.abc import Iterator
from typing import Any

from mcp_core.challenge import detect_challenge_html
from mcp_core.kit import page_link
from mcp_core.resilience import coerce_price, flatten_text
from mcp_core.sources import BY_NAME

SITE_BASE = "https://market.yandex.ru"
ALLOWED_HOSTS = BY_NAME["yandex_market"].page_hosts

# One state fragment. Yandex emits ~150 of these per search page, ~200 per card.
_PATCH_OPEN = '<noframes data-apiary="patch">'
_PATCH_CLOSE = "</noframes>"

_LDJSON_OPEN = '<script type="application/ld+json">'
_LDJSON_CLOSE = "</script>"


def _iter_tagged_blocks(html: str, open_tag: str, close_tag: str) -> Iterator[str]:
    """Yield inner substrings between exact ``open_tag`` and ``close_tag`` in O(N) time."""
    cursor = 0
    open_len = len(open_tag)
    close_len = len(close_tag)
    while True:
        start = html.find(open_tag, cursor)
        if start < 0:
            return
        body_start = start + open_len
        end = html.find(close_tag, body_start)
        if end < 0:
            return
        yield html[body_start:end]
        cursor = end + close_len


# Opening tag of a server-rendered SERP snippet. Attribute order is not fixed
# (class/id/data-daemon come and go), so the tag is matched on the zone name
# and the payload is pulled out of it separately.
_ZONE_NAME_ATTR_RE = re.compile(r'\bdata-zone-name="productSnippet"')
_ZONE_DATA_ATTR_RE = re.compile(r'\bdata-zone-data="([^"]*)"')


def _iter_tags(html: str) -> Iterator[str]:
    """Yield each start tag, honouring quoted attribute values.

    A regex like ``<[^>]*>`` ends the tag at the first ``>`` — including one that
    sits *inside* an attribute value (``title="a > b"``), which is legal HTML. A
    snippet whose earlier attribute contains a raw ``>`` therefore disappeared
    from the parse entirely (found by an independent review, 2026-09-18). Walking
    the tag while tracking quote state is exact and linear, with no backtracking.
    """
    index = 0
    length = len(html)
    while True:
        start = html.find("<", index)
        if start < 0:
            return
        # A tag starts with a letter (``<div``) or a closing slash (``</div``).
        after = html[start + 1 : start + 2]
        if not after or not (after.isalpha() or after == "/"):
            index = start + 1
            continue
        quote = ""
        cursor = start + 1
        while cursor < length:
            char = html[cursor]
            if quote:
                if char == quote:
                    quote = ""
            elif char in "\"'":
                quote = char
            elif char == ">":
                yield html[start : cursor + 1]
                index = cursor + 1
                break
            cursor += 1
        else:
            return


# Visible copy shown when a query genuinely matched nothing. Distinguishing "no
# results" from "our parser broke" is the whole point of tracking it.
EMPTY_RESULT_MARKER = "Попробуйте сформулировать запрос"

# Real captcha markers. Plain "captcha" is useless as a signal: every healthy
# page ships an empty <div id=/content/captchaService> placeholder.
_CAPTCHA_MARKERS = ("SmartCaptcha", "/showcaptcha", "checkbox_captcha")

_ORIG_SUFFIX = "/orig"


class ParseStatus:
    """Outcomes a parse can have, kept explicit so callers can branch on them."""

    OK = "ok"
    # The collections were missing but the first screen of snippets carried its
    # ``data-zone-data`` payloads: both prices, title, sku, rating per row.
    OK_ZONE = "ok_zone"
    OK_LDJSON_ONLY = "ok_ldjson_only"
    EMPTY = "empty"
    NO_PRODUCTS_FOUND = "no_products_found"
    CAPTCHA = "captcha"
    # The product page frame arrived with zero product state inside. That is a
    # serving/session condition (degraded or challenge-gated serving, or a
    # delisted product), not a parser verdict — see _empty_product_shell.
    EMPTY_PRODUCT_SHELL = "empty_product_shell"


def looks_like_captcha(html: str) -> bool:
    """True when the page is an actual captcha/challenge wall, not a normal page."""
    return any(marker in html for marker in _CAPTCHA_MARKERS) or detect_challenge_html(html) is not None


def _iter_patches(html: str):
    for raw in _iter_tagged_blocks(html, _PATCH_OPEN, _PATCH_CLOSE):
        try:
            parsed = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(parsed, dict):
            yield parsed


def _as_dict(value: Any) -> dict[str, Any]:
    """Return ``value`` when it is a dict, else an empty dict.

    SSR fields drift between object, null and scalar between renders. Coercing to
    an empty dict lets a missing node read as absent instead of raising.
    """
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> list[Any]:
    """Return ``value`` when it is a list, else an empty list."""
    return value if isinstance(value, list) else []


def _is_empty(value: Any) -> bool:
    return value is None or value == {} or value == [] or value == ""


def find_search_collections(html: str) -> dict[str, Any] | None:
    """Locate the collection bundle on a search page.

    Found by scoring candidates on how many products they hold rather than by
    path, because the widget's path key is generated per render.
    """
    best: dict[str, Any] | None = None
    best_score = 0

    for patch in _iter_patches(html):
        widgets = patch.get("widgets")
        if not isinstance(widgets, dict):
            continue
        for widget_value in widgets.values():
            if not isinstance(widget_value, dict):
                continue
            for path_value in widget_value.values():
                if not isinstance(path_value, dict):
                    continue
                options = path_value.get("options")
                if not isinstance(options, dict):
                    continue
                collections = options.get("collections")
                if not isinstance(collections, dict):
                    continue
                score = (
                    len(_as_dict(collections.get("productSnippet")))
                    + len(_as_dict(collections.get("offer")))
                    + len(_as_dict(collections.get("product")))
                )
                if score > best_score:
                    best_score = score
                    best = collections
    return best


def merge_card_collections(html: str) -> dict[str, Any]:
    """Merge every top-level collection patch on a product page.

    A populated entry is never overwritten by an empty one: later patches
    routinely re-declare keys as empty, and honouring them blindly silently
    discards the reviews.
    """
    merged: dict[str, Any] = {}
    for patch in _iter_patches(html):
        collections = patch.get("collections")
        if not isinstance(collections, dict):
            continue
        for name, value in collections.items():
            if not isinstance(value, dict):
                merged.setdefault(name, value)
                continue
            slot = merged.setdefault(name, {})
            if not isinstance(slot, dict):
                continue
            for entity_id, entity in value.items():
                if _is_empty(entity) and not _is_empty(slot.get(entity_id)):
                    continue
                slot[entity_id] = entity
    return merged


def _iter_ldjson(html: str):
    for raw in _iter_tagged_blocks(html, _LDJSON_OPEN, _LDJSON_CLOSE):
        try:
            parsed = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            continue
        nodes = parsed if isinstance(parsed, list) else ([parsed] if isinstance(parsed, dict) else [])
        for node in nodes:
            if not isinstance(node, dict):
                continue
            yield node
            for sub in _as_list(node.get("@graph")):
                if isinstance(sub, dict):
                    yield sub


def _ld_image(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        return str(value.get("url") or value.get("contentUrl") or "").strip()
    if isinstance(value, list):
        for item in value:
            got = _ld_image(item)
            if got:
                return got
    return ""


def ldjson_product(html: str) -> dict[str, Any]:
    """schema.org ``Product`` from a card page, used as a degraded fallback.

    Carries title/brand/description/image reliably but no rating and no rating
    distribution, and its price is the discounted one.
    """
    for obj in _iter_ldjson(html):
        if obj.get("@type") != "Product":
            continue
        offers = _as_dict(obj.get("offers"))
        return {
            "title": obj.get("name"),
            "brand": flatten_text(obj.get("brand")) or "",
            "image": _ld_image(obj.get("image")),
            "description": obj.get("description"),
            "sku": obj.get("sku"),
            "price": offers.get("price"),
            "currency": offers.get("priceCurrency"),
            "url": obj.get("url"),
        }
    return {}


def ldjson_item_list(html: str) -> list[dict[str, Any]]:
    """schema.org ``ItemList`` from a search page (first screen only).

    The schema.org list carries the SUBSCRIBER price only, so the amount is
    the Plus role; it is read with the shared money parser like every other
    price, and an unreadable amount is reported instead of guessed.
    """
    items: list[dict[str, Any]] = []
    for obj in _iter_ldjson(html):
        if obj.get("@type") != "ItemList":
            continue
        for element in obj.get("itemListElement") or []:
            item = element.get("item") if isinstance(element, dict) else None
            if not isinstance(item, dict):
                continue
            offers = _as_dict(item.get("offers"))
            rating = _as_dict(item.get("aggregateRating"))
            raw_url = str(item.get("url") or "")
            url = page_link(raw_url, SITE_BASE, ALLOWED_HOSTS)
            raw_price = offers.get("price")
            plus_price = _to_money(raw_price)
            row = {
                "product_id": url.rstrip("/").split("/")[-1] if url else None,
                "title": item.get("name"),
                "url": url,
                "image": _ld_image(item.get("image")),
                "sku_id": item.get("sku"),
                "price_with_plus": plus_price,
                "rating": _to_number(rating.get("ratingValue")),
                "rating_count": _to_int(rating.get("ratingCount")),
                "source": "ld+json",
            }
            refused = _refused(raw_price, plus_price)
            if refused:
                row["price_with_plus_text"] = refused
            items.append(row)
    return items


def _to_number(value: Any) -> float | None:
    """Coerce a COUNT or a RATING to a positive finite float, or None. Never 0
    as a stand-in for missing, never a non-finite value.

    Rounded to two decimals because Yandex serialises some values as float32,
    which surfaces as ``4.900000095367432`` for a rating of 4.9 — accurate but
    absurd to hand to a reader. The isfinite guard matches the coerce_price
    doctrine: json.loads admits NaN/Infinity and float() inflates huge
    magnitudes to inf; either would corrupt a price or let ``_to_int`` crash
    on int(inf), so a poisoned cell degrades to no-data instead.

    NOT for money. A price is a different kind of number and goes through
    ``_to_money``; this helper also reads counts and ratings, and the money
    rules (ambiguous grouping, decoy words, magnitude suffixes) would ruin
    both of those.
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(str(value).replace("\xa0", "").replace(" ", "").replace(",", "."))
    except (TypeError, ValueError):
        return None
    if number <= 0 or not math.isfinite(number):
        return None
    return round(number, 2)


def _to_money(value: Any) -> float | None:
    """Read a money field with the shared safe price parser.

    Every price this connector reports comes through here. The local coercion
    this replaced stripped the spaces and float()ed the rest, so two numbers
    glued by the thousands separator ('1 999 2 999') became ONE fabricated
    price (19992999.0) that then ranked as the cheapest offer; the shared
    parser refuses an ambiguous blob, keeps ordinary groupings ('3 983') and
    decimal prices, and never turns a missing price into 0.
    """
    return coerce_price(value)


def _refused(value: Any, parsed: float | None) -> str | None:
    """The raw text of a money value the shared parser refused.

    Kept so the connector can REPORT the field instead of dropping it
    silently: an ambiguous price must become null together with a diagnostic,
    never null and quiet. ``None`` when the value parsed (or when there is no
    text to quote — a number that failed the parser has no wording).
    """
    if parsed is not None or not isinstance(value, str) or not value.strip():
        return None
    return value


def _first_price(*candidates: Any) -> tuple[float | None, str | None]:
    """The price of the first candidate that is present, and the refused text.

    The candidates are the sources of ONE price role, in decreasing order of
    trust. A candidate that is simply absent does not stop the chain; a
    candidate that is PRESENT but unreadable does: the sources below it are
    less trustworthy (on a discounted row the offer's own price is the
    struck-through figure), so falling through would quote another role's
    number as this role's price. The refused text, or a safe type-only
    diagnostic for non-string values, is returned for the caller's warning.
    """
    for raw in candidates:
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            continue
        price = _to_money(raw)
        if price is not None:
            return price, None
        refused = _refused(raw, price) or f"invalid {type(raw).__name__} price"
        return None, refused
    return None, None


def _to_int(value: Any) -> int | None:
    number = _to_number(value)
    return int(number) if number is not None else None


def zone_snippets(html: str) -> list[dict[str, Any]]:
    """Raw ``data-zone-data`` payloads of the SERP's productSnippet zones.

    Document order, which is the on-screen order (each payload also carries a
    ``pos``). The attribute is HTML-escaped JSON (``&quot;``), unescaped here
    and nowhere else; a snippet without a parseable payload is skipped, never
    guessed at. Only ``type: offer`` payloads count — the same zone name is
    reused for non-product tiles on some pages.
    """
    out: list[dict[str, Any]] = []
    for tag in _iter_tags(html):
        if _ZONE_NAME_ATTR_RE.search(tag) is None:
            continue
        attr = _ZONE_DATA_ATTR_RE.search(tag)
        if attr is None:
            continue
        try:
            payload = json.loads(_html.unescape(attr.group(1)))
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(payload, dict) and payload.get("type") == "offer":
            out.append(payload)
    return out


def _zone_shop_name(payload: dict[str, Any]) -> str:
    """Shop title out of the payload's ``signals`` — shipped on some rows only."""
    for signal in _as_list(payload.get("signals")):
        if isinstance(signal, dict) and signal.get("type") == "shop" and signal.get("title"):
            return str(signal["title"])
    return ""


def parse_zone_items(html: str) -> list[dict[str, Any]]:
    """Search rows from the first-screen snippet payloads (no collections needed).

    Price semantics are the ones verified live 2026-09-11 for the identical
    ``baobabPayload`` fields and re-read on the 2026-09-13 anonymous capture:

    * ``additionalPrices[withDiscount]`` is the everyday price anyone pays
      (it equalled the cart price and the card's ``prices.price`` row by row),
      so it is ``price_rub``; on undiscounted rows the entry is absent and the
      base ``price`` IS the everyday price.
    * ``additionalPrices[yaBank]`` is the green conditional (Pay, earlier Plus) price — the figure
      the SERP prints big and the only ₽ amount visible in the snippet DOM.
      It is ``price_with_plus`` and is never allowed into ``price_rub``.
    * ``price`` is the base/initial price; on discounted rows it is the
      struck-through figure (Realme Note 60x: 12450 struck, 11329 everyday,
      11102 Plus, badge «Скидка 11%») and rides in ``price_old_rub``.

    ``product_id`` is ``oskuId`` — the id the row's own ``/card/…/{id}`` link
    and schema.org ``url`` end in and that ``/card/{slug}/{id}`` accepts;
    ``sku_id`` is ``marketSku``. Brand cannot be resolved (only ``vendorId``
    ships); seller comes from the ``shop`` signal when present. URL and image
    are filled from the page's schema.org ``ItemList`` by product id, else the
    ``/card/{slug}/{id}`` URL is built.
    """
    payloads = zone_snippets(html)
    if not payloads:
        return []

    ldjson_by_id = {item["product_id"]: item for item in ldjson_item_list(html) if item.get("product_id")}

    items: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for payload in payloads:
        product_id = str(payload.get("oskuId") or payload.get("modelId") or "")
        # wareId can be absent; keep explicitly distinct sellable variants even
        # when the page has no offer identifier for those snippets.
        key = (product_id, str(payload.get("marketSku") or ""), str(payload.get("wareId") or ""))
        if key in seen:
            continue
        seen.add(key)

        base_raw = payload.get("price")
        base_price = _to_money(base_raw)
        with_discount_raw = _additional_price(payload, "withDiscount")
        # The everyday price is the discounted one; on an undiscounted row the
        # entry is absent and the base price IS the everyday price. A present
        # but unreadable entry stops the chain: the base price of a discounted
        # row is the struck-through figure, so falling through would quote
        # another role's number as the everyday price.
        # A discount badge marks the base price as the struck figure, so a badged
        # row without its withDiscount entry has no known everyday price (#303).
        discounted = with_discount_raw is not None or _has_discount_badge(payload)
        everyday_missing = with_discount_raw is None and discounted
        if everyday_missing:
            price_rub, everyday_refused, price_old = None, None, base_price
        else:
            price_rub, everyday_refused = _first_price(with_discount_raw, base_raw)
            price_old = (
                base_price if (base_price is not None and price_rub is not None and base_price > price_rub) else None
            )
        # On a discounted row the base price is the struck-through reference;
        # its refusal is reported, not dropped. Otherwise the base price is the
        # everyday price and _first_price reports it.
        old_refused = _refused(base_raw, base_price) if discounted else None
        plus_raw = _additional_price(payload, "yaBank")
        price_with_plus = _to_money(plus_raw)

        rating_node = _as_dict(payload.get("rating"))
        is_available = payload.get("isAvailable")
        ld = ldjson_by_id.get(product_id, {})

        row = {
            "product_id": product_id or None,
            "sku_id": str(payload.get("marketSku") or ""),
            "title": str(payload.get("title") or ld.get("title") or ""),
            "brand": "",
            "seller": _zone_shop_name(payload),
            "price_rub": price_rub,
            "price_with_plus": price_with_plus,
            "price_old_rub": price_old,
            "currency": "RUR",
            "rating": _to_number(rating_node.get("rating")) or ld.get("rating"),
            "rating_count": _to_int(rating_node.get("gradesCount")) or ld.get("rating_count"),
            "in_stock": is_available if isinstance(is_available, bool) else None,
            "is_express": bool(payload.get("isExpress")),
            "url": _absolute_url(ld.get("url"), product_id or None),
            "image": _ld_image(ld.get("image")),
            "source": "zone",
        }
        # The raw text of money the shared parser refused, so the connector can
        # report the field instead of dropping it silently. Present only when
        # something was actually refused.
        if everyday_refused:
            row["price_text"] = everyday_refused
        plus_refused = _refused(plus_raw, price_with_plus)
        if plus_refused:
            row["price_with_plus_text"] = plus_refused
        if old_refused:
            row["price_old_text"] = old_refused
        if everyday_missing:
            row["discount_price_missing"] = True
        items.append(row)
    return items


def _amount_price_value(node: Any) -> Any:
    """The RAW ``amount.intPart`` string of the presentational price shape.

    Returned raw so the caller can read it with the shared money parser and
    keep the text when that parser refuses it.
    """
    if not isinstance(node, dict):
        return None
    amount = node.get("amount")
    if not isinstance(amount, dict):
        return None
    return amount.get("intPart")


def _cart_price_value(cart_button: Any) -> Any:
    """The RAW display price the snippet's cart button would charge.

    ``productPayload.cartButton.price`` carries the everyday price the SERP
    displays big: ``valueFmt`` in roubles, ``value`` in 1e-7 units. Verified live
    2026-09-11 row by row against the product card for the same offer (Tuvio
    TKP2117S: cart 2293 == card ``prices.price``) and against the baobab's
    ``withDiscount`` additional price, which it equalled on every row. This is
    the number any buyer pays, subscription or not. Returned raw so the caller
    can read it with the shared money parser.
    """
    if not isinstance(cart_button, dict):
        return None
    price = cart_button.get("price")
    if not isinstance(price, dict):
        return None
    return price.get("valueFmt")


def _has_discount_badge(payload: Any) -> bool:
    """Whether a zone row carries Yandex's discount badge («Скидка N%»).

    Live 2026-11-17: all 19 badged rows on two search pages also carried a
    ``withDiscount`` entry below the base price (R-YANDEX-DISCOUNT-BADGE).
    """
    badges = _as_list(payload.get("featureBadges")) if isinstance(payload, dict) else []
    return any(isinstance(b, dict) and str(b.get("badgeType") or "").endswith("DiscountTokenType") for b in badges)


def _additional_price(baobab: Any, price_type: str) -> Any:
    """The RAW value of one named price out of ``baobabPayload.additionalPrices``.

    The SERP snippet ships its price breakdown there: ``withDiscount`` is the
    discounted everyday price any buyer pays, ``yaBank`` is the green Yandex
    Plus price. Both verified live 2026-09-11 to equal the product card's
    ``prices.price`` / ``greenPrice`` for the same offer. The raw value is
    returned so the caller can read it with the shared money parser and keep
    the text when that parser refuses it.
    """
    if not isinstance(baobab, dict):
        return None
    for entry in _as_list(baobab.get("additionalPrices")):
        if isinstance(entry, dict) and entry.get("priceType") == price_type:
            return entry.get("priceValue")
    return None


def _first_dict(collection: Any) -> dict[str, Any]:
    """First dict value in a collection, or an empty dict.

    Card collections are keyed by ids the caller has no way to know, and each
    holds exactly one meaningful entry per page.
    """
    if isinstance(collection, dict):
        for value in collection.values():
            if isinstance(value, dict):
                return value
    return {}


# The pageParams.pageId Yandex sets when it believes it is rendering a product
# page. Present even on a hollow frame, which is what makes the shell verdict
# more than "we found nothing": Yandex itself claims this is a product render.
_PRODUCT_PAGE_ID = "market:product"

# Collections a real product card populates at least one of. Every one of them
# empty while the page claims to be a product render is the hollow-frame
# signature (live capture 2026-09-13, /product/4315891968).
_CARD_PRODUCT_COLLECTIONS = (
    "allPrices",
    "businessRatingStats",
    "mediaItem",
    "offer",
    "price",
    "productServiceSnippets",
    "reviews",
    "shopInfo",
    "titleV2",
)


def _empty_product_shell(merged: dict[str, Any], fallback: dict[str, Any]) -> bool:
    """True when the page is a product frame carrying no product at all.

    Live-verified 2026-09-13 from a residential RU IP: ``/product/4315891968``
    — a product alive enough to be the first hit of its own search — answered
    HTTP 200 with ``pageParams {pageId: "market:product", productId:
    "4315891968"}`` while every product-bearing collection was empty and no
    schema.org Product was embedded. The same URL in a real browser hit
    SmartCaptcha. The known field families did not change shape; they are
    absent. Under the tri-state doctrine that is degraded serving
    (inconclusive), never parser drift — and without a 404 or a not-found
    marker it is never not_found either, because the product may well exist.

    Captcha pages never reach this check — ``parse_card`` short-circuits them.
    ``fallback`` is the ld+json Product dict; a page that still embeds one is
    not hollow (the degraded card path fills title and price from it).
    """
    params = _first_dict(merged.get("pageParams"))
    if params.get("pageId") != _PRODUCT_PAGE_ID:
        return False
    if fallback:
        return False
    return all(not _as_dict(merged.get(name)) for name in _CARD_PRODUCT_COLLECTIONS)


def _shell_product_id(merged: dict[str, Any]) -> str:
    """The productId echoed by pageParams on a product frame, if present."""
    params = _as_dict(_first_dict(merged.get("pageParams")).get("params"))
    product_id = params.get("productId")
    return str(product_id) if product_id else ""


def _picture_url(node: Any) -> str:
    if not isinstance(node, dict):
        return ""
    base = node.get("baseUrl")
    if isinstance(base, str) and base:
        return base.rstrip("/") + _ORIG_SUFFIX
    namespace, group_id, name = node.get("namespace"), node.get("groupId"), node.get("imageName")
    if namespace and group_id and name:
        return f"https://avatars.mds.yandex.net/get-{namespace}/{group_id}/{name}{_ORIG_SUFFIX}"
    return ""


def _absolute_url(raw: Any, product_id: Any = None, slug: Any = None) -> str:
    if isinstance(raw, str) and raw.strip():
        cand = raw.strip()
        if cand.startswith("//"):
            cand = f"https:{cand}"
        elif cand.startswith("http://"):
            cand = "https://" + cand[len("http://") :]
        elif not cand.startswith("https://") and not cand.startswith("/") and "/" in cand and ":" not in cand:
            cand = "/" + cand
        linked = page_link(cand, SITE_BASE, ALLOWED_HOSTS)
        if linked:
            return linked
    if product_id:
        return card_url(product_id, slug)
    return ""


# Yandex moved product pages to /card/{slug}/{id}; the old /product/{id} now answers
# with an empty page frame (#105). Any slug resolves — the id alone selects the
# product — so a placeholder stands in when the slug is unknown (live 2026-10-12).
CARD_SLUG_PLACEHOLDER = "x"


def card_url(product_id: Any, slug: Any = None) -> str:
    """The product page URL for ``product_id``; ``slug`` is cosmetic."""
    return f"https://market.yandex.ru/card/{slug or CARD_SLUG_PLACEHOLDER}/{product_id}"


# START_BLOCK_SEARCH_RESULTS
def parse_search(html: str) -> dict[str, Any]:
    """Parse a search results page into products plus result metadata.

    Two prices are reported per item and the distinction is not cosmetic:
    ``price_rub`` is what anyone pays, while ``price_with_plus`` is the
    conditional price for paying with Yandex Pay (earlier Yandex Plus).
    Reporting only the latter would quote a price most callers cannot get.

    ``price_rub`` comes from the snippet's cart price
    (``productPayload.cartButton.price``, mirrored by the baobab's
    ``withDiscount`` additional price) — never from ``offer.price.value`` or
    ``baobabPayload.price`` alone: on discounted rows both of those carry the
    STRUCK-THROUGH base price. Verified live 2026-09-11 against the product
    card for the same offer (Tuvio TKP2117S: SERP cart price 2293 == card
    ``prices.price``, while ``offer.price.value`` and the baobab base price
    both carry the struck-through ``initialPrice`` 3698). The struck-through
    figure is surfaced separately as ``price_old_rub``.

    When the page carries no collection bundle at all (anonymous serving since
    2026-09-12), the rows come from the first-screen snippet payloads instead
    (``parse_zone_items``, status ``ok_zone``) with the same price semantics;
    only when those are missing too does the Plus-only schema.org list stand
    in (``ok_ldjson_only``).

    A search row describes the SERP snippet's offer, which is not necessarily
    the offer a card for the same product id defaults to: one id covers a
    product family, and Yandex may show one member in search (REDMOND KM243,
    sku 4668084807) while the card defaults to another (KM245). Rows are
    SERP-faithful; reconcile them with cards by ``sku_id``, not by product
    URL.
    """
    if looks_like_captcha(html):
        return {"status": ParseStatus.CAPTCHA, "items": [], "total": None}

    collections = find_search_collections(html)
    source = collections if collections is not None else merge_card_collections(html)
    visible = _first_dict(source.get("visibleSearchResult"))

    result: dict[str, Any] = {
        "status": ParseStatus.OK,
        "query": visible.get("text") or "",
        "total": _to_int(visible.get("total")),
        "page": _to_int(visible.get("page")),
        "page_count": _to_int(visible.get("pageCount")),
        "has_next_page": bool(visible.get("hasNextPage")),
        "items": [],
    }

    if not collections:
        # No collection bundle (the post-2026-09-12 anonymous page): the first
        # screen of snippets still ships its data-zone-data payloads, which
        # carry both prices — read those before the Plus-only schema.org list.
        zone_items = parse_zone_items(html)
        if zone_items:
            result["items"] = zone_items
            result["status"] = ParseStatus.OK_ZONE
            return result
        fallback = ldjson_item_list(html)
        if fallback:
            result["items"] = fallback
            result["status"] = ParseStatus.OK_LDJSON_ONLY
            return result
        result["status"] = ParseStatus.EMPTY if EMPTY_RESULT_MARKER in html else ParseStatus.NO_PRODUCTS_FOUND
        return result

    show_places = _as_dict(collections.get("productShowPlace"))
    visible_entities = _as_dict(collections.get("visibleEntity"))
    search_results = _as_dict(collections.get("searchResult"))

    # Follow the page's own ordering when it is available, so results come back
    # in the order a human would see them.
    ordered_ids = [
        entity_id
        for search_result in search_results.values()
        if isinstance(search_result, dict)
        for entity_id in (search_result.get("visibleEntityIds") or [])
        if isinstance(entity_id, str) and entity_id.startswith("showPlace_")
    ]
    if ordered_ids:
        places = [
            show_places[visible_entities[entity_id]["productShowPlaceId"]]
            for entity_id in ordered_ids
            if isinstance(visible_entities.get(entity_id), dict)
            and visible_entities[entity_id].get("productShowPlaceId") in show_places
        ]
    else:
        places = [place for place in show_places.values() if isinstance(place, dict)]

    result["items"] = _collection_items(collections, places)
    if not result["items"]:
        result["status"] = ParseStatus.EMPTY if EMPTY_RESULT_MARKER in html else ParseStatus.NO_PRODUCTS_FOUND
    return result


def _collection_items(collections: dict[str, Any], places: list[Any]) -> list[dict[str, Any]]:
    """Build search rows in page order, keeping distinct snippets for the same product."""
    offers = _as_dict(collections.get("offer"))
    products = _as_dict(collections.get("product"))
    snippets = _as_dict(collections.get("productSnippet"))
    shops = _as_dict(collections.get("shop"))
    vendors = _as_dict(collections.get("vendor"))
    offer_places = _as_dict(collections.get("offerShowPlace"))

    items: list[dict[str, Any]] = []
    seen: set[Any] = set()
    for place in places:
        if not isinstance(place, dict):
            continue
        product_id = place.get("productId")
        snippet_id = place.get("productSnippetId")
        # Dedupe by snippet: one product can appear several times as different
        # offers, and the snippet is the on-screen position.
        key = snippet_id or (product_id, place.get("id"))
        if key in seen:
            continue
        seen.add(key)

        snippet = snippets.get(snippet_id) if snippet_id else None
        payload = snippet.get("productPayload") if isinstance(snippet, dict) else None
        payload = payload if isinstance(payload, dict) else {}
        baobab = snippet.get("baobabPayload") if isinstance(snippet, dict) else None
        baobab = baobab if isinstance(baobab, dict) else {}

        offer: dict[str, Any] = {}
        offer_place_id = place.get("defaultOfferShowPlaceId")
        if offer_place_id and isinstance(offer_places.get(offer_place_id), dict):
            offer_candidate = offers.get(offer_places[offer_place_id].get("offerId"))
            offer = offer_candidate if isinstance(offer_candidate, dict) else {}
        if not offer and isinstance(snippet_id, str) and snippet_id.startswith("prime-"):
            offer_candidate = offers.get(snippet_id[len("prime-") :])
            offer = offer_candidate if isinstance(offer_candidate, dict) else {}

        product = products.get(str(product_id)) if product_id is not None else None
        product = product if isinstance(product, dict) else {}

        price_node = _as_dict(payload.get("price"))
        # The everyday price, in decreasing order of trust: what the snippet's
        # cart button charges (== the figure displayed big on the page), the
        # baobab's withDiscount price, and only then offer.price.value. The
        # latter two structural fields both carry the STRUCK-THROUGH base price
        # on discounted rows — quoting offer.price.value as the everyday price
        # was the pre-fix bug (Tuvio TKP2117S: 3698 instead of 2293, live
        # check 2026-09-11).
        cart_raw = _cart_price_value(payload.get("cartButton"))
        with_discount_raw = _additional_price(baobab, "withDiscount")
        offer_raw = (_as_dict(offer.get("price"))).get("value")
        price_rub, everyday_refused = _first_price(cart_raw, with_discount_raw, offer_raw)

        # The subscriber price: the display node's own actualPrice, else the
        # baobab's yaBank figure. Both are the Plus role, so an unreadable one
        # may fall through to the other — but the refused text is still kept.
        actual_raw = _amount_price_value(price_node.get("actualPrice"))
        ya_bank_raw = _additional_price(baobab, "yaBank")
        price_with_plus = _to_money(actual_raw)
        plus_refused = _refused(actual_raw, price_with_plus)
        if price_with_plus is None:
            price_with_plus = _to_money(ya_bank_raw)
            plus_refused = plus_refused or _refused(ya_bank_raw, price_with_plus)

        # Struck-through reference: the display node's own old/initial price
        # when present, else the baobab base price — but only while it actually
        # sits above the everyday price. On undiscounted rows the baobab price
        # IS the everyday price and nothing is struck through.
        # A refused candidate is reported only when no candidate parsed, so a
        # reference that ends null because of bad money is never quiet.
        old_refused = None
        price_old = None
        for old_raw in (
            _amount_price_value(price_node.get("oldPrice")),
            _amount_price_value(price_node.get("initialPrice")),
        ):
            price_old = _to_money(old_raw)
            old_refused = old_refused or _refused(old_raw, price_old)
            if price_old is not None:
                break
        if price_old is None:
            baobab_raw = baobab.get("price")
            baobab_price = _to_money(baobab_raw)
            old_refused = old_refused or _refused(baobab_raw, baobab_price)
            if baobab_price is not None and price_rub is not None and baobab_price > price_rub:
                price_old = baobab_price
        if price_old is not None:
            old_refused = None

        rating_node = _as_dict(payload.get("rating"))
        delivery = _as_dict(offer.get("delivery"))

        vendor_id = offer.get("vendorId")
        supplier_id = offer.get("supplierId")
        vendor = vendors.get(str(vendor_id)) if vendor_id is not None else None
        shop = shops.get(str(supplier_id)) if supplier_id is not None else None

        titles = _as_dict(product.get("titles"))
        offer_titles = _as_dict(offer.get("titles"))
        title_node = _as_dict(payload.get("title"))
        gallery = _as_dict(payload.get("gallery"))
        media = _as_list(gallery.get("mediaItems"))

        row = {
            "product_id": str(product_id) if product_id is not None else None,
            "sku_id": offer.get("skuId"),
            "title": title_node.get("value") or titles.get("raw") or offer_titles.get("raw") or "",
            "brand": (vendor or {}).get("name") or "",
            "seller": (shop or {}).get("name") or "",
            # Cart price first: it is what the page displays and charges;
            # offer.price.value is structural but carries the strike-through
            # on discounted rows, so it is only a last-resort fallback.
            "price_rub": price_rub,
            "price_with_plus": price_with_plus,
            "price_old_rub": price_old,
            "currency": (_as_dict(offer.get("price"))).get("currency") or "RUR",
            "rating": _to_number(rating_node.get("ratingValue")),
            "rating_count": _to_int(rating_node.get("ratingCount")),
            "in_stock": delivery.get("inStock") if isinstance(delivery.get("inStock"), bool) else None,
            "is_express": bool(delivery.get("isExpress")),
            "url": _absolute_url((_as_dict(place.get("urls"))).get("direct"), product_id, product.get("slug")),
            "image": _picture_url((media[0] or {}).get("picture") if media else None),
            "source": "ssr",
        }
        # The raw text of money the shared parser refused, so the connector can
        # report the field instead of dropping it silently. Present only when
        # something was actually refused.
        if everyday_refused:
            row["price_text"] = everyday_refused
        if plus_refused:
            row["price_with_plus_text"] = plus_refused
        if old_refused:
            row["price_old_text"] = old_refused
        items.append(row)
    return items


# END_BLOCK_SEARCH_RESULTS


def _rating_from_snippets(merged: dict[str, Any]) -> dict[str, Any]:
    snippet = _first_dict(merged.get("productServiceSnippets"))
    product_snippet = _as_dict(snippet.get("productSnippet"))
    payload = _as_dict(product_snippet.get("productPayload"))
    rating = _as_dict(payload.get("rating"))
    return rating


def _stars_from_stats(stats: Any) -> dict[int, int]:
    if not isinstance(stats, dict):
        return {}
    out: dict[int, int] = {}
    for star in range(1, 6):
        value = _to_int(stats.get(f"cnt{star}"))
        out[star] = value if value is not None else 0
    return out


def _stars_from_distribution(distribution: Any) -> dict[int, int]:
    if not isinstance(distribution, dict):
        return {}
    out: dict[int, int] = {}
    for part in distribution.get("parts") or []:
        if not isinstance(part, dict):
            continue
        star = _to_int(part.get("value"))
        count = _to_int(part.get("number"))
        if star is not None and 1 <= star <= 5:
            out[star] = count if count is not None else 0
    return out


# START_BLOCK_REVIEW_PARSING
def parse_reviews(merged: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract the reviews embedded in a product page's state.

    Only the first ~13 reviews are server-rendered; the dedicated ``/reviews``
    URL renders none at all (they load over XHR), so the card is the only usable
    source without the closed API.
    """
    reviews_collection = _as_dict(merged.get("reviews"))
    raw_reviews = reviews_collection.get("reviews")
    if not isinstance(raw_reviews, list):
        return []

    out: list[dict[str, Any]] = []
    for raw in raw_reviews:
        if not isinstance(raw, dict):
            continue
        date = ""
        for descriptor in raw.get("descriptor") or []:
            if isinstance(descriptor, dict) and descriptor.get("type") == "text" and descriptor.get("content"):
                date = str(descriptor["content"])
                break
        votes = _as_dict(raw.get("votes"))
        photos = [
            url
            for item in (raw.get("media") or [])
            if isinstance(item, dict) and (url := _picture_url(item.get("picture")))
        ]
        out.append(
            {
                "rating": _to_int(raw.get("rating")),
                "date": date,
                "pros": str(raw.get("pro") or ""),
                "cons": str(raw.get("contra") or ""),
                "comment": str(raw.get("comment") or ""),
                "votes_up": _to_int(votes.get("votesAgree")) or 0,
                "votes_down": _to_int(votes.get("votesReject")) or 0,
                "photos": photos,
            }
        )
    return out


# END_BLOCK_REVIEW_PARSING


def parse_card(html: str) -> dict[str, Any]:
    """Parse a product page into a card, its rating breakdown and its reviews.

    Three prices are surfaced because Yandex shows three: the subscriber price
    (``price_with_plus``), the current everyday price (``price_rub``), and the
    pre-discount reference (``price_before_discount_rub``).

    The everyday price comes from ONE place only: the card's explicit
    ``oldPrices`` entry of type ``regular``. ``mainPrice`` is the SUBSCRIBER
    (Yandex Plus) price — the card shows it big and keeps the everyday price in
    the regular entry (live capture: mainPrice 18796 with subtype ``ya-card``,
    regular 19377) — so it is never promoted to ``price_rub``. A card with no
    regular entry therefore has an UNKNOWN everyday price: it stays ``None``
    instead of borrowing the subscriber amount, which would make a comparison
    certify a price most buyers cannot get.
    """
    if looks_like_captcha(html):
        return {"status": ParseStatus.CAPTCHA, "reviews": []}

    merged = merge_card_collections(html)
    fallback = ldjson_product(html)

    all_prices = _first_dict(merged.get("allPrices"))
    baobab = _as_dict(all_prices.get("baobab"))
    title_node = _first_dict(merged.get("titleV2"))
    vendor_node = _as_dict(title_node.get("vendor"))

    product_id = baobab.get("productId")
    if not product_id and fallback.get("url"):
        match = re.search(r"/(\d+)(?:\?|$)", str(fallback["url"]))
        if match:
            product_id = match.group(1)

    price_node = _first_dict(merged.get("price"))
    main_price = _as_dict(price_node.get("mainPrice"))
    main_raw = (_as_dict(main_price.get("price"))).get("value")
    fallback_raw = fallback.get("price")
    price_with_plus = _to_money(main_raw)
    plus_refused = _refused(main_raw, price_with_plus)
    if price_with_plus is None:
        price_with_plus = _to_money(fallback_raw)
        plus_refused = plus_refused or _refused(fallback_raw, price_with_plus)

    price_regular = price_before_discount = None
    everyday_refused = old_refused = None
    for old_price in price_node.get("oldPrices") or []:
        if not isinstance(old_price, dict):
            continue
        raw = (_as_dict(old_price.get("price"))).get("value")
        value = _to_money(raw)
        if old_price.get("type") == "regular":
            price_regular = value
            everyday_refused = _refused(raw, value)
        elif old_price.get("type") == "withoutDiscount":
            price_before_discount = value
            old_refused = _refused(raw, value)

    rating_node = _rating_from_snippets(merged)
    reviews_collection = _as_dict(merged.get("reviews"))
    rating_stats = _as_dict(reviews_collection.get("ratingStats"))
    review_stats = _as_dict(reviews_collection.get("reviewStats"))
    business_stats = _first_dict(merged.get("businessRatingStats"))
    shop_info = _first_dict(merged.get("shopInfo"))

    rating = _to_number(rating_node.get("ratingValue"))
    if rating is None:
        rating = _to_number(rating_stats.get("ratingValue")) or _to_number(rating_stats.get("roundedRating"))
    if rating is None:
        rating = _to_number(business_stats.get("ratingValue"))

    rating_count = _to_int(rating_node.get("ratingCount")) or _to_int(rating_stats.get("ratingCount"))
    if rating_count is None:
        rating_count = _to_int(business_stats.get("ratingCount"))

    stars = _stars_from_stats(rating_node.get("ratingCountStats"))
    if not stars:
        stars = _stars_from_distribution(reviews_collection.get("distribution"))

    result = {
        "status": ParseStatus.OK,
        "product_id": str(product_id) if product_id else "",
        "sku_id": str(baobab.get("skuId") or fallback.get("sku") or ""),
        "title": str(title_node.get("title") or fallback.get("title") or ""),
        "brand": str(vendor_node.get("name") or fallback.get("brand") or ""),
        "description": str(fallback.get("description") or ""),
        "image": str(fallback.get("image") or ""),
        "seller": str(shop_info.get("shopName") or shop_info.get("name") or business_stats.get("shopName") or ""),
        # The everyday price is the explicit regular price, never the
        # subscriber amount: a card without one has an unknown everyday price.
        "price_rub": price_regular,
        "price_with_plus": price_with_plus,
        "price_before_discount_rub": price_before_discount,
        "discount_percent": _to_int(price_node.get("discountPercent")),
        "currency": (_as_dict(main_price.get("price"))).get("currency") or fallback.get("currency") or "RUR",
        "offers_count": _to_int(baobab.get("numOffers")),
        "rating": rating,
        "rating_count": rating_count,
        "review_count": _to_int(rating_node.get("reviewsCount")) or _to_int(review_stats.get("reviewsCount")),
        "rating_stars": stars,
        "reviews": parse_reviews(merged),
    }
    # The raw text of money the shared parser refused, so the connector can
    # report the field instead of dropping it silently. Present only when
    # something was actually refused.
    if everyday_refused:
        result["price_text"] = everyday_refused
    if plus_refused:
        result["price_with_plus_text"] = plus_refused
    if old_refused:
        result["price_old_text"] = old_refused
    if (
        not result["title"]
        and result["price_rub"] is None
        and result["price_with_plus"] is None
        and _empty_product_shell(merged, fallback)
    ):
        # A hollow frame, not a card: report it as itself so the caller can
        # classify it as degraded serving (inconclusive) instead of blaming
        # the parsers (drift). pageParams still echoes the requested id.
        result["status"] = ParseStatus.EMPTY_PRODUCT_SHELL
        result["product_id"] = result["product_id"] or _shell_product_id(merged)
    return result
