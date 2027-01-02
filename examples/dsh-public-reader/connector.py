"""Fixed offline child of run.mjs. Its private pipe is not an MCP server transport."""
# START_MODULE_CONTRACT
# PURPOSE: Attach DshBrowserProvider to one real, in-memory pyaterochka_card invocation.
# SCOPE: One bounded status, one public card request/reply, one price receipt; no other command.
# DEPENDS: M-DSH-PROVIDER; M-PROVIDERS; M-PYATEROCHKA; M-LIVE-BUDGET; FastMCP; stdlib.
# LINKS: M-DSH-READER-EXAMPLE; R-DSH-BROWSER; R-BROWSER-BRIDGE; R-LIVE-BUDGET; R-READ-ONLY.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# FixturePort: Single-use typed host exchange. The production DSH adapter validates the projection.
# _call_card: Invoke only the registered card tool and propagate owner cancellation.
# main: Reject network/process access and require exactly one metered public read.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
import importlib
import json
import os
import sys
from pathlib import Path
from typing import Any

SOURCE = "pyaterochka"
PLU = "3485660"
TOOL = "pyaterochka_card"
REQUEST_KEYS = {"version", "source", "operation", "value", "wait_ms", "timeout_ms", "max_body_bytes"}
PRICES = ("price_rub", "old_price_rub", "card_price_rub")
FAILURES = {"challenge_required", "permission_denied", "not_found", "rate_limited", "timeout", "transport_down"}


def _offline(event: str, args: tuple[Any, ...]) -> None:
    # A tripwire against an unexpected transport change, not a sandbox for untrusted Python.
    if event in {
        "socket.connect",
        "socket.bind",
        "socket.getaddrinfo",
        "socket.sendto",
        "subprocess.Popen",
        "os.system",
    }:
        raise PermissionError("The fixture worker cannot use a network or launch processes")


def _receive() -> dict[str, Any]:
    raw = sys.stdin.buffer.readline(8193)
    if len(raw) > 8192 or not raw.endswith(b"\n"):
        raise ValueError("Missing or oversized host frame")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("Invalid host frame")
    return data


def _send(data: dict[str, Any]) -> None:
    raw = json.dumps(data, allow_nan=False, separators=(",", ":")).encode("ascii")
    if len(raw) > 1024:
        raise ValueError("Oversized worker frame")
    sys.stdout.buffer.write(raw + b"\n")
    sys.stdout.buffer.flush()


class FixturePort:
    def __init__(self, status: dict[str, Any]) -> None:
        self._status = status
        self.reads = 0
        self.cancelled = asyncio.Event()

    def status(self) -> dict[str, Any]:
        return self._status.copy()

    async def read(self, request: dict[str, object]) -> object:
        if (
            self.reads
            or set(request) != REQUEST_KEYS
            or request["version"] != 1
            or any(type(request[k]) is not int for k in ("version", "wait_ms", "timeout_ms", "max_body_bytes"))
            or request.get("source") != SOURCE
            or request.get("operation") != "card"
            or request.get("value") != PLU
        ):
            raise PermissionError("Only the fixture card is allowed")
        self.reads += 1
        _send(request)
        reply = await asyncio.to_thread(_receive)
        if reply.get("status") == "cancelled":
            self.cancelled.set()
        return reply


async def _call_card(port: FixturePort) -> dict[str, Any]:
    from fastmcp import Client
    from mcp_core.sources import BY_NAME

    server = importlib.import_module(BY_NAME[SOURCE].module)
    async with Client(server.mcp) as client:
        call = asyncio.create_task(client.call_tool(TOOL, {"product_id_or_url": PLU}, raise_on_error=False))
        stopped = asyncio.create_task(port.cancelled.wait())
        try:
            # A cancelled host read does not owe the client another tool response.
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
        return {"status": code if code in FAILURES else "transport_down"}
    data = result.structured_content
    if not isinstance(data, dict) or data.get("product_id") != PLU:
        raise ValueError("Unexpected card identity")
    prices = {key: data[key] for key in PRICES}
    if not all(type(value) in (float, int) or value is None for value in prices.values()):
        raise ValueError("Unexpected price shape")
    return {"status": "ok", "tool": TOOL, "product_id": PLU, **prices}


async def main() -> None:
    if sys.argv[1:] != ["--allow-public-fixture"] or not sys.flags.isolated:
        raise SystemExit("Use the isolated example launcher")
    sys.addaudithook(_offline)
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
    import live_budget
    from mcp_core.transport.cdp_budget import navigation_budget
    from mcp_core.transport.dsh_provider import DshBrowserProvider
    from mcp_core.transport.providers import use_browser_provider

    os.environ["MARKETPLACE_BROWSER_PROVIDER_PYATEROCHKA"] = "dsh"
    os.environ["MARKETPLACE_BROWSER_FALLBACK_PYATEROCHKA"] = ""
    port = FixturePort(await asyncio.to_thread(_receive))
    provider = DshBrowserProvider(port, enabled=True, sources=(SOURCE,))
    if not provider.status(SOURCE).available:
        raise PermissionError("A compatible public reader is required")
    # Stricter than the live limits: a second attempt, even by another route, cannot run.
    meter = live_budget.install(live_budget.Budget(1, 1, live_budget.DEFAULT_GAP_S, live_budget.Ledger()))
    try:
        with use_browser_provider(provider):
            async with asyncio.timeout(30):
                receipt = await _call_card(port)
        entries = meter.ledger.load()
        if (
            port.reads != 1
            or meter.refused
            or meter.paused
            or navigation_budget().snapshot()["in_flight"]
            or [(row["group"], row["kind"]) for row in entries] != [(SOURCE, "browser-bridge")]
        ):
            raise RuntimeError("Unexpected fixture request accounting")
        _send({**receipt, "reads": port.reads, "bookings": len(entries)})
    finally:
        live_budget.uninstall()


if __name__ == "__main__":
    asyncio.run(main())
