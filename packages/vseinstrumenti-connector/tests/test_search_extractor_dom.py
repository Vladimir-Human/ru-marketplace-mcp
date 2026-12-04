"""DOM, raw-Node string-return, and pure-Python tests for the VseInstrumenti search extractor.

``fixtures/search_grid.html`` is trimmed verbatim markup captured 2026-12-04
from www.vseinstrumenti.ru (3 product tiles including discounted, pickup-only,
and out-of-stock with historical «Последняя цена», plus 1 verbatim recently-viewed
carousel decoy tile). ``fixtures/search_empty.html`` is trimmed verbatim empty
search markup including the recently-viewed carousel decoy.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest
from mcp_core.domtest import JsdomUnavailable, _resolve_jsdom, run_extractor
from vseinstrumenti_connector import extract, server

FIXTURES = Path(__file__).parent / "fixtures"
SEARCH_FIXTURE = FIXTURES / "search_grid.html"
EMPTY_FIXTURE = FIXTURES / "search_empty.html"
SEARCH_PAGE_URL = (
    "https://www.vseinstrumenti.ru/category/perforatory-33/"
    "#searchQuery=%D0%BF%D0%B5%D1%80%D1%84%D0%BE%D1%80%D0%B0%D1%82%D0%BE%D1%80+bosch"
)

# (product_id, sku_code, title_prefix, price_rub, old_price_rub, discount, rating, reviews, available)
EXPECTED = [
    ("1712", "1712", "Перфоратор Bosch GBH 2-26 DRE", 24280.0, 27589.0, 12, 4.7, 526, True),
    ("795282", "15606821", "Перфоратор Bosch GBH 2-28 F", 33350.0, 42624.0, 22, 4.8, 410, True),
    ("51470", "13536339", "Перфоратор Bosch GBH 3-28 DFR", None, None, None, 4.6, 27, False),
]


def _extract(js_source: str, fixture: Path = SEARCH_FIXTURE, page_url: str = SEARCH_PAGE_URL) -> dict:
    try:
        return run_extractor(js_source, fixture, page_url=page_url)
    except JsdomUnavailable as exc:
        pytest.skip(str(exc))


def _extract_inline(html: str, page_url: str = SEARCH_PAGE_URL) -> dict:
    source = (
        "() => { document.documentElement.innerHTML = "
        + json.dumps(html)
        + "; return ("
        + server._SEARCH_EXTRACT_JS
        + ")(); }"
    )
    return _extract(source, fixture=SEARCH_FIXTURE, page_url=page_url)


def _run_raw_node_typeof(js_source: str, fixture: Path, page_url: str) -> tuple[str, dict]:
    """Execute ``js_source`` directly in Node+jsdom and return ``(typeof out, parsed_json)``."""
    node = shutil.which("node")
    modules = _resolve_jsdom()
    if node is None or modules is None:
        pytest.skip("node or jsdom unavailable")
    env = dict(os.environ)
    existing = env.get("NODE_PATH")
    env["NODE_PATH"] = f"{modules}{os.pathsep}{existing}" if existing else modules
    runner = (
        "const { JSDOM } = require('jsdom');\n"
        "const fs = require('fs');\n"
        "const html = fs.readFileSync(process.argv[2], 'utf8');\n"
        "const src = fs.readFileSync(process.argv[3], 'utf8');\n"
        "const dom = new JSDOM(html, { url: process.argv[4] });\n"
        "global.window = dom.window; global.document = dom.window.document; global.location = dom.window.location;\n"
        "const fn = dom.window.eval('(' + src + ')');\n"
        "const out = fn();\n"
        "process.stdout.write(JSON.stringify({ typeof: typeof out, raw: out }));\n"
    )
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        ext = tmp_path / "ext.js"
        ext.write_text(js_source, encoding="utf-8")
        run_js = tmp_path / "run.js"
        run_js.write_text(runner, encoding="utf-8")
        proc = subprocess.run(
            [node, str(run_js), str(fixture), str(ext), page_url], capture_output=True, timeout=60, env=env
        )
        assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
        wrapper = json.loads(proc.stdout.decode("utf-8"))
        assert isinstance(wrapper["raw"], str), f"Expected JSON string from extractor, got {wrapper['typeof']}"
        return wrapper["typeof"], json.loads(wrapper["raw"])


@pytest.mark.req("R-VSEINSTRUMENTI-CONNECTOR", "R-VSEINSTRUMENTI-CONNECTOR.extractors-and-cache")
def test_search_extractor_returns_json_string_in_raw_node() -> None:
    """Zero-rejection check: render_json requires extractors to return JSON.stringify({...})."""
    kind, parsed = _run_raw_node_typeof(server._SEARCH_EXTRACT_JS, SEARCH_FIXTURE, SEARCH_PAGE_URL)
    assert kind == "string"
    assert isinstance(parsed["items"], list)
    assert len(parsed["items"]) == 3


@pytest.mark.req("R-VSEINSTRUMENTI-CONNECTOR", "R-VSEINSTRUMENTI-CONNECTOR.extractors-and-cache")
def test_search_extractor_uses_text_content_not_inner_text() -> None:
    assert "innerText" not in server._SEARCH_EXTRACT_JS
    assert "textContent" in server._SEARCH_EXTRACT_JS


@pytest.mark.req("R-VSEINSTRUMENTI-CONNECTOR", "R-VSEINSTRUMENTI-CONNECTOR.prices-and-oos")
def test_search_fixture_parses_exact_ground_truth_and_clears_oos_last_price() -> None:
    payload = _extract(server._SEARCH_EXTRACT_JS)
    assert payload["servicepipe_wall"] is False
    assert payload["empty_notice"] is False
    items = [server._search_item_from_tile(tile) for tile in payload["items"]]
    assert len(items) == len(EXPECTED)

    for got, (pid, sku, title_prefix, price, old, disc, rating, reviews, avail) in zip(items, EXPECTED, strict=True):
        assert got.product_id == pid
        assert got.sku_code == sku
        assert got.title and got.title.startswith(title_prefix)
        assert got.price_rub == price
        assert got.old_price_rub == old
        assert got.discount_percent == disc
        assert got.rating == rating
        assert got.review_count == reviews
        assert got.is_available is avail
        assert got.url and got.url.startswith("https://www.vseinstrumenti.ru/product/")
        assert got.url.endswith(f"-{pid}/")
        assert got.image_url and got.image_url.startswith("https://cdn.vseinstrumenti.ru/")

    # Historical «Последняя цена 57 895 ₽» on OOS tile 51470 must never survive into prices.
    oos_tile = payload["items"][2]
    assert oos_tile["price_text"] is None
    assert oos_tile["price_texts"] == {"attached": [], "other": []}
    assert items[2].price_rub is None
    assert items[2].old_price_rub is None
    assert items[2].discount_percent is None


@pytest.mark.req("R-VSEINSTRUMENTI-CONNECTOR", "R-VSEINSTRUMENTI-CONNECTOR.empty-and-carousels")
def test_empty_search_fixture_excludes_recently_viewed_carousel() -> None:
    payload = _extract(
        server._SEARCH_EXTRACT_JS,
        fixture=EMPTY_FIXTURE,
        page_url="https://www.vseinstrumenti.ru/search/?what=zzzzqzxv987654",
    )
    assert payload["items"] == []
    assert payload["empty_notice"] is True
    assert payload["servicepipe_wall"] is False


@pytest.mark.req("R-VSEINSTRUMENTI-CONNECTOR", "R-VSEINSTRUMENTI-CONNECTOR.walls-and-cooldowns")
@pytest.mark.parametrize(
    ("html", "page_url"),
    [
        (
            "<head><title>Доступ ограничен</title></head><body><h1>Разверните картинку правильно</h1></body>",
            "https://www.vseinstrumenti.ru/xpvnsulc/?back_location=%2F",
        ),
        (
            '<head><noscript><meta http-equiv="refresh" content="0; url=/exhkqyad"></noscript></head>'
            '<body><div id="id_spinner"></div><script src="https://servicepipe.tech/loaders/sp.js"></script></body>',
            "https://www.vseinstrumenti.ru/search/?what=bosch",
        ),
        (
            "<head><title>Checking</title></head><body><js-challenge-loader></js-challenge-loader></body>",
            "https://www.vseinstrumenti.ru/exhkqyad",
        ),
    ],
)
def test_search_extractor_detects_servicepipe_walls(html: str, page_url: str) -> None:
    payload = _extract_inline(html, page_url=page_url)
    assert payload["servicepipe_wall"] is True
    assert extract.is_servicepipe_wall(payload) is True


@pytest.mark.req("R-VSEINSTRUMENTI-CONNECTOR", "R-VSEINSTRUMENTI-CONNECTOR.walls-and-cooldowns")
def test_product_title_with_trigger_word_is_not_servicepipe_wall() -> None:
    html = (
        "<head><title>Замок доступ ограничен — поиск</title></head>"
        "<body>"
        '<div data-qa="products-tile" data-any-offer-id="1712">'
        '  <a data-qa="product-name" href="/product/zamok-dostup-1712/">Замок контрольный ServicePipe Pro</a>'
        '  <p data-qa="product-price-current">1 500 ₽</p>'
        '  <button data-qa="product-add-to-cart-button">В корзину</button>'
        "</div></body>"
    )
    payload = _extract_inline(html, page_url="https://www.vseinstrumenti.ru/search/?what=zamok")
    assert payload["servicepipe_wall"] is False
    assert len(payload["items"]) == 1
    assert server._search_item_from_tile(payload["items"][0]).price_rub == 1500.0


@pytest.mark.req("R-VSEINSTRUMENTI-CONNECTOR", "R-VSEINSTRUMENTI-CONNECTOR.prices-and-oos")
def test_tile_prices_clears_oos_and_refuses_zero() -> None:
    assert extract.tile_prices({"is_available": False, "price_text": "57 895 ₽", "old_price_text": "65 000 ₽"}) == (
        None,
        None,
        None,
    )
    assert extract.tile_prices(
        {"is_available": True, "price_text": "0 ₽", "price_texts": {"attached": ["0 ₽"], "other": []}}
    ) == (
        None,
        None,
        None,
    )
    assert extract.tile_prices(
        {"is_available": True, "price_text": "24 280 ₽", "old_price_text": "27 589 ₽", "old_price_marked": True}
    ) == (24280.0, 27589.0, 12)


@pytest.mark.req("R-VSEINSTRUMENTI-CONNECTOR", "R-VSEINSTRUMENTI-CONNECTOR.hosts-and-ids")
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("1712", "1712"),
        ("964589", "964589"),
        ("https://www.vseinstrumenti.ru/product/perforator-bosch-1712/", "1712"),
        ("https://vseinstrumenti.ru/product/shurupovert-makita-964589/?utm_source=x", "964589"),
        ("https://www.vseinstrumenti.ru:443/product/x-1712/", "1712"),
        ("http://www.vseinstrumenti.ru:80/product/x-1712/", "1712"),
        ("www.vseinstrumenti.ru/product/x-1712/", "1712"),
        ("/product/perforator-bosch-1712/", "1712"),
        # Rejected inputs: leading zero, too short, off-host/API/CDN, ports, userinfo, dots, control chars, traversal
        ("0", None),
        ("01712", None),
        ("12", None),
        ("https://cdn.vseinstrumenti.ru/product/x-1712/", None),
        ("https://bff.vseinstrumenti.ru/product/x-1712/", None),
        ("https://evil.example/product/x-1712/", None),
        ("https://www.vseinstrumenti.ru.evil.example/product/x-1712/", None),
        ("https://user@www.vseinstrumenti.ru/product/x-1712/", None),
        ("https://www.vseinstrumenti.ru:8443/product/x-1712/", None),
        ("https://www.vseinstrumenti.ru:80/product/x-1712/", None),
        ("http://www.vseinstrumenti.ru:443/product/x-1712/", None),
        ("https://www.vseinstrumenti.ru:/product/x-1712/", None),
        ("https://www.vseinstrumenti.ru./product/x-1712/", None),
        ("https://.vseinstrumenti.ru/product/x-1712/", None),
        ("https://www..vseinstrumenti.ru/product/x-1712/", None),
        ("https://www.vseinstrumenti.ru/product/..%2f1712/", None),
        ("https://www.vseinstrumenti.ru/product/%2e%2e-1712/", None),
        ("1712\n", None),
        ("1712\r\n", None),
        ("\t1712", None),
        ("https://www.vseinstrumenti.ru/product/x-1712/\n", None),
        ("https://www.vseinstrumenti.ru/product/x-1712/\r", None),
        (" 1712 ", "1712"),
        ("1712\x00", None),
        ("https://www.vseinstrumenti.ru/product/x-1712/\x07", None),
        ("https://www.vseinstrumenti.ru/product/x-1712/?a=\u200b1", None),
        ("https://www.vseinstrumenti.ru/product/x-1712/?a=\ufeff1", None),
        ("//www.vseinstrumenti.ru/product/x-1712/", None),
        ("ftp://www.vseinstrumenti.ru/product/x-1712/", None),
    ],
)
def test_extract_product_id_strict_host_port_and_shape(raw: str, expected: str | None) -> None:
    assert extract.extract_product_id(raw) == expected
    assert extract._safe_id_str(10**5000) is None


@pytest.mark.req("R-VSEINSTRUMENTI-CONNECTOR", "R-VSEINSTRUMENTI-CONNECTOR.prices-and-oos")
def test_unrated_and_zero_review_items_return_none_rating() -> None:
    assert extract.parse_rating_text("0") is None
    assert extract.parse_rating_text("0.0") is None
    tile = {
        "product_id": "1712",
        "title": "Перфоратор Bosch",
        "price_text": "10 000 ₽",
        "is_available": True,
        "rating_text": "0",
        "review_count_text": "0",
        "url": "/product/bosch-1712/",
    }
    item = extract.search_item_from_tile(tile)
    assert item.rating is None
    assert item.review_count == 0

    tile_nonzero_zero_reviews = {**tile, "rating_text": "5.0", "review_count_text": "0"}
    item2 = extract.search_item_from_tile(tile_nonzero_zero_reviews)
    assert item2.rating is None
    assert item2.review_count == 0
