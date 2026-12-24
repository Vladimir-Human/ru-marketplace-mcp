"""DNS-Shop MCP connector.

DNS sits behind Qrator's JavaScript proof-of-work: every dynamic page answers
HTTP 401 with a ~349 KB challenge script, and the one route not behind it
(``/ajax-state/product-buy/``) wants a CSRF token you can only get from a page
that *is* behind it. No header trick clears a proof-of-work — but a real
Chrome executes it natively, so every read here runs in the operator's browser
over CDP and parses the rendered DOM.

Verified live July 2026 from a datacenter IP (docs/ANTI_BOT.md):
  - every dynamic page — 401 + Qrator challenge
  - ``restapi.dns-shop.ru`` — 403 even from residential (internal SSR address)
  - anonymously reachable: ``robots.txt``, ``sitemap.xml`` (~600k product URLs)

The CDP route needs verification from the operator's machine: the DOM tile
selectors below are written against the public catalog layout, and only a
challenge-passed session can confirm them. Run dns_selfcheck from your Chrome
first — its verdict tells you which case you are in.

NEVER write to stdout in a stdio MCP server — it corrupts JSON-RPC.
"""
# START_MODULE_CONTRACT
# PURPOSE: Expose DNS-Shop product search and cards from rendered pages.
# SCOPE: Read-only paced CDP reads; reject Qrator walls before mapping or caching.
# DEPENDS: FastMCP; mcp_core DOM/CDP/cache/pacing/kit; models_output; settings; shape_reference.
# LINKS: M-DNS; M-KIT; M-COMPARE; M-MARKETPLACE; R-SELFCHECK-GATES-PRICE; R-DNS-FIRST-VISIT-PRICES; R-DNS-CARD-OFFER; packages/dns-connector/tests; M-SOURCES; R-NAV-HOSTS.invariant.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _polite_wait: Delegate this source's pacing gap to mcp_core.kit.polite_wait.
# _extract_product_id: Validate bare handles or dns-shop.ru product URLs before navigation (shared host check).
# _search_item_from_tile: Adapt DOM price/availability fields into public models.
# _cdp_render: Delegate paced browser navigation and extractor execution to mcp_core.kit.render_json.
# _render_search: Render a search page; once more when no tile carries a price (R-DNS-FIRST-VISIT-PRICES).
# _is_qrator_wall: Detect positive document-title or Qrator-markup evidence.
# dns_search: Reject walls before mapping/cache; flag unrecognized empty grids; warn when a required key vanishes.
# dns_card: Scope title, prices and stock to the main product; reject walls and never cache offers missing both signals.
# dns_selfcheck: Classify walls as inconclusive/blocked; not an MCP tool.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
import datetime
import re
import urllib.parse
from typing import Annotated, Any

from fastmcp import Context, FastMCP
from mcp.types import ToolAnnotations
from mcp_core import resilience as R
from mcp_core.cache import TTLCache
from mcp_core.challenge import classify_nav_blocked, detect_challenge_page_payload
from mcp_core.dom import JS_HELPERS
from mcp_core.errors import (
    BadRequestError,
    ChallengeRequiredError,
    NotFoundError,
    ParserDriftError,
    ToolError,
    TransportDownError,
    raise_tool_error,
    raise_tool_error_from,
)
from mcp_core.kit import host_checked_id, page_link, polite_wait, render_json
from mcp_core.logging import log_event
from mcp_core.output_schema import apply_compact_output_schemas
from mcp_core.pacing import Pacer
from mcp_core.redact import redact_error_text as _redact
from mcp_core.resources import register_reference_resources
from mcp_core.sources import BY_NAME
from mcp_core.transport.chrome_cdp import NavBlocked
from pydantic import Field

from dns_connector.models_output import (
    DnsCardResponse,
    DnsSearchItemOut,
    DnsSearchResponse,
    DnsSelfcheckResponse,
    MetaOut,
)
from dns_connector.settings import get_settings
from dns_connector.shape_reference import SEARCH_REQUIRED_KEYS, SEARCH_SHAPE_REFERENCE

_settings = get_settings()

SERVER_VERSION = "3.1.2"
SERVER_STARTED_AT = datetime.datetime.now(datetime.UTC).isoformat().replace("+00:00", "Z")

