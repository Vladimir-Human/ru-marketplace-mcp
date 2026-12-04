"""Every selfcheck must gate its verdict on the prices its own search tool reads.

START_MODULE_CONTRACT
PURPOSE: Prove R-SELFCHECK-GATES-PRICE for every registry source that ships a selfcheck.
SCOPE: One captured listing per source; only the transport that selfcheck calls is faked.
DEPENDS: pytest; stdlib importlib,json,pathlib,re; mcp_core.sources,mcp_core.domtest.
LINKS: M-SOURCES; M-MARKETPLACE; R-SELFCHECK-GATES-PRICE.
END_MODULE_CONTRACT
START_MODULE_MAP
Adapter: One source's selfcheck, its captured listing and how to feed it.
EXEMPTIONS: Sources with a selfcheck and no listing fixture to strip.
strip_*: Make every price in one captured listing unreadable, keys and types intact.
priced_*: Count the priced items through the tool's own price extraction.
install_*: Fake only the transport that source's selfcheck calls.
ADAPTERS: The per-source adapters, in registry order.
test_a_priceless_listing_never_reads_healthy: The price-stripped fixture is drift(no_prices).
test_the_captured_listing_reads_healthy: The untouched fixture is the healthy baseline.
test_every_selfcheck_source_is_covered: Every registry source with a selfcheck is covered or exempt.
END_MODULE_MAP
"""

from __future__ import annotations

import importlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from mcp_core.domtest import JsdomUnavailable, run_extractor
from mcp_core.sources import BY_NAME, SOURCES

# START_BLOCK_ADAPTERS
ROOT = Path(__file__).resolve().parents[4]

# The value that replaces a price: no price parser reads it, and the key stays
# where it was, so a stripped listing is a priceless page, not a changed shape.
UNREADABLE = "no-price"


@dataclass(frozen=True)
class Adapter:
    """One source's selfcheck, its captured listing, and how to feed it.

    ``load`` returns the listing as the selfcheck's transport hands it over,
    ``strip`` returns the same listing with every price unreadable, ``priced``
    counts the priced items through the tool's OWN price extraction (the rule
    the requirement names), and ``install`` fakes the transport the selfcheck
    calls — nothing else.
    """

    source: str
    check: str
    fixture: str
    load: Callable[[Any], Any]
    strip: Callable[[Any], Any]
    install: Callable[[Any, pytest.MonkeyPatch, Any], None]
    priced: Callable[[Any, Any], int]
    baseline: str = "healthy"


def fixture_path(source: str, name: str) -> Path:
    return ROOT / "packages" / BY_NAME[source].package / "tests" / "fixtures" / name


def _json_fixture(source: str, name: str) -> Any:
    return json.loads(fixture_path(source, name).read_text(encoding="utf-8"))


def _dom_listing(module: Any, source: str, name: str, page_url: str) -> Any:
    """The captured page as the connector's own extractor reads it (jsdom).

    The DOM connectors' selfchecks consume the extractor's output, not the
    markup, so the capture is put through the shipped extractor — the same
    harness the connector's own shape tests use. Without jsdom the check
    cannot run and the case skips (the repo's convention for DOM checks).
    """
    try:
        return run_extractor(module._SEARCH_EXTRACT_JS, fixture_path(source, name), page_url=page_url)
    except JsdomUnavailable as exc:
        pytest.skip(str(exc))


async def _no_wait() -> None:
    return None


# ----------------------------------------------------------------- strips ----


def _blank_text(value: Any) -> Any:
    """Unreadable for a price parser, same JSON type as the value it replaces."""
    if isinstance(value, str):
        return UNREADABLE
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return 0
    return value


def _strip_tiles(payload: Any) -> Any:
    """Blank the price of every extracted tile; the keys stay where they were."""
    for tile in payload.get("items") or []:
        if not isinstance(tile, dict):
            continue
        for key in ("price_text", "old_price_text", "price_meta", "club_price_text"):
            if isinstance(tile.get(key), str):
                tile[key] = UNREADABLE
        if isinstance(tile.get("price_cny"), (int, float)) and not isinstance(tile.get("price_cny"), bool):
            tile["price_cny"] = 0
        texts = tile.get("price_texts")
        if isinstance(texts, dict):
            for bucket in ("attached", "other"):
                if isinstance(texts.get(bucket), list):
                    texts[bucket] = [_blank_text(value) for value in texts[bucket]]
    return payload


def _strip_ozon(payload: Any) -> Any:
    """Blank the price text of every Ozon tile (the tile parser reads it)."""
    for name, body in list((payload.get("widgetStates") or {}).items()):
        data = json.loads(body) if isinstance(body, str) else body
        for tile in data.get("items") or []:
            for atom in (tile.get("mainState") or []) if isinstance(tile, dict) else []:
                if not isinstance(atom, dict) or atom.get("type") != "priceV2":
                    continue
                for entry in (atom.get("priceV2") or {}).get("price") or []:
                    if isinstance(entry, dict) and isinstance(entry.get("text"), str):
                        entry["text"] = UNREADABLE
        payload["widgetStates"][name] = json.dumps(data) if isinstance(body, str) else data
    return payload


def _strip_avito(payload: Any) -> Any:
    for item in (payload.get("catalog") or {}).get("items") or []:
        detailed = item.get("priceDetailed")
        if not isinstance(detailed, dict):
            continue
        if isinstance(detailed.get("value"), (int, float)):
            detailed["value"] = 0
        for key in ("string", "fullString"):
            if isinstance(detailed.get(key), str):
                detailed[key] = UNREADABLE
    return payload


def _strip_megamarket(payload: Any) -> Any:
    for item in payload.get("items") or []:
        offer = item.get("favoriteOffer")
        if isinstance(offer, dict):
            for key in ("finalPrice", "price", "currentPrice"):
                if isinstance(offer.get(key), (int, float)):
                    offer[key] = 0
        for key in ("price", "currentPrice", "finalPrice"):
            if isinstance(item.get(key), (int, float)):
                item[key] = 0
    return payload


def _strip_detmir(payload: Any) -> Any:
    for item in payload.get("items") or []:
        price = item.get("price")
        if isinstance(price, dict):
            for key in ("price", "value", "amount"):
                if isinstance(price.get(key), (int, float)):
                    price[key] = 0
        elif isinstance(price, (int, float)):
            item["price"] = 0
        prices = item.get("prices")
        if isinstance(prices, dict):
            for key in ("sale", "current"):
                if isinstance(prices.get(key), (int, float)):
                    prices[key] = 0
        if isinstance(item.get("final_price"), (int, float)):
            item["final_price"] = 0
    return payload


def _strip_cian(payload: Any) -> Any:
    for offer in (payload.get("data") or {}).get("offersSerialized") or []:
        terms = offer.get("bargainTerms")
        if isinstance(terms, dict):
            for key in ("priceRur", "price"):
                if isinstance(terms.get(key), (int, float)):
                    terms[key] = 0
        for key in ("priceTotalRur", "priceTotal"):
            if isinstance(offer.get(key), (int, float)):
                offer[key] = 0
    return payload


# The Yandex SERP state keeps its money inside JSON blobs; the everyday price
# rides on the cart button / the discounted additional price, the subscriber
# price on the display node, and the struck-through base price on the offer.
_YANDEX_MONEY_KEYS = frozenset(
    {"valueFmt", "priceValue", "intPart", "price", "currentPrice", "oldPrice", "initialPrice"}
)


def _strip_yandex(html: str) -> str:
    """Blank every money leaf of the SSR state, keys and types intact."""

    def blank(node: Any, parent: str = "") -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if isinstance(value, (dict, list)):
                    blank(value, key)
                elif key in _YANDEX_MONEY_KEYS or (key == "value" and parent == "price"):
                    node[key] = _blank_text(value)
        elif isinstance(node, list):
            for item in node:
                blank(item, parent)

    def rewrite(match: re.Match[str]) -> str:
        body = match.group(1)
        try:
            state = json.loads(body)
        except json.JSONDecodeError:
            return match.group(0)
        blank(state)
        return f'<noframes data-apiary="patch">{json.dumps(state, ensure_ascii=False)}</noframes>'

    return re.sub(r'<noframes data-apiary="patch">(.*?)</noframes>', rewrite, html, flags=re.S)


def _strip_wb(payload: Any) -> Any:
    for product in payload.get("products") or []:
        for size in product.get("sizes") or []:
            price = size.get("price")
            if isinstance(price, dict):
                size["price"] = dict.fromkeys(price, 0)
    return payload


def _strip_regard(payload: Any) -> Any:
    for row in payload.get("data") or []:
        if isinstance(row, dict):
            for key in ("price", "discounted_price", "min_price", "min_price_our"):
                if key in row:
                    row[key] = 0
    return payload


def _strip_compday(html: str) -> str:
    return re.sub(r'(<b class="actual price"[^>]*>)[^<]*(</b>)', r"\1no-price\2", html)


def _strip_bit28(html: str) -> str:
    return re.sub(
        r'(<div class="prices__price js-product-price">)[^<]*(?:<span[^>]*>[^<]*</span>)?(</div>)',
        r"\1no-price\2",
        html,
    )


def _strip_mvideo(payload: Any) -> Any:
    for entry in (payload.get("body") or {}).get("materialPrices") or []:
        price = entry.get("price") if isinstance(entry, dict) else None
        if isinstance(price, dict):
            for key in ("salePrice", "basePrice"):
                if key in price:
                    price[key] = 0
    return payload


def _strip_eldorado(raw_text: str) -> str:
    arr = json.loads(raw_text)
    zero_idx = len(arr)
    arr.append(0)
    label_idx = len(arr)
    arr.append(UNREADABLE)
    num_keys = {f"_{i}" for i, v in enumerate(arr) if v in ("customerPrice", "price", "basePrice", "discountPercent")}
    str_keys = {f"_{i}" for i, v in enumerate(arr) if v in ("priceLabel", "priceOldLabel")}
    for node in arr:
        if isinstance(node, dict):
            for key in list(node):
                if key in num_keys:
                    node[key] = zero_idx
                elif key in str_keys:
                    node[key] = label_idx
    return json.dumps(arr, ensure_ascii=False)


