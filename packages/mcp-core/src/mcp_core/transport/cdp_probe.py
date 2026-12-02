"""Identify a DevTools listener without starting Chrome or opening a websocket."""

# START_MODULE_CONTRACT
# PURPOSE: Distinguish a DevTools version endpoint from an absent or unrelated listener.
# SCOPE: One bounded direct HTTP GET to the configured CDP host and shared port-conflict advice.
# DEPENDS: stdlib.
# LINKS: M-CDP-PROBE; R-CDP-PORT-OWNER.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# probe_cdp_port: Classify the configured CDP port and return only safe diagnostic fields.
# held_port_advice: Describe the conflict and its two remedies.
# END_MODULE_MAP

from __future__ import annotations

import http.client
import io
import json
import socket
import time
from collections.abc import Buffer
from enum import Enum, auto
from typing import NamedTuple, cast
from urllib.parse import urlsplit


class CdpPortState(Enum):
    UNREACHABLE = auto()
    HELD = auto()
    READY = auto()


class CdpProbe(NamedTuple):
    state: CdpPortState
    version: str | None = None
    failure: str | None = None


# START_BLOCK_VERSION_PROBE
_MAX_VERSION_BYTES = 16 * 1024


def _time_left(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    return remaining


class _DeadlineReader(io.RawIOBase):
    """Give HTTPResponse a single deadline, even if a listener drips bytes."""

    def __init__(self, sock: socket.socket, deadline: float) -> None:
        self._socket = sock
        self._deadline = deadline

    def makefile(self, mode: str) -> io.BufferedReader:
        return io.BufferedReader(self)

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Buffer) -> int:
        self._socket.settimeout(_time_left(self._deadline))
        return self._socket.recv_into(buffer)


def _devtools_version(response: http.client.HTTPResponse) -> CdpProbe:
    response.begin()
    if response.status != 200:
        return CdpProbe(CdpPortState.HELD)
    body = response.read(_MAX_VERSION_BYTES + 1)
    if len(body) <= _MAX_VERSION_BYTES:
        data = json.loads(body)
        ws = data.get("webSocketDebuggerUrl") if isinstance(data, dict) else None
        if isinstance(ws, str) and ws.startswith(("ws://", "wss://")) and urlsplit(ws).hostname:
            version = data.get("Browser")
            return CdpProbe(CdpPortState.READY, version if isinstance(version, str) else None)
    return CdpProbe(CdpPortState.HELD)


def probe_cdp_port(host: str, port: int, *, timeout_s: float = 0.5) -> CdpProbe:
    """Check /json/version on the configured socket, without proxies or redirects."""
    deadline = time.monotonic() + timeout_s
    try:
        conn = http.client.HTTPConnection(host, port, timeout=timeout_s)
    except (http.client.InvalidURL, ValueError) as exc:
        return CdpProbe(CdpPortState.UNREACHABLE, failure=type(exc).__name__)
    try:
        try:
            conn.connect()
        except OSError as exc:
            return CdpProbe(CdpPortState.UNREACHABLE, failure=type(exc).__name__)
        assert conn.sock is not None
        conn.sock.settimeout(_time_left(deadline))
        conn.request("GET", "/json/version", headers={"Connection": "close"})
        # HTTPResponse only calls makefile(); typeshed asks for the whole socket.
        reader = cast(socket.socket, _DeadlineReader(conn.sock, deadline))
        with http.client.HTTPResponse(reader, method="GET") as response:
            return _devtools_version(response)
    except (OSError, http.client.HTTPException, ValueError, RecursionError):
        # A connection was accepted; neither echo the response nor reuse the port.
        return CdpProbe(CdpPortState.HELD)
    finally:
        conn.close()


def held_port_advice(host: str, port: int) -> str:
    endpoint = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
    example_port = 9224 if port == 9223 else 9223
    return (
        f"Another program holds CDP port {endpoint} "
        "(for example, a browser with remote debugging turned on in chrome://inspect). "
        f"Set CHROME_CDP_PORT to a free port such as {example_port} for the scraping Chrome, "
        "or stop the other listener."
    )


# END_BLOCK_VERSION_PROBE
