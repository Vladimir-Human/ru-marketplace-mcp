"""Offline tests for compare_prices and compare_basket structured exporters (R-COMPARE-EXPORT)."""

from __future__ import annotations

import ast
import csv
import io
from pathlib import Path
from typing import Any

import pytest
from compare_connector.export import (
    escape_markdown_cell,
    format_basket_csv,
    format_basket_markdown,
    format_basket_table,
    format_compare_csv,
    format_compare_markdown,
    format_compare_table,
    sanitize_csv_cell,
)
from compare_connector.models_output import CompareResponse, MarketOffer, SourceOutcome
from pydantic import BaseModel, Field


def _sample_compare_model() -> CompareResponse:
    offers = [
        MarketOffer(
            source="wildberries",
            product_id="101",
            title="Кофе Lavazza 1000г",
            price_rub=1990.0,
            rating=4.8,
            rating_count=412,
            in_stock=True,
            url="https://www.wildberries.ru/catalog/101/detail.aspx",
        ),
        MarketOffer(
            source="aliexpress",
            product_id="202",
            title="Coffee Beans CN Import",
            price_rub=25000.0,
            customs_duty_rub=1250.0,
            landed_price_rub=26250.0,
            customs_regime="rf_pre_2027",
            in_stock=True,
            url="https://aliexpress.ru/item/202.html",
        ),
        MarketOffer(
            source="ozon",
            product_id="303",
            title="Кофе OOS без цены",
            price_rub=None,
            in_stock=False,
            url="https://www.ozon.ru/product/303/",
        ),
    ]
    return CompareResponse(
        query="кофе lavazza 1кг",
        sources_queried=["wildberries", "aliexpress", "ozon"],
        sources_ok=["wildberries", "aliexpress", "ozon"],
        complete=True,
        total_offers=3,
        cheapest=offers[0],
        cheapest_comparable=offers[0],
        price_spread_rub=23010.0,
        offers=offers,
        source_outcomes=[
            SourceOutcome(source="wildberries", status="ok", offers_returned=1),
            SourceOutcome(source="aliexpress", status="ok", offers_returned=1),
            SourceOutcome(source="ozon", status="ok", offers_returned=1),
        ],
    )


def _sample_compare_dict_with_unit_prices() -> dict[str, Any]:
    return {
        "query": "молоко 3.2%",
        "sources_queried": ["vkusvill", "magnit", "taobao"],
        "sources_ok": ["vkusvill", "magnit", "taobao"],
        "complete": True,
        "total_offers": 3,
        "price_spread_rub": 15.0,
        "offers": [
            {
                "source": "vkusvill",
                "title": "Молоко 3.2% 900 мл",
                "price_rub": 99.0,
                "unit_price_rub": 110.0,
                "unit_price_unit": "l",
                "in_stock": True,
                "url": "https://vkusvill.ru/goods/1.html",
            },
            {
                "source": "magnit",
                "title": "Сыр Российский 200 г",
                "price_rub": 180.0,
                "unit_price_rub": 900.0,
                "unit_price_unit": "kg",
                "price_with_subscription_rub": 159.0,
                "in_stock": True,
                "url": "https://magnit.ru/product/2",
            },
            {
                "source": "taobao",
                "title": "CN Dairy Pack",
                "price_rub": None,
                "currency": "cny",
                "price_native": 28.5,
                "in_stock": None,
                "url": "https://item.taobao.com/item.htm?id=9",
            },
        ],
        "warnings": [],
    }


