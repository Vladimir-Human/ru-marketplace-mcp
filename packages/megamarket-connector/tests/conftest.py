"""Marks this directory as its own pytest rootdir package.

Several connectors have a ``test_server.py``; without a conftest per directory
pytest cannot tell the identically-named modules apart during collection.
"""

import pytest
from mcp_core.pacing import host_cooldowns


@pytest.fixture(autouse=True)
def _reset_shared_host_cooldowns() -> None:
    host_cooldowns().reset()
