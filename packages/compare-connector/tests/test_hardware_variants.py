"""Offline regressions for hardware model suffixes, OEM/BOX packaging and color comparability.

START_MODULE_CONTRACT
PURPOSE: Prove R-COMPARE-HARDWARE-VARIANTS: CPU/GPU suffix variants, OEM/Tray/MPK vs BOX packaging
         and canonical EN/RU colors stay strictly separated in cheapest_comparable without breaking
         positive-evidence-on-both-sides abstention or unrelated Russian/English words and brand names.
SCOPE: Pure identity helpers and public compare_prices / pick_card_candidate with native response stubs; no network.
DEPENDS: pytest; compare_connector.{decide, identity, server}; citilink/ozon output models.
LINKS: M-COMPARE; M-COMPARE-DECIDE; R-COMPARE-HARDWARE-VARIANTS; R-COMPARE-MODEL-TOKENS; R-COMPARE-VARIANT-IDENTITY.
END_MODULE_CONTRACT
START_MODULE_MAP
  _stub_citilink: Replace citilink_search with native rows while preserving the real adapter.
  test_hardware_suffixes_*: Verify K/KF/KS/F/X/XT/XTX/X3D/G/Ti/Super separation across spellings.
  test_packaging_*: Verify OEM/Tray/MPK vs BOX detection, abstention, guards and compact warnings.
  test_color_*: Verify canonical EN/RU color buckets, stem/brand guards, abstention and compact warnings.
END_MODULE_MAP
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from citilink_connector.models_output import CitilinkSearchItemOut, CitilinkSearchResponse
from compare_connector import server
from compare_connector.decide import pick_card_candidate
from compare_connector.identity import (
    colors_conflict,
    extract_color_tokens,
    extract_packaging_tokens,
    model_mismatch,
    packaging_conflict,
)


def _stub_citilink(monkeypatch: pytest.MonkeyPatch, rows: list[tuple[str, str, float]]) -> None:
    async def search(**kwargs):
        return CitilinkSearchResponse(
            items=[CitilinkSearchItemOut(product_id=pid, title=title, price_rub=price) for pid, title, price in rows]
        )

    monkeypatch.setattr(server, "SOURCES", {"citilink": SimpleNamespace(citilink_search=search)})


# START_BLOCK_HARDWARE_SUFFIX_TESTS
@pytest.mark.req("R-COMPARE-HARDWARE-VARIANTS", "R-COMPARE-HARDWARE-VARIANTS.suffixes")
@pytest.mark.parametrize(
    "query,title,should_match",
    [
        # Intel K / KF / KS / F / base across attached, hyphenated and spaced forms.
        ("Intel Core i5-14600K", "Процессор Intel Core i5-14600K OEM", True),
        ("Intel Core i5-14600K", "Процессор Intel Core i5-14600-K OEM", True),
        ("Intel Core i5-14600K", "Процессор Intel Core i5 14600 K OEM", True),
        ("Intel Core i5 14600 K", "Процессор Intel Core i5-14600K OEM", True),
        ("Intel Core i5-14600-K", "Процессор Intel Core i5 14600K OEM", True),
        ("Intel Core i5-14600K", "Процессор Intel Core i5-14600KF OEM", False),
        ("Intel Core i5-14600K", "Процессор Intel Core i5-14600-KF OEM", False),
        ("Intel Core i5-14600K", "Процессор Intel Core i5 14600 KF OEM", False),
        ("Intel Core i5-14600K", "Процессор Intel Core i5-14600KS OEM", False),
        ("Intel Core i5-14600K", "Процессор Intel Core i5-14600F OEM", False),
        ("Intel Core i5-14600K", "Процессор Intel Core i5-14600 OEM", False),
        ("Intel Core i5-14600KF", "Процессор Intel Core i5-14600K OEM", False),
        ("Intel Core i5 14600 KF", "Процессор Intel Core i5-14600KF OEM", True),
        ("Intel Core i5 14600 KF", "Процессор Intel Core i5-14600K OEM", False),
        ("Intel Core i5-14600", "Процессор Intel Core i5-14600 OEM", True),
        ("Intel Core i5-14600", "Процессор Intel Core i5-14600K OEM", False),
        ("Intel Core i5-14600", "Процессор Intel Core i5-14600-K OEM", False),
        ("Intel Core i5-14600", "Процессор Intel Core i5 14600 K OEM", False),
        ("Intel Core i5-14600", "Процессор Intel Core i5-14600KF OEM", False),
        ("Intel Core i5-14600", "Процессор Intel Core i5-14600-KF OEM", False),
        ("Intel Core i5-14600", "Процессор Intel Core i5 14600 KF OEM", False),
        ("Intel Core i5-14600", "Процессор Intel Core i5-14600KS OEM", False),
        ("Intel Core i5-14600", "Процессор Intel Core i5-14600F OEM", False),
        ("Intel Core i5-14600", "Процессор Intel Core i5 14600 F OEM", False),
        # Core Ultra 7 265K vs 265KF vs 265.
        ("Core Ultra 7 265K", "Процессор Intel Core Ultra 7 265K BOX", True),
        ("Core Ultra 7 265K", "Процессор Intel Core Ultra 7 265-K BOX", True),
        ("Core Ultra 7 265K", "Процессор Intel Core Ultra 7 265 K BOX", True),
        ("Core Ultra 7 265K", "Процессор Intel Core Ultra 7 265KF BOX", False),
        ("Core Ultra 7 265K", "Процессор Intel Core Ultra 7 265 KF BOX", False),
        ("Core Ultra 7 265K", "Процессор Intel Core Ultra 7 265-KF BOX", False),
        ("Core Ultra 7 265", "Процессор Intel Core Ultra 7 265K BOX", False),
        ("Core Ultra 7 265", "Процессор Intel Core Ultra 7 265 K BOX", False),
        ("Core Ultra 7 265", "Процессор Intel Core Ultra 7 265KF BOX", False),
        # AMD Ryzen X / X3D / XT / G.
        ("Ryzen 7 9700X", "Процессор AMD Ryzen 7 9700X OEM", True),
        ("Ryzen 7 9700X", "Процессор AMD Ryzen 7 9700-X OEM", True),
        ("Ryzen 7 9700X", "Процессор AMD Ryzen 7 9700 X OEM", True),
        ("Ryzen 7 9700 X", "Процессор AMD Ryzen 7 9700X OEM", True),
        ("Ryzen 7 9700X", "Процессор AMD Ryzen 7 9800X3D OEM", False),
        ("Ryzen 7 9700X", "Процессор AMD Ryzen 7 9700X3D OEM", False),
        ("Ryzen 7 9700X", "Процессор AMD Ryzen 7 9700X 3D OEM", False),
        ("Ryzen 7 9700X", "Процессор AMD Ryzen 7 9700 OEM", False),
        ("Ryzen 7 9800 X3D", "Процессор AMD Ryzen 7 9800X3D OEM", True),
        ("Ryzen 7 9800X3D", "Процессор AMD Ryzen 7 9800 X3D OEM", True),
        ("Ryzen 7 9800X3D", "Процессор AMD Ryzen 7 9800X OEM", False),
        ("Ryzen 5 5600", "Процессор AMD Ryzen 5 5600 OEM", True),
        ("Ryzen 5 5600", "Процессор AMD Ryzen 5 5600X OEM", False),
        ("Ryzen 5 5600", "Процессор AMD Ryzen 5 5600 X OEM", False),
        ("Ryzen 5 5600", "Процессор AMD Ryzen 5 5600G OEM", False),
        ("Ryzen 5 5600", "Процессор AMD Ryzen 5 5600 G OEM", False),
        ("Ryzen 5 5600", "Процессор AMD Ryzen 5 5600-G OEM", False),
        ("Ryzen 5 5600", "Процессор AMD Ryzen 5 5600XT OEM", False),
        # GPU Ti / Super / XT / XTX.
        ("RTX 4070", "Видеокарта ASUS GeForce RTX 4070 12GB", True),
        ("RTX 4070", "Видеокарта ASUS GeForce RTX 4070 Ti 12GB", False),
        ("RTX 4070", "Видеокарта ASUS GeForce RTX 4070Ti 12GB", False),
        ("RTX 4070", "Видеокарта ASUS GeForce RTX 4070-Ti 12GB", False),
        ("RTX 4070", "Видеокарта ASUS GeForce RTX 4070 Super 12GB", False),
        ("RTX 4070", "Видеокарта ASUS GeForce RTX 4070 Ti Super 16GB", False),
        ("RTX 4070 Ti", "Видеокарта ASUS GeForce RTX 4070Ti 12GB", True),
        ("RTX 4070 Ti", "Видеокарта ASUS GeForce RTX 4070 Ti 12GB", True),
        ("RTX 4070 Ti", "Видеокарта ASUS GeForce RTX 4070-Ti 12GB", True),
        ("RTX 4070 Ti", "Видеокарта ASUS GeForce RTX 4070 12GB", False),
        ("RTX 4070 Ti", "Видеокарта ASUS GeForce RTX 4070 Super 12GB", False),
        ("RTX 4070 Ti", "Видеокарта ASUS GeForce RTX 4070 Ti Super 16GB", False),
        ("RTX 4070 Super", "Видеокарта ASUS GeForce RTX 4070 Ti Super 16GB", False),
        ("RTX 4070 Ti Super", "Видеокарта ASUS GeForce RTX 4070Ti Super 16GB", True),
        ("RTX 4070 Ti Super", "Видеокарта ASUS GeForce RTX 4070-Ti-Super 16GB", True),
        ("RTX 4070 Ti Super", "Видеокарта ASUS GeForce RTX 4070TiSuper 16GB", True),
        ("RTX 4070 Ti Super", "Видеокарта ASUS GeForce RTX 4070 Ti 12GB", False),
        ("RTX 4070 Ti Super", "Видеокарта ASUS GeForce RTX 4070 Super 12GB", False),
        ("RTX 4070 Ti Super", "Видеокарта ASUS GeForce RTX 4070 12GB", False),
        ("RX 7900 XT", "Видеокарта Sapphire Radeon RX 7900XT 20GB", True),
        ("RX 7900 XT", "Видеокарта Sapphire Radeon RX 7900 XT 20GB", True),
        ("RX 7900 XT", "Видеокарта Sapphire Radeon RX 7900-XT 20GB", True),
        ("RX 7900 XT", "Видеокарта Sapphire Radeon RX 7900 XTX 24GB", False),
        ("RX 7900 XT", "Видеокарта Sapphire Radeon RX 7900XTX 24GB", False),
        ("RX 7900 XT", "Видеокарта Sapphire Radeon RX 7900 20GB", False),
        ("RX 7900", "Видеокарта Sapphire Radeon RX 7900 XT 20GB", False),
        ("RX 7900", "Видеокарта Sapphire Radeon RX 7900 XTX 24GB", False),
        # False-positive guards on non-hardware models and resolutions.
        ("автокресло cybex sirona", "Cybex Sirona G i-Size, автокресло", True),
        ("iphone 16 128gb", "Смартфон Apple iPhone 16 Super Retina XDR 128 ГБ", True),
        ("монитор 1920 x 1080", "Монитор IPS 1920 x 1080 144Hz", True),
    ],
)
def test_hardware_suffixes_stay_strictly_separated_across_spellings(query: str, title: str, should_match: bool) -> None:
    mismatch = model_mismatch(query, title)
    assert (mismatch is None) is should_match, (query, title, mismatch)


@pytest.mark.req("R-COMPARE-HARDWARE-VARIANTS", "R-COMPARE-HARDWARE-VARIANTS.suffixes")
async def test_cheaper_wrong_hardware_suffix_never_wins_cheapest_comparable(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_citilink(
        monkeypatch,
        [
            ("kf-attached", "Процессор Intel Core i5-14600KF OEM", 19500.0),
            ("kf-spaced", "Процессор Intel Core i5-14600 KF OEM", 19800.0),
            ("kf-hyphen", "Процессор Intel Core i5-14600-KF OEM", 19900.0),
            ("f", "Процессор Intel Core i5-14600F OEM", 18000.0),
            ("base", "Процессор Intel Core i5-14600 OEM", 20500.0),
            ("exact", "Процессор Intel Core i5-14600K OEM", 22990.0),
        ],
    )

    result = await server.compare_prices("Intel Core i5-14600K", sources=["citilink"], per_source_limit=10)

    assert result.cheapest is not None and result.cheapest.product_id == "f"
    assert result.cheapest_comparable is not None and result.cheapest_comparable.product_id == "exact"

    _stub_citilink(
        monkeypatch,
        [
            ("base", "Видеокарта Palit GeForce RTX 4070 12GB", 55000.0),
            ("super", "Видеокарта Palit GeForce RTX 4070 Super 12GB", 62000.0),
            ("ti-super", "Видеокарта Palit GeForce RTX 4070 Ti Super 16GB", 64000.0),
            ("exact", "Видеокарта Palit GeForce RTX 4070Ti 12GB", 69000.0),
        ],
    )
    gpu_result = await server.compare_prices("RTX 4070 Ti", sources=["citilink"])

    assert gpu_result.cheapest is not None and gpu_result.cheapest.product_id == "base"
    assert gpu_result.cheapest_comparable is not None and gpu_result.cheapest_comparable.product_id == "exact"

    # Cheaper RTX 4070 Ti must never win cheapest_comparable for RTX 4070 Ti Super.
    _stub_citilink(
        monkeypatch,
        [
            ("ti", "Видеокарта Palit GeForce RTX 4070 Ti 12GB", 69000.0),
            ("super", "Видеокарта Palit GeForce RTX 4070 Super 12GB", 62000.0),
            ("exact", "Видеокарта Palit GeForce RTX 4070 Ti Super 16GB", 79000.0),
        ],
    )
    ti_super_result = await server.compare_prices("RTX 4070 Ti Super", sources=["citilink"])
    assert ti_super_result.cheapest is not None and ti_super_result.cheapest.product_id == "super"
    assert ti_super_result.cheapest_comparable is not None and ti_super_result.cheapest_comparable.product_id == "exact"


# END_BLOCK_HARDWARE_SUFFIX_TESTS


# START_BLOCK_PACKAGING_TESTS
@pytest.mark.req("R-COMPARE-HARDWARE-VARIANTS", "R-COMPARE-HARDWARE-VARIANTS.packaging")
@pytest.mark.parametrize(
    "text,expected",
    [
        ("Intel Core i5-14600K OEM", frozenset({"OEM"})),
        ("Процессор Intel Core i5-14600K ОЕМ", frozenset({"OEM"})),
        ("Процессор AMD Ryzen 7 9700X Tray", frozenset({"OEM"})),
        ("Процессор AMD Ryzen 7 9700X Трей", frozenset({"OEM"})),
        ("Процессор AMD Ryzen 5 5600 MPK", frozenset({"OEM"})),
        ("Процессор Intel Core i5-14600K BOX", frozenset({"BOX"})),
        ("Процессор Intel Core i5-14600K БОКС", frozenset({"BOX"})),
        ("Процессор Intel Core i5-14600K OEM/BOX", frozenset({"OEM", "BOX"})),
        ("Процессор Intel Core i5-14600K", frozenset()),
        # Non-packaging guards.
        ("Apple iPhone 16 128GB open-box", frozenset()),
        ("Apple iPhone 16 128GB Open Box", frozenset()),
        ("Приставка Xiaomi Mi Box S", frozenset()),
        ("Медиаплеер Android TV Box 4K", frozenset()),
        ("Игровая консоль Microsoft Xbox Series X", frozenset()),
        ("ТВ-бокс Ugoos X4Q Pro", frozenset()),
        ("Бокс для хранения инструментов", frozenset()),
    ],
)
def test_packaging_extraction_normalizes_oem_and_box_with_guards(text: str, expected: frozenset[str]) -> None:
    assert extract_packaging_tokens(text) == expected


@pytest.mark.req("R-COMPARE-HARDWARE-VARIANTS", "R-COMPARE-HARDWARE-VARIANTS.packaging")
@pytest.mark.parametrize(
    "asked,stated,conflict",
    [
        ({"BOX"}, {"OEM"}, True),
        ({"OEM"}, {"BOX"}, True),
        ({"BOX"}, {"BOX"}, False),
        ({"OEM"}, {"OEM"}, False),
        ({"BOX"}, {"OEM", "BOX"}, False),
        ({"BOX"}, set(), False),
        (set(), {"OEM"}, False),
        (set(), {"BOX"}, False),
    ],
)
def test_packaging_conflict_uses_positive_evidence_on_both_sides(
    asked: set[str], stated: set[str], conflict: bool
) -> None:
    assert packaging_conflict(frozenset(asked), frozenset(stated)) is conflict


@pytest.mark.req("R-COMPARE-HARDWARE-VARIANTS", "R-COMPARE-HARDWARE-VARIANTS.packaging")
async def test_packaging_filter_excludes_conflicting_oem_or_box_and_abstains_when_unstated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_citilink(
        monkeypatch,
        [
            ("oem1", "Процессор Intel Core Ultra 7 265K OEM", 31000.0),
            ("tray1", "Процессор Intel Core Ultra 7 265K Tray", 31500.0),
            ("box1", "Процессор Intel Core Ultra 7 265K БОКС", 35990.0),
        ],
    )
    box_res = await server.compare_prices("Core Ultra 7 265K BOX", sources=["citilink"])
    assert box_res.cheapest is not None and box_res.cheapest.product_id == "oem1"
    assert box_res.cheapest_comparable is not None and box_res.cheapest_comparable.product_id == "box1"
    assert [w for w in box_res.warnings if w.startswith("identity_mismatch:")] == [
        "identity_mismatch: 2 offers state OEM, query asks BOX; not comparable"
    ]

    # Positive-evidence-on-both-sides: title without packaging abstains (not rejected as missing box).
    _stub_citilink(
        monkeypatch,
        [
            ("unstated", "Процессор Intel Core Ultra 7 265K", 33000.0),
            ("oem", "Процессор Intel Core Ultra 7 265K ОЕМ", 31000.0),
        ],
    )
    abstain_res = await server.compare_prices("Core Ultra 7 265K BOX", sources=["citilink"])
    assert abstain_res.cheapest_comparable is not None and abstain_res.cheapest_comparable.product_id == "unstated"

    # Reverse direction: query asks OEM, cheaper BOX is excluded.
    _stub_citilink(
        monkeypatch,
        [
            ("box", "Процессор Intel Core Ultra 7 265K BOX", 29000.0),
            ("oem", "Процессор Intel Core Ultra 7 265K ОЕМ", 31000.0),
        ],
    )
    oem_res = await server.compare_prices("Core Ultra 7 265K OEM", sources=["citilink"])
    assert oem_res.cheapest_comparable is not None and oem_res.cheapest_comparable.product_id == "oem"
    assert [w for w in oem_res.warnings if w.startswith("identity_mismatch:")] == [
        "identity_mismatch: 1 offer states BOX, query asks OEM; not comparable"
    ]

    # MPK query (3-digit model where has_code=False): matches OEM, abstains on unstated, excludes BOX.
    assert model_mismatch("Core Ultra 7 265K MPK", "Процессор Intel Core Ultra 7 265K OEM") is None
    assert model_mismatch("Core Ultra 7 265K MPK", "Процессор Intel Core Ultra 7 265K") is None
    _stub_citilink(
        monkeypatch,
        [
            ("box", "Процессор Intel Core Ultra 7 265K BOX", 29000.0),
            ("oem", "Процессор Intel Core Ultra 7 265K OEM", 31000.0),
        ],
    )
    mpk_oem = await server.compare_prices("Core Ultra 7 265K MPK", sources=["citilink"])
    assert mpk_oem.cheapest_comparable is not None and mpk_oem.cheapest_comparable.product_id == "oem"
    assert [w for w in mpk_oem.warnings if w.startswith("identity_mismatch:")] == [
        "identity_mismatch: 1 offer states BOX, query asks OEM; not comparable"
    ]

    _stub_citilink(
        monkeypatch,
        [
            ("box", "Процессор Intel Core Ultra 7 265K BOX", 29000.0),
            ("unstated", "Процессор Intel Core Ultra 7 265K", 32000.0),
        ],
    )
    mpk_abstain = await server.compare_prices("Core Ultra 7 265K MPK", sources=["citilink"])
    assert mpk_abstain.cheapest_comparable is not None and mpk_abstain.cheapest_comparable.product_id == "unstated"

    # Query states no packaging: both OEM and BOX stay comparable.
    _stub_citilink(
        monkeypatch,
        [
            ("oem", "Процессор Intel Core Ultra 7 265K OEM", 31000.0),
            ("box", "Процессор Intel Core Ultra 7 265K BOX", 35000.0),
        ],
    )
    plain_res = await server.compare_prices("Core Ultra 7 265K", sources=["citilink"])
    assert plain_res.cheapest_comparable is not None and plain_res.cheapest_comparable.product_id == "oem"
    assert not [w for w in plain_res.warnings if w.startswith("identity_mismatch:")]


# END_BLOCK_PACKAGING_TESTS


# START_BLOCK_COLOR_TESTS
@pytest.mark.req("R-COMPARE-HARDWARE-VARIANTS", "R-COMPARE-HARDWARE-VARIANTS.colors")
@pytest.mark.parametrize(
    "text,expected",
    [
        ("iPhone 16 128GB White", frozenset({"white"})),
        ("Смартфон Apple iPhone 16 128 ГБ белый", frozenset({"white"})),
        ("Клавиатура механическая белая", frozenset({"white"})),
        ("Смартфон Apple iPhone 16 128 ГБ чёрный", frozenset({"black"})),
        ("Смартфон Apple iPhone 16 128 ГБ черный", frozenset({"black"})),
        ("Sony WH-1000XM5 Black", frozenset({"black"})),
        ("Наушники Sony WH-1000XM5 серебристые", frozenset({"silver"})),
        ("Наушники Sony WH-1000XM5 цвет: серебро", frozenset({"silver"})),
        ("MacBook Air Space Gray", frozenset({"gray"})),
        ("MacBook Air Space Grey", frozenset({"gray"})),
        ("Пылесос Dyson V15 серый", frozenset({"gray"})),
        ("Nintendo Switch Mario Red", frozenset({"red"})),
        ("Чехол красный", frozenset({"red"})),
        ("Samsung Galaxy S25 Blue", frozenset({"blue"})),
        ("Samsung Galaxy S25 синий", frozenset({"blue"})),
        ("Samsung Galaxy S25 голубой", frozenset({"blue"})),
        ("Samsung Galaxy S25 тёмно-синий", frozenset({"blue"})),
        ("iPhone 16 зелёный", frozenset({"green"})),
        ("iPhone 16 зеленый", frozenset({"green"})),
        ("iPhone 16 Pro Gold", frozenset({"gold"})),
        ("iPhone 16 Pro золотой", frozenset({"gold"})),
        ("iPhone 16 Pink", frozenset({"pink"})),
        ("iPhone 16 розовый", frozenset({"pink"})),
        ("iPhone 16 Purple", frozenset({"purple"})),
        ("iPhone 16 фиолетовый", frozenset({"purple"})),
        ("iPhone 16 Pro Titanium", frozenset({"titanium"})),
        ("iPhone 16 Pro натуральный титан", frozenset({"titanium"})),
        ("iPhone 16 Pro титановый", frozenset({"titanium"})),
        ("Клавиатура черно-белая", frozenset({"black", "white"})),
        # Stem & unrelated-word false-positive guards.
        ("Сервер Dell PowerEdge серверный", frozenset()),
        ("Серия процессоров Intel 14-й серии из 5 серий, серийный номер", frozenset()),
        ("Система охлаждения с синтетическим маслом, сервис", frozenset()),
        ("Доставка Краснодар и Красноярск", frozenset()),
        ("Постельное белье из Беларуси, белок 20г", frozenset()),
        ("Чернила для принтера, черника", frozenset()),
        ("Доставка Зеленоград, голубь, роза, Титаник", frozenset()),
        # Brand / product-line guards.
        ("SSD накопитель WD Black SN850X 1TB", frozenset()),
        ("SSD накопитель WD Blue SN580 1TB", frozenset()),
        ("Блок питания DeepCool PQ850M 850W 80 Plus Gold", frozenset()),
        ("Смартфон Black Shark 5 Pro", frozenset()),
        ("Смартфон Blackview BV9300", frozenset()),
        ("Триммер Greenworks 40V", frozenset()),
    ],
)
def test_color_extraction_maps_canonical_buckets_without_false_positives(text: str, expected: frozenset[str]) -> None:
    assert extract_color_tokens(text) == expected


@pytest.mark.req("R-COMPARE-HARDWARE-VARIANTS", "R-COMPARE-HARDWARE-VARIANTS.colors")
async def test_color_filter_separates_white_vs_black_abstains_and_guards_wd_black(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_citilink(
        monkeypatch,
        [
            ("black1", "Смартфон Apple iPhone 16 128 ГБ черный", 59000.0),
            ("black2", "Смартфон Apple iPhone 16 128 ГБ Black", 59500.0),
            ("white_ru", "Смартфон Apple iPhone 16 128 ГБ белый", 64990.0),
        ],
    )
    white_res = await server.compare_prices("iPhone 16 128GB White", sources=["citilink"])
    assert white_res.cheapest is not None and white_res.cheapest.product_id == "black1"
    assert white_res.cheapest_comparable is not None and white_res.cheapest_comparable.product_id == "white_ru"
    assert [w for w in white_res.warnings if w.startswith("identity_mismatch:")] == [
        "identity_mismatch: 2 offers state black, query asks white; not comparable"
    ]

    # Positive-evidence-on-both-sides: uncolored title abstains (stays comparable).
    _stub_citilink(
        monkeypatch,
        [
            ("black", "Смартфон Apple iPhone 16 128 ГБ черный", 59000.0),
            ("uncolored", "Смартфон Apple iPhone 16 128 ГБ", 62000.0),
        ],
    )
    abstain_res = await server.compare_prices("iPhone 16 128GB White", sources=["citilink"])
    assert abstain_res.cheapest_comparable is not None and abstain_res.cheapest_comparable.product_id == "uncolored"

    # WD Black brand/product-line guard:
    # 1) Query asks "WD Black SN850X 1TB", title has "WD Black SN850X 1TB" -> no conflict.
    # 2) Query asks "SSD 1TB Black", title has "SSD WD Black 1TB" -> matches (no conflict).
    # 3) Query asks "WD Black 1TB", title has "WD Blue 1TB" -> excluded as different model line.
    assert (
        colors_conflict(extract_color_tokens("WD Black SN850X 1TB"), extract_color_tokens("SSD WD Black SN850X 1TB"))
        is False
    )
    assert colors_conflict(extract_color_tokens("SSD 1TB Black"), extract_color_tokens("SSD WD Black 1TB")) is False
    assert model_mismatch("WD Black 1TB", "SSD WD Blue 1TB") is not None

    # Ozon card candidate also respects packaging and color when picking the single card read.
    tiles = [
        ("101", "Процессор Intel Core Ultra 7 265K OEM", 31000.0, True),
        ("102", "Процессор Intel Core Ultra 7 265K BOX", 35000.0, True),
    ]
    assert pick_card_candidate("Core Ultra 7 265K BOX", tiles) == "102"


# END_BLOCK_COLOR_TESTS
