"""Opt-in local SQLite price-observation store and pure fake-discount detector.

Disabled by default: when neither ``MCP_PRICE_HISTORY=1`` nor
``MCP_PRICE_HISTORY_DB`` is set (or when ``MCP_PRICE_HISTORY=0``), this module
performs strictly zero disk writes and creates zero files or directories.

Stores only non-personal catalog price observations via parameterized SQLite
queries with bounded retention (max age and max row count). The statistical
analyzer ``analyze_price_history`` is 100% pure and deterministic, reporting
explicit numeric evidence and factual flags without fabricating prices or scores.
"""
# START_MODULE_CONTRACT
# PURPOSE: Persist opt-in local catalog price observations safely in SQLite and analyze history for factual discount anomalies.
# SCOPE: Strict opt-in env gating (zero disk I/O when unset), parameterized SQL, bounded retention, pure statistics and read-only query helper.
# DEPENDS: pydantic; mcp_core.errors,logging,redact,source_selection,sources; stdlib contextlib,datetime,math,os,pathlib,re,sqlite3,statistics,sys,threading,typing.
# LINKS: M-PRICE-HISTORY; M-CORE; M-ERRORS; M-SOURCE-SELECTION; R-PRICE-HISTORY; R-NO-FABRICATION; R-NO-PERSONAL-DATA.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# PriceObservation: Non-personal catalog price point recorded for one source/product/variant.
# PriceHistoryFlag: Factual anomaly or context flag carrying exact numeric evidence.
# PriceHistoryAnalysis: Pure statistical summary (min/max/median/deltas/trend/flags).
# PriceHistoryResponse: Structured response returned by read-only compare_price_history.
# resolve_history_db_path: Resolve opt-in SQLite path from env or return None with zero disk I/O.
# record_observations: Atomically insert validated observations and prune bounded retention.
# record_observation: Convenience single-observation wrapper over record_observations.
# try_record_observations: Error-safe observation recorder that logs redacted diagnostics and never raises.
# query_observations: Strictly read-only SQLite lookup (URI mode=ro; never creates files/dirs).
# analyze_price_history: Pure deterministic history statistics and fake-discount detector.
# compare_price_history: Read-only query + analysis entry point safe when disabled or empty.
# END_MODULE_MAP

from __future__ import annotations

import contextlib
import datetime as dt
import math
import os
import re
import sqlite3
import statistics
import sys
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from mcp_core.errors import BadRequestError
from mcp_core.logging import log_event
from mcp_core.redact import redact_error_text
from mcp_core.source_selection import canonical
from mcp_core.sources import MARKETPLACE_PRICE_WORDING

__all__ = [
    "DEFAULT_MAX_AGE_DAYS",
    "DEFAULT_MAX_ROWS",
    "DEFAULT_WINDOW_DAYS",
    "PriceHistoryAnalysis",
    "PriceHistoryFlag",
    "PriceHistoryResponse",
    "PriceObservation",
    "analyze_price_history",
    "compare_price_history",
    "query_observations",
    "record_observation",
    "record_observations",
    "resolve_history_db_path",
    "try_record_observations",
]

# START_BLOCK_CONSTANTS_AND_MODELS
DEFAULT_MAX_AGE_DAYS = 180
DEFAULT_MAX_ROWS = 50_000
DEFAULT_WINDOW_DAYS = 30
_MAX_TITLE_CHARS = 200
_MAX_SANE_PRICE_RUB = 1e12
_SQLITE_TIMEOUT_S = 5.0

_TRUTHY_ENV = frozenset({"1", "true", "yes", "on"})
_FALSY_ENV = frozenset({"0", "false", "no", "off"})
_VALID_PRICE_KINDS = frozenset({"", "regular"})

# Conservative factual thresholds (reported verbatim inside flag.evidence).
_TREND_DEADBAND_PCT = 2.0
_OLD_PRICE_MAX_EXCESS_PCT = 5.0
_DISCOUNT_ABOVE_MEDIAN_PCT = 2.0
_PRE_DISCOUNT_SPIKE_PCT = 15.0
_PRE_DISCOUNT_RECOVERY_FLOOR = 0.98

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS price_observations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    product_id TEXT NOT NULL,
    variant_id TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    currency TEXT NOT NULL DEFAULT 'rub',
    price_rub REAL NOT NULL,
    old_price_rub REAL,
    price_kind TEXT NOT NULL DEFAULT 'regular',
    in_stock INTEGER,
    observed_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_price_obs_key_time
    ON price_observations (source, product_id, variant_id, observed_at);
