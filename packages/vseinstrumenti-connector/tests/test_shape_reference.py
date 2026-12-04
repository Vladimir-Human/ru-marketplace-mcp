"""Reference shape signatures for VseInstrumenti.ru extractors pinned to real captures."""

from __future__ import annotations

from pathlib import Path

import pytest
from mcp_core.domtest import JsdomUnavailable, run_extractor
from mcp_core.resilience import shape_signature
from vseinstrumenti_connector import server, shape_reference

FIXTURES = Path(__file__).parent / "fixtures"


def _extract(js_source: str, fixture: Path, page_url: str) -> dict:
    try:
        return run_extractor(js_source, fixture, page_url=page_url)
    except JsdomUnavailable as exc:
        pytest.skip(str(exc))


@pytest.mark.req("R-VSEINSTRUMENTI-CONNECTOR", "R-VSEINSTRUMENTI-CONNECTOR.extractors-and-cache")
def test_search_payload_shape_matches_the_capture() -> None:
    payload = _extract(
        server._SEARCH_EXTRACT_JS,
        FIXTURES / "search_grid.html",
        page_url="https://www.vseinstrumenti.ru/category/perforatory-33/#searchQuery=%D0%BF%D0%B5%D1%80%D1%84%D0%BE%D1%80%D0%B0%D1%82%D0%BE%D1%80+bosch",
    )
    assert shape_signature(payload) == list(shape_reference.SEARCH_SHAPE_REFERENCE)


@pytest.mark.req("R-VSEINSTRUMENTI-CONNECTOR", "R-VSEINSTRUMENTI-CONNECTOR.extractors-and-cache")
def test_card_payload_shape_matches_the_capture() -> None:
    payload = _extract(
        server._CARD_EXTRACT_JS,
        FIXTURES / "card.html",
        page_url="https://www.vseinstrumenti.ru/product/perforator-sds-plus-bosch-gbh-2-26-dre-0611253708-1712/",
    )
    assert shape_signature(payload) == list(shape_reference.CARD_SHAPE_REFERENCE)
