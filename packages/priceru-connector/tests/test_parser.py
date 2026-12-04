"""Offline tests for pure Price.ru parsers, aggregator price semantics and input validation."""

from __future__ import annotations

import copy
import json
import pathlib

import pytest
from priceru_connector import parser

FIXTURES = pathlib.Path(__file__).resolve().parent / "fixtures"


def _load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Input shape & host allowlist validation (R-NAV-HOSTS.invariant, R-INPUT-TRUST)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("131846", ("model", "131846")),
        ("model:131846", ("model", "131846")),
        ("offer:2028144774", ("offer", "2028144774")),
        (
            "https://price.ru/kofevarki-i-kofemashiny/delonghi-ecam-22.110/",
            ("slug", "kofevarki-i-kofemashiny/delonghi-ecam-22.110"),
        ),
        (
            "https://www.price.ru/kofevarki-i-kofemashiny/delonghi-ecam-22.110",
            ("slug", "kofevarki-i-kofemashiny/delonghi-ecam-22.110"),
        ),
        ("price.ru/noutbuki/apple-macbook-pro-13/", ("slug", "noutbuki/apple-macbook-pro-13")),
    ],
)
def test_parse_item_input_accepts_valid_shapes(raw: str, expected: tuple[str, str]) -> None:
    assert parser.parse_item_input(raw) == expected


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "   ",
        "https://example.com/kofevarki/delonghi-ecam-22.110/",
        "https://price.ru@example.com/kofevarki/delonghi/",
        "https://price.ru.evil.example/kofevarki/delonghi/",
        "http://127.0.0.1:9222/json/version",
        "file:///c:/windows/win.ini",
        "ftp://price.ru/kofevarki/delonghi/",
        "//price.ru/kofevarki/delonghi/",
        "https://price.ru/../../etc/passwd",
        "https://price.ru/search/?query=test",
        "https://price.ru/click?s=abc",
        "https://price.ru/stats/mv?d=1",
        "https://price.ru/",
        "offer:notdigits",
        "model:../123",
        "0",
        "-5",
    ],
)
def test_parse_item_input_rejects_foreign_and_malformed(bad: str) -> None:
    assert parser.parse_item_input(bad) is None


# ---------------------------------------------------------------------------
# Search parsing: honest aggregator model range vs concrete single-shop offer
# ---------------------------------------------------------------------------


@pytest.mark.req("R-PRICERU-CONNECTOR", "R-PRICERU-CONNECTOR.aggregator-truth")
def test_parse_search_distinguishes_model_range_from_single_shop_offer() -> None:
    payload = _load("search_dyson_live.json")
    items, total, warnings = parser.parse_search_payload(payload)
    assert total == 9
    assert len(items) == 3
    assert not [w for w in warnings if not w.startswith("info:")]

    # First two are aggregated multi-shop models -> price_rub MUST be None, min/max/avg set
    m0 = items[0]
    assert m0.item_type == "model"
    assert m0.item_id == "4812596"
    assert m0.title == "Вертикальный пылесос Dyson V15 Detect Absolute"
    assert m0.price_rub is None
    assert m0.min_price_rub == 49990.0
    assert m0.max_price_rub == 89990.0
    assert m0.avg_price_rub == 64314.0
    assert m0.shop_count == 17
    assert m0.offer_count == 23
    assert m0.shop_name is None
    assert m0.in_stock is None
    assert m0.url is not None and m0.url.startswith("https://price.ru/")

    # Third is a concrete single-shop offer -> price_rub IS set, shop_name + availability present
    off = items[2]
    assert off.item_type == "offer"
    assert off.item_id == "offer:2028144774"
    assert off.title == "Пылесос Dyson V15 Detect Submarine (494724-01)"
    assert off.price_rub == 99990.0
    assert off.min_price_rub == 99990.0
    assert off.shop_name == "Регард"
    assert off.shop_count == 1
    assert off.offer_count == 1
    assert off.availability == "в наличии"
    assert off.in_stock is True
    assert off.condition == "новый"
    assert off.url is None  # Never leak /click?s=... tracking redirects as canonical page URLs


def test_parse_search_empty_response_is_honest_empty() -> None:
    payload = _load("search_empty_live.json")
    items, total, warnings = parser.parse_search_payload(payload)
    assert items == []
    assert total == 0
    assert warnings == []


def test_parse_search_missing_or_zero_price_is_none_never_zero() -> None:
    payload = copy.deepcopy(_load("search_dyson_live.json"))
    payload["items"][0]["price_info"] = {"min": 0, "max": 0, "avg": None}
    payload["items"][2]["price"] = 0
    items, _total, _warnings = parser.parse_search_payload(payload)
    assert items[0].price_rub is None
    assert items[0].min_price_rub is None
    assert items[0].max_price_rub is None
    assert items[2].price_rub is None
    assert items[2].min_price_rub is None


