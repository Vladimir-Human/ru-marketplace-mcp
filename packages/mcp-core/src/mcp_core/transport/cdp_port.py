"""CDP loopback endpoint configuration, persisted active port, and free-port fallback.

When an operator's everyday Chrome (or another local program) holds loopback
port 9222 and ``CHROME_CDP_PORT`` was not explicitly pinned, this module reuses
a verified ``READY`` port persisted inside ``SCRAPING_PROFILE/.cdp-port.json``
or selects a free loopback fallback port for launching the dedicated scraping
Chrome without ever attaching to an unrelated browser on another port.
"""

# START_MODULE_CONTRACT
# PURPOSE: Manage CDP host/port env parsing, persisted scraping-profile port state, and loopback free-port fallback.
# SCOPE: Loopback-only fallback policy, atomic .cdp-port.json I/O, candidate range parsing, and bind-verified free port selection.
# DEPENDS: mcp_core.logging; mcp_core.transport.cdp_probe; stdlib errno,json,math,os,socket,stat,tempfile,threading,time,collections.abc,pathlib.
# LINKS: M-CDP-PORT; M-CDP-PROBE; M-CHROME-CDP; R-CDP-PORT-FALLBACK; R-CDP-PORT-OWNER; R-MANAGED-LIFECYCLE.cleanup.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# port_from_env: Parse CHROME_CDP_PORT into a valid port number, defaulting to 9222.
# port_is_explicit: Return True when CHROME_CDP_PORT explicitly pins a valid port number.
# port_is_auto: Return True when CHROME_CDP_PORT explicitly requests auto fallback mode.
# fallback_enabled: Return False only when CHROME_CDP_PORT_FALLBACK is disabled.
# host_from_env: Resolve CHROME_CDP_HOST, falling back to 127.0.0.1 on malformed input.
# url_host: Format a host for URLs, bracketing IPv6 literals.
# default_profile_dir: Resolve the platform-appropriate dedicated scraping profile path.
# fallback_allowed: Decide whether automatic loopback fallback is permitted for the active config.
# fallback_candidate_ports: Parse CHROME_CDP_PORT_RANGE or return default 9223..9232.
# parse_port_record: Validate bounded, unambiguous metadata without probing a peer.
# read_persisted_port: Read and validate a loopback port from SCRAPING_PROFILE/.cdp-port.json.
# write_persisted_port: Atomically persist a launched loopback fallback port without leaking paths.
# clear_persisted_port: Remove a stale regular .cdp-port.json when launching on the default port.
# is_loopback_port_free: Verify via exclusive loopback bind that no listener holds a port.
# allocate_ephemeral_port: Ask the OS for a free ephemeral loopback port when the range is full.
# resolve_ready_port: Probe the current port and, if allowed, reuse a READY persisted scraping port.
# pick_fallback_port: Choose the first free port in the fallback range or an OS ephemeral port.
# prepare_launch_port: Select a fallback port on HELD when allowed and enforce loopback-only autostart.
# sync_persisted_port: Persist a fallback port or clear stale fallback state after a READY launch.
# END_MODULE_MAP

from __future__ import annotations

import errno
import json
import math
import os
import socket
import stat
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Collection, Mapping
from pathlib import Path
from typing import Any

from mcp_core.logging import log_event
from mcp_core.transport.cdp_probe import CdpPortState, CdpProbe, held_port_advice, probe_cdp_port

# START_BLOCK_ENV_CONFIG

DEFAULT_CDP_PORT = 9222
DEFAULT_FALLBACK_RANGE = (9223, 9232)
MAX_FALLBACK_RANGE_SPAN = 64
PORT_FILE_NAME = ".cdp-port.json"
_PORT_FILE_MAX_BYTES = 4096
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_DISABLED_VALUES = frozenset({"0", "false", "no", "off"})
_WSAEADDRINUSE = 10048
_WSAEACCES = 10013
_REPLACE_RETRIES = 30
_REPLACE_BASE_DELAY_S = 0.001
_REPLACE_MAX_DELAY_S = 0.015
_READ_RETRIES = 8
_PERSIST_LOCK = threading.Lock()


def _parse_valid_port(raw: str | None) -> int | None:
    if raw is None:
        return None
    text = raw.strip()
    if not text:
        return None
    try:
        port = int(text)
    except ValueError:
        return None
    return port if 1 <= port <= 65535 else None


