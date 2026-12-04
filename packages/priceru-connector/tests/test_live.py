"""Polite live verification tests for Price.ru (excluded from default offline CI)."""

from __future__ import annotations

import pytest
from priceru_connector import server

pytestmark = pytest.mark.live


async def test_live_priceru_search_and_card() -> None:
    search = await server.priceru_search(query="кофемашина delonghi", limit=5)
    assert search.status == "success"
    assert search.items
    first_model = next((it for it in search.items if it.item_type == "model"), None)
    assert first_model is not None
    assert first_model.price_rub is None
    assert first_model.min_price_rub is not None and first_model.min_price_rub > 0

    card = await server.priceru_card(item_id_or_url=first_model.item_id, offers_limit=5)
    assert card.status == "success"
    assert card.title
    assert card.offers


async def test_live_priceru_selfcheck() -> None:
    res = await server.priceru_selfcheck()
    assert res.status == "success"
    assert res.checks["search"].state == "healthy"
    assert res.checks["card"].state == "healthy"
