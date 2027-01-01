"""Checkout acceptance cases for the opt-in CLI and MCP, independent of model or marketplace access.

START_MODULE_CONTRACT
PURPOSE: Test quantity, eligibility, fulfilment and RUB totals at the consumer boundary.
SCOPE: Explicit arithmetic inputs plus captured, provenance-pinned METRO and Auchan searches.
DEPENDS: marketplace_connector.cli, cli_dx; compare_connector; native parsers and models; fastmcp; pytest.
LINKS: M-COMPARE-BASKET; M-COMPARE-CHECKOUT; M-MARKETPLACE; R-COMPARE-BASKET.lines; R-COMPARE-CHECKOUT.basket;
       M-MARKETPLACE-CLI-DX; R-GROCERY-LOCATION; R-OFFLINE; R-FIXTURES; R-NO-FABRICATION.
KEYWORDS: Extra Virgin, ingredient, percentage, range endpoint, delivery, default store, zone allowlist.
END_MODULE_CONTRACT
START_MODULE_MAP
  _run: Exercise the real compare CLI and JSON formatter.
  _shops: Deterministic arithmetic inputs in place of remote search only.
  BLOCK_CLI_LOCATION: Check each requested point and zero reads for invalid or unlisted destinations.
  BLOCK_LABEL_EVIDENCE: Hold strict label requirements through basket selection and delivery.
  test_*: Checkout, validation, constraints and native retail evidence.
END_MODULE_MAP
"""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from compare_connector import server
from compare_connector.models_output import MarketOffer, SaleTerms
from fastmcp import Client
from marketplace_connector import cli, cli_dx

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


# START_BLOCK_CLI_LOCATION
@pytest.fixture
def metro_basket_cli(tmp_path, monkeypatch):
    """Exercise CLI parsing, scope binding and the real adapter. Replace only the connector search."""
    from metro_connector.models_output import MetroSearchResponse

    calls = []

    async def search(query, *, page, limit, **selectors):
        calls.append((query, selectors.get("store_id"), limit))
        return MetroSearchResponse(query=query, page=page, **selectors)

    monkeypatch.setattr(server, "SOURCES", {"metro": SimpleNamespace(metro_search=search)})
    monkeypatch.setenv("MARKETPLACE_SOURCES", "metro")
    monkeypatch.setenv("COMPARE_AUTO_CBR_FX", "0")
    for key in ("COMPARE_EUR_RUB_RATE", "MCP_PRICE_HISTORY", "MCP_PRICE_HISTORY_DB", "MARKETPLACE_PRICE_HISTORY_DB"):
        monkeypatch.delenv(key, raising=False)
    zones = {"A": {"bounds": [1, 1, 2, 2], "stores": {"magnit": "992301"}}}
    monkeypatch.setenv("COMPARE_GROCERY_ZONES", json.dumps(zones))
    path = tmp_path / "basket.json"
    items = [{"query": q, "quantity": 1, "unit": "package"} for q in ("tea", "coffee")]
    path.write_text(json.dumps({"items": items}), encoding="utf-8")
    return ["compare", "--basket-lines", str(path), "--sources=metro", "--limit=7", "--format=json"], calls


@pytest.mark.req("R-GROCERY-LOCATION.routing", "R-GROCERY-LOCATION.evidence")
def test_cli_basket_lines_route_each_search_to_default_store(metro_basket_cli, monkeypatch, capsys):
    args, calls = metro_basket_cli
    monkeypatch.setenv("COMPARE_GROCERY_LOCATION", '{"stores":{"metro":11}}')
    assert cli.main(args) == 0
    assert sorted(calls) == [("coffee", 11, 7), ("tea", 11, 7)]
    location = json.loads(capsys.readouterr().out)["locations"]["metro"]
    assert (location["origin"], location["selected_id"], location["store_keys"]) == ("default", "11", [])


