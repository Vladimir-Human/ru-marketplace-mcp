"""Offline parser, real-fixture, and Node UTF-8 byte-cap tests for Gold Apple (goldapple.ru).

Exercises all 5 trimmed, PII-scrubbed live JSON captures from 2026-12-04:
  * ``search_vivienne.json`` — public sale search (4 products)
  * ``search_laroche.json`` — promocode badge search (3 products)
  * ``search_empty_fallback.json`` — Diginetica zero-query fallback (filtered to 0 items)
  * ``card_sale.json`` — product card 3216800006 with 2 shade variants and public sale
  * ``card_loyalty.json`` — product card 19000470510 with inverted ``bestLoyalty`` trap
"""

from __future__ import annotations

import copy
import json
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest
from goldapple_connector import parser, server

FIXTURES = Path(__file__).parent / "fixtures"


def _load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


# ------------------------------------------------------------ real search fixtures ----


@pytest.mark.req("R-GOLDAPPLE-CONNECTOR", "R-GOLDAPPLE-CONNECTOR.prices-and-loyalty")
def test_search_vivienne_fixture_parses_exact_ground_truth() -> None:
    items, suggestions, fallback = parser.parse_search_payload(
        _load("search_vivienne.json"), query="тушь vivienne sabo"
    )
    assert fallback is False
    assert len(items) == 4
    assert len(suggestions) == 5

    first = items[0]
    assert first.item_id == "3216800006"
    assert first.brand == "VIVIENNE SABO"
    assert first.product_line == "Cabaret premiere"
    assert first.volume_or_shade == "05, Коричневый, 9 мл"
    assert first.price_rub == 339.0
    assert first.old_price_rub == 629.0
    assert first.card_price_rub is None
    assert first.discount_percent == 46
    assert first.rating == 4.7
    assert first.review_count == 15415
    assert first.in_stock is True
    assert first.url == "https://goldapple.ru/3216800006-cabaret-premiere"
    assert first.image_url and first.image_url.startswith("https://cdn-01.goldapple.ru/")
    assert "${" not in first.image_url


@pytest.mark.req("R-GOLDAPPLE-CONNECTOR", "R-GOLDAPPLE-CONNECTOR.prices-and-loyalty")
def test_search_laroche_fixture_keeps_promocode_informational_only() -> None:
    items, suggestions, fallback = parser.parse_search_payload(_load("search_laroche.json"), query="la roche posay")
    assert fallback is False
    assert len(items) == 3
    assert len(suggestions) == 5

    second = items[1]
    assert second.item_id == "89320200010"
    assert second.price_rub == 1115.0
    assert second.old_price_rub == 1616.0
    assert second.discount_percent == 31
    assert second.card_price_rub is None
    assert second.promo_note == "Промокод ЗИМА (до −20%)"


@pytest.mark.req("R-GOLDAPPLE-CONNECTOR", "R-GOLDAPPLE-CONNECTOR.zero-match-fallback")
def test_search_empty_fallback_fixture_filters_unrelated_diginetica_items() -> None:
    env = _load("search_empty_fallback.json")
    assert len(env["data"]["products"]) == 3  # raw upstream payload injects unrelated fallback products
    items, suggestions, fallback = parser.parse_search_payload(env, query="фывйцукенгшщз999")
    assert fallback is True
    assert items == []
    assert suggestions == []


# ------------------------------------------------------------ real card fixtures ----


@pytest.mark.req("R-GOLDAPPLE-CONNECTOR", "R-GOLDAPPLE-CONNECTOR.prices-and-loyalty")
def test_card_sale_fixture_parses_shades_and_public_sale() -> None:
    card, warnings = parser.parse_card_payload(_load("card_sale.json"), requested_id="3216800006", tier="cdp")
    assert warnings == []
    assert card.item_id == "3216800006"
    assert card.brand == "VIVIENNE SABO"
    assert card.product_line == "Cabaret premiere"
    assert card.price_rub == 339.0
    assert card.old_price_rub == 629.0
    assert card.card_price_rub is None
    assert card.discount_percent == 46
    assert card.in_stock is True
    assert card.volume_or_shade == "05, Коричневый"
    assert len(card.variants) == 2
    assert {v.item_id for v in card.variants} == {"3216800006", "3216800001"}
    assert len(card.specs) == 6
    assert card.description and "<" not in card.description


