"""Pure offline parser and URL/currency/delivery-trap tests for GGSel."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
from ggsel_connector import parser

FIXTURES = Path(__file__).parent / "fixtures"


def load_json(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


# ---------------------------------------------------- hosts & identity --


@pytest.mark.req("R-GGSEL-CONNECTOR.hosts-identity")
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("3992406", "3992406"),
        (" 104192897 ", "104192897"),
        ("https://ggsel.net/catalog/product/cyberpunk-2077-vybor-izdaniia-steam-gift-avto-3992406", "3992406"),
        ("https://www.ggsel.net/catalog/product/3992406/", "3992406"),
        ("https://ggsel.net:443/catalog/product/3992406", "3992406"),
        ("http://ggsel.net:80/catalog/product/item-3992406", "3992406"),
        ("https://ggsel.net/en/catalog/product/cyberpunk-2077-select-edition-3992406", "3992406"),
        ("ggsel.net/catalog/product/3992406", "3992406"),
    ],
)
def test_extract_product_id_accepts_valid_ids_and_ggsel_urls(raw: str, expected: str) -> None:
    assert parser.extract_product_id(raw) == expected


@pytest.mark.req("R-GGSEL-CONNECTOR.hosts-identity")
@pytest.mark.parametrize(
    "bad",
    [
        "",
        "   ",
        "0",
        "003992406",
        "-3992406",
        # Fetch-only API host strictly rejected in user input
        "https://api.ggsel.com/goods/3992406",
        "https://api.ggsel.com/catalog/product/3992406",
        # Off-host / subdomain spoofing
        "https://example.com/catalog/product/3992406",
        "https://ggsel.net.evil.com/catalog/product/3992406",
        "https://sub.ggsel.net/catalog/product/3992406",
        # Userinfo / scheme-relative / non-http schemes
        "https://ggsel.net@example.com/catalog/product/3992406",
        "https://user:pass@ggsel.net/catalog/product/3992406",
        "//ggsel.net/catalog/product/3992406",
        "file:///catalog/product/3992406",
        # Malformed host dots
        "https://ggsel.net./catalog/product/3992406",
        "https://.ggsel.net/catalog/product/3992406",
        "https://ggsel..net/catalog/product/3992406",
        # Non-standard ports
        "https://ggsel.net:8443/catalog/product/3992406",
        "https://ggsel.net:80/catalog/product/3992406",
        "http://ggsel.net:443/catalog/product/3992406",
        "http://ggsel.net:8080/catalog/product/3992406",
        # Control chars, backslashes, traversal, wrong path
        "https://ggsel.net/catalog/product/3992406\r\nX: 1",
        "https://ggsel.net/catalog/product/3992406\x00",
        "https://ggsel.net\\@evil.com/catalog/product/3992406",
        "https://ggsel.net/catalog/product/../3992406",
        "https://ggsel.net/search/3992406",
    ],
)
def test_extract_product_id_rejects_hostile_and_api_host_inputs(bad: str) -> None:
    assert parser.extract_product_id(bad) is None


@pytest.mark.req("R-GGSEL-CONNECTOR.hosts-identity")
def test_card_parser_rejects_product_id_mismatch() -> None:
    payload = load_json("card_cyberpunk_live.json")
    with pytest.raises(ValueError, match="card id mismatch"):
        parser.parse_card_payload(payload, requested_id="777888999")


# ---------------------------------------------- prices & currency truth --


@pytest.mark.req("R-GGSEL-CONNECTOR.prices-currency")
def test_parse_search_and_card_rub_usd_eur_and_inactive_clearing() -> None:
    parsed = parser.parse_search_payload(load_json("search_cyberpunk_live.json"), requested_currency="RUB")
    assert parsed["total_available"] == 772
    assert len(parsed["items"]) == 5
    assert parsed["next_cursor"] is not None

    first = parsed["items"][0]
    assert first["product_id"] == "3992406"
    assert first["price_rub"] == 851.0
    assert first["price_native"] is None
    assert first["currency"] == "RUB"
    assert first["old_price_rub"] == 3770.0
    assert first["discount_percent"] == 77
    assert first["in_stock"] is True
    assert first["url"].startswith("https://ggsel.net/catalog/product/")

    # USD quote NEVER enters price_rub
    usd_card = parser.parse_card_payload(
        load_json("card_cyberpunk_live.json"), requested_id="3992406", requested_currency="USD"
    )
    assert usd_card["price_rub"] is None
    assert usd_card["price_native"] == 10.27
    assert usd_card["currency"] == "USD"
    assert usd_card["old_price_rub"] is None

    # EUR quote NEVER enters price_rub
    eur_card = parser.parse_card_payload(
        load_json("card_cyberpunk_live.json"), requested_id="3992406", requested_currency="EUR"
    )
    assert eur_card["price_rub"] is None
    assert eur_card["price_native"] == 9.46
    assert eur_card["currency"] == "EUR"

    # When RUB price is absent but USD exists, fallback keeps price_rub=None and populates price_native
    no_rub = copy.deepcopy(load_json("card_cyberpunk_live.json"))
    no_rub["data"]["price_wmr"] = 0
    no_rub["data"]["prices"]["RUB"]["basic_price"] = 0
    fallback = parser.parse_card_payload(no_rub, requested_id="3992406", requested_currency="RUB")
    assert fallback["price_rub"] is None
    assert fallback["price_native"] == 10.27
    assert fallback["currency"] == "USD"

    # Inactive/OOS card clears stale price & promo fields
    inactive = copy.deepcopy(load_json("card_cyberpunk_live.json"))
    inactive["data"]["is_active"] = False
    inactive["data"]["category"]["discount"] = 3770
    oos = parser.parse_card_payload(inactive, requested_id="3992406", requested_currency="RUB")
    assert oos["in_stock"] is False
    assert oos["price_rub"] is None
    assert oos["price_native"] is None
    assert oos["old_price_rub"] is None
    assert oos["discount_percent"] is None


# ----------------------------------------- delivery & edition clarity --


@pytest.mark.req("R-GGSEL-CONNECTOR.delivery-clarity")
def test_delivery_type_content_type_and_trap_detection() -> None:
    pop = parser.parse_search_payload(load_json("search_cyberpunk_live.json"))["items"]
    assert pop[0]["delivery_type"] == "gift"
    assert pop[0]["content_type_id"] == 48
    assert pop[1]["region"] == "GLOBAL (excl. RU/BY)"
    assert pop[2]["delivery_type"] == "key"
    assert pop[2]["content_type_id"] == 2
    assert pop[2]["instant_delivery"] is True

    # Price-asc exposes shared account & offline activation traps cleanly
    asc = parser.parse_search_payload(load_json("search_cyberpunk_asc_live.json"))["items"]
    assert asc[0]["delivery_type"] == "shared_account"
    assert asc[0]["price_rub"] == 90.0
    assert asc[3]["delivery_type"] == "offline_activation"
    assert asc[3]["content_type_id"] == 31

    # Shared-account live card verifies breadcrumbs, seller stats, and trap detection
    shared_card = parser.parse_card_payload(load_json("card_shared_account_live.json"), requested_id="104192897")
    assert shared_card["delivery_type"] == "shared_account"
    assert shared_card["rating"] == 4.9
    assert shared_card["sales_count"] == 3
    assert shared_card["category_path"] == ["Игры", "Другие игры", "Аккаунты", "Steam"]

    # Cyberpunk gift card verifies seller, feedback, and edition options
    cp_card = parser.parse_card_payload(load_json("card_cyberpunk_live.json"), requested_id="3992406")
    assert cp_card["delivery_type"] == "gift"
    assert cp_card["seller_name"] == "KEYBD"
    assert cp_card["good_feedback"] == 4428
    assert len(cp_card["edition_options"]) >= 1

    # Unknown content_type_id with generic title yields None (no fabrication)
    assert parser.classify_delivery_type("Random Digital Bundle", content_type_id=999) is None


@pytest.mark.req("R-GGSEL-CONNECTOR.delivery-clarity")
def test_region_exclusions_and_delivery_negations_and_description_traps() -> None:
    # Region exclusions MUST never invert to positive RU or bare GLOBAL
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

    # Description traps override generic content_type_id=1/2 and benign titles
    assert (
        parser.classify_delivery_type(
            "Cyberpunk 2077 Steam Аккаунт",
            content_type_id=1,
            description="Внимание! Это оффлайн активация, общий аккаунт.",
        )
        == "offline_activation"
    )
    assert (
        parser.classify_delivery_type(
            "Cyberpunk 2077 Steam Key",
            content_type_id=2,
            description="Внимание! Общий аккаунт Steam.",
        )
        == "shared_account"
    )
    assert (
        parser.classify_delivery_type(
            "Cyberpunk 2077 Steam Key",
            content_type_id=2,
            description="Это НЕ аренда и НЕ оффлайн активация.",
        )
        == "key"
    )


@pytest.mark.req("R-GGSEL-CONNECTOR.hosts-identity")
def test_image_url_canonicalizes_schemeless_url() -> None:
    assert parser.image_url("img.ggsel.net/123.jpg") == "https://img.ggsel.net/123.jpg"
    assert parser.image_url("http://img.ggsel.net/123.jpg") == ""


@pytest.mark.req("R-GGSEL-CONNECTOR.errors-cooldown-cache-selfcheck")
def test_cursor_validation_and_challenge_detection() -> None:
    assert parser.parse_cursor("[101.39, 676.39, 16152, 3992406]") == [101.39, 676.39, 16152, 3992406]
    assert parser.parse_cursor(None) is None
    for bad_cursor in (
        "",
        "not-json",
        "{}",
        "[]",
        "[true]",
        "[1,2,3,4,5,6,7,8,9]",
        "[NaN]",
        "[Infinity]",
        "[-Infinity]",
        "[101.39, NaN]",
    ):
        with pytest.raises(ValueError):
            parser.parse_cursor(bad_cursor)

    assert parser.looks_like_challenge("<html>Qrator challenge</html>") is True
    assert parser.looks_like_challenge("<html><body>OK</body></html>") is False