CREATE INDEX IF NOT EXISTS idx_price_obs_time
    ON price_observations (observed_at);
"""

_LOCKS_GUARD = threading.Lock()
_DB_LOCKS: dict[str, threading.Lock] = {}


class PriceObservation(BaseModel):
    """One non-personal catalog price observation."""

    source: str = Field(description="Canonical marketplace source name.")
    product_id: str = Field(description="Marketplace-native product identifier.")
    variant_id: str = Field(default="", description="Optional sellable variant/SKU identifier.")
    title: str = Field(default="", description="Sanitized product title (truncated, no PII).")
    currency: str = Field(default="rub", description="Lowercase ISO currency code.")
    price_rub: float = Field(description="Everyday regular price in RUB.")
    old_price_rub: float | None = Field(
        default=None,
        description=f"Optional seller struck/reference price in RUB, {MARKETPLACE_PRICE_WORDING}.",
    )
    price_kind: str = Field(default="regular", description="Price kind ('regular' only for history storage).")
    in_stock: bool | None = Field(default=None, description="Stock availability at observation time, if reported.")
    observed_at: str = Field(default="", description="UTC ISO-8601 timestamp ending with Z.")


class PriceHistoryFlag(BaseModel):
    """One factual anomaly or context note backed by explicit observed evidence."""

    code: str = Field(description="Machine-readable flag identifier.")
    severity: Literal["warning", "info"] = Field(description="'warning' for discount anomalies, 'info' for context.")
    summary: str = Field(description="Plain-language explanation with exact numbers.")
    evidence: dict[str, Any] = Field(default_factory=dict, description="Exact observed values and thresholds.")


class PriceHistoryAnalysis(BaseModel):
    """Pure statistical summary and fake-discount evaluation over observed prices."""

    count: int = Field(default=0, description="Number of valid positive RUB observations analyzed.")
    min_price_rub: float | None = Field(default=None, description="Minimum observed RUB price.")
    max_price_rub: float | None = Field(default=None, description="Maximum observed RUB price.")
    median_price_rub: float | None = Field(default=None, description="Median observed RUB price.")
    first_observed_at: str | None = Field(default=None, description="Oldest observation UTC ISO timestamp.")
    last_observed_at: str | None = Field(default=None, description="Newest observation UTC ISO timestamp.")
    span_days: float | None = Field(default=None, description="Elapsed days between oldest and newest observation.")
    window_days: int = Field(default=DEFAULT_WINDOW_DAYS, description="Recent window width in days.")
    window_count: int = Field(default=0, description="Observations falling inside the recent window.")
    window_median_rub: float | None = Field(default=None, description="Median RUB price inside the recent window.")
    window_min_rub: float | None = Field(default=None, description="Minimum RUB price inside the recent window.")
    window_max_rub: float | None = Field(default=None, description="Maximum RUB price inside the recent window.")
    current_price_rub: float | None = Field(default=None, description="Evaluated current RUB price, if supplied.")
    claimed_old_price_rub: float | None = Field(
        default=None, description="Evaluated claimed old RUB price, if supplied."
    )
    delta_vs_median_rub: float | None = Field(default=None, description="current_price_rub minus overall median.")
    delta_vs_median_pct: float | None = Field(default=None, description="Percentage difference vs overall median.")
    delta_vs_min_rub: float | None = Field(default=None, description="current_price_rub minus historical minimum.")
    delta_vs_min_pct: float | None = Field(default=None, description="Percentage difference vs historical minimum.")
    trend: Literal["rising", "falling", "stable", "insufficient_data"] = Field(
        default="insufficient_data",
        description="First-half vs second-half median trend across >=3 observations.",
    )
    suspicious_discount: bool = Field(
        default=False,
        description="True only when at least one factual warning flag indicates an inflated or misleading discount.",
    )
    flags: list[PriceHistoryFlag] = Field(default_factory=list, description="Factual discount and context flags.")


class PriceHistoryResponse(BaseModel):
    """Read-only response for local price history lookup and analysis."""

    enabled: bool = Field(description="Whether local price history storage is opted in.")
    db_exists: bool = Field(description="Whether the SQLite database file currently exists on disk.")
    source: str = Field(description="Canonical marketplace source name.")
    product_id: str = Field(description="Queried product identifier.")
    variant_id: str = Field(default="", description="Queried variant identifier.")
    observation_count: int = Field(default=0, description="Number of returned observations.")
    observations: list[PriceObservation] = Field(default_factory=list, description="Chronological price observations.")
    analysis: PriceHistoryAnalysis | None = Field(
        default=None,
        description="Pure statistical analysis over returned observations (None when feature is disabled).",
    )
    warnings: list[str] = Field(default_factory=list, description="Informational notices or read diagnostics.")


# END_BLOCK_CONSTANTS_AND_MODELS


# START_BLOCK_ENV_AND_VALIDATION
def _default_data_dir(env: Mapping[str, str]) -> Path:
    if sys.platform == "win32":
        base = (env.get("LOCALAPPDATA") or "").strip()
        return Path(base) if base else Path.home() / "AppData" / "Local"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support"
    xdg = (env.get("XDG_DATA_HOME") or "").strip()
    return Path(xdg) if xdg else Path.home() / ".local" / "share"


def resolve_history_db_path(
    *,
    db_path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> Path | None:
    """Resolve the SQLite DB path when opted in, or return None with zero disk I/O."""
    if db_path is not None:
        raw_explicit = str(db_path).strip()
        return Path(raw_explicit) if raw_explicit else None

    source_env = os.environ if env is None else env
    flag_raw = (source_env.get("MCP_PRICE_HISTORY") or "").strip().lower()
    if flag_raw in _FALSY_ENV:
        return None
    custom_db = (source_env.get("MCP_PRICE_HISTORY_DB") or "").strip()
    if custom_db:
        return Path(custom_db)
    if flag_raw in _TRUTHY_ENV:
        return _default_data_dir(source_env) / "ru-marketplace-mcp" / "price_history.sqlite3"
    return None


def _parse_bounded_int_env(
    env: Mapping[str, str],
    key: str,
    *,
    default: int,
    low: int,
    high: int,
) -> int:
    raw = (env.get(key) or "").strip()
    if not raw:
        return default
    try:
        parsed = int(raw)
    except ValueError:
        return default
    return max(low, min(high, parsed))


def _positive_finite(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            num = float(value)
        except OverflowError:
            return None
        return num if math.isfinite(num) and 0.0 < num <= _MAX_SANE_PRICE_RUB else None
    return None


def _ensure_utc(value: dt.datetime) -> dt.datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=dt.UTC)
    return value.astimezone(dt.UTC)


def _parse_iso_utc(raw: object) -> dt.datetime | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.UTC)
    return parsed.astimezone(dt.UTC)


def _format_utc(value: dt.datetime) -> str:
    return _ensure_utc(value).isoformat(timespec="microseconds").replace("+00:00", "Z")


_LOCAL_PATH_RE = re.compile(r"[A-Za-z]:\\[^\s'\"]+|/(?:Users|home|tmp|var)/[^\s'\"]+")


def _redact_db_error(exc: Exception) -> str:
    cleaned = _LOCAL_PATH_RE.sub("<path>", redact_error_text(str(exc)))
    return " ".join(cleaned.split())[:160] or type(exc).__name__


def _clean_title(raw: str) -> str:
    collapsed = re.sub(r"[\x00-\x1f\x7f\u00ad\u200b-\u200f\u202a-\u202e\ufeff]+", " ", raw)
    return " ".join(collapsed.split())[:_MAX_TITLE_CHARS]


def _lock_for_path(path: Path) -> threading.Lock:
    key = str(path.resolve())
    with _LOCKS_GUARD:
        lock = _DB_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _DB_LOCKS[key] = lock
        return lock


# END_BLOCK_ENV_AND_VALIDATION


# START_BLOCK_SQLITE_STORE
def _normalize_row_for_insert(
    item: PriceObservation | Mapping[str, Any],
    *,
    default_now: dt.datetime,
) -> tuple[str, str, str, str, str, float, float | None, str, int | None, str] | None:
    data: Mapping[str, Any] = item.model_dump() if isinstance(item, PriceObservation) else item
    src = canonical(str(data.get("source") or "").strip())
    pid = str(data.get("product_id") or "").strip()
    if not src or not pid:
        return None
    currency = str(data.get("currency") or "rub").strip().lower()
    price_kind = str(data.get("price_kind") or "regular").strip().lower()
    if currency != "rub" or price_kind not in _VALID_PRICE_KINDS:
        return None
    price = _positive_finite(data.get("price_rub"))
    if price is None:
        return None
    old_price = _positive_finite(data.get("old_price_rub"))
    variant = str(data.get("variant_id") or "").strip()[:120]
    title = _clean_title(str(data.get("title") or ""))
    raw_stock = data.get("in_stock")
    in_stock_int = int(raw_stock) if isinstance(raw_stock, bool) else None
    parsed_ts = _parse_iso_utc(data.get("observed_at"))
    observed_iso = _format_utc(parsed_ts if parsed_ts is not None else default_now)
    return (
        src,
        pid[:200],
        variant,
        title,
        "rub",
        round(price, 2),
        round(old_price, 2) if old_price is not None else None,
        "regular",
        in_stock_int,
        observed_iso,
    )


# START_CONTRACT: record_observations
# PURPOSE: Persist validated regular RUB catalog observations when opted in and prune expired/excess rows atomically.
# INPUTS: Sequence of PriceObservation/mapping, optional db_path/env, max_age_days, max_rows, explicit now timestamp.
# OUTPUTS: Number of valid rows inserted (0 when disabled or no valid rows; strictly zero disk I/O when disabled).
# SIDE_EFFECTS: Creates parent directory and SQLite DB file ONLY when opted in and at least one valid row exists.
def record_observations(
    observations: Sequence[PriceObservation | Mapping[str, Any]],
    *,
    db_path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    max_age_days: int | None = None,
    max_rows: int | None = None,
    now: dt.datetime | None = None,
) -> int:
    """Insert validated price observations into the opt-in local SQLite store."""
    target = resolve_history_db_path(db_path=db_path, env=env)
    if target is None:
        return 0

    ref_now = _ensure_utc(now if now is not None else dt.datetime.now(dt.UTC))
    rows = [
        normalized
        for item in observations
        if (normalized := _normalize_row_for_insert(item, default_now=ref_now)) is not None
    ]
    if not rows:
        return 0

    source_env = os.environ if env is None else env
    age_days = (
        max(1, min(3650, int(max_age_days)))
        if max_age_days is not None
        else _parse_bounded_int_env(
            source_env, "MCP_PRICE_HISTORY_MAX_DAYS", default=DEFAULT_MAX_AGE_DAYS, low=1, high=3650
        )
    )
    row_cap = (
        max(1, min(500_000, int(max_rows)))
        if max_rows is not None
        else _parse_bounded_int_env(
            source_env, "MCP_PRICE_HISTORY_MAX_ROWS", default=DEFAULT_MAX_ROWS, low=100, high=500_000
        )
    )
    cutoff_iso = _format_utc(ref_now - dt.timedelta(days=age_days))

    lock = _lock_for_path(target)
    with lock:
        target.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.closing(
            sqlite3.connect(str(target), timeout=_SQLITE_TIMEOUT_S, check_same_thread=False)
        ) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=5000")
            with conn:
                conn.executescript(_SCHEMA_SQL)
                conn.executemany(
                    """
                    INSERT INTO price_observations (
                        source, product_id, variant_id, title, currency,
                        price_rub, old_price_rub, price_kind, in_stock, observed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    rows,
                )
                conn.execute("DELETE FROM price_observations WHERE observed_at < ?", (cutoff_iso,))
                total_count = int(conn.execute("SELECT COUNT(*) FROM price_observations").fetchone()[0])
                excess = total_count - row_cap
                if excess > 0:
                    conn.execute(
                        """
                        DELETE FROM price_observations
                        WHERE id IN (
                            SELECT id FROM price_observations
                            ORDER BY observed_at ASC, id ASC
                            LIMIT ?
                        )
                        """,
                        (excess,),
                    )
    return len(rows)


