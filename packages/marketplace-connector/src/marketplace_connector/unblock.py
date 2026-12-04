"""Pages and tab-reuse helpers for ``marketplace-mcp unblock``.

``marketplace-mcp unblock`` only opens or activates pages; the operator passes the
check or enters the login. Nothing here solves, bypasses or automates a site's check,
and no page is fetched by this module.

The map is the source registry's ``unblock_page`` facts, re-exported so the CLI and
its offline tests keep reading one name. When Chrome is already running, existing
challenge or unblock tabs for the requested sources are reused so the operator lands
on the live challenge tab (preserving cookies and session state) instead of getting
duplicate tabs.
"""
# START_MODULE_CONTRACT
# PURPOSE: Expose unblock pages, existing challenge-tab matching/reuse and rate-limited skip reporting.
# SCOPE: Re-exported registry table, pure target matching, optional CDP target listing via chrome_cdp; no solving.
# DEPENDS: mcp_core.challenge,kit,sources; chrome_cdp lazily inside open_or_reuse_unblock_tabs.
# LINKS: M-UNBLOCK; M-SOURCES; M-CHALLENGE; M-MARKETPLACE; M-CAPABILITIES; R-CLI-UNBLOCK; R-EARLY-BLOCK-HANDOFF.unblock.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# UNBLOCK_PAGES: Source name -> page URL a human opens in the scraping Chrome.
# match_existing_targets: Match existing Chrome page targets to sources, preferring active challenge URLs.
# open_or_reuse_unblock_tabs: Reuse matching open tabs when Chrome is running, opening new tabs only for the rest.
# rate_limited_sources: Extract rate-limited sources and retry_after_s delays from selfcheck discovery results.
# format_rate_limited_note: Format a concise operator note for rate-limited sources skipped by unblock.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
import urllib.parse
from collections.abc import Mapping, Sequence
from typing import Any

from mcp_core.challenge import detect_challenge_url
from mcp_core.kit import url_on_hosts
from mcp_core.sources import BY_NAME
from mcp_core.sources import UNBLOCK_PAGES as UNBLOCK_PAGES

__all__ = [
    "UNBLOCK_PAGES",
    "format_rate_limited_note",
    "match_existing_targets",
    "open_or_reuse_unblock_tabs",
    "rate_limited_sources",
]


def _normalized_path(url: str) -> str:
    try:
        path = urllib.parse.urlsplit(url).path or "/"
    except ValueError:
        return ""
    return path.rstrip("/") or "/"


def match_existing_targets(
    pages: Sequence[tuple[str, str]],
    targets: Sequence[Mapping[str, Any]],
) -> dict[str, str]:
    """Match already-open Chrome page targets to unblock sources.

    Prefers an active challenge URL on the source's allowed page_hosts (e.g.
    ``/xpvnsulc/``, ``/punish``, ``/showcaptcha``, ``/cdn-cgi/challenge-platform``)
    over a plain page whose path matches the unblock URL. Never assigns one target
    to two sources.
    """
    page_targets: list[tuple[str, str]] = []
    for target in targets:
        if not isinstance(target, Mapping) or target.get("type") != "page":
            continue
        target_id = target.get("id")
        target_url = target.get("url")
        if isinstance(target_id, str) and target_id and isinstance(target_url, str) and target_url:
            page_targets.append((target_id, target_url))

    matched: dict[str, str] = {}
    claimed: set[str] = set()
    for name, unblock_url in pages:
        spec = BY_NAME.get(name)
        hosts = spec.page_hosts if spec is not None else ()
        if not hosts:
            continue
        wanted_path = _normalized_path(unblock_url)
        best_challenge: str | None = None
        best_same_path: str | None = None
        for target_id, target_url in page_targets:
            if target_id in claimed or not url_on_hosts(target_url, hosts):
                continue
            if detect_challenge_url(target_url) is not None:
                best_challenge = target_id
                break
            if best_same_path is None and _normalized_path(target_url) == wanted_path:
                best_same_path = target_id
        chosen = best_challenge or best_same_path
        if chosen is not None:
            matched[name] = chosen
            claimed.add(chosen)
    return matched


async def open_or_reuse_unblock_tabs(
    pages: Sequence[tuple[str, str]],
    *,
    already_running: bool,
) -> dict[str, Any]:
    """Reuse existing challenge/unblock tabs when Chrome is already running, opening the rest."""
    from mcp_core.transport import chrome_cdp

    reused: dict[str, str] = {}
    if already_running:
        try:
            raw_targets = await asyncio.to_thread(chrome_cdp._cdp_http_json, "/json/list", timeout_s=3.0)
            if isinstance(raw_targets, list):
                reused = match_existing_targets(pages, raw_targets)
        except Exception:
            reused = {}

    missing = [(name, url) for name, url in pages if name not in reused]
    opened_by_source: dict[str, str] = {}
    if missing:
        opened = await chrome_cdp.open_tabs([url for _name, url in missing])
        if not opened.get("ok"):
            return {
                "ok": False,
                "target_ids": list(reused.values()) + list(opened.get("target_ids") or []),
                "reused": reused,
                "opened": opened_by_source,
                "reason": opened.get("reason"),
            }
        new_ids = list(opened.get("target_ids") or [])
        if len(new_ids) != len(missing):
            return {
                "ok": False,
                "target_ids": list(reused.values()) + new_ids,
                "reused": reused,
                "opened": opened_by_source,
                "reason": f"opened {len(new_ids)} of {len(missing)} tab(s)",
            }
        opened_by_source = {name: tid for (name, _url), tid in zip(missing, new_ids, strict=True)}

    ordered = [reused[name] if name in reused else opened_by_source[name] for name, _url in pages]
    return {
        "ok": True,
        "target_ids": ordered,
        "reused": reused,
        "opened": opened_by_source,
        "reason": None,
    }


def _entry_attr(entry: Any, key: str, default: Any = None) -> Any:
    if isinstance(entry, Mapping):
        return entry.get(key, default)
    return getattr(entry, key, default)


def rate_limited_sources(
    results: Sequence[tuple[str, str, str, dict[str, Any]]],
) -> list[tuple[str, float | None]]:
    """Return (source_name, retry_after_s) for discovery rows that reported rate_limited."""
    limited: list[tuple[str, float | None]] = []
    for name, _status, _detail, checks in results:
        delays: list[float] = []
        hit = False
        for entry in (checks or {}).values():
            if str(_entry_attr(entry, "reason", "") or "") == "rate_limited":
                hit = True
                delay = _entry_attr(entry, "retry_after_s", None)
                if isinstance(delay, (int, float)) and not isinstance(delay, bool) and delay >= 0:
                    delays.append(float(delay))
        if hit:
            limited.append((name, max(delays) if delays else None))
    return limited


def format_rate_limited_note(limited: Sequence[tuple[str, float | None]]) -> str:
    """Format a concise operator note for rate-limited sources that unblock does not open."""
    if not limited:
        return ""
    parts = [f"{name} (wait {delay:g}s)" if delay is not None else name for name, delay in limited]
    return "Skipped rate-limited source(s) (wait instead of opening a browser tab): " + ", ".join(parts) + "."
