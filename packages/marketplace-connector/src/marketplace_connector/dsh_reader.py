"""Private, single-card child of /marketplace-card, never an MCP server or browser owner."""
# START_MODULE_CONTRACT
# PURPOSE: Read one consent-bound Pyaterochka card through the native connector and injected DSH port.
# SCOPE: Dedicated child pipes only, no stdout, socket, browser attach, fallback or saved state.
# DEPENDS: M-DSH-PROVIDER; M-PROVIDERS; M-SOURCES; M-PYATEROCHKA via registry; M-LIVE-BUDGET; FastMCP; stdlib.
# LINKS: M-DSH-READER; M-DSH-BROWSER; R-DSH-BROWSER; R-BROWSER-BRIDGE; R-CREDENTIALS; R-LIVE-BUDGET; R-STDOUT.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# parse_grant: Accept only the private, checked status and the authorized numeric product identity.
# _CardPort: Permit exactly one operation and one bounded, independently validated projection.
# _call_card: Dispatch only the registry-backed native MCP card and retain typed outcomes.
# _run: Require a synced checkout, strict one-request ledger, and clean release of the browser permit.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
import importlib
import json
import math
import os
import re
import stat
import sys
from pathlib import Path
from typing import Any, BinaryIO

_SOURCE = "pyaterochka"
_TOOL = "pyaterochka_card"
_REQUEST = {"version", "source", "operation", "value", "wait_ms", "timeout_ms", "max_body_bytes"}
_PRICES = ("price_rub", "old_price_rub", "card_price_rub")
_FAILURES = {
    "challenge_required",
    "permission_denied",
    "not_found",
    "rate_limited",
    "timeout",
    "transport_down",
    "parser_drift",
}


def _offline(event: str, args: tuple[Any, ...]) -> None:
    # Tripwire against accidental alternate I/O. This deliberately requires a trusted checkout.
    if event in {
        "socket.connect",
        "socket.bind",
        "socket.getaddrinfo",
        "socket.sendto",
        "subprocess.Popen",
        "os.system",
    }:
        raise PermissionError("Only the owner can perform a public read")


def _receive(limit: int) -> dict[str, Any]:
    raw = sys.stdin.buffer.readline(limit + 1)
    if len(raw) > limit or not raw.endswith(b"\n"):
        raise ValueError("Invalid host frame")
    frame = json.loads(raw)
    if not isinstance(frame, dict):
        raise ValueError("Invalid host frame")
    return frame


def _send(pipe: BinaryIO, record: dict[str, Any]) -> None:
    frame = json.dumps(record, allow_nan=False, separators=(",", ":")).encode("ascii") + b"\n"
    if len(frame) > 1024:
        raise ValueError("Oversized child frame")
    pipe.write(frame)
    pipe.flush()


