#!/usr/bin/env python3
"""On-demand marketplace matrix; dispatched by live_check.py, never scheduled.

START_MODULE_CONTRACT
PURPOSE: Probe fixed listings and their first cards through the shared call path and ledger.
SCOPE: Sequential guarded calls, catalogue states including partial listing drift, like-for-like same-id RUB deltas,
       whitelisted local history, first-three audit ids, measured-cost planning and previous-release stdout diff;
       no publishing.
DEPENDS: live_check._call_tool,_quiet_diagnostics; live_budget; mcp_core errors,sources,resilience,version;
         Git; stdlib asyncio,datetime,json,os,re,stat,subprocess,time,pathlib,urllib.parse.
LINKS: M-LIVE-MATRIX, R-LIVE-MATRIX, R-LIVE-MATRIX.whitelist, R-LIVE-MATRIX.guard, R-LIVE-PAUSE,
       R-LIVE-MATRIX.delta, R-LIVE-MATRIX.probes, R-LIVE-MATRIX.snapshot.
KEYWORDS: readable siblings, structural warning, native currency, cash discount, range minimum, weighed pack, release regression.
START_MODULE_MAP
  _commit              full clean revision and local file stamps, never serialized together
  load_cases           read the data-driven fixed-query/tool/response-field registry
  ledger_group / comparison_answers  bind per-marketplace outcomes to the same request groups as probes
  select_cases         validate --only/--skip without importing connectors
  _attempted_probe     filter skips and invalid historical error codes
  _expected_cost       measured cost plus an unbooked attempt on interruption, otherwise seed or one
  _card_plan           remove costliest sources' cards until the expected plan fits
  _probe               re-read the ledger before and after the shared tool call
  _place_unconfirmed   distinguish an echoed routing token from observed store identity
  _listing_shape_drift  distinguish structural damage from informational notes on a priced page
  _same_metro_terms    require comparable stores and reported checkout quantities for deltas, not health
  _delta               compare matched integer RUB prices on the same basis only when neither native quote contradicts RUB
  _diff_waves          single previous-release commit or one same-commit fallback run
  _measured            exclude skipped probes and untested cards from the diff
  _print_diff          latest measured pair or listing failure per source across bounded waves
  run                  sequential probes, safe rows, LF append and audit ids
END_MODULE_MAP
END_MODULE_CONTRACT
"""

from __future__ import annotations

import asyncio
import datetime as dt
import http.client
import json
import os
import re
import stat
import subprocess
import time
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import urlsplit

import live_budget

REPO_ROOT = Path(__file__).resolve().parent.parent
AUDIT_CASES_PATH = REPO_ROOT / "scripts" / "audit_cases.json"
PLAN_LIMIT = 36
SOURCE_LIMIT = 7
# A cache hit (or a ledger that counted navigation alone) is not a cold-call estimate.
_LOAD_AND_FETCH = {
    (source, kind) for source in ("av", "dixy", "goldapple", "petrovich") for kind in ("listing", "card")
} | {("yandex_eda", "card")}
SEED_COSTS = {**dict.fromkeys(_LOAD_AND_FETCH, 2), ("ozon", "listing"): 3}
BOUND_INPUTS = ("article", "card_handle")

# START_BLOCK_CASES_AND_STATES
# The catalogue served by marketplace://errors is mcp_core.errors.ErrorCode.
# Unknown/new codes stay inconclusive; the coverage test demands an explicit decision.
ERROR_STATES = {
    "auth_missing": "inconclusive",
    "rate_limited": "refused",
    "timeout": "inconclusive",
    "transport_down": "inconclusive",
    "parser_drift": "drift",
    "bad_request": "inconclusive",
    "permission_denied": "refused",
    "challenge_required": "needs_human",
    "not_found": "inconclusive",
}
STATES = frozenset({"healthy", "drift", "needs_human", "refused", "inconclusive"})
# Probes that sent nothing: over the plan's budget, or the marketplace's own pause still runs.
SKIPPED = frozenset({"budget_skipped", "retry_after_skipped"})


