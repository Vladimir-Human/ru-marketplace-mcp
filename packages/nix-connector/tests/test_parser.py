"""Offline unit tests for the pure NIX parser, cp1251 decoder, and signer."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from nix_connector import parser

FIXTURES = Path(__file__).parent / "fixtures"


def load_text(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def load_json(name: str) -> object:
    return json.loads(load_text(name))


# ------------------------------------------------ cp1251 encoding & signing ----


@pytest.mark.req("R-NIX-CONNECTOR", "R-NIX-CONNECTOR.encoding")
def test_decode_nix_html_decodes_real_windows_1251_bytes() -> None:
    sample = '<html><head><meta charset="windows-1251"></head><body><h1>Процессор Intel Core i5 14600K OEM — 28 509 руб.</h1></body></html>'
    raw = sample.encode("cp1251")

    assert "Процессор Intel Core i5 14600K OEM — 28 509 руб." in parser.decode_nix_html(raw, "windows-1251")
    # Missing or default ISO-8859-1 header must still detect/fallback to cp1251 cleanly
    assert "Процессор Intel Core i5 14600K OEM — 28 509 руб." in parser.decode_nix_html(raw, None)
    assert "Процессор Intel Core i5 14600K OEM — 28 509 руб." in parser.decode_nix_html(raw, "iso-8859-1")
    # Explicit UTF-8 stays UTF-8
    assert "Процессор" in parser.decode_nix_html("Процессор".encode(), "utf-8")


def test_urlencode_1251_and_fast_search_sign_match_live_nix_protocol() -> None:
    assert parser.urlencode_1251("a b|c") == "a+b%7Cc"
    assert parser.urlencode_1251("Привет") == "%CF%F0%E8%E2%E5%F2"
    params = {
        "fn": "0",
        "store": "msk-0_1721_1",
        "sort": "0",
        "fts_sort": "0",
        "cartridges_sort": "+p5359+d",
        "page": "1",
        "thumbnail_view": "2",
        "fts": "1",
        "new_goods": "0",
        "isManualShop": "0",
        "autoFTS": "0",
        "keywords": "i5-14600K",
        "empty_ignored": "",
        "sign": "ignored",
    }
    sig = parser.fast_search_sign("3f75d3836cd4b921e6ff043fb0da106e", params)
    assert len(sig) == 32 and all(ch in "0123456789abcdef" for ch in sig)
    # Deterministic regardless of insertion order
    assert sig == parser.fast_search_sign("3f75d3836cd4b921e6ff043fb0da106e", dict(reversed(list(params.items()))))


# ----------------------------------------------------------- URL & good_id ----


@pytest.mark.req("R-INPUT-TRUST")
@pytest.mark.parametrize(
    ("raw", "expected_gid", "expected_url"),
    [
        ("756942", "756942", None),
        ("123456789012", "123456789012", None),
        (
            "https://www.nix.ru/autocatalog/intel/CPU-Intel-Core-i5-14600K-LGA1700_756942.html",
            "756942",
            "https://www.nix.ru/autocatalog/intel/CPU-Intel-Core-i5-14600K-LGA1700_756942.html",
        ),
        (
            "https://nix.ru/goods.php?good_id=756942",
            "756942",
            None,
        ),
        (
            "/autocatalog/intel/CPU-Intel-Core-i5-14600K-LGA1700_756942.html",
            "756942",
            "https://www.nix.ru/autocatalog/intel/CPU-Intel-Core-i5-14600K-LGA1700_756942.html",
        ),
    ],
)
def test_parse_card_target_accepts_valid_inputs(raw: str, expected_gid: str, expected_url: str | None) -> None:
    assert parser.parse_card_target(raw) == (expected_gid, expected_url)


@pytest.mark.req("R-INPUT-TRUST")
@pytest.mark.parametrize(
    "hostile",
    [
        "",
        "   ",
        "0",
        "000",
        "../../etc/passwd",
        "756942?foo=bar",
        "https://example.com/autocatalog/intel/CPU_756942.html",
        "https://www.nix.ru@example.com/autocatalog/intel/CPU_756942.html",
        "https://www.nix.ru.evil.com/autocatalog/intel/CPU_756942.html",
        "https://www.nix.ru/price/index.html",
        "file:///autocatalog/intel/CPU_756942.html",
        "//evil.com/autocatalog/intel/CPU_756942.html",
        "https://www.nix.ru\\@evil.com/autocatalog/intel/CPU_756942.html",
    ],
)
def test_parse_card_target_rejects_hostile_and_off_host_inputs(hostile: str) -> None:
    assert parser.parse_card_target(hostile) == (None, None)


def test_is_valid_card_redirect_rejects_price_index_and_off_host() -> None:
    assert parser.is_valid_card_redirect("https://www.nix.ru/price/index.html") == (None, None)
    assert parser.is_valid_card_redirect("https://evil.com/autocatalog/intel/CPU_756942.html") == (None, None)
    gid, url = parser.is_valid_card_redirect(
        "https://www.nix.ru/autocatalog/intel/CPU-Intel-Core-i5-14600K-LGA1700_756942.html"
    )
    assert gid == "756942" and url is not None


# ----------------------------------------------------------- FastSearch ----


@pytest.mark.req("R-NO-FABRICATION")
@pytest.mark.req("R-NIX-CONNECTOR", "R-NIX-CONNECTOR.prices")
def test_parse_search_payload_separates_two_price_and_single_price_rows() -> None:
    parsed = parser.parse_search_payload(load_json("search_i5_14600k.json"), page=1)

    assert parsed["status"] == parser.ParseStatus.OK
    assert parsed["total"] == 35
    assert parsed["page_count"] == 1
    assert parsed["has_next_page"] is False
    assert len(parsed["items"]) == 3

    # Row 0: two price columns (от 27 655 = superprice, до 28 509 = everyday retail)
    r0 = parsed["items"][0]
    assert r0["good_id"] == "756942"
    assert "14600K OEM" in r0["title"]
    assert r0["price_rub"] == 28509.0
    assert r0["superprice_rub"] == 27655.0
    assert r0["in_stock"] is True
    assert r0["in_stock_now"] is False
    assert r0["availability"] == "08.12"
    assert r0["url"] == "https://www.nix.ru/autocatalog/intel/CPU-Intel-Core-i5-14600K-LGA1700_756942.html"

    # Row 1: single price column (left 162 145, right empty -> everyday retail 162145, superprice None)
    r1 = parsed["items"][1]
    assert r1["good_id"] == "1039904"
    assert r1["price_rub"] == 162145.0
    assert r1["superprice_rub"] is None

    # Row 2: BOX CPU two-column
    r2 = parsed["items"][2]
    assert r2["good_id"] == "756941"
    assert "BOX" in r2["title"]
    assert r2["price_rub"] == 33361.0
    assert r2["superprice_rub"] == 32362.0


def test_parse_search_payload_b850_pagination_and_immediate_stock() -> None:
    parsed = parser.parse_search_payload(load_json("search_b850.json"), page=1)

    assert parsed["status"] == parser.ParseStatus.OK
    assert parsed["total"] == 140
    assert parsed["page_count"] == 2
    assert parsed["has_next_page"] is True
    assert any(it["availability"] == "ЕСТЬ" and it["in_stock_now"] is True for it in parsed["items"])


def test_parse_search_payload_empty_capture() -> None:
    parsed = parser.parse_search_payload(load_json("search_empty.json"), page=1)

    assert parsed["status"] == parser.ParseStatus.EMPTY
    assert parsed["items"] == []
    assert parsed["total"] == 0


@pytest.mark.req("R-NO-FABRICATION")
@pytest.mark.parametrize("bad_price", ["0", "-100", "1 031 руб/мес", "1 999 2 999"])
def test_parse_search_corrupted_right_column_never_falls_back_to_superprice(bad_price: str) -> None:
    """When the everyday column holds a zero/decoy/ambiguous token, never substitute the superprice."""
    payload = json.loads(load_text("search_i5_14600k.json"))
    payload["goods"]["html"] = payload["goods"]["html"].replace("28&nbsp;509", bad_price, 1)
    parsed = parser.parse_search_payload(payload, page=1)

    r0 = parsed["items"][0]
    assert r0["price_rub"] is None
    assert r0["price_rub"] != 0
    assert r0["price_text"]


@pytest.mark.req("R-NO-FABRICATION")
@pytest.mark.parametrize("bad_price", ["", "0", "-100", "1 031 руб/мес", "1 999 2 999"])
def test_parse_search_missing_zero_or_decoy_price_is_none_never_zero(bad_price: str) -> None:
    """When both price cells are empty/zero/decoy, price_rub and superprice_rub stay None."""
    payload = json.loads(load_text("search_i5_14600k.json"))
    html = payload["goods"]["html"].replace("27&nbsp;655", bad_price, 1).replace("28&nbsp;509", bad_price, 1)
    payload["goods"]["html"] = html
    parsed = parser.parse_search_payload(payload, page=1)

    r0 = parsed["items"][0]
    assert r0["price_rub"] is None
    assert r0["superprice_rub"] is None
    assert r0["price_rub"] != 0


# ------------------------------------------------------------- card HTML ----


@pytest.mark.req("R-NO-FABRICATION")
def test_parse_card_extracts_all_three_price_tiers_and_ignores_credit_decoy() -> None:
    html = load_text("card_i5_14600k.html")
    assert "1&nbsp;031 руб/мес" in html  # guard the real credit decoy is present in the fixture

    parsed = parser.parse_card(html, good_id="756942")

    assert parsed["status"] == parser.ParseStatus.OK
    assert parsed["good_id"] == "756942"
    assert parsed["title"] == "Процессор Intel Core i5 14600K OEM (CM8071504821015)"
    assert parsed["brand"] == "Intel"
    assert parsed["sku"] == "CM8071504821015"
    assert parsed["price_rub"] == 28509.0
    assert parsed["superprice_rub"] == 27655.0
    assert parsed["corporate_price_rub"] == 29363.0
    assert parsed["in_stock"] is True
    assert parsed["availability"] == "InStock"
    assert parsed["specs"].get("Производитель") == "Intel"
    assert parsed["specs"].get("Комплектация процессора") == "OEM"
    assert parsed["url"] == "https://www.nix.ru/autocatalog/intel/CPU-Intel-Core-i5-14600K-LGA1700_756942.html"


@pytest.mark.req("R-NIX-CONNECTOR", "R-NIX-CONNECTOR.prices", "R-NO-FABRICATION")
@pytest.mark.parametrize(
    ("amount", "expected"),
    [
        ('<span class="nowrap">27 655 руб.</span>', 27655.0),
        ("27 655 руб.", 27655.0),
        ("1&nbsp;031 руб/мес", None),
        ("<span>27 655 руб.</span><span>26 000 руб.</span>", None),
    ],
)
def test_card_superprice_only_uses_its_own_span(amount: str, expected: float | None) -> None:
    html = load_text("card_i5_14600k.html")
    original = '<span class="nowrap">27 655 руб.</span></span>'
    assert original in html
    mutated = html.replace(original, amount + "</span><span>10.12 c 18:00</span>", 1)
    parsed = parser.parse_card(mutated)
    assert parsed["price_rub"] == 28509.0
    assert parsed["corporate_price_rub"] == 29363.0
    assert parsed["superprice_rub"] == expected
    assert bool(parsed["superprice_text"]) is (expected is None)
    assert "18:00" not in parsed["superprice_text"]


@pytest.mark.req("R-NO-FABRICATION")
@pytest.mark.parametrize(
    ("offers", "expected"),
    [
        ('<span class="superprice">1 031</span><span> руб/мес</span>', None),
        ('<span class="superprice">1 031</span><span> руб. в месяц</span>', None),
        ('<span class="superprice">1 031</span><span>₽ в месяц</span>', None),
        ('<span class="superprice">1 031</span><span><b>руб/мес</b></span>', None),
        ('<span class="superprice">1 031</span>&nbsp;<span>руб/мес</span>', None),
        ('<span class="superprice">1 031</span> ₽ / месяц', None),
        ('<span class="superprice">27 655 руб.</span><span>10.12 в 18:00, по предоплате</span>', 27655.0),
        ('<span class="superprice">27 655 руб.</span><div><span>руб/мес</span></div>', 27655.0),
        ('<span class="superprice">27 655 / 26 000 руб.</span><span class="superprice"></span>', None),
        ('<span class="superprice">27 655 руб.</span><span class="superprice"></span>', 27655.0),
    ],
)
def test_card_superprice_rejects_adjacent_monthly_unit_and_preserves_refusal(
    offers: str, expected: float | None
) -> None:
    html = load_text("card_i5_14600k.html")
    promo = '<span class="superprice ">СУПЕРЦЕНА &mdash; <span class="nowrap">27 655 руб.</span></span>'
    assert promo in html
    card = parser.parse_card(html.replace(promo, offers))
    assert card["price_rub"] == 28509.0
    assert card["superprice_rub"] == expected
    assert bool(card["superprice_text"]) is (expected is None)


@pytest.mark.req("R-NIX-CONNECTOR", "R-NIX-CONNECTOR.prices", "R-NO-FABRICATION")
def test_card_superprice_ignores_decoys_and_rejects_conflicting_siblings() -> None:
    html = load_text("card_i5_14600k.html")
    promo = '<span class="superprice ">СУПЕРЦЕНА &mdash; <span class="nowrap">27 655 руб.</span></span>'
    assert promo in html
    decoy = promo.replace("27 655 руб.", "1 031")
    for marker, suffix in (("Добавлено", ""), ("1&nbsp;031 руб/мес", " руб/мес")):
        assert marker in html
        card = parser.parse_card(html.replace(marker, decoy + suffix, 1))
        assert card["superprice_rub"] == 27655.0
        assert not card["superprice_text"]

    conflict = parser.parse_card(html.replace(promo, promo + promo.replace("27 655", "26 000")))
    assert conflict["price_rub"] == 28509.0
    assert conflict["superprice_rub"] is None and conflict["superprice_text"]
    malformed = parser.parse_card(html.replace(promo, promo.removesuffix("</span>")))
    assert malformed["superprice_rub"] is None and malformed["superprice_text"]
    legacy = '<div class="superprice">СУПЕРЦЕНА: <span><b>27 655</b> руб.</span></div>'
    assert parser.parse_card(html.replace(promo, legacy))["superprice_rub"] == 27655.0


def test_parse_card_returns_empty_card_on_unrecognisable_html() -> None:
    assert parser.parse_card("<html><body>redesigned</body></html>")["status"] == parser.ParseStatus.EMPTY_CARD


@pytest.mark.req("R-NO-FABRICATION")
def test_parse_card_ignores_pc_component_used_added_button_when_price_absent() -> None:
    html = load_text("card_i5_14600k.html")
    assert "pc-component-used" in html and "Добавлено" in html
    # Strip only meta_price and the ЦЕНА: div, leaving <div class="price pc-component-used">Добавлено</div> intact.
    stripped = re.sub(r'<meta\b[^>]*\bitemprop=["\']price["\'][^>]*>', "", html, flags=re.IGNORECASE)
    stripped = re.sub(
        r'<div\b[^>]*class=["\']price pc-component-non-used[^"\']*["\'][^>]*>.*?</div>', "", stripped, flags=re.S
    )
    parsed = parser.parse_card(stripped, good_id="756942")
    assert parsed["status"] == parser.ParseStatus.OK
    assert parsed["price_rub"] is None
    assert parsed["price_text"] == ""


def test_parse_search_pagination_past_end_returns_empty_not_drift() -> None:
    payload = {"goods": {"total": 35, "pages": "", "html": "<table></table>"}}
    past_end = parser.parse_search_payload(payload, page=2)
    assert past_end["status"] == parser.ParseStatus.EMPTY
    assert past_end["items"] == []
    assert past_end["total"] == 35
    assert past_end["page_count"] == 1
    assert past_end["has_next_page"] is False

    # Page 1 with total=35 and 0 rows IS real markup drift, not empty.
    drift = parser.parse_search_payload(payload, page=1)
    assert drift["status"] == parser.ParseStatus.NO_PRODUCTS_FOUND


@pytest.mark.req("R-NO-FABRICATION")
def test_parse_card_refused_visible_price_never_resurrects_meta_and_oos_clears_prices() -> None:
    html = load_text("card_i5_14600k.html")
    # Mutate visible price div to an installment decoy while leaving <meta itemprop="price"> intact.
    decoy_html = re.sub(
        r'(<div\b[^>]*class=["\']price pc-component-non-used[^"\']*["\'][^>]*>).*?(</div>)',
        r"\1ЦЕНА 1 031 руб/мес\2",
        html,
        count=1,
        flags=re.S,
    )
    decoy_parsed = parser.parse_card(decoy_html, good_id="756942")
    assert decoy_parsed["price_rub"] is None
    assert "1 031" in decoy_parsed["price_text"]

    # OutOfStock must clear all active price fields to None.
    oos_html = html.replace("InStock", "OutOfStock")
    oos_parsed = parser.parse_card(oos_html, good_id="756942")
    assert oos_parsed["in_stock"] is False
    assert oos_parsed["price_rub"] is None
    assert oos_parsed["superprice_rub"] is None
    assert oos_parsed["corporate_price_rub"] is None


@pytest.mark.req("R-NO-FABRICATION")
@pytest.mark.parametrize(
    ("offers", "price", "healthy"),
    [
        pytest.param(
            '<span class="superprice">1 031</span><span>руб.</span><span> в месяц</span>',
            None,
            False,
            id="unit-two-siblings",
        ),
        pytest.param('<span class="superprice">1 031</span><b>руб</b>/мес', None, False, id="unit-bold-split"),
        pytest.param(
            '<span class="superprice">1 031</span><span></span><span>руб/мес</span>', None, False, id="unit-empty"
        ),
        pytest.param(
            '<span class="superprice">1 031</span><!-- подсказка --><span>руб/мес.</span>',
            None,
            False,
            id="unit-comment",
        ),
        pytest.param('<span class="superprice">1 031</span><em>руб/мес</em>', None, False, id="unit-em"),
        pytest.param('<span class="superprice">1 031</span> р./мес.', None, False, id="unit-abbrev"),
        pytest.param('<span class="superprice">1 031</span> руб. в мес.', None, False, id="unit-abbrev-full"),
        pytest.param(
            '<span class="superprice">1 031</span><span>руб/</span><span>мес</span>', None, False, id="unit-slash"
        ),
        pytest.param('<span class="superprice">1 031</span><a>руб/мес</a>', None, False, id="unit-link"),
        pytest.param(
            '<span class="superprice">1 031</span><span class="superprice"></span> руб/мес',
            None,
            False,
            id="unit-sibling-dup",
        ),
        pytest.param('<span class="superprice">1 031 руб/мес</span>', None, False, id="unit-self-contained"),
        pytest.param(
            '<span class="superprice">1 031 руб.</span><span>в месяц</span>', None, False, id="unit-after-currency"
        ),
        pytest.param('<span class="superprice">1 031</span><span> рублей в месяц</span>', None, False, id="unit-word"),
        pytest.param(
            '<span class="superprice">1 031</span><span>руб. <strong>в</strong> месяц</span>',
            None,
            False,
            id="unit-strong",
        ),
        pytest.param(
            '<span class="superprice">1&nbsp;137</span><span> ₽ </span><span> / мес.</span>',
            None,
            False,
            id="unit-real-amount",
        ),
        pytest.param('<span class="superprice">1 031</span> руб. / мес.', None, False, id="unit-ruble-month"),
        pytest.param(
            '<span class="superprice ">СУПЕРЦЕНА &mdash; <span class="nowrap">27 655 руб.</span></span><span>10.12</span><span>с 18:00</span>',
            27655.0,
            True,
            id="no-currency-date",
        ),
        pytest.param(
            '<span class="superprice ">СУПЕРЦЕНА &mdash; <span class="nowrap">27 655 руб.</span></span><span class="tooltip">Предоплата до 18:00, 10.12</span>',
            27655.0,
            True,
            id="date-neighbor",
        ),
        pytest.param(
            '<span class="superprice ">СУПЕРЦЕНА &mdash; <span class="nowrap">27 655 руб.</span></span><span>или 1 031 </span><span>₽ в месяц</span>',
            27655.0,
            True,
            id="amount-before-credit",
        ),
        pytest.param(
            '<span class="superprice ">СУПЕРЦЕНА &mdash; <span class="nowrap">27 655 руб.</span></span><div><span>руб/мес</span></div>',
            27655.0,
            True,
            id="separate-credit",
        ),
        pytest.param(
            '<span class="superprice ">СУПЕРЦЕНА &mdash; <span class="nowrap">27 655 руб.</span></span><a>платеж 1 031 руб/мес</a>',
            27655.0,
            True,
            id="credit-link",
        ),
        pytest.param(
            '<span class="superprice ">СУПЕРЦЕНА &mdash; <span class="nowrap">27 655 руб.</span></span><span>руб.</span><span>при оплате 10.12</span>',
            27655.0,
            True,
            id="date-in-partial",
        ),
        pytest.param(
            '<span class="superprice"></span><span class="superprice ">СУПЕРЦЕНА &mdash; <span class="nowrap">27 655 руб.</span></span>',
            27655.0,
            True,
            id="empty-before-valid",
        ),
        pytest.param(
            '<span class="superprice ">СУПЕРЦЕНА &mdash; <span class="nowrap">27 655 руб.</span></span><span class="superprice"></span>',
            27655.0,
            True,
            id="duplicate-blank",
        ),
        pytest.param(
            '<span class="superprice">20 000 и 3 500</span><span class="superprice"></span>',
            None,
            False,
            id="ambiguous-before-empty",
        ),
        pytest.param(
            '<span class="superprice"></span><span class="superprice">20 000 / 3 500</span>',
            None,
            False,
            id="ambiguous-after-empty",
        ),
        pytest.param(
            '<span class="superprice ">СУПЕРЦЕНА &mdash; <span class="nowrap">27 655 руб.</span></span><span class="superprice ">СУПЕРЦЕНА &mdash; <span class="nowrap">23 999 руб.</span></span>',
            None,
            False,
            id="different-siblings",
        ),
        pytest.param('<span class="superprice"></span><span>10.12 в 18:00</span>', None, True, id="empty-alone"),
        pytest.param('<span class="superprice">1 031</span>', 1031.0, True, id="regular-amount"),
        pytest.param(
            '<span class="superprice ">СУПЕРЦЕНА &mdash; <span class="nowrap">27 655 руб.</span></span><span hidden>руб/мес</span>',
            27655.0,
            True,
            id="hidden-unit",
        ),
        pytest.param(
            '<span class="superprice ">СУПЕРЦЕНА &mdash; <span class="nowrap">27 655 руб.</span></span><img src="x"><span>руб/мес</span>',
            27655.0,
            True,
            id="media-boundary",
        ),
        pytest.param(
            '<span class="superprice">1 031</span><span> руб.</span><span> за месяц</span>',
            None,
            False,
            id="monthly-za",
        ),
    ],
)
def test_card_monthly_unit_inline_ownership(offers: str, price: float | None, healthy: bool) -> None:
    html = load_text("card_i5_14600k.html")
    original = '<span class="superprice ">СУПЕРЦЕНА &mdash; <span class="nowrap">27 655 руб.</span></span>'
    assert original in html
    card = parser.parse_card(html.replace(original, offers))
    assert (card["price_rub"], card["superprice_rub"], card["corporate_price_rub"]) == (28509.0, price, 29363.0)
    assert bool(card["superprice_text"]) is not healthy


@pytest.mark.req("R-NIX-CONNECTOR.prices", "R-NO-FABRICATION")
@pytest.mark.parametrize(
    ("checked", "first_kind", "expected_price", "expected_corp"),
    [
        ("cheap", "fast", 24556.0, 25292.0),
        ("cheap", "cheap", 24556.0, 25292.0),
        ("fast", "cheap", 24591.0, 25329.0),
        ("fast", "fast", 24591.0, 25329.0),
    ],
)
def test_card_active_supply_type_checked_radio_wins_over_dom_order(
    checked: str, first_kind: str, expected_price: float, expected_corp: float
) -> None:
    """The checked supply-type radio selects the active retail and b/n prices regardless of DOM order."""
    html = load_text("card_i5_14600k.html")
    cheap_price = (
        '<div class="price pc-component-non-used pc-component-inactive goods-supply-type-cheap">'
        'ЦЕНА: <span class="nowrap">24 556 руб.</span></div>'
    )
    fast_price = (
        '<div class="price pc-component-non-used pc-component-inactive goods-supply-type-fast">'
        'ЦЕНА: <span class="nowrap">24 591 руб.</span></div>'
    )
    cheap_bn = (
        '<div class="price_bn pc-component-inactive goods-supply-type-cheap">'
        'за б/н юрлицам: <span class="nowrap">25 292 руб.</span></div>'
    )
    fast_bn = (
        '<div class="price_bn pc-component-inactive goods-supply-type-fast">'
        'за б/н юрлицам: <span class="nowrap">25 329 руб.</span></div>'
    )
    prices_pair = (cheap_price + fast_price) if first_kind == "cheap" else (fast_price + cheap_price)
    bn_pair = (cheap_bn + fast_bn) if first_kind == "cheap" else (fast_bn + cheap_bn)
    radios = (
        f'<input class="type-of-supply-input" type="radio" name="contact" value="cheap"'
        f'{' checked=""' if checked == "cheap" else ""} data-offer-type="null">'
        f'<input class="type-of-supply-input" type="radio" name="contact" value="fast"'
        f"{' checked=""' if checked == 'fast' else ''} data-offer-type='{{&quot;OfferID&quot;:1}}'>"
    )
    old_price = '<div class="price pc-component-non-used pc-component-inactive">ЦЕНА: <span class="nowrap">28 509 руб.</span></div>'
    old_bn = '<div class="price_bn pc-component-inactive">за б/н юрлицам: <span class="nowrap">29 363 руб.</span></div>'
    assert old_price in html and old_bn in html
    mutated = html.replace(old_price, prices_pair, 1).replace(old_bn, bn_pair + radios, 1)
    mutated = mutated.replace('content="28509"', f'content="{int(expected_price)}"', 1)

    parsed = parser.parse_card(mutated, good_id="756942")
    assert parsed["price_rub"] == expected_price
    assert parsed["corporate_price_rub"] == expected_corp


@pytest.mark.req("R-NIX-CONNECTOR.prices")
def test_card_empty_superprice_span_in_earlier_branch_div_does_not_hide_later_superprice() -> None:
    """An empty .superprice span inside an earlier branch div must not stop lookup before a later div."""
    html = load_text("card_i5_14600k.html")
    original = '<span class="superprice ">СУПЕРЦЕНА &mdash; <span class="nowrap">27 655 руб.</span></span>'
    assert original in html
    earlier_branch = '<div class="goods-offer-msk"><span class="superprice"></span></div>'
    mutated = html.replace(original, f"{earlier_branch}<div class='goods-offer-msk'>{original}</div>", 1)

    parsed = parser.parse_card(mutated, good_id="756942")
    assert parsed["price_rub"] == 28509.0
    assert parsed["superprice_rub"] == 27655.0
    assert parsed["superprice_text"] == ""


@pytest.mark.req("R-NIX-CONNECTOR.isolation", "R-NAV-HOSTS")
@pytest.mark.parametrize(
    ("html_snippet", "expected_gid", "expected_url"),
    [
        (
            '<div id="goods_offers" data-url="https://www.nix.ru/goods.php?view=offers&amp;good_id=756942&amp;hash=abc" class="goods-supply-type-cheap"></div>',
            "756942",
            "https://www.nix.ru/goods.php?view=offers&good_id=756942&hash=abc",
        ),
        (
            '<div class="x" data-url="https://nix.ru/goods.php?view=offers&amp;good_id=756942" id="goods_offers"></div>',
            "756942",
            "https://nix.ru/goods.php?view=offers&good_id=756942",
        ),
        (
            '<template><div id="goods_offers" data-url="https://www.nix.ru/goods.php?view=offers&amp;good_id=756942"></div></template>',
            "756942",
            None,
        ),
        (
            '<div id="goods_offers" data-url="http://www.nix.ru/goods.php?view=offers&amp;good_id=756942"></div>',
            "756942",
            None,
        ),
        (
            '<div id="goods_offers" data-url="https://www.nix.ru/goods.php?view=offers&amp;good_id=756942#frag"></div>',
            "756942",
            None,
        ),
        (
            '<div id="goods_offers" data-url="https://www.nix.ru/goods.php?view=offers&amp;good_id=123456"></div>',
            "756942",
            None,
        ),
        (
            '<div id="goods_offers" data-url="https://evil.example/goods.php?view=offers&amp;good_id=756942"></div>',
            "756942",
            None,
        ),
        (
            '<div id="goods_offers" data-url="https://www.nix.ru/goods.php?view=offers&amp;good_id=756942&amp;good_id=&amp;view="></div>',
            "756942",
            None,
        ),
        (
            '<div id="goods_offers" data-url="https://www.nix.ru/goods.php?view=offers&amp;good_id=756942&amp;good_id="></div>',
            "756942",
            None,
        ),
    ],
)
def test_extract_offers_url_validates_host_scheme_path_and_good_id(
    html_snippet: str, expected_gid: str, expected_url: str | None
) -> None:
    assert parser.extract_offers_url(html_snippet, expected_good_id=expected_gid) == expected_url


@pytest.mark.req("R-NIX-CONNECTOR.prices", "R-NIX-CONNECTOR.isolation")
def test_parse_offers_fragment_and_merge_live_offers_preserve_static_metadata() -> None:
    static_card = parser.parse_card(load_text("card_i5_14600k.html"), good_id="756942")
    fragment = (
        '<div id="goods_prices" itemprop="offers" itemscope itemtype="http://schema.org/Offer">'
        '<meta id="meta_price" itemprop="price" content="24556" />'
        '<link itemprop="availability" href="http://schema.org/InStock" />'
        '<div id="add_to_cart" class="btn CanBeSold" data-good_id="756942">'
        '<div class="price goods-supply-type-fast">ЦЕНА: <span>24 591 руб.</span></div>'
        '<div class="price goods-supply-type-cheap">ЦЕНА: <span>24 556 руб.</span></div>'
        '<div class="price_bn goods-supply-type-cheap">за б/н юрлицам: <span>25 292 руб.</span></div>'
        '<input class="type-of-supply-input" type="radio" value="cheap" checked="">'
        '<input class="type-of-supply-input" type="radio" value="fast">'
        "</div></div>"
        '<div class="goods-offer-msk"><span class="superprice">СУПЕРЦЕНА — <span>23 820 руб.</span></span></div>'
    )
    offers = parser.parse_offers_fragment(fragment, expected_good_id="756942")
    assert offers["status"] == parser.ParseStatus.OK
    merged = parser.merge_live_offers(static_card, offers)
    assert (merged["price_rub"], merged["superprice_rub"], merged["corporate_price_rub"]) == (
        24556.0,
        23820.0,
        25292.0,
    )
    assert merged["title"] == static_card["title"]
    assert merged["brand"] == static_card["brand"]
    assert merged["sku"] == static_card["sku"]
    assert merged["specs"] == static_card["specs"]
    assert merged["url"] == static_card["url"]
    assert merged["image"] == static_card["image"]

    wrong = parser.parse_offers_fragment(fragment.replace("756942", "999999"), expected_good_id="756942")
    assert wrong["status"] == parser.ParseStatus.CARD_MISMATCH
    assert parser.parse_offers_fragment("<div>nothing here</div>", expected_good_id="756942")["status"] == (
        parser.ParseStatus.EMPTY_CARD
    )


@pytest.mark.req("R-NIX-CONNECTOR.prices", "R-NO-FABRICATION")
@pytest.mark.parametrize("mode", ["wrapper_class_only", "outer_radio"])
def test_active_supply_type_reads_goods_offers_wrapper_and_outer_radios(mode: str) -> None:
    """Supply selection must inspect #goods_offers wrapper class and radios outside #goods_prices."""
    inner_prices = (
        '<div id="goods_prices" itemprop="offers" itemscope itemtype="http://schema.org/Offer">'
        '<meta id="meta_price" itemprop="price" content="24556" />'
        '<link itemprop="availability" href="http://schema.org/InStock" />'
        '<div id="add_to_cart" class="btn CanBeSold" data-good_id="756942">'
        '<div class="price goods-supply-type-fast">ЦЕНА: <span>24 591 руб.</span></div>'
        '<div class="price goods-supply-type-cheap">ЦЕНА: <span>24 556 руб.</span></div>'
        '<div class="price_bn goods-supply-type-fast">за б/н юрлицам: <span>25 329 руб.</span></div>'
        '<div class="price_bn goods-supply-type-cheap">за б/н юрлицам: <span>25 292 руб.</span></div>'
        "</div></div>"
    )
    if mode == "wrapper_class_only":
        fragment = f'<div id="goods_offers" class="goods-supply-type-cheap">{inner_prices}</div>'
    else:
        fragment = (
            f"{inner_prices}"
            '<div class="supply-controls">'
            '<input class="type-of-supply-input" type="radio" name="contact" value="cheap" checked="">'
            '<input class="type-of-supply-input" type="radio" name="contact" value="fast">'
            "</div>"
        )
    offers = parser.parse_offers_fragment(fragment, expected_good_id="756942")
    assert offers["status"] == parser.ParseStatus.OK
    assert offers["price_rub"] == 24556.0
    assert offers["corporate_price_rub"] == 25292.0
