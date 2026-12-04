"""DOM, raw-Node string-return, and pure-Python tests for the VseInstrumenti card extractor.

``fixtures/card.html`` is trimmed verbatim markup captured 2026-12-04 for
product 1712 (Bosch GBH 2-26 DRE) including every live price decoy (savings
«Выгода 3 309 ₽», SberSpasibo «Начислим 242 бонуса», B2B «-10% для бизнеса»,
installment «4 платежа по 6 070 ₽», courier «от 490 ₽», and recommendation rail).
``fixtures/card_not_found.html`` is trimmed verbatim soft-404 markup with
recommendation rail decoy (`7 999 ₽`).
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
CARD_FIXTURE = FIXTURES / "card.html"
NOT_FOUND_FIXTURE = FIXTURES / "card_not_found.html"
CARD_URL = "https://www.vseinstrumenti.ru/product/perforator-sds-plus-bosch-gbh-2-26-dre-0611253708-1712/"

DECOY_NUMBERS = {3309.0, 242.0, 6070.0, 490.0, 10.0, 7999.0}


def _extract(js_source: str, fixture: Path = CARD_FIXTURE, page_url: str = CARD_URL) -> dict:
    try:
        return run_extractor(js_source, fixture, page_url=page_url)
    except JsdomUnavailable as exc:
        pytest.skip(str(exc))


def _run_raw_node_typeof(js_source: str, fixture: Path, page_url: str) -> tuple[str, dict]:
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
def test_card_extractor_returns_json_string_in_raw_node() -> None:
    kind, parsed = _run_raw_node_typeof(server._CARD_EXTRACT_JS, CARD_FIXTURE, CARD_URL)
    assert kind == "string"
    assert parsed["product_id"] == "1712"


@pytest.mark.req("R-VSEINSTRUMENTI-CONNECTOR", "R-VSEINSTRUMENTI-CONNECTOR.extractors-and-cache")
def test_card_extractor_uses_text_content_not_inner_text() -> None:
    assert "innerText" not in server._CARD_EXTRACT_JS
    assert "textContent" in server._CARD_EXTRACT_JS


@pytest.mark.req("R-VSEINSTRUMENTI-CONNECTOR", "R-VSEINSTRUMENTI-CONNECTOR.prices-and-oos")
def test_card_fixture_parses_exact_ground_truth_and_excludes_all_decoys() -> None:
    payload = _extract(server._CARD_EXTRACT_JS)
    assert payload["servicepipe_wall"] is False
    assert payload["not_found"] is False

    # Verify none of the live decoy numbers entered price_texts.
    all_candidates = payload["price_texts"]["attached"] + payload["price_texts"]["other"]
    for bad in ("3 309", "3309", "242", "6 070", "6070", "490", "7 999"):
        assert all(bad not in c for c in all_candidates), f"Decoy {bad!r} leaked into {all_candidates}"

    card, warnings = extract.card_from_payload(
        payload,
        requested_id="1712",
        fallback_url="https://www.vseinstrumenti.ru/product/x-1712/",
        tier="cdp",
    )
    assert warnings == []
    assert card.product_id == "1712"
    assert card.sku_code == "1712"
    assert card.title and card.title.startswith("Перфоратор Bosch GBH 2-26 DRE")
    assert card.brand == "Bosch"
    assert card.model == "Bosch GBH 2-26 DRE 0.611.253.708"
    assert card.price_rub == 24280.0
    assert card.old_price_rub == 27589.0
    assert card.discount_percent == 12
    assert card.price_rub not in DECOY_NUMBERS
    assert card.old_price_rub not in DECOY_NUMBERS
    assert card.rating == 4.7
    assert card.review_count == 526
    assert card.is_available is True
    assert len(card.specs) == 12
    assert card.description and len(card.description) > 100
    assert card.url == "https://www.vseinstrumenti.ru/product/perforator-bosch-gbh-2-26-dre-0-611-253-708-1712/"
    assert card.image_url and card.image_url.startswith("https://cdn.vseinstrumenti.ru/")


@pytest.mark.req("R-VSEINSTRUMENTI-CONNECTOR", "R-VSEINSTRUMENTI-CONNECTOR.empty-and-carousels")
def test_card_not_found_fixture_flags_404_and_ignores_rec_rail_price() -> None:
    payload = _extract(
        server._CARD_EXTRACT_JS,
        fixture=NOT_FOUND_FIXTURE,
        page_url="https://www.vseinstrumenti.ru/product/x-15894524/",
    )
    assert payload["servicepipe_wall"] is False
    assert payload["not_found"] is True
    assert payload["product_id"] is None
    assert payload["price_text"] is None
    assert payload["price_texts"] == {"attached": [], "other": []}
    assert extract.is_card_not_found(payload) is True


@pytest.mark.req("R-VSEINSTRUMENTI-CONNECTOR", "R-VSEINSTRUMENTI-CONNECTOR.hosts-and-ids")
def test_card_from_payload_rejects_mismatched_product_id() -> None:
    payload = _extract(server._CARD_EXTRACT_JS)
    with pytest.raises(ValueError, match="product_id mismatch"):
        extract.card_from_payload(
            payload,
            requested_id="999999",
            fallback_url="https://www.vseinstrumenti.ru/product/x-999999/",
            tier="cdp",
        )


@pytest.mark.req("R-VSEINSTRUMENTI-CONNECTOR", "R-VSEINSTRUMENTI-CONNECTOR.prices-and-oos")
def test_card_from_payload_clears_oos_prices_and_emits_info_note() -> None:
    payload = _extract(server._CARD_EXTRACT_JS)
    payload["is_available"] = False
    card, warnings = extract.card_from_payload(
        payload,
        requested_id="1712",
        fallback_url="https://www.vseinstrumenti.ru/product/x-1712/",
        tier="cdp",
    )
    assert card.is_available is False
    assert card.price_rub is None
    assert card.old_price_rub is None
    assert card.discount_percent is None
    assert any(w.startswith("info:out_of_stock") for w in warnings)