ALLOWED_HOSTS = BY_NAME["dns"].page_hosts
SITE_BASE = "https://www.dns-shop.ru"
SEARCH_URL = f"{SITE_BASE}/search/"

MAX_BODY_BYTES = _settings.max_body_bytes
_min_gap = _settings.min_gap

# Real product routes, confirmed live July 2026 from a challenge-passed session:
#   citilink  /product/noutbuk-lenovo-2169270/   slug ending in a numeric id
#   dns       /product/b7a1667f9b19ed20/         16-hex id
# The original pattern demanded 24 hex — a MongoDB ObjectId shape neither site
# uses — so every search returned zero tiles and reported drift.
#
# The charset is deliberately narrower than "anything but a slash". This id is
# interpolated straight back into a URL that opens in the operator's logged-in
# Chrome, so `?`, `#`, `%` and `.` stay out: they would let a caller append a
# query string or walk the path on a page we then render with their cookies.
_ID_CHARS = r"[A-Za-z0-9_-]"
_PRODUCT_ID_RE = re.compile(rf"/product/(?:(?:analog|card)/)?(?!(?:analog|card)(?:/|$))({_ID_CHARS}+)")
_BARE_ID_RE = re.compile(rf"(?!(?:analog|card)$){_ID_CHARS}{{4,}}")

mcp = FastMCP(
    name="dns-connector",
    version=SERVER_VERSION,
    instructions=(
        "DNS-Shop electronics catalog: search and product cards. Every read "
        "runs in the operator's own Chrome over CDP — Qrator's proof-of-work "
        "blocks all anonymous access. Start with dns_search; dns_card takes a "
        "product id or dns-shop.ru product URL. "
        "Every tool's full field list and error codes are MCP resources (`guide://<source>/<tool>`); all error codes together are `marketplace://errors`."
    ),
)

_cache: TTLCache = TTLCache(ttl_s=_settings.cache_ttl, max_entries=128)
_pacer = Pacer(_min_gap)
_cdp_lock = asyncio.Lock()


async def _polite_wait() -> None:
    """Space this source's requests out, and back off if it refused us.

    Reads ``_min_gap`` at call time so an operator or a test can retune the
    pace without rebuilding the pacer. The pacing itself is shared
    (mcp_core.kit); this module-level name stays because the tools call it and
    the tests patch it.
    """
    await polite_wait(_pacer, _min_gap)


def _extract_product_id(raw: str) -> str | None:
    """Pull the product id out of a dns-shop.ru product URL or a bare id.

    Host-checked on purpose. The id is the only thing that survives this
    function, and the card URL is rebuilt from SITE_BASE, so a caller cannot
    smuggle ``/product/<id>`` into a path on someone else's domain and
    steer the operator's logged-in Chrome there. The check is the shared one
    (mcp_core.kit.host_checked_id); this pattern and this host are ours.
    """
    return host_checked_id(raw, hosts=ALLOWED_HOSTS, path_re=_PRODUCT_ID_RE, bare_re=_BARE_ID_RE)


