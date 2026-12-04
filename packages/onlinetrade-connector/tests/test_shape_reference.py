"""Reference shape signatures for the OnlineTrade extractors, pinned to the captures."""

from __future__ import annotations

from pathlib import Path

import pytest
from mcp_core.domtest import JsdomUnavailable, run_extractor
from mcp_core.resilience import shape_signature
from onlinetrade_connector import server, shape_reference

FIXTURES = Path(__file__).parent / "fixtures"


def _extract(js_source: str, fixture: Path, page_url: str) -> dict:
    try:
        return run_extractor(js_source, fixture, page_url=page_url)
    except JsdomUnavailable as exc:
        pytest.skip(str(exc))


@pytest.mark.req("R-ONLINETRADE-CONNECTOR")
def test_search_payload_shape_matches_the_capture() -> None:
    payload = _extract(
        server._SEARCH_EXTRACT_JS,
        FIXTURES / "search_grid.html",
        page_url="https://www.onlinetrade.ru/sitesearch.html?query=Intel+Core+i5-14600K",
    )
    assert shape_signature(payload) == list(shape_reference.SEARCH_SHAPE_REFERENCE)


@pytest.mark.req("R-ONLINETRADE-CONNECTOR")
def test_card_payload_shape_matches_the_capture() -> None:
    payload = _extract(
        server._CARD_EXTRACT_JS,
        FIXTURES / "card.html",
        page_url=(
            "https://www.onlinetrade.ru/catalogue/protsessory-c342/intel/"
            "protsessor_intel_core_i5_14600kf_lga1700_oem_cm8071504821014-3954067.html"
        ),
    )
    assert shape_signature(payload) == list(shape_reference.CARD_SHAPE_REFERENCE)
