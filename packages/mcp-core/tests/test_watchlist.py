"""Offline requirement and adversarial tests for mcp_core.watchlist."""
# START_MODULE_CONTRACT
# PURPOSE: Verify opt-in SQLite price watchlist CRUD, price_observations coexistence, strict validation, corrupt-DB redaction and alert evaluation.
# SCOPE: Offline temporary-DB unit, security, corruption, overflow and edge-case tests; zero network or marketplace writes.
# DEPENDS: mcp_core.watchlist; pytest; stdlib math, os, re, sqlite3, pathlib.
# LINKS: M-PRICE-WATCHLIST; R-PRICE-WATCHLIST; R-NO-FABRICATION; R-OFFLINE.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# test_opt_in_zero_disk_writes_by_default: Prove zero files created when db_path and env var are unset, and read-only miss creates nothing.
# test_crud_wal_coexistence_and_microsecond_iso: Prove add/list/remove, WAL mode, coexistence with price_observations, and UTC timestamps.
# test_strict_input_validation_rejects_bad_prices_urls_sources: Prove negative/zero/NaN/inf/bool/overflow prices and bad URLs/sources fail loudly.
# test_corrupt_db_redacts_os_paths_and_never_crashes: Prove garbage/corrupt SQLite files return redacted warnings with zero OS paths or PII.
# test_evaluate_watch_alerts_and_edge_cases: Prove below_target, new_all_time_low, source filtering and NaN/None safety.
# END_MODULE_MAP

from __future__ import annotations

import math
import re
import sqlite3

import pytest
from mcp_core.watchlist import (
    ENV_WATCHLIST_DB,
    WatchAlert,
    WatchItem,
    add_watch,
    evaluate_watch,
    list_watches,
    remove_watch,
    resolve_watchlist_db_path,
)

_MICROSECOND_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z$")


# START_BLOCK_OPT_IN_TESTS
@pytest.mark.req("R-PRICE-WATCHLIST.opt-in")
def test_opt_in_zero_disk_writes_by_default(monkeypatch, tmp_path):
    """Unset db_path and MARKETPLACE_PRICE_HISTORY_DB perform zero disk writes; nonexistent DB reads create nothing."""
    monkeypatch.delenv(ENV_WATCHLIST_DB, raising=False)
    monkeypatch.delenv("MCP_PRICE_HISTORY_DB", raising=False)
    assert resolve_watchlist_db_path(None) is None

    listed = list_watches(None)
    assert listed.enabled is False
    assert listed.ok is True
    assert listed.watches == ()
    assert listed.warning is not None

    added = add_watch(None, query="RTX 5070", target_price_rub=65_000.0)
    assert added.ok is False
    assert added.watch is None
    assert added.warning is not None

    removed = remove_watch(None, 1)
    assert removed.ok is False
    assert removed.removed is False

    # Reading or removing against an explicit path that does not exist yet must NOT create a file!
    missing_db = tmp_path / "nested" / "does_not_exist.sqlite"
    assert list_watches(missing_db).watches == ()
    assert remove_watch(missing_db, 1).removed is False
    assert not missing_db.exists()
    assert not missing_db.parent.exists()


@pytest.mark.req("R-PRICE-WATCHLIST.opt-in")
def test_env_var_opt_in_enables_db(monkeypatch, tmp_path):
    """Setting MARKETPLACE_PRICE_HISTORY_DB or MCP_PRICE_HISTORY_DB enables persistence when db_path=None."""
    db_file = tmp_path / "history.sqlite"
    monkeypatch.delenv("MCP_PRICE_HISTORY_DB", raising=False)
    monkeypatch.setenv(ENV_WATCHLIST_DB, str(db_file))
    assert resolve_watchlist_db_path(None) == db_file

    res = add_watch(None, query="Samsung 990 PRO 2TB", target_price_rub=15_500.0, sources=["wb", "ozon"])
    assert res.ok is True
    assert res.watch is not None
    assert res.watch.sources == ("wildberries", "ozon")
    assert db_file.exists()

    listed = list_watches(None)
    assert listed.ok is True
    assert len(listed.watches) == 1
    assert listed.watches[0].watch_id == res.watch.watch_id

    # MCP_PRICE_HISTORY_DB alias (aligned with price_history.py) also enables persistence!
    alt_db = tmp_path / "mcp_history.sqlite"
    monkeypatch.delenv(ENV_WATCHLIST_DB, raising=False)
    monkeypatch.setenv("MCP_PRICE_HISTORY_DB", str(alt_db))
    assert resolve_watchlist_db_path(None) == alt_db
    alt_res = add_watch(None, query="Молоко 3.2%", target_price_rub=95.0, sort_by="unit_price")
    assert alt_res.ok is True and alt_res.watch is not None
    assert alt_res.watch.sort_by == "unit_price"
    assert alt_db.exists()


