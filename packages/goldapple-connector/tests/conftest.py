"""Shared fixtures for Gold Apple (goldapple.ru) connector offline tests."""

from __future__ import annotations

import pytest
from goldapple_connector import server
from mcp_core.pacing import host_cooldowns


@pytest.fixture(autouse=True)
def _reset_goldapple_state(monkeypatch: pytest.MonkeyPatch) -> None:
    server._cache._data.clear()
    server._pacer.record_success()
    host_cooldowns().clear(server._COOLDOWN_HOST)
    monkeypatch.setattr(server, "_min_gap", 0.0)