def _strip_priceru(payload: Any) -> Any:
    for item in payload.get("items") or []:
        if not isinstance(item, dict):
            continue
        for key in ("price", "price_min", "price_max"):
            if isinstance(item.get(key), (int, float)):
                item[key] = 0
        info = item.get("price_info")
        if isinstance(info, dict):
            for key in ("min", "max", "avg", "last_price"):
                if isinstance(info.get(key), (int, float)):
                    info[key] = 0
    return payload


def _strip_youla(payload: Any) -> Any:
    for entry in ((payload.get("data") or {}).get("feed") or {}).get("items") or []:
        prod = entry.get("product") if isinstance(entry, dict) else None
        if isinstance(prod, dict) and isinstance(prod.get("price"), dict):
            prod["price"] = {
                "origPrice": {"price": 0},
                "realPrice": {"price": 0},
                "realPriceText": "Бесплатно",
                "discount": 0,
            }
    return payload


def _strip_kns(html: str) -> str:
    return re.sub(r'(<span class="fs-24 fw-bold goods-price1">)[^<]+(</span>)', r"\1no-price\2", html)


def _strip_nix(payload: Any) -> Any:
    goods = payload.get("goods")
    if isinstance(goods, dict) and isinstance(goods.get("html"), str):
        goods["html"] = re.sub(r">(\d[\d&nbsp; ]{3,})<", ">no-price<", goods["html"])
    return payload


# ----------------------------------------------------------------- priced ----


def _priced_tiles(module: Any, payload: Any, field: str = "price_rub") -> int:
    return sum(
        1 for tile in payload.get("items") or [] if getattr(module._search_item_from_tile(tile), field) is not None
    )


def _priced_aliexpress(module: Any, payload: Any) -> int:
    return sum(1 for tile in payload.get("items") or [] if module._tile_prices(tile)[0] is not None)


def _priced_ozon(module: Any, payload: Any) -> int:
    return sum(1 for item in module._search_items_from_payload(payload) if item.get("price") is not None)


def _priced_avito(module: Any, payload: Any) -> int:
    items, _total = module._parse_search_items(payload)
    return sum(1 for item in items if item.get("price_rub") is not None)


def _priced_megamarket(module: Any, payload: Any) -> int:
    items, _total, _found = module._parse_items(payload)
    return sum(1 for item in items if item.get("price_rub") is not None)


def _priced_detmir(module: Any, payload: Any) -> int:
    return sum(1 for raw in payload.get("items") or [] if module._parse_product(raw).price_rub is not None)


def _priced_cian(module: Any, payload: Any) -> int:
    rows, _total = module._parse_offers(payload)
    return sum(1 for row in rows if row.get("price_rub") is not None)


def _priced_yandex(module: Any, html: str) -> int:
    parsed = module.ssr.parse_search(html)
    return sum(1 for item in parsed.get("items") or [] if item.get("price_rub") is not None)


def _priced_wb(module: Any, payload: Any) -> int:
    return sum(1 for product in payload.get("products") or [] if module._extract_price_rub(product)[0] is not None)


def _priced_regard(module: Any, payload: Any) -> int:
    parsed = module.parser.parse_search_payload(payload)
    return sum(1 for item in parsed["items"] if item.get("price_rub") is not None)


def _priced_compday(module: Any, html: str) -> int:
    parsed = module.parser.parse_search(html)
    return sum(1 for item in parsed["items"] if item.get("price_cash_rub") is not None)


def _priced_bit28(module: Any, html: str) -> int:
    parsed = module.parser.parse_search(html)
    return sum(1 for item in parsed["items"] if item.get("price_rub") is not None)


def _priced_mvideo(module: Any, payload: Any) -> int:
    ids = module.parser.parse_search_ids(_json_fixture("mvideo", "search_ids.json"))[1]
    details = _json_fixture("mvideo", "details_list.json")
    pmap = module.parser.parse_prices_map(payload)
    items, _ = module.parser.parse_search_items(
        ids, details, pmap, site_base=module.SITE_BASE, hosts=module.ALLOWED_HOSTS
    )
    return sum(1 for item in items if item.price_rub is not None)


def _priced_eldorado(module: Any, raw_text: str) -> int:
    parsed = module.parser.parse_search_payload(raw_text, site_base=module.SITE_BASE, hosts=module.ALLOWED_HOSTS)
    return sum(1 for item in parsed["items"] if item.price_rub is not None)


def _priced_priceru(module: Any, payload: Any) -> int:
    items, _total, _warnings = module.parser.parse_search_payload(payload)
    return sum(1 for item in items if item.price_rub is not None or item.min_price_rub is not None)


def _priced_youla(module: Any, payload: Any) -> int:
    items, *_ = module.parser.parse_search_payload(payload)
    return sum(1 for item in items if item.price_rub is not None)


def _priced_kns(module: Any, html: str) -> int:
    parsed = module.parser.parse_search(html)
    return sum(1 for item in parsed["items"] if item.get("price_rub") is not None)


def _priced_nix(module: Any, payload: Any) -> int:
    parsed = module.parser.parse_search_payload(payload)
    return sum(1 for item in parsed["items"] if item.get("price_rub") is not None)


# ---------------------------------------------------------------- installs ----


async def _offline_page(*args: Any, **kwargs: Any) -> Any:
    raise ConnectionError("offline test: no browser page")


def _install_wb(module: Any, monkeypatch: pytest.MonkeyPatch, payload: Any) -> None:
    async def responder(client: Any, url: str) -> tuple[int, str | None, str | None]:
        if "/v9/search" in url:
            return 200, json.dumps(payload), None
        return 200, "{}", None

    monkeypatch.setattr(module, "_safe_get_text", responder)
    monkeypatch.setattr(module, "_polite_wait", _no_wait)


def _install_ozon(module: Any, monkeypatch: pytest.MonkeyPatch, payload: Any) -> None:
    async def fake_fetch(path: str, ctx: Any = None) -> tuple[int, str, str]:
        return 200, json.dumps(payload), "fake"

    monkeypatch.setattr(module, "_fetch_composer", fake_fetch)


def _install_yandex(module: Any, monkeypatch: pytest.MonkeyPatch, html: str) -> None:
    async def fake_fetch(url: str, label: str, ctx: Any = None) -> str:
        return html

    monkeypatch.setattr(module, "_fetch_html", fake_fetch)


def _install_detmir(module: Any, monkeypatch: pytest.MonkeyPatch, payload: Any) -> None:
    async def fake_fetch(url: str, label: str, ctx: Any = None) -> Any:
        return payload

    monkeypatch.setattr(module, "_fetch_json", fake_fetch)


def _install_avito(module: Any, monkeypatch: pytest.MonkeyPatch, payload: Any) -> None:
    async def fake_fetch(url: str, ctx: Any = None) -> tuple[int, str, str]:
        return 200, json.dumps(payload), "fake"

    monkeypatch.setattr(module, "_fetch", fake_fetch)
    # The chained card probe opens the item page in the browser; offline it answers
    # as unreachable, which leaves the listing check this test reads untouched.
    monkeypatch.setattr(module, "_fetch_item_page", _offline_page)


def _install_taobao(module: Any, monkeypatch: pytest.MonkeyPatch, payload: Any) -> None:
    async def fake_render(url: str, extract_js: str, wait_ms: int, ctx: Any = None) -> Any:
        return payload

    monkeypatch.setattr(module, "_cdp_render", fake_render)


def _install_megamarket(module: Any, monkeypatch: pytest.MonkeyPatch, payload: Any) -> None:
    async def fake_post(api_path: str, body: Any, ctx: Any, what: str) -> Any:
        return payload

    monkeypatch.setattr(module, "_post", fake_post)
    monkeypatch.setattr(module, "_min_gap", 0.0)

    async def same_url(catalog_url: str, ctx: Any = None) -> str:
        return catalog_url

    # A cold category cache resolves the catalog URL in the browser; offline the
    # URL is taken as final, so the search goes straight to the faked _post.
    monkeypatch.setattr(module, "_final_catalog_url", same_url)


def _install_lamoda(module: Any, monkeypatch: pytest.MonkeyPatch, payload: Any) -> None:
    async def fake_render(query: str, ctx: Any = None) -> Any:
        return payload

    async def fake_graphql(sku: str, ctx: Any = None) -> Any:
        return {"sku": sku, "name": "Кроссовки", "price_amount": 100.0, "is_available": True, "sizes": []}

    monkeypatch.setattr(module, "_cdp_render_search", fake_render)
    monkeypatch.setattr(module, "_graphql_card", fake_graphql)


def _install_dns(module: Any, monkeypatch: pytest.MonkeyPatch, payload: Any) -> None:
    async def fake_render(url: str, extract_js: str, wait_ms: int, ctx: Any = None) -> Any:
        return payload

    monkeypatch.setattr(module, "_cdp_render", fake_render)


def _install_citilink(module: Any, monkeypatch: pytest.MonkeyPatch, payload: Any) -> None:
    async def fake_render(url: str, extract_js: str, wait_ms: int, ctx: Any = None) -> Any:
        return payload

    monkeypatch.setattr(module, "_cdp_render", fake_render)


def _install_aliexpress(module: Any, monkeypatch: pytest.MonkeyPatch, payload: Any) -> None:
    async def fake_search(url: str, ctx: Any = None) -> Any:
        return payload

    async def fake_card(url: str, ctx: Any = None) -> Any:
        return {"punish": False, "title": "card", "price_texts": {"attached": [], "other": []}}

    monkeypatch.setattr(module, "_cdp_render_search", fake_search)
    monkeypatch.setattr(module, "_cdp_card", fake_card)


