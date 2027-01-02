"""Opt-in local SQLite price-drop watchlist and alert evaluation engine.

100% read-only toward marketplaces and performs ZERO disk writes unless an
explicit ``db_path`` or database environment variable is set, or a native DSH
checkout explicitly shares its history database with grocery watches.
The ``price_watchlist`` table coexists cleanly alongside
``price_observations`` in the same WAL-mode SQLite database using parameterized
SQL, microsecond UTC ISO-8601 timestamps, strict input validation, zero PII
and OS-path-redacted error warnings on corrupt databases.
"""
# START_MODULE_CONTRACT
# PURPOSE: R-PRICE-WATCHLIST: opt-in local SQLite watchlist storage (coexisting with price_observations)
#          and pure price-drop alert evaluation with strict validation and corrupt-DB path redaction.
# SCOPE: Local SQLite persistence only when opted in; zero marketplace network/browser writes; zero stdout.
# DEPENDS: mcp_core.price_history (lazy path resolution); mcp_core.redact; mcp_core.source_selection (canonical);
#          mcp_core.sources (SOURCES); stdlib collections.abc, dataclasses, datetime, ipaddress, json,
#          math, os, pathlib, re, sqlite3, typing, urllib.parse.
# LINKS: M-PRICE-WATCHLIST; M-CORE; M-REDACT; M-SOURCES; M-SOURCE-SELECTION; R-PRICE-WATCHLIST; R-NO-FABRICATION.
#        M-PRICE-HISTORY; R-DSH-SETTINGS.mount.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# WatchItem/WatchWriteResult/WatchRemoveResult/WatchListResult/WatchAlert: Typed watchlist records and results.
# resolve_watchlist_db_path: Explicit path, legacy DB aliases, then native history consent; None disables disk I/O.
# add_watch: Validate inputs strictly and insert a watchlist entry into price_watchlist (WAL mode, parameterized SQL).
# remove_watch: Delete one watch by positive integer ID without creating a missing database file.
# list_watches: Read all watches without creating a missing database file; safe on corrupt DBs.
# evaluate_watch: Evaluate a watch against current best price and optional historical minimum into a WatchAlert.
# END_MODULE_MAP

from __future__ import annotations

import ipaddress
import json
import math
import os
import re
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from mcp_core.redact import redact_error_text, redact_url
from mcp_core.source_selection import canonical
from mcp_core.sources import SOURCES

__all__ = [
    "ENV_WATCHLIST_DB",
    "ENV_WATCHLIST_DB_ALIASES",
    "VALID_SORT_BY",
    "VALID_SOURCES",
    "WatchAlert",
    "WatchItem",
    "WatchListResult",
    "WatchRemoveResult",
    "WatchWriteResult",
    "add_watch",
    "evaluate_watch",
    "list_watches",
    "remove_watch",
    "resolve_watchlist_db_path",
]

# START_BLOCK_CONSTANTS_AND_SCHEMA
ENV_WATCHLIST_DB = "MARKETPLACE_PRICE_HISTORY_DB"
ENV_WATCHLIST_DB_ALIASES: tuple[str, ...] = ("MARKETPLACE_PRICE_HISTORY_DB", "MCP_PRICE_HISTORY_DB")
VALID_SORT_BY: frozenset[str] = frozenset({"price", "unit_price", "rating", "popular", "relevance"})
VALID_SOURCES: frozenset[str] = frozenset(spec.name for spec in SOURCES if spec.kind == "marketplace")

_MAX_PRICE_RUB = 1e12
_MAX_SQLITE_WATCH_ID = 2**63 - 1
_MAX_QUERY_LEN = 200
_MIN_QUERY_LEN = 2
_MAX_NOTE_LEN = 300
_MAX_URL_LEN = 1000
_BUSY_TIMEOUT_MS = 5000

_SECRET_QUERY_KEY_RE = re.compile(
    r"^(?:token|key|access_token|api_key|apikey|client_secret|auth|password|passwd|secret|sig|signature)$",
    re.IGNORECASE,
)
_INVISIBLE_URL_RE = re.compile(
    r"[\u00ad\u034f\u061c\u180e\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufe00-\ufe0f\ufeff\U000e0100-\U000e01ef]"
)
_NUMERIC_LABEL_RE = re.compile(r"^(?:0[xX][0-9a-fA-F]+|0[0-7]+|[0-9]+)$", re.ASCII)
_INTERNAL_TLDS: tuple[str, ...] = (
    ".local",
    ".internal",
    ".lan",
    ".home",
    ".arpa",
    ".localdomain",
    ".intranet",
    ".localhost",
)
_WIN_PATH_RE = re.compile(r"[A-Za-z]:[\\/][^\s'\"<>|,:;]+")
_UNC_PATH_RE = re.compile(r"\\\\[^\s'\"<>|,:;]+")
_POSIX_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])/(?:[A-Za-z0-9._-]+/)+[A-Za-z0-9._-]*")