def port_from_env(environ: Mapping[str, str] | None = None) -> int:
    """Resolve ``CHROME_CDP_PORT`` to a valid port, defaulting to 9222."""
    env = os.environ if environ is None else environ
    parsed = _parse_valid_port(env.get("CHROME_CDP_PORT"))
    return DEFAULT_CDP_PORT if parsed is None else parsed


def port_is_explicit(environ: Mapping[str, str] | None = None) -> bool:
    """True only when ``CHROME_CDP_PORT`` pins an explicit valid port number."""
    env = os.environ if environ is None else environ
    return _parse_valid_port(env.get("CHROME_CDP_PORT")) is not None


def port_is_auto(environ: Mapping[str, str] | None = None) -> bool:
    """True when ``CHROME_CDP_PORT`` is explicitly set to ``auto``."""
    env = os.environ if environ is None else environ
    raw = env.get("CHROME_CDP_PORT")
    return isinstance(raw, str) and raw.strip().lower() == "auto"


def fallback_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """True unless ``CHROME_CDP_PORT_FALLBACK`` is explicitly turned off."""
    env = os.environ if environ is None else environ
    raw = env.get("CHROME_CDP_PORT_FALLBACK", "1")
    return raw.strip().lower() not in _DISABLED_VALUES


def host_from_env(environ: Mapping[str, str] | None = None) -> str:
    """Resolve ``CHROME_CDP_HOST``, falling back to loopback on malformed values."""
    env = os.environ if environ is None else environ
    raw = env.get("CHROME_CDP_HOST", "127.0.0.1").strip()
    if (
        not raw
        or any(ch in raw for ch in ("/", "\\", "@", "?", "#"))
        or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw)
    ):
        return "127.0.0.1"
    if ":" in raw:
        if raw.startswith("[") and raw.endswith("]"):
            raw = raw[1:-1]
        if raw.count(":") > 1 and "[" not in raw and "]" not in raw:
            return raw
        return "127.0.0.1"
    return raw


def url_host(host: str) -> str:
    """The host as a URL needs it: an IPv6 literal goes in brackets."""
    return f"[{host}]" if ":" in host else host


def default_profile_dir() -> Path:
    """Platform-appropriate location for the dedicated scraping profile."""
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA", str(Path.home())))
        return base / "Chrome-Scraping"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Chrome-Scraping"
    base = Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local" / "share")))
    return base / "chrome-scraping"