@pytest.mark.req("R-GOLDAPPLE-CONNECTOR", "R-GOLDAPPLE-CONNECTOR.prices-and-loyalty")
def test_card_loyalty_fixture_neutralizes_best_loyalty_inverted_old_trap() -> None:
    """In bestLoyalty mode upstream puts regular=17000, loyalty=13600 AND old=13600."""
    card, warnings = parser.parse_card_payload(_load("card_loyalty.json"), requested_id="19000470510", tier="cdp")
    assert warnings == []
    assert card.item_id == "19000470510"
    assert card.price_rub == 17000.0
    assert card.card_price_rub == 13600.0
    assert card.old_price_rub is None
    assert card.discount_percent is None
    assert card.volume_or_shade == "100 мл"
    assert len(card.variants) == 2
    v30 = next(v for v in card.variants if v.item_id == "19000546703")
    assert v30.shade_or_volume == "30 мл"
    assert v30.price_rub == 6800.0
    assert v30.card_price_rub == 5440.0
    assert v30.old_price_rub is None
    assert v30.discount_percent is None


# ------------------------------------------------------------ loyalty / OOS / currency unit rules ----


@pytest.mark.req("R-GOLDAPPLE-CONNECTOR", "R-GOLDAPPLE-CONNECTOR.prices-and-loyalty")
def test_resolve_prices_separates_autocomplete_loyalty_oos_and_non_rub() -> None:
    # Autocomplete loyalty trap: actual == loyalty (13600), regular == 17000, hasLoyalty == True
    ac_loyalty = {
        "regular": {"amount": 17000, "currency": "RUB", "denominator": 1},
        "loyalty": {"amount": 13600, "currency": "RUB", "denominator": 1},
        "actual": {"amount": 13600, "currency": "RUB", "denominator": 1},
        "old": None,
        "hasLoyalty": True,
    }
    assert parser.resolve_prices(ac_loyalty, in_stock=True) == (17000.0, None, 13600.0, None)

    # Loyalty-only (no regular everyday price) -> price_rub=None, card_price_rub=13600
    loyalty_only = {
        "regular": None,
        "loyalty": {"amount": 13600, "currency": "RUB", "denominator": 1},
        "actual": {"amount": 13600, "currency": "RUB", "denominator": 1},
        "hasLoyalty": True,
    }
    assert parser.resolve_prices(loyalty_only, in_stock=True) == (None, None, 13600.0, None)

    # OOS clears every price and discount
    assert parser.resolve_prices(ac_loyalty, in_stock=False) == (None, None, None, None)

    # Zero / negative / non-RUB refused -> None
    assert parser.parse_money_object({"amount": 0, "currency": "RUB", "denominator": 1}) is None
    assert parser.parse_money_object({"amount": -100, "currency": "RUB", "denominator": 1}) is None
    assert parser.parse_money_object({"amount": 1000, "currency": "KZT", "denominator": 1}) is None
    assert parser.parse_money_object({"amount": float("nan"), "currency": "RUB", "denominator": 1}) is None


# ------------------------------------------------------------ strict hosts / IDs / card identity ----


