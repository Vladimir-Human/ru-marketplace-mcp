"""Offline tests for the Unit-Price & Shrinkflation Engine.

START_MODULE_CONTRACT
PURPOSE: Prove R-COMPARE-UNIT-PRICE: pure deterministic extraction of weight/volume/pack-count
         (including multipacks, rejecting tech specs, ranges and years), MarketOffer unit-price fields
         without fabrication, positive-evidence-on-both-sides quantity conflict in cheapest_comparable
         and pick_card_candidate, and sort_by='price'|'unit_price' ranking with honest warnings.
SCOPE: Pure helpers, stubbed sources and the Lenta parser with fixture responses; no network.
DEPENDS: pytest; lenta_connector.server; fastmcp.exceptions.ToolError; compare_connector.{decide, identity, models_output, server, unit_price}.
LINKS: M-COMPARE; M-COMPARE-DECIDE; M-COMPARE-UNIT-PRICE; R-COMPARE-UNIT-PRICE; R-NO-FABRICATION.
KEYWORDS: ellipsis, range endpoints, multipack, shrinkflation.
END_MODULE_CONTRACT
START_MODULE_MAP
  test_extract_quantity_*: Verify weight, volume, pack counts, multipacks, tech-spec/range/year guards and ambiguity.
  test_offer_unit_price_fields_*: Verify MarketOffer optional fields, validation and no fabrication.
  test_quantity_conflict_*: Check title and fixed pack contradictions, equivalent units, abstention and card selection.
  test_sort_by_unit_price_*: Verify shrinkflation ranking, missing-quantity/mixed-unit warnings and default invariance.
END_MODULE_MAP
"""

from __future__ import annotations

import json
import time

import pytest
from compare_connector import server
from compare_connector.decide import pick_card_candidate
from compare_connector.identity import model_mismatch
from compare_connector.models_output import MarketOffer, SaleTerms
from compare_connector.unit_price import (
    QuantitySpec,
    enrich_offers_unit_price,
    extract_quantities,
    extract_quantity,
    quantities_conflict,
)
from fastmcp.exceptions import ToolError


def _stub_sources(monkeypatch: pytest.MonkeyPatch, rows_by_source: dict[str, list[MarketOffer]]) -> None:
    impls = {}
    for source_name, offers in rows_by_source.items():

        async def _search(query: str, limit: int, _offers: list[MarketOffer] = offers) -> list[MarketOffer]:
            return list(_offers)

        impls[source_name] = _search
    monkeypatch.setattr(server, "_SEARCH_IMPLS", impls)
    monkeypatch.setattr(server, "SOURCES", dict.fromkeys(impls, object()))
    monkeypatch.delenv("MARKETPLACE_SOURCES", raising=False)