# END_CONTRACT: record_observations


def record_observation(
    observation: PriceObservation | Mapping[str, Any],
    *,
    db_path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    max_age_days: int | None = None,
    max_rows: int | None = None,
    now: dt.datetime | None = None,
) -> bool:
    """Record one validated price observation when opted in; returns True if written."""
    return (
        record_observations(
            [observation],
            db_path=db_path,
            env=env,
            max_age_days=max_age_days,
            max_rows=max_rows,
            now=now,
        )
        == 1
    )


def try_record_observations(
    observations: Sequence[PriceObservation | Mapping[str, Any]],
    *,
    db_path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    max_age_days: int | None = None,
    max_rows: int | None = None,
    now: dt.datetime | None = None,
) -> int:
    """Error-safe recorder for compare hooks: logs redacted warning on failure and never raises."""
    try:
        return record_observations(
            observations,
            db_path=db_path,
            env=env,
            max_age_days=max_age_days,
            max_rows=max_rows,
            now=now,
        )
    except Exception as exc:
        log_event("price_history.record_failed", error=redact_error_text(str(exc))[:160])
        return 0


def query_observations(
    source: str,
    product_id: str,
    *,
    variant_id: str = "",
    limit: int = 90,
    db_path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[bool, bool, list[PriceObservation]]:
    """Strictly read-only SQLite lookup returning ``(enabled, db_exists, chronological_observations)``.

    Never creates files or parent directories on disk.
    """
    target = resolve_history_db_path(db_path=db_path, env=env)
    if target is None:
        return False, False, []
    if not target.is_file():
        return True, False, []

    src = canonical(source.strip())
    pid = product_id.strip()
    var = variant_id.strip()
    capped_limit = max(1, min(1000, int(limit)))
    uri = target.resolve().as_uri() + "?mode=ro"

    with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=_SQLITE_TIMEOUT_S, check_same_thread=False)) as conn:
        conn.execute("PRAGMA busy_timeout=5000")
        table_exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'price_observations'"
        ).fetchone()
        if table_exists is None:
            return True, True, []
        rows = conn.execute(
            """
            SELECT source, product_id, variant_id, title, currency,
                   price_rub, old_price_rub, price_kind, in_stock, observed_at
            FROM price_observations
            WHERE source = ? AND product_id = ? AND variant_id = ?
            ORDER BY observed_at DESC, id DESC
            LIMIT ?
            """,
            (src, pid, var, capped_limit),
        ).fetchall()

    observations = [
        PriceObservation(
            source=row[0],
            product_id=row[1],
            variant_id=row[2],
            title=row[3],
            currency=row[4],
            price_rub=float(row[5]),
            old_price_rub=float(row[6]) if row[6] is not None else None,
            price_kind=row[7],
            in_stock=bool(row[8]) if row[8] is not None else None,
            observed_at=row[9],
        )
        for row in reversed(rows)
    ]
    return True, True, observations


