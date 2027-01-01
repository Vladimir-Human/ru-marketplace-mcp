"""Offline requirement tests for opt-in local SQLite price history & fake-discount detector (R-PRICE-HISTORY).

Fakes used: NONE (pure offline unit tests + real stdlib SQLite in pytest ``tmp_path``;
explicit UTC timestamps injected for deterministic window/retention/trend tests).
"""

from __future__ import annotations

import concurrent.futures
import math
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from mcp_core.errors import BadRequestError
from mcp_core.price_history import (
    PriceObservation,
    analyze_price_history,
    compare_price_history,
    record_observation,
    record_observations,
    resolve_history_db_path,
)


def _iso(base: datetime, days_offset: int) -> str:
    return (base + timedelta(days=days_offset)).astimezone(UTC).isoformat().replace("+00:00", "Z")


@pytest.mark.req("R-PRICE-HISTORY.opt-in-storage")
class TestOptInZeroDiskWrites:
    def test_unset_env_performs_strictly_zero_disk_writes(self, tmp_path: Path) -> None:
        assert resolve_history_db_path(env={}) is None
        assert resolve_history_db_path(env={"MCP_PRICE_HISTORY": "0"}) is None
        # Explicit disable wins even if a DB path is set.
        disabled_db = tmp_path / "never_created" / "history.sqlite3"
        assert resolve_history_db_path(env={"MCP_PRICE_HISTORY": "0", "MCP_PRICE_HISTORY_DB": str(disabled_db)}) is None

        obs = PriceObservation(
            source="wildberries",
            product_id="12345",
            price_rub=10000.0,
            observed_at="2026-12-01T10:00:00Z",
        )
        written = record_observations([obs], env={"MCP_PRICE_HISTORY": "0", "MCP_PRICE_HISTORY_DB": str(disabled_db)})
        assert written == 0
        assert not disabled_db.exists()
        assert not disabled_db.parent.exists()

        res = compare_price_history("wildberries", "12345", env={})
        assert res.enabled is False
        assert res.db_exists is False
        assert res.observation_count == 0
        assert res.observations == []
        assert res.analysis is None
        assert any("price_history_disabled" in w for w in res.warnings)

    def test_read_only_query_on_missing_db_creates_no_file_or_directory(self, tmp_path: Path) -> None:
        missing_db = tmp_path / "nested" / "dir" / "price_history.sqlite3"
        env = {"MCP_PRICE_HISTORY_DB": str(missing_db)}

        res = compare_price_history("ozon", "987654", current_price_rub=5000.0, env=env)
        assert res.enabled is True
        assert res.db_exists is False
        assert res.observation_count == 0
        assert res.analysis is not None
        assert res.analysis.count == 0
        assert not missing_db.exists()
        assert not missing_db.parent.exists()