# START_BLOCK_PURE_EXTRACTION_TESTS
@pytest.mark.req("R-COMPARE-UNIT-PRICE", "R-COMPARE-UNIT-PRICE.extract")
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Кофе в зернах 250 г", QuantitySpec(0.25, "kg")),
        ("Кофе в зернах 500 гр.", QuantitySpec(0.5, "kg")),
        ("Lavazza Qualita Oro 1000g", QuantitySpec(1.0, "kg")),
        ("Чай черный 100 g", QuantitySpec(0.1, "kg")),
        ("Кофе в зернах 1 кг", QuantitySpec(1.0, "kg")),
        ("Крупа гречневая 1,5 кг", QuantitySpec(1.5, "kg")),
        ("Корм сухой 2.5 kg", QuantitySpec(2.5, "kg")),
        ("Молоко пастеризованное 930 мл", QuantitySpec(0.93, "l")),
        ("Вода минеральная 500ml", QuantitySpec(0.5, "l")),
        ("Молоко 1 л", QuantitySpec(1.0, "l")),
        ("Сок апельсиновый 1,5 л", QuantitySpec(1.5, "l")),
        ("Масло моторное 4 L", QuantitySpec(4.0, "l")),
        ("Яйца куриные С1 30 шт", QuantitySpec(30.0, "pcs")),
        ("Яйца 10 шт.", QuantitySpec(10.0, "pcs")),
        ("Батарейки AA 12 pcs", QuantitySpec(12.0, "pcs")),
        ("Таблетки для посудомоечной машины Finish 60 таб", QuantitySpec(60.0, "pcs")),
        ("Капсулы для стирки Tide 30 капс", QuantitySpec(30.0, "pcs")),
        ("Бумага туалетная Zewa 8 рул", QuantitySpec(8.0, "pcs")),
        # Multipacks
        ("Вода газированная 6 × 0.5 л", QuantitySpec(3.0, "l")),
        ("Вода негазированная 6x500 мл", QuantitySpec(3.0, "l")),
        ("Корм влажный для кошек 12x85 г", QuantitySpec(1.02, "kg")),
        ("Корм влажный 12 × 85 г", QuantitySpec(1.02, "kg")),
        ("Кофе молотый 2 х 250 гр", QuantitySpec(0.5, "kg")),
        ("Вода питьевая 6 шт по 0,5 л", QuantitySpec(3.0, "l")),
        ("Корм 24 пакетика по 85 г", QuantitySpec(2.04, "kg")),
        ("Салфетки влажные 3 x 20 шт", QuantitySpec(60.0, "pcs")),
        # Equivalent unit repetition is unambiguous
        ("Кофе в зернах 1 кг (1000 г)", QuantitySpec(1.0, "kg")),
        # Diaper baby-weight range must be ignored while pack count is extracted
        ("Подгузники Pampers Premium Care для малышей 11-16 кг, 5 размер XL, 44 шт", QuantitySpec(44.0, "pcs")),
    ],
)
def test_extract_quantity_parses_weights_volumes_packs_and_multipacks(text: str, expected: QuantitySpec) -> None:
    got = extract_quantity(text)
    assert got == expected


@pytest.mark.req("R-COMPARE-UNIT-PRICE", "R-COMPARE-UNIT-PRICE.extract", "R-NO-FABRICATION")
@pytest.mark.parametrize(
    "text",
    [
        "Смартфон Samsung Galaxy S25 5G 128 ГБ",
        "Роутер Keenetic 2.4 ГГц 5 ГГц Wi-Fi 6",
        "Блок питания 100 Вт USB-C",
        "Монитор игровой 1000 гц OLED",
        "Пауэрбанк Xiaomi 2000 мАч",
        "Смартфон Redmi Note 14 4G 256 ГБ",
        "Процессор AMD Ryzen 5 5600G OEM",
        "Видеокарта RTX 3060 12G GDDR6",
        "Автокресло Cybex Sirona G i-Size гр.0-1 (0-18 кг)",
        "Стиральная машина загрузка до 7 кг",
        "Стул офисный нагрузка до 120 кг",
        "Модель 2025 г. выпуска",
        "Книга издание 2024 г.",
        "Кофе в зернах Lavazza Qualita Oro",
        "Кофе в зернах 250 г / 500 г / 1 кг",
        "Чай 100 г или 200 г",
    ],
)
def test_extract_quantity_ignores_tech_specs_ranges_years_and_ambiguity(text: str) -> None:
    assert extract_quantity(text) is None
    assert extract_quantities(text) == {}


@pytest.mark.req("R-COMPARE-UNIT-PRICE.extract", "R-NO-FABRICATION")
@pytest.mark.parametrize(
    "measure",
    ["150…250 г", "150 г...250 г", "0,25 кг … 0,35 кг", "150 г – 250 г", "менее 250 г", "250 г и более"],
)
def test_extract_quantity_ignores_both_endpoints_but_keeps_a_separate_count(measure: str) -> None:
    assert extract_quantity(f"Чай {measure}") is None
    assert extract_quantities(f"Подгузники {measure}, 44 шт") == {"pcs": 44.0}


# END_BLOCK_PURE_EXTRACTION_TESTS


