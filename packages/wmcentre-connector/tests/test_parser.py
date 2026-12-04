"""Pure offline HTML parser and URL/currency/delivery-trap tests for WMCentre."""

from __future__ import annotations

from pathlib import Path

import pytest
from wmcentre_connector import parser

FIXTURES = Path(__file__).parent / "fixtures"


def load_html(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


# ---------------------------------------------------- hosts & identity --


@pytest.mark.req("R-WMCENTRE-CONNECTOR.hosts-identity")
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("3564688", "3564688"),
        (" 6482767 ", "6482767"),
        ("https://wmcentre.net/item/bastion-offlayn-akkaunt-steam-navsegda-6482767", "6482767"),
        ("https://www.wmcentre.net/item/6482767/", "6482767"),
        ("https://wmcentre.su/item/cyberpunk-2077-ps4-rus-p3-aktivatsiya-3564688", "3564688"),
        ("https://www.wmcentre.su:443/item/3564688", "3564688"),
        ("http://wmcentre.net:80/item/3564688", "3564688"),
        ("https://wmcentre.su/en/item/3564688", "3564688"),
        ("https://wmcentre.net/des.php?idd=6482767", "6482767"),
        ("wmcentre.su/item/6482767", "6482767"),
    ],
)
def test_extract_product_id_accepts_valid_ids_and_net_or_su_urls(raw: str, expected: str) -> None:
    assert parser.extract_product_id(raw) == expected


@pytest.mark.req("R-WMCENTRE-CONNECTOR.hosts-identity")
@pytest.mark.parametrize(
    "bad",
    [
        "",
        "   ",
        "0",
        "006482767",
        "-6482767",
        "https://example.com/item/6482767",
        "https://wmcentre.su.evil.com/item/6482767",
        "https://sub.wmcentre.su/item/6482767",
        "https://wmcentre.su@example.com/item/6482767",
        "https://user:pass@wmcentre.su/item/6482767",
        "//wmcentre.su/item/6482767",
        "file:///item/6482767",
        "https://wmcentre.su./item/6482767",
        "https://.wmcentre.su/item/6482767",
        "https://wmcentre..su/item/6482767",
        "https://wmcentre.su:8443/item/6482767",
        "https://wmcentre.su:80/item/6482767",
        "http://wmcentre.su:443/item/6482767",
        "http://wmcentre.net:8080/item/6482767",
        "https://wmcentre.su/item/6482767\r\nX: 1",
        "https://wmcentre.su/item/6482767\x00",
        "https://wmcentre.su\\@evil.com/item/6482767",
        "https://wmcentre.su/item/../6482767",
        "https://wmcentre.su/products/cyberpunk-2077",
    ],
)
def test_extract_product_id_rejects_hostile_inputs(bad: str) -> None:
    assert parser.extract_product_id(bad) is None


@pytest.mark.req("R-WMCENTRE-CONNECTOR.hosts-identity")
def test_redirect_validation_and_card_id_mismatch() -> None:
    assert (
        parser.validate_same_host_redirect("https://wmcentre.su/products/cyberpunk-2077")
        == "https://wmcentre.su/products/cyberpunk-2077"
    )
    assert parser.validate_same_host_redirect("/item/foo-123") == "https://wmcentre.su/item/foo-123"
    assert parser.validate_same_host_redirect("https://evil.com/products/x") is None
    assert parser.validate_same_host_redirect("http://wmcentre.su/products/x") is None
    assert parser.validate_same_host_redirect("https://wmcentre.su:8443/products/x") is None
    assert (
        parser.build_paged_products_url("https://wmcentre.su/products/cyberpunk-2077", 2)
        == "https://wmcentre.su/products/cyberpunk-2077-p2"
    )

    with pytest.raises(ValueError, match="card id mismatch"):
        parser.parse_card_html(load_html("card_bastion_offline_live.html"), requested_id="999111222")


# ---------------------------------------------- prices & currency truth --


