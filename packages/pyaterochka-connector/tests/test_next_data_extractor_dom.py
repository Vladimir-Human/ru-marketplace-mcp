"""jsdom tests for Pyaterochka's ``NEXT_DATA_EXTRACT_JS`` browser extractor."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from mcp_core.domtest import JsdomUnavailable, run_extractor
from pyaterochka_connector import parser

FIXTURES = Path(__file__).parent / "fixtures"


def _run_js(html: str, *, page_url: str, tmp_path: Path) -> dict:
    html_file = tmp_path / "page.html"
    html_file.write_text(html, encoding="utf-8")
    try:
        return run_extractor(parser.NEXT_DATA_EXTRACT_JS, html_file, page_url=page_url)
    except JsdomUnavailable as exc:
        pytest.skip(str(exc))


@pytest.mark.req("R-PYATEROCHKA-CONNECTOR.prices")
def test_next_data_extractor_reads_search_store_in_jsdom(tmp_path: Path) -> None:
    search_json = json.loads((FIXTURES / "search_milk.json").read_text(encoding="utf-8"))
    next_data = {
        "page": "/search",
        "props": {"pageProps": {"props": {"isNotFound": False, "searchStore": json.dumps({"result": search_json})}}},
    }
    html = (
        "<!doctype html><html><head><title>Молоко 3.2%</title></head><body>"
        f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(next_data, ensure_ascii=False)}</script>'
        "</body></html>"
    )
    payload = _run_js(
        html, page_url="https://5ka.ru/search/?text=%D0%BC%D0%BE%D0%BB%D0%BE%D0%BA%D0%BE", tmp_path=tmp_path
    )
    assert payload["servicepipe_wall"] is False
    assert payload["is_not_found"] is False
    assert payload["parse_error"] is False
    items = parser.parse_search_products(payload["search_result"])
    assert len(items) == 4
    assert items[0].product_id == "4333821"
    assert items[0].price_rub == 159.99


@pytest.mark.req("R-PYATEROCHKA-CONNECTOR.prices")
def test_next_data_extractor_reads_product_store_and_404_in_jsdom(tmp_path: Path) -> None:
    card_json = json.loads((FIXTURES / "card_milk.json").read_text(encoding="utf-8"))
    next_data = {
        "page": "/product/[pluWithSlug]",
        "props": {"pageProps": {"props": {"isNotFound": False, "productStore": json.dumps({"product": card_json})}}},
    }
    html = (
        "<!doctype html><html><head><title>Молоко</title></head><body>"
        f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(next_data, ensure_ascii=False)}</script>'
        "</body></html>"
    )
    payload = _run_js(html, page_url="https://5ka.ru/product/moloko--4333821/", tmp_path=tmp_path)
    assert payload["servicepipe_wall"] is False
    assert payload["is_not_found"] is False
    card, warnings = parser.parse_card_product(
        payload["product"], requested_id="4333821", canonical_url=payload["page_url"], tier="cdp"
    )
    assert warnings == []
    assert card.price_rub == 159.99

    html_404 = (
        "<!doctype html><html><head><title>Пятёрочка</title></head><body>"
        '<script id="__NEXT_DATA__" type="application/json">{"page":"/404","props":{"pageProps":{"props":{}}}}</script>'
        "</body></html>"
    )
    p404 = _run_js(html_404, page_url="https://5ka.ru/404/", tmp_path=tmp_path)
    assert parser.is_card_not_found(p404) is True


@pytest.mark.parametrize(
    ("html", "page_url"),
    [
        (
            "<html><head></head><body><h1>Разверните картинку правильно</h1><div id='captcha-holder'></div></body></html>",
            "https://5ka.ru/xpvnsulc/?back_location=https%3A%2F%2F5ka.ru%2F",
        ),
        (
            '<html><head><script src="https://servicepipe.tech/loaders/abc.js"></script></head>'
            '<body><div id="id_spinner"></div></body></html>',
            "https://5ka.ru/search/?text=test",
        ),
        (
            "<html><head></head><body></body></html>",
            "https://5ka.ru/search/?text=test&oirutpspca=1796_abc",
        ),
    ],
)
@pytest.mark.req("R-PYATEROCHKA-CONNECTOR.walls")
def test_next_data_extractor_detects_servicepipe_walls_in_jsdom(html: str, page_url: str, tmp_path: Path) -> None:
    payload = _run_js(html, page_url=page_url, tmp_path=tmp_path)
    assert parser.is_servicepipe_wall(payload) is True


def test_next_data_extractor_uses_text_content_not_inner_text() -> None:
    assert "innerText" not in parser.NEXT_DATA_EXTRACT_JS
    assert "textContent" in parser.NEXT_DATA_EXTRACT_JS