# START_BLOCK_OFFER_FIELDS_TESTS
@pytest.mark.req("R-COMPARE-UNIT-PRICE", "R-COMPARE-UNIT-PRICE.offer-fields", "R-NO-FABRICATION")
async def test_offer_unit_price_fields_populated_without_fabrication(monkeypatch: pytest.MonkeyPatch) -> None:
    default_offer = MarketOffer(source="wildberries", product_id="1", title="Кофе", price_rub=500.0)
    assert (default_offer.unit_price_rub, default_offer.unit_price_unit, default_offer.package_quantity) == (
        None,
        None,
        None,
    )

    bad = MarketOffer(
        source="wildberries",
        product_id="bad",
        title="Кофе",
        price_rub=500.0,
        unit_price_rub=-10.0,
        package_quantity=0.0,
    )
    assert bad.unit_price_rub is None
    assert bad.package_quantity is None

    _stub_sources(
        monkeypatch,
        {
            "wildberries": [
                MarketOffer(source="wildberries", product_id="1", title="Кофе в зернах 250 г", price_rub=500.0),
                MarketOffer(source="wildberries", product_id="2", title="Кофе в зернах без веса", price_rub=600.0),
            ],
            "taobao": [
                MarketOffer(
                    source="taobao",
                    product_id="3",
                    title="Coffee beans 500g",
                    currency="cny",
                    price_rub=None,
                    price_native=80.0,
                )
            ],
        },
    )
    res = await server.compare_prices("кофе в зернах", sources=["wildberries", "taobao"])
    by_id = {o.product_id: o for o in res.offers}

    assert by_id["1"].package_quantity == 0.25
    assert by_id["1"].unit_price_unit == "kg"
    assert by_id["1"].unit_price_rub == 2000.0

    # No explicit weight -> never fabricated
    assert by_id["2"].package_quantity is None
    assert by_id["2"].unit_price_unit is None
    assert by_id["2"].unit_price_rub is None

    # Foreign-currency unpriced offer keeps unit_price_rub=None
    assert by_id["3"].package_quantity == 0.5
    assert by_id["3"].unit_price_unit == "kg"
    assert by_id["3"].unit_price_rub is None


# END_BLOCK_OFFER_FIELDS_TESTS


# START_BLOCK_CONFLICT_TESTS
@pytest.mark.req("R-COMPARE-UNIT-PRICE", "R-COMPARE-UNIT-PRICE.conflict")
async def test_quantity_conflict_rejects_wrong_weight_and_pack_but_accepts_equivalent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert quantities_conflict("кофе в зернах 1 кг", "кофе в зернах 250 г") is True
    assert quantities_conflict("кофе в зернах 1 кг", "кофе в зернах 900 г") is True
    assert quantities_conflict("кофе в зернах 1 кг", "кофе в зернах 1000 г") is False
    assert quantities_conflict("яйца 30 шт", "яйца 10 шт") is True
    assert quantities_conflict("яйца 30 шт", "яйца 30 шт") is False
    # Abstains if either side omits quantity
    assert quantities_conflict("кофе в зернах", "кофе в зернах 250 г") is False
    assert quantities_conflict("кофе в зернах 1 кг", "кофе в зернах арабика") is False

    _stub_sources(
        monkeypatch,
        {
            "wildberries": [
                MarketOffer(source="wildberries", product_id="small", title="Кофе в зернах 250 г", price_rub=400.0),
                MarketOffer(source="wildberries", product_id="shrink", title="Кофе в зернах 900 г", price_rub=1100.0),
                MarketOffer(source="wildberries", product_id="exact_g", title="Кофе в зернах 1000 г", price_rub=1250.0),
            ],
            "ozon": [
                MarketOffer(source="ozon", product_id="exact_kg", title="Кофе в зернах 1 кг", price_rub=1350.0),
            ],
        },
    )
    res = await server.compare_prices("кофе в зернах 1 кг", sources=["wildberries", "ozon"])
    assert res.cheapest is not None and res.cheapest.product_id == "small"
    assert res.cheapest_comparable is not None and res.cheapest_comparable.product_id == "exact_g"
    assert any(w.startswith("identity_mismatch:") and "not comparable" in w for w in res.warnings)

    # Pack count conflict: eggs 30 шт rejects 10 шт
    _stub_sources(
        monkeypatch,
        {
            "wildberries": [
                MarketOffer(source="wildberries", product_id="e10", title="Яйца куриные С1 10 шт", price_rub=140.0),
                MarketOffer(source="wildberries", product_id="e30", title="Яйца куриные С1 30 шт", price_rub=390.0),
            ]
        },
    )
    eggs = await server.compare_prices("яйца 30 шт", sources=["wildberries"])
    assert eggs.cheapest is not None and eggs.cheapest.product_id == "e10"
    assert eggs.cheapest_comparable is not None and eggs.cheapest_comparable.product_id == "e30"

    # Ozon single card selection skips conflicting weight tile
    chosen = pick_card_candidate(
        "кофе Lavazza 1 кг",
        [
            ("111", "Кофе в зернах Lavazza Oro 250 г", 450.0, True),
            ("222", "Кофе в зернах Lavazza Oro 1000 г", 1500.0, True),
        ],
    )
    assert chosen == "222"


