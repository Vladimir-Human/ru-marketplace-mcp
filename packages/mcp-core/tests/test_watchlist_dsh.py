"""The native checkout may opt into the history database without guessing a path in JavaScript."""

# START_MODULE_CONTRACT
# PURPOSE: Bound the watchlist default to explicit DSH consent and preserve existing path priority.
# SCOPE: Only resolve paths and list an absent database in a disposable data directory.
# DEPENDS: M-PRICE-WATCHLIST; M-PRICE-HISTORY; pytest; stdlib pathlib.
# LINKS: R-PRICE-WATCHLIST.opt-in; R-PRICE-HISTORY.opt-in-storage; R-DSH-SETTINGS.mount.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# test_native_history_consent: A native child signal, optional grocery tools and history are all required.
# test_native_default_is_local: Legacy paths beat the default, which must be absolute and local.
# END_MODULE_MAP

from pathlib import Path

import pytest
from mcp_core.price_history import resolve_history_db_path
from mcp_core.watchlist import list_watches, resolve_watchlist_db_path

SIGNAL = "MARKETPLACE_DSH_WATCHLIST_HISTORY"


def _isolate(monkeypatch: pytest.MonkeyPatch, home: Path) -> None:
    for key in ("HOME", "USERPROFILE", "LOCALAPPDATA", "XDG_DATA_HOME"):
        monkeypatch.setenv(key, str(home))
    for key in ("MCP_PRICE_HISTORY_DB", "MARKETPLACE_PRICE_HISTORY_DB", SIGNAL):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("MCP_PRICE_HISTORY", "1")
    monkeypatch.setenv("MARKETPLACE_GROCERY_TOOLS", "1")


@pytest.mark.req("R-PRICE-WATCHLIST.opt-in", "R-PRICE-HISTORY.opt-in-storage", "R-DSH-SETTINGS.mount")
def test_native_history_consent(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _isolate(monkeypatch, tmp_path)
    expected = resolve_history_db_path()
    assert expected is not None and expected.is_relative_to(tmp_path)
    assert resolve_watchlist_db_path() is None  # Existing non-DSH launch flags cannot grant a watchlist.
    monkeypatch.setenv(SIGNAL, "1")
    assert resolve_watchlist_db_path() == expected
    assert list_watches().enabled
    for key, value in [(SIGNAL, "true"), ("MARKETPLACE_GROCERY_TOOLS", "0"), ("MCP_PRICE_HISTORY", "0")]:
        with monkeypatch.context() as guard:
            guard.setenv(key, value)
            assert resolve_watchlist_db_path() is None
    assert not list(tmp_path.iterdir())


@pytest.mark.req("R-PRICE-WATCHLIST.opt-in", "R-DSH-SETTINGS.mount")
def test_native_default_is_local(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _isolate(monkeypatch, tmp_path)
    monkeypatch.setenv(SIGNAL, "1")
    assert resolve_watchlist_db_path() == resolve_history_db_path() is not None
    for path in (Path("relative"), tmp_path / ".." / "untrusted"):
        with monkeypatch.context() as guard:
            _isolate(guard, path)
            guard.setenv(SIGNAL, "1")
            assert resolve_watchlist_db_path() is None
    monkeypatch.setenv("MCP_PRICE_HISTORY_DB", str(tmp_path / "history.db"))
    assert resolve_watchlist_db_path() == tmp_path / "history.db"
    monkeypatch.setenv("MARKETPLACE_PRICE_HISTORY_DB", str(tmp_path / "watch.db"))
    assert resolve_watchlist_db_path() == tmp_path / "watch.db"
    assert resolve_watchlist_db_path(tmp_path / "explicit.db") == tmp_path / "explicit.db"
    assert not list(tmp_path.iterdir())