def load_cases() -> dict[str, Any]:
    data = json.loads(AUDIT_CASES_PATH.read_text(encoding="utf-8"))
    from mcp_core.sources import SOURCES

    expected = {spec.name for spec in SOURCES if spec.kind == "marketplace"}
    cases = data.get("fixed_queries") if isinstance(data, dict) else None
    if not isinstance(cases, dict) or set(cases) != expected:
        raise ValueError("invalid fixed-query registry")
    return cases


def ledger_group(source: str, case: dict[str, Any]) -> str:
    """A comparison uses source names; request bookings can use another group name."""
    return case.get("ledger_source", source)


def comparison_answers(payload: Any) -> list[tuple[str, dict[str, Any]]]:
    """Adapt SourceOutcome.error_code to the single-site envelope without changing the reply."""
    rows = payload.get("source_outcomes") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return []
    answers = []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(source := row.get("source"), str) or not source:
            continue
        code = row.get("error_code")
        if row.get("error") is None and isinstance(code, str) and code in ERROR_STATES:
            row = {**row, "error": code}
        answers.append((source, row))
    return answers


def select_cases(argv: list[str]) -> dict[str, Any]:
    from mcp_core.sources import ALIASES

    cases = load_cases()
    selections: dict[str, set[str]] = {}
    if len(argv) % 2:
        raise ValueError("invalid matrix options")
    for option, value in zip(argv[::2], argv[1::2], strict=True):
        if option not in {"--only", "--skip"} or option in selections:
            raise ValueError("invalid matrix options")
        names = [part.strip() for part in value.split(",")]
        canonical = {ALIASES.get(name, name) for name in names}
        if not all(names) or not canonical <= cases.keys():
            raise ValueError("unknown matrix source")
        selections[option] = canonical
    chosen = selections.get("--only", set(cases)) - selections.get("--skip", set())
    if not chosen:
        raise ValueError("empty matrix selection")
    return {source: case for source, case in cases.items() if source in chosen}


def _error_code(value: Any) -> str | None:
    if not isinstance(value, dict):
        return "unknown_error"
    code = value.get("error")
    if code is None and value.get("status") != "error":
        return None
    return code if isinstance(code, str) and code in ERROR_STATES else "unknown_error"


def _objects(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, dict):
        return [value]
    if isinstance(value, list):
        return [item for item in value if isinstance(item, dict)]
    return []


def _items(value: Any, case: dict[str, Any], kind: str) -> list[dict[str, Any]]:
    if not isinstance(value, dict):
        return []
    field = case.get("items_field", "items") if kind == "listing" else case.get("card_items_field")
    return _objects(value.get(field)) if field else [value]


def _price(item: dict[str, Any], field: str) -> float | None:
    from mcp_core.resilience import coerce_price

    price = coerce_price(item.get(field))
    return price if price is not None and price > 0 else None


# END_BLOCK_CASES_AND_STATES
# START_BLOCK_METADATA_AND_HISTORY


VERSION_PATTERN = r"[0-9]+\.[0-9]+\.[0-9]+(?:[-+.][0-9A-Za-z.-]+)?"
COMMIT_PATTERN = r"[0-9a-fA-F]{4,64}"


def _utc() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _package_version() -> str:
    from mcp_core import __version__

    return __version__ if re.fullmatch(VERSION_PATTERN, __version__) else "unknown"


class Snapshot(NamedTuple):
    """Local identity only. Never serialize paths or file observations into a history row."""

    revision: str
    files: tuple[tuple[bytes, int, int, int], ...]


def _git(*args: str) -> bytes:
    return subprocess.run(
        ["git", "--no-optional-locks", *args], cwd=REPO_ROOT, capture_output=True, timeout=5, check=True
    ).stdout


def _commit() -> Snapshot | None:
    """No revision claim for a dirty, partial, unreadable or changing checkout."""
    try:
        status = _git(
            "status",
            "--porcelain=v2",
            "--branch",
            "--no-ahead-behind",
            "--untracked-files=normal",
            "--ignore-submodules=none",
        ).splitlines()
        if not status or any(not line.startswith(b"# ") for line in status):
            return None
        match = re.fullmatch(rb"# branch[.]oid ([0-9a-f]{40}|[0-9a-f]{64})", status[0])
        if not match:
            return None
        # A parser can change and be put back between calls: a second clean status alone misses it.
        files = []
        for record in _git("ls-files", "-v", "-z").split(b"\0"):
            if not record:
                continue
            if not record.startswith(b"H "):  # Includes skip-worktree and assume-unchanged.
                return None
            path = record[2:]
            info = (REPO_ROOT / os.fsdecode(path)).lstat()
            if not stat.S_ISREG(info.st_mode):
                return None
            files.append((path, info.st_ino, info.st_size, info.st_mtime_ns))
        return Snapshot(match[1].decode("ascii"), tuple(files)) if files else None
    except (OSError, subprocess.SubprocessError):
        return None


