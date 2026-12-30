"""Checkout acceptance cases for the opt-in CLI, independent of model or marketplace access.

START_MODULE_CONTRACT
PURPOSE: Test quantity, eligibility, fulfilment and RUB totals at the consumer boundary.
SCOPE: Explicit arithmetic inputs plus captured, provenance-pinned METRO and Auchan searches.
DEPENDS: marketplace_connector.cli_dx; compare_connector; native parsers and models; pytest.
LINKS: M-COMPARE-BASKET; M-MARKETPLACE; R-COMPARE-BASKET.lines; R-OFFLINE; R-FIXTURES.
END_MODULE_CONTRACT
START_MODULE_MAP
  _run: Exercise the real compare CLI and JSON formatter.
  _shops: Deterministic arithmetic inputs in place of remote search only.
  test_*: Checkout, validation, constraints and native retail evidence.
END_MODULE_MAP
"""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from compare_connector import server
from compare_connector.models_output import MarketOffer
from marketplace_connector import cli_dx

PACKAGES = Path(__file__).resolve().parents[2]


def _run(tmp_path, items, *, sources="magnit,metro", fmt="json", **options):
    path = tmp_path / "basket.json"
    path.write_text(json.dumps({"items": items, **options}, ensure_ascii=False), encoding="utf-8")
    out, err, code = cli_dx.run_compare_cli(["--basket-lines", str(path), "--sources", sources, "--format", fmt])
    assert code == 0, err
    assert not err
    return json.loads(out) if fmt == "json" else out


def _shops(monkeypatch, catalogue):
    # A controlled ranked pool, not invented store markup. Parsing and adapter behaviour are checked separately.
    def fake_search(name):
        async def search(query, limit):
            return [
                MarketOffer(source=name, product_id=f"{name}-{i}", title=t, price_rub=p, **extra)
                for i, (t, p, extra) in enumerate(catalogue.get(name, {}).get(query, [])[:limit])
            ]

        return search

    monkeypatch.delenv("MARKETPLACE_SOURCES", raising=False)
    monkeypatch.setattr(server, "_SEARCH_IMPLS", {name: fake_search(name) for name in catalogue})
    monkeypatch.setattr(server, "SOURCES", dict.fromkeys(catalogue, object()))


@pytest.mark.req("R-COMPARE-BASKET.lines", "R-COMPARE-BASKET.math", "R-NO-FABRICATION")
def test_two_litres_and_ten_eggs_compare_checkout_cost_not_stickers_or_unit_prices(tmp_path, monkeypatch):
    _shops(
        monkeypatch,
        {
            "magnit": {
                "молоко": [("Молоко 2,5% 900 мл", 81, {})],
                "яйца": [("Яйца С1 10 шт", 72, {})],
            },
            "metro": {
                "молоко": [
                    ("Молоко 3,2% 1 л", 60, {}),
                    ("Молоко 2.5% 900 мл", 89, {}),
                    ("Молоко 2,5% 1 л", 95, {}),
                ],
                "яйца": [("Яйца С2 10 шт", 60, {}), ("Яйца С1 10 шт", 90, {})],
            },
        },
    )
    lines = [
        {"query": "молоко", "quantity": 2, "unit": "l", "required_attributes": {"fat": "2.5%"}},
        {"query": "яйца", "quantity": 10, "unit": "pcs", "required_attributes": {"category": "С1"}},
    ]
    data = _run(tmp_path, lines)
    metro, magnit = data["single_store_totals"]
    assert (metro["source"], metro["total_rub"]) == ("metro", 280)  # 2*95 + 90
    assert (magnit["source"], magnit["total_rub"]) == ("magnit", 315)  # 3*81 + 72
    assert data["split_basket_total_rub"] == 262 and data["split_savings_rub"] == 18
    assert data["items"][0]["store_prices_rub"] == {"metro": 190, "magnit": 243}
    choice = data["items"][0]["best_offer"]
    assert choice["price_rub"] == 95 and choice["purchase"]["sale_units"] == 2
    assert choice["purchase"]["line_total_rub"] == 190 and choice["purchase"]["surplus"] == 0
    other = magnit["item_offers"]["молоко"]["purchase"]
    assert (other["sale_units"], other["purchased_quantity"], other["surplus"], other["unit"]) == (3, 2.7, 0.7, "l")
    for fmt in ("table", "markdown", "csv"):
        rendered = _run(tmp_path, lines, fmt=fmt)
        assert "190" in rendered and "72" in rendered and "2" in rendered