# END_BLOCK_OPT_IN_TESTS


# START_BLOCK_CRUD_AND_COEXISTENCE_TESTS
@pytest.mark.req("R-PRICE-WATCHLIST.crud-and-coexist")
def test_crud_wal_coexistence_and_microsecond_iso(tmp_path):
    """price_watchlist coexists cleanly with price_observations in WAL mode using microsecond UTC timestamps."""
    db_file = tmp_path / "shared_prices.sqlite"
    # Pre-populate a sibling price_observations table as another module would.
    conn = sqlite3.connect(db_file)
    try:
        conn.execute(
            "CREATE TABLE price_observations (id INTEGER PRIMARY KEY, query TEXT, source TEXT, price_rub REAL)"
        )
        conn.execute(
            "INSERT INTO price_observations (query, source, price_rub) VALUES (?, ?, ?)",
            ("iPhone 16 128GB", "dns", 79_990.0),
        )
        conn.commit()
    finally:
        conn.close()

    # Add two watches (including SQL-injection-shaped query & note to verify parameterization).
    w1 = add_watch(
        db_file,
        query="iPhone 16 128GB",
        target_price_rub=72_000.5,
        sources=["wildberries", "yandex", "dns"],
        sort_by="price",
        url="https://www.dns-shop.ru/product/123456/",
        note="Wait for drop",
    )
    w2 = add_watch(
        db_file,
        query="'; DROP TABLE price_observations; --",
        target_price_rub=500.0,
        note="'); DELETE FROM price_watchlist; --",
    )
    assert w1.ok is True and w1.watch is not None
    assert w2.ok is True and w2.watch is not None
    assert _MICROSECOND_UTC_RE.match(w1.watch.created_at_utc)
    assert _MICROSECOND_UTC_RE.match(w1.watch.updated_at_utc)
    assert w1.watch.sources == ("wildberries", "yandex_market", "dns")

    listed = list_watches(db_file)
    assert listed.ok is True
    assert len(listed.watches) == 2

    # Remove first watch, confirm second remains and removing missing ID returns removed=False.
    rem = remove_watch(db_file, w1.watch.watch_id)
    assert rem.ok is True and rem.removed is True
    rem_again = remove_watch(db_file, w1.watch.watch_id)
    assert rem_again.ok is True and rem_again.removed is False

    # Verify WAL journal mode and intact price_observations row!
    verify_conn = sqlite3.connect(db_file)
    try:
        mode = verify_conn.execute("PRAGMA journal_mode;").fetchone()[0]
        obs_rows = verify_conn.execute("SELECT query, source, price_rub FROM price_observations").fetchall()
        watch_rows = verify_conn.execute("SELECT query FROM price_watchlist").fetchall()
    finally:
        verify_conn.close()

    assert str(mode).lower() == "wal"
    assert obs_rows == [("iPhone 16 128GB", "dns", 79_990.0)]
    assert watch_rows == [("'; DROP TABLE price_observations; --",)]


# END_BLOCK_CRUD_AND_COEXISTENCE_TESTS


# START_BLOCK_VALIDATION_TESTS
@pytest.mark.req("R-PRICE-WATCHLIST.validation")
@pytest.mark.parametrize(
    "bad_price",
    [0, 0.0, -1, -0.01, -99999.9, math.nan, math.inf, -math.inf, True, False, "1000", None, 10**400, 1e-9, 1e15],
)
def test_strict_validation_rejects_bad_target_prices(tmp_path, bad_price):
    """Negative, zero, NaN, inf, bool, overflow and non-numeric target prices raise ValueError before touching disk."""
    db_file = tmp_path / "never_created.sqlite"
    with pytest.raises(ValueError):
        add_watch(db_file, query="RTX 5070", target_price_rub=bad_price)
    assert not db_file.exists()