@pytest.mark.req("R-WMCENTRE-CONNECTOR.prices-currency")
def test_parse_search_and_cards_rub_non_rub_oos_and_recommend_isolation() -> None:
    search = parser.parse_search_html(load_html("search_cyberpunk_live.html"), page=1)
    assert search["status"] == "ok"
    assert search["total_available"] == 94
    assert search["has_next_page"] is True
    assert len(search["items"]) == 8

    first = search["items"][0]
    assert first["product_id"] == "3564688"
    assert first["price_rub"] == 650.0
    assert first["price_native"] is None
    assert first["currency"] == "RUB"
    assert first["seller_name"] == "MegaGame"
    assert first["sales_count"] == 100
    assert first["sales_label"] == "100+"
    assert first["url"].startswith("https://wmcentre.su/item/")

    # Bastion offline card: price is 180 RUB (NOT 287 RUB from sibling .recommend tile!)
    card_off = parser.parse_card_html(load_html("card_bastion_offline_live.html"), requested_id="6482767")
    assert card_off["status"] == "ok"
    assert card_off["price_rub"] == 180.0
    assert card_off["currency"] == "RUB"
    assert card_off["in_stock"] is True
    assert card_off["sales_count"] is None  # 'менее 10' never fabricates a guess
    assert card_off["sales_label"] == "менее 10"
    assert card_off["seller_name"] == "TonySoprano"

    # Non-RUB currencies ($ / €) NEVER enter price_rub
    p_rub, p_nat, cur, old_r, _disc, warns = parser.parse_price_display("12.50 $", in_stock=True)
    assert (p_rub, p_nat, cur, old_r, warns) == (None, 12.5, "USD", None, [])
    p_rub_e, p_nat_e, cur_e, _old_e, _d_e, warns_e = parser.parse_price_display("9,90 €", in_stock=True)
    assert (p_rub_e, p_nat_e, cur_e, warns_e) == (None, 9.9, "EUR", [])

    # Out-of-stock card ignores stale hidden schema.org price and clears promo fields
    oos_html = load_html("card_bastion_offline_live.html").replace(
        "http://schema.org/InStock", "http://schema.org/OutOfStock"
    )
    card_oos = parser.parse_card_html(oos_html, requested_id="6482767")
    assert card_oos["in_stock"] is False
    assert card_oos["price_rub"] is None
    assert card_oos["price_native"] is None
    assert card_oos["old_price_rub"] is None
    assert card_oos["discount_percent"] is None

    # Empty search fixture
    empty = parser.parse_search_html(load_html("search_empty_live.html"), page=1)
    assert empty["status"] == "empty"
    assert empty["items"] == []
    assert empty["total_available"] == 0


# ----------------------------------------- delivery & edition clarity --


@pytest.mark.req("R-WMCENTRE-CONNECTOR.delivery-clarity")
def test_delivery_traps_feedback_counters_and_no_fabrication() -> None:
    card_off = parser.parse_card_html(load_html("card_bastion_offline_live.html"), requested_id="6482767")
    assert card_off["delivery_type"] == "offline_activation"

    card_ps4 = parser.parse_card_html(load_html("card_cyberpunk_ps4_live.html"), requested_id="3564688")
    assert card_ps4["delivery_type"] == "offline_activation"
    assert card_ps4["region"] is None  # (PS4/RUS) is language tag, not region
    assert card_ps4["good_feedback"] == 7
    assert card_ps4["bad_feedback"] == 0
    assert card_ps4["review_count"] == 7
    assert card_ps4["refunds_count"] == 0
    assert card_ps4["sales_count"] == 100

    assert parser.classify_delivery_type("Cyberpunk 2077 (Общий аккаунт Steam)") == "shared_account"
    assert parser.classify_delivery_type("Cyberpunk 2077 Аренда аккаунта 7 дней") == "rental"
    assert parser.classify_delivery_type("Windows 11 Pro Ключ активации") == "key"
    assert parser.classify_delivery_type("Mystery Item 123") is None


@pytest.mark.req("R-WMCENTRE-CONNECTOR.prices-currency")
def test_visible_foreign_currency_overrides_rub_meta_and_nested_promo_html() -> None:
    # P0 currency truth: visible '$' overrides conflicting <meta itemprop="priceCurrency" content="RUB">
    usd_card_html = """<!DOCTYPE html><html><body><article class="node" itemscope itemtype="http://schema.org/Product">
    <h1 itemprop="name">Cyberpunk 2077 Steam Key</h1>
    <meta itemprop="sku" content="123456">
    <meta itemprop="price" content="15">
    <meta itemprop="priceCurrency" content="RUB">
    <link itemprop="availability" href="http://schema.org/InStock">
    <div class="basket_block"><div class="price"><div class="value">15.00 $</div></div></div>
    </article></body></html>"""
    parsed_usd = parser.parse_card_html(usd_card_html, requested_id="123456")
    assert parsed_usd["price_rub"] is None
    assert parsed_usd["price_native"] == 15.0
    assert parsed_usd["currency"] == "USD"
    assert parsed_usd["old_price_rub"] is None

    # Fallback to explicit meta currency still works when visible text carries no glyph
    no_glyph_html = usd_card_html.replace("15.00 $", "1 500")
    parsed_fallback = parser.parse_card_html(no_glyph_html, requested_id="123456")
    assert parsed_fallback["price_rub"] == 1500.0
    assert parsed_fallback["currency"] == "RUB"

    # P1 nested promo HTML in search rows (both <s> before price and .old_price after price)
    promo_search_html = """<!DOCTYPE html><html><body><div class="content_views">
    <div class="row">
      <a class="name_game" href="/item/cyberpunk-key-111">Cyberpunk 2077 Steam Key</a>
      <div class="price"><s>1500 ₽</s> 990 ₽</div>
    </div>
    <div class="row">
      <a class="name_game" href="/item/cyberpunk-gift-222">Cyberpunk 2077 Steam Gift</a>
      <div class="price">990 ₽ <span class="old_price">1500 ₽</span></div>
    </div>
    </div></body></html>"""
    promo_search = parser.parse_search_html(promo_search_html, page=1)
    assert promo_search["status"] == "ok"
    assert promo_search["parser_warnings"] == []
    assert len(promo_search["items"]) == 2
    for item in promo_search["items"]:
        assert item["price_rub"] == 990.0
        assert item["old_price_rub"] == 1500.0
        assert item["discount_percent"] == 34

    # P1 nested promo HTML in card + hostile nested .fild/.product_end inside description
    promo_card_html = """<!DOCTYPE html><html><body><article class="node" itemscope itemtype="http://schema.org/Product">
    <h1 itemprop="name">Cyberpunk 2077 Steam Key</h1>
    <meta itemprop="sku" content="123456">
    <meta itemprop="priceCurrency" content="RUB">
    <link itemprop="availability" href="http://schema.org/InStock">
    <div class="fild"><div class="label">Продаж:</div><div class="value">100+</div></div>
    <div class="basket_block"><div class="price"><div class="label">цена:</div>
      <div class="value"><s>1500 ₽</s> 990 ₽</div>
    </div></div>
    <div itemprop="description">
      <div class="fild"><div class="label">Продаж:</div><div class="value">999999</div></div>
      <div class="product_end">Товар закончился</div>
      Честное описание ключа.
    </div>
    </article></body></html>"""
    parsed_promo = parser.parse_card_html(promo_card_html, requested_id="123456")
    assert parsed_promo["in_stock"] is True
    assert parsed_promo["price_rub"] == 990.0
    assert parsed_promo["old_price_rub"] == 1500.0
    assert parsed_promo["discount_percent"] == 34
    assert parsed_promo["sales_count"] == 100
    assert "Честное описание ключа." in parsed_promo["description"]

    promo_card_span = promo_card_html.replace("<s>1500 ₽</s> 990 ₽", '990 ₽ <span class="old_price">1500 ₽</span>')
    parsed_promo_span = parser.parse_card_html(promo_card_span, requested_id="123456")
    assert parsed_promo_span["price_rub"] == 990.0
    assert parsed_promo_span["old_price_rub"] == 1500.0
    assert parsed_promo_span["discount_percent"] == 34


