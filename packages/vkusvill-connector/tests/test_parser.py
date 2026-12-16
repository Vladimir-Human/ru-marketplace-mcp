"""Offline unit tests for the pure VkusVill HTML parser against real trimmed captures."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from vkusvill_connector import parser

FIXTURES = Path(__file__).parent / "fixtures"


def load(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


# ------------------------------------------------------------ URL & slug ----


@pytest.mark.req("R-INPUT-TRUST")
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("moloko-3-49759", "moloko-3-49759"),
        ("syr-la-paulina-goyya-40-tverdyy-vesovoy-115309", "syr-la-paulina-goyya-40-tverdyy-vesovoy-115309"),
        ("https://vkusvill.ru/goods/moloko-3-49759/", "moloko-3-49759"),
        ("https://www.vkusvill.ru/goods/moloko-3-49759/", "moloko-3-49759"),
        ("vkusvill.ru/goods/yabloko-medovyy-khrust-29450/", "yabloko-medovyy-khrust-29450"),
        ("/goods/tomatnaya-pasta-56687/", "tomatnaya-pasta-56687"),
    ],
)
def test_extract_slug_accepts_valid_vkusvill_slugs_and_urls(raw: str, expected: str) -> None:
    assert parser.extract_slug(raw) == expected


@pytest.mark.req("R-INPUT-TRUST")
@pytest.mark.parametrize(
    "hostile",
    [
        "",
        "   ",
        "0",
        "49759",
        "moloko-0",
        "moloko-000",
        "khity",
        "https://vkusvill.ru/goods/khity/",
        "https://vkusvill.ru/goods/49759/",
        "../../etc/passwd",
        "moloko-3-49759?evil=1",
        "moloko-3-49759\r\nX-Injected: 1",
        "moloko-3-49759\x00",
        "https://example.com/goods/moloko-3-49759/",
        "https://vkusvill.ru@example.com/goods/moloko-3-49759/",
        "https://vkusvill.ru.evil.com/goods/moloko-3-49759/",
        "https://vkusvill.ru\\@evil.com/goods/moloko-3-49759/",
        "file:///goods/moloko-3-49759/",
        "//evil.com/goods/moloko-3-49759/",
        "javascript:alert(1)",
        "http://127.0.0.1/goods/moloko-3-49759/",
        "https://vkusvill.ru./goods/moloko-3-49759/",
        "https://evil.com:80@vkusvill.ru/goods/moloko-3-49759/",
        "https://.vkusvill.ru/goods/moloko-3-49759/",
    ],
)
def test_extract_slug_rejects_hostile_category_and_off_host_inputs(hostile: str) -> None:
    assert parser.extract_slug(hostile) is None


# ----------------------------------------------------------- search HTML ----


@pytest.mark.req("R-NO-FABRICATION")
@pytest.mark.req("R-VKUSVILL-CONNECTOR", "R-VKUSVILL-CONNECTOR.prices")
def test_parse_search_milk_extracts_real_capture_prices_weights_and_pagination() -> None:
    parsed = parser.parse_search(load("search_milk.html"), page=1)

    assert parsed["status"] == parser.ParseStatus.OK
    assert parsed["total"] == 264
    assert parsed["page_count"] == 11
    assert parsed["has_next_page"] is True
    assert len(parsed["items"]) == 3

    first = parsed["items"][0]
    assert first["product_id"] == "49759"
    assert first["slug"] == "moloko-3-49759"
    assert first["title"] == "Молоко 3,2% с крышкой,1 л"
    assert first["price_rub"] == 115.0
    assert first["wholesale_price_rub"] is None
    assert first["card_price_rub"] is None
    assert first["old_price_rub"] is None
    assert first["price_unit"] == "шт"
    assert first["weight_text"] == "1 л"
    assert first["volume_ml"] == 1000.0
    assert first["weight_g"] is None
    assert first["unit_price_rub"] == 115.0
    assert first["unit_price_unit"] == "л"
    assert first["is_weighted"] is False
    assert first["in_stock"] is True
    assert first["rating"] == 4.8
    assert first["url"] == "https://vkusvill.ru/goods/moloko-3-49759/"
    assert first["image"].startswith("https://img.vkusvill.ru/")


@pytest.mark.req("R-NO-FABRICATION")
@pytest.mark.req("R-VKUSVILL-CONNECTOR", "R-VKUSVILL-CONNECTOR.weighted")
def test_parse_search_weighted_and_variable_weight_cheese_never_mixes_per_kg_into_piece_price() -> None:
    """Real cheese capture has loose /кг items, variable-weight ~100g/~370g pieces, and a lazy skeleton."""
    html = load("search_weighted_cheese.html")
    assert "ProductCardLazyView" in html  # guard the real skeleton trap is in the fixture

    parsed = parser.parse_search(html, page=1)

    assert parsed["status"] == parser.ParseStatus.OK
    assert parsed["total"] == 789
    # 3 real items, 1 lazy skeleton dropped
    assert len(parsed["items"]) == 3

    loose, la_paulina, mologa = parsed["items"]
    assert loose["product_id"] == "89924"
    assert loose["price_rub"] == 1070.0
    assert loose["price_unit"] == "кг"
    assert loose["unit_price_rub"] == 1070.0
    assert loose["unit_price_unit"] == "кг"
    assert loose["is_weighted"] is True

    # Hidden datalayer carries 3409 (per kg), but displayed piece price is 340.90 руб/шт!
    assert la_paulina["product_id"] == "115309"
    assert la_paulina["price_rub"] == 340.9
    assert la_paulina["price_unit"] == "шт"
    assert la_paulina["unit_price_rub"] == 3409.0
    assert la_paulina["unit_price_unit"] == "кг"
    assert la_paulina["weight_g"] == 100.0
    assert la_paulina["is_weighted"] is True

    assert mologa["product_id"] == "239"
    assert mologa["price_rub"] == 461.39
    assert mologa["price_unit"] == "шт"
    assert mologa["unit_price_rub"] == 1247.0
    assert mologa["unit_price_unit"] == "кг"
    assert mologa["weight_g"] == 370.0
    assert mologa["is_weighted"] is True


@pytest.mark.req("R-NO-FABRICATION")
@pytest.mark.req("R-VKUSVILL-CONNECTOR", "R-VKUSVILL-CONNECTOR.prices")
def test_parse_search_discounts_separates_orange_bulk_from_regular_and_red_clearance() -> None:
    """Orange multi-buy (ОЦ) stays in wholesale_price_rub; red clearance (ИКЦ) sets price_rub + old_price_rub."""
    parsed = parser.parse_search(load("search_discounts.html"), page=1)

    assert parsed["status"] == parser.ParseStatus.OK
    assert len(parsed["items"]) == 3
    persimmon, mozzarella, paste = parsed["items"]

    # Orange bulk per kg: 'При покупке от 0.7 кг по 06.12' -> regular 230, wholesale 196, old None!
    assert persimmon["product_id"] == "738"
    assert persimmon["price_rub"] == 230.0
    assert persimmon["wholesale_price_rub"] == 196.0
    assert "0.7 кг" in persimmon["wholesale_condition"]
    assert persimmon["old_price_rub"] is None
    assert persimmon["price_unit"] == "кг"
    assert persimmon["unit_price_rub"] == 230.0
    assert persimmon["unit_price_unit"] == "кг"

    # Orange bulk per piece: 'При покупке от 2 шт по 06.12' -> regular 82, wholesale 72, old None!
    assert mozzarella["product_id"] == "92177"
    assert mozzarella["price_rub"] == 82.0
    assert mozzarella["wholesale_price_rub"] == 72.0
    assert "от 2 шт" in mozzarella["wholesale_condition"]
    assert mozzarella["old_price_rub"] is None
    assert mozzarella["weight_g"] == 20.0
    assert mozzarella["unit_price_rub"] == 4100.0
    assert mozzarella["unit_price_unit"] == "кг"

    # Red unconditional clearance: 'Исчезающий вид' -> regular 66, old 110, wholesale None!
    assert paste["product_id"] == "56687"
    assert paste["price_rub"] == 66.0
    assert paste["old_price_rub"] == 110.0
    assert paste["wholesale_price_rub"] is None
    assert paste["promo_notice"] == "Исчезающий вид"
    assert paste["weight_g"] == 140.0


@pytest.mark.req("R-NO-FABRICATION")
@pytest.mark.req("R-VKUSVILL-CONNECTOR", "R-VKUSVILL-CONNECTOR.prices")
def test_conditional_card_or_green_tag_never_promotes_to_price_rub() -> None:
    """Green-tag / loyalty card / Favorite product prices stay in card_price_rub, never price_rub."""
    block_with_regular = (
        '<div class="ProductCard__priceBlock">'
        '<div class="ProductCard__price">'
        '<span class="Price Price--label">89<span class="Currency">руб</span>/шт</span>'
        '<span class="Price _last">115<span class="Currency">руб</span></span>'
        "</div>"
        '<div class="ProductCard__notice">Зелёный ценник -40%</div>'
        "</div>"
    )
    res = parser._extract_price_roles(block_with_regular, is_green_attr="Y")
    assert res["price_rub"] == 115.0
    assert res["card_price_rub"] == 89.0
    assert res["old_price_rub"] is None

    # Without an unconditional _last price, price_rub stays None (never 89, never 0).
    block_card_only = (
        '<div class="ProductCard__priceBlock">'
        '<div class="ProductCard__price">'
        '<span class="Price Price--label">89<span class="Currency">руб</span>/шт</span>'
        "</div>"
        '<div class="ProductCard__notice">Любимый продукт -20%</div>'
        "</div>"
    )
    res_only = parser._extract_price_roles(block_card_only)
    assert res_only["price_rub"] is None
    assert res_only["card_price_rub"] == 89.0


@pytest.mark.req("R-NO-FABRICATION")
@pytest.mark.req("R-VKUSVILL-CONNECTOR", "R-VKUSVILL-CONNECTOR.weighted")
def test_deli_per_100g_pricing_is_never_disguised_as_whole_package() -> None:
    """Per-100g deli pricing keeps price_unit='100 г', marks is_weighted=True, and computes per-kg unit_price_rub."""
    html = load("search_milk.html").replace(
        '<span class="Currency__text">руб</span></span>/шт',
        '<span class="Currency__text">руб</span></span>/100 г',
        1,
    )
    parsed = parser.parse_search(html, page=1)
    first = parsed["items"][0]
    assert first["price_rub"] == 115.0
    assert first["price_unit"] == "100 г"
    assert first["is_weighted"] is True
    assert first["unit_price_rub"] == 1150.0
    assert first["unit_price_unit"] == "кг"


@pytest.mark.req("R-NO-FABRICATION")
@pytest.mark.req("R-VKUSVILL-CONNECTOR", "R-VKUSVILL-CONNECTOR.empty")
def test_parse_search_empty_capture_returns_healthy_empty() -> None:
    parsed = parser.parse_search(load("search_empty.html"), page=1)
    assert parsed["status"] == parser.ParseStatus.EMPTY
    assert parsed["items"] == []
    assert parsed["total"] == 0
    assert parsed["has_next_page"] is False


@pytest.mark.req("R-NO-FABRICATION")
@pytest.mark.parametrize("bad_price", ["0", "-115", "от 5 751 руб/мес", "1 999 2 999", ""])
def test_parse_search_missing_zero_or_decoy_price_is_none_never_zero(bad_price: str) -> None:
    html = load("search_milk.html").replace("115&thinsp;", f"{bad_price}&thinsp;", 1)
    parsed = parser.parse_search(html, page=1)
    first = parsed["items"][0]
    assert first["price_rub"] is None
    assert first["price_rub"] != 0


# ------------------------------------------------------------- card HTML ----


@pytest.mark.req("R-NO-FABRICATION")
@pytest.mark.req("R-VKUSVILL-CONNECTOR", "R-VKUSVILL-CONNECTOR.prices")
def test_parse_card_milk_extracts_scoped_fields_kbju_and_ignores_recommendations() -> None:
    html = load("card_milk.html")
    assert "VV26_ProductRecomSlider" in html  # guard trailing carousel decoy is present

    parsed = parser.parse_card(html, slug="moloko-3-49759")

    assert parsed["status"] == parser.ParseStatus.OK
    assert parsed["product_id"] == "49759"
    assert parsed["slug"] == "moloko-3-49759"
    assert parsed["title"] == "Молоко 3,2% с крышкой,1 л"
    assert parsed["brand"] == "ВкусВилл"
    assert parsed["category"] == "Молоко, сливки, сгущёнка"
    assert parsed["price_rub"] == 115.0
    assert parsed["wholesale_price_rub"] is None
    assert parsed["card_price_rub"] is None
    assert parsed["old_price_rub"] is None
    assert parsed["price_unit"] == "шт"
    assert parsed["weight_text"] == "1 л"
    assert parsed["volume_ml"] == 1000.0
    assert parsed["unit_price_rub"] == 115.0
    assert parsed["unit_price_unit"] == "л"
    assert parsed["is_weighted"] is False
    assert parsed["in_stock"] is True
    assert parsed["rating"] == 4.8
    assert parsed["review_count"] == 11754
    assert parsed["kcal_100g"] == 59.6
    assert parsed["proteins_100g"] == 3.0
    assert parsed["fats_100g"] == 3.2
    assert parsed["carbs_100g"] == 4.7
    assert "Молоко цельное" in parsed["composition"]
    assert "12 Суток" in parsed["shelf_life"]
    assert parsed["url"] == "https://vkusvill.ru/goods/moloko-3-49759/"
    assert parsed["image"].startswith("https://img.vkusvill.ru/")


@pytest.mark.req("R-NO-FABRICATION")
@pytest.mark.req("R-VKUSVILL-CONNECTOR", "R-VKUSVILL-CONNECTOR.weighted")
def test_parse_card_variable_weight_cheese_ignores_jsonld_per_kg_price() -> None:
    html = load("card_cheese_varwt.html")
    assert '"price": 3409' in html  # guard real JSON-LD per-kg trap is in fixture

    parsed = parser.parse_card(html, slug="syr-la-paulina-goyya-40-tverdyy-vesovoy-115309")

    assert parsed["status"] == parser.ParseStatus.OK
    assert parsed["product_id"] == "115309"
    assert parsed["price_rub"] == 340.9
    assert parsed["price_unit"] == "шт"
    assert parsed["unit_price_rub"] == 3409.0
    assert parsed["unit_price_unit"] == "кг"
    assert parsed["weight_text"] == "~100 г"
    assert parsed["weight_g"] == 100.0
    assert parsed["is_weighted"] is True
    assert parsed["proteins_100g"] == 31.0
    assert parsed["fats_100g"] == 28.0


@pytest.mark.req("R-NO-FABRICATION")
@pytest.mark.req("R-VKUSVILL-CONNECTOR", "R-VKUSVILL-CONNECTOR.prices")
def test_parse_card_orange_bulk_ignores_jsonld_bulk_price() -> None:
    html = load("card_orange_bulk.html")
    assert '"price": 72' in html  # guard real JSON-LD multi-buy trap is in fixture

    parsed = parser.parse_card(html, slug="syr-khrustyashchaya-motsarella-92177")

    assert parsed["status"] == parser.ParseStatus.OK
    assert parsed["product_id"] == "92177"
    assert parsed["price_rub"] == 82.0
    assert parsed["wholesale_price_rub"] == 72.0
    assert "от 2 шт" in parsed["wholesale_condition"]
    assert parsed["old_price_rub"] is None
    assert parsed["weight_g"] == 20.0
    assert parsed["unit_price_rub"] == 4100.0
    assert parsed["unit_price_unit"] == "кг"


@pytest.mark.req("R-DRIFT")
def test_looks_like_captcha_flags_qrator_wall_but_never_healthy_pages() -> None:
    assert parser.looks_like_captcha('<html><script src="/__qrator/qauth_utm_v2d.js"></script></html>') is True
    assert parser.looks_like_captcha(load("search_milk.html")) is False
    assert parser.looks_like_captcha(load("card_milk.html")) is False
    assert parser.looks_like_captcha(load("search_empty.html")) is False
    assert (
        parser.parse_search("<html><body>Hello world</body></html>")["status"] == parser.ParseStatus.NO_PRODUCTS_FOUND
    )
    assert parser.parse_card("<html><body>Hello world</body></html>")["status"] == parser.ParseStatus.EMPTY_CARD


@pytest.mark.req("R-NO-FABRICATION")
@pytest.mark.req("R-VKUSVILL-CONNECTOR", "R-VKUSVILL-CONNECTOR.prices")
def test_parse_card_honors_cart_button_data_is_green_and_log_price_name() -> None:
    """Card CartButton data-is-green / data-log-price-name isolate conditional prices even without a notice div."""
    base = load("card_milk.html")
    assert 'data-is-green=""' in base and 'data-log-price-name=""' in base

    green_html = base.replace('data-is-green=""', 'data-is-green="Y"', 1)
    green = parser.parse_card(green_html, slug="moloko-3-49759")
    assert green["price_rub"] is None
    assert green["card_price_rub"] == 115.0
    assert green["wholesale_price_rub"] is None

    bulk_html = base.replace('data-log-price-name=""', 'data-log-price-name="ОЦ,#FF6E00"', 1)
    bulk = parser.parse_card(bulk_html, slug="moloko-3-49759")
    assert bulk["price_rub"] is None
    assert bulk["wholesale_price_rub"] == 115.0
    assert bulk["card_price_rub"] is None


@pytest.mark.req("R-NO-FABRICATION")
@pytest.mark.req("R-VKUSVILL-CONNECTOR", "R-VKUSVILL-CONNECTOR.prices")
def test_out_of_stock_clears_all_prices_on_search_and_card() -> None:
    """Out-of-stock (in_stock=False) listings never retain stale price_rub or unit_price_rub."""
    oos_search_html = load("search_milk.html").replace("В корзину", "Нет в наличии", 1)
    s_parsed = parser.parse_search(oos_search_html, page=1)
    first = s_parsed["items"][0]
    assert first["in_stock"] is False
    assert first["price_rub"] is None
    assert first["wholesale_price_rub"] is None
    assert first["card_price_rub"] is None
    assert first["old_price_rub"] is None
    assert first["unit_price_rub"] is None
    assert first["unit_price_unit"] == ""
    # Second item remains in stock with its real price intact.
    assert s_parsed["items"][1]["in_stock"] is True
    assert s_parsed["items"][1]["price_rub"] is not None

    oos_card_html = load("card_milk.html").replace("https://schema.org/InStock", "https://schema.org/OutOfStock", 1)
    c_parsed = parser.parse_card(oos_card_html, slug="moloko-3-49759")
    assert c_parsed["in_stock"] is False
    assert c_parsed["price_rub"] is None
    assert c_parsed["wholesale_price_rub"] is None
    assert c_parsed["card_price_rub"] is None
    assert c_parsed["old_price_rub"] is None
    assert c_parsed["unit_price_rub"] is None
    assert c_parsed["unit_price_unit"] == ""


@pytest.mark.req("R-NO-FABRICATION")
@pytest.mark.req("R-VKUSVILL-CONNECTOR", "R-VKUSVILL-CONNECTOR.prices")
@pytest.mark.parametrize(
    ("fixture", "unavailable", "everyday"),
    [
        ("card_milk.html", "Нет в наличии", 115.0),
        ("card_cheese_varwt.html", "Временно отсутствует", 340.9),
        ("card_orange_bulk.html", "Раскупили", 82.0),
    ],
)
def test_main_cart_unavailable_beats_stale_schema(fixture: str, unavailable: str, everyday: float) -> None:
    """Mutate only the main cart label, not a second recommended product or the JSON-LD."""
    html = load(fixture)
    assert "https://schema.org/InStock" in html
    assert parser.parse_card(html)["price_rub"] == everyday
    conflict = html.replace("В корзину", unavailable, 1)
    parsed = parser.parse_card(conflict)
    assert parsed["in_stock"] is False
    assert parsed["availability"] == "Нет в наличии"
    assert all(
        parsed[key] is None
        for key in ("price_rub", "unit_price_rub", "wholesale_price_rub", "card_price_rub", "old_price_rub")
    )
    assert parsed["unit_price_unit"] == ""
    if fixture == "card_cheese_varwt.html":
        assert parsed["is_weighted"] is True and parsed["weight_g"] == 100.0


@pytest.mark.req("R-VKUSVILL-CONNECTOR", "R-VKUSVILL-CONNECTOR.prices")
@pytest.mark.req("R-NO-FABRICATION")
@pytest.mark.parametrize("fixture", ["card_milk.html", "card_orange_bulk.html"])
@pytest.mark.parametrize("stale", [True, False])
def test_unavailable_label_replacing_the_cart_button(fixture: str, stale: bool) -> None:
    """Replace the main purchase button entirely, not just its text."""
    html = load(fixture)
    if not stale:
        html = html.replace("https://schema.org/InStock", "", 1)
    label = '<div class="Product__availability">Нет&nbsp;<span>в наличии</span></div>'
    mutated, count = re.subn(
        r'<button\b[^>]*class="[^"]*CartButton__content--add[^"]*"[^>]*>.*?</button>',
        label,
        html,
        count=1,
        flags=re.S,
    )
    assert count == 1
    card = parser.parse_card(mutated)
    assert card["in_stock"] is False and card["stock_conflict"] is stale
    assert all(
        card[key] is None
        for key in ("price_rub", "unit_price_rub", "wholesale_price_rub", "card_price_rub", "old_price_rub")
    )
    for decoy in ("hidden", 'aria-hidden="true"', 'data-product-id="999999"'):
        masked = parser.parse_card(mutated.replace(label, label.replace("<div ", f"<div {decoy} "), 1))
        assert masked["in_stock"] is (True if stale else None) and not masked["stock_conflict"]


@pytest.mark.req("R-VKUSVILL-CONNECTOR", "R-VKUSVILL-CONNECTOR.prices")
def test_only_current_cart_can_override_positive_schema() -> None:
    html = load("card_milk.html")
    # The capture includes the slider name in its initial provenance comment.
    main, separator, recommended = html.rpartition("VV26_ProductRecomSlider")
    assert main.count("В корзину") == recommended.count("В корзину") == 1
    conflict = main.replace("В корзину", "Товар закончился", 1)
    controls = [
        main + separator + recommended.replace("В корзину", "Товар закончился"),
        html.replace("</h1>", "</h1><p>Нет в наличии</p>", 1),
        html.replace("Выбрать адрес", "Нет в наличии"),
        html.replace("Выбрать магазин", "Нет в наличии"),
        conflict.replace("Товар закончился", "<section hidden>Товар закончился</section>") + separator + recommended,
        conflict.replace('data-product-id="49759"', 'data-product-id="49753"') + separator + recommended,
        conflict.replace("ProductLkBtns _detail", "ProductLkBtns _detail hidden") + separator + recommended,
        conflict.replace('class="CartButton _green _basket', 'aria-hidden="true" class="CartButton _green _basket')
        + separator
        + recommended,
    ]
    for control in controls:
        assert control != html
        card = parser.parse_card(control)
        assert card["in_stock"] is True and card["price_rub"] == 115.0
    assert parser.parse_card(conflict + separator + recommended)["in_stock"] is False
    weighted = load("card_cheese_varwt.html")
    tooltip = weighted.replace("Весовой товар", "Товар закончился", 1)
    assert tooltip != weighted
    cheese = parser.parse_card(tooltip)
    assert cheese["in_stock"] is True and cheese["price_rub"] == 340.9


@pytest.mark.req("R-VKUSVILL-CONNECTOR", "R-VKUSVILL-CONNECTOR.isolation")
@pytest.mark.parametrize("unproven_url", ["https://example.invalid/goods/foreign-999999/", "foreign-999999"])
def test_card_identity_uses_product_id_not_slug_spelling_or_unproven_sku(unproven_url: str) -> None:
    html = load("card_milk.html")
    alias = parser.parse_card(html, slug="alternate-name-49759")
    assert alias["status"] == parser.ParseStatus.OK
    assert (alias["product_id"], alias["price_rub"]) == ("49759", 115.0)

    # No main div ID or same-source Product URL: preserve the existing card fallback.
    unknown = (
        html.replace('data-xmlid="49759"', "data-other-xmlid='987654'")
        .replace('data-id="49759"', "data-other-id='987654'")
        .replace('"sku": 49759', '"sku": 999999')
        .replace(
            '"url": "https://vkusvill.ru/goods/moloko-3-49759/"',
            f'"url": "{unproven_url}"',
        )
    )
    parsed = parser.parse_card(unknown, slug="moloko-3-49759")
    assert parsed["status"] == parser.ParseStatus.OK
    assert (parsed["product_id"], parsed["price_rub"]) == ("999999", 115.0)


@pytest.mark.req("R-VKUSVILL-CONNECTOR", "R-VKUSVILL-CONNECTOR.isolation")
def test_card_identity_can_use_scoped_markup_or_same_source_product_url() -> None:
    html = load("card_orange_bulk.html")
    inert_url = html.replace(
        '"url": "https://vkusvill.ru/goods/syr-khrustyashchaya-motsarella-92177/"',
        '"url": "https://example.invalid/goods/syr-khrustyashchaya-motsarella-92177/"',
    )
    assert inert_url != html
    markup_only = parser.parse_card(inert_url, slug="moloko-3-49759")
    assert markup_only == {"status": "mismatched_card"}

    url_only = (
        html.replace('data-xmlid="92177"', "").replace('data-id="92177"', "").replace('"sku": 92177', '"sku": 49759')
    )
    assert url_only != html
    assert parser.parse_card(url_only, slug="moloko-3-49759") == {"status": "mismatched_card"}


@pytest.mark.req("R-VKUSVILL-CONNECTOR", "R-VKUSVILL-CONNECTOR.prices")
def test_missing_schema_uses_the_product_control_not_adjacent_text() -> None:
    html = load("card_milk.html").replace("https://schema.org/InStock", "", 1)
    available = html.replace("</h1>", "</h1><p>Нет в наличии</p>", 1)
    assert available != html
    card = parser.parse_card(available)
    assert card["in_stock"] is True and card["price_rub"] == 115.0

    unavailable = html.replace("В корзину", "Нет&nbsp;в наличии", 1)
    oos = parser.parse_card(unavailable)
    assert oos["in_stock"] is False and oos["price_rub"] is None
    assert not oos["stock_conflict"]


@pytest.mark.req("R-NO-FABRICATION")
def test_parse_card_flattens_drifted_jsonld_containers_without_repr_leak() -> None:
    """Drifted JSON-LD lists/dicts flatten cleanly via R.flatten_text and never leak Python repr()."""
    drifted = (
        '<script type="application/ld+json">'
        '{"@type":"Product","name":["Молоко","alt"],"brand":{"name":["ВкусВилл"]},'
        '"description":{"text":"Натуральное молоко"},'
        '"image":{"@type":"ImageObject","url":"https://img.vkusvill.ru/pim/a.jpg"},'
        '"additionalProperty":[{"name":["Состав"],"value":["Молоко цельное"]}]}'
        "</script>"
    )
    parsed = parser.parse_card(drifted, slug="moloko-3-49759")
    assert parsed["status"] == parser.ParseStatus.OK
    assert parsed["title"] == "Молоко"
    assert parsed["brand"] == "ВкусВилл"
    assert parsed["description"] == "Натуральное молоко"
    assert parsed["composition"] == "Молоко цельное"
    assert parsed["image"] == "https://img.vkusvill.ru/pim/a.jpg"

    empty_nested = (
        '<script type="application/ld+json">'
        '{"@type":"Product","name":{"nested":{"x":1}},"brand":{"name":{}},"description":[{}]}'
        "</script>"
    )
    parsed2 = parser.parse_card(empty_nested, slug="moloko-3-49759")
    assert parsed2["title"] == ""
    assert parsed2["brand"] == ""
    assert parsed2["description"] == ""


@pytest.mark.req("R-NO-FABRICATION")
def test_parser_resists_malformed_jsonld_nested_html_and_unclosed_scripts() -> None:
    broken = '<script type="application/ld+json">{bad json</script><script type="application/ld+json">[]</script>'
    assert parser.parse_card(broken)["status"] == parser.ParseStatus.EMPTY_CARD
    unclosed = '<script type="application/ld+json">' * 2000
    assert parser.parse_card(unclosed)["status"] == parser.ParseStatus.EMPTY_CARD
    deep = "<div>" * 250 + "hello" + "</div>" * 250
    assert parser.parse_search(deep)["status"] == parser.ParseStatus.NO_PRODUCTS_FOUND
    assert parser.parse_weight_volume("9" * 5000 + " г") == (None, None)
    assert parser._coerce_macro("9" * 5000) is None


@pytest.mark.req("R-VKUSVILL-CONNECTOR.prices", "R-NO-FABRICATION")
def test_unavailable_label_survives_unclosed_inline_tag_and_direct_detail_placement() -> None:
    """Unclosed inner tag in cart button or Product__availability replacing CartButton still clears prices."""
    html = load("card_milk.html")
    # 1) Unclosed <span> inside CartButton__content--add must not block </button> detection.
    unclosed = html.replace("В корзину", "<span>Нет в наличии", 1)
    assert unclosed != html
    parsed_unclosed = parser.parse_card(unclosed)
    assert parsed_unclosed["in_stock"] is False and parsed_unclosed["stock_conflict"] is True
    assert parsed_unclosed["price_rub"] is None

    # 2) Product__availability directly under ProductLkBtns _detail (without CartButton wrapper).
    detail_m = re.search(r'<div\b[^>]*class="[^"]*ProductLkBtns[^"]*_detail[^"]*"[^>]*>', html, re.I)
    assert detail_m is not None
    detail_blk = parser._extract_balanced_div(html, detail_m.start())
    assert detail_blk is not None
    replaced = html.replace(
        detail_blk,
        '<div class="ProductLkBtns _detail"><div class="Product__availability">Нет в наличии</div></div>',
        1,
    )
    parsed_direct = parser.parse_card(replaced)
    assert parsed_direct["in_stock"] is False and parsed_direct["stock_conflict"] is True
    assert parsed_direct["price_rub"] is None

    hidden_direct = replaced.replace(
        '<div class="Product__availability">',
        '<div class="Product__availability" hidden>',
        1,
    )
    parsed_hidden = parser.parse_card(hidden_direct)
    assert parsed_hidden["in_stock"] is True and parsed_hidden["price_rub"] == 115.0


@pytest.mark.req("R-VKUSVILL-CONNECTOR.isolation")
@pytest.mark.parametrize("conflict", ["data-id", "jsonld-url"])
def test_card_identity_rejects_conflicting_body_ids(conflict: str) -> None:
    """Conflicting data-xmlid / data-id / same-source JSON-LD URL must yield MISMATCHED_CARD."""
    html = load("card_milk.html")
    if conflict == "data-id":
        mutated = html.replace('data-id="49759"', 'data-id="92177"', 1)
    else:
        mutated = html.replace(
            '"url": "https://vkusvill.ru/goods/moloko-3-49759/"',
            '"url": "https://vkusvill.ru/goods/other-92177/"',
            1,
        )
    assert mutated != html
    assert parser.parse_card(mutated, slug="moloko-3-49759") == {"status": parser.ParseStatus.MISMATCHED_CARD}
    assert parser.parse_card(mutated) == {"status": parser.ParseStatus.MISMATCHED_CARD}