@pytest.mark.req("R-PRICE-HISTORY.opt-in-storage")
class TestSqliteStorageRetentionAndSafety:
    def test_parameterized_sql_zero_pii_and_round_trip(self, tmp_path: Path) -> None:
        db_path = tmp_path / "hist.sqlite3"
        env = {"MCP_PRICE_HISTORY_DB": str(db_path)}
        t0 = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)

        # SQL injection payloads stay inert literal values.
        malicious_id = "123'; DROP TABLE price_observations; --"
        written = record_observations(
            [
                PriceObservation(
                    source="wb",
                    product_id="555",
                    title="SSD Samsung 990 PRO 1TB",
                    price_rub=11000.0,
                    old_price_rub=13000.0,
                    observed_at=_iso(t0, 0),
                ),
                PriceObservation(
                    source="wildberries",
                    product_id=malicious_id,
                    title="Evil'); DELETE FROM price_observations;--",
                    price_rub=9999.0,
                    observed_at=_iso(t0, 1),
                ),
                # Non-regular conditional price and non-positive price are rejected (R-NO-FABRICATION).
                PriceObservation(
                    source="wildberries",
                    product_id="555",
                    price_rub=8000.0,
                    price_kind="wallet",
                    observed_at=_iso(t0, 2),
                ),
                PriceObservation(
                    source="wildberries",
                    product_id="555",
                    price_rub=0.0,
                    observed_at=_iso(t0, 3),
                ),
            ],
            env=env,
            now=t0 + timedelta(days=5),
        )
        assert written == 2

        # Verify schema carries zero PII columns.
        with closing(sqlite3.connect(str(db_path))) as conn:
            cols = {row[1].lower() for row in conn.execute("PRAGMA table_info(price_observations)")}
        assert cols.isdisjoint({"author", "seller", "phone", "email", "user", "username", "address", "ip"})

        # Alias "wb" resolves to canonical "wildberries".
        res = compare_price_history("wb", "555", current_price_rub=10500.0, env=env, as_of=t0 + timedelta(days=5))
        assert res.enabled is True
        assert res.db_exists is True
        assert res.source == "wildberries"
        assert res.observation_count == 1
        assert res.observations[0].price_rub == 11000.0

        res_inj = compare_price_history("wildberries", malicious_id, env=env)
        assert res_inj.observation_count == 1

    def test_bounded_retention_prunes_by_age_and_max_rows(self, tmp_path: Path) -> None:
        db_path = tmp_path / "retention.sqlite3"
        t0 = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)
        now = t0 + timedelta(days=60)

        # Insert 2 stale rows (>30 days old) + 8 recent rows, cap max_rows=5.
        rows = [
            PriceObservation(source="ozon", product_id="p1", price_rub=1000.0 + i * 10, observed_at=_iso(t0, i))
            for i in (0, 5, 40, 42, 44, 46, 48, 50, 52, 54)
        ]
        record_observations(rows, db_path=db_path, max_age_days=30, max_rows=5, now=now)

        res = compare_price_history("ozon", "p1", db_path=db_path, limit=100, as_of=now)
        assert res.observation_count == 5
        # Only the 5 most recent observations survive.
        assert [o.price_rub for o in res.observations] == [1460.0, 1480.0, 1500.0, 1520.0, 1540.0]

    def test_concurrent_writers_and_readers_are_safe(self, tmp_path: Path) -> None:
        db_path = tmp_path / "concurrent.sqlite3"
        t0 = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)

        def write_batch(worker: int) -> int:
            count = 0
            for idx in range(5):
                ok = record_observation(
                    PriceObservation(
                        source="regard",
                        product_id="gpu-1",
                        price_rub=50000.0 + worker * 100 + idx,
                        observed_at=(t0 + timedelta(minutes=worker * 10 + idx)).isoformat().replace("+00:00", "Z"),
                    ),
                    db_path=db_path,
                    now=t0 + timedelta(hours=5),
                )
                count += int(ok)
            return count

        def read_loop() -> int:
            seen = 0
            for _ in range(5):
                res = compare_price_history("regard", "gpu-1", db_path=db_path, limit=100)
                seen = max(seen, res.observation_count)
            return seen

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            write_futs = [pool.submit(write_batch, w) for w in range(6)]
            read_futs = [pool.submit(read_loop) for _ in range(2)]
            totals = [f.result() for f in write_futs]
            _ = [f.result() for f in read_futs]

        assert sum(totals) == 30
        res = compare_price_history("regard", "gpu-1", db_path=db_path, limit=100)
        assert res.observation_count == 30

    def test_same_second_fractional_timestamps_sort_chronologically_in_sqlite(self, tmp_path: Path) -> None:
        db_path = tmp_path / "order.sqlite3"
        t_base = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)
        # Insert whole-second 100.0 followed by +500ms 200.0; SQLite must preserve exact chronological order.
        record_observations(
            [
                PriceObservation(
                    source="ozon",
                    product_id="ord-1",
                    price_rub=100.0,
                    observed_at="2026-12-01T12:00:00Z",
                ),
                PriceObservation(
                    source="ozon",
                    product_id="ord-1",
                    price_rub=200.0,
                    observed_at="2026-12-01T12:00:00.500000Z",
                ),
            ],
            db_path=db_path,
            now=t_base + timedelta(minutes=1),
        )
        res = compare_price_history("ozon", "ord-1", db_path=db_path, limit=10)
        assert [o.price_rub for o in res.observations] == [100.0, 200.0]

    def test_corrupted_sqlite_file_returns_clean_redacted_warning_instead_of_crashing(self, tmp_path: Path) -> None:
        bad_db = tmp_path / "corrupt_history.sqlite3"
        bad_db.write_bytes(b"definitely-not-a-valid-sqlite-database-header")

        res = compare_price_history("ozon", "123", current_price_rub=5000.0, db_path=bad_db)
        assert res.enabled is True
        assert res.db_exists is True
        assert res.observation_count == 0
        assert res.observations == []
        assert res.analysis is not None
        assert res.analysis.count == 0
        assert any(w.startswith("price_history_read_error:") for w in res.warnings)
        # Never leak the local absolute path or OS username in warnings.
        assert str(tmp_path) not in " ".join(res.warnings)