def _sample_basket_dict() -> dict[str, Any]:
    return {
        "sources_queried": ["vkusvill", "magnit"],
        "sort_by": "unit_price",
        "complete": True,
        "best_single_store": "magnit",
        "best_single_store_total_rub": 340.0,
        "split_basket_total_rub": 310.0,
        "split_complete": True,
        "split_missing_items": [],
        "split_savings_rub": 30.0,
        "items": [
            {
                "query": "молоко 1л",
                "best_offer": {
                    "source": "vkusvill",
                    "title": "Молоко 3.2% 1 л",
                    "price_rub": 110.0,
                    "unit_price_rub": 110.0,
                    "unit_price_unit": "l",
                    "url": "https://vkusvill.ru/goods/10.html",
                },
                "store_prices_rub": {"vkusvill": 110.0, "magnit": 140.0},
                "complete": True,
                "sources_failed": [],
                "warnings": [],
            },
            {
                "query": "масло 180г",
                "best_offer": {
                    "source": "magnit",
                    "title": "Масло сливочное 180 г",
                    "price_rub": 200.0,
                    "unit_price_rub": 1111.11,
                    "unit_price_unit": "kg",
                    "url": "https://magnit.ru/product/20",
                },
                "store_prices_rub": {"magnit": 200.0, "vkusvill": 240.0},
                "complete": True,
                "sources_failed": [],
                "warnings": [],
            },
            {
                "query": "редкий товар",
                "best_offer": None,
                "store_prices_rub": {},
                "complete": False,
                "sources_failed": ["vkusvill"],
                "warnings": ["no_priced_offers"],
            },
        ],
        "single_store_totals": [
            {
                "source": "magnit",
                "complete_coverage": True,
                "matched_items": ["молоко 1л", "масло 180г"],
                "missing_items": [],
                "total_rub": 340.0,
                "item_prices_rub": {"молоко 1л": 140.0, "масло 180г": 200.0},
            },
            {
                "source": "vkusvill",
                "complete_coverage": False,
                "matched_items": ["молоко 1л"],
                "missing_items": ["редкий товар"],
                "total_rub": None,
                "item_prices_rub": {"молоко 1л": 110.0},
            },
        ],
        "warnings": [],
    }


@pytest.mark.req("R-COMPARE-EXPORT.compare-formats")
def test_compare_exporters_accept_pydantic_and_dict_and_never_render_none_as_zero() -> None:
    model = _sample_compare_model()
    md = format_compare_markdown(model)
    assert "кофе lavazza 1кг" in md
    assert "1 990 ₽" in md
    assert "26 250 ₽" in md
    assert "1 250 ₽" in md
    # Missing price on ozon row must be em-dash, NEVER 0.
    ozon_line = next(line for line in md.splitlines() if "| ozon |" in line)
    assert "| — |" in ozon_line
    assert "| 0 ₽ |" not in ozon_line

    tbl = format_compare_table(model)
    assert "wildberries" in tbl
    assert "26 250 ₽" in tbl
    assert "—" in tbl

    csv_text = format_compare_csv(model)
    rows = list(csv.DictReader(io.StringIO(csv_text)))
    assert len(rows) == 3
    assert rows[0]["source"] == "wildberries"
    assert rows[0]["price_rub"] == "1990"
    assert rows[1]["landed_price_rub"] == "26250"
    assert rows[1]["customs_duty_rub"] == "1250"
    assert rows[2]["source"] == "ozon"
    assert rows[2]["price_rub"] == "—"
    assert rows[2]["price_rub"] != "0"

    # Dict input with unit prices (₽/л, ₽/кг) and foreign CNY price.
    dict_data = _sample_compare_dict_with_unit_prices()
    md_dict = format_compare_markdown(dict_data)
    assert "110 ₽/л" in md_dict
    assert "900 ₽/кг" in md_dict
    assert "28.50 CNY" in md_dict
    taobao_line = next(line for line in md_dict.splitlines() if "| taobao |" in line)
    assert "| — |" in taobao_line

    csv_dict = list(csv.DictReader(io.StringIO(format_compare_csv(dict_data))))
    assert csv_dict[0]["unit_price"] == "110 ₽/л"
    assert csv_dict[1]["unit_price"] == "900 ₽/кг"
    assert csv_dict[2]["price_rub"] == "—"


