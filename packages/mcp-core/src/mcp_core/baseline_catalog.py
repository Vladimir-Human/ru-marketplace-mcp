"""Strict, versioned, value-free baseline catalogue plus review-bound atomic replacement."""
# START_MODULE_CONTRACT
# PURPOSE: Keep golden evidence separate from observations; a read can never approve a change.
# SCOPE: Local packaged catalogue, version history, fail-closed validation and explicit per-source approval.
# DEPENDS: M-SOURCES,M-BASELINES; stdlib collections.abc,hashlib,json,os,pathlib,re,typing.
# LINKS: M-BASELINE-CATALOG; R-GOLDEN-BASELINES.update; R-GOLDEN-BASELINES.replay.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# load_catalog/read_candidates: Check registry, version, provenance, field vocabulary and typed evidence.
# render_catalog: One reproducible line per layer for localized reviews.
# diff_source: Explain only known paths and their effects.
# approval/update_source: Bind the exact proposed change to the inspected source revision.
# END_MODULE_MAP

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any

from mcp_core.baselines import FIELDS, REPUTATION, TYPES, compare_shapes, impact
from mcp_core.sources import SOURCES

CATALOG_PATH = Path(__file__).with_name("baseline_catalog.json")
SOURCE_NAMES = frozenset(s.name for s in SOURCES if s.selfcheck)
REASONS = ("parser-change", "capture-refresh", "new-endpoint")
_ROLES = frozenset(
    {
        "search",
        "card",
        "reviews",
        "prices",
        "details",
        "ids",
        "offers",
        "categories",
        "category_products",
        "article",
        "seller",
        "questions",
        "root_info",
    }
)
_DIGEST = re.compile("[0-9a-f]{64}")


# START_BLOCK_STRICT_READER
def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("duplicate catalogue key")
    return data


def _decode(raw: bytes) -> dict[str, Any]:
    if len(raw) > 4 * 1024 * 1024:
        raise ValueError("oversized catalogue")
    data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    if not isinstance(data, dict):
        raise ValueError("invalid catalogue")
    return data


def _field(path: str, tags: Any, *, layer: str) -> bool:
    if not isinstance(tags, str) or not 0 < len(path) <= 256:
        return False
    if layer == "seller" and path.startswith("seller."):
        return path.removeprefix("seller.") in REPUTATION and tags in {"number", "null", "null|number"}
    kinds = tags.split("|")
    if kinds != sorted(set(kinds)) or not set(kinds) <= TYPES:
        return False
    for i, part in enumerate(path.split(".")):
        token = part
        while token.endswith("[]"):
            token = token[:-2]
        if i == 0 and not token and part:
            continue
        if token not in FIELDS:
            return False
    return True


def _card_evidence(shape: dict[str, str]) -> bool:
    """A successful wrapper alone cannot attest to a parser binding.

    Standalone, batched and product-wrapped normalized cards all carry
    both a name and a money slot on the same object, even when unpriced.
    """
    for prefix in ("", "items[].", "product."):
        name = any(shape.get(prefix + k) in {"str", "null|str"} for k in ("name", "title"))
        price = any(
            shape.get(prefix + k) in {"number", "null", "null|number"}
            for k in ("price", "price_rub", "price_native", "price_cny", "min_price_rub")
        )
        if name and price:
            return True
    return False


def _check_evidence(row: dict[str, Any]) -> None:
    fixtures, layers = row.get("fixtures"), row.get("layers")
    if not isinstance(fixtures, dict) or not isinstance(layers, dict):
        raise ValueError("invalid evidence")
    for role, name in fixtures.items():
        if role not in _ROLES or not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9_-]+[.](?:html|json)", name):
            raise ValueError("invalid fixture name")
    for key, shape in layers.items():
        if (
            key not in {"probe.search", "probe.raw", "probe.card", "probe.raw_card"}
            and key.removeprefix("schema.") not in _ROLES
            and key.removeprefix("input.") not in _ROLES
        ):
            raise ValueError("invalid layer name")
        if not isinstance(shape, dict) or not shape or not all(_field(p, t, layer=key) for p, t in shape.items()):
            raise ValueError("invalid structural signature")
        if key == "seller" and not all(f"seller.{field}" in shape for field in REPUTATION):
            raise ValueError("invalid seller reputation evidence")
        if key in {"card", "probe.card", "schema.card"} and not _card_evidence(shape):
            raise ValueError("invalid card evidence")
    if "search" not in fixtures or not fixtures.keys() <= layers.keys():
        raise ValueError("missing fixture layer")
    if not any(p.startswith("items[].") for p in layers["search"]):
        raise ValueError("empty listing")
    if not (layers.keys() & {"probe.search", "probe.raw"}):
        raise ValueError("missing canary evidence")
    if "card" not in fixtures and "schema.card" not in layers:
        raise ValueError("missing card evidence")


