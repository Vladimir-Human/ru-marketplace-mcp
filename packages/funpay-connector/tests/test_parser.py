"""Offline parser, currency, privacy, host/port, and card-ID tests for FunPay.com."""

from __future__ import annotations

import json
import pathlib
import re
from typing import Any

import pytest
from fastmcp.tools import Tool
from funpay_connector import parser, server
from mcp_core.output_schema import registered_tools

FIXTURES = pathlib.Path(__file__).resolve().parent / "fixtures"

_SENSITIVE_FIELD_RE = re.compile(
    r"user|author|name|phone|e_?mail|contact|reviewer|owner|^(?:seller|vendor|merchant|shop|agent|publisher)$|(?:^|_)inn$",
    re.IGNORECASE,
)


def _walk_schema_fields(schema: Any, model: str = "$output") -> list[str]:
    found: list[str] = []
    if isinstance(schema, dict):
        for field_name in schema.get("properties", {}):
            found.append(f"{model}.{field_name}")
        for key, value in schema.items():
            if key in {"$defs", "definitions"}:
                for def_name, body in value.items():
                    found.extend(_walk_schema_fields(body, def_name))
            elif key == "properties":
                for field_name, body in value.items():
                    found.extend(_walk_schema_fields(body, f"{model}.{field_name}"))
            else:
                found.extend(_walk_schema_fields(value, model))
    elif isinstance(schema, list):
        for item in schema:
            found.extend(_walk_schema_fields(item, model))
    return found


@pytest.mark.req("R-FUNPAY-CONNECTOR.games-and-lots")
def test_parse_promo_filter_and_select_section() -> None:
    payload = json.loads((FIXTURES / "promo_filter_steam.json").read_text(encoding="utf-8"))
    games = parser.parse_promo_filter_games(payload["html"])
    assert len(games) == 4
    steam = games[0]
    assert steam.game == "Steam"
    assert steam.game_id == 45
    assert any(s.section_id == 1008 and s.category == "Ключи" for s in steam.sections)
    assert any(s.section_id == 1405 and s.category == "Оффлайн активации" for s in steam.sections)

    chosen_game, chosen_sec, rem = parser.select_section_for_query(games, "Steam ключи Cyberpunk")
    assert chosen_game.game == "Steam"
    assert chosen_sec.section_id == 1008
    assert chosen_sec.section_type == "lots"
    assert rem == ["cyberpunk"]

    assert parser.parse_promo_filter_games("") == []


@pytest.mark.req("R-FUNPAY-CONNECTOR.games-and-lots")
def test_parse_lots_and_chips_fixtures_delivery_clarity() -> None:
    lots_html = (FIXTURES / "lots_steam_keys.html").read_text(encoding="utf-8")
    lots, game, category, unit, has_tbl = parser.parse_section_page(lots_html, section_id=1008, section_type="lots")
    assert has_tbl is True
    assert game == "Steam"
    assert category == "Ключи"
    assert unit is None
    assert len(lots) == 4
    first = lots[0]
    assert first.offer_id == "82796224"
    assert first.price_rub == 2.75
    assert first.price_native == 2.75
    assert first.currency == "RUB"
    assert first.auto_delivery is True
    assert first.delivery_type == "цифровой ключ"
    assert first.region == "global"
    assert first.seller_rating is None
    assert first.seller_review_count == 6

    rated = next(it for it in lots if it.offer_id == "83461197")
    assert rated.price_rub == 720.08
    assert rated.seller_rating == 5.0
    assert rated.seller_review_count == 3135

    chips_html = (FIXTURES / "chips_aion.html").read_text(encoding="utf-8")
    chips, c_game, c_cat, c_unit, c_tbl = parser.parse_section_page(chips_html, section_id=6, section_type="chips")
    assert c_tbl is True
    assert c_game == "Aion (RU)"
    assert c_cat == "Кинары"
    assert c_unit == "1кк"
    assert len(chips) == 3
    assert chips[0].offer_kind == "chips"
    assert chips[0].unit_label == "1кк"
    assert chips[0].delivery_type == "Игровая валюта"
    assert chips[0].server == "Асгард"
    assert chips[0].side == "Элийцы"
    assert chips[0].price_rub == 0.78