_CREATE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS price_watchlist (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    query TEXT NOT NULL,
    target_price_rub REAL NOT NULL CHECK (target_price_rub > 0),
    sources_json TEXT,
    sort_by TEXT NOT NULL DEFAULT 'price',
    url TEXT,
    note TEXT NOT NULL DEFAULT '',
    created_at_utc TEXT NOT NULL,
    updated_at_utc TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_price_watchlist_query
    ON price_watchlist (query);
"""
# END_BLOCK_CONSTANTS_AND_SCHEMA


# START_BLOCK_DATA_MODELS
@dataclass(frozen=True)
class WatchItem:
    """One persisted local price-drop watch entry (zero PII)."""

    watch_id: int
    query: str
    target_price_rub: float
    sources: tuple[str, ...] | None
    sort_by: str
    url: str | None
    note: str
    created_at_utc: str
    updated_at_utc: str


@dataclass(frozen=True)
class WatchWriteResult:
    """Outcome of ``add_watch``."""

    watch: WatchItem | None
    ok: bool
    warning: str | None = None


@dataclass(frozen=True)
class WatchRemoveResult:
    """Outcome of ``remove_watch``."""

    removed: bool
    watch_id: int
    ok: bool
    warning: str | None = None


@dataclass(frozen=True)
class WatchListResult:
    """Outcome of ``list_watches``."""

    watches: tuple[WatchItem, ...]
    ok: bool
    enabled: bool
    warning: str | None = None


@dataclass(frozen=True)
class WatchAlert:
    """Pure alert evaluation output comparing current best offer against target and history."""

    watch_id: int
    query: str
    target_price_rub: float
    triggered: bool
    reasons: tuple[str, ...]
    current_best_rub: float | None
    current_source: str
    current_title: str
    current_url: str
    delta_to_target_rub: float | None
    historical_min_rub: float | None
    drop_from_history_pct: float | None
    evaluated_at_utc: str


# END_BLOCK_DATA_MODELS


# START_BLOCK_VALIDATION_AND_REDACTION
def _utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _valid_positive_price(value: Any) -> float | None:
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    if not math.isfinite(number) or number <= 0.0 or number > _MAX_PRICE_RUB:
        return None
    rounded = round(number, 2)
    return rounded if rounded > 0.0 else None


def _validate_target_price(value: Any) -> float:
    parsed = _valid_positive_price(value)
    if parsed is None:
        raise ValueError("target_price_rub must be a finite positive RUB amount (not bool/NaN/inf/<=0)")
    return parsed


def _validate_query(query: Any) -> str:
    # Reject C0/DEL/C1 before strip() can silently remove them. Other spaces are not controls.
    if not isinstance(query, str) or re.search(r"[\x00-\x1f\x7f-\x9f]", query):
        raise ValueError("query must be a single-line string without control characters")
    cleaned = query.strip()
    if not (_MIN_QUERY_LEN <= len(cleaned) <= _MAX_QUERY_LEN):
        raise ValueError(f"query length must be between {_MIN_QUERY_LEN} and {_MAX_QUERY_LEN} characters")
    return cleaned


def _validate_sources(sources: Sequence[str] | None) -> tuple[str, ...] | None:
    if sources is None:
        return None
    if isinstance(sources, (str, bytes)) or not isinstance(sources, Sequence):
        raise ValueError("sources must be None or a sequence of valid marketplace names")
    if len(sources) == 0:
        return None
    normalized: list[str] = []
    for raw in sources:
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError("each source name must be a non-empty string")
        canon = canonical(raw)
        if canon not in VALID_SOURCES:
            raise ValueError(f"unknown marketplace source: {raw!r}")
        if canon not in normalized:
            normalized.append(canon)
    return tuple(normalized)


def _validate_sort_by(sort_by: Any) -> str:
    if not isinstance(sort_by, str) or sort_by not in VALID_SORT_BY:
        raise ValueError(f"sort_by must be one of {sorted(VALID_SORT_BY)}")
    return sort_by


def _is_public_http_url(raw: str) -> bool:
    if not raw or len(raw) > _MAX_URL_LEN:
        return False
    if any(ch.isspace() or ord(ch) < 32 or ch == "\\" for ch in raw) or _INVISIBLE_URL_RE.search(raw):
        return False
    try:
        parts = urlsplit(raw)
        port = parts.port
    except ValueError:
        return False
    scheme = parts.scheme.lower()
    if scheme not in {"http", "https"}:
        return False
    if port is not None and port != (443 if scheme == "https" else 80):
        return False
    if parts.username is not None or parts.password is not None:
        return False
    host = (parts.hostname or "").lower()
    if not host or "." not in host or host.startswith(".") or host.endswith(".") or ".." in host:
        return False
    if host == "localhost" or host.endswith(_INTERNAL_TLDS):
        return False
    try:
        ipaddress.ip_address(host)
        return False
    except ValueError:
        pass
    labels = host.split(".")
    if _NUMERIC_LABEL_RE.fullmatch(labels[-1]) or all(_NUMERIC_LABEL_RE.fullmatch(lbl) for lbl in labels):
        return False
    return all(not _SECRET_QUERY_KEY_RE.fullmatch(key) for key, _ in parse_qsl(parts.query, keep_blank_values=True))


def _validate_url(url: Any) -> str | None:
    if url is None:
        return None
    if not isinstance(url, str):
        raise ValueError("url must be a string or None")
    cleaned = url.strip()
    if not cleaned:
        return None
    if not _is_public_http_url(cleaned):
        raise ValueError("url must be a public HTTP(S) URL without credentials, IP literals or secret query parameters")
    return cleaned


def _validate_note(note: Any) -> str:
    if not isinstance(note, str) or any(ch in note for ch in ("\x00", "\r", "\n")):
        raise ValueError("note must be a single-line string without control characters")
    cleaned = note.strip()
    if len(cleaned) > _MAX_NOTE_LEN:
        raise ValueError(f"note must be at most {_MAX_NOTE_LEN} characters")
    return cleaned


def _validate_watch_id(watch_id: Any) -> int:
    if isinstance(watch_id, bool) or not isinstance(watch_id, int) or watch_id <= 0:
        raise ValueError("watch_id must be a positive integer")
    if watch_id > _MAX_SQLITE_WATCH_ID:
        raise ValueError(f"watch_id must be at most {_MAX_SQLITE_WATCH_ID}")
    return watch_id


def resolve_watchlist_db_path(db_path: str | Path | None = None) -> Path | None:
    """Resolve a watchlist opt-in without probing the filesystem or creating a database."""
    if db_path is not None:
        if isinstance(db_path, bool) or not isinstance(db_path, (str, Path)):
            raise ValueError("db_path must be a filesystem path string, Path or None")
        raw = str(db_path).strip()
        if "\x00" in raw:
            raise ValueError("db_path must not contain NUL bytes")
        if not raw:
            return None
        if raw.lower() == ":memory:":
            raise ValueError("db_path must be a persistent filesystem path, not ':memory:'")
        return Path(raw)

    for env_name in ENV_WATCHLIST_DB_ALIASES:
        env_val = os.environ.get(env_name, "").strip()
        if not env_val:
            continue
        if "\x00" in env_val:
            raise ValueError(f"{env_name} must not contain NUL bytes")
        return Path(env_val)

    # R-DSH-SETTINGS.mount: history alone never grants watchlist storage to an existing client.
    # Only the explicitly opted-in child may use the same default as price observations.
    if os.environ.get("MARKETPLACE_DSH_WATCHLIST_HISTORY") != "1" or os.environ.get("MARKETPLACE_GROCERY_TOOLS") != "1":
        return None
    from mcp_core.price_history import resolve_history_db_path

    try:
        target = resolve_history_db_path()
    except (OSError, RuntimeError):  # No resolvable home; never fall back to the checkout.
        return None
    if target is None or not target.is_absolute() or ".." in target.parts or str(target).startswith(("//", "\\\\")):
        return None
    return target


def _redact_db_error(exc: BaseException, db_path: Path) -> str:
    """Strip all OS paths, profile names and secret patterns from database error text."""
    text = str(exc) or type(exc).__name__
    tokens: set[str] = {str(db_path), str(db_path.parent), db_path.name, db_path.parent.name}
    try:
        resolved = db_path.resolve()
        tokens.update({str(resolved), str(resolved.parent), resolved.name, resolved.parent.name})
    except OSError:
        pass
    home = os.path.expanduser("~")
    if home and len(home) > 2:
        tokens.add(home)

    for token in sorted((t for t in tokens if len(t) >= 3), key=len, reverse=True):
        text = re.sub(re.escape(token), "<path>", text, flags=re.IGNORECASE)
    text = _WIN_PATH_RE.sub("<path>", text)
    text = _UNC_PATH_RE.sub("<path>", text)
    text = _POSIX_PATH_RE.sub("<path>", text)
    redacted = redact_error_text(text, max_len=240)
    return f"watchlist_db_error: {type(exc).__name__}: {redacted}"


# END_BLOCK_VALIDATION_AND_REDACTION


# START_BLOCK_SQLITE_STORAGE
def _open_db(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), timeout=_BUSY_TIMEOUT_MS / 1000.0)
    try:
        conn.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS};")
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.executescript(_CREATE_SCHEMA_SQL)
        return conn
    except BaseException:
        conn.close()
        raise


def _row_to_watch(row: tuple[Any, ...]) -> WatchItem | None:
    watch_id, query, target_price, sources_json, sort_by, url, note, created_at, updated_at = row
    if not isinstance(watch_id, int) or watch_id <= 0 or not isinstance(query, str):
        return None
    price = _valid_positive_price(target_price)
    if price is None:
        return None
    sources: tuple[str, ...] | None = None
    if sources_json is not None:
        try:
            parsed = json.loads(sources_json)
        except (TypeError, ValueError):
            return None
        if not isinstance(parsed, list) or not all(isinstance(item, str) for item in parsed):
            return None
        sources = tuple(parsed) if parsed else None
    if not isinstance(sort_by, str) or sort_by not in VALID_SORT_BY:
        sort_by = "price"
    safe_url = url if isinstance(url, str) and _is_public_http_url(url) else None
    return WatchItem(
        watch_id=watch_id,
        query=query,
        target_price_rub=price,
        sources=sources,
        sort_by=sort_by,
        url=safe_url,
        note=note if isinstance(note, str) else "",
        created_at_utc=str(created_at or ""),
        updated_at_utc=str(updated_at or ""),
    )


# START_CONTRACT: add_watch
# PURPOSE: R-PRICE-WATCHLIST: validate inputs strictly and persist a new watch row only when opted in.
# INPUTS: Optional db_path, query, positive finite target_price_rub, optional sources, sort_by, url, note.
# OUTPUTS: WatchWriteResult (ok=True with WatchItem, or ok=False with redacted warning when disabled or DB corrupt).
# SIDE_EFFECTS: Creates/updates local SQLite price_watchlist table only when explicit db_path or env var is set.
def add_watch(
    db_path: str | Path | None,
    *,
    query: str,
    target_price_rub: float,
    sources: Sequence[str] | None = None,
    sort_by: str = "price",
    url: str | None = None,
    note: str = "",
) -> WatchWriteResult:
    """Persist one opt-in price-drop watch after strict input validation."""
    clean_query = _validate_query(query)
    clean_target = _validate_target_price(target_price_rub)
    clean_sources = _validate_sources(sources)
    clean_sort = _validate_sort_by(sort_by)
    clean_url = _validate_url(url)
    clean_note = _validate_note(note)

    resolved = resolve_watchlist_db_path(db_path)
    if resolved is None:
        return WatchWriteResult(
            watch=None,
            ok=False,
            warning=f"watchlist_disabled: pass db_path or set {ENV_WATCHLIST_DB} to enable local watchlist",
        )

    if resolved.exists() and resolved.is_dir():
        return WatchWriteResult(
            watch=None,
            ok=False,
            warning=_redact_db_error(IsADirectoryError("watchlist path is a directory"), resolved),
        )

    now_iso = _utc_now_iso()
    sources_json = json.dumps(list(clean_sources)) if clean_sources is not None else None
    conn: sqlite3.Connection | None = None
    try:
        resolved.parent.mkdir(parents=True, exist_ok=True)
        conn = _open_db(resolved)
        cursor = conn.execute(
            """
            INSERT INTO price_watchlist
                (query, target_price_rub, sources_json, sort_by, url, note, created_at_utc, updated_at_utc)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (clean_query, clean_target, sources_json, clean_sort, clean_url, clean_note, now_iso, now_iso),
        )
        conn.commit()
        watch_id = int(cursor.lastrowid or 0)
    except (sqlite3.Error, OSError) as exc:
        return WatchWriteResult(watch=None, ok=False, warning=_redact_db_error(exc, resolved))
    finally:
        if conn is not None:
            conn.close()

    return WatchWriteResult(
        watch=WatchItem(
            watch_id=watch_id,
            query=clean_query,
            target_price_rub=clean_target,
            sources=clean_sources,
            sort_by=clean_sort,
            url=clean_url,
            note=clean_note,
            created_at_utc=now_iso,
            updated_at_utc=now_iso,
        ),
        ok=True,
        warning=None,
    )