# Why this extractor returns TEXT and not numbers
# ------------------------------------------------
# Audit 2026-07-28, against the live grid (query «ноутбук», Moscow):
#
#   1. It keyed on `a[href*="/product/"]` and walked up with
#      `closest('[class*="catalog-product"], ..., li, div')`. `closest()` tests
#      THE ELEMENT ITSELF before any ancestor, and the first product anchor in a
#      DNS tile is the image link, whose own class is
#      `catalog-product__image-link` — which matches `[class*="catalog-product"]`.
#      So the "card" resolved to that anchor, not to the tile. Measured on the
#      captured grid: the resolved node has textContent length 0, the real tile
#      root has 402. Every tile therefore produced title=null and price=null
#      while the page showed 48 perfectly good products.
#      The tile ROOT is the single BEM block `.catalog-product`; the inner nodes
#      are `catalog-product__*`, which is why an exact class match finds the root
#      and a substring match cannot distinguish them. Tiles are now selected
#      directly and never inferred by walking up from an anchor.
#
#   2. Price was `Math.min` over lines matching /руб|₽/. DNS tiles carry
#      "от 5 751 ₽/ мес." next to a 58 999 ₽ price, so the minimum is the
#      monthly instalment. That is worse than null: it validates, it looks
#      plausible, and it is wrong. Confirmed on the live tile for HUAWEI
#      MateBook D 16 (58 999 ₽ shown, 5 751 ₽/мес instalment).
#
#   3. The strikethrough price lives in `.product-buy__prev` and carries NO
#      currency glyph ("54 999"), so the /руб|₽/ filter could never see it.
#
# So the JS no longer does arithmetic. It returns the raw display strings from
# named elements and lets mcp_core.resilience.coerce_price parse them, because
# that helper already handles non-breaking spaces, a missing glyph and comma
# decimals — and refuses an ambiguous multi-number blob instead of concatenating
# it into nonsense.
#
# It also reads textContent rather than innerText. innerText depends on layout
# and CSS visibility, which is exactly the kind of thing that differs between a
# warm tab and a freshly navigated one; textContent is stable and is what the
# fixture test can assert against.
_SEARCH_EXTRACT_TEMPLATE = """
() => {
    //__SHARED_HELPERS__
    // Search results render inside an iframe in at least one of this site's
    // layouts — confirmed live in July 2026, where the top-level document held
    // zero product anchors while the grid sat in a same-origin frame. Reading
    // only `document` makes that layout look like a dead parser. Collect the
    // frames we are allowed to read and treat them as one page.
    const docs = [document];
    for (const frame of document.querySelectorAll('iframe')) {
        try {
            if (frame.contentDocument) docs.push(frame.contentDocument);
        } catch (e) {
            // Cross-origin frame: not ours to read, and not where our tiles are.
        }
    }

    // The tile root, resolved without closest(). Exact-match the BEM block so
    // `catalog-product__image` cannot masquerade as the tile.
    const tiles = [];
    for (const doc of docs) {
        for (const t of doc.querySelectorAll('.catalog-product')) tiles.push(t);
    }
    // Fallback for a renamed grid: take each product anchor's OUTERMOST ancestor
    // that still holds exactly one product link, which is the tile by definition.
    const ID_RE = /\\/product\\/(?:(?:analog|card)\\/)?(?!(?:analog|card)(?:\\/|$))([A-Za-z0-9_-]+)/;
    if (!tiles.length) {
        const seenTile = new Set();
        for (const doc of docs) {
            for (const a of doc.querySelectorAll('a[href*="/product/"]')) {
                let node = a, best = a;
                for (let hop = 0; hop < 8 && node.parentElement; hop++) {
                    node = node.parentElement;
                    const links = node.querySelectorAll('a[href*="/product/"]');
                    const ids = new Set();
                    for (const l of links) {
                        const mm = (l.href || '').match(ID_RE);
                        if (mm) ids.add(mm[1]);
                    }
                    if (ids.size > 1) break;
                    best = node;
                }
                if (!seenTile.has(best)) { seenTile.add(best); tiles.push(best); }
            }
        }
    }

    const out = [];
    const seen = new Set();
    for (const tile of tiles) {
        // Prefer the NAME link: the image link carries no text.
        const nameEl = tile.querySelector('a.catalog-product__name')
            || tile.querySelector('a[href*="/product/"][title]')
            || tile.querySelector('a[href*="/product/"]');
        if (!nameEl) continue;
        const href = nameEl.href || '';
        const m = href.match(ID_RE);
        if (!m || seen.has(m[1])) continue;
        seen.add(m[1]);

        // Drop the bracketed short-spec blob from the title; keep the product name.
        const title = cleanTextWithout(nameEl, ['.catalog-product__short-specs'])
            || nameEl.getAttribute('title')
            || null;

        // Current price: skip adjacent card/split siblings and drop the
        // strikethrough child plus the "от N ₽/ мес." instalment sub-line.
        const priceDrop = ['.product-buy__prev', '.product-buy__sub', '.product-buy__hint'];
        const priceEl = selectRegularPriceEl(tile, '.product-buy__price', priceDrop)
            || selectRegularPriceEl(tile, '[class*="product-buy__price"]', priceDrop);
        const priceText = cleanPriceText(priceEl, priceDrop);
        const oldPriceText = cleanPriceText(selectRegularPriceEl(tile, '.product-buy__prev'));
        const availText = cleanText(tile.querySelector('.available')) || cleanText(tile.querySelector('[class*="available"]'));

        out.push({
            product_id: m[1],
            title: title,
            price_text: priceText,
            old_price_text: oldPriceText,
            availability_text: availText,
            image_url: tile.querySelector('.catalog-product__image img')?.getAttribute('data-src')
                || tile.querySelector('.catalog-product__image img')?.getAttribute('src') || '',
            url: href
        });
        if (out.length >= 48) break;
    }
    // Explicit Qrator nodes/scripts, not words in product descriptions.
    const qratorWall = !!document.querySelector('script[src*="qrator"], [id^="qrator"], [class^="qrator"]');
    return JSON.stringify({items: out, title: document.title || '', qrator_wall: qratorWall});
}
"""

