"""Pytest configuration for funpay-connector tests."""

from __future__ import annotations

import pathlib
from collections.abc import Iterator

import pytest
from funpay_connector import server
from mcp_core.pacing import host_cooldowns

FIXTURES = pathlib.Path(__file__).resolve().parent / "fixtures"


@pytest.fixture(autouse=True)
def _reset_funpay_runtime() -> Iterator[None]:
    server._cache.clear()
    server._pacer.reset()
    host_cooldowns().reset()
    yield
    server._cache.clear()
    server._pacer.reset()
    host_cooldowns().reset()