@pytest.mark.req("R-COMPARE-BASKET.lines", "R-NO-FABRICATION")
def test_no_phantom_unit_or_conditional_or_forbidden_substitute(tmp_path, monkeypatch):
    _shops(
        monkeypatch,
        {
            "metro": {
                "чай": [
                    ("Чай листовой", 20, {}),
                    ("Чай листовой 250 г / 500 г", 19, {}),
                    ("Чай листовой 250 г", 18, {"price_kind": "card"}),
                    ("Чай листовой 250 г", 17, {"in_stock": False}),
                    ("Чай листовой 250 г", 16, {"brand": "B"}),
                ],
                "кофе": [("Кофе арабика 250 г", 300, {"brand": "A"}), ("Кофе 100 г", 200, {"brand": "B"})],
                "масло": [("Масло рафинированное 1 л", 100, {})],
            }
        },
    )
    data = _run(
        tmp_path,
        [
            {"query": "чай", "quantity": 500, "unit": "g", "excluded_brands": ["B"]},
            {
                "query": "кофе",
                "quantity": 2,
                "unit": "package",
                "preferred_package_size": "250 g",
                "preferred_brands": ["A"],
                "allow_substitutes": False,
            },
            {"query": "масло", "quantity": 1, "unit": "l", "required_attributes": {"type": "extra virgin"}},
        ],
        sources="metro",
    )
    assert data["complete"] and not data["split_complete"]
    assert data["split_missing_items"] == ["чай", "масло"]
    assert data["split_basket_total_rub"] == 600 and data["best_single_store_total_rub"] is None
    assert data["items"][0]["best_offer"] is None and not data["items"][0]["store_prices_rub"]
    assert data["items"][1]["best_offer"]["brand"] == "A"


@pytest.mark.req("R-COMPARE-BASKET.lines", "R-COMPARE-BASKET.tool")
@pytest.mark.parametrize(
    "change",
    [
        {"quantity": True},
        {"quantity": 0},
        {"quantity": 1.2, "unit": "pcs"},
        {"quantity": 1.2, "unit": "package"},
        {"quantity": "2"},
        {"unit": "bottles"},
        {"required_attributes": {"allergen": "unknown"}},
        {"preferred_package_size": "250g / 500g"},
        {"allow_substitutes": "no"},
        {"unit_price": 17},
        {"query": " ЧАЙ "},
    ],
)
def test_invalid_lines_stop_before_search(tmp_path, monkeypatch, change):
    calls = []

    async def search(query, limit):
        calls.append(query)
        return []

    monkeypatch.setattr(server, "_SEARCH_IMPLS", {"metro": search})
    monkeypatch.setattr(server, "SOURCES", {"metro": object()})
    payload = {
        "items": [
            {"query": "сыр", "quantity": 2, "unit": "kg", **change},
            {"query": "чай", "quantity": 50, "unit": "g"},
        ]
    }
    path = tmp_path / "bad.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    out, err, code = cli_dx.run_compare_cli(["--basket-lines", str(path), "--sources", "metro"])
    assert code == 2 and "invalid basket" in err and not out
    assert not calls


def _native(monkeypatch, source, files):
    from auchan_connector import models_output as auchan_models
    from auchan_connector import parser as auchan_parser
    from metro_connector import models_output as metro_models
    from metro_connector import parser as metro_parser

    parser, response = {
        "auchan": (auchan_parser, auchan_models.AuchanSearchResponse),
        "metro": (metro_parser, metro_models.MetroSearchResponse),
    }[source]

    async def search(query, **kwargs):
        # Substitute only the remote search, reusing the connector’s pinned data, parser and typed response.
        filename = PACKAGES / f"{source}-connector" / "tests" / "fixtures" / files[query]
        rows = parser.parse_search_payload(json.loads(filename.read_text(encoding="utf-8")))["items"]
        return response(items=rows)

    monkeypatch.delenv("MARKETPLACE_SOURCES", raising=False)
    monkeypatch.setattr(server, "SOURCES", {source: SimpleNamespace(**{f"{source}_search": search})})


