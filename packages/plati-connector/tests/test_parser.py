"""Pure offline parser and URL/currency/delivery-trap tests for Plati.market."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
from plati_connector import parser

FIXTURES = Path(__file__).parent / "fixtures"


def load_json(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


# ---------------------------------------------------- hosts & identity --


@pytest.mark.req("R-PLATI-CONNECTOR.hosts-identity")
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("4758641", "4758641"),
        ("  3961593 ", "3961593"),
        ("https://plati.market/itm/cyberpunk-2077-steam/4758641", "4758641"),
        ("https://www.plati.market/itm/4758641/", "4758641"),
        ("https://plati.market:443/itm/4758641", "4758641"),
        ("http://plati.ru:80/itm/steam-wallet/3961593", "3961593"),
        ("https://plati.ru/itm/3961593", "3961593"),
        ("https://www.plati.ru/asp/pay.asp?id_d=3961593", "3961593"),
        ("plati.market/itm/cyberpunk/4758641", "4758641"),
        ("plati.ru/itm/4758641", "4758641"),
    ],
)
def test_extract_product_id_accepts_valid_ids_and_plati_urls(raw: str, expected: str) -> None:
    assert parser.extract_product_id(raw) == expected


@pytest.mark.req("R-PLATI-CONNECTOR.hosts-identity")
@pytest.mark.parametrize(
    "bad",
    [
        "",
        "   ",
        "0",
        "004758641",
        "-4758641",
        "abc",
        # Fetch-only API host strictly rejected in user input
        "https://api.digiseller.com/api/products/4758641/data",
        "https://api.digiseller.com/itm/4758641",
        # Off-host / subdomain spoofing
        "https://example.com/itm/4758641",
        "https://plati.market.evil.com/itm/4758641",
        "https://sub.plati.market/itm/4758641",
        # Userinfo / scheme-relative / non-http schemes
        "https://plati.market@example.com/itm/4758641",
        "https://user:pass@plati.market/itm/4758641",
        "//plati.market/itm/4758641",
        "file:///itm/4758641",
        "javascript:alert(1)",
        # Malformed host dots (leading, trailing, double)
        "https://plati.market./itm/4758641",
        "https://.plati.market/itm/4758641",
        "https://plati..market/itm/4758641",
        # Non-standard ports
        "https://plati.market:8443/itm/4758641",
        "https://plati.market:80/itm/4758641",
        "http://plati.market:443/itm/4758641",
        "http://plati.market:8080/itm/4758641",
        # Control chars, backslashes, traversal
        "https://plati.market/itm/4758641\r\nX-Injected: 1",
        "https://plati.market/itm/4758641\x00",
        "https://plati.market\\@evil.com/itm/4758641",
        "https://plati.market/itm/../4758641",
        "https://plati.market/search/4758641",
    ],
)
def test_extract_product_id_rejects_hostile_and_api_host_inputs(bad: str) -> None:
    assert parser.extract_product_id(bad) is None


@pytest.mark.req("R-PLATI-CONNECTOR.hosts-identity")
def test_card_parser_rejects_product_id_mismatch() -> None:
    payload = load_json("card_cyberpunk_rub_live.json")
    with pytest.raises(ValueError, match="card id mismatch"):
        parser.parse_card_payload(payload, requested_id="999111222")


# ---------------------------------------------- prices & currency truth --


@pytest.mark.req("R-PLATI-CONNECTOR.prices-currency")
def test_parse_search_cyberpunk_rub_fixture() -> None:
    parsed = parser.parse_search_payload(load_json("search_cyberpunk_live.json"))
    assert parsed["total_available"] == 668
    assert parsed["has_next_page"] is True
    assert len(parsed["items"]) == 5

    first = parsed["items"][0]
    assert first["product_id"] == "4758641"
    assert first["price_rub"] == 799.0
    assert first["price_native"] is None
    assert first["currency"] == "RUB"
    assert first["in_stock"] is True
    assert first["sales_count"] == 900
    assert first["seller_name"] == "LegitMarket"
    assert first["url"].startswith("https://plati.market/itm/")


@pytest.mark.req("R-PLATI-CONNECTOR.prices-currency")
def test_card_usd_quote_never_leaks_into_price_rub() -> None:
    parsed = parser.parse_card_payload(load_json("card_cyberpunk_usd_live.json"), requested_id="4758641")
    assert parsed["status"] == "ok"
    assert parsed["price_rub"] is None
    assert parsed["price_native"] == 9.65
    assert parsed["currency"] == "USD"
    assert parsed["old_price_rub"] is None
    assert parsed["in_stock"] is True


@pytest.mark.req("R-PLATI-CONNECTOR.prices-currency")
def test_card_string_typed_unit_topup_parses_cleanly() -> None:
    parsed = parser.parse_card_payload(load_json("card_steam_topup_live.json"), requested_id="3961593")
    assert parsed["status"] == "ok"
    assert parsed["product_id"] == "3961593"
    assert parsed["price_rub"] == 21.4
    assert parsed["price_native"] is None
    assert parsed["currency"] == "RUB"
    assert parsed["in_stock"] is True
    assert parsed["seller_name"] == "Igromagaz"
    assert parsed["good_feedback"] == 56930
    assert parsed["bad_feedback"] == 1
    assert "20 рублей = 21.4 RUB" in parsed["unit_desc"]


@pytest.mark.req("R-PLATI-CONNECTOR.prices-currency")
def test_oos_clears_stale_price_and_promo_fields_and_zero_price_is_none() -> None:
    card = copy.deepcopy(load_json("card_cyberpunk_rub_live.json"))
    card["product"]["is_available"] = 0
    card["product"]["price"] = 799.0
    card["product"]["price_before_discount"] = 1299.0
    card["product"]["discount_percent"] = 38
    parsed = parser.parse_card_payload(card, requested_id="4758641")
    assert parsed["in_stock"] is False
    assert parsed["price_rub"] is None
    assert parsed["price_native"] is None
    assert parsed["old_price_rub"] is None
    assert parsed["discount_percent"] is None

    # Zero/negative prices always yield None, never 0
    for bad_price in (0, 0.0, -50, "0", None):
        p_rub, p_nat, _cur, old_r, disc, _w = parser.resolve_prices(bad_price, raw_currency="RUB", in_stock=True)
        assert p_rub is None and p_nat is None and old_r is None and disc is None

    # Active RUB promotion computes old_price_rub & discount_percent
    p_rub, p_nat, cur, old_r, disc, warns = parser.resolve_prices(
        799.0, raw_old_price=999.0, raw_discount_percent=20, raw_currency="RUR", in_stock=True
    )
    assert (p_rub, p_nat, cur, old_r, disc, warns) == (799.0, None, "RUB", 999.0, 20, [])

    # Non-RUB currencies (EUR/UAH/KZT) NEVER populate price_rub
    for foreign in ("EUR", "UAH", "KZT"):
        p_rub, p_nat, cur, old_r, _disc, _w = parser.resolve_prices(
            19.99, raw_old_price=29.99, raw_currency=foreign, in_stock=True
        )
        assert p_rub is None
        assert p_nat == 19.99
        assert cur == foreign
        assert old_r is None


# ----------------------------------------- delivery & edition clarity --


@pytest.mark.req("R-PLATI-CONNECTOR.delivery-clarity")
def test_delivery_type_and_region_detection_on_live_fixtures() -> None:
    popular = parser.parse_search_payload(load_json("search_cyberpunk_live.json"))["items"]
    assert popular[0]["delivery_type"] == "gift"
    assert popular[0]["region"] == "GLOBAL (excl. RU/BY)"
    assert popular[2]["delivery_type"] == "key"
    assert popular[4]["delivery_type"] == "key"
    assert popular[4]["region"] == "RU/CIS"

    cheapest = parser.parse_search_payload(load_json("search_cyberpunk_asc_live.json"))["items"]
    assert cheapest[0]["delivery_type"] == "rental"
    assert cheapest[1]["delivery_type"] == "rental"
    assert cheapest[3]["delivery_type"] == "rental"
    assert cheapest[4]["delivery_type"] == "account"

    topup = parser.parse_card_payload(load_json("card_steam_topup_live.json"), requested_id="3961593")
    assert topup["delivery_type"] == "topup"

    card = parser.parse_card_payload(load_json("card_cyberpunk_rub_live.json"), requested_id="4758641")
    assert card["delivery_type"] == "gift"
    assert len(card["edition_options"]) >= 1

    # Explicit trap cases & honest None when unclear
    assert parser.classify_delivery_type("Elden Ring Оффлайн активация Steam") == "offline_activation"
    assert parser.classify_delivery_type("Cyberpunk 2077 (Общий аккаунт Steam)") == "shared_account"
    assert parser.classify_delivery_type("Spotify Premium Подписка 12 месяцев") == "subscription"
    assert parser.classify_delivery_type("Mystery Box Item 42") is None
    assert parser.extract_region("Mystery Box Item 42") is None


@pytest.mark.req("R-PLATI-CONNECTOR.delivery-clarity")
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

    # Traps buried in description override benign title cues
    assert (
        parser.classify_delivery_type(
            "Cyberpunk 2077 Steam Аккаунт",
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
    assert (
        parser.classify_delivery_type(
            "Cyberpunk 2077 Steam Ключ",
            description="Это НЕ аренда и НЕ оффлайн, оригинальный ключ.",
        )
        == "key"
    )


@pytest.mark.req("R-PLATI-CONNECTOR.hosts-identity")
def test_image_url_canonicalizes_schemeless_url() -> None:
    assert (
        parser.image_url("4758641", raw_url="digiseller.mycdn.ink/imgwebp.ashx?id_d=4758641")
        == "https://digiseller.mycdn.ink/imgwebp.ashx?id_d=4758641"
    )
    assert parser.image_url("4758641", raw_url="http://digiseller.mycdn.ink/imgwebp.ashx?id_d=4758641") == (
        "https://digiseller.mycdn.ink/imgwebp.ashx?id_d=4758641&w=328&h=328"
    )
    assert parser.image_url("4758641", raw_url="http://digiseller.mycdn.ink/img.jpg", images_count=0) == ""


@pytest.mark.req("R-PLATI-CONNECTOR.errors-cooldown-cache-selfcheck")
def test_challenge_and_not_found_detection() -> None:
    nf = parser.parse_card_payload(load_json("card_not_found_live.json"), requested_id="999999999")
    assert nf["status"] == "not_found"
    assert parser.looks_like_challenge("<html><title>Just a moment...</title>DDoS-Guard</html>") is True
    assert parser.looks_like_challenge("<html><body>Normal page</body></html>") is False