@pytest.mark.req("R-GROCERY-LOCATION.input", "R-GROCERY-LOCATION.zones")
@pytest.mark.parametrize("target", ['{"stores":{"metro":0}}', '{"zone":"B"}'])
def test_cli_basket_lines_reject_invalid_default_before_search(metro_basket_cli, monkeypatch, capsys, target):
    args, calls = metro_basket_cli
    monkeypatch.setenv("COMPARE_GROCERY_LOCATION", target)
    rc = cli.main(args)
    output = capsys.readouterr()
    assert calls == []
    assert rc == 1 and not output.out and "bad_request" in output.err


@pytest.mark.req("R-GROCERY-LOCATION.zones", "R-GROCERY-LOCATION.routing")
def test_cli_basket_lines_do_not_query_unlisted_zone_source(metro_basket_cli, monkeypatch, capsys):
    args, calls = metro_basket_cli
    monkeypatch.setenv("COMPARE_GROCERY_LOCATION", '{"zone":"A"}')
    assert cli.main(args) == 0
    assert calls == []
    data = json.loads(capsys.readouterr().out)
    assert not data["complete"] and data["locations"]["metro"]["reason"] == "configured_zone_source_unlisted"


# END_BLOCK_CLI_LOCATION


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


@pytest.mark.req("R-COMPARE-BASKET.lines", "R-COMPARE-COMPARABLE-OUTLIER", "R-NO-FABRICATION")
@pytest.mark.parametrize(("small_price", "expected"), [(20, 80), (3, 100)])
def test_outlier_threshold_applies_to_the_requested_amount(tmp_path, monkeypatch, small_price, expected):
    _shops(
        monkeypatch,
        {
            "metro": {
                "молоко": [("Молоко 250 мл", small_price, {})] + [("Молоко 1 л", n, {}) for n in (100, 101, 102)],
                "яйца": [("Яйца 10 шт", 90, {})],
            }
        },
    )
    data = _run(
        tmp_path,
        [
            {"query": "молоко", "quantity": 1, "unit": "l"},
            {"query": "яйца", "quantity": 10, "unit": "pcs"},
        ],
        sources="metro",
    )
    assert data["best_single_store_total_rub"] == expected + 90
    assert data["items"][0]["best_offer"]["purchase"]["line_total_rub"] == expected
    # Explain a rejected checkout amount, not the comparison tool’s unrelated sticker-price warning.
    notes = data["items"][0]["warnings"]
    assert not any("cheapest_comparable" in note for note in notes)
    assert any(note.startswith("line_outlier:") for note in notes) == (small_price == 3)


@pytest.mark.req("R-COMPARE-BASKET.lines", "R-METRO-CONNECTOR.prices")
@pytest.mark.parametrize("first", [23, 24])
def test_one_stock_is_not_spent_by_two_queries(tmp_path, monkeypatch, first):
    _native(monkeypatch, "metro", dict.fromkeys(("молоко Распак", "молоко сухое"), "search_online_levels_live.json"))
    plan = [
        {"query": "молоко Распак", "quantity": first, "unit": "package"},
        {"query": "молоко сухое", "quantity": 23, "unit": "package"},
    ]
    data = _run(tmp_path, plan, sources="metro", use_online_tiers=True)
    if first == 23:
        assert data["split_complete"] and data["best_single_store_total_rub"] == 10028
        assert data["items"][1]["best_offer"]["purchase"]["available_sale_units"] == 46
    else:
        assert data["complete"] and not data["split_complete"]
        assert data["split_missing_items"] == ["молоко сухое"]
        assert data["split_basket_total_rub"] == 24 * 218
        assert data["best_single_store_total_rub"] is data["split_savings_rub"] is None
        assert any(w.startswith("stock_conflict:") for w in data["warnings"])
        for fmt in ("table", "markdown"):
            summary = _run(tmp_path, plan, sources="metro", fmt=fmt, use_online_tiers=True)
            assert "partial 1/2" in summary and "Sources OK" in summary