# END_BLOCK_SQLITE_STORE


# START_BLOCK_PURE_ANALYSIS
def _extract_valid_points(
    observations: Sequence[PriceObservation | Mapping[str, Any]],
) -> list[tuple[dt.datetime, float, str]]:
    points: list[tuple[dt.datetime, float, str]] = []
    for item in observations:
        data: Mapping[str, Any] = item.model_dump() if isinstance(item, PriceObservation) else item
        currency = str(data.get("currency") or "rub").strip().lower()
        price_kind = str(data.get("price_kind") or "regular").strip().lower()
        if currency != "rub" or price_kind not in _VALID_PRICE_KINDS:
            continue
        price = _positive_finite(data.get("price_rub"))
        ts = _parse_iso_utc(data.get("observed_at"))
        if price is None or ts is None:
            continue
        points.append((ts, round(price, 2), _format_utc(ts)))
    points.sort(key=lambda row: row[0])
    return points


def _compute_trend(prices: list[float]) -> Literal["rising", "falling", "stable", "insufficient_data"]:
    if len(prices) < 3:
        return "insufficient_data"
    mid = len(prices) // 2
    first_med = statistics.median(prices[:mid])
    second_med = statistics.median(prices[mid:])
    if first_med <= 0:
        return "insufficient_data"
    change_pct = ((second_med - first_med) / first_med) * 100.0
    if change_pct > _TREND_DEADBAND_PCT:
        return "rising"
    if change_pct < -_TREND_DEADBAND_PCT:
        return "falling"
    return "stable"


