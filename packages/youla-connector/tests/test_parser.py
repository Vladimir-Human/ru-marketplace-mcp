"""Offline tests for pure Youla parsers, kopeck conversion, privacy and input validation."""

from __future__ import annotations

import copy
import json
import pathlib

import pytest
from youla_connector import parser, privacy

FIXTURES = pathlib.Path(__file__).resolve().parent / "fixtures"


def _load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Input shape & host allowlist validation (R-NAV-HOSTS.invariant, R-INPUT-TRUST)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("69ee08d398da3b020102cd9d", "69ee08d398da3b020102cd9d"),
        ("69EE08D398DA3B020102CD9D", "69ee08d398da3b020102cd9d"),
        (
            "https://youla.ru/moskva/bytovaya-tekhnika/pylesosy/dyson-v15-detect-absolute-69ee08d398da3b020102cd9d",
            "69ee08d398da3b020102cd9d",
        ),
        ("https://www.youla.ru/p69ee08d398da3b020102cd9d", "69ee08d398da3b020102cd9d"),
        ("https://m.youla.ru/p69ee08d398da3b020102cd9d?utm=1", "69ee08d398da3b020102cd9d"),
        ("youla.ru/p69ee08d398da3b020102cd9d", "69ee08d398da3b020102cd9d"),
    ],
)
def test_extract_item_id_accepts_valid_inputs(raw: str, expected: str) -> None:
    assert parser.extract_item_id(raw) == expected


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "   ",
        "not-a-hex-id",
        "12345",
        "https://example.com/moskva/item-69ee08d398da3b020102cd9d",
        "https://youla.ru@example.com/p69ee08d398da3b020102cd9d",
        "https://youla.ru.evil.example/p69ee08d398da3b020102cd9d",
        "http://127.0.0.1:9222/p69ee08d398da3b020102cd9d",
        "file:///p69ee08d398da3b020102cd9d",
        "ftp://youla.ru/p69ee08d398da3b020102cd9d",
        "//youla.ru/p69ee08d398da3b020102cd9d",
        "https://youla.ru/moskva/noutbuki/",
        "https://youla.ru/user/69ee08d398da3b020102cd9d",
    ],
)
def test_extract_item_id_rejects_foreign_and_malformed(bad: str) -> None:
    assert parser.extract_item_id(bad) is None


def test_validate_city_id() -> None:
    assert parser.validate_city_id("576d0612d53f3d80945f8b5d") == "576d0612d53f3d80945f8b5d"
    assert parser.validate_city_id("") == ""
    assert parser.validate_city_id("invalid-city") is None


# ---------------------------------------------------------------------------
# Search parsing: kopecks -> RUB, free/0 -> None, EmptyResultItem
# ---------------------------------------------------------------------------


@pytest.mark.req("R-YOULA-CONNECTOR", "R-YOULA-CONNECTOR.classifieds-truth")
def test_parse_search_converts_kopecks_to_rub_and_preserves_cursor() -> None:
    payload = _load("search_laptop_live.json")
    items, has_next, cursor, is_empty_marker, warnings = parser.parse_search_payload(payload)
    assert len(items) == 3
    assert has_next is True
    assert cursor is not None and "page" in cursor
    assert is_empty_marker is False
    assert not warnings

    assert items[0].item_id == "6b11cace8f7ed4310e03b165"
    assert items[0].title == "Microsoft Surface Laptop 6 (For Business)"
    assert items[0].price_rub == 87000.0
    assert items[0].old_price_rub is None
    assert items[0].city == "Москва"
    assert items[0].url.startswith("https://youla.ru/")
    assert items[1].price_rub == 147000.0
    assert items[2].price_rub == 13500.0


def test_parse_search_free_ads_map_to_none_never_zero() -> None:
    payload = _load("search_free_live.json")
    items, _has_next, _cursor, _is_empty, _warnings = parser.parse_search_payload(payload)
    assert len(items) == 2
    for item in items:
        assert item.price_rub is None
        assert item.old_price_rub is None


def test_parse_search_empty_result_item_is_honest_empty() -> None:
    payload = _load("search_empty_live.json")
    items, has_next, _cursor, is_empty_marker, warnings = parser.parse_search_payload(payload)
    assert items == []
    assert has_next is False
    assert is_empty_marker is True
    assert warnings == []