def fallback_allowed(
    *,
    is_loopback: bool,
    current_port: int,
    active_fallback_port: int | None,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Permit fallback only on loopback when enabled and no explicit port is pinned.

    A caller or test that overrides ``chrome_cdp.CDP_PORT`` to a non-default port
    without setting ``CHROME_CDP_PORT=auto`` keeps strict ``R-CDP-PORT-OWNER``
    behaviour.
    """
    if not is_loopback or not fallback_enabled(environ) or port_is_explicit(environ):
        return False
    if port_is_auto(environ):
        return True
    return current_port == DEFAULT_CDP_PORT or (
        active_fallback_port is not None and current_port == active_fallback_port
    )


def fallback_candidate_ports(
    *,
    exclude: Collection[int] = (),
    environ: Mapping[str, str] | None = None,
) -> tuple[int, ...]:
    """Return bounded candidate loopback ports from ``CHROME_CDP_PORT_RANGE`` or 9223..9232."""
    env = os.environ if environ is None else environ
    excluded = set(exclude)
    raw = (env.get("CHROME_CDP_PORT_RANGE") or "").strip()
    parsed: list[int] = []
    if raw:
        valid = True
        for chunk in raw.split(","):
            token = chunk.strip()
            if not token:
                valid = False
                break
            if "-" in token:
                parts = token.split("-", 1)
                start = _parse_valid_port(parts[0])
                end = _parse_valid_port(parts[1])
                if start is None or end is None or start > end or (end - start + 1) > MAX_FALLBACK_RANGE_SPAN:
                    valid = False
                    break
                parsed.extend(range(start, end + 1))
            else:
                single = _parse_valid_port(token)
                if single is None:
                    valid = False
                    break
                parsed.append(single)
            if len(parsed) > MAX_FALLBACK_RANGE_SPAN:
                valid = False
                break
        if not valid:
            parsed = []
    source = parsed if parsed else list(range(DEFAULT_FALLBACK_RANGE[0], DEFAULT_FALLBACK_RANGE[1] + 1))
    seen: set[int] = set()
    ordered: list[int] = []
    for port in source:
        if port not in excluded and port not in seen:
            seen.add(port)
            ordered.append(port)
    return tuple(ordered)


# END_BLOCK_ENV_CONFIG

# START_BLOCK_PERSISTED_PORT


def port_file_path(profile_dir: str | Path) -> Path:
    """Location of the persisted active CDP port file inside the scraping profile."""
    return Path(profile_dir) / PORT_FILE_NAME


def unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("duplicate metadata field")
    return data


def parse_port_record(raw: bytes) -> dict[str, Any] | None:
    """One decoder for startup, ownership checks and cleanup; the PID is never authority."""
    if not raw or len(raw) > _PORT_FILE_MAX_BYTES:
        return None
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_fields)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None
    port, host, pid = data.get("port"), data.get("host"), data.get("pid")
    if type(port) is not int or not 1 <= port <= 65535:
        return None
    if host is not None and (not isinstance(host, str) or host not in LOOPBACK_HOSTS):
        return None
    if pid is not None and (type(pid) is not int or not 1 < pid < 2**31):
        return None
    updated = data.get("updated_at")
    if updated is not None and (type(updated) not in (int, float) or not 0 <= updated < math.inf):
        return None
    return data


def project_port_record(data: dict[str, Any]) -> bool:
    """Startup also accepts older minimal files. Mutation needs the complete writer schema."""
    return (
        set(data) == {"version", "host", "port", "pid", "updated_at"}
        and type(data["version"]) is int
        and data["version"] == 1
        and data["host"] in LOOPBACK_HOSTS
        and data["updated_at"] is not None
    )


def read_persisted_port(profile_dir: str | Path) -> int | None:
    """Read a validated loopback port from ``SCRAPING_PROFILE/.cdp-port.json``."""
    path = port_file_path(profile_dir)
    with _PERSIST_LOCK:
        try:
            info = path.lstat()
            if (
                path.is_symlink()
                or not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            ):
                return None
            raw = b""
            for attempt in range(_READ_RETRIES):
                try:
                    with path.open("rb") as handle:
                        if not os.path.samestat(info, os.fstat(handle.fileno())):
                            return None
                        raw = handle.read(_PORT_FILE_MAX_BYTES + 1)
                    break
                except PermissionError:
                    if attempt == _READ_RETRIES - 1:
                        raise
                    time.sleep(_REPLACE_BASE_DELAY_S)
        except OSError:
            return None
    record = parse_port_record(raw)
    return record["port"] if record is not None else None


def _atomic_replace(src: Path, dst: Path) -> None:
    """Replace ``dst`` with ``src``, retrying transient Windows NTFS sharing collisions."""
    stagger = (threading.get_ident() % 7) * 0.0005
    for attempt in range(_REPLACE_RETRIES):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == _REPLACE_RETRIES - 1:
                raise
            time.sleep(min(_REPLACE_BASE_DELAY_S * (attempt + 1), _REPLACE_MAX_DELAY_S) + stagger)


# START_CONTRACT: write_persisted_port
# PURPOSE: Atomically persist a launched fallback loopback port inside SCRAPING_PROFILE.
# INPUTS: Scraping profile path, validated loopback port and host, optional spawned Chrome PID.
# OUTPUTS: True when written atomically, False on validation or OS failure; never raises or leaks paths.
# SIDE_EFFECTS: Writes a temp file in profile_dir, fsyncs, and replaces .cdp-port.json; refuses symlinks.
# END_CONTRACT: write_persisted_port
def write_persisted_port(
    profile_dir: str | Path,
    port: int,
    *,
    host: str = "127.0.0.1",
    pid: int | None = None,
) -> bool:
    """Atomically write ``SCRAPING_PROFILE/.cdp-port.json`` without leaking paths."""
    if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535) or host not in LOOPBACK_HOSTS:
        return False
    directory = Path(profile_dir)
    target = port_file_path(directory)
    tmp_path: Path | None = None
    with _PERSIST_LOCK:
        try:
            directory.mkdir(parents=True, exist_ok=True)
            if target.is_symlink():
                return False
            payload = json.dumps(
                {
                    "version": 1,
                    "host": host,
                    "port": port,
                    "updated_at": round(time.time(), 3),
                    "pid": pid if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0 else None,
                },
                sort_keys=True,
            )
            fd, raw_tmp = tempfile.mkstemp(prefix=".cdp-port.", suffix=".tmp", dir=str(directory))
            tmp_path = Path(raw_tmp)
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                    handle.write(payload + "\n")
                    handle.flush()
                    os.fsync(handle.fileno())
            except BaseException:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
            _atomic_replace(tmp_path, target)
            tmp_path = None
            return True
        except OSError as exc:
            log_event("cdp.port_persist_failed", port=port, error_type=type(exc).__name__)
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
            return False


def clear_persisted_port(profile_dir: str | Path) -> None:
    """Remove an existing regular ``.cdp-port.json`` when Chrome runs on the default port."""
    target = port_file_path(profile_dir)
    with _PERSIST_LOCK:
        try:
            if target.exists() and not target.is_symlink() and target.is_file():
                target.unlink()
        except OSError:
            return


def sync_persisted_port(
    profile_dir: str | Path,
    port: int,
    host: str,
    used_fallback: bool,
    pid: int | None = None,
) -> None:
    """Persist a fallback launch port, or clear stale fallback state on a default-port launch."""
    if used_fallback:
        write_persisted_port(profile_dir, port, host=host, pid=pid)
    elif port == DEFAULT_CDP_PORT:
        clear_persisted_port(profile_dir)


# END_BLOCK_PERSISTED_PORT

# START_BLOCK_FALLBACK_SELECTION


def _try_exclusive_bind(bind_host: str, port: int, family: int) -> tuple[bool, int | None]:
    with socket.socket(family, socket.SOCK_STREAM) as sock:
        exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
        if exclusive is not None:
            sock.setsockopt(socket.SOL_SOCKET, exclusive, 1)
        try:
            sock.bind((bind_host, port))
            return True, None
        except OSError as exc:
            code = getattr(exc, "winerror", None) or exc.errno
            return False, code


def is_loopback_port_free(host: str, port: int) -> bool:
    """True when nothing holds ``port`` on loopback and Chrome can bind it."""
    if host not in LOOPBACK_HOSTS or isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
        return False
    ok_v4, _ = _try_exclusive_bind("127.0.0.1", port, socket.AF_INET)
    if not ok_v4:
        return False
    if host == "::1":
        ok_v6, _ = _try_exclusive_bind("::1", port, socket.AF_INET6)
        return ok_v6
    if host == "localhost":
        ok_v6, code = _try_exclusive_bind("::1", port, socket.AF_INET6)
        if not ok_v6 and code in {errno.EADDRINUSE, errno.EACCES, _WSAEADDRINUSE, _WSAEACCES}:
            return False
    return True


def allocate_ephemeral_port(host: str = "127.0.0.1") -> int | None:
    """Ask the OS for a free ephemeral loopback port when all fixed candidates are occupied."""
    if host not in LOOPBACK_HOSTS:
        return None
    bind_host = "::1" if host == "::1" else "127.0.0.1"
    family = socket.AF_INET6 if bind_host == "::1" else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as sock:
        exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
        if exclusive is not None:
            sock.setsockopt(socket.SOL_SOCKET, exclusive, 1)
        try:
            sock.bind((bind_host, 0))
            return int(sock.getsockname()[1])
        except OSError:
            return None


# START_CONTRACT: resolve_ready_port
# PURPOSE: Probe the active port and, when fallback is allowed, reuse a READY persisted scraping port.
# INPUTS: Host, active port, fallback state, profile path, current-port probe callable, and peer-port probe callable.
# OUTPUTS: (resolved_port, probe_result, is_fallback_port) without launching Chrome or writing disk.
# SIDE_EFFECTS: Loopback HTTP /json/version probe(s) and read-only check of .cdp-port.json.
# END_CONTRACT: resolve_ready_port
def resolve_ready_port(
    host: str,
    current_port: int,
    active_fallback_port: int | None,
    is_loopback: bool,
    profile_dir: str | Path,
    probe_current: Callable[[], CdpProbe],
    *,
    peer_timeout_s: float = 3.0,
    probe_other: Callable[[str, int], CdpProbe] | None = None,
    allow_persisted_lookup: bool = True,
    environ: Mapping[str, str] | None = None,
) -> tuple[int, CdpProbe, bool]:
    """Probe current port; if not READY and fallback is allowed, try a persisted READY port."""
    probe = probe_current()
    if probe.state is CdpPortState.READY:
        return current_port, probe, active_fallback_port is not None and current_port == active_fallback_port
    if not allow_persisted_lookup or not fallback_allowed(
        is_loopback=is_loopback,
        current_port=current_port,
        active_fallback_port=active_fallback_port,
        environ=environ,
    ):
        return current_port, probe, active_fallback_port is not None and current_port == active_fallback_port

    peer_probe = (lambda h, p: probe_cdp_port(h, p, timeout_s=peer_timeout_s)) if probe_other is None else probe_other
    persisted = read_persisted_port(profile_dir)
    if persisted is not None and persisted != current_port:
        saved_probe = peer_probe(host, persisted)
        if saved_probe.state is CdpPortState.READY:
            log_event(
                "cdp.port_fallback",
                source="persisted",
                from_port=current_port,
                to_port=persisted,
            )
            return persisted, saved_probe, persisted != DEFAULT_CDP_PORT

    # If a previously chosen fallback Chrome exited while Chrome became READY on 9222, recover to 9222.
    if active_fallback_port is not None and current_port != DEFAULT_CDP_PORT and persisted != DEFAULT_CDP_PORT:
        primary_probe = peer_probe(host, DEFAULT_CDP_PORT)
        if primary_probe.state is CdpPortState.READY:
            log_event(
                "cdp.port_fallback",
                source="default",
                from_port=current_port,
                to_port=DEFAULT_CDP_PORT,
            )
            return DEFAULT_CDP_PORT, primary_probe, False

    return current_port, probe, active_fallback_port is not None and current_port == active_fallback_port


# START_CONTRACT: pick_fallback_port
# PURPOSE: Select a free loopback port for launching the dedicated scraping Chrome when 9222 is held.
# INPUTS: Loopback host, held primary port, optional extra excluded ports, env mapping, bind checker, ephemeral allocator.
# OUTPUTS: First free candidate port in CHROME_CDP_PORT_RANGE (default 9223..9232), else an OS ephemeral port, else None.
# SIDE_EFFECTS: Brief exclusive loopback bind checks; never attaches to or probes unrelated browsers for reuse.
# END_CONTRACT: pick_fallback_port
def pick_fallback_port(
    host: str,
    *,
    primary_port: int,
    exclude: Collection[int] = (),
    environ: Mapping[str, str] | None = None,
    can_bind: Callable[[str, int], bool] = is_loopback_port_free,
    allocate_ephemeral: Callable[[str], int | None] = allocate_ephemeral_port,
) -> int | None:
    """Pick the first free candidate port without hijacking any existing listener."""
    excluded = {primary_port, *exclude}
    for candidate in fallback_candidate_ports(exclude=excluded, environ=environ):
        if can_bind(host, candidate):
            log_event("cdp.port_fallback", source="range", from_port=primary_port, to_port=candidate)
            return candidate
    ephemeral = allocate_ephemeral(host)
    if ephemeral is not None and ephemeral not in excluded:
        log_event("cdp.port_fallback", source="ephemeral", from_port=primary_port, to_port=ephemeral)
        return ephemeral
    return None


def prepare_launch_port(
    state: CdpPortState,
    host: str,
    port: int,
    is_loopback: bool,
    active_fallback_port: int | None,
    *,
    environ: Mapping[str, str] | None = None,
) -> tuple[int | None, str | None, bool]:
    """Resolve a free fallback port on HELD when allowed, and enforce loopback-only launch.

    Returns ``(chosen_fallback_port, error_reason, is_held_conflict)``.
    """
    if state is CdpPortState.HELD:
        if not fallback_allowed(
            is_loopback=is_loopback,
            current_port=port,
            active_fallback_port=active_fallback_port,
            environ=environ,
        ):
            return None, held_port_advice(host, port), True
        chosen = pick_fallback_port(host, primary_port=port, environ=environ)
        if chosen is None:
            return None, held_port_advice(host, port), True
        return chosen, None, False
    if not is_loopback:
        return None, f"Chrome not reachable on {host}:{port} (remote host — autostart is loopback-only)", False
    return None, None, False


# END_BLOCK_FALLBACK_SELECTION
