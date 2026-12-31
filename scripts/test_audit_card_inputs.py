"""Check fixed matrix routes against the connectors' own listing and card parsers.

START_MODULE_CONTRACT
PURPOSE: Prove first-row product and store identity at the card argument boundary.
SCOPE: Real scrubbed listing fixtures and native validators; MatrixEdges replaces live I/O.
LINKS: M-LIVE-MATRIX, R-LIVE-MATRIX.probes.
END_MODULE_CONTRACT
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest
from metro_connector import parser as metro
from yandex_eda_connector import parser as eda

sys.path.insert(0, str(Path(__file__).parent))
from test_live_matrix import REPO_ROOT, MatrixEdges
from test_live_matrix import matrix_edges as matrix_edges


def _fixture(package: str, name: str) -> dict[str, Any]:
    path = REPO_ROOT / "packages" / package / "tests" / "fixtures" / name
    return json.loads(path.read_text(encoding="utf-8"))


def _card_input(edge: MatrixEdges, source: str, items: list[Any], argument: str) -> str:
    edge.results[source, "listing"] = {"items": [item.model_dump(mode="json") for item in items]}
    # Capture the call without inventing a successful card or substituting a different product.
    edge.results[source, "card"] = {"error": "not_found"}
    assert edge.run("--only", source) == 0
    listing, card = edge.calls
    assert listing == (source, "listing", {"query": "молоко"})
    assert card[:2] == (source, "card")
    assert set(card[2]) == {argument}
    saved = json.loads((edge.root / ".live-ids.json").read_text(encoding="utf-8"))
    assert saved[source] == [item.product_id for item in items[:3]]
    return card[2][argument]


@pytest.mark.req("R-LIVE-MATRIX", "R-LIVE-MATRIX.probes")
def test_yandex_eda_card_keeps_the_first_products_store(matrix_edges: MatrixEdges) -> None:
    items, _, _, _ = eda.parse_fts_search_response(_fixture("yandex-eda-connector", "search_milk.json"))
    first = items[0]
    value = _card_input(matrix_edges, "yandex_eda", items, "product_id_or_url")
    assert eda.parse_card_reference(value) == (first.place_slug, first.product_id)
    assert value == first.card_handle


@pytest.mark.req("R-LIVE-MATRIX", "R-LIVE-MATRIX.probes")
def test_metro_card_uses_the_first_article_not_the_catalog_id(matrix_edges: MatrixEdges) -> None:
    # Captured for "молоко 3.2%": use the original row order, not the separate card fixture for row two.
    items = metro.parse_search_payload(_fixture("metro-connector", "search_milk_live.json"))["items"]
    first = items[0]
    assert first.article and first.article != first.product_id
    value = _card_input(matrix_edges, "metro", items, "item_id_or_url")
    assert metro.extract_item(value) == ("article", first.article)