@pytest.mark.req("R-PRICE-WATCHLIST.validation")
@pytest.mark.parametrize(
    "bad_url",
    [
        "file:///etc/passwd",
        "javascript:alert(1)",
        "data:text/html,hi",
        "ftp://ozon.ru/item",
        "http://user:secret@ozon.ru/item",
        "https://127.0.0.1/admin",
        "https://169.254.169.254/latest/meta-data/",
        "https://localhost/item",
        "https://ozon.ru/item?token=abc123",
        "not-a-url",
        "https://ozon.ru/bad\nheader",
        "https://nodot/item",
        "https://0177.0.0.1/x",
        "https://0x7f.0.0.1/x",
        "https://foo.local/x",
        "https://foo.internal/x",
        "https://router.lan/x",
        "https://ozon.ru./product/123",
        "https://ozon.ru:22/product/123",
        "https://ozon.ru:8443/product/123",
        "http://ozon.ru:8080/product/123",
        "https://ozon.ru/p\u200b1",
        "https://ozon.ru/p\ufeff1",
        "https://ozon.ru/p\ufe0f1",
    ],
)
def test_strict_validation_rejects_invalid_urls(tmp_path, bad_url):
    """Non-HTTP(S), credentialed, loopback/octal/internal, non-default port, trailing-dot and invisible URLs fail."""
    db_file = tmp_path / "never_created.sqlite"
    with pytest.raises(ValueError):
        add_watch(db_file, query="RTX 5070", target_price_rub=60_000.0, url=bad_url)
    assert not db_file.exists()

    # evaluate_watch also sanitizes all bypass URLs to empty string.
    watch = WatchItem(
        watch_id=1,
        query="RTX 5070",
        target_price_rub=60_000.0,
        sources=None,
        sort_by="price",
        url=None,
        note="",
        created_at_utc="2026-12-04T00:00:00.000000Z",
        updated_at_utc="2026-12-04T00:00:00.000000Z",
    )
    alert = evaluate_watch(
        watch,
        current_best_rub=55_000.0,
        current_source="ozon",
        current_title="RTX 5070",
        current_url=bad_url,
    )
    assert alert.current_url == ""


@pytest.mark.req("R-PRICE-WATCHLIST.validation", "R-PRICE-WATCHLIST.opt-in")
@pytest.mark.parametrize("query", ["Ко\x01фе", "Ко\x7fфе", "Ко\x9fфе", "\tкофе", "кофе\x85", "Ко\nфе"])
def test_query_controls_fail_before_creating_a_watchlist(tmp_path, query):
    db = tmp_path / "missing" / "watch.sqlite3"
    with pytest.raises(ValueError, match="control characters"):
        add_watch(db, query=query, target_price_rub=100)
    assert not db.parent.exists()


@pytest.mark.req("R-PRICE-WATCHLIST.validation", "R-PRICE-WATCHLIST.crud-and-coexist")
def test_query_controls_do_not_rewrite_existing_watches_or_ban_spaces(tmp_path):
    db = tmp_path / "history.sqlite3"
    for query in ("Кофе молотый", "Кофе\u00a0молотый"):
        result = add_watch(db, query=query, target_price_rub=100)
        assert result.ok and result.watch and result.watch.query == query
    conn = sqlite3.connect(db)
    try:
        with conn:
            conn.execute("UPDATE price_watchlist SET query = ? WHERE id = ?", ("Ко\x01фе", result.watch.watch_id))
    finally:
        conn.close()
    before = list_watches(db).watches
    assert len(before) == 2 and any(w.query == "Ко\x01фе" for w in before)
    with pytest.raises(ValueError, match="control characters"):
        add_watch(db, query="ча\x08й", target_price_rub=100)
    assert list_watches(db).watches == before