@pytest.mark.req("R-COMPARE-UNIT-PRICE.conflict", "R-OFFER-FRESHNESS.verification", "R-LENTA-CONNECTOR.prices")
@pytest.mark.parametrize("unit, label", [("кг", "г"), ("л", "мл")])
@pytest.mark.parametrize("verify", [False, True])
async def test_quantity_conflict_checks_the_fixed_pack_outside_the_title(monkeypatch, unit, label, verify):
    from lenta_connector import server as lenta

    def coffee(code, amount, price):
        return {
            "id": code,
            "name": "Кофе",
            "storeId": 567,
            "count": 7,
            "prices": {"price": price},
            "display": {"package": f"{amount} {label}"},
        }

    rows = [coffee(321654, 250, 7500), coffee(411111, 1000, 12000)]
    cards = []

    async def search(query, *, offset, limit):
        return {"items": rows, "total": len(rows)}, "moscow"

    async def card(pid):
        cards.append(pid)
        return next(row for row in rows if str(row["id"]) == pid), "moscow"

    monkeypatch.setattr(lenta, "_fetch_search_json", search)
    monkeypatch.setattr(lenta, "_fetch_card_json", card)
    monkeypatch.setattr(server, "SOURCES", {"lenta": lenta})
    monkeypatch.setenv("MARKETPLACE_SOURCES", "compare,lenta")
    policy = {"verify_before_recommendation": True, "verify_top_n": 1}
    reply = await server.compare_prices(
        f"Кофе 1 {unit}", sources=["lenta"], options={"freshness": policy} if verify else None
    )
    assert reply.complete and [o.price_rub for o in reply.offers] == [75, 120]
    assert reply.cheapest_comparable is not None and reply.cheapest_comparable.product_id == "411111"
    assert reply.cheapest is not None and reply.cheapest.price_rub == (120 if verify else 75)
    assert cards == (["411111"] if verify else [])
    warnings = [w for w in reply.warnings if w.startswith("identity_mismatch:")]
    assert len(warnings) == 1 and "0.25" in warnings[0] and "not comparable" in warnings[0]


@pytest.mark.req("R-COMPARE-UNIT-PRICE.conflict")
async def test_quantity_conflict_never_guesses_a_package_from_the_order_step(monkeypatch):
    def coffee(pid, **terms):
        return MarketOffer(source="lenta", product_id=pid, title="Кофе", price_rub=75, sale_terms=SaleTerms(**terms))

    mismatch = coffee("small", weight_g=250)
    for candidate in (
        coffee("unlabelled"),
        coffee("different-unit", volume_ml=250),
        coffee("step", basis="weight_step", step_kg=0.25),
        coffee("variable", basis="weighed_pack", step_kg=0.25),
        coffee("rejected", ambiguous_pack=True, weight_g=250),
    ):
        _stub_sources(monkeypatch, {"lenta": [mismatch, candidate]})
        result = await server.compare_prices("Кофе 1 кг", sources=["lenta"])
        assert result.cheapest_comparable is not None
        assert result.cheapest_comparable.product_id == candidate.product_id


