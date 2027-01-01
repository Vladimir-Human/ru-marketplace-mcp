"""Versioned, opt-in read port. The agent, not MCP, owns every browser and context.

A trusted host implements ``status`` (local metadata only) and ``read``. It must
isolate an anonymous task, enforce the page policy at every hop, stop on walls,
and clean up on cancellation. A read is a catalog operation, not a URL, script,
generic agent tool call or session handle. No credentials or profile are accepted.
"""
# START_MODULE_CONTRACT
# PURPOSE: Admit an explicitly authorized anonymous public catalog projection, never a browser session.
# SCOPE: Controlled host port, bounded Pyaterochka search/card projection, typed failure and cancellation.
# DEPENDS: M-BROWSER-PROVIDER; M-SOURCES; M-URL-POLICY; M-REDACT; M-CHALLENGE; M-ERRORS; M-TRACING; stdlib.
# LINKS: M-BROWSER-BRIDGE; R-BROWSER-BRIDGE; R-BROWSER-BRIDGE.cooldown; R-CREDENTIALS; R-READ-ONLY;
#        R-NAV-HOSTS; R-CHALLENGE-ACTION; R-TRACING.stages.
# KEYWORDS: 429, Retry-After, ServicePipe, public catalog.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# PublicReader: Host-owned operation and capability port.
# public_operation: Admit only the same canonical catalog URLs on direct fallback and host reads.
# public_request: Convert only canonical public pages into typed commands with finite budgets.
# _validate_snapshot: Reject redirects, unknown fields, secrets, wrong products and unbounded bodies.
# AgentBrowserBridge: Require consent, narrow capabilities and carry the 429 pause from one cancellable read.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
import json
import math
import re
from collections.abc import Collection, Mapping
from typing import Protocol
from urllib.parse import quote, unquote

from mcp_core.challenge import detect_challenge_url
from mcp_core.errors import (
    ChallengeRequiredError,
    NotFoundError,
    PermissionDeniedError,
    RateLimitedError,
    TransportDownError,
    UpstreamTimeoutError,
)
from mcp_core.redact import redact_error_text
from mcp_core.sources import BY_NAME
from mcp_core.tracing import span
from mcp_core.transport.browser_provider import BRIDGE_CAPABILITIES, SNAPSHOT_SOURCES, ProviderStatus
from mcp_core.url_policy import url_on_hosts


class PublicReader(Protocol):
    def status(self) -> Mapping[str, object]: ...

    async def read(self, request: dict[str, object]) -> object: ...


_SEARCH = "https://5ka.ru/search/?text="
_CARD = re.compile(r"https://5ka\.ru/product/--([1-9][0-9]{1,11})/")
_PRIVATE = re.compile(r"(?:password|passwd|session|token|cookie|authorization|api[_-]?key)\s*[:=]", re.I)
_MAX_BYTES = 2 * 1024 * 1024
_INVALID = "Invalid public catalog snapshot from browser host"
# Without a usable delay, match the native Pyaterochka 429 and DSH card reader.
# This is a client cooldown, not a claimed Retry-After header.
_PYATEROCHKA_429_PAUSE_S = 60.0


def _public_text(text: str) -> bool:
    return (
        len(text) <= 2000
        and not any(ord(c) < 32 or ord(c) == 127 for c in text)
        and not _PRIVATE.search(text)
        and redact_error_text(text, max_len=len(text)) == text
    )


def public_operation(source: str, url: str) -> tuple[str, str]:
    """Validate the URL even when a preflight fallback is about to be selected."""
    if source not in SNAPSHOT_SOURCES or not url_on_hosts(url, BY_NAME[source].page_hosts):
        raise PermissionDeniedError("Browser host does not accept this source or page")
    if match := _CARD.fullmatch(url):
        operation, value = "card", match[1]
    elif url.startswith(_SEARCH) and len(url) <= 2500:
        operation = "search"
        try:
            value = unquote(url[len(_SEARCH) :], errors="strict")
            canonical = _SEARCH + quote(value, safe="")
        except UnicodeError:
            raise PermissionDeniedError("Invalid public catalog query") from None
        if not 1 <= len(value) <= 200 or value.strip() != value or url != canonical or not _public_text(value):
            raise PermissionDeniedError("Invalid public catalog query")
    else:
        raise PermissionDeniedError("Only canonical public catalog reads are permitted")
    return operation, value


