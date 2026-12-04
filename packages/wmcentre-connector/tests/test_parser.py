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
    assert card_ps4["region"] == "RU"
    assert card_ps4["good_feedback"] == 7
    assert card_ps4["bad_feedback"] == 0
    assert card_ps4["review_count"] == 7
    assert card_ps4["refunds_count"] == 0
    assert card_ps4["sales_count"] == 100

    assert parser.classify_delivery_type("Cyberpunk 2077 (Общий аккаунт Steam)") == "shared_account"
    assert parser.classify_delivery_type("Cyberpunk 2077 Аренда аккаунта 7 дней") == "rental"
    assert parser.classify_delivery_type("Windows 11 Pro Ключ активации") == "key"
    assert parser.classify_delivery_type("Mystery Item 123") is None


@pytest.mark.req("R-WMCENTRE-CONNECTOR.errors-cooldown-cache-selfcheck")
def test_challenge_detection() -> None:
    assert parser.looks_like_challenge("<html><title>DDoS-Guard</title>Checking your browser</html>") is True
    res = parser.parse_search_html("<html>DDoS-Guard checking your browser</html>")
    assert res["status"] == "challenge"