@pytest.mark.req("R-COMPARE-BASKET.lines", "R-COMPARE-BASKET.store")
def test_split_and_single_store_allocate_independently(tmp_path, monkeypatch):
    from compare_connector.models_output import SaleTerms

    # A spends its only pack on line 1 for a single order, but the split can still buy line 2 at A.
    async def a(query, limit):
        return [
            MarketOffer(
                source="magnit", product_id="A1", title="Чай листовой", price_rub=100, sale_terms=SaleTerms(available=1)
            )
        ]

    async def b(query, limit):
        if query != "чай":
            return []
        return [MarketOffer(source="metro", product_id="B1", title="Чай", price_rub=90)]

    monkeypatch.delenv("MARKETPLACE_SOURCES", raising=False)
    monkeypatch.setattr(server, "_SEARCH_IMPLS", {"magnit": a, "metro": b})
    monkeypatch.setattr(server, "SOURCES", dict.fromkeys(("magnit", "metro"), object()))
    data = _run(tmp_path, [{"query": q, "quantity": 1, "unit": "package"} for q in ("чай", "чай листовой")])
    assert data["best_single_store"] is None
    assert data["split_complete"] and data["split_basket_total_rub"] == 190
    assert data["split_savings_rub"] is None


@pytest.mark.req("R-COMPARE-BASKET.lines", "R-MAGNIT-CONNECTOR.prices")
@pytest.mark.parametrize(("milk", "apples", "total"), [(22, 10.4, 3289.41), (23, 11, None)])
def test_stock_counts_packs_and_grams_in_their_own_units(tmp_path, monkeypatch, milk, apples, total):
    from magnit_connector.models_output import MagnitSearchResponse
    from magnit_connector.parser import parse_search

    async def replay(query, **kwargs):
        name = "search_milk.json" if query.startswith("молоко") else "search_apples_weighted.json"
        raw = json.loads((PACKAGES / "magnit-connector" / "tests" / "fixtures" / name).read_text(encoding="utf-8"))
        items = parse_search(raw, store_code="992301")["items"]
        return MagnitSearchResponse(items=items, store_code="992301")

    monkeypatch.delenv("MARKETPLACE_SOURCES", raising=False)
    monkeypatch.setattr(server, "SOURCES", {"magnit": SimpleNamespace(magnit_search=replay)})
    data = _run(
        tmp_path,
        [
            {"query": "молоко Кореновочка", "quantity": milk, "unit": "package"},
            {"query": "яблоки Симиренко", "quantity": apples, "unit": "kg"},
        ],
        sources="magnit",
    )
    assert data["complete"]
    assert data["split_basket_total_rub"] == data["best_single_store_total_rub"] == total
    if total is None:
        assert not data["split_complete"] and len(data["split_missing_items"]) == 2
    else:
        assert [i["best_offer"]["purchase"]["available_sale_units"] for i in data["items"]] == [22, 13]


@pytest.mark.req("R-COMPARE-BASKET.lines", "R-AUCHAN-CONNECTOR.prices")
@pytest.mark.parametrize(
    "line",
    [
        {"query": "молоко", "quantity": 1, "unit": "kg", "required_attributes": {"type": "топлёное"}},
        {"query": "сыр Лакомо", "quantity": 600, "unit": "g", "preferred_package_size": "250 g"},
    ],
)
def test_category_and_weight_step_do_not_prove_a_pack(tmp_path, monkeypatch, line):
    _native(monkeypatch, "auchan", dict.fromkeys((line["query"], "сыр тофу"), "search_milk_live.json"))
    data = _run(
        tmp_path,
        [
            {**line, "allow_substitutes": False},
            {"query": "сыр тофу", "quantity": 750, "unit": "g"},
        ],
        sources="auchan",
    )
    assert data["split_missing_items"] == [line["query"]]
    assert data["split_basket_total_rub"] == 389.97
    assert data["best_single_store_total_rub"] is None