# END_BLOCK_CONFLICT_TESTS


# START_BLOCK_SORT_BY_TESTS
@pytest.mark.req("R-COMPARE-UNIT-PRICE", "R-COMPARE-UNIT-PRICE.sort-by")
async def test_sort_by_unit_price_beats_shrinkflation_while_default_stays_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_sources(
        monkeypatch,
        {
            "wildberries": [
                MarketOffer(source="wildberries", product_id="900g", title="Кофе в зернах 900 г", price_rub=1150.0),
                MarketOffer(source="wildberries", product_id="1kg", title="Кофе в зернах 1 кг", price_rub=1200.0),
                MarketOffer(source="wildberries", product_id="noqty", title="Кофе в зернах арабика", price_rub=900.0),
            ]
        },
    )

    by_price = await server.compare_prices("кофе в зернах", sources=["wildberries"])
    assert [o.product_id for o in by_price.offers] == ["noqty", "900g", "1kg"]
    assert by_price.cheapest is not None and by_price.cheapest.product_id == "noqty"

    by_unit = await server.compare_prices("кофе в зернах", sources=["wildberries"], sort_by="unit_price")
    assert [o.product_id for o in by_unit.offers] == ["1kg", "900g", "noqty"]
    assert by_unit.cheapest is not None and by_unit.cheapest.product_id == "1kg"
    assert by_unit.cheapest_comparable is not None and by_unit.cheapest_comparable.product_id == "1kg"
    assert any(w.startswith("unit_price:") and "omit package quantity" in w for w in by_unit.warnings)


@pytest.mark.req("R-COMPARE-UNIT-PRICE", "R-COMPARE-UNIT-PRICE.sort-by")
async def test_sort_by_unit_price_warns_on_incompatible_units_and_never_mixes_kg_vs_pcs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_sources(
        monkeypatch,
        {
            "wildberries": [
                MarketOffer(source="wildberries", product_id="caps", title="Кофе в капсулах 10 шт", price_rub=500.0),
                MarketOffer(source="wildberries", product_id="b500", title="Кофе в зернах 500 г", price_rub=750.0),
                MarketOffer(source="wildberries", product_id="b1000", title="Кофе в зернах 1 кг", price_rub=1200.0),
            ]
        },
    )

    res = await server.compare_prices("кофе", sources=["wildberries"], sort_by="unit_price")
    # Majority unit is kg (2 offers vs 1 pcs): 1200 RUB/kg beats 1500 RUB/kg; 50 RUB/pcs MUST NOT beat kg!
    assert [o.product_id for o in res.offers] == ["b1000", "b500", "caps"]
    assert res.cheapest is not None and res.cheapest.product_id == "b1000"
    assert any(w.startswith("unit_price_mixed_units:") for w in res.warnings)


