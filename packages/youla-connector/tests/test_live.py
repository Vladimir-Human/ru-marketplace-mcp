"""Polite live verification tests for Youla.ru (excluded from default offline CI)."""

from __future__ import annotations

import pytest
from youla_connector import server

pytestmark = pytest.mark.live


async def test_live_youla_search_and_card() -> None:
    search = await server.youla_search(query="ноутбук", limit=5)
    assert search.status == "success"
    assert search.items
    first = search.items[0]
    assert len(first.item_id) == 24

    card = await server.youla_card(item_id_or_url=first.item_id)
    assert card.status == "success"
    assert card.title
    assert card.availability in {"active", "sold", "inactive", "unknown"}


async def test_live_youla_selfcheck() -> None:
    res = await server.youla_selfcheck()
    assert res.status == "success"
    assert res.checks["search"].state == "healthy"
    assert res.checks["card"].state == "healthy"