# END_CONTRACT: add_watch


# START_CONTRACT: remove_watch
# PURPOSE: R-PRICE-WATCHLIST: remove a watch by positive integer ID without creating an absent database file.
# INPUTS: Optional db_path and positive integer watch_id.
# OUTPUTS: WatchRemoveResult with removed flag and redacted warning if disabled or DB corrupt.
# SIDE_EFFECTS: Deletes matching row in price_watchlist only if opted in and DB file exists.
def remove_watch(db_path: str | Path | None, watch_id: int) -> WatchRemoveResult:
    """Remove a watchlist entry by ID; never creates a missing database file."""
    clean_id = _validate_watch_id(watch_id)
    resolved = resolve_watchlist_db_path(db_path)
    if resolved is None:
        return WatchRemoveResult(
            removed=False,
            watch_id=clean_id,
            ok=False,
            warning=f"watchlist_disabled: pass db_path or set {ENV_WATCHLIST_DB} to enable local watchlist",
        )
    if not resolved.exists():
        return WatchRemoveResult(removed=False, watch_id=clean_id, ok=True, warning=None)
    if resolved.is_dir():
        return WatchRemoveResult(
            removed=False,
            watch_id=clean_id,
            ok=False,
            warning=_redact_db_error(IsADirectoryError("watchlist path is a directory"), resolved),
        )

    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(str(resolved), timeout=_BUSY_TIMEOUT_MS / 1000.0)
        conn.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS};")
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'price_watchlist'"
        ).fetchone()
        if exists is None:
            return WatchRemoveResult(removed=False, watch_id=clean_id, ok=True, warning=None)
        cursor = conn.execute("DELETE FROM price_watchlist WHERE id = ?", (clean_id,))
        conn.commit()
        removed = cursor.rowcount > 0
    except (sqlite3.Error, OSError) as exc:
        return WatchRemoveResult(removed=False, watch_id=clean_id, ok=False, warning=_redact_db_error(exc, resolved))
    finally:
        if conn is not None:
            conn.close()

    return WatchRemoveResult(removed=removed, watch_id=clean_id, ok=True, warning=None)