@pytest.mark.req("R-PRICE-WATCHLIST.validation")
def test_strict_validation_rejects_bad_sources_query_sort_and_watch_id(tmp_path):
    """Unknown sources, bare string sources, invalid sort_by, blank queries and bad watch_id raise ValueError."""
    db_file = tmp_path / "never_created.sqlite"
    for bad_sources in ("ozon", ["unknown_shop"], [""], ["ozon", "evil_site"], [123]):
        with pytest.raises(ValueError):
            add_watch(db_file, query="RTX 5070", target_price_rub=60_000.0, sources=bad_sources)  # type: ignore[arg-type]

    for bad_query in ("", "a", "   ", "a" * 201, "bad\x00query", "bad\nquery"):
        with pytest.raises(ValueError):
            add_watch(db_file, query=bad_query, target_price_rub=60_000.0)

    with pytest.raises(ValueError):
        add_watch(db_file, query="RTX 5070", target_price_rub=60_000.0, sort_by="drop_table")

    for bad_id in (0, -1, True, False, "1", None, 1.5):
        with pytest.raises(ValueError):
            remove_watch(db_file, bad_id)  # type: ignore[arg-type]

    assert not db_file.exists()


@pytest.mark.req("R-PRICE-WATCHLIST.validation")
def test_oversized_watch_id_fails_before_resolving_storage(monkeypatch):
    def unexpected_resolution(*args, **kwargs):
        pytest.fail("invalid watch_id reached storage resolution")

    monkeypatch.setattr("mcp_core.watchlist.resolve_watchlist_db_path", unexpected_resolution)
    with pytest.raises(ValueError, match="watch_id must be at most 9223372036854775807"):
        remove_watch(None, 2**63)


# END_BLOCK_VALIDATION_TESTS


