"""Verify Eldorado shape references stay pinned to the real captured fixtures."""

from __future__ import annotations

from pathlib import Path

from eldorado_connector import parser
from eldorado_connector.shape_reference import (
    CARD_REQUIRED_KEYS,
    CARD_SHAPE_REFERENCE,
    SEARCH_REQUIRED_KEYS,
    SEARCH_SHAPE_REFERENCE,
)
from mcp_core import resilience as R

FIXTURES = Path(__file__).resolve().parent / "fixtures"
HOSTS = ("www.eldorado.ru", "eldorado.ru")
SITE = "https://www.eldorado.ru"


def test_shape_references_match_captured_fixtures() -> None:
    search_parsed = parser.parse_search_payload(
        (FIXTURES / "search_data.json").read_text(encoding="utf-8"), site_base=SITE, hosts=HOSTS
    )
    search_sig = tuple(R.shape_signature(search_parsed["chunk"]))
    assert search_sig == SEARCH_SHAPE_REFERENCE, (
        f"search_data.json shape drifted: {R.diff_keys(SEARCH_SHAPE_REFERENCE, search_sig)}"
    )
    for key in SEARCH_REQUIRED_KEYS:
        assert any(entry.startswith(f"{key}:") for entry in search_sig), f"missing required search key {key}"

    card_parsed = parser.parse_card_payload(
        (FIXTURES / "card_data.json").read_text(encoding="utf-8"),
        requested_id="400451018",
        site_base=SITE,
        hosts=HOSTS,
    )
    card_sig = tuple(R.shape_signature(card_parsed["route_shape"]))
    assert card_sig == CARD_SHAPE_REFERENCE, (
        f"card_data.json shape drifted: {R.diff_keys(CARD_SHAPE_REFERENCE, card_sig)}"
    )
    for key in CARD_REQUIRED_KEYS:
        assert any(entry.startswith(f"{key}:") for entry in card_sig), f"missing required card key {key}"
