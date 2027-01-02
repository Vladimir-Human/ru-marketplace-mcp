"""Offline parser, host/port validation, weighted produce and Node+jsdom extractor tests for Yandex Eda Retail."""

from __future__ import annotations

import copy
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from mcp_core import resilience as R
from yandex_eda_connector import parser
from yandex_eda_connector.shape_reference import CARD_REQUIRED_KEYS, SEARCH_REQUIRED_KEYS

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def _load(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


@pytest.mark.req("R-YANDEX-EDA-CONNECTOR.hosts-and-identity")
@pytest.mark.parametrize(
    ("raw", "place_slug", "expected"),
    [
        (
            "perekryostok_dn3hm/09fe3ce5-77db-4edd-ab53-18beabd501ba",
            None,
            ("perekryostok_dn3hm", "09fe3ce5-77db-4edd-ab53-18beabd501ba"),
        ),
        (
            "perekryostok_dn3hm:09fe3ce5-77db-4edd-ab53-18beabd501ba",
            None,
            ("perekryostok_dn3hm", "09fe3ce5-77db-4edd-ab53-18beabd501ba"),
        ),
        (
            "09fe3ce5-77db-4edd-ab53-18beabd501ba",
            "perekryostok_dn3hm",
            ("perekryostok_dn3hm", "09fe3ce5-77db-4edd-ab53-18beabd501ba"),
        ),
        (
            "https://eda.yandex.ru/retail/perekrestok/product/09fe3ce5-77db-4edd-ab53-18beabd501ba?placeSlug=perekryostok_dn3hm",
            None,
            ("perekryostok_dn3hm", "09fe3ce5-77db-4edd-ab53-18beabd501ba"),
        ),
        (
            "https://eda.yandex.ru:443/retail/perekrestok/product/09fe3ce5-77db-4edd-ab53-18beabd501ba?placeSlug=perekryostok_dn3hm",
            None,
            ("perekryostok_dn3hm", "09fe3ce5-77db-4edd-ab53-18beabd501ba"),
        ),
        (
            "http://eda.yandex.ru:80/moscow/retail/perekrestok/product/09fe3ce5-77db-4edd-ab53-18beabd501ba?placeSlug=perekryostok_dn3hm",
            None,
            ("perekryostok_dn3hm", "09fe3ce5-77db-4edd-ab53-18beabd501ba"),
        ),
        # Reject off-host, fetch-only API hosts, userinfo, dots, control chars, bad ports, traversal
        (
            "https://dc.eda.yandex.net/retail/perekrestok/product/09fe3ce5-77db-4edd-ab53-18beabd501ba?placeSlug=perekryostok_dn3hm",
            None,
            None,
        ),
        (
            "https://evil.example/retail/perekrestok/product/09fe3ce5-77db-4edd-ab53-18beabd501ba?placeSlug=perekryostok_dn3hm",
            None,
            None,
        ),
        (
            "https://eda.yandex.ru./retail/perekrestok/product/09fe3ce5-77db-4edd-ab53-18beabd501ba?placeSlug=perekryostok_dn3hm",
            None,
            None,
        ),
        (
            "https://.eda.yandex.ru/retail/perekrestok/product/09fe3ce5-77db-4edd-ab53-18beabd501ba?placeSlug=perekryostok_dn3hm",
            None,
            None,
        ),
        (
            "https://eda..yandex.ru/retail/perekrestok/product/09fe3ce5-77db-4edd-ab53-18beabd501ba?placeSlug=perekryostok_dn3hm",
            None,
            None,
        ),
        (
            "https://user:pass@eda.yandex.ru/retail/perekrestok/product/09fe3ce5-77db-4edd-ab53-18beabd501ba?placeSlug=perekryostok_dn3hm",
            None,
            None,
        ),
        (
            "https://eda.yandex.ru:8443/retail/perekrestok/product/09fe3ce5-77db-4edd-ab53-18beabd501ba?placeSlug=perekryostok_dn3hm",
            None,
            None,
        ),
        (
            "https://eda.yandex.ru:80/retail/perekrestok/product/09fe3ce5-77db-4edd-ab53-18beabd501ba?placeSlug=perekryostok_dn3hm",
            None,
            None,
        ),
        (
            "http://eda.yandex.ru:443/retail/perekrestok/product/09fe3ce5-77db-4edd-ab53-18beabd501ba?placeSlug=perekryostok_dn3hm",
            None,
            None,
        ),
        ("perekryostok_dn3hm/09fe3ce5\r\n-bad", None, None),
        ("perekryostok_dn3hm/09fe3ce5-77db-4edd-ab53-18beabd501ba\n", None, None),
        (
            "\thttps://eda.yandex.ru/retail/perekrestok/product/09fe3ce5-77db-4edd-ab53-18beabd501ba?placeSlug=perekryostok_dn3hm",
            None,
            None,
        ),
        ("09fe3ce5-77db-4edd-ab53-18beabd501ba", "perekryostok_dn3hm\r", None),
        ("perekryostok_dn3hm/../secret", None, None),
        ("09fe3ce5-77db-4edd-ab53-18beabd501ba", None, None),
    ],
)
def test_eda_host_port_and_reference_validation(
    raw: str, place_slug: str | None, expected: tuple[str, str] | None
) -> None:
    assert parser.parse_card_reference(raw, place_slug=place_slug) == expected


@pytest.mark.req("R-YANDEX-EDA-CONNECTOR.prices")
def test_eda_search_fixtures_weighted_produce_and_empty_header() -> None:
    apples = _load("search_apples.json")
    assert R.shape_drift_warning(apples, SEARCH_REQUIRED_KEYS, source="yandex_eda_search") is None
    items, stores_count, warnings, is_empty = parser.parse_fts_search_response(apples, limit=20)
    assert is_empty is False
    assert stores_count >= 1
    assert R.health_warnings(warnings) == []

    granny = next(it for it in items if it.product_id == "72fe49b0-5f8a-46b9-afaa-47e6012bdab8")
    assert granny.price_rub == 110.0
    assert granny.old_price_rub == 176.0
    assert granny.discount_percent == 38
    assert granny.is_weighted is True
    assert granny.pack_amount == 1.1
    assert granny.pack_unit == "kg"
    assert granny.unit_price_rub == 100.0
    assert granny.unit_price_unit == "₽/кг"
    assert granny.in_stock == 8
    assert granny.approval_percent == 92
    assert granny.review_count == 1785
    assert granny.card_handle == f"{granny.place_slug}/72fe49b0-5f8a-46b9-afaa-47e6012bdab8"

    # Non-shop restaurants are strictly excluded
    mixed = copy.deepcopy(apples)
    mixed["blocks"][0]["payload"].append(
        {
            "slug": "burger_king_1",
            "title": "Burger King",
            "business": "restaurant",
            "available": True,
            "items": [{"id": "r-1", "public_id": "r-1", "title": "Яблочный пирожок", "decimal_price": "99"}],
        }
    )
    items_m, _, _, _ = parser.parse_fts_search_response(mixed, limit=50)
    assert all(it.place_slug != "burger_king_1" for it in items_m)

    # Empty search banner drops suggested fallback stores cleanly
    empty_payload = _load("search_empty.json")
    empty_payload["blocks"][0]["payload"] = [
        {"slug": "perekryostok_dn3hm", "title": "Перекрёсток", "business": "shop", "items": []}
    ]
    e_items, e_stores, e_warn, e_is_empty = parser.parse_fts_search_response(empty_payload)
    assert e_is_empty is True and e_items == [] and e_stores == 0 and e_warn == []


@pytest.mark.req("R-YANDEX-EDA-CONNECTOR.prices")
def test_eda_oos_zero_plus_and_card_fixtures() -> None:
    milk_card_raw = _load("card_milk.json")
    assert R.shape_drift_warning(milk_card_raw, CARD_REQUIRED_KEYS, source="yandex_eda_card") is None
    card, warn = parser.parse_card_response(
        milk_card_raw,
        requested_place_slug="perekryostok_dn3hm",
        requested_public_id="09fe3ce5-77db-4edd-ab53-18beabd501ba",
        tier="cdp_fetch",
    )
    assert R.health_warnings(warn) == []
    assert card.price_rub == 125.0
    assert card.old_price_rub is None
    assert card.in_stock == 6
    assert card.brand == "Простоквашино"
    assert card.calories_per_100g == 53.0
    assert card.protein_per_100g == 3.0
    assert card.fat_per_100g == 2.5
    assert card.carbs_per_100g == 4.7
    assert card.ingredients == "Молоко нормализованное."

    apples_card_raw = _load("card_apples.json")
    acard, awarn = parser.parse_card_response(
        apples_card_raw,
        requested_place_slug="pyaterochka_pocwr",
        requested_public_id="72fe49b0-5f8a-46b9-afaa-47e6012bdab8",
        tier="cdp_fetch",
    )
    assert R.health_warnings(awarn) == []
    assert acard.price_rub == 110.0
    assert acard.old_price_rub == 176.0
    assert acard.discount_percent == 38

    # OOS card clears stale prices, old_price, discount_percent and unit_price
    oos_card_raw = copy.deepcopy(apples_card_raw)
    oos_card_raw["menu_item"]["available"] = False
    oos_card_raw["menu_item"]["inStock"] = 0
    oos_card, oos_warn = parser.parse_card_response(
        oos_card_raw,
        requested_place_slug="pyaterochka_pocwr",
        requested_public_id="72fe49b0-5f8a-46b9-afaa-47e6012bdab8",
        tier="cdp_fetch",
    )
    assert oos_card.is_available is False
    assert oos_card.price_rub is None
    assert oos_card.old_price_rub is None
    assert oos_card.discount_percent is None
    assert oos_card.unit_price_rub is None
    assert R.health_warnings(oos_warn) == []
    assert any(w.startswith("info:out_of_stock:") for w in oos_warn)

    # Bogus promoPrice > price must keep everyday base price (never inflate price_rub)
    inflated_raw = copy.deepcopy(apples_card_raw)
    inflated_raw["menu_item"]["price"] = 100
    inflated_raw["menu_item"]["decimalPrice"] = "100.00"
    inflated_raw["menu_item"]["promoPrice"] = 150
    inflated_raw["menu_item"]["decimalPromoPrice"] = "150.00"
    inflated_card, _ = parser.parse_card_response(
        inflated_raw,
        requested_place_slug="pyaterochka_pocwr",
        requested_public_id="72fe49b0-5f8a-46b9-afaa-47e6012bdab8",
        tier="cdp_fetch",
    )
    assert inflated_card.price_rub == 100.0
    assert inflated_card.old_price_rub is None
    assert inflated_card.discount_percent is None

    # Conditional Plus promo separates plus_price_rub from everyday price_rub
    plus_card_raw = copy.deepcopy(apples_card_raw)
    plus_card_raw["menu_item"]["promoTypes"] = [{"type": "yandex_plus", "name": "С Я.Пэй и Плюсом"}]
    pcard, pwarn = parser.parse_card_response(
        plus_card_raw,
        requested_place_slug="pyaterochka_pocwr",
        requested_public_id="72fe49b0-5f8a-46b9-afaa-47e6012bdab8",
        tier="cdp_fetch",
    )
    assert pcard.price_rub == 176.0
    assert pcard.plus_price_rub == 110.0
    assert pcard.old_price_rub is None
    assert pcard.discount_percent is None
    assert R.health_warnings(pwarn) == []


@pytest.mark.req("R-YANDEX-EDA-CONNECTOR.hosts-and-identity")
def test_eda_card_strict_id_and_place_mismatch() -> None:
    milk_card_raw = _load("card_milk.json")
    with pytest.raises(ValueError, match="ID mismatch"):
        parser.parse_card_response(
            milk_card_raw,
            requested_place_slug="perekryostok_dn3hm",
            requested_public_id="11111111-1111-1111-1111-111111111111",
            tier="cdp_fetch",
        )
    with_place = copy.deepcopy(milk_card_raw)
    with_place.setdefault("place", {})["slug"] = "perekryostok_dn3hm"
    with pytest.raises(ValueError, match="place_slug mismatch"):
        parser.parse_card_response(
            with_place,
            requested_place_slug="other_store_slug",
            requested_public_id="09fe3ce5-77db-4edd-ab53-18beabd501ba",
            tier="cdp_fetch",
        )


@pytest.mark.req("R-YANDEX-EDA-CONNECTOR.js-and-transport")
def test_eda_card_fetch_js_returns_json_string_and_enforces_utf8_byte_cap_in_node() -> None:
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node not installed on PATH")

    js_source = parser.build_card_fetch_js(
        "perekryostok_dn3hm",
        "09fe3ce5-77db-4edd-ab53-18beabd501ba",
        lat=55.7602,
        lon=37.6085,
        max_body_bytes=30,
    )
    assert "JSON.stringify" in js_source
    assert "new TextEncoder().encode(text).length" in js_source

    # Execute the real generated JS inside Node with:
    # (1) valid small JSON response -> must return typeof === 'string' and parse as JSON
    # (2) 20 Cyrillic chars (20 JS chars < 30, BUT 40 UTF-8 bytes > 30!) -> MUST trigger oversized=true!
    # (3) SmartCaptcha page URL (/showcaptcha) -> MUST return smartcaptcha=true without calling fetch!
    harness = f"""
    const fn = ({js_source});
    (async () => {{
        globalThis.location = {{ href: 'https://eda.yandex.ru/moscow/retail', pathname: '/moscow/retail' }};
        globalThis.document = {{ title: 'Яндекс Еда', querySelector: () => null }};
        globalThis.fetch = async () => ({{
            ok: true,
            status: 200,
            headers: {{ get: (k) => k === 'content-type' ? 'application/json' : '' }},
            text: async () => '{{"ok":1}}',
        }});
        const r1 = await fn();
        if (typeof r1 !== 'string') throw new Error('expected JSON string, got ' + typeof r1);
        const p1 = JSON.parse(r1);

        // 20 Cyrillic letters = 20 UTF-16 code units (< 30) but 40 UTF-8 bytes (> 30)!
        globalThis.fetch = async () => ({{
            ok: true,
            status: 200,
            headers: {{ get: () => '' }},
            text: async () => 'абвгдеёжзийклмнопрст',
        }});
        const r2 = await fn();
        if (typeof r2 !== 'string') throw new Error('expected JSON string on oversize');
        const p2 = JSON.parse(r2);

        // SmartCaptcha page
        globalThis.location = {{ href: 'https://eda.yandex.ru/showcaptcha?retpath=1', pathname: '/showcaptcha' }};
        globalThis.fetch = async () => {{ throw new Error('must not fetch on showcaptcha'); }};
        const r3 = await fn();
        const p3 = JSON.parse(r3);

        process.stdout.write(JSON.stringify({{ p1, p2, p3 }}));
    }})().catch(e => {{ console.error(e); process.exit(1); }});
    """
    proc = subprocess.run(
        [node_bin, "-e", harness],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"node failed: {proc.stderr}"
    res = json.loads(proc.stdout)
    assert res["p1"]["ok"] is True and res["p1"]["status"] == 200 and res["p1"]["bytes"] == 8
    assert res["p2"]["oversized"] is True and res["p2"]["bytes"] == 40
    assert res["p3"]["smartcaptcha"] is True


@pytest.mark.req("R-YANDEX-EDA-CONNECTOR.prices")
def test_eda_zero_review_approval_rating_is_none_and_multiblock_limit_strict() -> None:
    assert parser.parse_approval_rating("92% (1785)") == (92, 1785)
    assert parser.parse_approval_rating("0% (0)") == (None, 0)
    assert parser.parse_approval_rating("100% (0)") == (None, 0)

    two_blocks = {
        "blocks": [
            {
                "type": "places",
                "payload": [
                    {
                        "business": "shop",
                        "slug": "store_one",
                        "title": "Store One",
                        "available": True,
                        "items": [
                            {"public_id": "item-111111", "title": "Молоко 1", "decimal_price": "100", "in_stock": 5}
                        ],
                    }
                ],
            },
            {
                "type": "places",
                "payload": [
                    {
                        "business": "shop",
                        "slug": "store_two",
                        "title": "Store Two",
                        "available": True,
                        "items": [
                            {"public_id": "item-222222", "title": "Молоко 2", "decimal_price": "110", "in_stock": 5}
                        ],
                    }
                ],
            },
        ]
    }
    items, stores, warnings, is_empty = parser.parse_fts_search_response(two_blocks, limit=1)
    assert is_empty is False
    assert len(items) == 1
    assert stores == 1
    assert R.health_warnings(warnings) == []


@pytest.mark.req("R-YANDEX-EDA-CONNECTOR.hosts-and-identity")
def test_eda_invisible_chars_and_malformed_query_place_slug_rejected() -> None:
    assert parser.parse_card_reference("perekryostok_dn3hm/09fe3ce5-77db\u200b") is None
    assert (
        parser.parse_card_reference(
            "https://eda.yandex.ru/retail/perekryostok/product/09fe3ce5-77db?placeSlug=bad/slug",
            place_slug="perekryostok_dn3hm",
        )
        is None
    )
    assert parser.sanitize_image_url("https://avatars.mds.yandex.net/get-eda/1/2\n") is None
    assert parser.sanitize_image_url("https://avatars.mds.yandex.net/get-eda/1/2\ufeff") is None
    assert parser.parse_card_reference("perekryostok_dn3hm/09fe3ce5-77db\ufe0f") is None
    assert parser.validate_place_slug("perekryostok\u2060") is None
    assert parser.validate_eda_url("https://eda.yandex.ru/retail/perekryostok/product/09fe3ce5-77db\u2060") is None
    assert parser.validate_eda_url("https://eda.yandex.ru/retail/perekryostok/product/09fe3ce5-77db\ufe0f") is None


@pytest.mark.req("R-YANDEX-EDA-CONNECTOR.prices")
def test_eda_cashback_only_plus_badge_preserves_everyday_price_and_rejects_bogus_old_price() -> None:
    payload = {
        "blocks": [
            {
                "type": "places",
                "payload": [
                    {
                        "business": "shop",
                        "slug": "store_one",
                        "title": "Магазин",
                        "available": True,
                        "items": [
                            {
                                "public_id": "item-cashback-1",
                                "title": "Молоко 1л",
                                "decimal_price": "149",
                                "cashback": 15,
                                "in_stock": 4,
                                "badges": [{"type": "yandex_plus_cashback", "text": "Кэшбэк 15 с Плюсом"}],
                            },
                            {
                                "public_id": "item-bogus-plus-2",
                                "title": "Кефир 1л",
                                "decimal_price": "100",
                                "decimal_old_price": "50",
                                "in_stock": 4,
                                "badges": [{"type": "yandex_plus", "text": "Цена с Плюсом"}],
                            },
                        ],
                    }
                ],
            }
        ]
    }
    items, _, warnings, _ = parser.parse_fts_search_response(payload)
    assert len(items) == 2
    assert items[0].price_rub == 149.0
    assert items[0].plus_price_rub is None
    assert items[0].plus_cashback_points == 15.0
    assert items[1].price_rub is None
    assert items[1].plus_price_rub == 100.0
    assert R.health_warnings(warnings) == []


@pytest.mark.req("R-YANDEX-EDA-CONNECTOR.prices")
@pytest.mark.parametrize(
    ("badge", "prices"),
    [
        ({"type": "first_order", "text": "50 ₽ только на первый заказ + 10 баллов"}, (100, 400, 50)),
        ({"type": "yandex_plus", "payload": {"text": {"value": "Участникам дешевле и 10 баллов"}}}, (100, 400, 50)),
        ({"meta": {"type": "ya_pay"}, "name": "50 ₽ при оплате + кешбэк"}, (100, 400, 50)),
        ({"type": "first_order", "meta": {"type": "yandex_plus_cashback"}}, (100, 400, 50)),
        ({"type": "yandex_plus_cashback", "text": "Цена для всех + 10 баллов с Плюсом"}, (50, 200, None)),
        ({"meta": {"type": "yandex_plus_cashback"}, "text": "Скидка для всех"}, (50, 200, None)),
        ("50 ₽ с Плюсом + 10 баллов", (100, 400, 50)),
        ("Скидка для всех + 10 баллов с Плюсом", (50, 200, None)),
    ],
)
def test_eda_badge_distinguishes_price_eligibility_from_cashback(badge, prices):
    """Only a condition on the price can remove a promotion from the everyday price and rate."""
    product = {
        "public_id": "apple-123",
        "name": "Яблоки",
        "inStock": 2,
        "price": 100,
        "promoPrice": 50,
        "weight_data": {"quantum_value_g": 250, "price_per_kg": 400, "promo_price_per_kg": 200},
        "badges": [badge],
        "cashback": 10,
    }
    (item,), _, _ = parser.parse_place_search_response(
        {"place": {"slug": "store_one"}, "blocks": [{"payload": {"products": [product]}}]}, place_slug="store_one"
    )
    assert (item.price_rub, item.unit_price_rub, item.plus_price_rub, item.plus_cashback_points) == (*prices, 10)


@pytest.mark.req("R-YANDEX-EDA-CONNECTOR.prices")
@pytest.mark.parametrize("route", ["search", "menu", "card"])
def test_cashback_type_cannot_cancel_an_explicit_price_condition(route):
    """The price is qualified in the text even when the badge type describes the reward."""
    item = {
        "public_id": "apple-123",
        "name": "Яблоки",
        "weight_data": {"quantum_value_g": 250, "price_per_kg": 400, "promo_price_per_kg": 200},
        "badges": [{"type": "yandex_plus_cashback", "text": "Цена с Плюсом + 10 баллов"}],
        "cashback": 10,
    }
    place = {"slug": "store_one", "business": "shop", "title": "Store", "available": True}
    if route == "search":
        place["items"] = [dict(item, price=50, old_price=100, in_stock=2)]
        rows, *_ = parser.parse_fts_search_response({"blocks": [{"type": "places", "payload": [place]}]})
        (row,) = rows
    else:
        product = dict(item, price=100, promoPrice=50, inStock=2)
        if route == "menu":
            (row,), _, _ = parser.parse_place_search_response(
                {"place": place, "blocks": [{"payload": {"products": [product]}}]}, place_slug="store_one"
            )
        else:
            row, _ = parser.parse_card_response(
                {"place": place, "menu_item": product},
                requested_place_slug="store_one",
                requested_public_id="apple-123",
                tier="cdp_fetch",
            )
    assert (row.price_rub, row.unit_price_rub, row.plus_price_rub, row.plus_cashback_points) == (100, 400, 50, 10)


@pytest.mark.req("R-YANDEX-EDA-CONNECTOR.prices", "R-YANDEX-PAY-WORDING.text")
@pytest.mark.parametrize("kind", ["listing", "card"])
def test_first_order_only_price_must_not_be_described_as_pay(kind):
    item = {
        "public_id": "cond-222222",
        "title": "Кофе",
        "in_stock": 3,
        "decimal_price": "80",
        "badges": [{"type": "first_order"}],
    }
    if kind == "listing":
        place = {"business": "shop", "slug": "store_one", "title": "Store", "available": True, "items": [item]}
        rows, _, warnings, _ = parser.parse_fts_search_response({"blocks": [{"type": "places", "payload": [place]}]})
        (row,) = rows
    else:
        item["decimalPrice"] = item.pop("decimal_price")
        item["inStock"] = item.pop("in_stock")
        row, warnings = parser.parse_card_response(
            {"place": {"slug": "store_one"}, "menu_item": item},
            requested_place_slug="store_one",
            requested_public_id="cond-222222",
            tier="cdp_fetch",
        )
    assert row.price_rub is None and row.plus_price_rub == 80
    (note,) = [w for w in warnings if w.startswith("info:conditional_price_only:")]
    assert "Plus" not in note and "Pay" not in note


@pytest.mark.req("R-YANDEX-EDA-CONNECTOR.prices")
def test_eda_mixed_oos_plus_conditional_healthy_and_titleless_oos_warns() -> None:
    mixed = {
        "blocks": [
            {
                "type": "places",
                "payload": [
                    {
                        "business": "shop",
                        "slug": "store_one",
                        "title": "Магазин",
                        "available": True,
                        "items": [
                            {"public_id": "oos-111111", "title": "Товар 1", "in_stock": 0, "decimal_price": "120"},
                            {
                                "public_id": "cond-222222",
                                "title": "Товар 2",
                                "in_stock": 3,
                                "decimal_price": "80",
                                "badges": [{"type": "yandex_plus", "text": "С Плюсом"}],
                            },
                        ],
                    }
                ],
            }
        ]
    }
    items, _, warnings, is_empty = parser.parse_fts_search_response(mixed)
    assert is_empty is False and len(items) == 2
    assert R.health_warnings(warnings) == []
    assert any(w.startswith("info:conditional_price_only:") for w in warnings)

    titleless_oos = copy.deepcopy(mixed)
    titleless_oos["blocks"][0]["payload"][0]["items"][0]["title"] = ""
    titleless_oos["blocks"][0]["payload"][0]["items"][1]["badges"] = []
    _, _, warnings_t, _ = parser.parse_fts_search_response(titleless_oos)
    assert any(w.startswith("title_missing:") for w in warnings_t)


@pytest.mark.req("R-YANDEX-EDA-CONNECTOR.hosts-and-identity")
def test_eda_container_ids_do_not_leak_repr() -> None:
    item, _ = parser._fts_item_to_out(
        {
            "public_id": {"nested": 1},
            "slug": ["bad"],
            "title": "Молоко",
            "decimal_price": "100",
            "in_stock": 5,
        },
        place_slug="perekryostok_dn3hm",
        store_title="Перекрёсток",
        brand_slug="perekryostok",
        store_available=True,
    )
    assert item.product_id is None
    assert item.slug is None
    assert item.card_handle is None