_CARD_EXTRACT_TEMPLATE = """
() => {
    //__SHARED_HELPERS__
    // A recommendation can wrap a mini-card or sit inside the main card.
    // Skip foreign ancestors when picking a node, and foreign descendants
    // when reading a wrapper's text. Never modify the operator's live DOM.
    const excluded = 'script, style, noscript, template, aside, .catalog-product, .product-card-top, '
        + '[class*="recommend" i], [class~="related-products" i], [class~="relatedproducts" i], '
        + '[class*="accessor"], [class*="analog"], [class*="similar"], '
        + '[class*="carousel"], [class*="slider"]';
    const belongsTo = (el, root) => {
        for (let node = el; node && node !== root; node = node.parentElement) {
            if (node.matches(excluded)) return false;
        }
        return true;
    };
    const firstIn = (root, sel) => {
        for (const el of root.querySelectorAll(sel)) {
            if (belongsTo(el, root)) return el;
        }
        return null;
    };
    const body = document.body || document;
    // A top may itself carry a layout modifier such as "with-slider".
    // Test its parents for rails, then prefer the top holding the product title.
    const tops = Array.from(body.querySelectorAll('.product-card-top:not(aside):not(.catalog-product)'))
        .filter(top => belongsTo(top.parentElement, body));
    // Give a product heading in the card priority over a heading in a rail.
    // Some layouts put the heading next to the card or omit the wrapper.
    const titleIn = root => firstIn(root, 'h1') || firstIn(root, '[class*="product-card-top__title"]');
    const scope = tops.find(top => titleIn(top)) || tops[0] || body;
    const titleEl = titleIn(scope) || (scope === body ? null : titleIn(body));
    const title = cleanTextWithout(titleEl, [excluded]);
    const pickScopedPrice = (sel, dropSelectors) => {
        let fallback = null;
        for (const el of scope.querySelectorAll(sel)) {
            if (!belongsTo(el, scope)) continue;
            if (isNonRegularPriceKind(el, scope)) continue;
            const text = cleanPriceText(el, dropSelectors);
            if (!text) continue;
            if (isNonRegularPriceText(text)) {
                if (!fallback) fallback = el;
                continue;
            }
            return el;
        }
        return fallback;
    };
    const priceDrop = [excluded, '.product-buy__prev', '.product-buy__sub', '.product-buy__hint'];
    const priceEl = pickScopedPrice('.product-buy__price', priceDrop)
        || pickScopedPrice('[class*="product-buy__price"]', priceDrop);
    const priceText = cleanPriceText(priceEl, priceDrop);
    const oldPriceEl = pickScopedPrice('.product-buy__prev', [excluded]);
    const oldPriceText = cleanPriceText(oldPriceEl, [excluded]);

    const availEl = firstIn(scope, ':scope .order-avail-wrap .available') || firstIn(scope, '.available');
    const availText = cleanTextWithout(availEl, [excluded]);
    // Without a stock widget, look for an explicit signal in the same offer.
    // A missing signal is unknown, not an invitation to look elsewhere.
    const stock = availText || cleanTextWithout(scope, [excluded, 'h1', '.product-card-top__title']) || '';
    const negAvail = /Нет в наличии|Под заказ|Закончился|распродан|недоступен|снят с продаж/i;
    let available = null;
    if (negAvail.test(stock)) available = false;
    else if (/В наличии/i.test(stock)) available = true;

    // Keep challenge evidence separate from the product name.
    const qratorWall = !!document.querySelector('script[src*="qrator"], [id^="qrator"], [class^="qrator"]');
    return JSON.stringify({
        title: title,
        qrator_wall: qratorWall,
        price_text: priceText,
        old_price_text: oldPriceText,
        availability_text: availText,
        is_available: available,
        page_title: document.title || ''
    });
}
"""