@pytest.mark.req("R-COMPARE-EXPORT.basket-formats", "R-COMPARE-BASKET.interruption")
@pytest.mark.parametrize("render", [format_basket_table, format_basket_markdown])
def test_shelf_totals_distinguish_item_coverage_from_source_coverage(render):
    data = {
        "best_single_store": "magnit",
        "best_single_store_total_rub": 150,
        "split_complete": True,
        "split_basket_total_rub": 150,
        "complete": False,
        "warnings": [
            "partial: 3 of 3 item(s) had failed/blocked sources",
            "source_paused: lenta (captcha); resume after confirmation; other results retained",
            "store_unconfirmed: source-level prices do not establish a shared physical branch",
        ],
    }
    text = render(data)
    assert text.index("Incomplete comparison") < text.index("150 ₽")
    assert "responding sources only" in text and "magnit" in text
    assert text.count("lenta (captcha)") == 1 and "store_unconfirmed:" in text
    assert "partial: 150 ₽" not in text  # No items are missing.

    other_failure = render({**data, "warnings": []})
    assert "Incomplete comparison" in other_failure and "captcha" not in other_failure
    full = render({**data, "complete": True, "warnings": []})
    assert "Incomplete comparison" not in full and "150 ₽" in full


@pytest.mark.req("R-COMPARE-EXPORT.basket-formats")
@pytest.mark.parametrize("render", [format_basket_table, format_basket_markdown])
def test_partial_shelf_exports_without_a_top_level_coverage_flag(render):
    data = {"best_single_store": "magnit", "best_single_store_total_rub": 150}
    item = {"query": "milk", "complete": False}
    assert "Incomplete comparison" in render({**data, "items": [item]})
    assert "Incomplete comparison" in render({**data, "warnings": ["partial: one store failed"]})
    assert "Incomplete comparison" in render({**data, "warnings": ["source_paused: lenta (login)"]})
    assert "Incomplete comparison" not in render({**data, "items": [{"query": "milk"}]})
    assert "Incomplete comparison" not in render({**data, "split_complete": False})


@pytest.mark.req("R-COMPARE-EXPORT.basket-formats")
def test_basket_exporters_format_items_totals_unit_prices_and_none_safely() -> None:
    basket = _sample_basket_dict()

    md = format_basket_markdown(basket)
    assert "magnit" in md
    assert "340 ₽" in md
    assert "310 ₽" in md
    assert "30 ₽" in md
    assert "110 ₽/л" in md
    assert "1 111.11 ₽/кг" in md
    missing_line = next(line for line in md.splitlines() if "редкий товар" in line)
    assert "—" in missing_line
    assert "0 ₽" not in missing_line

    tbl = format_basket_table(basket)
    assert "magnit" in tbl
    assert "340 ₽" in tbl
    assert "110 ₽/л" in tbl
    assert "—" in tbl

    rows = list(csv.DictReader(io.StringIO(format_basket_csv(basket))))
    assert len(rows) == 3
    assert rows[0]["item"] == "молоко 1л"
    assert rows[0]["best_price_rub"] == "110"
    assert rows[0]["unit_price"] == "110 ₽/л"
    assert rows[2]["item"] == "редкий товар"
    assert rows[2]["best_price_rub"] == "—"
    assert rows[2]["best_price_rub"] != "0"

    # Also verify real Pydantic BaseModel input matching BasketResponse shape.
    class _OfferRef(BaseModel):
        source: str = ""
        title: str = ""
        price_rub: float | None = None
        unit_price_rub: float | None = None
        unit_price_unit: str | None = None
        url: str = ""

    class _ItemSummary(BaseModel):
        query: str = ""
        best_offer: _OfferRef | None = None
        store_prices_rub: dict[str, float] = Field(default_factory=dict)
        complete: bool = True

    class _StoreTotal(BaseModel):
        source: str = ""
        complete_coverage: bool = True
        missing_items: list[str] = Field(default_factory=list)
        total_rub: float | None = None

    class _BasketModel(BaseModel):
        sort_by: str = "unit_price"
        best_single_store: str | None = "vkusvill"
        best_single_store_total_rub: float | None = 110.0
        split_basket_total_rub: float | None = 110.0
        split_savings_rub: float | None = None
        items: list[_ItemSummary] = Field(default_factory=list)
        single_store_totals: list[_StoreTotal] = Field(default_factory=list)

    model = _BasketModel(
        items=[
            _ItemSummary(
                query="молоко",
                best_offer=_OfferRef(
                    source="vkusvill",
                    title="Молоко 1л",
                    price_rub=110.0,
                    unit_price_rub=110.0,
                    unit_price_unit="l",
                    url="https://vkusvill.ru/goods/1.html",
                ),
                store_prices_rub={"vkusvill": 110.0},
            )
        ],
        single_store_totals=[_StoreTotal(source="vkusvill", total_rub=110.0)],
    )
    assert "110 ₽/л" in format_basket_markdown(model)
    assert "vkusvill" in format_basket_table(model)
    mrows = list(csv.DictReader(io.StringIO(format_basket_csv(model))))
    assert len(mrows) == 1 and mrows[0]["best_price_rub"] == "110"