@pytest.mark.req("R-GOLDAPPLE-CONNECTOR", "R-GOLDAPPLE-CONNECTOR.hosts-and-ids")
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("3216800006", "3216800006"),
        ("19000470510", "19000470510"),
        ("https://goldapple.ru/3216800006-cabaret-premiere", "3216800006"),
        ("https://www.goldapple.ru/19000470510-aqua-zenzero?utm=1", "19000470510"),
        ("https://goldapple.ru:443/3216800006-cabaret-premiere", "3216800006"),
        ("http://goldapple.ru:80/3216800006-cabaret-premiere", "3216800006"),
        ("goldapple.ru/3216800006-cabaret-premiere", "3216800006"),
        ("/3216800006-cabaret-premiere", "3216800006"),
        # Rejected inputs
        ("0", None),
        ("03216800006", None),
        ("12345", None),
        ("https://cdn-01.goldapple.ru/3216800006-cabaret", None),
        ("https://sp.goldapple.ru/3216800006-cabaret", None),
        ("https://evil.example/3216800006-cabaret", None),
        ("https://goldapple.ru.evil.example/3216800006-cabaret", None),
        ("https://user@goldapple.ru/3216800006-cabaret", None),
        ("https://goldapple.ru:8443/3216800006-cabaret", None),
        ("https://goldapple.ru:80/3216800006-cabaret", None),
        ("http://goldapple.ru:443/3216800006-cabaret", None),
        ("https://goldapple.ru:/3216800006-cabaret", None),
        ("https://goldapple.ru./3216800006-cabaret", None),
        ("https://.goldapple.ru/3216800006-cabaret", None),
        ("https://www..goldapple.ru/3216800006-cabaret", None),
        ("https://goldapple.ru/3216800006-..%2fbad", None),
        ("https://goldapple.ru/3216800006-%2e%2e", None),
        ("3216800006\x00", None),
        ("3216800006\n", None),
        ("3216800006\r\n", None),
        ("\t3216800006", None),
        ("https://goldapple.ru/3216800006-cabaret\n", None),
        ("https://goldapple.ru/3216800006-cabaret\r", None),
        (" 3216800006 ", "3216800006"),
        ("https://goldapple.ru/3216800006-cabaret?a=\u200b1", None),
        ("https://goldapple.ru/3216800006-cabaret?a=\ufeff1", None),
        ("//goldapple.ru/3216800006-cabaret", None),
        ("ftp://goldapple.ru/3216800006-cabaret", None),
    ],
)
def test_extract_item_id_strict_host_port_and_shape(raw: str, expected: str | None) -> None:
    assert parser.extract_item_id(raw) == expected
    assert parser._safe_id_str(10**5000) is None


@pytest.mark.req("R-GOLDAPPLE-CONNECTOR", "R-GOLDAPPLE-CONNECTOR.hosts-and-ids")
def test_validate_city_id_accepts_uuid_and_falls_back_on_bad_input() -> None:
    valid = "0C5B2444-70A0-4932-980C-B4DC0D3F02B5"
    assert parser.validate_city_id(valid) == parser.DEFAULT_CITY_ID
    assert parser.validate_city_id("not-a-uuid;drop") == parser.DEFAULT_CITY_ID
    assert parser.validate_city_id(None) == parser.DEFAULT_CITY_ID


@pytest.mark.req("R-GOLDAPPLE-CONNECTOR", "R-GOLDAPPLE-CONNECTOR.hosts-and-ids")
def test_parse_card_payload_rejects_mismatched_item_id() -> None:
    env = copy.deepcopy(_load("card_sale.json"))
    with pytest.raises(ValueError, match="item_id mismatch"):
        parser.parse_card_payload(env, requested_id="9999999999", tier="cdp")