async def _chrome_major() -> int | None:
    from mcp_core.transport import chrome_cdp

    if not chrome_cdp.CDP_IS_LOOPBACK:
        return None
    try:
        # This local version read neither navigates nor autostarts nor books a request.
        info = await asyncio.to_thread(chrome_cdp._cdp_http_json, "/json/version", timeout_s=2.0)
    except (OSError, ValueError, http.client.HTTPException):
        return None
    browser = info.get("Browser") if isinstance(info, dict) else None
    match = re.fullmatch(r"(?:Headless)?Chrome/([0-9]+)(?:\.[0-9]+)*", browser) if isinstance(browser, str) else None
    return int(match[1]) if match else None


def _history(root: Path | None = None) -> list[dict[str, Any]]:
    path = (REPO_ROOT if root is None else root) / ".live-history.jsonl"
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            row = json.loads(line)
            if isinstance(row, dict):
                rows.append(row)
    return rows


def _attempted_probe(probe: Any) -> bool:
    if not isinstance(probe, dict):
        return False
    code = probe.get("error_code")
    return code is None or (isinstance(code, str) and code not in SKIPPED)


def _planned_cost(source: str, kind: str, measured: int) -> int:
    return max(2, measured) if (source, kind) in _LOAD_AND_FETCH else measured


def _expected_cost(history: list[dict[str, Any]], source: str, kind: str) -> int:
    for row in reversed(history):
        probe = row.get(kind)
        if row.get("source") != source or not _attempted_probe(probe):
            continue
        requests = probe.get("requests")
        if type(requests) is int and requests >= 0:
            # Count the refused hop in the forecast, never in the ledger or historical spend.
            return _planned_cost(source, kind, requests + int(probe.get("error_code") == "budget_interrupted"))
    return SEED_COSTS.get((source, kind), 1)


def _card_plan(cases: dict[str, Any], history: list[dict[str, Any]]) -> set[str]:
    costs = {
        source: (_expected_cost(history, source, "listing"), _expected_cost(history, source, "card"))
        for source in cases
    }
    total = sum(sum(pair) for pair in costs.values())
    cards = set(cases)
    for source in sorted(cases, key=lambda name: sum(costs[name]), reverse=True):
        if total <= PLAN_LIMIT:
            break
        cards.remove(source)
        total -= costs[source][1]
        print(f"{source}: dropped card probe; expected requests {total}")
    return cards


def _identity_fields(source: str, case: dict[str, Any]) -> tuple[str, ...]:
    # Only the fields shared by the listing and the card can establish the same offer.
    fields = {"metro": ("article",), "yandex_eda": ("place_slug",), "magnit": ("store_code",)}
    return fields.get(source, tuple(case.get("identity_fields", [])))


def _has_warning(meta: Any, prefix: str) -> bool:
    warnings = meta.get("warnings") if isinstance(meta, dict) else None
    return isinstance(warnings, list) and any(isinstance(note, str) and note.startswith(prefix) for note in warnings)


def _place_unconfirmed(source: str, result: Any) -> bool:
    """A Yandex Eda routing token is not an observed store, even when both responses echo it."""
    if source != "yandex_eda" or not isinstance(result, dict):
        return False
    return _has_warning(result.get("_meta"), "info:place_unconfirmed:")


def _listing_shape_drift(result: dict[str, Any]) -> bool:
    """A priced sibling does not repair a structurally incomplete listing."""
    meta = result.get("_meta")
    return isinstance(meta, dict) and meta.get("healthy") is False and _has_warning(meta, "shape_drift:")


def _listing_ids(source: str, case: dict[str, Any], result: Any) -> dict[str, list[Any]]:
    """A returned list replaces the old selection, including its native bindings, even if empty."""
    if not isinstance(result, dict) or not isinstance(result.get(case.get("items_field", "items")), list):
        return {}
    items = [] if _place_unconfirmed(source, result) else _items(result, case, "listing")
    return _audit_ids(source, case, items)