# START_CONTRACT: public_request
# PURPOSE: Accept only the two exact URL forms emitted by this source’s catalog builders.
# INPUTS: Confirmed source, already host-checked page, caller time/body/settle limits.
# OUTPUTS: A bounded operation, not a URL or code to execute. Refuse other paths even on the same host.
# SIDE_EFFECTS: None.
# END_CONTRACT: public_request
def public_request(source: str, url: str, *, wait_ms: int, timeout_ms: float, max_body_bytes: int) -> dict[str, object]:
    operation, value = public_operation(source, url)
    if (
        isinstance(timeout_ms, bool)
        or not math.isfinite(timeout_ms)
        or timeout_ms < 1
        or type(wait_ms) is not int
        or not 0 <= wait_ms <= 60_000
        or type(max_body_bytes) is not int
        or max_body_bytes < 1
    ):
        raise ValueError("Invalid browser read budget")
    return {
        "version": 1,
        "source": source,
        "operation": operation,
        "value": value,
        "wait_ms": wait_ms,
        "timeout_ms": min(60_000, int(timeout_ms)),
        "max_body_bytes": min(_MAX_BYTES, max_body_bytes),
    }


# START_BLOCK_CATALOG_PROJECTION
# This is an allowlist, not a crawler/parser. Price kinds, availability and units
# pass unchanged to the native parser. Never forward the whole page or store object.
_REQUIRED = frozenset({"plu", "name", "uom", "is_available", "prices"})
_PRODUCT = _REQUIRED | {
    "step",
    "property_clarification",
    "package_quantity",
    "price_unit_label",
    "stock_limit",
    "promo",
    "cpd_labels",
    "labels",
    "rating",
    "prices_cpd",
    "attributes",
    "nutrients",
    "navigation_section",
}
_CHILD_KEYS = {
    "regular",
    "discount",
    "cpd_promo_price",
    "cpd_promo_price_from_sum_cart",
    "value",
    "placement_type",
    "price_signature",
    "rebate",
    "units_to_activate",
    "label",
    "rating_average",
    "rates_count",
    "reviews_count",
    "name",
    "text",
    "uom",
}


def _public_field(value: object, depth: int = 0) -> bool:
    if depth > 4:
        return False
    if isinstance(value, str):
        return _public_text(value)
    if isinstance(value, dict):
        return value.keys() <= _CHILD_KEYS and all(_public_field(item, depth + 1) for item in value.values())
    if isinstance(value, list):
        return len(value) <= 100 and all(_public_field(item, depth + 1) for item in value)
    return value is None or isinstance(value, (bool, int)) or (isinstance(value, float) and math.isfinite(value))


def _product(row: object, *, card: bool) -> bool:
    return (
        isinstance(row, dict)
        and _REQUIRED <= row.keys() <= _PRODUCT
        and re.fullmatch(r"[1-9][0-9]{1,11}", str(row["plu"])) is not None
        and isinstance(row["name"], str)
        and isinstance(row["uom"], str)
        and (row["is_available"] is None or isinstance(row["is_available"], bool))
        and isinstance(row["prices"], list if card else dict)
        and all(_public_field(field) for field in row.values())
    )


def _validate_snapshot(reply: dict[str, object], *, url: str, limit: int) -> str:
    final, raw = reply.get("final_url"), reply.get("snapshot")
    if not isinstance(final, str) or len(final) > 2500:
        raise TransportDownError(_INVALID)
    if url_on_hosts(final, BY_NAME["pyaterochka"].page_hosts) and (
        detect_challenge_url(final) or re.search(r"[?&]oirutpsp(?:ca|sc|id)=", final, re.I)
    ):
        raise _handoff()
    if set(reply) != {"status", "final_url", "snapshot"} or final != url or not isinstance(raw, str):
        raise TransportDownError(_INVALID)
    try:
        if len(raw) > limit or len(raw.encode()) > limit:
            raise TransportDownError(_INVALID)
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise TransportDownError(_INVALID)
        if data.get("servicepipe_wall") is True:
            raise _handoff()
        if match := _CARD.fullmatch(url):
            row = data.get("product")
            if set(data) != {"product"} or not _product(row, card=True) or str(data["product"]["plu"]) != match[1]:
                raise TransportDownError(_INVALID)
        else:
            result = data.get("search_result")
            if set(data) != {"search_result"} or not isinstance(result, dict) or set(result) != {"products"}:
                raise TransportDownError(_INVALID)
            rows = result["products"]
            if not isinstance(rows, list) or len(rows) > 100 or not all(_product(row, card=False) for row in rows):
                raise TransportDownError(_INVALID)
        # Return only what was checked, never raw JSON with duplicate or hidden fields.
        checked = json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        if len(checked.encode()) > limit:
            raise TransportDownError(_INVALID)
        return checked
    except (ValueError, RecursionError):
        raise TransportDownError(_INVALID) from None