def test_parse_search_handles_discounted_item() -> None:
    payload = copy.deepcopy(_load("search_laptop_live.json"))
    payload["data"]["feed"]["items"][1]["product"]["price"] = {
        "origPrice": {"price": 520900},
        "realPrice": {"price": 468800},
        "realPriceText": "4 688 ₽",
        "discount": 10,
    }
    items, *_rest = parser.parse_search_payload(payload)
    assert items[0].price_rub == 4688.0
    assert items[0].old_price_rub == 5209.0
    assert items[0].discount_percent == 10


# ---------------------------------------------------------------------------
# Card parsing: condition, availability flags, discount, privacy (R-NO-PERSONAL-DATA)
# ---------------------------------------------------------------------------


def test_parse_card_dyson_extracts_condition_availability_and_hides_private_seller() -> None:
    payload = _load("card_dyson_live.json")
    # Inject a realistic private person name and phone to prove runtime privacy rule drops both
    payload["data"]["owner"]["name"] = "Елена Александрова"
    payload["data"]["owner"]["display_phone_num"] = "+7 999 123-45-67"
    payload["data"]["contractor"]["name"] = "Елена А."

    card, warnings = parser.parse_card_payload(payload)
    assert card.item_id == "69ee08d398da3b020102cd9d"
    assert card.title == "Dyson V15 detect absolute"
    assert card.price_rub == 45000.0
    assert card.old_price_rub is None
    assert card.discount_percent is None
    assert card.condition == "Б/у"
    assert card.availability == "active"
    assert "is_published=true" in card.availability_evidence
    assert card.city == "Москва"
    assert card.views == 27
    assert card.images == 3
    assert (
        card.url
        == "https://youla.ru/moskva/bytovaya-tekhnika/pylesosy/dyson-v15-detect-absolute-69ee08d398da3b020102cd9d"
    )
    # Privacy: private seller name and phone MUST NOT appear anywhere in serialized output
    assert card.seller is not None
    assert card.seller.is_shop is False
    assert card.seller.shop_name is None
    dumped = card.model_dump_json()
    assert "Елена" not in dumped
    assert "999" not in dumped
    assert not warnings


def test_parse_card_discounted_extracts_discounted_price_and_rating() -> None:
    payload = _load("card_discounted_live.json")
    card, warnings = parser.parse_card_payload(payload)
    assert card.item_id == "6a295d93d18c7942350059e4"
    assert card.price_rub == 4688.0
    assert card.old_price_rub == 5209.0
    assert card.discount_percent == 10
    assert card.condition == "Б/у"
    assert card.availability == "active"
    assert card.delivery_available is True
    assert card.payment_available is True
    assert card.seller is not None
    assert card.seller.rating_score == 5.0
    assert card.seller.rating_count == 1
    assert card.seller.shop_name is None
    # Non-vacancy default attribute 'zarplata' must be dropped from laptop params
    assert all(p.label != "zarplata" for p in card.params)
    assert not warnings


def test_parse_card_sold_and_archived_flags_override_active() -> None:
    sold_payload = copy.deepcopy(_load("card_dyson_live.json"))
    sold_payload["data"]["is_sold"] = True
    card_sold, _ = parser.parse_card_payload(sold_payload)
    assert card_sold.availability == "sold"

    archived_payload = copy.deepcopy(_load("card_dyson_live.json"))
    archived_payload["data"]["is_archived"] = True
    archived_payload["data"]["is_published"] = False
    card_arch, _ = parser.parse_card_payload(archived_payload)
    assert card_arch.availability == "inactive"


def test_parse_card_conflicting_discount_returns_none_with_warning() -> None:
    bad = copy.deepcopy(_load("card_discounted_live.json"))
    bad["data"]["price"] = 400000
    bad["data"]["discounted_price"] = 500000  # discounted > original is contradictory
    bad["data"]["discount"] = 10
    card, warnings = parser.parse_card_payload(bad)
    assert card.price_rub is None
    assert card.old_price_rub is None
    assert any("price_conflict:" in w for w in warnings)


def test_privacy_allows_commercial_shop_and_hides_private_person() -> None:
    assert privacy.public_shop_name({"name": "ТехноМир", "is_shop": True, "type": "shop"}) == "ТехноМир"
    assert privacy.public_shop_name({"name": "ООО Ромашка", "is_shop": False, "type": "company"}) == "ООО Ромашка"
    assert privacy.public_shop_name({"name": "Иван Петров", "is_shop": False, "type": "person"}) is None
    assert privacy.public_shop_name({"name": "Неизвестный"}) is None


def test_kopecks_to_rub_survives_huge_int_overflow() -> None:
    assert parser.kopecks_to_rub(10**400) is None