def _audit_ids(source: str, case: dict[str, Any], items: list[dict[str, Any]]) -> dict[str, list[Any]]:
    """Keep identifiers separate from native card arguments. Never persist listing URLs."""
    selected = [(key, item) for item in items[:3] if (key := _id(item, case["item_id_field"])) is not None]
    saved: dict[str, list[Any]] = {source: [key for key, _ in selected]}
    field = case.get("card_input_field")
    if field in BOUND_INPUTS:
        saved[source + ":card"] = [[key, ref] for key, item in selected if (ref := _id(item, field)) is not None]
    for name in _identity_fields(source, case):
        if name != field:
            saved[f"{source}:{name}"] = [[key, _id(item, name)] for key, item in selected]
    return saved


def _save_ids(ids: dict[str, list[Any]], run_id: str) -> None:
    if not ids:
        return
    path = REPO_ROOT / ".live-ids.json"
    previous = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    data = previous if isinstance(previous, dict) else {}
    data.update(ids)
    data["run_id"] = run_id
    with path.open("w", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(data, ensure_ascii=False) + "\n")


def _diff_waves(earlier: list[dict[str, Any]], version: str, commit: str | None) -> dict[str, list[dict[str, Any]]]:
    """Pin one previous release and commit before looking up any source. Never stitch different builds."""
    anchor = next((row for row in reversed(earlier) if row.get("package_version") != version), earlier[-1])
    release, revision = anchor.get("package_version"), anchor.get("commit")
    if not isinstance(release, str) or not re.fullmatch(VERSION_PATTERN, release):
        return {}
    if not isinstance(revision, str) or not re.fullmatch(COMMIT_PATTERN, revision):
        return {}
    if release == version and revision != commit:
        return {}

    waves: dict[str, list[dict[str, Any]]] = {}
    for row in earlier:
        if row.get("package_version") != release or row.get("commit") != revision:
            continue
        # Without an earlier release the existing fallback is a single run, not release evidence.
        if release == version and row["run_id"] != anchor["run_id"]:
            continue
        source = row.get("source")
        if isinstance(source, str):
            waves.setdefault(source, []).append(row)
    return waves


def _measured(row: dict[str, Any]) -> bool:
    """A listing failure stands on its own; a healthy listing needs a measured first card."""
    listing = row.get("listing")
    if not isinstance(listing, dict) or not _attempted_probe(listing):
        return False
    items, priced = listing.get("items"), listing.get("priced")
    if type(items) is not int or type(priced) is not int or not 0 <= priced <= items:
        return False
    probe = listing
    if listing.get("state") == "healthy":
        card = row.get("card")
        if priced == 0 or not isinstance(card, dict) or not _attempted_probe(card):
            return False
        probe = card
        priced = probe.get("priced")
        if type(priced) is not int or priced < 0:
            return False
    state = row.get("state")
    return (
        isinstance(state, str)
        and state in STATES
        and state == probe.get("state")
        and (state != "healthy" or priced > 0)
    )


def _print_diff(history: list[dict[str, Any]], rows: list[dict[str, Any]], version: str, run_id: str) -> None:
    earlier = [row for row in history if isinstance(row.get("run_id"), str) and row["run_id"] < run_id]
    if not earlier:
        print("diff: no previous run")
    baseline = _diff_waves(earlier, version, rows[0].get("commit")) if earlier and rows else {}
    for row in rows:
        source = row["source"]
        if not _measured(row) or row.get("commit") is None or version == "unknown":
            print(f"diff {source}: incomplete current evidence")
            continue
        if not earlier:
            continue
        waves = baseline.get(source, [])
        old = next((candidate for candidate in reversed(waves) if _measured(candidate)), None)
        if old is None:
            print(f"diff {source}: incomplete previous evidence (no matching measured row)")
            continue
        note = "; later attempt incomplete" if old is not waves[-1] else ""
        if old["package_version"] == version:
            note = "; same-commit run, not a previous release"
        items, priced = old["listing"]["items"], old["listing"]["priced"]
        print(
            f"diff {source}: state {old['state']} → {row['state']}; "
            f"items {items} → {row['listing']['items']}; priced {priced} → {row['listing']['priced']}{note}"
        )