@pytest.mark.req("R-GOLDAPPLE-CONNECTOR", "R-GOLDAPPLE-CONNECTOR.hosts-and-ids")
def test_parse_card_payload_matches_variant_past_50_and_rejects_top_id_variant_mismatch() -> None:
    # Repro A: requested shade is at index 55 (> _MAX_VARIANTS=50)
    many_variants = [
        {
            "itemId": str(1000000 + i),
            "inStock": True,
            "price": {"regular": {"currency": "RUB", "amount": 1000 + i, "denominator": 1}},
            "url": f"/{1000000 + i}-shade-{i}",
            "attributesValue": {"colors": f"Shade {i}"},
        }
        for i in range(60)
    ]
    env_many = {
        "data": {
            "itemId": "1000000",
            "brand": "BRAND",
            "name": "Lipstick",
            "productType": "Помада",
            "variants": many_variants,
        }
    }
    card, warnings = parser.parse_card_payload(env_many, requested_id="1000055", tier="cdp")
    assert warnings == []
    assert card.item_id == "1000055"
    assert card.price_rub == 1055.0
    assert card.volume_or_shade == "Shade 55"
    assert len(card.variants) == 50
    assert any(v.item_id == "1000055" for v in card.variants)

    # Repro B: top itemId matches requested_id, but variants[] carry only a DIFFERENT itemId
    env_mismatched_var = {
        "data": {
            "itemId": "1000000",
            "brand": "BRAND",
            "name": "Lipstick",
            "variants": [
                {
                    "itemId": "2000001",
                    "inStock": True,
                    "price": {"regular": {"currency": "RUB", "amount": 999, "denominator": 1}},
                }
            ],
        }
    }
    with pytest.raises(ValueError, match="item_id mismatch"):
        parser.parse_card_payload(env_mismatched_var, requested_id="1000000", tier="cdp")


@pytest.mark.req("R-GOLDAPPLE-CONNECTOR", "R-GOLDAPPLE-CONNECTOR.prices-and-loyalty")
def test_unrated_and_zero_review_items_return_none_rating() -> None:
    assert parser._extract_reviews({"rating": 0, "reviewsCount": 0}) == (None, 0)
    assert parser._extract_reviews({"rating": 5, "reviewsCount": 0}) == (None, 0)
    assert parser._extract_reviews({"rating": 0, "reviewsCount": 10}) == (None, 10)
    assert parser._extract_reviews({"rating": 4.7, "reviewsCount": 12}) == (4.7, 12)


# ------------------------------------------------------------ UTF-8 byte cap in _INPAGE_FETCH_JS ----


@pytest.mark.req("R-GOLDAPPLE-CONNECTOR", "R-GOLDAPPLE-CONNECTOR.walls-and-cooldowns")
def test_inpage_fetch_js_enforces_utf8_byte_cap_on_cyrillic_payload() -> None:
    """Zero-rejection check: verify TextEncoder().encode(text).length > maxBytes rejects multi-byte UTF-8."""
    assert "new TextEncoder().encode(text).length > maxBytes" in server._INPAGE_FETCH_JS
    node = shutil.which("node")
    if node is None:
        pytest.skip("node unavailable")
    # 60 Cyrillic characters = 60 JS UTF-16 code units (< 80) BUT 120 UTF-8 bytes (> 80).
    runner = (
        "const fs = require('fs');\n"
        "const fn = eval('(' + fs.readFileSync(process.argv[2], 'utf8') + ')');\n"
        "global.document = { title: 'Gold Apple', readyState: 'complete' };\n"
        "const cyrillic = 'Я'.repeat(60);\n"
        "global.fetch = async () => ({\n"
        "  status: 200,\n"
        "  headers: { get: () => null },\n"
        "  body: null,\n"
        "  text: async () => cyrillic,\n"
        "});\n"
        "fn(['/front/api/test', 80, 100]).then((out) => process.stdout.write(out));\n"
    )
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        js_file = tmp_path / "fetch.js"
        js_file.write_text(server._INPAGE_FETCH_JS, encoding="utf-8")
        run_file = tmp_path / "run.js"
        run_file.write_text(runner, encoding="utf-8")
        proc = subprocess.run([node, str(run_file), str(js_file)], capture_output=True, timeout=30)
        assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
        envelope = json.loads(proc.stdout.decode("utf-8"))
        assert envelope["status"] == 599
        assert envelope["body"] == "BODY_CAP_EXCEEDED"