@pytest.mark.req("R-COMPARE-BASKET.lines", "R-METRO-CONNECTOR.prices", "R-NO-FABRICATION")
@pytest.mark.parametrize(
    ("packs", "use_online_tiers", "total", "threshold"),
    [(2, True, 484, None), (3, False, 726, None), (3, True, 654, 3), (47, True, None, None)],
)
def test_only_known_eligible_online_tier_for_available_packs(
    tmp_path, monkeypatch, packs, use_online_tiers, total, threshold
):
    _native(
        monkeypatch, "metro", {"молоко Распак": "search_online_levels_live.json", "молоко": "search_milk_live.json"}
    )
    data = _run(
        tmp_path,
        [
            {"query": "молоко Распак", "quantity": packs, "unit": "package"},
            {"query": "молоко", "quantity": 2000, "unit": "ml", "required_attributes": {"fat": "3.2%"}},
        ],
        sources="metro",
        use_online_tiers=use_online_tiers,
    )
    dry, milk = [line["best_offer"] for line in data["items"]]
    # 2 x 1 l at 119 beats 3 x 973 ml at 104. No conversion from mass to volume.
    assert milk["price_rub"] == 119 and milk["purchase"]["line_total_rub"] == 238
    assert milk["purchase"]["purchased_quantity"] == 2000 and milk["purchase"]["unit"] == "ml"
    assert data["single_store_totals"][0]["store_key"] == "10"
    if total is None:
        assert dry is None and data["best_single_store_total_rub"] is None
        assert data["split_basket_total_rub"] == 238 and not data["split_complete"]
    else:
        assert dry["price_rub"] == 242  # the original single-item price never becomes 218 or in-store 199
        line = dry["purchase"]
        assert line["regular_total_rub"] == 242 * packs and line["line_total_rub"] == total
        assert line["applied_min_qty"] == threshold
        assert data["best_single_store_total_rub"] == total + 238
        assert data["split_basket_total_rub"] == total + 238


@pytest.mark.req("R-COMPARE-BASKET.lines", "R-AUCHAN-CONNECTOR.prices", "R-NO-FABRICATION")
def test_weight_step_is_an_estimate_not_a_one_kg_pack(tmp_path, monkeypatch):
    _native(monkeypatch, "auchan", dict.fromkeys(("сыр Лакомо", "сыр тофу"), "search_milk_live.json"))
    data = _run(
        tmp_path,
        [
            {"query": "сыр Лакомо", "quantity": 600, "unit": "g"},
            {"query": "сыр тофу", "quantity": 0.75, "unit": "kg"},
        ],
        sources="auchan",
    )
    cheese, tofu = [line["best_offer"] for line in data["items"]]
    assert cheese["price_rub"] == 749.99
    line = cheese["purchase"]
    assert line["estimated"] and line["basis"] == "weight_step"
    assert (line["sale_units"], line["purchased_quantity"], line["surplus"], line["unit"]) == (3, 750, 150, "g")
    assert line["line_total_rub"] == 562.49  # 749.99 per kg x 0.75 kg, rounded only at the end
    assert tofu["purchase"]["sale_units"] == 3 and not tofu["purchase"]["estimated"]
    assert data["best_single_store_total_rub"] == 952.46
    assert any(note.startswith("estimated_weight:") for note in data["warnings"])


@pytest.mark.req("R-COMPARE-BASKET.lines", "R-NO-FABRICATION")
def test_mandatory_evidence_and_decimal_edges_are_not_optimistic(tmp_path, monkeypatch):
    _shops(
        monkeypatch,
        {
            "metro": {
                "молоко": [
                    ("Молоко 12.5% 100 мл", 8, {}),
                    ("Молоко 100 мл", 9, {}),
                    ("Молоко 2,5% 100 мл", 10, {"brand": "B"}),
                ],
                "чай": [("Чай 100 г", 30, {"brand": "A"})],
                "яйца": [("Яйца С1", 90, {})],
            }
        },
    )
    data = _run(
        tmp_path,
        [
            {
                "query": "молоко",
                "quantity": 0.3,
                "unit": "l",
                "required_attributes": {"fat": "2,5%"},
                "preferred_brands": ["A"],
                "allow_substitutes": True,
            },
            {"query": "чай", "quantity": 0.7, "unit": "kg"},
            {"query": "яйца", "quantity": 10, "unit": "pcs"},
        ],
        sources="metro",
    )
    milk, tea, eggs = [item["best_offer"] for item in data["items"]]
    assert milk["purchase"]["sale_units"] == 3 and milk["purchase"]["line_total_rub"] == 30
    assert milk["purchase"]["substitutions"] == ["brand"]
    assert tea["purchase"]["sale_units"] == 7 and tea["purchase"]["surplus"] == 0
    assert eggs is None and data["split_missing_items"] == ["яйца"]
    assert data["split_basket_total_rub"] == 240 and data["split_savings_rub"] is None
