"""Verify M.Video shape references stay pinned to the real captured fixtures."""

from __future__ import annotations

import json
from pathlib import Path

from mcp_core import resilience as R
from mvideo_connector.shape_reference import (
    CARD_REQUIRED_KEYS,
    CARD_SHAPE_REFERENCE,
    DETAILS_REQUIRED_KEYS,
    DETAILS_SHAPE_REFERENCE,
    PRICES_REQUIRED_KEYS,
    PRICES_SHAPE_REFERENCE,
    SEARCH_REQUIRED_KEYS,
    SEARCH_SHAPE_REFERENCE,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def _load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def test_shape_references_match_captured_fixtures() -> None:
    for fname, ref, req in (
        ("search_ids.json", SEARCH_SHAPE_REFERENCE, SEARCH_REQUIRED_KEYS),
        ("details_list.json", DETAILS_SHAPE_REFERENCE, DETAILS_REQUIRED_KEYS),
        ("prices.json", PRICES_SHAPE_REFERENCE, PRICES_REQUIRED_KEYS),
        ("card.json", CARD_SHAPE_REFERENCE, CARD_REQUIRED_KEYS),
    ):
        payload = _load(fname)
        sig = tuple(R.shape_signature(payload))
        assert sig == ref, f"{fname} shape drifted from reference: {R.diff_keys(ref, sig)}"
        for key in req:
            assert any(entry.startswith(f"{key}:") for entry in sig), f"{fname} missing required key {key}"