def _install_cian(module: Any, monkeypatch: pytest.MonkeyPatch, payload: Any) -> None:
    async def fake_search(json_query: Any, ctx: Any = None) -> tuple[int, str, str]:
        return 200, json.dumps(payload), "fake"

    async def fake_card(offer_id: int, ctx: Any = None) -> tuple[int, str, str]:
        return 200, json.dumps({"kind": "ok", "offerData": {}}), "fake"

    monkeypatch.setattr(module, "_fetch_search", fake_search)
    monkeypatch.setattr(module, "_fetch_card", fake_card)


def _install_regard(module: Any, monkeypatch: pytest.MonkeyPatch, payload: Any) -> None:
    card_text = fixture_path("regard", "card_ryzen_live.json").read_text(encoding="utf-8")

    async def fake_post(*args: Any, **kwargs: Any) -> tuple[int, str, float | None]:
        return 200, json.dumps(payload), None

    async def fake_get(*args: Any, **kwargs: Any) -> tuple[int, str]:
        return 200, card_text

    monkeypatch.setattr(module, "_post_text_with_retries", fake_post)
    monkeypatch.setattr(module, "get_text_with_retries", fake_get)
    monkeypatch.setattr(module._limiter, "min_gap_s", 0.0)


def _install_compday(module: Any, monkeypatch: pytest.MonkeyPatch, html: str) -> None:
    card_html = fixture_path("compday", "card_482304.html").read_text(encoding="utf-8")

    async def fake_fetch(url: str, label: str, ctx: Any = None) -> str:
        return html if "/search" in url else card_html

    monkeypatch.setattr(module, "_fetch_html", fake_fetch)


def _install_bit28(module: Any, monkeypatch: pytest.MonkeyPatch, html: str) -> None:
    card_html = fixture_path("bit28", "card_9700x.html").read_text(encoding="utf-8")

    async def fake_fetch(url: str, label: str, ctx: Any = None) -> str:
        return html if "/search" in url else card_html

    monkeypatch.setattr(module, "_fetch_html", fake_fetch)


def _install_mvideo(module: Any, monkeypatch: pytest.MonkeyPatch, prices_payload: Any) -> None:
    search_ids = _json_fixture("mvideo", "search_ids.json")
    details = _json_fixture("mvideo", "details_list.json")
    card = _json_fixture("mvideo", "card.json")

    async def fake_request(method: str, url: str, label: str, **kwargs: Any) -> Any:
        if "/bff/products/v2/search" in url:
            return search_ids
        if "/bff/product-details/list" in url:
            return details
        if "/bff/products/prices" in url:
            return prices_payload
        return card

    monkeypatch.setattr(module, "_request_json", fake_request)
    monkeypatch.setattr(module._limiter, "min_gap_s", 0.0)


def _install_eldorado(module: Any, monkeypatch: pytest.MonkeyPatch, search_raw: Any) -> None:
    card_raw = fixture_path("eldorado", "card_data.json").read_text(encoding="utf-8")
    search_text = search_raw if isinstance(search_raw, str) else json.dumps(search_raw, ensure_ascii=False)

    async def fake_fetch(url: str, label: str, **kwargs: Any) -> tuple[int, str]:
        return (200, search_text) if "/search.data" in url else (200, card_raw)

    monkeypatch.setattr(module, "_fetch_text", fake_fetch)
    monkeypatch.setattr(module._limiter, "min_gap_s", 0.0)


def _install_priceru(module: Any, monkeypatch: pytest.MonkeyPatch, search_payload: Any) -> None:
    model_text = fixture_path("priceru", "model_card_live.json").read_text(encoding="utf-8")
    offers_text = fixture_path("priceru", "model_offers_live.json").read_text(encoding="utf-8")

    async def fake_raw(method: str, url: str, **kwargs: Any) -> tuple[int, str]:
        if url.endswith("/v4/search"):
            return 200, json.dumps(search_payload)
        if "/offers" in url:
            return 200, offers_text
        return 200, model_text

    monkeypatch.setattr(module, "_request_raw", fake_raw)
    monkeypatch.setattr(module._limiter, "min_gap_s", 0.0)


def _install_youla(module: Any, monkeypatch: pytest.MonkeyPatch, search_payload: Any) -> None:
    card_text = fixture_path("youla", "card_dyson_live.json").read_text(encoding="utf-8")

    async def fake_raw(method: str, url: str, **kwargs: Any) -> tuple[int, str]:
        if url == module.GRAPHQL_URL:
            return 200, json.dumps(search_payload)
        return 200, card_text

    monkeypatch.setattr(module, "_request_raw", fake_raw)
    monkeypatch.setattr(module._limiter, "min_gap_s", 0.0)


def _install_kns(module: Any, monkeypatch: pytest.MonkeyPatch, html: str) -> None:
    card_html = fixture_path("kns", "card_i5_14600kf.html").read_text(encoding="utf-8")

    async def fake_loc(client: Any, url: str) -> tuple[int, str, str]:
        return 200, html, ""

    async def fake_get(*args: Any, **kwargs: Any) -> tuple[int, str]:
        return 200, card_html

    monkeypatch.setattr(module, "_get_with_location", fake_loc)
    monkeypatch.setattr(module, "get_text_with_retries", fake_get)
    monkeypatch.setattr(module._limiter, "min_gap_s", 0.0)


def _install_nix(module: Any, monkeypatch: pytest.MonkeyPatch, search_payload: Any) -> None:
    card_bytes = (
        fixture_path("nix", "card_i5_14600k.html").read_text(encoding="utf-8").encode("cp1251", errors="replace")
    )

    async def fake_ssid(client: Any, *, force_refresh: bool = False) -> str:
        return "fixture-ssid"

    async def fake_post(*args: Any, **kwargs: Any) -> tuple[int, str]:
        return 200, json.dumps(search_payload, ensure_ascii=False)

    async def fake_get_bytes(*args: Any, **kwargs: Any) -> tuple[int, bytes, str, str]:
        return 200, card_bytes, "windows-1251", ""

    monkeypatch.setattr(module, "_ensure_anon_cookie", fake_ssid)
    monkeypatch.setattr(module, "_post_fast_search", fake_post)
    monkeypatch.setattr(module, "_get_bytes_with_retries", fake_get_bytes)
    monkeypatch.setattr(module._limiter, "min_gap_s", 0.0)


def _strip_onlinetrade(payload: Any) -> Any:
    return _strip_tiles(payload)


def _strip_vkusvill(html: str) -> str:
    cleaned = re.sub(
        r'(<span\b[^>]*class="[^"]*Price[^"]*"[^>]*>)\s*\d[\d\s.,]*(?:&thinsp;|&nbsp;|\xa0)?',
        r"\1нет цены ",
        html,
    )
    cleaned = re.sub(r'data-log-price="[^"]*"', 'data-log-price=""', cleaned)
    cleaned = re.sub(r'data-price="[^"]*"', 'data-price=""', cleaned)
    cleaned = re.sub(
        r'(<span\b[^>]*class="[^"]*js-datalayer-catalog-list-price[^"]*"[^>]*>)[^<]*(</span>)',
        r"\1\2",
        cleaned,
    )
    return re.sub(r"\d[\d\s.,]*\s*(?:&thinsp;|&nbsp;|\xa0)?(?:руб|₽)", "нет цены", cleaned)


