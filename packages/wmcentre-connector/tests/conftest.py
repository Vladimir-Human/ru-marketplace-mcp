"""Marks this directory as its own pytest rootdir package and resets shared host cooldowns."""

from __future__ import annotations

import pytest
from mcp_core.pacing import host_cooldowns


@pytest.fixture(autouse=True)
def _reset_shared_host_cooldowns() -> None:
    host_cooldowns().reset()
    yield
    host_cooldowns().reset()