def _detect_pre_discount_spike(
    points: list[tuple[dt.datetime, float, str]],
    current_price: float,
) -> PriceHistoryFlag | None:
    """Detect a sharp recent price jump (>=15% above prior median) followed by a 'sale' at/above prior baseline."""
    if len(points) < 4:
        return None
    prices = [p for _, p, _ in points]
    # Look for a local spike in the trailing half that had at least 2 prior observations establishing baseline.
    start_idx = max(2, len(prices) - 4)
    for idx in range(start_idx, len(prices)):
        baseline_prices = prices[:idx]
        if len(baseline_prices) < 2:
            continue
        baseline_med = statistics.median(baseline_prices)
        spike_price = prices[idx]
        if baseline_med <= 0:
            continue
        spike_pct = ((spike_price - baseline_med) / baseline_med) * 100.0
        if (
            spike_pct >= _PRE_DISCOUNT_SPIKE_PCT
            and current_price < spike_price
            and (current_price >= baseline_med * _PRE_DISCOUNT_RECOVERY_FLOOR)
        ):
            return PriceHistoryFlag(
                code="pre_discount_price_spike",
                severity="warning",
                summary=(
                    f"Observed price spiked to {spike_price:g} ₽ (+{spike_pct:.1f}% above prior median "
                    f"{baseline_med:g} ₽) before dropping to {current_price:g} ₽"
                ),
                evidence={
                    "spike_price_rub": spike_price,
                    "spike_observed_at": points[idx][2],
                    "prior_median_rub": round(baseline_med, 2),
                    "spike_pct": round(spike_pct, 2),
                    "current_price_rub": current_price,
                    "threshold_spike_pct": _PRE_DISCOUNT_SPIKE_PCT,
                },
            )
    return None