@pytest.mark.req("R-COMPARE-EXPORT.compare-formats")
def test_non_finite_bool_zero_prices_render_em_dash_while_zero_duty_is_preserved() -> None:
    payload = {
        "query": "edge values",
        "price_spread_rub": float("nan"),
        "offers": [
            {
                "source": "aliexpress",
                "title": "Below 200 EUR threshold",
                "price_rub": 15000.0,
                "customs_duty_rub": 0.0,
                "landed_price_rub": 15000.0,
            },
            {
                "source": "ozon",
                "title": "Bad numeric values",
                "price_rub": float("inf"),
                "unit_price_rub": True,
                "customs_duty_rub": -5.0,
                "landed_price_rub": 0,
            },
        ],
    }
    md = format_compare_markdown(payload)
    assert "15 000 ₽ (0 ₽ duty)" in md
    assert "nan" not in md.lower()
    assert "inf" not in md.lower()
    rows = list(csv.DictReader(io.StringIO(format_compare_csv(payload))))
    assert rows[0]["customs_duty_rub"] == "0"
    assert rows[1]["price_rub"] == "—"
    assert rows[1]["unit_price"] == "—"
    assert rows[1]["customs_duty_rub"] == "—"
    assert rows[1]["landed_price_rub"] == "—"

    # Empty compare & basket responses produce valid headers without crashing.
    assert list(csv.DictReader(io.StringIO(format_compare_csv({"query": "empty", "offers": []})))) == []
    assert list(csv.DictReader(io.StringIO(format_basket_csv({"items": []})))) == []
    assert "empty" in format_compare_table({"query": "empty", "offers": []})
    assert "Basket" in format_basket_table({"items": []})


@pytest.mark.req("R-COMPARE-EXPORT.compare-formats")
def test_overflow_int_prices_never_crash_and_zero_spread_or_savings_stay_distinguishable() -> None:
    huge = 10**400
    compare_payload = {
        "query": "overflow and zero spread",
        "price_spread_rub": 0.0,
        "offers": [
            {
                "source": "ozon",
                "title": "Huge int",
                "price_rub": huge,
                "unit_price_rub": huge,
                "customs_duty_rub": huge,
                "landed_price_rub": huge,
            },
            {"source": "wb", "title": "Zero price stays em-dash", "price_rub": 0.0},
        ],
    }
    md = format_compare_markdown(compare_payload)
    assert "Spread: 0 ₽" in md
    tbl = format_compare_table(compare_payload)
    assert "spread 0 ₽" in tbl
    rows = list(csv.DictReader(io.StringIO(format_compare_csv(compare_payload))))
    assert rows[0]["price_rub"] == "—"
    assert rows[0]["unit_price"] == "—"
    assert rows[0]["customs_duty_rub"] == "—"
    assert rows[1]["price_rub"] == "—"

    basket_payload = {
        "sort_by": "price",
        "best_single_store": "ozon",
        "best_single_store_total_rub": 500.0,
        "split_basket_total_rub": 500.0,
        "split_savings_rub": 0.0,
        "items": [],
        "single_store_totals": [],
    }
    assert "Savings: 0 ₽" in format_basket_markdown(basket_payload)
    assert "savings=0 ₽" in format_basket_table(basket_payload)
    # Missing/negative savings still render em-dash.
    basket_none = {**basket_payload, "split_savings_rub": None, "best_single_store_total_rub": 0.0}
    bmd = format_basket_markdown(basket_none)
    assert "Savings: —" in bmd
    assert "ozon (—)" in bmd


