"""Regression tests for the DNS card extractor on a captured card page.

Captured 2026-08-06 from the live product page (provenance:
``card.provenance.json``) through the operator's Chrome over CDP from a
residential RU IP, trimmed to the h1, the ``.product-buy`` container and the
availability wrap. This replaced a hand model whose strikethrough and
recommendation blocks used markup the live page does not have.

Ground truth at capture time: 58 999 ₽ now, NO strikethrough on this product,
in stock (``В наличии``). The trap is live too: the buy block's
``.product-buy__sub`` sibling carries the instalment line «от 5 751 ₽/ мес.»,
the smallest number on the card — exactly the value a body-scan minimum once
returned as the price.

The availability path is pinned as well: the card extractor's fallback must
read ``textContent``, never ``innerText`` (layout-dependent and unavailable in
jsdom).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from dns_connector import server
from fastmcp import Client
from mcp_core.domtest import JsdomUnavailable, run_extractor

FIXTURE = Path(__file__).parent / "fixtures" / "card.html"


def _extract(js_source: str) -> dict:
    try:
        return run_extractor(
            js_source, FIXTURE, page_url="https://www.dns-shop.ru/product/b7a1667f9b19ed20/noutbuk-huawei/"
        )
    except JsdomUnavailable as exc:
        pytest.skip(str(exc))


@pytest.mark.parametrize("page_title", ["Доступ ограничен", "DNS"])
def test_card_extractor_never_uses_document_title_as_product_name(page_title) -> None:
    js = (
        "() => {"
        f"document.head.innerHTML = {json.dumps('<title>' + page_title + '</title>')};"
        "document.body.innerHTML = '<p>No product node</p>';"
        f"return ({server._CARD_EXTRACT_JS})();"
        "}"
    )
    payload = _extract(js)
    assert payload["title"] is None
    assert payload["page_title"] == page_title


@pytest.mark.parametrize("extract_js", [server._SEARCH_EXTRACT_JS, server._CARD_EXTRACT_JS], ids=["search", "card"])
@pytest.mark.parametrize(
    "markup", ['<div id="qrator_challenge">Wait</div>', '<script src="/qrator/challenge.js"></script>']
)
def test_extractors_surface_qrator_markup(extract_js, markup) -> None:
    js = (
        "() => {"
        "document.head.innerHTML = '<title>DNS</title>';"
        f"document.body.innerHTML = {json.dumps(markup)};"
        f"return ({extract_js})();"
        "}"
    )
    payload = _extract(js)
    assert payload.get("qrator_wall") is True
    assert server._is_qrator_wall(payload) is True


@pytest.mark.parametrize("extract_js", [server._SEARCH_EXTRACT_JS, server._CARD_EXTRACT_JS], ids=["search", "card"])
def test_extractors_ignore_qrator_words_in_product_text(extract_js) -> None:
    js = (
        "() => {"
        "document.head.innerHTML = '<title>DNS</title>';"
        "document.body.innerHTML = '<h1>Qrator guide</h1><p>Доступ ограничен in a manual</p>';"
        f"return ({extract_js})();"
        "}"
    )
    payload = _extract(js)
    assert server._is_qrator_wall(payload) is False


def test_card_extractor_reads_the_product_card() -> None:
    payload = _extract(server._CARD_EXTRACT_JS)
    assert payload["title"].startswith('16" Ноутбук HUAWEI MateBook D 16 2024 MCLF-X')
    assert payload["price_text"] == "58 999 ₽"
    assert payload["old_price_text"] is None
    assert payload["is_available"] is True


def test_card_mapping_produces_the_wire_shape() -> None:
    payload = _extract(server._CARD_EXTRACT_JS)
    price = server.R.price_from_texts(payload.get("price_text"))
    old_price = server.R.price_from_texts(payload.get("old_price_text"))
    assert price == 58999.0
    assert old_price is None, "the capture carried no strikethrough; inventing one would be a drifted read"


def test_the_instalment_line_is_never_the_card_price() -> None:
    """«от 5 751 ₽/ мес.» is the smallest number on the card — a body-scan
    minimum returns it. The named-node hunt must not."""
    payload = _extract(server._CARD_EXTRACT_JS)
    assert payload["price_text"] == "58 999 ₽"
    assert "5 751" not in payload["price_text"]


def test_availability_is_read_from_the_avail_wrap() -> None:
    payload = _extract(server._CARD_EXTRACT_JS)
    assert payload["availability_text"].startswith("В наличии")


def test_availability_fallback_reads_text_content_not_inner_text() -> None:
    code = "\n".join(line.split("//")[0] for line in server._CARD_EXTRACT_JS.splitlines())
    assert "innerText" not in code, "card extractor went back to innerText"
    assert "textContent" in code


def _mutate_card(mutation: str) -> dict:
    """Move the captured buy/stock blocks into a top, then introduce a competing offer."""
    return _extract(
        """() => {
            const top = document.createElement('div');
            top.className = 'product-card-top';
            top.append(...document.body.children);
            document.body.append(top);
            const price = top.querySelector('.product-buy__price');
            const stock = top.querySelector('.order-avail-wrap');
            const rail = document.createElement('aside');
            rail.className = 'recommend-rail';
            const other = price.cloneNode(true);
            other.textContent = '1 290 ₽';
            const prev = price.cloneNode(true);
            prev.className = 'product-buy__prev';
            prev.textContent = '89 990 ₽';
            const otherStock = stock.cloneNode(true);
            otherStock.querySelector('.available').textContent = 'Нет в наличии';
            rail.append(other, prev, otherStock);
        """
        + mutation
        + f"return ({server._CARD_EXTRACT_JS})();"
        + "}"
    )


@pytest.mark.req("R-DNS-CARD-OFFER", "R-NO-FABRICATION")
@pytest.mark.parametrize(
    "mutation",
    [
        "top.prepend(rail);",
        "top.append(rail);",
        "top.before(rail);",
        "top.after(rail);",
        "top.prepend(rail); top.replaceWith(...top.children);",
        "top.prepend(rail); price.className = 'product-buy__price_alt';",
        "top.classList.add('product-card-top_with-slider');",
        "top.prepend(rail); rail.outerHTML = '<div class=catalog-product>' + rail.innerHTML + '</div>';",
        "top.prepend(rail); rail.outerHTML = '<div class=product-card-top>' + rail.innerHTML + '</div>';",
        "top.before(rail); rail.outerHTML = '<div class=product-card-top>' + rail.innerHTML + '</div>';",
        "price.append(rail);",
        "stock.querySelector('.available').append(rail);",
        "document.body.className = 'order-avail-wrap'; top.prepend(otherStock.querySelector('.available'));",
    ],
    ids=[
        "inside-first",
        "inside-last",
        "before-top",
        "after-top",
        "no-top",
        "price-wrapper-fallback",
        "card-modifier",
        "catalog-tile",
        "nested-card",
        "preceding-card",
        "inside-price",
        "inside-stock",
        "outside-stock-ancestor",
    ],
)
def test_card_keeps_only_the_main_offer(mutation: str) -> None:
    payload = _mutate_card(mutation)
    assert payload["price_text"] == "58 999 ₽"
    assert payload["old_price_text"] is None
    assert payload["availability_text"] == "В наличии"
    assert payload["is_available"] is True


@pytest.mark.req("R-DNS-CARD-OFFER", "R-NO-FABRICATION")
@pytest.mark.parametrize(
    "mutation",
    [
        "price.remove(); stock.remove(); top.prepend(rail);",
        "price.replaceWith(rail); stock.remove();",
        "price.remove(); stock.remove(); top.after(other, prev, otherStock);",
    ],
    ids=["only-rail", "rail-in-price-wrap", "other-offer-outside"],
)
def test_card_with_missing_main_offer_does_not_borrow_one(mutation: str) -> None:
    payload = _mutate_card(mutation)
    assert payload["price_text"] is None
    assert payload["old_price_text"] is None
    assert payload["availability_text"] is None
    assert payload["is_available"] is None


@pytest.mark.req("R-DNS-CARD-OFFER", "R-NO-FABRICATION")
@pytest.mark.parametrize(
    "mutation,expected",
    [
        ("rail.textContent = 'В наличии'; top.append(rail);", None),
        ("rail.textContent = 'Нет в наличии'; top.append(rail);", None),
        ("top.append('В наличии', rail);", True),
        ("top.append('Нет в наличии'); rail.textContent = 'В наличии'; top.append(rail);", False),
        ("top.insertAdjacentHTML('beforeend', '<script>Нет в наличии</script>');", None),
        ("top.insertAdjacentHTML('beforeend', '<style>p{content:\"В наличии\"}</style>');", None),
        ("top.append('В наличии', rail); top.replaceWith(...top.childNodes);", True),
        ("top.querySelector('h1').textContent = 'Нет в наличии';", None),
    ],
    ids=["rail-in", "rail-out", "main-in", "main-out", "script", "style", "no-top", "title"],
)
def test_card_fallback_counts_only_main_stock_text(mutation: str, expected: bool | None) -> None:
    payload = _mutate_card("stock.remove();" + mutation)
    assert payload["price_text"] == "58 999 ₽"
    assert payload["availability_text"] is None
    assert payload["is_available"] is expected


@pytest.mark.req("R-DNS-CARD-OFFER", "R-NO-FABRICATION")
def test_card_uses_current_offers_own_strikethrough_and_stock() -> None:
    payload = _mutate_card(
        """
        const ownPrev = prev.cloneNode(true);
        ownPrev.textContent = '69 990 ₽';
        price.append(ownPrev);
        stock.className = 'stock';
        rail.className = 'accessories-rail';
        const otherTop = document.createElement('div');
        otherTop.className = 'product-card-top';
        otherTop.append(...rail.children);
        rail.append(otherTop);
        top.before(rail);
        """
    )
    assert payload["price_text"] == "58 999 ₽"
    assert payload["old_price_text"] == "69 990 ₽"
    assert payload["is_available"] is True


@pytest.mark.req("R-DNS-CARD-OFFER", "R-NO-FABRICATION")
@pytest.mark.parametrize("kind", ["related-products", "RelatedProducts", "Recommendations", "recommendations"])
@pytest.mark.parametrize("missing", [False, True], ids=["complete", "rail-only"])
def test_card_ignores_related_products_between_the_title_and_buy_block(kind: str, missing: bool) -> None:
    """An inline recommendation cannot supply an amount or a stock signal, even without a main offer."""
    payload = _mutate_card(
        "const related = document.createElement('div');"
        f"related.className = {json.dumps(kind)};"
        "related.append(...rail.children);"
        "top.querySelector('h1').after(related);" + ("price.remove(); stock.remove();" if missing else "")
    )
    assert payload["title"].startswith('16" Ноутбук HUAWEI')
    assert payload["price_text"] == (None if missing else "58 999 ₽")
    assert payload["old_price_text"] is None
    assert payload["availability_text"] == (None if missing else "В наличии")
    assert payload["is_available"] is (None if missing else True)


@pytest.mark.req("R-DNS-CARD-OFFER", "R-NO-FABRICATION")
@pytest.mark.parametrize(
    "layout,has_title",
    [
        ("", True),
        ("top.replaceWith(...top.children);", True),
        ("top.before(top.querySelector('h1'));", True),
        ("top.querySelector('h1').remove();", False),
    ],
    ids=["card", "no-top", "title-outside", "only-foreign-title"],
)
def test_card_title_ignores_preceding_recommendation_heading(layout: str, has_title: bool) -> None:
    """A heading in an accessory rail is never the name of the main product."""
    payload = _mutate_card("rail.insertAdjacentHTML('afterbegin', '<h1>Accessory</h1>'); top.before(rail);" + layout)
    if has_title:
        assert payload["title"].startswith('16" Ноутбук HUAWEI')
    else:
        assert payload["title"] is None
    assert (payload["price_text"], payload["old_price_text"], payload["is_available"]) == ("58 999 ₽", None, True)


@pytest.mark.req("R-DNS-CARD-OFFER.recovery", "R-HEALTH-CONTRACT", "R-CACHE-VALIDATED")
@pytest.mark.parametrize("variant", ["rail-only", "no-rail", "out-of-stock", "in-stock"])
async def test_card_offer_completeness_and_recovery(monkeypatch: pytest.MonkeyPatch, variant: str) -> None:
    mutation = {
        "rail-only": "price.remove(); stock.remove(); top.prepend(rail);",
        "no-rail": "price.remove(); stock.remove();",
        "out-of-stock": "price.remove(); stock.querySelector('.available').textContent = 'Нет в наличии';",
        "in-stock": "",
    }[variant]
    first = _mutate_card(mutation)
    restored = _extract(server._CARD_EXTRACT_JS)
    calls = 0

    async def render(*args, **kwargs):
        nonlocal calls
        calls += 1
        return first if calls == 1 else restored

    monkeypatch.setattr(server, "_cdp_render", render)
    monkeypatch.setattr(server, "_cache", server.TTLCache(ttl_s=300))
    async with Client(server.mcp) as client:
        args = {"product_url": "b7a1667f9b19ed20"}
        initial = (await client.call_tool("dns_card", args)).structured_content
        subsequent = (await client.call_tool("dns_card", args)).structured_content
    assert initial is not None and subsequent is not None
    meta = initial["_meta"]
    if variant in {"rail-only", "no-rail"}:
        assert (initial["price_rub"], initial["old_price_rub"], initial["is_available"]) == (None, None, None)
        assert (subsequent["price_rub"], subsequent["is_available"], subsequent["tier_used"]) == (58999, True, "cdp")
        assert calls == 2 and subsequent["_meta"]["healthy"] is True
        assert meta["healthy"] is False
        assert any(w.startswith("offer_unverified:") for w in meta["warnings"])
    else:
        assert (initial["price_rub"], initial["is_available"]) == (
            (None, False) if variant == "out-of-stock" else (58999, True)
        )
        assert meta["healthy"] is True and not meta["warnings"]
        assert subsequent["tier_used"] == "cache" and calls == 1