def _collect_discount_flags(
    points: list[tuple[dt.datetime, float, str]],
    *,
    min_p: float,
    max_p: float,
    span_days: float,
    win_days: int,
    win_prices: list[float],
    win_med: float | None,
    current: float | None,
    claimed_old: float | None,
    flags: list[PriceHistoryFlag],
) -> None:
    """Append factual thin-history, inflated-old-price, median, spike and historical-min flags."""
    if len(points) < 3:
        flags.append(
            PriceHistoryFlag(
                code="thin_history",
                severity="info",
                summary=f"Only {len(points)} observation(s) recorded; at least 3 are needed for trend and median checks",
                evidence={"observation_count": len(points), "min_recommended": 3},
            )
        )

    if claimed_old is not None and len(points) >= 2:
        excess_pct = ((claimed_old - max_p) / max_p) * 100.0
        if excess_pct > _OLD_PRICE_MAX_EXCESS_PCT:
            flags.append(
                PriceHistoryFlag(
                    code="claimed_old_price_above_historical_max",
                    severity="warning",
                    summary=(
                        f"Claimed old price ({claimed_old:g} ₽) exceeds highest observed price ({max_p:g} ₽) "
                        f"by {claimed_old - max_p:g} ₽ (+{excess_pct:.1f}%)"
                    ),
                    evidence={
                        "claimed_old_price_rub": round(claimed_old, 2),
                        "historical_max_rub": max_p,
                        "excess_rub": round(claimed_old - max_p, 2),
                        "excess_pct": round(excess_pct, 2),
                        "threshold_pct": _OLD_PRICE_MAX_EXCESS_PCT,
                        "observation_count": len(points),
                        "span_days": span_days,
                    },
                )
            )

    claims_discount = claimed_old is not None and current is not None and claimed_old > current
    if claims_discount and current is not None and win_med is not None and len(win_prices) >= 3:
        above_win_pct = ((current - win_med) / win_med) * 100.0
        if above_win_pct > _DISCOUNT_ABOVE_MEDIAN_PCT:
            flags.append(
                PriceHistoryFlag(
                    code="discounted_price_above_window_median",
                    severity="warning",
                    summary=(
                        f"Discounted price ({current:g} ₽) is still +{above_win_pct:.1f}% above the "
                        f"{win_days}-day median ({win_med:g} ₽ across {len(win_prices)} observations)"
                    ),
                    evidence={
                        "current_price_rub": round(current, 2),
                        "claimed_old_price_rub": round(claimed_old, 2) if claimed_old is not None else None,
                        "window_median_rub": win_med,
                        "window_days": win_days,
                        "window_count": len(win_prices),
                        "delta_pct": round(above_win_pct, 2),
                        "threshold_pct": _DISCOUNT_ABOVE_MEDIAN_PCT,
                    },
                )
            )

    if claims_discount and current is not None:
        spike_flag = _detect_pre_discount_spike(points, round(current, 2))
        if spike_flag is not None:
            flags.append(spike_flag)

    if current is not None and len(points) >= 3 and current <= min_p:
        flags.append(
            PriceHistoryFlag(
                code="at_or_below_historical_min",
                severity="info",
                summary=f"Current price ({current:g} ₽) is at or below observed historical minimum ({min_p:g} ₽)",
                evidence={
                    "current_price_rub": round(current, 2),
                    "historical_min_rub": min_p,
                    "observation_count": len(points),
                },
            )
        )