@pytest.mark.req("R-FUNPAY-CONNECTOR.currency-and-privacy")
@pytest.mark.parametrize(
    ("raw", "hint", "exp_rub", "exp_native", "exp_cur"),
    [
        ("549.90 ₽", None, 549.9, 549.9, "RUB"),
        ("от 2.76 ₽", None, 2.76, 2.76, "RUB"),
        ("12.50 $", None, None, 12.5, "USD"),
        ("9.99 €", None, None, 9.99, "EUR"),
        ("450 ₴", None, None, 450.0, "UAH"),
        ("3 500 ₸", None, None, 3500.0, "KZT"),
        ("15.00 $", "rub", None, 15.0, "USD"),
        ("9.99 €", "rub", None, 9.99, "EUR"),
        ("19.99", "usd", None, 19.99, "USD"),
        ("0 ₽", None, None, None, None),
        ("-50 ₽", None, None, None, None),
        ("100", None, None, None, None),
        ("скидка 20%", None, None, None, None),
        ("", None, None, None, None),
    ],
)
def test_currency_discipline_never_puts_non_rub_or_zero_in_price_rub(
    raw: str,
    hint: str | None,
    exp_rub: float | None,
    exp_native: float | None,
    exp_cur: str | None,
) -> None:
    p_rub, p_nat, cur = parser.parse_price_and_currency(raw, currency_hint=hint)
    assert p_rub == exp_rub
    assert p_nat == exp_native
    assert cur == exp_cur


@pytest.mark.req("R-FUNPAY-CONNECTOR.currency-and-privacy")
def test_non_rub_section_html_keeps_price_rub_none() -> None:
    lots_html = (FIXTURES / "lots_steam_keys.html").read_text(encoding="utf-8")
    usd_html = lots_html.replace('<span class="unit">₽</span>', '<span class="unit">$</span>')
    items, *_ = parser.parse_section_page(usd_html, section_id=1008, section_type="lots")
    assert items
    for it in items:
        assert it.price_rub is None
        assert it.price_native is not None and it.price_native > 0
        assert it.currency == "USD"


@pytest.mark.req("R-FUNPAY-CONNECTOR.currency-and-privacy")
def test_output_schemas_and_fixtures_exclude_personal_data() -> None:
    tools = registered_tools(server.mcp)
    assert {t.name for t in tools} == {"funpay_search", "funpay_card"}
    hits: list[str] = []
    for tool in tools:
        original = Tool.from_function(tool.fn).output_schema
        for schema in (original, tool.output_schema):
            assert schema is not None
            for path in _walk_schema_fields(schema, tool.name):
                if _SENSITIVE_FIELD_RE.search(path.rsplit(".", 1)[-1]):
                    hits.append(f"{tool.name}:{path}")
    assert not hits, f"Sensitive personal field names found in FunPay output schema: {hits}"

    for fpath in sorted(FIXTURES.glob("*.html")):
        raw = fpath.read_text(encoding="utf-8")
        assert "sfunpay.com/s/avatar/" not in raw, f"unscrubbed avatar URL in {fpath.name}"
        assert "notmeangel" not in raw and "TheBSG" not in raw and "Sulineya" not in raw and "LuterGame" not in raw
        assert not re.search(r"/users/[1-9]\d*/", raw), f"unscrubbed user profile link in {fpath.name}"
        assert not re.search(r'data-seller="[1-9]\d*"', raw), f"unscrubbed data-seller in {fpath.name}"