def _strip_globus(html: str) -> str:
    def blank(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in list(node.items()):
                if key in {"price", "cost", "old_price", "price_per_unit", "price_value"} and isinstance(
                    value, (int, float, str)
                ):
                    node[key] = 0
                elif key == "price_representation" and isinstance(value, dict):
                    node[key] = {}
                else:
                    blank(value)
        elif isinstance(node, list):
            for item in node:
                blank(item)

    def rewrite(match: re.Match[str]) -> str:
        data = json.loads(match.group(1))
        blank(data)
        return f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(data, ensure_ascii=False)}</script>'

    return re.sub(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', rewrite, html, flags=re.S)


def _strip_magnit(payload: Any) -> Any:
    for item in payload.get("items") or []:
        if isinstance(item, dict):
            item["price"] = 0
            if isinstance(item.get("promotion"), dict):
                item["promotion"]["oldPrice"] = None
            if isinstance(item.get("weighted"), dict):
                item["weighted"]["unitPrice"] = 0
    return payload


def _strip_lenta(payload: Any) -> Any:
    for item in payload.get("items") or []:
        if isinstance(item, dict) and isinstance(item.get("prices"), dict):
            for key in ("cost", "costRegular", "price", "priceRegular"):
                if key in item["prices"]:
                    item["prices"][key] = 0
    return payload


def _strip_auchan(payload: Any) -> Any:
    for group in payload.get("items") or []:
        rows = group.get("products") if isinstance(group, dict) and isinstance(group.get("products"), list) else [group]
        for row in rows:
            if not isinstance(row, dict):
                continue
            if isinstance(row.get("price"), dict):
                row["price"]["value"] = 0
            row["oldPrice"] = None
    return payload


def _strip_metro(payload: Any) -> Any:
    products = (((payload.get("data") or {}).get("search") or {}).get("products") or {}).get("products") or []
    for prod in products:
        if not isinstance(prod, dict):
            continue
        for stock in prod.get("stocks") or []:
            if isinstance(stock, dict):
                for key in ("prices", "prices_per_unit"):
                    if isinstance(stock.get(key), dict):
                        stock[key]["price"] = 0
                        stock[key]["old_price"] = None
    return payload


def _strip_pyaterochka(payload: Any) -> Any:
    for prod in payload.get("products") or []:
        if isinstance(prod, dict) and isinstance(prod.get("prices"), dict):
            for key in list(prod["prices"]):
                prod["prices"][key] = None
    return payload


def _strip_perekrestok(payload: Any) -> Any:
    for item in (payload.get("content") or {}).get("items") or []:
        if isinstance(item, dict) and isinstance(item.get("priceTag"), dict):
            for key in ("price", "grossPrice", "pricePerQuantum", "grossPricePerQuantum"):
                if key in item["priceTag"]:
                    item["priceTag"][key] = 0
    return payload


def _strip_av(payload: Any) -> Any:
    for item in payload.get("results") or []:
        if isinstance(item, dict):
            if isinstance(item.get("priceData"), dict):
                item["priceData"]["price"] = 0
                item["priceData"]["oldPrice"] = None
                item["priceData"]["pricePerWeight"] = None
            if isinstance(item.get("loyaltyPriceData"), dict):
                item["loyaltyPriceData"] = None
    return payload


def _strip_dixy(payload: Any) -> Any:
    groups = payload if isinstance(payload, list) else [payload]
    for group in groups:
        if not isinstance(group, dict):
            continue
        for card in group.get("cards") or []:
            if isinstance(card, dict):
                for key in ("priceSimple", "oldPriceSimple", "price", "priceAll"):
                    if key in card:
                        card[key] = ""
    return payload


def _strip_lavka(payload: Any) -> Any:
    for item in payload.get("cacheProducts") or []:
        if isinstance(item, dict):
            for key in (
                "currentPrice",
                "oldPrice",
                "currentPriceSigned",
                "oldPriceSigned",
                "currentPriceTemplate",
                "oldPriceTemplate",
            ):
                if key in item:
                    item[key] = None
            if isinstance(item.get("discountPricing"), dict):
                item["discountPricing"]["price"] = None
                item["discountPricing"]["priceTemplate"] = None
    return payload


def _strip_yandex_eda(payload: Any) -> Any:
    for block in payload.get("blocks") or []:
        places = block.get("payload") if isinstance(block, dict) else None
        if not isinstance(places, list):
            continue
        for place in places:
            if not isinstance(place, dict):
                continue
            for item in place.get("items") or []:
                if isinstance(item, dict):
                    for key in ("price", "decimal_price", "promo_price", "decimal_promo_price"):
                        if key in item:
                            item[key] = None
                    if isinstance(item.get("weight_data"), dict):
                        for key in ("price_per_kg", "promo_price_per_kg"):
                            if key in item["weight_data"]:
                                item["weight_data"][key] = None
    return payload


def _strip_uteka(html: str) -> str:
    return re.sub(r'"(min|max|avg|old)Price"\s*:\s*[^,}\]]+', r'"\1Price": null', html)


def _strip_zdravcity(html: str) -> str:
    return re.sub(r'"(price|priceOld)"\s*:\s*[^,}\]]+', r'"\1": null', html)


def _strip_eapteka(html: str) -> str:
    out = re.sub(r'\bdata-price="[^"]*"', 'data-price=""', html)
    out = re.sub(r'<meta\s+itemprop="price"\s+content="[^"]*"', '<meta itemprop="price" content=""', out)
    out = re.sub(r'"itemPrice"\s*:\s*[^,}]+', '"itemPrice": null', out)
    return out


def _strip_chitaigorod(payload: Any) -> Any:
    for section in ("data", "included"):
        rows = payload.get(section)
        if not isinstance(rows, list):
            continue
        for row in rows:
            attrs = row.get("attributes") if isinstance(row, dict) else None
            if isinstance(attrs, dict):
                for key in ("price", "oldPrice", "discount"):
                    if key in attrs:
                        attrs[key] = None
    return payload


def _strip_petrovich(payload: Any) -> Any:
    products = (payload.get("data") or {}).get("products") if isinstance(payload, dict) else None
    if isinstance(products, list):
        for prod in products:
            if isinstance(prod, dict):
                for key in ("price", "price_alt"):
                    if isinstance(prod.get(key), dict):
                        prod[key] = dict.fromkeys(prod[key])
    return payload


def _strip_goldapple(payload: Any) -> Any:
    data = payload.get("data") if isinstance(payload, dict) else None
    products = data.get("products") if isinstance(data, dict) else None
    if isinstance(products, list):
        for prod in products:
            if isinstance(prod, dict) and "price" in prod:
                prod["price"] = None
    return payload


def _strip_domlenta(payload: Any) -> Any:
    for row in payload.get("data") or []:
        if isinstance(row, dict):
            for key in ("price", "info_price", "cost"):
                if key in row:
                    row[key] = None
    return payload


def _strip_baucenter(html: str) -> str:
    return re.sub(r'"(price|basePrice)"\s*:\s*\d+(?:\.\d+)?', r'"\1": null', html)


def _strip_maxidom(html: str) -> str:
    out = re.sub(r'data-repid_price="[^"]*"', 'data-repid_price=""', html)
    out = re.sub(r'(itemprop="price"[^>]*>)[^<]+(<)', r"\1\2", out)
    out = re.sub(r'"product_price"\s*:\s*[^,}]+', '"product_price": null', out)
    out = re.sub(r'(<div\s+class="l-product__price-base[^"]*"[^>]*>)[\s\S]*?(</div>)', r"\1\2", out)
    out = re.sub(r'(<div\s+class="l-product__price-discount-old[^"]*"[^>]*>)[\s\S]*?(</div>)', r"\1\2", out)
    return out


def _strip_lemanapro(payload: Any) -> Any:
    for prod in payload.get("products") or []:
        if isinstance(prod, dict):
            for key in ("main_price", "previous_price", "additional_price", "previous_additional_price", "club_price"):
                if key in prod:
                    prod[key] = None
    return payload


def _strip_plati(payload: Any) -> Any:
    items = (payload.get("content") or {}).get("items") if isinstance(payload, dict) else None
    if isinstance(items, list):
        for item in items:
            if isinstance(item, dict):
                for key in ("price", "price_rur", "price_usd", "price_eur", "price_before_discount"):
                    if key in item:
                        item[key] = None
    return payload


def _strip_ggsel(payload: Any) -> Any:
    data = payload.get("data") if isinstance(payload, dict) else None
    items = data.get("items") if isinstance(data, dict) else None
    if isinstance(items, list):
        for item in items:
            if isinstance(item, dict):
                for key in list(item):
                    if key.startswith("price_"):
                        item[key] = None
    return payload


def _strip_wmcentre(html: str) -> str:
    return re.sub(r'(<div\s+class="label">цена:</div>)[^<]*(?:<span>[^<]*</span>)?', r"\1", html)


def _strip_funpay(html: str) -> str:
    out = re.sub(r'data-s="[^"]*"', 'data-s=""', html)
    out = re.sub(r'(<div\s+class="tc-price"[^>]*>\s*<div>)[^<]*(?:<span[^>]*>[^<]*</span>)?(</div>)', r"\1\2", out)
    return out


def _strip_playerok(payload: Any) -> Any:
    for item in payload.get("items") or []:
        if isinstance(item, dict):
            for key in ("price", "rawPrice"):
                if key in item:
                    item[key] = None
    return payload


def _priced_vkusvill(module: Any, html: str) -> int:
    return sum(1 for item in module.parser.parse_search(html)["items"] if item.get("price_rub") is not None)


def _priced_globus(module: Any, html: str) -> int:
    items, *_ = module.parser.parse_search_html(html)
    return sum(1 for item in items if item.price_rub is not None)


def _priced_magnit(module: Any, payload: Any) -> int:
    return sum(
        1
        for item in module.parser.parse_search(payload, store_code=module._settings.store_code)["items"]
        if item.get("price_rub") is not None or item.get("card_price_rub") is not None
    )


def _priced_lenta(module: Any, payload: Any) -> int:
    return sum(
        1
        for item in module.parser.parse_search(payload)["items"]
        if item.get("price_rub") is not None or item.get("card_price_rub") is not None
    )


def _priced_auchan(module: Any, payload: Any) -> int:
    return sum(
        1
        for item in module.parser.parse_search_payload(payload)["items"]
        if item.price_rub is not None or item.card_price_rub is not None or item.price_per_100g_rub is not None
    )


def _priced_metro(module: Any, payload: Any) -> int:
    return sum(1 for item in module.parser.parse_search_payload(payload)["items"] if item.price_rub is not None)


def _priced_pyaterochka(module: Any, payload: Any) -> int:
    return sum(
        1
        for item in module.parser.parse_search_products(payload)
        if item.price_rub is not None or item.card_price_rub is not None
    )


def _priced_perekrestok(module: Any, payload: Any) -> int:
    items, _ = module.parser.parse_search_feed(payload)
    return sum(1 for item in items if item.price_rub is not None or item.card_price_rub is not None)


def _priced_av(module: Any, payload: Any) -> int:
    res, _ = module.parser.parse_search_payload(payload, query="молоко", page=1, sort="popular", tier="cdp")
    return sum(1 for item in res.items if item.price_rub is not None or item.card_price_rub is not None)


def _priced_dixy(module: Any, payload: Any) -> int:
    res, _ = module.parser.parse_search_payload(payload, query="молоко", page=1, tier="cdp")
    return sum(1 for item in res.items if item.price_rub is not None or item.card_price_rub is not None)


def _priced_lavka(module: Any, payload: Any) -> int:
    items, *_ = module.parser.parse_search_response(payload)
    return sum(
        1
        for item in items
        if item.price_rub is not None or item.plus_price_rub is not None or item.first_order_price_rub is not None
    )


def _priced_yandex_eda(module: Any, payload: Any) -> int:
    items, *_ = module.parser.parse_fts_search_response(payload)
    return sum(1 for item in items if item.price_rub is not None or item.plus_price_rub is not None)


def _priced_uteka(module: Any, html: str) -> int:
    items, *_ = module.parser.parse_search_html(html)
    return sum(1 for item in items if item.min_price_rub is not None or item.price_rub is not None)


def _priced_zdravcity(module: Any, html: str) -> int:
    items, *_ = module.parser.parse_search_html(html)
    return sum(1 for item in items if item.price_rub is not None)


def _priced_eapteka(module: Any, html: str) -> int:
    items, *_ = module.parser.parse_search_html(html)
    return sum(1 for item in items if item.price_rub is not None)


def _priced_apteka(module: Any, payload: Any) -> int:
    items, *_ = module.extract.search_items_from_payload(payload)
    return sum(1 for item in items if item.price_rub is not None)


def _priced_chitaigorod(module: Any, payload: Any) -> int:
    items = module.parser.parse_search_payload(payload)["items"]
    return sum(1 for item in items if item.get("price_rub") is not None)


def _priced_petrovich(module: Any, payload: Any) -> int:
    items = module.parser.parse_search_payload(payload)["items"]
    return sum(1 for item in items if item.get("price_rub") is not None)


def _priced_goldapple(module: Any, payload: Any) -> int:
    items, *_ = module.parser.parse_search_payload(payload, query="vivienne")
    return sum(1 for item in items if item.price_rub is not None)


def _priced_domlenta(module: Any, payload: Any) -> int:
    items = module.parser.parse_search_payload(payload)["items"]
    return sum(1 for item in items if item.get("price_rub") is not None)


def _priced_baucenter(module: Any, html: str) -> int:
    items = module.parser.parse_search_html(html)["items"]
    return sum(1 for item in items if item.get("price_rub") is not None)


def _priced_maxidom(module: Any, html: str) -> int:
    items = module.parser.parse_search_html(html)["items"]
    return sum(1 for item in items if item.get("price_rub") is not None)


def _priced_lemanapro(module: Any, payload: Any) -> int:
    items = module.extract.parse_search_payload(payload)["items"]
    return sum(1 for item in items if item.get("price_rub") is not None)


def _priced_plati(module: Any, payload: Any) -> int:
    items = module.parser.parse_search_payload(payload)["items"]
    return sum(1 for item in items if item.get("price_rub") is not None or item.get("price_native") is not None)


def _priced_ggsel(module: Any, payload: Any) -> int:
    items = module.parser.parse_search_payload(payload, requested_currency="RUB")["items"]
    return sum(1 for item in items if item.get("price_rub") is not None or item.get("price_native") is not None)


def _priced_wmcentre(module: Any, html: str) -> int:
    items = module.parser.parse_search_html(html)["items"]
    return sum(1 for item in items if item.get("price_rub") is not None or item.get("price_native") is not None)


def _priced_funpay(module: Any, html: str) -> int:
    items, *_ = module.parser.parse_section_page(html, section_id=1008, section_type="lots")
    return sum(1 for item in items if item.price_rub is not None or item.price_native is not None)


def _priced_playerok(module: Any, payload: Any) -> int:
    items, *_ = module.parser.parse_search_payload(payload)
    return sum(1 for item in items if item.price_rub is not None or item.price_native is not None)


def _wrap_av_nuxt_html(search_block: dict[str, Any]) -> str:
    raw_list: list[Any] = [
        ["ShallowReactive", 1],
        {"data": 2},
        ["ShallowReactive", 3],
        {"catalog-/search": 4},
        search_block,
    ]
    return f'<!DOCTYPE html><html><body><script id="__NUXT_DATA__" type="application/json">{json.dumps(raw_list, ensure_ascii=False)}</script></body></html>'


def _install_vkusvill(module: Any, monkeypatch: pytest.MonkeyPatch, html: str) -> None:
    card_html = fixture_path("vkusvill", "card_milk.html").read_text(encoding="utf-8")

    async def fake_get(client: Any, url: str, *args: Any, **kwargs: Any) -> tuple[int, str]:
        return (200, html) if "/search/" in url else (200, card_html)

    monkeypatch.setattr(module, "get_text_with_retries", fake_get)
    monkeypatch.setattr(module._limiter, "min_gap_s", 0.0)


def _install_globus(module: Any, monkeypatch: pytest.MonkeyPatch, html: str) -> None:
    card_html = fixture_path("globus", "card_viola_live.html").read_text(encoding="utf-8")

    async def fake_raw(url: str, *, label: str = "globus") -> tuple[int, str]:
        return (200, html) if "/search" in url else (200, card_html)

    monkeypatch.setattr(module, "_fetch_raw", fake_raw)
    monkeypatch.setattr(module._limiter, "min_gap_s", 0.0)


def _install_magnit(module: Any, monkeypatch: pytest.MonkeyPatch, payload: Any) -> None:
    card_text = fixture_path("magnit", "card_coffee_regular.json").read_text(encoding="utf-8")

    async def fake_send(client: Any, method: str, url: str, *, json_body: Any = None) -> tuple[int, str]:
        return (200, json.dumps(payload, ensure_ascii=False)) if "/search" in url else (200, card_text)

    monkeypatch.setattr(module, "_send_request", fake_send)
    monkeypatch.setattr(module._limiter, "min_gap_s", 0.0)


def _install_lenta(module: Any, monkeypatch: pytest.MonkeyPatch, payload: Any) -> None:
    card_text = fixture_path("lenta", "card_milk.json").read_text(encoding="utf-8")

    async def fake_cdp(method: str, path: str, *, body: Any = None) -> tuple[int, str, str]:
        if method == "POST":
            return 200, json.dumps(payload, ensure_ascii=False), ""
        return 200, card_text, ""

    monkeypatch.setattr(module, "_cdp_api_call", fake_cdp)
    monkeypatch.setattr(module, "_min_gap", 0.0)


def _install_auchan(module: Any, monkeypatch: pytest.MonkeyPatch, payload: Any) -> None:
    card_text = fixture_path("auchan", "card_milk_live.json").read_text(encoding="utf-8")

    async def fake_raw(method: str, url: str, *, json_body: Any = None) -> tuple[int, str]:
        return (200, json.dumps(payload, ensure_ascii=False)) if "/v1/search" in url else (200, card_text)

    monkeypatch.setattr(module, "_request_raw", fake_raw)
    monkeypatch.setattr(module._limiter, "min_gap_s", 0.0)


def _install_metro(module: Any, monkeypatch: pytest.MonkeyPatch, payload: Any) -> None:
    card_text = fixture_path("metro", "card_milk_tiers_live.json").read_text(encoding="utf-8")

    async def fake_raw(method: str, url: str, *, json_body: Any = None) -> tuple[int, str]:
        query_str = (json_body or {}).get("query", "") if isinstance(json_body, dict) else ""
        if "fieldFilters" in query_str or "Reviews" in query_str:
            return 200, card_text
        return 200, json.dumps(payload, ensure_ascii=False)

    monkeypatch.setattr(module, "_request_raw", fake_raw)
    monkeypatch.setattr(module._limiter, "min_gap_s", 0.0)


def _install_pyaterochka(module: Any, monkeypatch: pytest.MonkeyPatch, payload: Any) -> None:
    card_data = _json_fixture("pyaterochka", "card_milk.json")

    async def fake_render(url: str, extract_js: str, wait_ms: int, ctx: Any = None) -> dict[str, Any]:
        is_search = "/search" in url
        return {
            "page_url": url,
            "page_title": "Пятёрочка",
            "next_page": "/search" if is_search else "/product/[pluWithSlug]",
            "is_not_found": False,
            "servicepipe_wall": False,
            "parse_error": False,
            "search_result": payload if is_search else None,
            "product": None if is_search else card_data,
        }

    monkeypatch.setattr(module, "_cdp_render", fake_render)
    monkeypatch.setattr(module, "_min_gap", 0.0)


def _install_perekrestok(module: Any, monkeypatch: pytest.MonkeyPatch, payload: Any) -> None:
    card_text = fixture_path("perekrestok", "card_milk.json").read_text(encoding="utf-8")

    async def fake_fetch(method: str, url: str, body: Any, ctx: Any = None) -> tuple[int, str, str]:
        if "/product/feed" in url:
            return 200, json.dumps(payload, ensure_ascii=False), url
        return 200, card_text, url

    monkeypatch.setattr(module, "_cdp_fetch", fake_fetch)
    monkeypatch.setattr(module, "_min_gap", 0.0)


def _install_av(module: Any, monkeypatch: pytest.MonkeyPatch, payload: Any) -> None:
    card_text = fixture_path("av", "card_banana_232715.json").read_text(encoding="utf-8")
    search_html = _wrap_av_nuxt_html(payload)

    async def fake_fetch(path: str, *, accept: str, ctx: Any = None) -> dict[str, Any]:
        is_search = path.startswith("/search")
        return {
            "status": 200,
            "retry_after": None,
            "content_type": "text/html; charset=utf-8" if is_search else "application/json",
            "final_url": f"https://av.ru{path}",
            "text": search_html if is_search else card_text,
            "body_cap_exceeded": False,
        }

    monkeypatch.setattr(module, "_cdp_fetch", fake_fetch)
    monkeypatch.setattr(module, "_min_gap", 0.0)


def _install_dixy(module: Any, monkeypatch: pytest.MonkeyPatch, payload: Any) -> None:
    card_html = fixture_path("dixy", "card_milk.html").read_text(encoding="utf-8")
    search_text = json.dumps(payload, ensure_ascii=False)

    async def fake_fetch(
        path: str, *, headers: dict[str, str], referrer: str | None = None, ctx: Any = None
    ) -> dict[str, Any]:
        is_search = "listing-json.php" in path
        return {
            "status": 200,
            "retry_after": None,
            "content_type": "application/json; charset=utf-8" if is_search else "text/html; charset=utf-8",
            "final_url": f"https://dixy.ru{path}",
            "text": search_text if is_search else card_html,
            "body_cap_exceeded": False,
        }

    monkeypatch.setattr(module, "_cdp_fetch", fake_fetch)
    monkeypatch.setattr(module, "_min_gap", 0.0)


def _install_lavka(module: Any, monkeypatch: pytest.MonkeyPatch, payload: Any) -> None:
    card_data = _json_fixture("lavka", "card_milk.json")

    async def fake_post(url: str, label: str, body: dict[str, Any]) -> Any:
        return payload if "search" in url else card_data

    monkeypatch.setattr(module, "_post_json", fake_post)
    monkeypatch.setattr(module, "_min_gap", 0.0)


def _install_yandex_eda(module: Any, monkeypatch: pytest.MonkeyPatch, payload: Any) -> None:
    card_data = _json_fixture("yandex_eda", "card_milk.json")

    async def fake_post(url: str, label: str, body: dict[str, Any]) -> Any:
        return payload

    async def fake_card(place_slug: str, product_public_id: str, ctx: Any = None) -> dict[str, Any]:
        return card_data

    monkeypatch.setattr(module, "_post_json", fake_post)
    monkeypatch.setattr(module, "_cdp_fetch_card", fake_card)
    monkeypatch.setattr(module, "_min_gap", 0.0)


def _install_onlinetrade(module: Any, monkeypatch: pytest.MonkeyPatch, payload: Any) -> None:
    async def fake_render(url: str, extract_js: str, wait_ms: int, ctx: Any = None) -> Any:
        return payload

    monkeypatch.setattr(module, "_cdp_render", fake_render)
    monkeypatch.setattr(module, "_min_gap", 0.0)


def _install_uteka(module: Any, monkeypatch: pytest.MonkeyPatch, html: str) -> None:
    card_html = fixture_path("uteka", "card_ibuprofen_381556_live.html").read_text(encoding="utf-8")

    async def fake_raw(url: str, *, params: Any = None, label: str = "uteka") -> tuple[int, str, str]:
        return (200, html, url) if "/search" in url else (200, card_html, url)

    monkeypatch.setattr(module, "_request_raw", fake_raw)
    monkeypatch.setattr(module._limiter, "min_gap_s", 0.0)


def _install_zdravcity(module: Any, monkeypatch: pytest.MonkeyPatch, html: str) -> None:
    card_html = fixture_path("zdravcity", "card_nekst_348881_live.html").read_text(encoding="utf-8")

    async def fake_raw(url: str, *, params: Any = None, label: str = "zdravcity") -> tuple[int, str]:
        return (200, html) if "/search" in url else (200, card_html)

    monkeypatch.setattr(module, "_request_raw", fake_raw)
    monkeypatch.setattr(module._limiter, "min_gap_s", 0.0)


def _install_eapteka(module: Any, monkeypatch: pytest.MonkeyPatch, html: str) -> None:
    card_html = fixture_path("eapteka", "card_ibuprofen_519998_live.html").read_text(encoding="utf-8")

    async def fake_raw(url: str, *, params: Any = None, label: str = "eapteka") -> tuple[int, str]:
        return (200, html) if "/search" in url else (200, card_html)

    monkeypatch.setattr(module, "_request_raw", fake_raw)
    monkeypatch.setattr(module._limiter, "min_gap_s", 0.0)


def _install_apteka(module: Any, monkeypatch: pytest.MonkeyPatch, payload: Any) -> None:
    async def fake_render(url: str, extract_js: str, wait_ms: int, ctx: Any = None) -> Any:
        return payload

    monkeypatch.setattr(module, "_cdp_render", fake_render)
    monkeypatch.setattr(module, "_min_gap", 0.0)


def _install_chitaigorod(module: Any, monkeypatch: pytest.MonkeyPatch, payload: Any) -> None:
    card_data = _json_fixture("chitaigorod", "card_master_live.json")

    async def fake_api(url: str, label: str) -> Any:
        return payload if "search" in url else card_data

    monkeypatch.setattr(module, "_get_api_json", fake_api)
    monkeypatch.setattr(module._limiter, "min_gap_s", 0.0)


def _install_petrovich(module: Any, monkeypatch: pytest.MonkeyPatch, payload: Any) -> None:
    card_text = fixture_path("petrovich", "card_makita_live.json").read_text(encoding="utf-8")

    async def fake_fetch(api_url: str, label: str, ctx: Any = None) -> tuple[int, str]:
        if "search" in label or "search" in api_url:
            return 200, json.dumps(payload, ensure_ascii=False)
        return 200, card_text

    monkeypatch.setattr(module, "_cdp_fetch_json", fake_fetch)
    monkeypatch.setattr(module, "_min_gap", 0.0)


def _install_vseinstrumenti(module: Any, monkeypatch: pytest.MonkeyPatch, payload: Any) -> None:
    async def fake_render(url: str, extract_js: str, wait_ms: int, ctx: Any = None) -> Any:
        return payload

    monkeypatch.setattr(module, "_cdp_render", fake_render)
    monkeypatch.setattr(module, "_min_gap", 0.0)


def _install_goldapple(module: Any, monkeypatch: pytest.MonkeyPatch, payload: Any) -> None:
    card_text = fixture_path("goldapple", "card_sale.json").read_text(encoding="utf-8")

    async def fake_fetch(api_path: str, label: str, ctx: Any = None) -> tuple[int, str, bool]:
        if "search" in label or "search" in api_path:
            return 200, json.dumps(payload, ensure_ascii=False), False
        return 200, card_text, False

    monkeypatch.setattr(module, "_cdp_fetch_json", fake_fetch)
    monkeypatch.setattr(module, "_min_gap", 0.0)


def _install_domlenta(module: Any, monkeypatch: pytest.MonkeyPatch, payload: Any) -> None:
    card_text = fixture_path("domlenta", "card_drill_live.json").read_text(encoding="utf-8")

    async def fake_post(client: Any, url: str, *, payload: Any = None, **kwargs: Any) -> tuple[int, str, float | None]:
        body = payload or {}
        if isinstance(body, dict) and body.get("filter", {}).get("id"):
            return 200, card_text, None
        return 200, json.dumps(search_payload, ensure_ascii=False), None

    search_payload = payload
    monkeypatch.setattr(module, "_post_json_with_retries", fake_post)
    monkeypatch.setattr(module, "_min_gap", 0.0)


def _install_baucenter(module: Any, monkeypatch: pytest.MonkeyPatch, html: str) -> None:
    article_html = fixture_path("baucenter", "search_by_article_live.html").read_text(encoding="utf-8")
    card_html = fixture_path("baucenter", "card_drill_live.html").read_text(encoding="utf-8")

    async def fake_fetch(url: str, label: str) -> str:
        if label == "baucenter_card":
            return article_html if "query=" in url else card_html
        return html

    monkeypatch.setattr(module, "_fetch_html", fake_fetch)
    monkeypatch.setattr(module, "_min_gap", 0.0)


def _install_maxidom(module: Any, monkeypatch: pytest.MonkeyPatch, html: str) -> None:
    card_html = fixture_path("maxidom", "card_drill_live.html").read_text(encoding="utf-8")

    async def fake_fetch(url: str, label: str) -> str:
        return html if "/search/" in url else card_html

    monkeypatch.setattr(module, "_fetch_html", fake_fetch)
    monkeypatch.setattr(module, "_min_gap", 0.0)


def _install_lemanapro(module: Any, monkeypatch: pytest.MonkeyPatch, payload: Any) -> None:
    async def fake_render(url: str, extract_js: str, wait_ms: int, ctx: Any = None) -> Any:
        return payload

    monkeypatch.setattr(module, "_cdp_render", fake_render)
    monkeypatch.setattr(module, "_min_gap", 0.0)


def _install_plati(module: Any, monkeypatch: pytest.MonkeyPatch, payload: Any) -> None:
    card_text = fixture_path("plati", "card_cyberpunk_rub_live.json").read_text(encoding="utf-8")

    async def fake_get(client: Any, url: str, *, params: Any = None, **kwargs: Any) -> tuple[int, str, float | None]:
        if "cataloguer" in url:
            return 200, json.dumps(payload, ensure_ascii=False), None
        return 200, card_text, None

    monkeypatch.setattr(module, "_get_text_with_retries", fake_get)
    monkeypatch.setattr(module, "_min_gap", 0.0)


def _install_ggsel(module: Any, monkeypatch: pytest.MonkeyPatch, payload: Any) -> None:
    card_text = fixture_path("ggsel", "card_cyberpunk_live.json").read_text(encoding="utf-8")

    async def fake_req(
        client: Any, method: str, url: str, *, params: Any = None, json_body: Any = None, **kwargs: Any
    ) -> tuple[int, str, float | None]:
        if method == "POST" or "/search" in url:
            return 200, json.dumps(payload, ensure_ascii=False), None
        return 200, card_text, None

    monkeypatch.setattr(module, "_request_text_with_retries", fake_req)
    monkeypatch.setattr(module, "_min_gap", 0.0)


def _install_wmcentre(module: Any, monkeypatch: pytest.MonkeyPatch, html: str) -> None:
    card_html = fixture_path("wmcentre", "card_cyberpunk_ps4_live.html").read_text(encoding="utf-8")

    async def fake_get(client: Any, url: str, **kwargs: Any) -> tuple[int, str, str | None, float | None]:
        return (200, html, None, None) if "/search" in url else (200, card_html, None, None)

    monkeypatch.setattr(module, "_get_html_once", fake_get)
    monkeypatch.setattr(module, "_min_gap", 0.0)


def _install_funpay(module: Any, monkeypatch: pytest.MonkeyPatch, html: str) -> None:
    promo_json = _json_fixture("funpay", "promo_filter_steam.json")
    games = module.parser.parse_promo_filter_games(promo_json["html"])
    card_html = fixture_path("funpay", "card_steam_key_auto.html").read_text(encoding="utf-8")

    async def fake_promo(query: str, *, label: str = "funpay_search.games") -> Any:
        return games

    async def fake_html(url: str, *, label: str = "funpay", allow_not_found: bool = False) -> str:
        return card_html if "/offer" in url else html

    monkeypatch.setattr(module, "_fetch_promo_filter", fake_promo)
    monkeypatch.setattr(module, "_fetch_html", fake_html)
    monkeypatch.setattr(module, "_min_gap", 0.0)


def _install_playerok(module: Any, monkeypatch: pytest.MonkeyPatch, payload: Any) -> None:
    card_data = _json_fixture("playerok", "card_minecraft_live.json")

    async def fake_json(url: str, *, json_body: Any = None, label: str = "playerok", **kwargs: Any) -> Any:
        return card_data if "card" in label else payload

    monkeypatch.setattr(module, "_request_json", fake_json)
    monkeypatch.setattr(module, "_min_gap", 0.0)


# ---------------------------------------------------------------- adapters ----

ADAPTERS: tuple[Adapter, ...] = (
    Adapter(
        source="wildberries",
        check="search_v9",
        fixture="search_v9_live.json",
        load=lambda module: _json_fixture("wildberries", "search_v9_live.json"),
        strip=_strip_wb,
        install=_install_wb,
        priced=_priced_wb,
    ),
    Adapter(
        source="ozon",
        check="search",
        fixture="search_composer_live.json",
        load=lambda module: _json_fixture("ozon", "search_composer_live.json"),
        strip=_strip_ozon,
        install=_install_ozon,
        priced=_priced_ozon,
    ),
    Adapter(
        source="yandex_market",
        check="search",
        fixture="search_washer.html",
        load=lambda module: fixture_path("yandex_market", "search_washer.html").read_text(encoding="utf-8"),
        strip=_strip_yandex,
        install=_install_yandex,
        priced=_priced_yandex,
    ),
    Adapter(
        source="detsky_mir",
        check="category",
        fixture="category_live.json",
        load=lambda module: _json_fixture("detsky_mir", "category_live.json"),
        strip=_strip_detmir,
        install=_install_detmir,
        priced=_priced_detmir,
    ),
    Adapter(
        source="avito",
        check="search",
        fixture="js_items_live.json",
        load=lambda module: _json_fixture("avito", "js_items_live.json"),
        strip=_strip_avito,
        install=_install_avito,
        priced=_priced_avito,
    ),
    Adapter(
        source="taobao",
        check="search",
        fixture="search_grid_live.html",
        load=lambda module: _dom_listing(
            module, "taobao", "search_grid_live.html", "https://s.taobao.com/search?q=%E8%BF%9E%E8%A1%A3%E8%A3%99"
        ),
        strip=_strip_tiles,
        install=_install_taobao,
        priced=lambda module, payload: _priced_tiles(module, payload, "price_cny"),
    ),
    Adapter(
        source="megamarket",
        check="search",
        fixture="search_live.json",
        load=lambda module: _json_fixture("megamarket", "search_live.json"),
        strip=_strip_megamarket,
        install=_install_megamarket,
        priced=_priced_megamarket,
    ),
    Adapter(
        source="lamoda",
        check="search",
        fixture="search_grid_live.html",
        load=lambda module: _dom_listing(
            module,
            "lamoda",
            "search_grid_live.html",
            "https://www.lamoda.ru/catalogsearch/result/?q=%D0%BA%D1%80%D0%BE%D1%81%D1%81%D0%BE%D0%B2%D0%BA%D0%B8",
        ),
        strip=_strip_tiles,
        install=_install_lamoda,
        priced=_priced_tiles,
    ),
    Adapter(
        source="dns",
        check="search",
        fixture="search_grid.html",
        load=lambda module: _dom_listing(
            module,
            "dns",
            "search_grid.html",
            "https://www.dns-shop.ru/search/?q=%D0%BD%D0%BE%D1%83%D1%82%D0%B1%D1%83%D0%BA",
        ),
        strip=_strip_tiles,
        install=_install_dns,
        priced=_priced_tiles,
    ),
    Adapter(
        source="citilink",
        check="search",
        fixture="search_grid.html",
        load=lambda module: _dom_listing(
            module, "citilink", "search_grid.html", "https://www.citilink.ru/catalog/noutbuki/"
        ),
        strip=_strip_tiles,
        install=_install_citilink,
        priced=_priced_tiles,
    ),
    Adapter(
        source="aliexpress",
        check="search",
        fixture="search_grid.html",
        load=lambda module: _dom_listing(
            module, "aliexpress", "search_grid.html", "https://aliexpress.ru/wholesale?SearchText=x"
        ),
        strip=_strip_tiles,
        install=_install_aliexpress,
        priced=_priced_aliexpress,
    ),
    Adapter(
        source="cian",
        check="search",
        fixture="search_sale_live.json",
        load=lambda module: _json_fixture("cian", "search_sale_live.json"),
        strip=_strip_cian,
        install=_install_cian,
        priced=_priced_cian,
    ),
    Adapter(
        source="regard",
        check="search",
        fixture="search_ryzen_live.json",
        load=lambda module: _json_fixture("regard", "search_ryzen_live.json"),
        strip=_strip_regard,
        install=_install_regard,
        priced=_priced_regard,
    ),
    Adapter(
        source="compday",
        check="search",
        fixture="search_9700x.html",
        load=lambda module: fixture_path("compday", "search_9700x.html").read_text(encoding="utf-8"),
        strip=_strip_compday,
        install=_install_compday,
        priced=_priced_compday,
    ),
    Adapter(
        source="bit28",
        check="search",
        fixture="search_9700x.html",
        load=lambda module: fixture_path("bit28", "search_9700x.html").read_text(encoding="utf-8"),
        strip=_strip_bit28,
        install=_install_bit28,
        priced=_priced_bit28,
    ),
    Adapter(
        source="mvideo",
        check="search",
        fixture="prices.json",
        load=lambda module: _json_fixture("mvideo", "prices.json"),
        strip=_strip_mvideo,
        install=_install_mvideo,
        priced=_priced_mvideo,
    ),
    Adapter(
        source="eldorado",
        check="search",
        fixture="search_data.json",
        load=lambda module: fixture_path("eldorado", "search_data.json").read_text(encoding="utf-8"),
        strip=_strip_eldorado,
        install=_install_eldorado,
        priced=_priced_eldorado,
    ),
    Adapter(
        source="priceru",
        check="search",
        fixture="search_dyson_live.json",
        load=lambda module: _json_fixture("priceru", "search_dyson_live.json"),
        strip=_strip_priceru,
        install=_install_priceru,
        priced=_priced_priceru,
    ),
    Adapter(
        source="youla",
        check="search",
        fixture="search_laptop_live.json",
        load=lambda module: _json_fixture("youla", "search_laptop_live.json"),
        strip=_strip_youla,
        install=_install_youla,
        priced=_priced_youla,
    ),
    Adapter(
        source="kns",
        check="search",
        fixture="search_i5_14600k.html",
        load=lambda module: fixture_path("kns", "search_i5_14600k.html").read_text(encoding="utf-8"),
        strip=_strip_kns,
        install=_install_kns,
        priced=_priced_kns,
    ),
    Adapter(
        source="nix",
        check="search",
        fixture="search_i5_14600k.json",
        load=lambda module: _json_fixture("nix", "search_i5_14600k.json"),
        strip=_strip_nix,
        install=_install_nix,
        priced=_priced_nix,
    ),
    Adapter(
        source="onlinetrade",
        check="search",
        fixture="search_grid.html",
        load=lambda module: _dom_listing(
            module,
            "onlinetrade",
            "search_grid.html",
            "https://www.onlinetrade.ru/sitesearch.html?query=Intel+Core+i5-14600K",
        ),
        strip=_strip_tiles,
        install=_install_onlinetrade,
        priced=_priced_tiles,
    ),
    Adapter(
        source="vkusvill",
        check="search",
        fixture="search_milk.html",
        load=lambda module: fixture_path("vkusvill", "search_milk.html").read_text(encoding="utf-8"),
        strip=_strip_vkusvill,
        install=_install_vkusvill,
        priced=_priced_vkusvill,
    ),
    Adapter(
        source="globus",
        check="search",
        fixture="search_milk_live.html",
        load=lambda module: fixture_path("globus", "search_milk_live.html").read_text(encoding="utf-8"),
        strip=_strip_globus,
        install=_install_globus,
        priced=_priced_globus,
    ),
    Adapter(
        source="magnit",
        check="search",
        fixture="search_milk.json",
        load=lambda module: _json_fixture("magnit", "search_milk.json"),
        strip=_strip_magnit,
        install=_install_magnit,
        priced=_priced_magnit,
    ),
    Adapter(
        source="lenta",
        check="search",
        fixture="search_milk.json",
        load=lambda module: _json_fixture("lenta", "search_milk.json"),
        strip=_strip_lenta,
        install=_install_lenta,
        priced=_priced_lenta,
    ),
    Adapter(
        source="auchan",
        check="search",
        fixture="search_milk_live.json",
        load=lambda module: _json_fixture("auchan", "search_milk_live.json"),
        strip=_strip_auchan,
        install=_install_auchan,
        priced=_priced_auchan,
    ),
    Adapter(
        source="metro",
        check="search",
        fixture="search_milk_live.json",
        load=lambda module: _json_fixture("metro", "search_milk_live.json"),
        strip=_strip_metro,
        install=_install_metro,
        priced=_priced_metro,
    ),
    Adapter(
        source="pyaterochka",
        check="search",
        fixture="search_milk.json",
        load=lambda module: _json_fixture("pyaterochka", "search_milk.json"),
        strip=_strip_pyaterochka,
        install=_install_pyaterochka,
        priced=_priced_pyaterochka,
    ),
    Adapter(
        source="perekrestok",
        check="search",
        fixture="search_coffee.json",
        load=lambda module: _json_fixture("perekrestok", "search_coffee.json"),
        strip=_strip_perekrestok,
        install=_install_perekrestok,
        priced=_priced_perekrestok,
    ),
    Adapter(
        source="av",
        check="search",
        fixture="search_milk.json",
        load=lambda module: _json_fixture("av", "search_milk.json"),
        strip=_strip_av,
        install=_install_av,
        priced=_priced_av,
    ),
    Adapter(
        source="dixy",
        check="search",
        fixture="search_milk.json",
        load=lambda module: _json_fixture("dixy", "search_milk.json"),
        strip=_strip_dixy,
        install=_install_dixy,
        priced=_priced_dixy,
    ),
    Adapter(
        source="lavka",
        check="search",
        fixture="search_milk.json",
        load=lambda module: _json_fixture("lavka", "search_milk.json"),
        strip=_strip_lavka,
        install=_install_lavka,
        priced=_priced_lavka,
    ),
    Adapter(
        source="yandex_eda",
        check="search",
        fixture="search_milk.json",
        load=lambda module: _json_fixture("yandex_eda", "search_milk.json"),
        strip=_strip_yandex_eda,
        install=_install_yandex_eda,
        priced=_priced_yandex_eda,
    ),
    Adapter(
        source="uteka",
        check="search",
        fixture="search_ibuprofen400_live.html",
        load=lambda module: fixture_path("uteka", "search_ibuprofen400_live.html").read_text(encoding="utf-8"),
        strip=_strip_uteka,
        install=_install_uteka,
        priced=_priced_uteka,
    ),
    Adapter(
        source="zdravcity",
        check="search",
        fixture="search_ibuprofen400_live.html",
        load=lambda module: fixture_path("zdravcity", "search_ibuprofen400_live.html").read_text(encoding="utf-8"),
        strip=_strip_zdravcity,
        install=_install_zdravcity,
        priced=_priced_zdravcity,
    ),
    Adapter(
        source="eapteka",
        check="search",
        fixture="search_ibuprofen400_live.html",
        load=lambda module: fixture_path("eapteka", "search_ibuprofen400_live.html").read_text(encoding="utf-8"),
        strip=_strip_eapteka,
        install=_install_eapteka,
        priced=_priced_eapteka,
    ),
    Adapter(
        source="apteka",
        check="search",
        fixture="search_grid_live.html",
        load=lambda module: _dom_listing(
            module, "apteka", "search_grid_live.html", "https://apteka.ru/search/?q=ibuprofen"
        ),
        strip=_strip_tiles,
        install=_install_apteka,
        priced=_priced_apteka,
    ),
    Adapter(
        source="chitaigorod",
        check="search",
        fixture="search_master_live.json",
        load=lambda module: _json_fixture("chitaigorod", "search_master_live.json"),
        strip=_strip_chitaigorod,
        install=_install_chitaigorod,
        priced=_priced_chitaigorod,
    ),
    Adapter(
        source="petrovich",
        check="search",
        fixture="search_makita_live.json",
        load=lambda module: _json_fixture("petrovich", "search_makita_live.json"),
        strip=_strip_petrovich,
        install=_install_petrovich,
        priced=_priced_petrovich,
    ),
    Adapter(
        source="vseinstrumenti",
        check="search",
        fixture="search_grid.html",
        load=lambda module: _dom_listing(
            module, "vseinstrumenti", "search_grid.html", "https://www.vseinstrumenti.ru/search/?what=shurupovert"
        ),
        strip=_strip_tiles,
        install=_install_vseinstrumenti,
        priced=_priced_tiles,
    ),
    Adapter(
        source="goldapple",
        check="search",
        fixture="search_vivienne.json",
        load=lambda module: _json_fixture("goldapple", "search_vivienne.json"),
        strip=_strip_goldapple,
        install=_install_goldapple,
        priced=_priced_goldapple,
    ),
    Adapter(
        source="domlenta",
        check="search",
        fixture="search_drill_live.json",
        load=lambda module: _json_fixture("domlenta", "search_drill_live.json"),
        strip=_strip_domlenta,
        install=_install_domlenta,
        priced=_priced_domlenta,
    ),
    Adapter(
        source="baucenter",
        check="search",
        fixture="search_drill_live.html",
        load=lambda module: fixture_path("baucenter", "search_drill_live.html").read_text(encoding="utf-8"),
        strip=_strip_baucenter,
        install=_install_baucenter,
        priced=_priced_baucenter,
    ),
    Adapter(
        source="maxidom",
        check="search",
        fixture="search_drill_live.html",
        load=lambda module: fixture_path("maxidom", "search_drill_live.html").read_text(encoding="utf-8"),
        strip=_strip_maxidom,
        install=_install_maxidom,
        priced=_priced_maxidom,
    ),
    Adapter(
        source="lemanapro",
        check="search",
        fixture="search_drill_live.html",
        load=lambda module: _dom_listing(
            module, "lemanapro", "search_drill_live.html", "https://lemanapro.ru/search/?q=shurupovert"
        ),
        strip=_strip_lemanapro,
        install=_install_lemanapro,
        priced=_priced_lemanapro,
    ),
    Adapter(
        source="plati",
        check="search",
        fixture="search_cyberpunk_live.json",
        load=lambda module: _json_fixture("plati", "search_cyberpunk_live.json"),
        strip=_strip_plati,
        install=_install_plati,
        priced=_priced_plati,
    ),
    Adapter(
        source="ggsel",
        check="search",
        fixture="search_cyberpunk_live.json",
        load=lambda module: _json_fixture("ggsel", "search_cyberpunk_live.json"),
        strip=_strip_ggsel,
        install=_install_ggsel,
        priced=_priced_ggsel,
    ),
    Adapter(
        source="wmcentre",
        check="search",
        fixture="search_cyberpunk_live.html",
        load=lambda module: fixture_path("wmcentre", "search_cyberpunk_live.html").read_text(encoding="utf-8"),
        strip=_strip_wmcentre,
        install=_install_wmcentre,
        priced=_priced_wmcentre,
    ),
    Adapter(
        source="funpay",
        check="search",
        fixture="lots_steam_keys.html",
        load=lambda module: fixture_path("funpay", "lots_steam_keys.html").read_text(encoding="utf-8"),
        strip=_strip_funpay,
        install=_install_funpay,
        priced=_priced_funpay,
    ),
    Adapter(
        source="playerok",
        check="search",
        fixture="search_minecraft_live.json",
        load=lambda module: _json_fixture("playerok", "search_minecraft_live.json"),
        strip=_strip_playerok,
        install=_install_playerok,
        priced=_priced_playerok,
    ),
)

# Every remaining source with a selfcheck has a captured listing.
EXEMPTIONS: dict[str, str] = {}


# END_BLOCK_ADAPTERS
# START_BLOCK_CONFORMANCE


def _entry(check: Any) -> dict[str, Any]:
    """One selfcheck sub-check as a plain dict (models and dicts alike)."""
    return check if isinstance(check, dict) else check.model_dump()


async def _run(
    source: str, monkeypatch: pytest.MonkeyPatch, install: Callable[..., None], payload: Any
) -> dict[str, Any]:
    module = importlib.import_module(BY_NAME[source].module)
    install(module, monkeypatch, payload)
    result = await getattr(module, BY_NAME[source].selfcheck)()
    return {name: _entry(check) for name, check in result.checks.items()}


@pytest.mark.req("R-SELFCHECK-GATES-PRICE")
@pytest.mark.parametrize("adapter", ADAPTERS, ids=lambda adapter: adapter.source)
async def test_a_priceless_listing_never_reads_healthy(adapter: Adapter, monkeypatch: pytest.MonkeyPatch) -> None:
    """The captured listing with every price unreadable must not read healthy.

    The price count comes from the tool's OWN extraction, so a selfcheck that
    reads prices its own way (or not at all) is caught here: the stripped
    listing carries no price the tool can read, and a canary that says
    healthy anyway is wrong (R-SELFCHECK-GATES-PRICE).
    """
    module = importlib.import_module(BY_NAME[adapter.source].module)
    listing = adapter.load(module)
    assert adapter.priced(module, listing) > 0, f"{adapter.source}: the capture must carry a price to begin with"
    stripped = adapter.strip(listing)
    assert adapter.priced(module, stripped) == 0, f"{adapter.source}: the strip must leave no readable price"
    checks = await _run(adapter.source, monkeypatch, adapter.install, stripped)
    check = checks[adapter.check]
    assert check["state"] != "healthy", f"{adapter.source}: a priceless listing read healthy — {check}"
    assert check.get("reason") == "no_prices", f"{adapter.source}: the drift must name the missing prices — {check}"


@pytest.mark.req("R-SELFCHECK-GATES-PRICE")
@pytest.mark.parametrize("adapter", ADAPTERS, ids=lambda adapter: adapter.source)
async def test_the_captured_listing_reads_healthy(adapter: Adapter, monkeypatch: pytest.MonkeyPatch) -> None:
    """The untouched capture is the healthy baseline: the gate must not cry drift."""
    module = importlib.import_module(BY_NAME[adapter.source].module)
    listing = adapter.load(module)
    assert adapter.priced(module, listing) > 0, f"{adapter.source}: the capture must carry a price to begin with"
    checks = await _run(adapter.source, monkeypatch, adapter.install, listing)
    check = checks[adapter.check]
    assert check["state"] == adapter.baseline, f"{adapter.source}: the captured listing must read healthy — {check}"


@pytest.mark.req("R-SELFCHECK-GATES-PRICE")
def test_every_selfcheck_source_is_covered() -> None:
    """The registry is the list: a source with a selfcheck needs a case or a stated gap."""
    with_selfcheck = {spec.name for spec in SOURCES if spec.selfcheck}
    covered = {adapter.source for adapter in ADAPTERS}
    assert with_selfcheck == covered | set(EXEMPTIONS), (
        f"missing cases: {with_selfcheck - covered - set(EXEMPTIONS)}; "
        f"cases without a selfcheck: {covered - with_selfcheck}"
    )
    assert all(reason.strip() for reason in EXEMPTIONS.values())
    assert not covered & EXEMPTIONS.keys(), "a covered source needs no exemption"


# END_BLOCK_CONFORMANCE