# START_BLOCK_CORRUPT_DB_TESTS
@pytest.mark.req("R-PRICE-WATCHLIST.corrupt-safe")
def test_corrupt_db_redacts_os_paths_and_never_crashes(tmp_path):
    """Corrupt SQLite files return structured warnings stripping OS paths and secret material."""
    secret_dir = tmp_path / "private_profile_alice"
    secret_dir.mkdir()
    corrupt_db = secret_dir / "corrupt_watchlist.sqlite"
    corrupt_db.write_bytes(b"NOT A SQLITE DATABASE HEADER \x00\xff\xfe" * 20)

    for result in (
        list_watches(corrupt_db),
        add_watch(corrupt_db, query="RTX 5070", target_price_rub=60_000.0),
        remove_watch(corrupt_db, 1),
    ):
        assert result.ok is False
        assert result.warning is not None
        assert result.warning.startswith("watchlist_db_error:")
        assert str(tmp_path) not in result.warning
        assert "private_profile_alice" not in result.warning
        assert "corrupt_watchlist.sqlite" not in result.warning

    # Directory passed as DB path also fails gracefully without leaking OS path.
    dir_res = list_watches(secret_dir)
    assert dir_res.ok is False
    assert dir_res.warning is not None
    assert "private_profile_alice" not in dir_res.warning

    # Malformed individual row inside a valid DB is skipped safely while good rows survive.
    partial_db = tmp_path / "partial_corrupt.sqlite"
    ok_res = add_watch(partial_db, query="RTX 5070", target_price_rub=62_000.0)
    assert ok_res.ok is True
    conn = sqlite3.connect(partial_db)
    try:
        conn.execute(
            """
            INSERT INTO price_watchlist
                (query, target_price_rub, sources_json, sort_by, url, note, created_at_utc, updated_at_utc)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "broken row",
                100.0,
                "{not-json",
                "price",
                None,
                "",
                "2026-12-04T00:00:00.000000Z",
                "2026-12-04T00:00:00.000000Z",
            ),
        )
        conn.commit()
    finally:
        conn.close()
    listed = list_watches(partial_db)
    assert listed.ok is True
    assert len(listed.watches) == 1
    assert listed.warning is not None and "watchlist_corrupt_rows:" in listed.warning

    # Reject :memory: and NUL bytes in db_path explicitly.
    with pytest.raises(ValueError):
        resolve_watchlist_db_path(":memory:")
    with pytest.raises(ValueError):
        resolve_watchlist_db_path("bad\x00path.sqlite")


# END_BLOCK_CORRUPT_DB_TESTS


# START_BLOCK_EVALUATE_TESTS
@pytest.mark.req("R-PRICE-WATCHLIST.evaluate")
def test_evaluate_watch_alerts_and_edge_cases():
    """evaluate_watch computes triggered, reasons, delta_to_target_rub and drop_from_history_pct accurately."""
    watch = WatchItem(
        watch_id=7,
        query="RTX 5070",
        target_price_rub=65_000.0,
        sources=("regard", "dns", "wildberries"),
        sort_by="price",
        url=None,
        note="",
        created_at_utc="2026-12-01T10:00:00.000000Z",
        updated_at_utc="2026-12-01T10:00:00.000000Z",
    )

    # Both below_target AND new_all_time_low.
    alert = evaluate_watch(
        watch,
        current_best_rub=60_000.0,
        current_source="regard",
        current_title="Gigabyte RTX 5070 12GB",
        current_url="https://www.regard.ru/product/12345",
        historical_min_rub=75_000.0,
    )
    assert isinstance(alert, WatchAlert)
    assert alert.triggered is True
    assert alert.reasons == ("below_target", "new_all_time_low")
    assert alert.delta_to_target_rub == -5_000.0
    assert alert.drop_from_history_pct == 20.0
    assert _MICROSECOND_UTC_RE.match(alert.evaluated_at_utc)

    # Exact target hit via source alias ("wb" -> "wildberries") + Mapping watch input.
    exact_hit = evaluate_watch(
        {"watch_id": 7, "query": "RTX 5070", "target_price_rub": 65_000.0, "sources": ["wildberries"]},
        current_best_rub=65_000.0,
        current_source="wb",
        current_title="RTX 5070",
        current_url="https://www.wildberries.ru/catalog/1/detail.aspx",
        historical_min_rub=math.nan,
    )
    assert exact_hit.triggered is True
    assert exact_hit.reasons == ("below_target",)
    assert exact_hit.delta_to_target_rub == 0.0
    assert exact_hit.historical_min_rub is None
    assert exact_hit.drop_from_history_pct is None

    # Above target, but new_all_time_low -> still triggers with new_all_time_low only.
    atl_only = evaluate_watch(
        watch,
        current_best_rub=68_000.0,
        current_source="dns",
        current_title="RTX 5070",
        current_url="https://www.dns-shop.ru/product/1/",
        historical_min_rub=70_000.0,
    )
    assert atl_only.triggered is True
    assert atl_only.reasons == ("new_all_time_low",)
    assert atl_only.delta_to_target_rub == 3_000.0
    assert atl_only.drop_from_history_pct == pytest.approx(2.86, abs=0.01)

    # Above target and above historical min -> not triggered, drop_from_history_pct is None.
    no_alert = evaluate_watch(
        watch,
        current_best_rub=72_000.0,
        current_source="dns",
        current_title="RTX 5070",
        current_url="https://www.dns-shop.ru/product/1/",
        historical_min_rub=70_000.0,
    )
    assert no_alert.triggered is False
    assert no_alert.reasons == ()
    assert no_alert.delta_to_target_rub == 7_000.0
    assert no_alert.drop_from_history_pct is None

    # Excluded source MUST NOT trigger even when price is lower!
    wrong_src = evaluate_watch(
        watch,
        current_best_rub=50_000.0,
        current_source="avito",
        current_title="RTX 5070 used",
        current_url="https://www.avito.ru/123",
        historical_min_rub=70_000.0,
    )
    assert wrong_src.triggered is False
    assert wrong_src.reasons == ()

    # Invalid current prices (None, NaN, inf, <=0, bool) never trigger or crash.
    for bad_cur in (None, math.nan, math.inf, -10.0, 0.0, True):
        bad_alert = evaluate_watch(
            watch,
            current_best_rub=bad_cur,  # type: ignore[arg-type]
            current_source="regard",
            current_title="RTX 5070",
            current_url="javascript:alert(1)",
            historical_min_rub=70_000.0,
        )
        assert bad_alert.triggered is False
        assert bad_alert.current_best_rub is None
        assert bad_alert.delta_to_target_rub is None
        assert bad_alert.current_url == ""


# END_BLOCK_EVALUATE_TESTS