def _check_revision(row: dict[str, Any]) -> None:
    version, history = row.get("version"), row.get("history")
    if type(version) is not int or not isinstance(history, list) or version != 1 + len(history):
        raise ValueError("invalid revision")
    for n, entry in enumerate(history, 1):
        if not isinstance(entry, dict) or set(entry) != {"version", "reason", "review"}:
            raise ValueError("invalid history")
        if type(entry["version"]) is not int or entry["version"] != n or entry["reason"] not in REASONS:
            raise ValueError("invalid history transition")
        if not isinstance(entry["review"], str) or not _DIGEST.fullmatch(entry["review"]):
            raise ValueError("invalid review identifier")


def load_catalog(*, creating: str | None = None) -> dict[str, Any]:
    """Never silently regenerate, or accept a catalogue with a missing source."""
    if CATALOG_PATH.is_symlink() or not CATALOG_PATH.is_file():
        raise ValueError("missing catalogue")
    data = _decode(CATALOG_PATH.read_bytes())
    if set(data) != {"format", "sources"} or type(data["format"]) is not int or data["format"] != 1:
        raise ValueError("unsupported format")
    rows = data["sources"]
    if not isinstance(rows, dict) or set(rows) - SOURCE_NAMES or SOURCE_NAMES - rows.keys() - {creating}:
        raise ValueError("registry mismatch")
    for row in rows.values():
        if not isinstance(row, dict) or set(row) != {"fixtures", "layers", "version", "history"}:
            raise ValueError("invalid source record")
        _check_revision(row)
        _check_evidence(row)
    return data


def read_candidates(raw: bytes, source: str | None) -> dict[str, Any]:
    rows = _decode(raw)
    if set(rows) != ({source} if source else SOURCE_NAMES) or not rows.keys() <= SOURCE_NAMES:
        raise ValueError("incomplete replay")
    for row in rows.values():
        if not isinstance(row, dict) or set(row) != {"fixtures", "layers"}:
            raise ValueError("invalid candidate")
        _check_evidence(row)
    return rows


# END_BLOCK_STRICT_READER
# START_BLOCK_REVIEW
def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def render_catalog(data: dict[str, Any]) -> str:
    """Readable source/layer boundaries without thousands of one-token lines."""
    blocks = []
    for name, row in sorted(data["sources"].items()):
        layers = ",\n".join(f"        {_json(key)}: {_json(shape)}" for key, shape in sorted(row["layers"].items()))
        blocks.append(
            f'    "{name}": {{\n      "version": {row["version"]}, "history": {_json(row["history"])},\n'
            f'      "fixtures": {_json(row["fixtures"])},\n      "layers": {{\n{layers}\n      }}\n    }}'
        )
    return '{\n  "format": 1,\n  "sources": {\n' + ",\n".join(blocks) + "\n  }\n}\n"


def diff_source(previous: dict[str, Any], candidate: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    old_fixtures, new_fixtures = previous.get("fixtures", {}), candidate["fixtures"]
    for role in sorted(old_fixtures.keys() | new_fixtures.keys()):
        if old_fixtures.get(role) != new_fixtures.get(role):
            lines.append(f"{role} provenance: {old_fixtures.get(role, '-')} -> {new_fixtures.get(role, '-')}")
    old, new = previous.get("layers", {}), candidate["layers"]
    for key in sorted(old.keys() | new.keys()):
        expected, actual = old.get(key, {}), new.get(key, {})
        lines.extend(f"{key}: {problem}" for problem in compare_shapes(expected, actual))
        for path in sorted(actual.keys() - expected.keys()):
            lines.append(f"{key}: added {path}:{actual[path]} ({impact(path)})")
    return lines


def approval(source: str, previous: dict[str, Any], candidate: dict[str, Any]) -> str:
    return hashlib.sha256(_json([source, previous, candidate]).encode("ascii")).hexdigest()


def update_source(source: str, candidate: dict[str, Any], *, reason: str, confirm: str) -> int:
    """Reject a stale review, including one superseded during the offline replay."""
    if source not in SOURCE_NAMES or reason not in REASONS or set(candidate) != {"fixtures", "layers"}:
        raise ValueError("invalid approval")
    _check_evidence(candidate)
    reviewed = load_catalog(creating=source)["sources"].get(source, {})
    if not diff_source(reviewed, candidate) or confirm != approval(source, reviewed, candidate):
        raise ValueError("approval is stale or does not match")
    # Exclusive creation serializes concurrent maintainers; never replace a
    # lock we did not create. On failure the original stays byte-for-byte intact.
    pending = CATALOG_PATH.with_suffix(".json.pending")
    stream = pending.open("xb")
    try:
        with stream:
            data = load_catalog(creating=source)
            old = data["sources"].get(source, {})
            if old != reviewed:
                raise ValueError("approval is stale or does not match")
            history = list(old.get("history", []))
            if old:
                history.append({"version": old["version"], "reason": reason, "review": confirm})
            version = len(history) + 1
            data["sources"][source] = dict(candidate, history=history, version=version)
            stream.write(render_catalog(data).encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(pending, CATALOG_PATH)
    except BaseException:
        # After a successful replacement that name is free for the next
        # writer; never unlink a pending file after giving up ownership.
        pending.unlink(missing_ok=True)
        raise
    return version


# END_BLOCK_REVIEW