@pytest.mark.req("R-COMPARE-BASKET.lines", "R-COMPARE-BASKET.store", "R-METRO-CONNECTOR.prices")
@pytest.mark.parametrize("mutation", ["store_id", "sizes"])
def test_reject_mislocated_or_ambiguous_metro_quantity(tmp_path, monkeypatch, mutation):
    from metro_connector.models_output import MetroSearchResponse
    from metro_connector.parser import parse_search_payload

    async def replay(query, **kwargs):
        name = "search_milk_live.json" if query == "молоко" else "search_online_levels_live.json"
        raw = json.loads((PACKAGES / "metro-connector" / "tests" / "fixtures" / name).read_text(encoding="utf-8"))
        if query != "молоко":
            first = raw["data"]["search"]["products"]["products"][0]
            # One change to the real result: a different stock location OR an ambiguous title.
            if mutation == "store_id":
                first["stocks"][0]["store_id"] = 11
            else:
                first["name"] = "Молоко Распак 150 г / 250 г"
        return MetroSearchResponse(store_id=10, items=parse_search_payload(raw)["items"])

    monkeypatch.delenv("MARKETPLACE_SOURCES", raising=False)
    monkeypatch.setattr(server, "SOURCES", {"metro": SimpleNamespace(metro_search=replay)})
    data = _run(
        tmp_path,
        [
            {"query": "молоко Распак", "quantity": 500, "unit": "g"},
            {"query": "молоко", "quantity": 2, "unit": "l"},
        ],
        sources="metro",
        use_online_tiers=True,
    )
    assert data["split_missing_items"] == ["молоко Распак"]
    assert data["split_basket_total_rub"] == 238
    assert data["best_single_store_total_rub"] is None


@pytest.mark.req("R-COMPARE-BASKET.lines", "R-YANDEX-EDA-CONNECTOR.hosts-and-identity")
def test_weighted_stock_counts_sale_quanta_not_kilograms(tmp_path, monkeypatch):
    from yandex_eda_connector.models_output import YandexEdaSearchResponse
    from yandex_eda_connector.parser import parse_fts_search_response

    async def replay(query, **kwargs):
        name = "search_apples.json" if query.startswith("яблоки") else "search_milk.json"
        raw = json.loads((PACKAGES / "yandex-eda-connector" / "tests" / "fixtures" / name).read_text(encoding="utf-8"))
        return YandexEdaSearchResponse(items=parse_fts_search_response(raw)[0])

    monkeypatch.delenv("MARKETPLACE_SOURCES", raising=False)
    monkeypatch.setattr(server, "SOURCES", {"yandex_eda": SimpleNamespace(yandex_eda_search=replay)})
    for amount in (8.8, 8.9):
        data = _run(
            tmp_path,
            [
                {"query": "яблоки Гренни Смит", "quantity": amount, "unit": "kg"},
                {"query": "молоко", "quantity": 1, "unit": "l"},
            ],
            sources="yandex_eda",
        )
        assert data["complete"] and data["items"][1]["best_offer"] is not None
        apples = data["items"][0]["best_offer"]
        if amount == 8.8:
            assert apples["purchase"]["line_total_rub"] == 880
        else:
            assert apples is None and not data["split_complete"]


@pytest.mark.req("R-COMPARE-BASKET.lines", "R-COMPARE-BASKET.tool")
def test_empty_explicit_selection_must_not_expand_to_every_grocer(tmp_path, monkeypatch):
    calls = []

    async def search(query, limit):
        calls.append(query)
        return []

    monkeypatch.setattr(server, "_SEARCH_IMPLS", {"metro": search})
    monkeypatch.setattr(server, "SOURCES", {"metro": object()})
    monkeypatch.delenv("MARKETPLACE_SOURCES", raising=False)
    plan = {"items": [{"query": q, "quantity": 2, "unit": "package"} for q in ("чай", "кофе")]}
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(plan), encoding="utf-8")
    out, _, status = cli_dx.run_compare_cli(["--basket-lines", str(path), "--sources", ""])
    assert not calls and not out and status == 2