@pytest.mark.req("R-COMPARE-EXPORT.security-escaping")
@pytest.mark.parametrize(
    "payload",
    (
        '=HYPERLINK("http://evil.example","Click")',
        "+cmd|' /C calc'!A0",
        "-2+3+cmd|' /C calc'!A0",
        "@SUM(1+1)*cmd|' /C calc'!A0",
        "\t=1+1",
        "\r=1+1",
        "   =1+1",
        " \t +1+2",
        "  -50% sale",
        "  @handle",
        "\x01=1+1",
        "\u202e=1+1",
        "\x1b[31m+CMD()",
        "\x00=HYPERLINK()",
        "\ufeff=CMD|' /C calc'!A0",
        "\u200b=1+1",
        "\u2060+2+2",
        "\u00ad-3+3",
        "\ufe0f@SUM(1)",
        "\u200d=1+1",
        "\U000e0100=1+1",
    ),
)
def test_csv_formula_injection_neutralized_for_all_dangerous_prefixes(payload: str) -> None:
    sanitized = sanitize_csv_cell(payload)
    assert sanitized.startswith("'"), f"Payload {payload!r} was not prefixed: {sanitized!r}"
    assert "\r" not in sanitized
    assert "\n" not in sanitized

    compare_payload = {
        "query": payload,
        "offers": [{"source": "ozon", "title": payload, "price_rub": 100.0, "url": "https://ozon.ru/1"}],
    }
    rows = list(csv.DictReader(io.StringIO(format_compare_csv(compare_payload))))
    assert rows[0]["title"].startswith("'")

    basket_payload = {
        "items": [
            {
                "query": payload,
                "best_offer": {"source": "wb", "title": payload, "price_rub": 100.0},
                "store_prices_rub": {"wb": 100.0},
                "complete": True,
            }
        ],
        "single_store_totals": [],
    }
    brows = list(csv.DictReader(io.StringIO(format_basket_csv(basket_payload))))
    assert brows[0]["item"].startswith("'")
    assert brows[0]["best_title"].startswith("'")


@pytest.mark.req("R-COMPARE-EXPORT.security-escaping")
def test_markdown_escaping_neutralizes_pipes_newlines_html_bidi_and_unsafe_urls() -> None:
    hostile_title = "Bad | Pipe\nRow2\r\n<script>alert(1)</script> `[x](y)` \x00\u202eRTL"
    escaped = escape_markdown_cell(hostile_title)
    assert "\n" not in escaped
    assert "\r" not in escaped
    assert "\x00" not in escaped
    assert "\u202e" not in escaped
    assert "\\|" in escaped
    assert "<script>" not in escaped

    payload = {
        "query": "test | query\nbreak",
        "offers": [
            {
                "source": "ozon",
                "title": hostile_title,
                "price_rub": 500.0,
                "url": "javascript:alert(1)",
            },
            {
                "source": "wb",
                "title": "Normal item",
                "price_rub": 0,  # Zero must become em-dash, never 0!
                "url": "https://www.wildberries.ru/catalog/1/detail.aspx?a=(1)|2",
            },
        ],
    }
    md = format_compare_markdown(payload)
    assert "javascript:" not in md
    assert "<script>" not in md
    table_rows = [line for line in md.splitlines() if line.startswith("| ")]
    # Header + separator + 2 data rows = exactly 4 pipe-table lines (no injected row!).
    assert len(table_rows) == 4
    assert "%281%29%7C2" in md
    wb_line = next(line for line in table_rows if "| wb |" in line)
    assert "| — |" in wb_line
    assert "| 0 ₽ |" not in wb_line


@pytest.mark.req("R-COMPARE-EXPORT.security-escaping")
def test_export_module_is_100_percent_pure() -> None:
    src = Path(__file__).resolve().parents[1] / "src" / "compare_connector" / "export.py"
    tree = ast.parse(src.read_text(encoding="utf-8"))
    banned = {"asyncio", "httpx", "fastmcp", "subprocess", "socket"}
    for node in ast.walk(tree):
        assert not isinstance(node, ast.Await), "export.py must contain no await"
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] not in banned
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert node.module.split(".")[0] not in banned
            assert not node.module.startswith("mcp_core.transport")
            assert not node.module.startswith("mcp_core.http")