def parse_grant(frame: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    from mcp_core.transport.browser_provider import BRIDGE_CAPABILITIES

    plu, reader = frame.get("plu"), frame.get("reader")
    if (
        set(frame) != {"version", "source", "plu", "reader"}
        or type(frame["version"]) is not int
        or frame["version"] != 1
        or frame["source"] != _SOURCE
        or not isinstance(plu, str)
        or not re.fullmatch(r"[1-9][0-9]{1,11}", plu)
        or not isinstance(reader, dict)
        or set(reader) != {"provider", "status", "capabilities", "active_session"}
        or reader["provider"] != "dsh"
        or reader["status"] != "ready"
        or (reader["active_session"] is not None and type(reader["active_session"]) is not bool)
        or not isinstance(reader["capabilities"], list)
        or not all(isinstance(cap, str) for cap in reader["capabilities"])
        or sorted(reader["capabilities"]) != sorted(BRIDGE_CAPABILITIES)
    ):
        raise ValueError("A compatible DSH reader and one valid public PLU are required")
    return plu, reader


class _CardPort:
    def __init__(self, pipe: BinaryIO, plu: str, status: dict[str, Any]) -> None:
        self._pipe = pipe
        self.plu = plu
        self._status = status
        self.used = False
        self.cancelled = asyncio.Event()

    def status(self) -> dict[str, Any]:
        return self._status.copy()

    async def read(self, request: dict[str, object]) -> object:
        if (
            self.used
            or set(request) != _REQUEST
            or request["version"] != 1
            or any(type(request[k]) is not int for k in ("version", "wait_ms", "timeout_ms", "max_body_bytes"))
            or request["source"] != _SOURCE
            or request["operation"] != "card"
            or request["value"] != self.plu
        ):
            raise PermissionError("Read outside the approved card")
        self.used = True
        _send(self._pipe, request)
        reply = await asyncio.to_thread(_receive, 131072)
        if reply.get("status") == "cancelled":
            self.cancelled.set()
        return reply


async def _call_card(port: _CardPort) -> dict[str, Any]:
    from fastmcp import Client
    from mcp_core.sources import BY_NAME

    server = importlib.import_module(BY_NAME[_SOURCE].module)
    async with Client(server.mcp) as client:
        call = asyncio.create_task(client.call_tool(_TOOL, {"product_id_or_url": port.plu}, raise_on_error=False))
        stopped = asyncio.create_task(port.cancelled.wait())
        try:
            await asyncio.wait({call, stopped}, return_when=asyncio.FIRST_COMPLETED)
            if port.cancelled.is_set():
                return {"status": "cancelled"}
            result = await call
        finally:
            for task in (call, stopped):
                if not task.done():
                    task.cancel()
            await asyncio.gather(call, stopped, return_exceptions=True)
    if result.is_error:
        error = json.loads(getattr(result.content[0], "text", "{}"))
        code = error.get("error")
        return {"status": code if code in _FAILURES else "transport_down"}
    data = result.structured_content
    if not isinstance(data, dict) or data.get("product_id") != port.plu:
        raise ValueError("Invalid card identity")
    prices = {key: data[key] for key in _PRICES}
    if not all(
        value is None or (type(value) in (float, int) and math.isfinite(value) and value > 0)
        for value in prices.values()
    ):
        raise ValueError("Invalid card price")
    unit = data.get("unit")
    stock = data.get("is_available")
    return {
        "status": "ok",
        "product_id": port.plu,
        **prices,
        "unit": unit if unit in {"шт", "100 г", "кг", "л"} else None,
        "is_available": stock if type(stock) is bool else None,
    }


async def _run(pipe: BinaryIO) -> None:
    sys.addaudithook(_offline)
    root = Path(__file__).resolve().parents[4]
    if Path(sys.prefix).resolve() != (root / ".venv").resolve() or not (root / "scripts/live_budget.py").is_file():
        raise RuntimeError("The worker requires the configured, synchronized checkout")
    sys.path.insert(0, str(root / "scripts"))
    import live_budget
    from mcp_core.transport.cdp_budget import navigation_budget
    from mcp_core.transport.dsh_provider import DshBrowserProvider
    from mcp_core.transport.providers import use_browser_provider

    os.environ["MARKETPLACE_BROWSER_PROVIDER_PYATEROCHKA"] = "dsh"
    os.environ["MARKETPLACE_BROWSER_FALLBACK_PYATEROCHKA"] = ""
    plu, reader = parse_grant(_receive(2048))
    port = _CardPort(pipe, plu, reader)
    provider = DshBrowserProvider(port, enabled=True, sources=(_SOURCE,))
    if provider.status(_SOURCE).available is not True:
        raise PermissionError("Reader unavailable")
    # Even a connector retry cannot send a second request. The Host owns the cross-command gap and pause.
    meter = live_budget.install(live_budget.Budget(1, 1, live_budget.DEFAULT_GAP_S, live_budget.Ledger()))
    try:
        with use_browser_provider(provider):
            async with asyncio.timeout(30):
                receipt = await _call_card(port)
        entries = [(row["group"], row["kind"]) for row in meter.ledger.load()]
        if (
            not port.used
            or meter.refused
            or meter.paused
            or navigation_budget().snapshot()["in_flight"]
            or entries != [(_SOURCE, "browser-bridge")]
        ):
            raise RuntimeError("Unexpected public read count")
        _send(pipe, {**receipt, "bookings": len(entries)})
    finally:
        live_budget.uninstall()


def main() -> int:
    # The Host supplies a dedicated anonymous response pipe. Never use MCP stdout.
    if not sys.flags.isolated or not sys.dont_write_bytecode or len(sys.argv) != 1 or sys.stdin.isatty():
        return 2
    try:
        mode = os.fstat(3).st_mode
        if not (stat.S_ISFIFO(mode) or stat.S_ISSOCK(mode)):
            return 2
        with os.fdopen(3, "wb") as pipe:
            asyncio.run(_run(pipe))
    except (Exception, asyncio.CancelledError):
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