@pytest.mark.req("R-COMPARE-BASKET.lines", "R-METRO-CONNECTOR.prices", "R-NO-FABRICATION")
@pytest.mark.parametrize(
    "size", ["150-250 г", "150 г – 250 г", "150/250 г", "от 150 до 250 г", "до 250 г", "примерно 250 г"]
)
def test_range_endpoint_is_not_a_fixed_pack(tmp_path, monkeypatch, size):
    from metro_connector.models_output import MetroSearchResponse
    from metro_connector.parser import parse_search_payload

    async def search(query, **kwargs):
        dry = query == "молоко Распак"
        name = "search_online_levels_live.json" if dry else "search_milk_live.json"
        raw = json.loads((PACKAGES / "metro-connector" / "tests" / "fixtures" / name).read_text(encoding="utf-8"))
        if dry:
            # Keep the priced SKU and stock; only mutate its title, from one fixed measure to a range.
            raw["data"]["search"]["products"]["products"][0]["name"] = "Молоко Распак " + size
        return MetroSearchResponse(store_id=10, items=parse_search_payload(raw)["items"])

    monkeypatch.delenv("MARKETPLACE_SOURCES", raising=False)
    monkeypatch.setattr(server, "SOURCES", {"metro": SimpleNamespace(metro_search=search)})
    data = _run(
        tmp_path,
        [
            {"query": "молоко Распак", "quantity": 500, "unit": "g"},
            {"query": "молоко", "quantity": 2, "unit": "l"},
        ],
        sources="metro",
    )
    assert data["items"][0]["best_offer"] is None
    assert data["split_missing_items"] == ["молоко Распак"]
    assert not data["split_complete"] and data["split_basket_total_rub"] == 238
    assert data["best_single_store_total_rub"] is None


# START_BLOCK_LABEL_EVIDENCE
@pytest.mark.req("R-COMPARE-BASKET.lines", "R-COMPARE-CHECKOUT.basket", "R-NO-FABRICATION")
@pytest.mark.parametrize(
    ("oil_ids", "multipack", "total"),
    [
        (("pure",), False, 930),
        (("pure", "blend"), False, 930),
        (("blend",), False, None),
        (("mixture",), False, None),
        (("pure",), True, 870),
        (("pure", "blend"), True, 870),  # A 2 × 90 g sale pack still has the requested size.
    ],
)
async def test_required_type_is_not_an_added_ingredient(monkeypatch, oil_ids, multipack, total):
    def offer(product_id, title, price):
        return MarketOffer(
            source="globus",
            store_key="5011",
            product_id=product_id,
            title=title,
            price_rub=price,
            in_stock=True,
            sale_terms=SaleTerms(available=10),
        )

    butter, oil = "масло сливочное", "масло оливковое"
    oils = {
        "pure": offer("pure", "Масло оливковое Extra Virgin 1 л", 600),
        "blend": offer("blend", "Масло оливковое рафинированное с добавлением Extra Virgin 1 л", 400),
        "mixture": offer("mixture", "Масло оливковое, смесь рафинированного и Extra Virgin 1 л", 400),
    }
    catalogue = {butter: [offer("plain", "Масло сливочное 180 г", 160)], oil: [oils[key] for key in oil_ids]}
    if multipack:
        catalogue[butter].append(offer("split", "Масло сливочное 2 × 90 г", 130))

    async def search(query, limit):
        return catalogue[query][:limit]

    monkeypatch.delenv("MARKETPLACE_SOURCES", raising=False)
    monkeypatch.setattr(server, "SOURCES", {"globus": object()})
    monkeypatch.setattr(server, "_SEARCH_IMPLS", {"globus": search})
    items = [
        {
            "query": butter,
            "quantity": 2,
            "unit": "package",
            "preferred_package_size": "180 г",
            "allow_substitutes": False,
        },
        {
            "query": oil,
            "quantity": 1,
            "unit": "l",
            "required_attributes": {"type": "extra virgin"},
            "allow_substitutes": False,
        },
    ]
    rate = {"source": "globus", "store_key": "5011", "fee_rub": 10}
    options = {"checkout": {"delivery": {"rates": [rate]}}}
    async with Client(server.mcp) as client:
        reply = await client.call_tool("compare_basket", {"items": items, "sources": ["globus"], "options": options})
    data = reply.structured_content
    checkout = data["checkout"]
    assert checkout["total_rub"] == total
    if total is None:
        assert not checkout["complete"] and "incomplete_items" in checkout["gaps"] and not checkout["selected"]
        assert data["items"][1]["best_offer"] is None and data["split_missing_items"] == [oil]
        assert data["split_basket_total_rub"] == 320 and data["best_single_store_total_rub"] is None
    else:
        assert checkout["complete"] and not checkout["gaps"]
        assert data["split_basket_total_rub"] == data["best_single_store_total_rub"] == total - 10
        assert data["items"][1]["best_offer"]["product_id"] == "pure"
        lines = checkout["selected"][0]["lines"]
        assert [line["product_id"] for line in lines] == ["split" if multipack else "plain", "pure"]


