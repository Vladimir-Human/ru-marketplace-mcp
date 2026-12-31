"""Consent-only, branch-specific price history for the bounded grocery deal sample.

START_MODULE_CONTRACT
PURPOSE: Compare a fresh public pack price only with distinct prior observations of the same quote.
SCOPE: The existing history opt-in and retention settings; a separate SQLite table, never a legacy
       price or watch row. Store only opaque scope keys, price roles, integer kopecks and UTC clocks.
DEPENDS: mcp_core.grocery_location, grocery_watch, price_history; compare_connector.deal_models, identity,
         promotion_rules, unit_price; stdlib asyncio, datetime, hashlib, json, os, pathlib, sqlite3.
LINKS: M-COMPARE-DEAL-HISTORY; R-COMPARE-GROCERY-DEALS.history; R-PRICE-HISTORY.opt-in-storage;
       R-PRICE-HISTORY.analysis; R-NO-FABRICATION; R-OFFER-FRESHNESS.observation; R-COMPARE-BASKET.store.
END_MODULE_CONTRACT
START_MODULE_MAP
  _snapshot: Bind an uncached receipt to an observed branch and exact fixed-pack identity.
  _prepare / _prior: Check ownership and validate only the dedicated table, never unscoped legacy evidence.
  _exchange: Read prior days before recording any current observations in one bounded transaction.
  deal_history: Resolve consent before touching disk; run the batch without blocking marketplace tasks.
END_MODULE_MAP
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sqlite3
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from mcp_core.grocery_location import GROCERY_CAPABILITIES, LocationEvidence, store_token
from mcp_core.grocery_watch import Observation
from mcp_core.price_history import (
    DEFAULT_MAX_AGE_DAYS,
    DEFAULT_MAX_ROWS,
    DEFAULT_WINDOW_DAYS,
    PriceHistoryAnalysis,
    _parse_bounded_int_env,
    analyze_price_history,
    resolve_history_db_path,
)

from compare_connector.deal_models import DealCandidate
from compare_connector.identity import match_product_identity, normalize_gtin
from compare_connector.promotion_rules import kopecks
from compare_connector.unit_price import UnitName


# START_BLOCK_SCOPE
@dataclass(frozen=True, slots=True)
class _Snapshot:
    owner: int  # Candidate reference for this in-memory batch only, not a database identity.
    scope: str
    at: datetime
    price: int
    old: float | None
    restricted: tuple[tuple[str, int], ...]


def _stamp(at: datetime) -> str:
    return at.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _branch(c: DealCandidate) -> bool:
    o, loc = c.offer, c.location
    if not isinstance(loc, LocationEvidence) or loc.status != "observed" or loc.price_scope != "store":
        return False
    if not o.store_key or store_token(o.source, o.store_key) != o.store_key or o.store_key not in loc.store_keys:
        return False
    if loc.capability != GROCERY_CAPABILITIES.get(o.source) or loc.omitted_stores:
        return False
    # Auchan's merchant selector and stock node use different namespaces. Neither is the other.
    if loc.selected_id and o.source != "auchan" and loc.selected_id != o.store_key:
        return False
    return not loc.region or loc.region == c.region


def _identity(c: DealCandidate, unit: UnitName, quantity: float, at: datetime) -> str | None:
    o = c.offer
    if c.location is None or o.freshness is None:
        return None
    evidence = o.evidence
    identities = [o.identity]
    if evidence:
        if (evidence.source and evidence.source != o.source) or (
            evidence.native_id and evidence.native_id != o.product_id
        ):
            return None
        if (
            evidence.currency != "rub"
            or "cache" in evidence.route.casefold()
            or evidence.availability not in ("", "in_stock")
        ):
            return None
        if match_product_identity(o.identity, evidence.identity).status == "mismatch":
            return None
        identities.append(evidence.identity)
    for identity in identities:
        if (identity.source and identity.source != o.source) or (
            identity.native_product_id and identity.native_product_id != o.product_id
        ):
            return None
        if identity.brand and o.brand and identity.brand.casefold() != o.brand.casefold():
            return None
        if identity.gtin and (
            not normalize_gtin(identity.gtin)
            or (c.gtin and normalize_gtin(identity.gtin).zfill(14) != c.gtin.zfill(14))
        ):
            return None
    # The watch identity already covers source, stock node, region, SKU, variant, full label, brand and pack.
    # Include the native channel and remaining variant context, but never persist this preimage.
    attributes = json.dumps(
        [
            o.freshness.data_origin,
            evidence.route if evidence else None,
            c.location.selected_id,
            o.seller,
            c.gtin,
            c.category or o.sale_terms.category,
            c.quote_unit,
            *[identity.model_dump(exclude_defaults=True) for identity in identities],
        ],
        sort_keys=True,
        ensure_ascii=False,
    )
    return Observation(
        source=o.source,
        store_key=o.store_key,
        region=c.region,
        product_id=o.product_id,
        variant_id=o.variant_id,
        title=o.title,
        brand=o.brand,
        variant_evidence=attributes,
        unit=unit,
        quantity=quantity,
        in_stock=True,
        price_rub=o.price_rub,
        observed_at=at,
    ).identity()


def _snapshot(
    c: DealCandidate,
    unit: UnitName,
    quantity: float,
    now: datetime,
    include_conditional: bool,
) -> _Snapshot | None:
    o, receipt = c.offer, c.offer.freshness
    price = kopecks(o.price_rub)
    if (
        not price
        or c.fresh is not True
        or o.in_stock is not True
        or o.currency != "rub"
        or not _branch(c)
        or o.sale_terms.basis != "pack"
        or o.price_kind not in (None, "", "regular")
        or o.price_native != o.price_rub
    ):
        return None
    if o.unit_price_rub is not None and (
        o.unit_price_unit != unit or o.price_rub is None or o.unit_price_rub != round(o.price_rub / quantity, 2)
    ):
        return None
    # Replaying a fresh cache entry is not another independent observation. An answer clock alone
    # proves nothing about the age or uniqueness of the native payload.
    if (
        not receipt
        or receipt.cache_hit is not False
        or receipt.data_origin in ("unknown", "cache")
        or receipt.fetched_at is None
        or receipt.cache_age_s
        or receipt.price_cache_age_s
        or receipt.stock_cache_age_s
    ):
        return None
    try:
        answered = datetime.fromisoformat(c.observed_at)
        if answered.tzinfo is None or not receipt.fetched_at <= answered <= now:
            return None
        source_at = receipt.price_observed_at or receipt.source_observed_at
        if source_at and source_at > answered:
            return None
        at = min(receipt.fetched_at, source_at or receipt.fetched_at).astimezone(UTC)
        scope = _identity(c, unit, quantity, at)
    except (ValueError, TypeError, OverflowError):
        return None
    if not scope:
        return None
    restricted = []
    if include_conditional:
        for term in c.terms:
            rate = kopecks(term.conditional_price_rub)
            if rate and rate < price:
                # Record only the quoted conditional rate, never whether this buyer qualifies.
                rule = term.model_dump_json(
                    exclude={"old_price_rub", "conditional_price_rub", "advertised_discount_pct"}
                )
                restricted.append((hashlib.sha256((scope + rule).encode()).hexdigest(), rate))
    return _Snapshot(id(c), scope, at, price, c.old_price_rub, tuple(restricted))


# END_BLOCK_SCOPE


# START_BLOCK_STORE
# First receipt per UTC day per independently scoped rate. Repeated searches do not add weight.
_TABLE = """CREATE TABLE grocery_deal_observations (
    scope TEXT NOT NULL, role TEXT NOT NULL CHECK(role IN ('ordinary', 'conditional')), day TEXT NOT NULL,
    observed_at TEXT NOT NULL, price_kopecks INTEGER NOT NULL CHECK(price_kopecks BETWEEN 1 AND 100000000000000),
    PRIMARY KEY (scope, role, day)
)"""
_ALLOWED_TABLES = {
    "price_observations",
    "price_watchlist",
    "price_watch_scan",
    "price_watch_pause",
    "price_watch_lease",
    "grocery_deal_observations",
}


def _prepare(db: sqlite3.Connection) -> None:
    """Claim no application id; legacy price/watch tables in this database belong to their own writers."""
    if db.execute("PRAGMA application_id").fetchone() != (0,):
        raise ValueError("unrelated database")
    tables = dict(db.execute("SELECT name, sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"))
    if not tables.keys() <= _ALLOWED_TABLES:
        raise ValueError("unrelated tables")
    if "grocery_deal_observations" not in tables:
        db.execute(_TABLE)
        db.execute("CREATE INDEX grocery_deal_time ON grocery_deal_observations(observed_at)")
    elif (
        tables["grocery_deal_observations"] != _TABLE
        or db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='trigger' AND tbl_name='grocery_deal_observations'"
        ).fetchone()
    ):
        raise ValueError("incompatible observation table")


def _prior(db: sqlite3.Connection, point: _Snapshot, since: str) -> PriceHistoryAnalysis | None:
    cutoff = max(since, _stamp(point.at - timedelta(days=DEFAULT_WINDOW_DAYS)))
    today = _stamp(point.at)[:10]
    prior = []
    for day, stamp, amount in db.execute(
        "SELECT day, observed_at, price_kopecks FROM grocery_deal_observations "
        "WHERE scope=? AND role='ordinary' AND day<? AND observed_at>=? ORDER BY day LIMIT ?",
        (point.scope, today, cutoff, DEFAULT_WINDOW_DAYS + 1),
    ):
        if (
            type(amount) is not int
            or not 0 < amount <= 10**14
            or not isinstance(stamp, str)
            or day != stamp[:10]
            or not cutoff <= stamp
            or day >= today
        ):
            raise ValueError("invalid local observation")
        at = datetime.fromisoformat(stamp)
        if at.tzinfo is None or _stamp(at) != stamp:
            raise ValueError("invalid local timestamp")
        prior.append({"observed_at": stamp, "price_rub": amount / 100, "price_kind": "regular", "currency": "rub"})
    if len(prior) < 3:
        return None
    return analyze_price_history(prior, point.price / 100, point.old, as_of=point.at)


def _exchange(target: Path, rows: list[_Snapshot], now: datetime) -> dict[int, PriceHistoryAnalysis]:
    days = _parse_bounded_int_env(
        os.environ, "MCP_PRICE_HISTORY_MAX_DAYS", default=DEFAULT_MAX_AGE_DAYS, low=1, high=3650
    )
    limit = _parse_bounded_int_env(
        os.environ, "MCP_PRICE_HISTORY_MAX_ROWS", default=DEFAULT_MAX_ROWS, low=100, high=500_000
    )
    since = _stamp(now - timedelta(days=days))
    if str(target).startswith(("//", "\\\\", "file:")) or target.is_symlink():
        raise ValueError("local file required")
    target.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    created = False
    try:
        target.touch(mode=0o600, exist_ok=False)
        created = True
    except FileExistsError:
        if not target.is_file():
            raise ValueError("local file required") from None
    uri = target.absolute().as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True, timeout=1.0)) as db, db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 65536)
        if created:  # Do not change a pre-existing store's journal settings.
            db.execute("PRAGMA journal_mode=WAL")
        db.execute("BEGIN IMMEDIATE")
        _prepare(db)
        analyses = {}
        pending = []
        for row in rows:
            if baseline := _prior(db, row, since):
                analyses[row.owner] = baseline
            stamp = _stamp(row.at)
            pending.append((row.scope, "ordinary", stamp[:10], stamp, row.price))
            pending.extend((key, "conditional", stamp[:10], stamp, amount) for key, amount in row.restricted)
        db.executemany(
            "INSERT INTO grocery_deal_observations(scope,role,day,observed_at,price_kopecks) VALUES (?,?,?,?,?) "
            "ON CONFLICT(scope,role,day) DO NOTHING",
            pending,
        )
        db.execute(
            "DELETE FROM grocery_deal_observations WHERE observed_at < ? OR rowid IN "
            "(SELECT rowid FROM grocery_deal_observations ORDER BY observed_at DESC, rowid DESC LIMIT -1 OFFSET ?)",
            (since, limit),
        )
    return analyses


# START_CONTRACT: deal_history
# PURPOSE: Use only eligible quotes from a complete bounded sample, not history keyed merely by marketplace SKU.
# INPUTS: Checkout candidates, canonical pack evidence, evaluation instant and conditional-quote opt-in.
# OUTPUTS: Analyses by in-memory candidate reference; no data on thin history or opt-out.
# SIDE_EFFECTS: One local transaction only with price-history consent and applicable evidence. No upstream calls.
# END_CONTRACT: deal_history
async def deal_history(
    inputs: Sequence[tuple[DealCandidate, UnitName, float]],
    *,
    now: datetime,
    include_conditional: bool,
) -> dict[int, PriceHistoryAnalysis]:
    target = resolve_history_db_path()
    if target is None:
        return {}
    rows = [point for c, unit, quantity in inputs if (point := _snapshot(c, unit, quantity, now, include_conditional))]
    # Two unequal public rates for a single checkout/SKU in this answer make that baseline ambiguous.
    prices: dict[str, int] = {}
    conflicts = {r.scope for r in rows if prices.setdefault(r.scope, r.price) != r.price}
    rows = [r for r in rows if r.scope not in conflicts]
    if not rows:
        return {}
    return await asyncio.to_thread(_exchange, target, rows, now)


# END_BLOCK_STORE