# END_BLOCK_CATALOG_PROJECTION


def _handoff() -> ChallengeRequiredError:
    return ChallengeRequiredError(
        "Public catalog read requires a human check in the provider’s browser.",
        provider="pyaterochka",
        user_action="Ask the user to resolve the check in the owning browser. Retry only after their confirmation.",
    )


class AgentBrowserBridge:
    """No discovery, dynamic import, tool names or endpoint configuration."""

    name = "agent"

    def __init__(
        self, reader: PublicReader | None = None, *, enabled: bool = False, sources: Collection[str] = ()
    ) -> None:
        self._reader = reader
        self._sources = SNAPSHOT_SOURCES.intersection(sources) if enabled is True else frozenset()

    def _advertisement(self, reader: PublicReader) -> Mapping[str, object]:
        return reader.status()

    def status(self, source: str) -> ProviderStatus:
        if source not in SNAPSHOT_SOURCES:
            return ProviderStatus(self.name, frozenset(), "incompatible")
        if source not in self._sources:
            return ProviderStatus(self.name, frozenset(), "disabled")
        if self._reader is None:
            return ProviderStatus(self.name, frozenset(), "unavailable")
        try:
            if not callable(getattr(self._reader, "read", None)):
                return ProviderStatus(self.name, frozenset(), "unavailable")
            info = self._advertisement(self._reader)
            state = info["status"]
            if state == "unavailable":
                return ProviderStatus(self.name, frozenset(), "unavailable")
            if state in ("disabled", "permission_denied"):
                return ProviderStatus(self.name, frozenset(), "disabled")
            advertised = info.get("capabilities")
            if state not in ("ready", "incompatible") or not isinstance(advertised, (list, tuple, set, frozenset)):
                return ProviderStatus(self.name, frozenset(), "failed")
            caps = frozenset(item for item in BRIDGE_CAPABILITIES if item.value in advertised)
            active = info.get("active_session")
            return ProviderStatus(
                self.name,
                caps,
                "ready" if state == "ready" and caps == BRIDGE_CAPABILITIES else "incompatible",
                active if isinstance(active, bool) else None,
            )
        except Exception:
            return ProviderStatus(self.name, frozenset(), "failed")

    async def read_public_page(
        self, source: str, url: str, *, wait_ms: int, timeout_ms: float, max_body_bytes: int
    ) -> str:
        """One awaited call; cancellation flows to the owner, never to its other tasks."""
        state = self.status(source)
        if state.status == "disabled":
            raise PermissionDeniedError("Public browser access was not granted")
        if self._reader is None or not state.available:
            raise TransportDownError("Public browser reader is not available", provider=source)
        request = public_request(source, url, wait_ms=wait_ms, timeout_ms=timeout_ms, max_body_bytes=max_body_bytes)
        with span("browser.navigate", source=source):
            try:
                async with asyncio.timeout(min(timeout_ms, 60_000) / 1000):
                    reply = await self._reader.read(request)
            except TimeoutError:
                raise UpstreamTimeoutError("Browser host timed out", provider=source) from None
            except PermissionError:
                raise PermissionDeniedError("Browser host refused this read") from None
            except Exception:
                raise TransportDownError("Browser host read failed", provider=source) from None
            if not isinstance(reply, dict):
                raise TransportDownError(_INVALID)
            status = reply.get("status")
            if status == "challenge_required":
                raise _handoff()
            if status == "rate_limited":
                delay = reply.get("retry_after_s")
                seconds = (
                    float(delay)
                    if isinstance(delay, (int, float)) and not isinstance(delay, bool) and 0 < delay <= 86400
                    else _PYATEROCHKA_429_PAUSE_S
                )
                raise RateLimitedError(source, retry_after_s=seconds)
            if status == "permission_denied":
                raise PermissionDeniedError("Browser host refused this read")
            if status == "not_found":
                raise NotFoundError("Public catalog page not found", provider=source)
            if status == "timeout":
                raise UpstreamTimeoutError("Browser host timed out", provider=source)
            if status == "cancelled":
                raise asyncio.CancelledError
            if status != "ok":
                raise TransportDownError("Browser host read failed", provider=source)
        with span("extract", source=source):
            return _validate_snapshot(reply, url=url, limit=min(max_body_bytes, _MAX_BYTES))
