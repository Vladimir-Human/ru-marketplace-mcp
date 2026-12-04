"""Operator-chosen subset of marketplace sources and @category presets.

Every advertised tool costs its schema on EVERY client request, so an operator
who only reads three marketplaces should not pay for twenty-two.
``MARKETPLACE_SOURCES`` names the ones to keep, either individually or via
``@<category>`` presets (e.g. ``@hardware``, ``@electronics,ozon``).

Unset means "all", the behaviour before this variable existed — the pinned tool
counts in the test suite stay valid, and an operator who never sets the
variable sees no change at all.

The two mount points name sources differently (``yandex`` in the unified
server's mount table, ``yandex_market`` in compare's source map), so names are
canonicalised here rather than in either caller.
"""
# START_MODULE_CONTRACT
# PURPOSE: Resolve the operator-selected subset of marketplace sources and @category presets.
# SCOPE: Environment/argument source selection, aliases and @<category> preset expansion; ignore removed MPStats with one stderr notice; callers perform mounts/filtering.
# DEPENDS: mcp_core.sources (the registry's mountable vocabulary, aliases and CATEGORY_PRESETS),mcp_core.logging; stdlib collections.abc,dataclasses,os,json,functools.
# LINKS: M-SOURCE-SELECTION; M-SOURCES; M-CORE; R-MPSTATS-REMOVED; R-SOURCE-CATEGORY-PRESETS.selection.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# SourceSelectionError: Reject requested source names or @presets absent from this release.
# ResolvedSelection: Separate explicit source names from @preset-expanded names while preserving order.
# VALID_PRESETS: Sorted @<category> strings valid for MARKETPLACE_SOURCES and compare sources.
# is_preset / normalize_preset / expand_preset: Detect, normalize and expand one @<category> token.
# resolve_tokens: Expand a sequence of raw names and @presets with strict preset validation.
# canonical: Normalize case, separators and supported source aliases.
# _warn_mpstats_removed: Emit one stderr migration notice per process.
# selected: Read MARKETPLACE_SOURCES; blank means all, @presets expand, removed MPStats is skipped, unknown names/presets fail loudly.
# wanted: Decide whether a canonical source survives the resolved selection.
# END_MODULE_MAP

from __future__ import annotations

import json
import os
from collections.abc import Iterable
from dataclasses import dataclass
from functools import cache

from mcp_core.logging import make_stderr_logger
from mcp_core.sources import ALIASES, CATEGORY_PRESETS, MOUNTABLE

ENV_VAR = "MARKETPLACE_SOURCES"

# The vocabulary and its aliases come from the source registry, so a source
# cannot be mountable and unselectable at once: one record says what the unified
# server mounts and what this variable may name. A typo still fails at startup
# instead of producing a plausible-looking server with one or zero marketplaces
# mounted.
KNOWN_SOURCES = MOUNTABLE

_ALIASES = ALIASES

VALID_PRESETS: tuple[str, ...] = tuple(f"@{category}" for category in sorted(CATEGORY_PRESETS))


class SourceSelectionError(ValueError):
    """The selection names a source or @preset that this release does not provide."""


@dataclass(frozen=True)
class ResolvedSelection:
    """Expanded source selection separating explicit names from @category preset members."""

    explicit: tuple[str, ...]
    from_presets: tuple[str, ...]
    presets_used: tuple[str, ...]
    ordered: tuple[str, ...]


def canonical(name: str) -> str:
    """One spelling per source, whichever alias a caller or operator used."""
    cleaned = name.strip().lower().replace("-", "_")
    return _ALIASES.get(cleaned, cleaned)


def is_preset(token: str) -> bool:
    """Whether a raw selection token is a ``@<category>`` preset."""
    return token.strip().startswith("@")


def normalize_preset(token: str) -> str:
    """Normalize a ``@<category>`` token to its canonical registry category key."""
    return token.strip().lstrip("@").strip().lower().replace("-", "_")


def expand_preset(token: str) -> tuple[str, ...]:
    """Expand one ``@<category>`` preset into canonical source names, or raise ``SourceSelectionError``."""
    key = normalize_preset(token)
    if not key or key not in CATEGORY_PRESETS:
        valid = ", ".join(VALID_PRESETS)
        raise SourceSelectionError(f"unknown preset {token.strip()!r}. Valid presets: {valid}")
    return CATEGORY_PRESETS[key]


def resolve_tokens(tokens: Iterable[str], *, context: str = "") -> ResolvedSelection:
    """Expand explicit source names and ``@<category>`` presets in order, rejecting unknown presets."""
    explicit: list[str] = []
    from_presets: list[str] = []
    presets_used: list[str] = []
    ordered: list[str] = []
    unknown_presets: list[str] = []

    for raw in tokens:
        part = raw.strip()
        if not part:
            continue
        if is_preset(part):
            key = normalize_preset(part)
            if not key or key not in CATEGORY_PRESETS:
                unknown_presets.append(part)
                continue
            preset_label = f"@{key}"
            if preset_label not in presets_used:
                presets_used.append(preset_label)
            for member in CATEGORY_PRESETS[key]:
                if member not in from_presets:
                    from_presets.append(member)
                if member not in ordered:
                    ordered.append(member)
        else:
            name = canonical(part)
            if name not in explicit:
                explicit.append(name)
            if name not in ordered:
                ordered.append(name)

    if unknown_presets:
        bad = ", ".join(sorted(set(unknown_presets)))
        valid = ", ".join(VALID_PRESETS)
        prefix = f"{context} contains " if context else ""
        raise SourceSelectionError(f"{prefix}unknown preset(s): {bad}. Valid presets: {valid}")

    return ResolvedSelection(
        explicit=tuple(explicit),
        from_presets=tuple(from_presets),
        presets_used=tuple(presets_used),
        ordered=tuple(ordered),
    )


# START_BLOCK_SOURCE_SELECTION
@cache
def _warn_mpstats_removed() -> None:
    """Report the upgrade once, even when multiple profiles resolve selection."""
    # Entirely static: no token is read, and the URL placeholder is not a secret.
    make_stderr_logger(__name__).warning(
        json.dumps(
            {
                "event": "source.removed",
                "message": (
                    "MPStats was removed in 2.11.0; use the official MPStats MCP server: "
                    "https://mcp.mpstats.io/mcp?token=<your MPStats token>"
                ),
            }
        )
    )


def selected() -> set[str] | None:
    """Canonical names the operator asked for, or ``None`` meaning all of them.

    An empty or whitespace-only value is treated as unset: a client config that
    passes the variable through with nothing in it must not silently mount an
    empty server. ``@<category>`` presets expand from the source registry;
    unknown preset or source names raise ``SourceSelectionError`` so a typo
    cannot silently produce a partial server. The removed MPStats name is
    ignored with one migration notice, preserving the other requested sources.
    """
    raw = os.environ.get(ENV_VAR, "").strip()
    if not raw:
        return None
    resolved = resolve_tokens(raw.split(","), context=ENV_VAR)
    chosen = set(resolved.ordered)
    if "mpstats" in chosen:
        chosen.remove("mpstats")
        _warn_mpstats_removed()
    unknown = sorted(chosen - KNOWN_SOURCES)
    if unknown:
        names = ", ".join(unknown)
        supported = ", ".join(sorted(KNOWN_SOURCES))
        raise SourceSelectionError(f"{ENV_VAR} contains unknown source(s): {names}. Supported: {supported}")
    return chosen


# END_BLOCK_SOURCE_SELECTION


def wanted(name: str, chosen: set[str] | None) -> bool:
    """Whether this source survives the operator's selection."""
    return chosen is None or canonical(name) in chosen
