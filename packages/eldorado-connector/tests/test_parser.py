"""Offline tests for Eldorado pure turbo-stream decoder and parsers against real fixtures."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from eldorado_connector import parser

FIXTURES = Path(__file__).resolve().parent / "fixtures"
HOSTS = ("www.eldorado.ru", "eldorado.ru")
SITE = "https://www.eldorado.ru"


def _raw(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


# START_BLOCK_URL_AND_ID_TESTS
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("400451018", "400451018"),
        ("  400451018  ", "400451018"),
        ("https://www.eldorado.ru/products/400451018", "400451018"),
        ("https://eldorado.ru/products/400451018/reviews", "400451018"),
        ("/products/400451018", "400451018"),
        ("www.eldorado.ru/products/400451018", "400451018"),
    ],
)
def test_extract_product_id_accepts_valid_inputs(raw: str, expected: str) -> None:
    assert parser.extract_product_id(raw, hosts=HOSTS) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "123",
        "400451018?evil=1",
        "400451018/../other",
        "https://evil.example/products/400451018",
        "https://eldorado.ru.evil.example/products/400451018",
        "https://sub.eldorado.ru/products/400451018",
        "https://www.eldorado.ru/cat/detail/pylesos-dyson/",
        "file:///products/400451018",
        "javascript:alert(1)",
        "//www.eldorado.ru/products/400451018",
    ],
)
@pytest.mark.req("R-ELDORADO-CONNECTOR", "R-ELDORADO-CONNECTOR.hosts")
def test_extract_product_id_rejects_untrusted_or_malformed_inputs(raw: str) -> None:
    assert parser.extract_product_id(raw, hosts=HOSTS) is None


def test_normalize_image_url_enforces_cdn_allowlist() -> None:
    assert (
        parser.normalize_image_url("https://mcdn.mvideo.ru/ri/ic-prod1-images/photos/a.jpg")
        == "https://mcdn.mvideo.ru/ri/ic-prod1-images/photos/a.jpg"
    )
    assert parser.normalize_image_url("https://evil.example/a.jpg") == ""
    assert parser.normalize_image_url("http://mcdn.mvideo.ru/a.jpg") == ""
    assert parser.normalize_image_url(None) == ""


# END_BLOCK_URL_AND_ID_TESTS


# START_BLOCK_FIXTURE_PARSER_TESTS
def test_real_captured_search_data_matches_ground_truth() -> None:
    parsed = parser.parse_search_payload(_raw("search_data.json"), site_base=SITE, hosts=HOSTS, limit=24)
    assert parsed["status"] == "ok"
    assert parsed["extraction"] == "single_fetch"
    assert parsed["total"] == 7
    items = parsed["items"]
    assert len(items) == 7

    first = items[0]
    assert first.product_id == "400444019"
    assert first.title == "Пылесос ручной Dyson V15 Detect Absolute Yellow Nickel"
    assert first.price_rub == 111848.0
    assert first.old_price_rub == 199999.0
    assert first.discount_percent == 44
    assert first.bonus_rubles == 5592  # separate from price_rub!
    assert first.rating == 4.0
    assert first.review_count == 4
    assert first.is_available is True
    assert first.max_quantity == 4
    assert first.url == "https://www.eldorado.ru/products/400444019"
    assert first.image_url.startswith("https://mcdn.mvideo.ru/")


@pytest.mark.req("R-ELDORADO-CONNECTOR", "R-ELDORADO-CONNECTOR.prices-and-pii")
def test_real_captured_card_data_matches_ground_truth_and_strips_reviewer_pii() -> None:
    parsed = parser.parse_card_payload(_raw("card_data.json"), requested_id="400451018", site_base=SITE, hosts=HOSTS)
    assert parsed["status"] == "ok"
    assert parsed["extraction"] == "single_fetch"
    card = parsed["card"]
    assert card is not None
    assert card.product_id == "400451018"
    assert card.title == "Пылесос ручной Dyson V15 Detect Gold Absolute"
    assert card.brand == "Dyson"
    assert card.category == "Пылесосы вертикальные"
    assert card.seller == "Электро Галактика"
    assert card.description == ""  # upstream placeholder "-" normalized to empty
    assert card.price_rub == 104086.0
    assert card.old_price_rub == 147777.0
    assert card.discount_percent == 30
    assert card.bonus_rubles == 5204
    assert card.is_available is True
    assert card.stock_quantity == 1
    assert card.rating == 4.4
    assert card.review_count == 5
    assert card.rating_stars == {1: 0, 2: 0, 3: 0, 4: 3, 5: 2}
    assert len(card.reviews) >= 3
    assert card.reviews[0].date == "2026-02-03T01:00:37+03:00"
    assert all(r.date for r in card.reviews)
    assert card.specs
    assert card.url == "https://www.eldorado.ru/products/400451018"
    assert card.image_url.startswith("https://mcdn.mvideo.ru/")
    # R-NO-PERSONAL-DATA: review model must expose no author name or author id fields.
    review_fields = set(card.reviews[0].model_dump().keys())
    assert "author" not in review_fields
    assert "author_name" not in review_fields
    assert "author_id" not in review_fields


# END_BLOCK_FIXTURE_PARSER_TESTS


# START_BLOCK_TURBO_STREAM_AND_EDGE_TESTS
def test_decode_turbo_stream_handles_cycles_and_ssr_html_wrapper() -> None:
    # Self-referential cycle must terminate safely without RecursionError.
    cyclic = json.dumps([{"_1": 0}, "self"])
    decoded, mode = parser.decode_turbo_stream(cyclic)
    assert mode == "single_fetch"
    assert isinstance(decoded, dict)

    # HTML wrapper around streamController.enqueue works identically.
    inner_json = json.dumps([{"_1": 2}, "ok", True])
    html = f"<script>window.__reactRouterContext.streamController.enqueue({json.dumps(inner_json)});</script>"
    decoded_html, html_mode = parser.decode_turbo_stream(html)
    assert html_mode == "ssr_html"
    assert decoded_html == {"ok": True}

    assert parser.decode_turbo_stream("not json at all") == (None, "")


def test_zero_price_unrated_zero_and_empty_search_invariants() -> None:
    # Build minimal valid turbo-stream for search with zero price, unrated rating=0, bonus=999, maxQuantity=0.
    raw_arr = [
        {"_1": 2},
        "ui/pages/Search/Search",
        {"_3": 4},
        "data",
        {"_5": 6},
        "initialListingChunk",
        {"_7": 8, "_9": 10},
        "total",
        1,
        "items",
        [11],
        {"_12": 13, "_14": 15, "_16": 17, "_18": 19, "_20": 21, "_22": -5, "_23": 17},
        "skuId",
        400999999,
        "title",
        "Товар без цены",
        "customerPrice",
        0,
        "bonus",
        999,
        "rating",
        0,
        "reviewsCount",
        "maxQuantity",
    ]
    parsed = parser.parse_search_payload(json.dumps(raw_arr), site_base=SITE, hosts=HOSTS)
    assert parsed["status"] == "ok"
    item = parsed["items"][0]
    assert item.price_rub is None  # NEVER 0, NEVER replaced with bonus=999
    assert item.bonus_rubles == 999
    assert item.rating is None  # rating=0 on unrated item -> None, never 0.0
    assert item.is_available is False  # maxQuantity=0 -> False

    # Empty search chunk
    empty_arr = [
        {"_1": 2},
        "ui/pages/Search/Search",
        {"_3": 4},
        "data",
        {"_5": 6},
        "initialListingChunk",
        {"_7": 8, "_9": 10},
        "total",
        0,
        "items",
        [],
    ]
    parsed_empty = parser.parse_search_payload(json.dumps(empty_arr), site_base=SITE, hosts=HOSTS)
    assert parsed_empty["status"] == "empty"
    assert parsed_empty["total"] == 0
    assert parsed_empty["items"] == []


def test_parse_card_payload_recognizes_error_response_404() -> None:
    nf_arr = [
        {"_1": 2},
        "ui/pages/ProductPage/ProductPage",
        {"_3": 4},
        "error",
        ["ErrorResponse", 5, 6, 7],
        "Not Found",
        404,
        "",
    ]
    parsed = parser.parse_card_payload(json.dumps(nf_arr), requested_id="999999999999", site_base=SITE, hosts=HOSTS)
    assert parsed["status"] == "not_found"
    assert parsed["card"] is None


# END_BLOCK_TURBO_STREAM_AND_EDGE_TESTS