@pytest.mark.req("R-WMCENTRE-CONNECTOR.delivery-clarity")
def test_region_exclusions_and_delivery_negations_and_description_traps() -> None:
    # Region exclusions MUST never invert to positive RU or bare GLOBAL, and (PS4/RUS) is language not region
    assert parser.extract_region("Cyberpunk 2077 (PS4/RUS) П3-Активация") is None
    assert parser.extract_region("Cyberpunk 2077 Steam Key (КРОМЕ РФ)") == "GLOBAL (excl. RU)"
    assert parser.extract_region("Cyberpunk 2077 Steam Key (кроме России)") == "GLOBAL (excl. RU)"
    assert parser.extract_region("Cyberpunk 2077 Steam Key (except RU)") == "GLOBAL (excl. RU)"
    assert parser.extract_region("Cyberpunk 2077 Steam Key GLOBAL (кроме РФ)") == "GLOBAL (excl. RU)"
    assert parser.extract_region("Cyberpunk 2077 Steam Key (кроме RU/BY)") == "GLOBAL (excl. RU/BY)"
    assert parser.extract_region("Cyberpunk 2077 Steam Key (кроме РФ/СНГ)") == "GLOBAL (excl. RU/CIS)"
    assert parser.extract_region("Cyberpunk 2077 Steam Key (кроме США)") is None
    assert parser.extract_region("Cyberpunk 2077 Steam Key EU (except US)") == "EU"

    # Negated trap phrases never cause false trap labels, while keeping 'без guard'
    assert parser.classify_delivery_type("Cyberpunk 2077 Steam Key (НЕ аренда, НЕ оффлайн, НЕ общий аккаунт)") == "key"
    assert parser.classify_delivery_type("Cyberpunk 2077 Steam Аккаунт без Guard") == "offline_activation"

    # Traps buried in description override benign title/category cues
    assert (
        parser.classify_delivery_type(
            "Cyberpunk 2077 Steam Аккаунт",
            category_path=["Игры", "Аккаунты"],
            description="Внимание! Это оффлайн активация, общий аккаунт.",
        )
        == "offline_activation"
    )
    assert (
        parser.classify_delivery_type(
            "Cyberpunk 2077 Steam Ключ",
            description="Это общий аккаунт Steam, не меняйте пароль.",
        )
        == "shared_account"
    )


@pytest.mark.req("R-WMCENTRE-CONNECTOR.hosts-identity")
def test_image_url_canonicalizes_schemeless_url() -> None:
    assert (
        parser.image_url("digiseller.mycdn.ink/imgwebp.ashx?id_d=3564688")
        == "https://digiseller.mycdn.ink/imgwebp.ashx?id_d=3564688"
    )
    assert parser.image_url("http://digiseller.mycdn.ink/imgwebp.ashx?id_d=3564688") == ""


@pytest.mark.req("R-WMCENTRE-CONNECTOR.errors-cooldown-cache-selfcheck")
def test_challenge_detection() -> None:
    assert parser.looks_like_challenge("<html><title>DDoS-Guard</title>Checking your browser</html>") is True
    res = parser.parse_search_html("<html>DDoS-Guard checking your browser</html>")
    assert res["status"] == "challenge"