@pytest.mark.req("R-FUNPAY-CONNECTOR.hosts-card-id-and-oos")
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("82796224", ("lots", "82796224")),
        ("lot:82796224", ("lots", "82796224")),
        ("19342145-6-6-1415-4", ("chips", "19342145-6-6-1415-4")),
        ("chip:19342145-6-6-1415-4", ("chips", "19342145-6-6-1415-4")),
        ("https://funpay.com/lots/offer?id=82796224", ("lots", "82796224")),
        ("https://www.funpay.com:443/en/lots/offer?id=82796224", ("lots", "82796224")),
        ("http://funpay.com:80/chips/offer?id=19342145-6-6-1415-4", ("chips", "19342145-6-6-1415-4")),
        # Rejected inputs: off-host, fetch-only subdomains, userinfo, dots, control chars, bad ports, traversal
        ("https://sfunpay.com/lots/offer?id=82796224", None),
        ("https://support.funpay.com/lots/offer?id=82796224", None),
        ("https://funpay.com.evil.com/lots/offer?id=82796224", None),
        ("https://user:pass@funpay.com/lots/offer?id=82796224", None),
        ("https://funpay.com:8443/lots/offer?id=82796224", None),
        ("http://funpay.com:8080/lots/offer?id=82796224", None),
        ("https://funpay.com:/lots/offer?id=82796224", None),
        ("https://.funpay.com/lots/offer?id=82796224", None),
        ("https://funpay.com./lots/offer?id=82796224", None),
        ("https://funpay..com/lots/offer?id=82796224", None),
        ("https://funpay.com/lots/../account/offer?id=82796224", None),
        ("https://funpay.com/lots/offer?id=82796224\r\nX-Injected:1", None),
        ("https://funpay.com/lots/offer?id=12345\n", None),
        ("https://funpay.com/lots/offer?id=12345\r", None),
        ("\t82796224", None),
        ("https://funpay.com/lots/offer?id=82796224\x00", None),
        ("//funpay.com/lots/offer?id=82796224", None),
        ("https://funpay.com\\@evil.com/lots/offer?id=82796224", None),
        ("0000", None),
    ],
)
def test_strict_host_port_and_offer_ref_validation(raw: str, expected: tuple[str, str] | None) -> None:
    assert parser.extract_offer_ref(raw) == expected


@pytest.mark.req("R-FUNPAY-CONNECTOR.hosts-card-id-and-oos")
def test_parse_card_fixtures_id_verification_and_oos() -> None:
    auto_html = (FIXTURES / "card_steam_key_auto.html").read_text(encoding="utf-8")
    card, warns = parser.parse_offer_card(auto_html, requested_kind="lots", requested_id="82796224")
    assert not warns
    assert card.offer_id == "82796224"
    assert card.price_rub == 2.76
    assert card.auto_delivery is True
    assert card.delivery_type == "Цифровой ключ"
    assert card.region == "Global"
    assert card.availability == "active"
    assert card.in_stock is True
    assert card.seller_rating is None
    assert card.seller_review_count == 6
    assert all(p.label != "Останется оплатить" for p in card.params)

    rated_html = (FIXTURES / "card_rated_key.html").read_text(encoding="utf-8")
    rated, r_warns = parser.parse_offer_card(rated_html, requested_kind="lots", requested_id="83461197")
    assert not r_warns
    assert rated.seller_rating == 5.0
    assert rated.seller_review_count == 3135

    chips_html = (FIXTURES / "card_chips_aion.html").read_text(encoding="utf-8")
    chips, c_warns = parser.parse_offer_card(chips_html, requested_kind="chips", requested_id="19342145-6-6-1415-4")
    assert not c_warns
    assert chips.unit_label == "1кк"
    assert chips.price_rub == 0.78
    assert chips.delivery_type == "Игровая валюта"

    # Mismatched ID must raise ValueError (mapped to ParserDriftError, uncached).
    with pytest.raises(ValueError, match="does not match requested"):
        parser.parse_offer_card(auto_html, requested_kind="lots", requested_id="99999999")

    # Missing ID must raise ValueError.
    stripped = auto_html.replace('data-offer="lot:82796224"', "").replace("offer?id=82796224", "offer?x=0")
    with pytest.raises(ValueError, match="lacks verifiable"):
        parser.parse_offer_card(stripped, requested_kind="lots", requested_id="82796224")

    # OOS card clears ALL prices & promos and keeps healthy info note.
    oos_html = auto_html.replace("3 шт.", "0 шт.")
    oos_card, oos_warns = parser.parse_offer_card(oos_html, requested_kind="lots", requested_id="82796224")
    assert oos_card.availability == "out_of_stock"
    assert oos_card.in_stock is False
    assert oos_card.price_rub is None
    assert oos_card.price_native is None
    assert oos_card.currency is None
    assert oos_card.old_price_rub is None
    assert any(w.startswith("info: out_of_stock") for w in oos_warns)

    # Nested alert <div> must not drop inactive notice even if a submit button is present.
    nested_alert = auto_html.replace(
        '<div class="page-content">',
        '<div class="page-content"><div class="alert alert-danger"><div>Icon</div> Предложение не активно</div>',
        1,
    )
    inact_card, inact_warns = parser.parse_offer_card(nested_alert, requested_kind="lots", requested_id="82796224")
    assert inact_card.availability == "inactive"
    assert inact_card.in_stock is False
    assert inact_card.price_rub is None
    assert inact_card.price_native is None
    assert any(w.startswith("info: inactive") for w in inact_warns)


