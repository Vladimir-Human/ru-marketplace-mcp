"""The Taobao card extractor against a LIVE captured item page.

``fixtures/item_card_live.html`` is the real rendered page of item
1048008062319 captured 2026-08-07 through the operator's logged-in Chrome
(provenance in ``item_card_live.provenance.json``), trimmed only of
script/style noise. The capture caught the extractor red-handed on three
counts — the title read the header image-search placeholder, the split
symbol/text price spans were never assembled, and the sales/shop line scan
glued whole-page blobs — all fixed the same day; this test pins the fixed
behavior against the live markup so it cannot silently regress.

Needs Node with jsdom and skips without it.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from mcp_core.cache import TTLCache
from mcp_core.dom import prices_from_tile
from mcp_core.domtest import JsdomUnavailable, run_extractor
from taobao_connector import server

FIXTURE = Path(__file__).parent / "fixtures" / "item_card_live.html"
PAGE_URL = "https://item.taobao.com/item.htm?id=1048008062319"

TITLE = "大码美式设计感蓝色扎染拼接格纹吊带连衣裙女胖妹妹收腰显瘦长裙"


def _extract(path: Path = FIXTURE) -> dict:
    try:
        return run_extractor(server._CARD_EXTRACT_JS, path, page_url=PAGE_URL)
    except JsdomUnavailable as exc:
        pytest.skip(str(exc))


def test_live_title_is_the_product_name_not_a_widget_placeholder() -> None:
    """The modern page has no h1; before the fix the generic title fallback
    read the header image-search box and answered «按图片搜索»."""
    payload = _extract()
    assert payload["title"] == TITLE
    assert "按图片搜索" not in (payload["title"] or "")


@pytest.mark.req("R-TAOBAO-CARD-PRICE")
def test_live_price_is_assembled_from_the_split_spans() -> None:
    """￥83.6 is what the buyer pays (店铺优惠后); ￥95 is the before-discount
    figure (优惠前) and reads as the strikethrough. Before the fix both were
    missed — the digits-only spans failed the glyph-attachment check — and a
    priced card answered as no price."""
    payload = _extract()
    price, old_price = prices_from_tile(payload)
    assert price == 83.6
    assert old_price == 95.0


def test_live_shop_and_sales_are_the_short_nodes_not_body_blobs() -> None:
    """The rendered body text carries no newlines; an uncapped line scan
    glued the whole page into one value. The shop name is the dedicated span,
    the sales figure the short «已售 300+» text node."""
    payload = _extract()
    assert payload["shop_name"] == "小毒家大码女装"
    assert payload["sales"] == "已售 300+"
    for value in (payload["shop_name"], payload["sales"]):
        assert len(value) <= 40, f"glued body blob leaked into a field: {value[:60]}…"


def test_live_description_images_are_counted() -> None:
    assert _extract()["description_images"] == 20


@pytest.mark.req("R-TAOBAO-CARD-PRICE", "R-NO-FABRICATION")
@pytest.mark.parametrize("amount", [None, "", "--", "0", "-1", "83.6至90", "83.6~90", "83.6–90", "83.6至", "~90"])
def test_before_discount_is_never_a_current_price(tmp_path: Path, amount: str | None) -> None:
    """Removing or damaging highlightPrice must not promote the surviving ¥95 subPrice."""
    raw = FIXTURE.read_text(encoding="utf-8")
    if amount is None:
        changed = re.sub(r'<div class="highlightPrice[^"]*"[^>]*>.*?</div>', "", raw, flags=re.S)
    else:
        changed = raw.replace(">83.6<", f">{amount}<")
    assert ">83.6<" not in changed and ">95<" in changed and "优惠前" in changed
    path = tmp_path / "card.html"
    path.write_text(changed, encoding="utf-8")
    payload = _extract(path)
    assert payload["title"] == TITLE
    assert prices_from_tile(payload)[0] is None


@pytest.mark.req("R-TAOBAO-CARD-PRICE", "R-NO-FABRICATION")
@pytest.mark.parametrize("variant", ["conflict", "crossed", "two-amounts", "two-blocks"])
def test_ambiguous_or_struck_current_is_not_payable(tmp_path: Path, variant: str) -> None:
    """Do not pick a price from conflicting marks or concatenate independent amounts."""
    raw = FIXTURE.read_text(encoding="utf-8")
    if variant == "conflict":
        changed = raw.replace('class="highlightPrice', 'class="subPrice highlightPrice')
    elif variant == "crossed":
        # The sticky header and the main panel use different colours. Mutate both.
        changed = re.sub(
            r'(<div class="highlightPrice[^"]*" )style="[^"]+"', r'\1style="text-decoration:line-through"', raw
        )
    elif variant == "two-amounts":
        changed = re.sub(r'(<span class="text[^"]*">)83\.6(</span>)', r"\g<1>83\2\g<1>90\2", raw)
    else:
        changed = re.sub(
            r'<div class="highlightPrice[^"]*"[^>]*>.*?</div>',
            lambda match: match[0] + match[0].replace("83.6", "90"),
            raw,
            flags=re.S,
        )
    assert changed != raw
    path = tmp_path / "card.html"
    path.write_text(changed, encoding="utf-8")
    assert prices_from_tile(_extract(path))[0] is None


@pytest.mark.req("R-TAOBAO-CARD-PRICE", "R-NO-FABRICATION")
@pytest.mark.parametrize(
    ("sticky", "visible", "expected"),
    [("21", "83.6", 83.6), ("", "83.6", 83.6), ("83.6", "", None), ("83.6", "20~200", None), ("83.6", "88", 88.0)],
)
def test_card_prices_follow_the_main_panel_not_the_hidden_header(
    tmp_path: Path, sticky: str, visible: str, expected: float | None
) -> None:
    """Independently mutate the two price copies in the same captured item card."""
    head, marker, body = FIXTURE.read_text(encoding="utf-8").partition('id="tbpcDetail_SkuPanelBody"')
    assert marker and 'style="display:none;opacity:0" id="tbpcDetail_SkuPanelItemhead_fixed"' in head
    assert head.count(">83.6<") == body.count(">83.6<") == 1
    head = head.replace(">83.6<", f">{sticky}<").replace(">95<", ">150<")
    path = tmp_path / "card.html"
    path.write_text(head + marker + body.replace(">83.6<", f">{visible}<"), encoding="utf-8")
    current, old = prices_from_tile(_extract(path))
    assert current == expected
    if current is not None:
        assert old == 95.0


@pytest.mark.req("R-TAOBAO-CARD-PRICE", "R-NO-FABRICATION")
@pytest.mark.parametrize("variant", ["del", "strike", "hidden", "aria-hidden", "display-none", "hidden-amount"])
def test_card_ignores_concealed_or_struck_price_inside_the_main_panel(tmp_path: Path, variant: str) -> None:
    """An ancestor may hide or cross out the entire marked amount."""
    raw = FIXTURE.read_text(encoding="utf-8")
    if variant == "del":
        edited = re.sub(r'(<div class="highlightPrice[^"]*"[^>]*>.*?</div>)', r"<del>\1</del>", raw, flags=re.S)
    elif variant == "hidden-amount":
        edited = raw.replace(">83.6<", " hidden>83.6<")
    else:
        attrs = {
            "strike": 'style="text-decoration:line-through"',
            "hidden": "hidden",
            "aria-hidden": 'aria-hidden="true"',
            "display-none": 'style="display: none"',
        }
        edited = raw.replace('<div class="priceWrap', f'<div {attrs[variant]} class="priceWrap')
    assert edited != raw
    path = tmp_path / "card.html"
    path.write_text(edited, encoding="utf-8")
    assert prices_from_tile(_extract(path))[0] is None


@pytest.mark.req("R-TAOBAO-CARD-PRICE", "R-HEALTH-CONTRACT", "R-CACHE-VALIDATED")
async def test_card_warns_then_recovers_before_caching(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The same item must be read again until a single current CNY amount is available."""
    raw = FIXTURE.read_text(encoding="utf-8")
    path = tmp_path / "card.html"
    path.write_text(raw.replace(">83.6<", ">83.6～90<"), encoding="utf-8")
    reads = []

    async def render(url, js, **kwargs):
        # Only browser navigation is replaced: evaluate the shipped JS on the changing capture.
        assert url == PAGE_URL and js == server._CARD_EXTRACT_JS
        reads.append(url)
        return _extract(path)

    monkeypatch.setattr(server, "_cache", TTLCache(ttl_s=300))
    monkeypatch.setattr(server, "_cdp_render", render)
    uncertain = await server.taobao_card(PAGE_URL)
    assert uncertain.price_cny is None and uncertain.title == TITLE
    assert uncertain.meta.healthy is False
    assert any("price_cny" in warning for warning in uncertain.meta.warnings)
    assert len(server._cache) == 0

    path.write_text(raw.replace(">95<", "><"), encoding="utf-8")
    recovered = await server.taobao_card(PAGE_URL)
    cached = await server.taobao_card(PAGE_URL)
    assert recovered.price_cny == cached.price_cny == 83.6
    assert recovered.meta.healthy and cached.meta.healthy
    assert (recovered.tier_used, cached.tier_used) == ("cdp", "cache")
    assert reads == [PAGE_URL, PAGE_URL]