# START_CONTRACT: analyze_price_history
# PURPOSE: Pure deterministic calculation of price statistics, trend and factual fake-discount flags from observations.
# INPUTS: Observations sequence, current_price_rub, optional claimed_old_price_rub, window_days, optional as_of.
# OUTPUTS: PriceHistoryAnalysis with exact stats, deltas, trend and evidence-backed flags (never fabricates).
# SIDE_EFFECTS: None (pure function; never reads wall clock unless caller passes as_of).
def analyze_price_history(
    observations: Sequence[PriceObservation | Mapping[str, Any]],
    current_price_rub: float | None = None,
    claimed_old_price_rub: float | None = None,
    *,
    window_days: int = DEFAULT_WINDOW_DAYS,
    as_of: dt.datetime | None = None,
) -> PriceHistoryAnalysis:
    """Compute historical price stats and honest factual fake-discount flags."""
    points = _extract_valid_points(observations)
    current = _positive_finite(current_price_rub)
    claimed_old = _positive_finite(claimed_old_price_rub)
    win_days = max(1, int(window_days))
    flags: list[PriceHistoryFlag] = []

    if claimed_old is not None and current is not None and claimed_old <= current:
        flags.append(
            PriceHistoryFlag(
                code="claimed_old_price_not_above_current",
                severity="warning",
                summary=f"Claimed old price ({claimed_old:g} ₽) is not higher than current price ({current:g} ₽)",
                evidence={"claimed_old_price_rub": claimed_old, "current_price_rub": current},
            )
        )

    if not points:
        return PriceHistoryAnalysis(
            count=0,
            window_days=win_days,
            current_price_rub=round(current, 2) if current is not None else None,
            claimed_old_price_rub=round(claimed_old, 2) if claimed_old is not None else None,
            trend="insufficient_data",
            suspicious_discount=any(f.severity == "warning" for f in flags),
            flags=flags,
        )

    prices = [price for _, price, _ in points]
    min_p = min(prices)
    max_p = max(prices)
    med_p = round(float(statistics.median(prices)), 2)
    first_ts, _, first_iso = points[0]
    last_ts, _, last_iso = points[-1]
    span_days = round((last_ts - first_ts).total_seconds() / 86400.0, 2)

    ref_ts = _ensure_utc(as_of) if as_of is not None else last_ts
    win_cutoff = ref_ts - dt.timedelta(days=win_days)
    win_prices = [price for ts, price, _ in points if win_cutoff <= ts <= ref_ts]
    win_med = round(float(statistics.median(win_prices)), 2) if win_prices else None
    win_min = min(win_prices) if win_prices else None
    win_max = max(win_prices) if win_prices else None

    delta_med = round(current - med_p, 2) if current is not None else None
    delta_med_pct = round(((current - med_p) / med_p) * 100.0, 2) if (current is not None and med_p > 0) else None
    delta_min = round(current - min_p, 2) if current is not None else None
    delta_min_pct = round(((current - min_p) / min_p) * 100.0, 2) if (current is not None and min_p > 0) else None

    _collect_discount_flags(
        points,
        min_p=min_p,
        max_p=max_p,
        span_days=span_days,
        win_days=win_days,
        win_prices=win_prices,
        win_med=win_med,
        current=current,
        claimed_old=claimed_old,
        flags=flags,
    )

    return PriceHistoryAnalysis(
        count=len(points),
        min_price_rub=min_p,
        max_price_rub=max_p,
        median_price_rub=med_p,
        first_observed_at=first_iso,
        last_observed_at=last_iso,
        span_days=span_days,
        window_days=win_days,
        window_count=len(win_prices),
        window_median_rub=win_med,
        window_min_rub=win_min,
        window_max_rub=win_max,
        current_price_rub=round(current, 2) if current is not None else None,
        claimed_old_price_rub=round(claimed_old, 2) if claimed_old is not None else None,
        delta_vs_median_rub=delta_med,
        delta_vs_median_pct=delta_med_pct,
        delta_vs_min_rub=delta_min,
        delta_vs_min_pct=delta_min_pct,
        trend=_compute_trend(prices),
        suspicious_discount=any(f.severity == "warning" for f in flags),
        flags=flags,
    )


