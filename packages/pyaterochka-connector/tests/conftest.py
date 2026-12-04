"""Marks this directory as its own pytest rootdir package and resets shared runtime state.

Several connectors have a ``test_server.py``; without a conftest per directory
pytest cannot tell the identically-named modules apart during collection.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from mcp_core.pacing import host_cooldowns


@pytest.fixture(autouse=True)
def _reset_shared_cooldowns() -> Iterator[None]:
    host_cooldowns().reset()
    yield
    host_cooldowns().reset()