# END_BLOCK_METADATA_AND_HISTORY
# START_BLOCK_GUARDED_PROBES


def _counts(budget: live_budget.Budget, group: str) -> tuple[int, int]:
    entries = budget.ledger.load()
    return len(entries), sum(entry.get("group") == group for entry in entries)


def _caused_by_budget_exhausted(exc: BaseException) -> bool:
    """Walk the active exception chain for a direct BudgetExhausted (never PauseActive)."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        nxt = current.__cause__ if current.__suppress_context__ else current.__context__
        if type(nxt) is live_budget.BudgetExhausted:
            return True
        current = nxt
    return False


async def _probe(
    source: str,
    case: dict[str, Any],
    kind: str,
    kwargs: dict[str, Any],
    budget: live_budget.Budget,
    history: list[dict[str, Any]],
) -> tuple[dict[str, Any], Any, bool]:
    """R-LIVE-MATRIX.guard: forecast before calling, measure only from ledger deltas."""
    from live_check import _call_tool, _quiet_diagnostics

    group = ledger_group(source, case)
    total, before = _counts(budget, group)
    expected = _expected_cost(history, source, kind)
    total_blocked = total + expected > min(PLAN_LIMIT, budget.total)
    source_blocked = before + expected > min(SOURCE_LIMIT, budget.per_source)
    probe = {"state": "inconclusive", "error_code": "budget_skipped", "priced": 0, "latency_s": 0.0, "requests": 0}
    if kind == "listing":
        probe["items"] = 0
    if total_blocked or source_blocked:
        return probe, None, total_blocked
    pause = budget.pause(group)
    if pause is not None:
        # R-LIVE-PAUSE: the site asked for a pause; asking again early is a breach, not a probe.
        probe["error_code"] = "retry_after_skipped"
        print(f"{source}: paused by the marketplace until {pause.get('until_utc')} UTC; {kind} probe skipped")
        return probe, None, False
    started = time.monotonic()
    result: Any = None
    code: str | None = None
    refused_before = len(budget.refused)
    budget_stop = False
    # Connector/budget diagnostics can contain addresses, titles, paths and messages.
    # They must never bypass the matrix whitelist, including on a caught exception.
    with _quiet_diagnostics():
        try:
            result = await _call_tool(case["module"], case[kind]["tool"], kwargs)
            code = _error_code(result)
            if code is None and _place_unconfirmed(source, result):
                code = "place_unconfirmed"
            elif code is None and kind == "listing" and _listing_shape_drift(result):
                code = "parser_drift"
        except live_budget.PauseActive:
            code = "retry_after_skipped"
        except live_budget.BudgetExhausted:
            code = "budget_skipped"
            budget_stop = True
        except TimeoutError:
            code = "timeout"
        except Exception as exc:
            raw_code = getattr(exc, "code", None)
            if isinstance(raw_code, str) and raw_code in ERROR_STATES:
                code = raw_code
            else:
                try:
                    code = _error_code(json.loads(str(exc)))
                except (ValueError, TypeError):
                    code = "unknown_error"
            # Connectors can wrap the cap as transport_down. Walk the active chain
            # without mining messages, following suppressed causes, or confusing pauses.
            budget_stop = code == "transport_down" and _caused_by_budget_exhausted(exc)
    _, after = _counts(budget, group)
    if budget_stop and after > before and group in budget.refused[refused_before:]:
        # This is a measured attempt, not a skip or evidence of the site's first response.
        code = "budget_interrupted"
    items = _items(result, case, kind)
    field = case.get(f"{kind}_price_field", "price_rub")
    priced = sum(_price(item, field) is not None for item in items)
    probe.update(
        state=ERROR_STATES.get(code, "inconclusive") if code else "healthy" if priced else "drift",
        error_code=code,
        priced=priced,
        latency_s=round(time.monotonic() - started, 6),
        requests=after - before,
    )
    if kind == "listing":
        probe["items"] = len(items)
    return probe, result, False


def _id(item: dict[str, Any], field: str) -> str | int | None:
    value = item.get(field)
    return value if (type(value) is int and value > 0) or (isinstance(value, str) and value.strip()) else None


def _same_id(expected: Any, observed: Any, *, ozon_url: bool = False) -> bool:
    if expected is None or observed is None:
        return False
    if not ozon_url:
        return str(expected) == str(observed)
    # Only Ozon reports its SKU as a canonical product URL. Seller, category and
    # review paths can contain the same digits without identifying the same item.
    if not isinstance(observed, str) or not re.fullmatch(r"[1-9][0-9]{0,18}", str(expected)):
        return False
    try:
        parts = urlsplit(observed)
    except ValueError:
        return False
    return bool(
        parts.scheme == "https"
        and parts.netloc == "www.ozon.ru"
        and re.fullmatch(rf"/product/(?:[^/]*-)?{expected}/?", parts.path)
    )


def _matches_card(source: str, case: dict[str, Any], first: dict[str, Any], item: dict[str, Any]) -> bool:
    return _same_id(
        _id(first, case["item_id_field"]), _id(item, case["card_id_field"]), ozon_url=source == "ozon"
    ) and all(_same_id(_id(first, name), _id(item, name)) for name in _identity_fields(source, case))


def _rub_price(item: dict[str, Any], field: str) -> float | None:
    """A native quote can contradict a RUB source even when its field is named price_rub."""
    if "currency" in item:
        currency = item["currency"]
        if not isinstance(currency, str) or currency.strip().upper() not in {"RUB", "RUR"}:
            return None
    return _price(item, field)


def _same_metro_terms(listing: dict[str, Any], first: dict[str, Any], card: dict[str, Any]) -> bool:
    """Compare checkout quantities, never substitute a normalized price or derive a missing size."""
    # Public store_id is the requested store. store_quote_warnings lists conflicting stock rows in
    # one-based order; a conflict on row 10, for example, says nothing about the first quote.
    first_conflict = "store_mismatch: metro prices in native row(s) 1"
    if _has_warning(card.get("meta"), "store_mismatch:") or any(
        _has_warning(listing.get("meta"), first_conflict + end) for end in (",", " ")
    ):
        return False
    store, other = listing.get("store_id"), card.get("store_id")
    same_store = type(store) is int and type(other) is int and store > 0 and store == other
    labels = ("price_unit", "unit", "unit_price_basis")
    measures = ("pack_size", "weight_g", "volume_ml")
    if all(row.get(key) in (None, "") for row in (first, card) for key in labels + measures):
        # Plain quotes without terms remain comparable unless the store evidence conflicts or is partial.
        return same_store or (store is None and other is None)

    basis = first.get("price_unit")
    if not same_store or basis not in ("per_item", "per_pack", "per_kg"):
        return False
    for key in labels:
        value = first.get(key, "")
        if not isinstance(value, str) or value != card.get(key, ""):
            return False
    for key in measures:
        left, right = first.get(key), card.get(key)
        if left != right:
            return False
        if left is not None and any(type(n) not in (int, float) or not 0 < n < float("inf") for n in (left, right)):
            return False
    return basis != "per_pack" or first.get("pack_size") is not None or first.get("weight_g") is not None


def _delta(case: dict[str, Any], listing: Any, card: Any) -> dict[str, int] | None:
    from mcp_core.sources import BY_NAME

    # A foreign source stays foreign, even if a result carries a RUB-looking field (Taobao remains CNY).
    source = next((name for name, spec in BY_NAME.items() if spec.module == case["module"]), None)
    if source is None or BY_NAME[source].currency != "rub":
        return None
    if _place_unconfirmed(source, listing) or _place_unconfirmed(source, card):
        return None
    listed = _items(listing, case, "listing")
    if not listed:
        return None
    first = listed[0]
    # A regular or concrete offer can establish card health, but cannot replace a missing cash or minimum quote.
    listing_field = case.get("delta_price_field", case.get("listing_price_field", "price_rub"))
    card_field = case.get("delta_price_field", case.get("card_price_field", "price_rub"))
    for item in _items(card, case, "card"):
        if not _matches_card(source, case, first, item):
            continue
        if source == "metro" and not _same_metro_terms(listing, first, item):
            continue
        left = _rub_price(first, listing_field)
        right = _rub_price(item, card_field)
        if left is not None and right is not None and left.is_integer() and right.is_integer() and left != right:
            return {"listing_rub": int(left), "card_rub": int(right)}
    return None


# END_BLOCK_GUARDED_PROBES
# START_BLOCK_RUN


async def run(argv: list[str], budget: live_budget.Budget, snapshot: Snapshot | None = None) -> int:
    """Build explicit whitelist rows; never serialize a raw tool response or error.

    START_CONTRACT: run
    PURPOSE: Run the selected matrix with guarded sequential listing/first-card probes.
    INPUTS: Validated selection options and the already installed shared request budget.
    OUTPUTS: Exit 0 for recorded states, 3 for whole-run budget refusal, 4 from caller on setup/usage failure.
    SIDE_EFFECTS: Shared calls and ledger, append-only LF history, audit ids, whitelisted stdout.
    END_CONTRACT
    """
    cases = select_cases(argv)
    run_id = _utc()
    history = _history()
    cards = _card_plan(cases, history)
    version, chrome = _package_version(), await _chrome_major()
    if snapshot is not None and _commit() != snapshot:
        snapshot = None
    rows: list[dict[str, Any]] = []
    ids: dict[str, list[Any]] = {}
    attempted = False
    total_refused = False
    for source, case in cases.items():
        listing, result, blocked = await _probe(source, case, "listing", case["listing"]["kwargs"], budget, history)
        if snapshot is not None and _commit() != snapshot:
            snapshot = None
        attempted |= listing["error_code"] not in SKIPPED
        total_refused |= blocked
        items = _items(result, case, "listing")
        # A partial listing still refreshes its readable ids; a returned tool error does not.
        if _error_code(result) is None:
            ids.update(_listing_ids(source, case, result))
        if listing["error_code"] == "place_unconfirmed":
            items = []  # Clear stale bindings above, but never follow a guessed handle.
        card = None
        card_result = None
        item_id = _id(items[0], case["item_id_field"]) if items else None
        input_field = case.get("card_input_field")
        native = _id(items[0], input_field) if items and input_field else None
        if input_field in BOUND_INPUTS and native is None:
            item_id = None
        if source in cards and item_id is not None and listing["state"] != "needs_human":
            argument = case["card"]["id_argument"]
            # Connector direct functions take string IDs, except WB's typed batch.
            value: Any = [int(item_id)] if case["card"].get("id_many") else str(item_id)
            # An accepted native URL can retain host identity (Taobao vs Tmall)
            # while audit ids and delta matching still use the first item's id.
            if native is not None:
                value = native
            card, card_result, _ = await _probe(source, case, "card", {argument: value}, budget, history)
            if input_field in BOUND_INPUTS and card["state"] == "healthy":
                returned = _items(card_result, case, "card")
                if len(returned) != 1 or not _matches_card(source, case, items[0], returned[0]):
                    card.update(state="drift", error_code="parser_drift")
                    card_result = None
        state, error_code = listing["state"], listing["error_code"]
        if state == "healthy" and card is not None:
            state, error_code = card["state"], card["error_code"]
        elif state == "healthy" and source not in cards:
            state, error_code = "inconclusive", "card_not_planned"
        elif state == "healthy" and item_id is None:
            state, error_code = "inconclusive", "missing_item_id"
        if card is not None and snapshot is not None and _commit() != snapshot:
            snapshot = None
        row = {
            "run_id": run_id,
            "utc": _utc(),
            "source": source,
            "state": state,
            "error_code": error_code,
            "listing": listing,
            "card": card,
            "listing_card_delta": _delta(case, result, card_result),
            "package_version": version,
            "commit": snapshot.revision if snapshot is not None else None,
            "chrome_major": chrome,
        }
        rows.append(row)
        with (REPO_ROOT / ".live-history.jsonl").open("a", encoding="utf-8", newline="\n") as stream:
            stream.write(json.dumps(row, ensure_ascii=False) + "\n")
        delta_note = "; price_delta=yes" if row["listing_card_delta"] is not None else ""
        print(
            f"{source}: {state}; error_code {error_code}; items {listing['items']}; priced {listing['priced']}{delta_note}"
        )
    _save_ids(ids, run_id)
    _print_diff(history, rows, version, run_id)
    return 3 if total_refused and not attempted else 0


# END_BLOCK_RUN