@pytest.mark.req("R-COMPARE-BASKET.lines", "R-NO-FABRICATION")
@pytest.mark.parametrize(
    ("fat", "size", "weight_g", "missing", "total"),
    [
        ("2,5%", "250 г", None, [], 299),
        ("2.50 %", "0,25 кг", 250, [], 299),
        ("2,6%", "250 г", None, ["молоко"], 200),
        ("не 2,5%", "250 г", None, ["молоко"], 200),
        ("менее 2,5%", "250 г", None, ["молоко"], 200),
        ("не менее 2,5 %", "250 г", None, ["молоко"], 200),
        ("более 2,5%", "250 г", None, ["молоко"], 200),
        ("до 2,5%", "250 г", None, ["молоко"], 200),
        ("≥2,5%", "250 г", None, ["молоко"], 200),
        ("2,5% и ниже", "250 г", None, ["молоко"], 200),
        ("1,5…2,5%", "250 г", None, ["молоко"], 200),
        ("2,5% ... 3,5", "250 г", None, ["молоко"], 200),
        ("2,5%", "150…250 г", None, ["чай"], 99),
        ("2,5%", "150...250 г", 250, ["чай"], 99),
        ("2,5%", "150 г...250 г", 250, ["чай"], 99),
        ("2,5%", "250 г…350 г", 250, ["чай"], 99),
        ("2,5%", "250 г…350", 250, ["чай"], 99),
        ("2,5%", "250 г и более", 250, ["чай"], 99),
        ("2,5%", "250 мл", None, ["чай"], 99),
    ],
)
def test_fat_and_pack_size_need_exact_label_evidence(tmp_path, monkeypatch, fat, size, weight_g, missing, total):
    _shops(
        monkeypatch,
        {
            "magnit": {"молоко": [(f"Молоко жирность {fat} 1 л", 99, {})]},
            "metro": {"чай": [(f"Чай {size}", 100, {"sale_terms": {"weight_g": weight_g}})]},
        },
    )
    items = [
        {"query": "молоко", "quantity": 1, "unit": "l", "required_attributes": {"fat": "2.5%"}},
        {"query": "чай", "quantity": 500, "unit": "g", "preferred_package_size": "250 г", "allow_substitutes": False},
    ]
    data = _run(tmp_path, items)
    assert data["split_missing_items"] == missing
    assert data["split_complete"] == (not missing)
    assert data["split_basket_total_rub"] == total


@pytest.mark.req("R-COMPARE-BASKET.lines", "R-NO-FABRICATION")
def test_negated_grade_is_not_evidence_and_an_addition_does_not_erase_the_primary_type(tmp_path, monkeypatch):
    _shops(
        monkeypatch,
        {
            "magnit": {"яйца": [("Яйца не С1 10 шт", 90, {}), ("Яйца С1 10 шт", 100, {})]},
            "metro": {"масло": [("Масло оливковое Extra Virgin с добавлением лимона 1 л", 600, {})]},
        },
    )
    items = [
        {"query": "яйца", "quantity": 10, "unit": "pcs", "required_attributes": {"category": "С1"}},
        {"query": "масло", "quantity": 1, "unit": "l", "required_attributes": {"type": "extra virgin"}},
    ]
    data = _run(tmp_path, items)
    assert data["items"][0]["best_offer"]["title"] == "Яйца С1 10 шт"
    assert data["split_complete"] and data["split_basket_total_rub"] == 700


# END_BLOCK_LABEL_EVIDENCE