@pytest.mark.req("R-PRICE-HISTORY.analysis")
class TestAnalyzePriceHistory:
    def test_computes_exact_stats_deltas_and_trends(self) -> None:
        t0 = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)
        obs_rising = [
            {"price_rub": 10000.0, "observed_at": _iso(t0, 0)},
            {"price_rub": 10200.0, "observed_at": _iso(t0, 5)},
            {"price_rub": 11500.0, "observed_at": _iso(t0, 15)},
            {"price_rub": 12000.0, "observed_at": _iso(t0, 25)},
        ]
        report = analyze_price_history(obs_rising, current_price_rub=12000.0)
        assert report.count == 4
        assert report.min_price_rub == 10000.0
        assert report.max_price_rub == 12000.0
        assert report.median_price_rub == 10850.0
        assert report.delta_vs_median_rub == 1150.0
        assert report.delta_vs_median_pct == pytest.approx(10.6, abs=0.05)
        assert report.delta_vs_min_rub == 2000.0
        assert report.delta_vs_min_pct == pytest.approx(20.0, abs=0.01)
        assert report.trend == "rising"
        assert report.suspicious_discount is False

        obs_falling = [
            {"price_rub": 12000.0, "observed_at": _iso(t0, 0)},
            {"price_rub": 11800.0, "observed_at": _iso(t0, 5)},
            {"price_rub": 10200.0, "observed_at": _iso(t0, 15)},
            {"price_rub": 9800.0, "observed_at": _iso(t0, 25)},
        ]
        falling = analyze_price_history(obs_falling, current_price_rub=9500.0, claimed_old_price_rub=11500.0)
        assert falling.trend == "falling"
        assert falling.suspicious_discount is False
        assert any(f.code == "at_or_below_historical_min" and f.severity == "info" for f in falling.flags)

    def test_flags_inflated_old_price_above_historical_max(self) -> None:
        t0 = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)
        obs = [
            {"price_rub": 9800.0, "observed_at": _iso(t0, 0)},
            {"price_rub": 10000.0, "observed_at": _iso(t0, 10)},
            {"price_rub": 10200.0, "observed_at": _iso(t0, 20)},
        ]
        report = analyze_price_history(obs, current_price_rub=9900.0, claimed_old_price_rub=15000.0)
        assert report.suspicious_discount is True
        flag = next(f for f in report.flags if f.code == "claimed_old_price_above_historical_max")
        assert flag.severity == "warning"
        assert flag.evidence["claimed_old_price_rub"] == 15000.0
        assert flag.evidence["historical_max_rub"] == 10200.0
        assert flag.evidence["excess_rub"] == 4800.0

    def test_flags_discounted_price_still_above_30d_median_and_pre_sale_spike(self) -> None:
        t0 = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)
        obs = [
            {"price_rub": 10000.0, "observed_at": _iso(t0, 0)},
            {"price_rub": 10000.0, "observed_at": _iso(t0, 7)},
            {"price_rub": 10100.0, "observed_at": _iso(t0, 14)},
            {"price_rub": 13500.0, "observed_at": _iso(t0, 22)},  # pre-sale spike (+35%)
            {"price_rub": 10900.0, "observed_at": _iso(t0, 25)},
        ]
        report = analyze_price_history(obs, current_price_rub=10900.0, claimed_old_price_rub=13500.0)
        assert report.suspicious_discount is True
        codes = {f.code for f in report.flags}
        assert "discounted_price_above_window_median" in codes
        assert "pre_discount_price_spike" in codes

    def test_handles_empty_thin_and_corrupted_observations_honestly(self) -> None:
        empty = analyze_price_history([], current_price_rub=5000.0, claimed_old_price_rub=7000.0)
        assert empty.count == 0
        assert empty.median_price_rub is None
        assert empty.trend == "insufficient_data"
        assert empty.suspicious_discount is False

        # Contradictory claimed_old_price <= current_price is flagged even without history.
        bad_claim = analyze_price_history([], current_price_rub=5000.0, claimed_old_price_rub=4500.0)
        assert bad_claim.suspicious_discount is True
        assert any(f.code == "claimed_old_price_not_above_current" for f in bad_claim.flags)

        # Corrupted entries are skipped rather than fabricating 0.
        mixed = analyze_price_history(
            [
                {"price_rub": 0, "observed_at": "2026-12-01T00:00:00Z"},
                {"price_rub": -100, "observed_at": "2026-12-01T00:00:00Z"},
                {"price_rub": True, "observed_at": "2026-12-01T00:00:00Z"},
                {"price_rub": math.nan, "observed_at": "2026-12-01T00:00:00Z"},
                {"price_rub": 1e308, "observed_at": "2026-12-01T00:00:00Z"},
                {"price_rub": 10**400, "observed_at": "2026-12-01T00:00:00Z"},
                {"price_rub": 4000.0, "observed_at": "2026-12-01T00:00:00Z"},
            ],
            current_price_rub=4000.0,
        )
        assert mixed.count == 1
        assert mixed.min_price_rub == 4000.0
        assert any(f.code == "thin_history" for f in mixed.flags)

    def test_analyze_price_history_excludes_conditional_and_foreign_currency_rows(self) -> None:
        obs = [
            {"price_rub": 10000.0, "price_kind": "regular", "currency": "rub", "observed_at": "2026-12-01T10:00:00Z"},
            {"price_rub": 5000.0, "price_kind": "wallet", "currency": "rub", "observed_at": "2026-12-02T10:00:00Z"},
            {"price_rub": 4800.0, "price_kind": "card", "currency": "rub", "observed_at": "2026-12-03T10:00:00Z"},
            {"price_rub": 100.0, "price_kind": "regular", "currency": "cny", "observed_at": "2026-12-04T10:00:00Z"},
        ]
        report = analyze_price_history(obs, current_price_rub=10000.0)
        assert report.count == 1
        assert report.min_price_rub == 10000.0
        assert report.median_price_rub == 10000.0

    def test_compare_price_history_rejects_invalid_inputs(self) -> None:
        with pytest.raises(BadRequestError):
            compare_price_history("", "123", env={})
        with pytest.raises(BadRequestError):
            compare_price_history("ozon", "  ", env={})
        with pytest.raises(BadRequestError):
            compare_price_history("ozon", "123", current_price_rub=-5.0, env={})
        with pytest.raises(BadRequestError):
            compare_price_history("ozon", "123", claimed_old_price_rub=math.nan, env={})