# END_CONTRACT: remove_watch


# START_CONTRACT: list_watches
# PURPOSE: R-PRICE-WATCHLIST: list stored watches read-only without creating a missing database file.
# INPUTS: Optional db_path, otherwise the opt-ins in resolve_watchlist_db_path.
# OUTPUTS: WatchListResult with WatchItem tuple, enabled flag and redacted warning on corrupt DB.
# SIDE_EFFECTS: Zero disk writes when disabled or when DB file does not yet exist.
def list_watches(db_path: str | Path | None = None) -> WatchListResult:
    """List saved price watches without creating a database file if none exists."""
    resolved = resolve_watchlist_db_path(db_path)
    if resolved is None:
        return WatchListResult(
            watches=(),
            ok=True,
            enabled=False,
            warning=f"watchlist_disabled: pass db_path or set {ENV_WATCHLIST_DB} to enable local watchlist",
        )
    if not resolved.exists():
        return WatchListResult(watches=(), ok=True, enabled=True, warning=None)
    if resolved.is_dir():
        return WatchListResult(
            watches=(),
            ok=False,
            enabled=True,
            warning=_redact_db_error(IsADirectoryError("watchlist path is a directory"), resolved),
        )

    conn: sqlite3.Connection | None = None
    items: list[WatchItem] = []
    corrupt_rows = 0
    try:
        conn = sqlite3.connect(str(resolved), timeout=_BUSY_TIMEOUT_MS / 1000.0)
        conn.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS};")
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'price_watchlist'"
        ).fetchone()
        if exists is None:
            return WatchListResult(watches=(), ok=True, enabled=True, warning=None)
        rows = conn.execute(
            """
            SELECT id, query, target_price_rub, sources_json, sort_by, url, note, created_at_utc, updated_at_utc
            FROM price_watchlist
            ORDER BY id ASC
            """
        ).fetchall()
        for row in rows:
            item = _row_to_watch(row)
            if item is None:
                corrupt_rows += 1
            else:
                items.append(item)
    except (sqlite3.Error, OSError) as exc:
        return WatchListResult(watches=(), ok=False, enabled=True, warning=_redact_db_error(exc, resolved))
    finally:
        if conn is not None:
            conn.close()

    warning = f"watchlist_corrupt_rows: skipped {corrupt_rows} malformed row(s)" if corrupt_rows else None
    return WatchListResult(watches=tuple(items), ok=True, enabled=True, warning=warning)


