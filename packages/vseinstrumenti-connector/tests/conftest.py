"""Shared fixtures for VseInstrumenti.ru connector offline tests."""

from __future__ import annotations

import pytest
from mcp_core.pacing import host_cooldowns
from vseinstrumenti_connector import server


@pytest.fixture(autouse=True)
def _reset_vseinstrumenti_state(monkeypatch: pytest.MonkeyPatch) -> None:
    server._cache._data.clear()
    server._pacer.record_success()
    host_cooldowns().clear(server._COOLDOWN_HOST)
    monkeypatch.setattr(server, "_min_gap", 0.0)