@pytest.mark.req("R-FUNPAY-CONNECTOR.games-and-lots")
def test_funpay_trap_cues_oos_row_and_mixed_currency_sort() -> None:
    from funpay_connector.card_parser import _extract_payment_price

    # Search row with 0 stock clears price, and trap cues in title surface delivery_type (negations ignored).
    html = """
    <div class="tc">
      <a href="https://funpay.com/lots/offer?id=100001" class="tc-item">
        <div class="tc-desc"><div class="tc-desc-text">Cyberpunk 2077 — Оффлайн активация / Общий аккаунт Steam</div></div>
        <div class="tc-amount">0 шт.</div>
        <div class="tc-price"><div>999 <span class="unit">₽</span></div></div>
      </a>
      <a href="https://funpay.com/lots/offer?id=100002" class="tc-item">
        <div class="tc-desc"><div class="tc-desc-text">Cyberpunk 2077 — не аренда, не оффлайн, чистый ключ</div></div>
        <div class="tc-price"><div>500 <span class="unit">₽</span></div></div>
      </a>
      <a href="https://funpay.com/lots/offer?id=100003" class="tc-item">
        <div class="tc-desc"><div class="tc-desc-text">Cyberpunk 2077 — USD listing</div></div>
        <div class="tc-price"><div>10 <span class="unit">$</span></div></div>
      </a>
    </div>
    """
    items, *_ = parser.parse_section_page(html, section_id=976, section_type="lots")
    by_id = {it.offer_id: it for it in items}
    assert by_id["100001"].in_stock is False
    assert by_id["100001"].price_rub is None and by_id["100001"].price_native is None
    assert by_id["100001"].delivery_type == "Оффлайн активация"
    assert by_id["100002"].delivery_type is None

    # price_asc keeps RUB offers ahead of non-RUB instead of ranking 10 USD < 500 RUB.
    ordered = parser.filter_and_sort_items(items, sort="price_asc")
    assert [it.offer_id for it in ordered] == ["100002", "100003", "100001"]

    # Payment select fallback never compares EUR against USD raw numbers.
    mixed_opts = [
        {"value": "1", "data_cy": "eur", "data_unit": "€", "data_content": '<span class="payment-value">9.50 €</span>'},
        {"value": "2", "data_cy": "usd", "data_unit": "$", "data_content": '<span class="payment-value">8.00 $</span>'},
        {"value": "3", "data_cy": "eur", "data_unit": "€", "data_content": '<span class="payment-value">9.00 €</span>'},
    ]
    assert _extract_payment_price(mixed_opts) == (None, 9.0, "EUR")