# END_CONTRACT: list_watches
# END_BLOCK_SQLITE_STORAGE


# START_BLOCK_ALERT_EVALUATION
def _extract_watch_fields(watch: WatchItem | Mapping[str, Any]) -> tuple[int, str, float, tuple[str, ...] | None]:
    if isinstance(watch, WatchItem):
        return watch.watch_id, watch.query, _validate_target_price(watch.target_price_rub), watch.sources
    watch_id = _validate_watch_id(watch.get("watch_id"))
    query = _validate_query(watch.get("query"))
    target = _validate_target_price(watch.get("target_price_rub"))
    raw_sources = watch.get("sources")
    sources = _validate_sources(raw_sources) if raw_sources is not None else None
    return watch_id, query, target, sources


# START_CONTRACT: evaluate_watch
# PURPOSE: R-PRICE-WATCHLIST.evaluate: compute deterministic alert diff against target price and historical minimum.
# INPUTS: WatchItem (or Mapping), current best offer price/source/title/url, optional historical_min_rub.
# OUTPUTS: WatchAlert(triggered, reasons, delta_to_target_rub, drop_from_history_pct, evaluated_at_utc).
# SIDE_EFFECTS: None; strictly pure evaluation with URL redaction and source filtering.
def evaluate_watch(
    watch: WatchItem | Mapping[str, Any],
    *,
    current_best_rub: float | None,
    current_source: str,
    current_title: str,
    current_url: str,
    historical_min_rub: float | None = None,
) -> WatchAlert:
    """Evaluate one watchlist item against a live comparison winner and optional historical low."""
    watch_id, query, target, allowed_sources = _extract_watch_fields(watch)
    evaluated_at = _utc_now_iso()
    clean_source = canonical(current_source) if isinstance(current_source, str) and current_source.strip() else ""
    clean_title = current_title.strip() if isinstance(current_title, str) else ""
    raw_url = current_url.strip() if isinstance(current_url, str) else ""
    safe_url = redact_url(raw_url) if _is_public_http_url(raw_url) else ""

    cur = _valid_positive_price(current_best_rub)
    hist = _valid_positive_price(historical_min_rub)

    if cur is None or (allowed_sources is not None and clean_source not in allowed_sources):
        return WatchAlert(
            watch_id=watch_id,
            query=query,
            target_price_rub=target,
            triggered=False,
            reasons=(),
            current_best_rub=cur,
            current_source=clean_source,
            current_title=clean_title,
            current_url=safe_url,
            delta_to_target_rub=None,
            historical_min_rub=hist,
            drop_from_history_pct=None,
            evaluated_at_utc=evaluated_at,
        )

    delta = round(cur - target, 2)
    reasons: list[str] = []
    if cur <= target:
        reasons.append("below_target")

    drop_pct: float | None = None
    if hist is not None and cur < hist:
        reasons.append("new_all_time_low")
        drop_pct = round(((hist - cur) / hist) * 100.0, 2)

    return WatchAlert(
        watch_id=watch_id,
        query=query,
        target_price_rub=target,
        triggered=bool(reasons),
        reasons=tuple(reasons),
        current_best_rub=cur,
        current_source=clean_source,
        current_title=clean_title,
        current_url=safe_url,
        delta_to_target_rub=delta,
        historical_min_rub=hist,
        drop_from_history_pct=drop_pct,
        evaluated_at_utc=evaluated_at,
    )


# END_CONTRACT: evaluate_watch
# END_BLOCK_ALERT_EVALUATION