# ---------------------------------------------------------------------------
# Model card, concrete offers, discounts, reviews (no author!) & page_lookup
# ---------------------------------------------------------------------------


def test_parse_model_card_with_concrete_offers_and_reviews() -> None:
    model = _load("model_card_live.json")
    offers = _load("model_offers_live.json")
    reviews = _load("model_reviews_live.json")
    card, warnings = parser.parse_model_card(model, offers, reviews, region_id=1, offers_limit=10)
    assert card.item_type == "model"
    assert card.item_id == "131846"
    assert card.title == "Кофеварка Delonghi ECAM 22.110"
    assert card.brand == "Delonghi"
    assert card.category == "кофеварки и кофемашины"
    assert card.rating == 5.0
    assert card.review_count == 3
    assert card.shop_count == 3
    assert card.offer_count == 6
    # Concrete cheapest offer from offers list: OnlyBt @ 33157.0
    assert card.price_rub == 33157.0
    assert card.min_price_shop == "OnlyBt"
    assert card.min_price_rub == 33157.0
    assert card.max_price_rub == 57510.0
    assert card.avg_price_rub == 44961.0
    assert card.in_stock is True
    assert card.url == "https://price.ru/kofevarki-i-kofemashiny/delonghi-ecam-22.110/"
    assert len(card.offers) == 3
    assert card.offers[0].price_rub == 33157.0
    assert card.offers[0].shop_name == "OnlyBt"
    assert card.offers[1].shop_name == "Регард"
    assert card.offers[1].merchant_rating == 4.9
    assert card.offers[1].proved_merchant is True
    assert len(card.specs) >= 3
    assert len(card.reviews) == 3
    assert card.reviews[0].score == 5.0
    assert card.reviews[0].date == "2022-03-26"
    assert card.reviews[0].pros and "Надежная" in card.reviews[0].pros
    assert card.reviews[0].text and "price.ru" in card.reviews[0].text
    assert not hasattr(card.reviews[0], "author")
    assert not warnings


def test_parse_model_card_without_concrete_offers_leaves_price_rub_none() -> None:
    model = _load("model_card_live.json")
    empty_offers = {"page": 1, "per_page": 20, "total": 0, "list": [], "offer_count": 0}
    card, warnings = parser.parse_model_card(model, empty_offers, None, region_id=1)
    assert card.price_rub is None
    assert card.min_price_shop is None
    assert card.min_price_rub == 33157.0
    assert any("no_concrete_offers" in w for w in warnings)


def test_parse_discounted_offers_preserves_old_price_and_rejects_bad_discount() -> None:
    offers_payload = _load("model_offers_discount_live.json")
    parsed_offers = [parser.parse_offer(raw)[0] for raw in offers_payload["list"]]
    quke = parsed_offers[0]
    assert quke is not None
    assert quke.shop_name == "Quke.ru"
    assert quke.price_rub == 65490.0
    assert quke.old_price_rub == 101790.0
    assert quke.discount_percent == 36

    # Contradictory discount (price_before <= price) must NOT fabricate old_price_rub
    bad_raw = copy.deepcopy(offers_payload["list"][0])
    bad_raw["discount"] = {"price_before": 50000.0, "percent": 36}
    bad_offer, bad_warns = parser.parse_offer(bad_raw)
    assert bad_offer is not None
    assert bad_offer.old_price_rub is None
    assert bad_offer.discount_percent is None
    assert any("discount_conflict" in w for w in bad_warns)


def test_parse_single_offer_card() -> None:
    search = _load("search_dyson_live.json")
    raw_offer = search["items"][2]
    card, warnings = parser.parse_single_offer_card(raw_offer, region_id=1)
    assert card.item_type == "offer"
    assert card.item_id == "offer:2028144774"
    assert card.price_rub == 99990.0
    assert card.min_price_shop == "Регард"
    assert card.in_stock is True
    assert card.condition == "новый"
    assert len(card.offers) == 1
    assert not warnings


def test_extract_lookup_model_id() -> None:
    lookup = _load("page_lookup_live.json")
    assert parser.extract_lookup_model_id(lookup) == 131846
    assert parser.extract_lookup_model_id({"page": {"type": "category", "context": {"category_id": 1}}}) is None


def test_numeric_coercers_survive_huge_int_overflow() -> None:
    assert parser.parse_rating_100(10**400) is None
    assert parser._coerce_nonneg_float(10**400) is None