# Shared with every other CDP source through mcp_core.dom, so a fix to tile
# resolution or price selection lands on all of them at once instead of being
# copied four times and drifting three ways.
_SEARCH_EXTRACT_JS = _SEARCH_EXTRACT_TEMPLATE.replace("//__SHARED_HELPERS__", JS_HELPERS)
_CARD_EXTRACT_JS = _CARD_EXTRACT_TEMPLATE.replace("//__SHARED_HELPERS__", JS_HELPERS)


def _search_item_from_tile(tile: dict[str, Any]) -> DnsSearchItemOut:
    """Map one extracted tile onto the wire shape, parsing prices in Python.

    Accepts BOTH shapes on purpose. The extractor now returns ``price_text`` /
    ``old_price_text``, but a payload cached by an older build (or a fixture
    written against it) still carries numeric ``price_rub``, and a cache entry
    outliving a deploy must not start answering with nulls. The wire shape is
    unchanged either way: ``price_rub`` is a float or None, never 0.
    """
    price = R.price_from_texts(tile.get("price_text"), tile.get("price_rub"))
    old_price = R.price_from_texts(tile.get("old_price_text"), tile.get("old_price_rub"))
    # A strikethrough below the current price is a drifted read, not a discount:
    # report the pair only when it is internally consistent.
    if price is not None and old_price is not None and old_price <= price:
        old_price = None
    image_url = tile.get("image_url")
    raw_url = tile.get("url")
    norm_url = (
        page_link(raw_url, SITE_BASE, ALLOWED_HOSTS)
        if isinstance(raw_url, str) and raw_url.strip()
        else ("" if raw_url == "" else None)
    )
    return DnsSearchItemOut(
        product_id=tile.get("product_id"),
        title=R.flatten_text(tile.get("title")),
        price_rub=price,
        old_price_rub=old_price,
        url=norm_url,
        image_url=image_url if isinstance(image_url, str) and image_url.startswith(("http", "//")) else "",
    )


async def _cdp_render(url: str, extract_js: str, wait_ms: int, ctx: Context | None) -> dict[str, Any]:
    """Open ``url`` in the operator's Chrome, let Qrator pass, extract.

    The first navigation pays the proof-of-work (wait_ms is generous for that
    reason); later reads on the same session are fast. Serialized via _cdp_lock.
    The extractor runs under the connector's own budget (DNS_TIMEOUT), read at
    call time so an operator or a test can retune it without a rebuild.
    The mechanism is shared (mcp_core.kit.render_json); this module-level name
    stays because the tools call it and the tests patch it.
    """
    return await render_json(
        url,
        extract_js,
        wait_ms,
        lock=_cdp_lock,
        allowed_hosts=ALLOWED_HOSTS,
        wait=_polite_wait,
        max_body_bytes=MAX_BODY_BYTES,
        evaluate_timeout=_settings.timeout,
    )


async def _render_search(url: str, ctx: Context | None) -> dict[str, Any]:
    """R-DNS-FIRST-VISIT-PRICES: render a search page, and once more when its tiles carry no price at all.

    First-run probe, 2026-11-17: a new scraping profile's first DNS search rendered tiles without a single price,
    and doctor reported parser drift; the next navigation priced them. One more navigation, only in that case.
    """
    payload = await _cdp_render(url, _SEARCH_EXTRACT_JS, wait_ms=8000, ctx=ctx)
    raw_items = payload.get("items")
    items = raw_items if isinstance(raw_items, list) else []
    priced = any(isinstance(item, dict) and str(item.get("price_text") or "").strip() for item in items)
    if items and not priced and not _is_qrator_wall(payload):
        payload = await _cdp_render(url, _SEARCH_EXTRACT_JS, wait_ms=8000, ctx=ctx)
    return payload


