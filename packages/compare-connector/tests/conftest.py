"""Marks this directory as its own pytest rootdir package.

Several connectors have a ``test_server.py``; without a conftest per directory
pytest cannot tell the identically-named modules apart during collection.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from mcp_core.pacing import host_cooldowns

# The benchmark folder holds the recording stub next to its test, and pytest's
# importlib mode does not put a test directory on sys.path.
BENCHMARK = Path(__file__).resolve().parent / "benchmark"
if str(BENCHMARK) not in sys.path:
    sys.path.insert(0, str(BENCHMARK))


@pytest.fixture(autouse=True)
def _reset_shared_host_cooldowns() -> None:
    """Keep process-wide host cooldowns isolated between offline tests."""
    host_cooldowns().reset()


@pytest.fixture
def ali_quote_without_fx(monkeypatch: pytest.MonkeyPatch) -> None:
    """A no-rate quote, not a landed estimate. Only for pre-VAT listing examples."""
    from datetime import date

    from compare_connector import server

    monkeypatch.delenv("COMPARE_EUR_RUB_RATE", raising=False)
    monkeypatch.delenv("COMPARE_AUTO_CBR_FX", raising=False)
    monkeypatch.setattr(server, "_today_utc", lambda: date(2026, 12, 31))