@pytest.mark.req("R-COMPARE-UNIT-PRICE", "R-COMPARE-UNIT-PRICE.sort-by")
async def test_sort_by_unit_price_falls_back_cleanly_when_no_offer_has_quantity_and_rejects_bad_sort(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_sources(
        monkeypatch,
        {
            "wildberries": [
                MarketOffer(source="wildberries", product_id="a", title="Кроссовки беговые", price_rub=3000.0),
                MarketOffer(source="wildberries", product_id="b", title="Кроссовки городские", price_rub=2000.0),
            ]
        },
    )

    res = await server.compare_prices("кроссовки", sources=["wildberries"], sort_by="unit_price")
    assert [o.product_id for o in res.offers] == ["b", "a"]
    assert any(w.startswith("unit_price:") for w in res.warnings)

    with pytest.raises(ToolError) as exc_info:
        await server.compare_prices("кроссовки", sources=["wildberries"], sort_by="rating")  # type: ignore[arg-type]
    assert json.loads(str(exc_info.value))["error"] == "bad_request"


@pytest.mark.req("R-COMPARE-UNIT-PRICE", "R-COMPARE-UNIT-PRICE.extract", "R-COMPARE-UNIT-PRICE.offer-fields")
def test_unit_price_handles_invisible_chars_extreme_inputs_and_upstream_unit_price() -> None:
    # Invisible zero-width/bidi characters inside quantities must not break extraction.
    assert extract_quantity("Кофе 500\u200b г") == QuantitySpec(quantity=0.5, unit="kg")
    assert extract_quantity("Молоко 1\ufeff л") == QuantitySpec(quantity=1.0, unit="l")

    # 5000-digit numbers and 15000-space prefixes must neither raise ValueError/OverflowError nor ReDoS.
    started = time.perf_counter()
    assert extract_quantities("9" * 5000 + " г") == {}
    assert extract_quantities(" " * 15000 + "до " + " " * 5000 + "1 кг") == {"kg": 1.0}
    assert time.perf_counter() - started < 0.5

    # Huge ints (10**400) normalize to None without OverflowError.
    huge = MarketOffer(
        source="wildberries",
        product_id="huge",
        title="Кофе 1 кг",
        price_rub=10**400,  # type: ignore[arg-type]
        unit_price_rub=10**400,  # type: ignore[arg-type]
        package_quantity=10**400,  # type: ignore[arg-type]
    )
    assert huge.price_rub is None
    assert huge.unit_price_rub is None
    assert huge.package_quantity is None

    # Upstream explicit unit_price_rub + unit_price_unit (e.g. variable-weight grocery per-kg price) is preserved.
    variable = MarketOffer(
        source="wildberries",
        product_id="cheese",
        title="Сыр весовой нарезка",
        price_rub=340.9,
        unit_price_rub=3409.0,
        unit_price_unit="kg",
    )
    enriched = enrich_offers_unit_price([variable])
    assert enriched[0].unit_price_rub == 3409.0
    assert enriched[0].unit_price_unit == "kg"
    assert enriched[0].package_quantity is None


@pytest.mark.req("R-COMPARE-UNIT-PRICE", "R-COMPARE-UNIT-PRICE.extract", "R-COMPARE-UNIT-PRICE.conflict")
@pytest.mark.parametrize(
    "title",
    [
        "AMD RYZEN 5 8500G",
        "AMD RYZEN 5 5500G",
        "AMD ATHLON 3000G",
    ],
)
def test_all_caps_apu_models_are_not_parsed_as_kg_or_stripped_from_model_tokens(title: str) -> None:
    assert extract_quantities(title) == {}
    assert model_mismatch("AMD RYZEN 5 8500G", "AMD RYZEN 5 7600X") is not None
    assert model_mismatch("AMD RYZEN 5 8500G", "AMD RYZEN 5 5500G") is not None


@pytest.mark.req("R-COMPARE-UNIT-PRICE", "R-COMPARE-UNIT-PRICE.extract")
@pytest.mark.parametrize(
    "title",
    [
        "Триммер бензиновый 3.5 л.с.",
        "Мотоблок 7 л.с.",
        "Бумага офисная А4 80 г/м2 500 листов",
        "Увлажнитель воздуха 300 мл/ч",
        "Утюг паровой 20 г/мин",
        "Насос 50 л/мин",
        "Автомобиль 2000 г.в.",
    ],
)
def test_horsepower_compound_rates_and_2000_gv_are_never_parsed_as_package_quantities(title: str) -> None:
    assert extract_quantities(title) == {}
    # Positive controls: real quantities adjacent to Cyrillic 'с' or bulk weights stay intact.
    assert extract_quantities("Молоко 1 л с крышкой") == {"l": 1.0}
    assert extract_quantities("Кофе в зернах 2000 г") == {"kg": 2.0}
    assert extract_quantities("LAVAZZA 1000G") == {"kg": 1.0}


# END_BLOCK_SORT_BY_TESTS