def _is_qrator_wall(data: dict[str, Any]) -> bool:
    """Require positive wall evidence; a missing title can be parser drift."""
    return detect_challenge_page_payload(data, default_type="qrator") is not None


def _reject_challenge_wall(payload: dict[str, Any], url: str) -> None:
    """Reject Qrator or any other positive anti-bot challenge before catalog mapping."""
    if match := detect_challenge_page_payload(payload, default_type="qrator"):
        _cache.invalidate(url)
        raise_tool_error(
            ChallengeRequiredError(
                f"DNS requires user action ({match.reason}). Open dns-shop.ru in the scraping-profile Chrome, "
                "pass the check, then retry.",
                provider="dns",
                challenge_type=match.challenge_type,
            )
        )


@mcp.tool(
    name="dns_search",
    annotations=ToolAnnotations(
        title="DNS-Shop Search", read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=True
    ),
)
async def dns_search(
    query: Annotated[str, Field(min_length=1, max_length=200, description="Search text, e.g. 'ноутбук lenovo'")],
    ctx: Context | None = None,
) -> DnsSearchResponse:
    """Search DNS-Shop, rendered in the operator's Chrome.

    price_rub is None when the tile states no price — never 0.

    Full field list and error codes: `guide://dns/dns_search`.
    """
    log_event("dns_search.start", query=query[:60])
    try:
        url = f"{SEARCH_URL}?q={urllib.parse.quote(query.strip())}"

        def _build_search(payload: dict[str, Any], tier: str) -> DnsSearchResponse:
            _reject_challenge_wall(payload, url)
            items_raw = payload.get("items") if isinstance(payload.get("items"), list) else []
            if not items_raw:
                raise_tool_error(
                    ParserDriftError(
                        "rendered search page yielded zero product tiles — either the query matched nothing or the DOM shape moved; verify manually"
                    )
                )
            items = [_search_item_from_tile(it) for it in items_raw if isinstance(it, dict)]
            warnings: list[str] = R.validate_items(
                [it.model_dump() for it in items], require_title=True, absent_price="no_prices_on_page"
            )
            drift = R.shape_drift_warning(payload, ((key,) for key in SEARCH_REQUIRED_KEYS), source="dns_search")
            if drift:
                warnings.append(drift)
            result = DnsSearchResponse(query=query, tier_used=tier, count=len(items), items=items)
            attached = R.attach_meta(result.model_dump(by_alias=True, exclude={"meta"}), warnings, source="dns_search")
            result.meta = MetaOut(**attached["_meta"])
            return result

        cached = _cache.get(url)
        if cached is not None:
            return _build_search(cached, "cache")
        async with _cache.single_flight(url):
            cached = _cache.get(url)
            if cached is not None:
                return _build_search(cached, "cache")
            try:
                payload = await _render_search(url, ctx)
            except NavBlocked as exc:
                if err := classify_nav_blocked(exc, provider="dns", allow_rate_limit=False):
                    raise_tool_error(err)
                raise_tool_error(
                    TransportDownError(
                        f"DNS navigation blocked (HTTP {exc.status}). "
                        "If the Qrator check does not clear on its own within about 10 s, "
                        "open dns-shop.ru in the scraping-profile Chrome, pass the check, then retry.",
                        provider="dns",
                        status_code=exc.status,
                    )
                )
            result = _build_search(payload, "cdp")
            if result.meta.healthy:
                _cache.set(url, payload)
            return result
    except ToolError:
        raise
    except Exception as exc:
        log_event("dns_search.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"dns_search failed: {exc}"))


@mcp.tool(
    name="dns_card",
    annotations=ToolAnnotations(
        title="DNS-Shop Product Card",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def dns_card(
    product_url: Annotated[
        str,
        Field(
            min_length=1,
            max_length=400,
            description="dns-shop.ru product URL containing /product/<id>/, e.g. /product/b7a1667f9b19ed20/",
        ),
    ],
    ctx: Context | None = None,
) -> DnsCardResponse:
    """Fetch one DNS-Shop product card.

    price_rub and old_price_rub are None when the card states none — never 0.

    Full field list and error codes: `guide://dns/dns_card`.
    """
    log_event("dns_card.start", input=product_url[:80])
    try:
        product_id = _extract_product_id(product_url)
        if product_id is None:
            raise_tool_error(
                BadRequestError(
                    f"could not extract a product id from {product_url!r}; pass a dns-shop.ru URL with /product/<id>/ "
                    f"(the id is a 16-hex string, e.g. /product/b7a1667f9b19ed20/)"
                )
            )
        # Rebuild from SITE_BASE rather than navigating what the caller passed:
        # this page opens in the operator's own logged-in Chrome, so the target
        # host must come from us, never from the argument.
        url = f"{SITE_BASE}/product/{product_id}/"

        def _build_card(payload: dict[str, Any], tier: str) -> DnsCardResponse:
            _reject_challenge_wall(payload, url)
            title = R.flatten_text(payload.get("title"))
            price = R.price_from_texts(payload.get("price_text"), payload.get("price_rub"))
            old_price = R.price_from_texts(payload.get("old_price_text"), payload.get("old_price_rub"))
            if price is not None and old_price is not None and old_price <= price:
                old_price = None
            doc_title = str(payload.get("page_title") or "")
            if price is None and any("страница не найдена" in s.lower() for s in (title or "", doc_title)):
                raise_tool_error(NotFoundError(f"DNS product {product_id} not found", provider="dns"))
            if title is None and price is None:
                raise_tool_error(
                    ParserDriftError(
                        "rendered card has neither title nor price — the card shape moved; verify manually"
                    )
                )
            result = DnsCardResponse(
                product_id=product_id,
                title=title,
                price_rub=price,
                old_price_rub=old_price,
                is_available=payload.get("is_available"),
                url=url,
                tier_used=tier,
            )
            card = result.model_dump(by_alias=True, exclude={"meta"})
            warnings = R.validate_offer({**card, "in_stock": result.is_available})
            if price is None and result.is_available is None:
                warnings.append("offer_unverified: the main DNS offer has neither a current price nor a stock signal")
            attached = R.attach_meta(card, warnings, source="dns_card")
            result.meta = MetaOut(**attached["_meta"])
            return result

        cached = _cache.get(url)
        if cached is not None:
            return _build_card(cached, "cache")
        async with _cache.single_flight(url):
            cached = _cache.get(url)
            if cached is not None:
                return _build_card(cached, "cache")
            try:
                payload = await _cdp_render(url, _CARD_EXTRACT_JS, wait_ms=8000, ctx=ctx)
            except NavBlocked as exc:
                if err := classify_nav_blocked(exc, provider="dns", allow_rate_limit=False):
                    raise_tool_error(err)
                raise_tool_error(
                    TransportDownError(
                        f"DNS navigation blocked (HTTP {exc.status}).",
                        provider="dns",
                        status_code=exc.status,
                    )
                )
            result = _build_card(payload, "cdp")
            if result.meta.healthy:
                _cache.set(url, payload)
            return result
    except ToolError:
        raise
    except Exception as exc:
        log_event("dns_card.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"dns_card failed: {exc}"))


# CLI-only drift canary: ``marketplace-mcp doctor`` imports and calls dns_selfcheck()
# directly. It is deliberately NOT registered as an MCP tool — selfchecks are
# operator diagnostics, and their input/output schemas would be billed in every
# client request.
async def dns_selfcheck(ctx: Context | None = None) -> DnsSelfcheckResponse:
    """Structural drift canary for DNS-Shop (tri-state). Renders one live search
    page in the operator's Chrome and checks tiles extract.

    A Qrator wall is ``inconclusive`` (blocked), and CDP-down is inconclusive
    (transport), NEVER drift. Only an unblocked page with zero tiles or missing
    required shape paths is ``drift``.

    ## Return Format

    DnsSelfcheckResponse: {status, healthy, connector, checks, ...}.

    ## Error Format

    Raises ToolError (TransportDownError) ONLY on an unexpected internal bug
    that prevents the canary from producing any verdict. Transport/block
    failures of individual sub-checks map to inconclusive entries, not errors.
    """
    log_event("dns_selfcheck.start")
    try:
        result = await _dns_selfcheck_impl(ctx)
        log_event("dns_selfcheck.done", status=result.status)
        return result
    except ToolError:
        raise
    except Exception as exc:
        log_event("dns_selfcheck.error", error=_redact(str(exc)), exc_type=type(exc).__name__)
        raise_tool_error_from(exc, _redact(f"dns_selfcheck failed: {exc}"))


async def _dns_selfcheck_impl(ctx: Context | None) -> DnsSelfcheckResponse:
    checks: dict[str, dict] = {}
    baseline = "cdp-search-shape-v1"
    url = f"{SEARCH_URL}?q={urllib.parse.quote('ноутбук')}"
    try:
        async with asyncio.timeout(90):
            payload = await _render_search(url, ctx)
    except TimeoutError:
        checks["search"] = R.selfcheck_entry(
            "inconclusive", baseline=baseline, reason="timeout", notes=["render exceeded 90s"]
        )
    except Exception as exc:
        checks["search"] = R.selfcheck_error_entry(exc, baseline=baseline)
    else:
        items_raw = payload.get("items") if isinstance(payload.get("items"), list) else []
        if _is_qrator_wall(payload):
            checks["search"] = R.selfcheck_entry(
                "inconclusive",
                baseline=baseline,
                reason="blocked",
                notes=[
                    "Qrator challenge — open dns-shop.ru in the scraping-profile Chrome, pass the check, then retry"
                ],
            )
        elif items_raw:
            # Tiles extract — now ask the second question: did the SHAPE move?
            # The registry was measured on a captured page; a live payload that
            # loses a parser-critical path is structural drift even while tiles
            # still come back. Types may vary with the data (str/null), so the
            # required check is on key presence, not on the full signature.
            live_signature = R.shape_signature(payload)
            drift = R.diff_keys(SEARCH_SHAPE_REFERENCE, live_signature)
            missing_required = [
                key for key in SEARCH_REQUIRED_KEYS if not any(entry.startswith(f"{key}:") for entry in live_signature)
            ]
            if missing_required:
                checks["search"] = R.selfcheck_entry(
                    "drift",
                    baseline=baseline,
                    reason="shape_drift",
                    notes=[
                        f"{len(items_raw)} tiles extracted",
                        f"required paths missing: {', '.join(missing_required)}",
                    ],
                    shape_missing=drift["missing"],
                    shape_added=drift["added"],
                )
            else:
                # R-SELFCHECK-GATES-PRICE: the search tool's own price (the tile
                # parser's price_rub), not a second reader, and a listing whose
                # tiles carry no readable price is drift, never a healthy canary.
                items = [_search_item_from_tile(it) for it in items_raw if isinstance(it, dict)]
                priced = [it for it in items if it.price_rub is not None]
                if reason := R.price_gate(len(items), len(priced)):
                    checks["search"] = R.selfcheck_entry(
                        "drift",
                        baseline=baseline,
                        reason=reason,
                        priced=0,
                        notes=["no tile carries a price the search tool can read"],
                    )
                else:
                    notes = [f"{len(items_raw)} tiles extracted", "shape matches the captured reference"]
                    if drift["added"]:
                        notes.append(f"{len(drift['added'])} new paths vs baseline (informational)")
                    checks["search"] = R.selfcheck_entry(
                        "healthy", baseline=baseline, notes=notes, shape_added=drift["added"], priced=len(priced)
                    )
        else:
            checks["search"] = R.selfcheck_entry(
                "drift", baseline=baseline, reason="parse_smoke_failed", notes=["zero tiles"]
            )

    result_dict = R.selfcheck_result(
        "dns",
        checks,
        required=("search",),
        server_version=SERVER_VERSION,
        server_started_at=SERVER_STARTED_AT,
        process_id=None,
    )
    return DnsSelfcheckResponse(**result_dict)


# Advertised output schemas are the dominant constant cost of an MCP mount:
# replace the full Pydantic tree with top-level field names (~64 % fewer
# wire tokens on the unified server).
apply_compact_output_schemas(mcp)

# The reference half of every tool description is served as an MCP resource
# (guide://<source>/<tool>) and the error taxonomy as marketplace://errors, so
# the agent pays for them when it reads them instead of on every request.
register_reference_resources(mcp)