# END_CONTRACT: analyze_price_history


def compare_price_history(
    source: str,
    product_id: str,
    *,
    variant_id: str = "",
    current_price_rub: float | None = None,
    claimed_old_price_rub: float | None = None,
    limit: int = 90,
    window_days: int = DEFAULT_WINDOW_DAYS,
    db_path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    as_of: dt.datetime | None = None,
) -> PriceHistoryResponse:
    """Read-only query + analysis entry point for local price history (safe when disabled or empty)."""
    src = canonical((source or "").strip())
    pid = (product_id or "").strip()
    if not src:
        raise BadRequestError("source must be a non-empty marketplace name")
    if not pid:
        raise BadRequestError("product_id must be a non-empty identifier")
    if current_price_rub is not None and _positive_finite(current_price_rub) is None:
        raise BadRequestError("current_price_rub must be a finite positive number")
    if claimed_old_price_rub is not None and _positive_finite(claimed_old_price_rub) is None:
        raise BadRequestError("claimed_old_price_rub must be a finite positive number")

    try:
        enabled, db_exists, observations = query_observations(
            src,
            pid,
            variant_id=variant_id,
            limit=limit,
            db_path=db_path,
            env=env,
        )
    except (sqlite3.Error, OSError) as exc:
        safe_err = _redact_db_error(exc)
        log_event("price_history.read_failed", source=src, error=safe_err)
        analysis = analyze_price_history(
            [],
            current_price_rub=current_price_rub,
            claimed_old_price_rub=claimed_old_price_rub,
            window_days=window_days,
            as_of=as_of,
        )
        return PriceHistoryResponse(
            enabled=True,
            db_exists=True,
            source=src,
            product_id=pid,
            variant_id=variant_id.strip(),
            observation_count=0,
            observations=[],
            analysis=analysis,
            warnings=[f"price_history_read_error: unable to read local price history ({safe_err})"],
        )
    if not enabled:
        return PriceHistoryResponse(
            enabled=False,
            db_exists=False,
            source=src,
            product_id=pid,
            variant_id=variant_id.strip(),
            observation_count=0,
            observations=[],
            analysis=None,
            warnings=[
                "info:price_history_disabled: local price history is opt-in; "
                "set MCP_PRICE_HISTORY=1 or MCP_PRICE_HISTORY_DB to enable"
            ],
        )

    analysis = analyze_price_history(
        observations,
        current_price_rub=current_price_rub,
        claimed_old_price_rub=claimed_old_price_rub,
        window_days=window_days,
        as_of=as_of,
    )
    warnings: list[str] = []
    if not observations:
        warnings.append("info:price_history_empty: no local observations recorded for this product yet")

    return PriceHistoryResponse(
        enabled=True,
        db_exists=db_exists,
        source=src,
        product_id=pid,
        variant_id=variant_id.strip(),
        observation_count=len(observations),
        observations=observations,
        analysis=analysis,
        warnings=warnings,
    )


# END_BLOCK_PURE_ANALYSIS
