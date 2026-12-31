"""Cooperative, explicit shutdown of a project-launched scraping browser only."""
# START_MODULE_CONTRACT
# PURPOSE: Bind a launch to live OS evidence, drain cross-process leases, and stop only that exact browser.
# SCOPE: Private project sidecars, dedicated local profile, no adoption of pre-existing Chrome or remote CDP.
# DEPENDS: mcp_core.lifecycle,errors,transport.cdp_port,cdp_probe,chrome_cdp (lazy); optional websockets; stdlib.
# LINKS: M-BROWSER-LIFECYCLE; M-PROCESS-LIFECYCLE; M-CHROME-CDP; M-CDP-PORT; M-BROWSER-HANDOFF; R-MANAGED-LIFECYCLE.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# safe_directory / file_identity / read_service_file: Refuse path indirection, shared files and oversized records.
# record_launch / read_launch: Capture the Popen child, private argv marker and birth, never a discovered peer.
# browser_call / browser_context: Hold a cross-process lease for the duration of each managed operation.
# handoff_wait: Publish only the idle deadline and let the lease owner perform its own tab cleanup.
# inspect_browser: Reconcile disk claims, process table, browser role, profile exclusivity and loopback listener.
# _stop_gate: Publish a complete PID under exclusive creation or roll back only the file we created.
# stop_browser: Gate, drain, confirm the connected browser, close and bound any handle-based fallback.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
import contextlib
import http.client
import json
import math
import os
import re
import secrets
import socket
import stat
import sys
import tempfile
import time
from collections.abc import AsyncIterator, Callable, Coroutine, Iterator, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from functools import wraps
from pathlib import Path
from typing import Any, cast

from mcp_core import __version__
from mcp_core import lifecycle as native
from mcp_core.errors import TransportDownError
from mcp_core.transport import cdp_port, cdp_probe

STATE_DIR = ".cdp-lifecycle"
LAUNCH = "launch.json"
GATE = "stopping.lock"
MAX_STOP_SECONDS = 120
LEASE_NAME = re.compile(r"lease-[0-9a-f]{32}\.json")
_MARKER = "--ru-marketplace-instance="
_HOST = "127.0.0.1"
_OWNER = "ru-marketplace-mcp"
_UNKNOWN = "ownership-unverified"


# START_BLOCK_PRIVATE_STATE


def local_path(path: Path) -> bool:
    return (
        path.is_absolute()
        and ".." not in path.parts
        and path.parent != path
        and not str(path).startswith(("//", "\\\\"))
    )


def _plain(info: os.stat_result) -> bool:
    return (
        not stat.S_ISLNK(info.st_mode)
        and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _ours(info: os.stat_result) -> bool:
    uid = getattr(os, "geteuid", None)
    return uid is None or info.st_uid == uid()


def safe_directory(path: Path, *, owned: bool = True) -> bool:
    """Check ancestors from the root, never resolve through a link or junction."""
    if not local_path(path):
        return False
    try:
        for part in (*reversed(path.parents), path):
            info = part.lstat()
            if not _plain(info) or not stat.S_ISDIR(info.st_mode):
                return False
        return not owned or _ours(info)
    except (OSError, ValueError):
        return False


def file_identity(path: Path) -> tuple[int, ...]:
    info = path.lstat()
    if not (_plain(info) and _ours(info) and stat.S_ISREG(info.st_mode) and info.st_nlink == 1):
        raise ValueError("not a private regular file")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def read_service_file(path: Path, limit: int = 16384) -> bytes:
    if not safe_directory(path.parent):
        raise ValueError("unsafe service directory")
    before = file_identity(path)
    if before[2] > limit:
        raise ValueError("oversized service record")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        info = os.fstat(stream.fileno())
        if (info.st_dev, info.st_ino) != before[:2] or not stat.S_ISREG(info.st_mode):
            raise ValueError("service record changed")
        raw = stream.read(limit + 1)
    if len(raw) != before[2] or before != file_identity(path):
        raise ValueError("unstable service record")
    return raw


def _publish(path: Path, data: Mapping[str, Any]) -> None:
    if not safe_directory(path.parent):
        raise ValueError("unsafe service directory")
    with contextlib.suppress(FileNotFoundError):
        file_identity(path)
    fd, name = tempfile.mkstemp(prefix="write-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(name)


def _unlink_same(path: Path, identity: tuple[int, ...]) -> None:
    if not safe_directory(path.parent) or file_identity(path) != identity:
        raise ValueError("service record changed")
    path.unlink()


def _profile(env: Mapping[str, str], override: str | Path | None = None) -> Path:
    return Path(
        override if override is not None else env.get("CHROME_SCRAPING_PROFILE") or cdp_port.default_profile_dir()
    )


def _local_host(env: Mapping[str, str]) -> bool:
    return env.get("CHROME_CDP_HOST", _HOST).strip() in {_HOST, "localhost"}


@dataclass(frozen=True)
class Launch:
    pid: int
    created_us: int
    executable: str = field(repr=False)
    argv: tuple[str, ...] = field(repr=False)
    port: int
    launcher_pid: int
    host: str = _HOST
    owner: str = _OWNER
    version: str = __version__
    schema: int = 1


def launch_marker() -> str:
    return _MARKER + secrets.token_hex(16)


def prepare_profile(profile: Path) -> bool:
    """Only an exclusive successful mkdir proves a custom directory was created by this launch."""
    try:
        profile.mkdir(parents=True, mode=0o700)
        return True
    except FileExistsError:
        if not profile.is_dir():
            raise
        return False


def dedicated_profile(profile: Path) -> bool:
    if profile == cdp_port.default_profile_dir():
        return True
    try:
        record = read_service_file(profile / STATE_DIR / "dedicated.json")
        return json.loads(record, object_pairs_hook=cdp_port.unique_fields) == {
            "owner": _OWNER,
            "profile": str(profile),
        }
    except (ValueError, OSError, RecursionError):
        return False


def _validate_launch(launch: Launch, profile: Path) -> None:
    args = launch.argv
    if not (
        type(launch.schema) is int
        and launch.schema == 1
        and launch.owner == _OWNER
        and isinstance(launch.version, str)
        and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", launch.version)
        and native.valid_pid(launch.pid)
        and launch.pid != os.getpid()
        and type(launch.launcher_pid) is int
        and 0 < launch.launcher_pid < 2**31
        and launch.launcher_pid != launch.pid
        and type(launch.created_us) is int
        and 0 < launch.created_us <= time.time_ns() // 1000 + 1_000_000
        and launch.host == _HOST
        and type(launch.port) is int
        and 1 <= launch.port <= 65535
        and isinstance(launch.executable, str)
        and local_path(Path(launch.executable))
        and Path(launch.executable).name.lower() in native.BROWSER_NAMES
        and len(args) >= 9
        and all(isinstance(arg, str) for arg in args)
    ):
        raise ValueError("invalid launch record")
    expected = (
        launch.executable,
        f"--remote-debugging-port={launch.port}",
        "--remote-debugging-address=127.0.0.1",
        f"--user-data-dir={profile}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-features=Translate",
    )
    optional = {
        "--headless=new",
        "--disable-gpu",
        "--window-position=-32000,-32000",
        "--window-size=1280,720",
        "--start-minimized",
        "--no-sandbox",
    }
    if (
        args[:7] != expected
        or args[-1] != "about:blank"
        or not re.fullmatch(_MARKER + "[0-9a-f]{32}", args[-2])
        or not set(args[7:-2]) <= optional
    ):
        raise ValueError("unexpected browser flags")


def read_launch(profile: Path) -> Launch:
    return parse_launch(read_service_file(profile / STATE_DIR / LAUNCH), profile)


def parse_launch(raw: bytes, profile: Path) -> Launch:
    data = json.loads(raw, object_pairs_hook=cdp_port.unique_fields)
    if (
        not isinstance(data, dict)
        or set(data) != set(Launch.__dataclass_fields__)
        or not isinstance(data["argv"], list)
    ):
        raise ValueError("invalid launch record")
    data["argv"] = tuple(data["argv"])
    launch = Launch(**data)
    _validate_launch(launch, profile)
    return launch


def record_launch(proc: Any, profile: Path, host: str, port: int, *, new_profile: bool) -> bool:
    """Capture even an unresponsive startup, never a reused endpoint or an exited handoff child."""
    if host not in {_HOST, "localhost"} or not native.valid_pid(getattr(proc, "pid", None)):
        return False
    root = profile / STATE_DIR
    try:
        if not safe_directory(profile) or proc.poll() is not None:
            return False
        # Do not claim a pre-existing custom (possibly everyday) profile.
        if not new_profile and not dedicated_profile(profile):
            return False
        launch = Launch(proc.pid, native.birth_us(proc.pid), proc.args[0], tuple(proc.args), port, os.getpid())
        _validate_launch(launch, profile)
        root.mkdir(mode=0o700, exist_ok=True)
        if not safe_directory(root) or (root / GATE).exists() or proc.poll() is not None:
            return False
        if new_profile and profile != cdp_port.default_profile_dir():
            _publish(root / "dedicated.json", {"owner": _OWNER, "profile": str(profile)})
        if (root / LAUNCH).exists():
            previous = read_launch(profile)
            if _alive(previous):
                return False
        _publish(root / LAUNCH, asdict(launch))
        return True
    except (OSError, ValueError, AttributeError, TypeError, IndexError, RecursionError, StopIteration):
        # Reuse still works when management is unavailable; a later stop must refuse.
        return False


# END_BLOCK_PRIVATE_STATE
# START_BLOCK_COOPERATIVE_LEASES


@dataclass
class _Operation:
    path: Path
    task: asyncio.Task[Any] | None
    identity: tuple[int, ...] = ()

    def publish(self, handoff_until: float | None = None) -> None:
        if self.identity and file_identity(self.path) != self.identity:
            raise ValueError("changed lease")
        _publish(self.path, {"pid": os.getpid(), "handoff_until": handoff_until})
        self.identity = file_identity(self.path)


_operation: ContextVar[_Operation | None] = ContextVar("browser_operation", default=None)


def _check_gate(root: Path) -> None:
    try:
        (root / GATE).lstat()
    except FileNotFoundError:
        return
    except OSError:
        pass
    raise TransportDownError(
        "The managed browser is stopping; retry after shutdown. If still blocked, preview "
        "`marketplace-mcp cleanup --artifacts --dry-run` to check the stop lock."
    )


@contextmanager
def browser_operation() -> Iterator[None]:
    from mcp_core.transport import chrome_cdp

    root = Path(chrome_cdp.SCRAPING_PROFILE) / STATE_DIR
    current = _operation.get()
    if not chrome_cdp.CDP_IS_LOOPBACK or not safe_directory(root) or not dedicated_profile(root.parent):
        yield
        return
    if current is not None and current.task is asyncio.current_task() and current.path.parent == root:
        yield
        return
    _check_gate(root)
    if not (root / LAUNCH).is_file():
        yield
        return
    op = _Operation(root / f"lease-{secrets.token_hex(16)}.json", asyncio.current_task())
    try:
        op.publish()
    except (OSError, ValueError):
        raise TransportDownError("Cannot reserve the managed browser") from None
    token = _operation.set(op)
    try:
        # Either the stopper sees this lease, or we see its gate before touching Chrome.
        _check_gate(root)
        yield
    finally:
        _operation.reset(token)
        with contextlib.suppress(OSError, ValueError):
            _unlink_same(op.path, op.identity)


def browser_call[T, **P](fn: Callable[P, Coroutine[Any, Any, T]]) -> Callable[P, Coroutine[Any, Any, T]]:
    @wraps(fn)
    async def call(*args: P.args, **kwargs: P.kwargs) -> T:
        with browser_operation():
            return await fn(*args, **kwargs)

    return call


def browser_context[T, **P](
    fn: Callable[P, AbstractAsyncContextManager[T]],
) -> Callable[P, AbstractAsyncContextManager[T]]:
    @wraps(fn)
    @asynccontextmanager
    async def opened(*args: P.args, **kwargs: P.kwargs) -> AsyncIterator[T]:
        with browser_operation():
            async with fn(*args, **kwargs) as item:
                yield item

    return opened


@contextmanager
def handoff_wait(remaining_s: float) -> Iterator[Callable[[], None] | None]:
    """A retained worker stays the sole owner of its tab, including during a stop from a different CLI."""
    op = _operation.get()
    if op is None:
        yield None
        return
    op.publish(time.time() + max(0.0, remaining_s))
    try:
        yield lambda: _check_gate(op.path.parent)
    finally:
        op.publish()


def read_lease(path: Path) -> tuple[int, float | None]:
    value = json.loads(read_service_file(path, 256), object_pairs_hook=cdp_port.unique_fields)
    if not isinstance(value, dict) or set(value) != {"pid", "handoff_until"} or not native.valid_pid(value["pid"]):
        raise ValueError("invalid lease")
    deadline = value["handoff_until"]
    if deadline is not None and (type(deadline) not in (int, float) or not 0 < deadline < math.inf):
        raise ValueError("invalid deadline")
    return value["pid"], deadline


@dataclass(frozen=True)
class Leases:
    active: int = 0
    stale: int = 0
    handoffs: tuple[float, ...] = ()
    stopping: bool = False


def _leases(root: Path) -> Leases:
    active = stale = 0
    handoffs = []
    for i, path in enumerate(root.iterdir()):
        if i >= 1024:
            raise ValueError("unbounded lease registry")
        if not LEASE_NAME.fullmatch(path.name):
            continue
        try:
            pid, deadline = read_lease(path)
        except FileNotFoundError:
            continue
        if not native.pid_exists(pid):
            stale += 1
            continue
        active += 1
        if deadline is not None:
            handoffs.append(round(max(0.0, deadline - time.time()), 3))
    return Leases(active, stale, tuple(sorted(handoffs)), (root / GATE).exists())


# END_BLOCK_COOPERATIVE_LEASES
# START_BLOCK_OWNERSHIP


@dataclass(frozen=True)
class Inspection:
    state: str
    launch: Launch | None = None
    tree: tuple[native.Process, ...] = field(default=(), repr=False)
    leases: Leases = Leases()
    orphaned: bool = False

    @property
    def owned(self) -> bool:
        return self.state == "verified" and bool(self.tree)

    def public(self) -> dict[str, Any]:
        launch = self.launch
        return {
            "state": self.state,
            "owned": self.owned,
            "orphaned": self.orphaned,
            "pid": launch.pid if launch else None,
            "age_s": max(0, int(time.time() - launch.created_us / 1_000_000)) if launch else None,
            "port": launch.port if launch else None,
            "active_leases": self.leases.active,
            "stale_leases": self.leases.stale,
            "handoff_remaining_s": list(self.leases.handoffs),
            "expired_handoffs": sum(seconds <= 0 for seconds in self.leases.handoffs),
            "stopping": self.leases.stopping,
        }


def _alive(launch: Launch) -> bool:
    try:
        return native.birth_us(launch.pid) == launch.created_us
    except ProcessLookupError:
        return False


def _port_agrees(profile: Path, launch: Launch, env: Mapping[str, str]) -> bool:
    configured = env.get("CHROME_CDP_PORT", "").strip().lower()
    if configured not in ("", "auto", str(launch.port)):
        return False
    fallback = launch.port != cdp_port.DEFAULT_CDP_PORT and not cdp_port.port_is_explicit(env)
    if fallback and not cdp_port.fallback_enabled(env):
        return False
    try:
        data = cdp_port.parse_port_record(read_service_file(cdp_port.port_file_path(profile), 4096))
    except FileNotFoundError:
        return not fallback
    return bool(
        data
        and cdp_port.project_port_record(data)
        and data.get("host") in {_HOST, "localhost"}
        and data["port"] == launch.port
        and data.get("pid") == launch.pid
    )


def _same_profile(args: tuple[str, ...], profile: Path) -> bool:
    for index, arg in enumerate(args):
        switch, sep, value = arg.partition("=")
        if switch.lstrip("-/").lower() != "user-data-dir":
            continue
        if not sep:
            if index + 1 == len(args):
                return True
            value = args[index + 1]
        if os.path.normcase(os.path.normpath(value.strip('"'))) == os.path.normcase(str(profile)):
            return True
    return False


def _matching_image(launch: Launch, proc: native.Process) -> bool:
    from mcp_core.transport import chrome_cdp

    expected = chrome_cdp._find_chrome()
    if not expected or expected != launch.executable or not local_path(Path(expected)):
        return False
    # Resolve only the independently discovered executable, never a path supplied in the record.
    allowed = {Path(expected).resolve(strict=True)}
    if sys.platform.startswith("linux"):
        wrappers = {
            "/opt/google/chrome/google-chrome": "/opt/google/chrome/chrome",
            "/usr/bin/chromium": "/usr/lib/chromium/chromium",
            "/opt/microsoft/msedge/microsoft-edge": "/opt/microsoft/msedge/msedge",
        }
        for wrapper, image in wrappers.items():
            if Path(wrapper) in allowed:
                allowed.add(Path(image))
    return (
        Path(proc.executable) in allowed
        and len(proc.argv) == len(launch.argv)
        and (proc.argv[0] == expected or Path(proc.argv[0]) in allowed)
        and proc.argv[1:] == launch.argv[1:]
    )


def _browser_tree(
    root: native.Process, processes: tuple[native.Process, ...], profile: Path
) -> tuple[native.Process, ...]:
    roles = {"--type=renderer", "--type=utility", "--type=gpu-process", "--type=zygote", "--type=broker"}
    members = {root.pid: root}
    while True:
        size = len(members)
        for child in processes:
            parent = members.get(child.parent)
            if parent is None or child.pid in members or child.created_us < parent.created_us:
                continue
            types = [arg for arg in child.argv if arg.startswith("--type=")]
            if child.executable != root.executable or len(types) != 1:
                continue
            # Windows Chrome also starts its same-image crash reporter with the profile switch.
            # Only a direct, explicitly profile-bound child qualifies; a sibling remains a conflict.
            if types[0] == "--type=crashpad-handler" and sys.platform == "win32":
                if child.parent != root.pid or child.argv.count(f"--user-data-dir={profile}") != 1:
                    continue
            elif types[0] not in roles:
                continue
            if any(
                arg.lstrip("-/").lower().partition("=")[0] == "user-data-dir" and arg != f"--user-data-dir={profile}"
                for arg in child.argv
            ):
                continue
            members[child.pid] = child
        if size == len(members):
            break
    if any(p.pid not in members and _same_profile(p.argv, profile) for p in processes):
        raise ValueError("another browser uses the profile")
    return tuple(members.values())


def inspect_browser(*, env: Mapping[str, str] | None = None, profile_dir: str | Path | None = None) -> Inspection:
    """Read only local OS evidence. A CDP version string, port or PID is never sufficient."""
    settings = os.environ if env is None else env
    if not _local_host(settings):
        return Inspection("remote-or-unsupported-host")
    profile = _profile(settings, profile_dir)
    root = profile / STATE_DIR
    if not safe_directory(root) or not dedicated_profile(profile):
        return Inspection("unmanaged")
    try:
        leases = _leases(root)
        launch = read_launch(profile)
    except FileNotFoundError:
        return Inspection("unmanaged")
    except (ValueError, TypeError, RecursionError, OSError):
        return Inspection("invalid-metadata")
    try:
        try:
            born = native.birth_us(launch.pid)
        except ProcessLookupError:
            return Inspection("stale", launch, leases=leases)
        if born != launch.created_us:
            return Inspection("pid-reused", launch, leases=leases)
        if not _port_agrees(profile, launch, settings):
            return Inspection("port-mismatch", launch, leases=leases)
        processes = native.browser_processes(launch.pid)
        matches = [p for p in processes if p.pid == launch.pid and p.created_us == born]
        if len(matches) != 1 or not _matching_image(launch, matches[0]):
            return Inspection(_UNKNOWN, launch, leases=leases)
        try:
            tree = _browser_tree(matches[0], processes, profile)
        except ValueError:
            return Inspection("profile-busy", launch, leases=leases)
        if sys.platform == "win32" and not native.windows_tree_owned(tree):
            return Inspection(_UNKNOWN, launch, leases=leases)
        if not native.owns_endpoint(tree[0], launch.port) or not _alive(launch):
            return Inspection("listener-unverified", launch, leases=leases)
        return Inspection("verified", launch, tree, leases, not native.pid_exists(launch.launcher_pid))
    except Exception:
        # An OS query may be unsupported, unavailable or denied. Do not print command lines or paths.
        return Inspection(_UNKNOWN, launch, leases=leases)


# END_BLOCK_OWNERSHIP
# START_BLOCK_EXPLICIT_STOP


def _browser_url(document: Any, port: int) -> str:
    url = document.get("webSocketDebuggerUrl") if isinstance(document, dict) else None
    prefix = f"ws://{_HOST}:{port}/devtools/browser/"
    if not isinstance(url, str) or not re.fullmatch(
        re.escape(prefix) + r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", url
    ):
        raise ValueError("untrusted CDP target")
    return url


def _peer(launch: Launch, local_port: int) -> bool:
    process = native.Process(launch.pid, launch.created_us, launch.executable, launch.argv, launch.launcher_pid)
    return native.owns_endpoint(process, launch.port, local_port) and _alive(launch)


def _version_url(launch: Launch) -> str:
    # Never use proxies or redirects. Check the remote socket owner *before* issuing the request.
    conn = http.client.HTTPConnection(_HOST, launch.port, timeout=1)
    try:
        conn.connect()
        if conn.sock is None or not _peer(launch, conn.sock.getsockname()[1]):
            raise ValueError("unverified discovery peer")
        conn.request("GET", "/json/version", headers={"Connection": "close"})
        reader = cast(socket.socket, cdp_probe._DeadlineReader(conn.sock, time.monotonic() + 2))
        with http.client.HTTPResponse(reader, method="GET") as response:
            response.begin()
            body = response.read(16385)
            if response.status != 200 or len(body) > 16384:
                raise ValueError("invalid discovery response")
            return _browser_url(json.loads(body, object_pairs_hook=cdp_port.unique_fields), launch.port)
    finally:
        conn.close()


async def _request_close(launch: Launch) -> None:
    from websockets.asyncio.client import connect

    url = await asyncio.to_thread(_version_url, launch)
    # A preconnected socket also forbids WebSocket handshake redirects. Do not trust the port twice.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setblocking(False)
        await asyncio.get_running_loop().sock_connect(sock, (_HOST, launch.port))
        local_port = sock.getsockname()[1]
        if not await asyncio.to_thread(_peer, launch, local_port):
            raise ValueError("unverified websocket peer")
        async with connect(url, sock=sock, proxy=None, open_timeout=2, close_timeout=0.2, max_size=16384) as ws:
            check = await asyncio.to_thread(inspect_browser)
            if not check.owned or check.launch != launch or check.leases.active or not check.leases.stopping:
                raise ValueError("browser changed before close")
            if not await asyncio.to_thread(_peer, launch, local_port):
                raise ValueError("websocket peer changed")
            await ws.send(json.dumps({"id": 1, "method": "Browser.close"}))


class _GateWriteFailed(OSError):
    """A stop cannot proceed without a completely written, still-owned gate."""


def _rollback_gate(path: Path, created: os.stat_result, payload: bytes) -> None:
    # A failed buffered write can leave the empty file, a short prefix or even all the bytes.
    # Never infer ownership from the pathname or PID text alone, or unlink an intervening replacement.
    if not safe_directory(path.parent) or not created.st_ino:
        return
    current = file_identity(path)
    if current[:2] != (created.st_dev, created.st_ino):
        return
    if not current[2] or payload.startswith(read_service_file(path, len(payload))):
        _unlink_same(path, current)


@contextmanager
def _stop_gate(root: Path) -> Iterator[tuple[int, ...]]:
    if not safe_directory(root):
        raise ValueError("unsafe lifecycle directory")
    path = root / GATE
    payload = f"{os.getpid()}\n".encode("ascii")
    created = None
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
        try:
            created = os.fstat(fd)
            with os.fdopen(fd, "wb", closefd=False) as stream:
                if stream.write(payload) != len(payload):
                    raise _GateWriteFailed("short stop-lock write")
                stream.flush()
                os.fsync(fd)
        finally:
            os.close(fd)
        identity = file_identity(path)
        if (
            not created.st_ino
            or identity[:2] != (created.st_dev, created.st_ino)
            or read_service_file(path, len(payload)) != payload
        ):
            raise _GateWriteFailed("stop lock changed during acquisition")
    except BaseException as exc:
        if created is not None:
            with contextlib.suppress(OSError, ValueError):
                _rollback_gate(path, created, payload)
        if isinstance(exc, FileExistsError) and created is None:
            raise
        if isinstance(exc, (OSError, ValueError)):
            raise _GateWriteFailed("could not persist stop lock") from exc
        raise
    try:
        yield identity
    finally:
        _unlink_same(path, identity)


async def _wait_exit(launch: Launch, seconds: float) -> bool:
    until = time.monotonic() + seconds
    while _alive(launch):
        if time.monotonic() >= until:
            return False
        await asyncio.sleep(min(0.05, until - time.monotonic()))
    return True


def _retire(profile: Path, launch: Launch, identity: tuple[int, ...]) -> None:
    if read_launch(profile) != launch or _alive(launch):
        raise ValueError("changed launch")
    port = cdp_port.port_file_path(profile)
    with contextlib.suppress(FileNotFoundError):
        port_identity = file_identity(port)
        record = cdp_port.parse_port_record(read_service_file(port, 4096))
        if (
            record
            and cdp_port.project_port_record(record)
            and record["port"] == launch.port
            and record.get("pid") == launch.pid
        ):
            _unlink_same(port, port_identity)
    _unlink_same(profile / STATE_DIR / LAUNCH, identity)


async def stop_browser(
    *, timeout_s: float = 20.0, expected: Launch | None = None, orphaned_only: bool = False
) -> dict[str, Any]:
    """Explicit stop only. Unknown ownership, an active operator or a failed recheck leaves Chrome alone."""
    if not 0 < timeout_s <= MAX_STOP_SECONDS or not math.isfinite(timeout_s):
        raise ValueError("invalid shutdown timeout")
    profile = _profile(os.environ)
    root = profile / STATE_DIR
    try:
        async with asyncio.timeout(timeout_s):
            initial = await asyncio.to_thread(inspect_browser)
            launch = initial.launch
            if not initial.owned or launch is None:
                return {"ok": False, "state": initial.state}
            if expected is not None and launch != expected:
                return {"ok": False, "state": "changed"}
            if orphaned_only and (not initial.orphaned or initial.leases.active):
                return {"ok": False, "state": "in-use"}
            identity = file_identity(root / LAUNCH)
            with _stop_gate(root) as gate_identity:
                while _leases(root).active:
                    await asyncio.sleep(0.05)
                for step in ("close", "terminate", "kill"):
                    check = await asyncio.to_thread(inspect_browser)
                    if (
                        not check.owned
                        or check.launch != launch
                        or check.leases.active
                        or not check.leases.stopping
                        or file_identity(root / GATE) != gate_identity
                        or (orphaned_only and not check.orphaned)
                        or file_identity(root / LAUNCH) != identity
                    ):
                        return {"ok": False, "state": "changed"}
                    if step == "close":
                        try:
                            async with asyncio.timeout(timeout_s * 0.35):
                                await _request_close(launch)
                        except TimeoutError:
                            pass  # Hung, not a refusal: fresh OS and metadata checks still precede escalation.
                    else:
                        native.signal_tree(check.tree, force=step == "kill")
                    if await _wait_exit(launch, timeout_s * 0.15):
                        _retire(profile, launch, identity)
                        return {"ok": True, "state": "stopped", "method": step, "pid": launch.pid}
                return {"ok": False, "state": "still-running"}
    except FileExistsError:
        return {"ok": False, "state": "already-stopping"}
    except _GateWriteFailed:
        return {
            "ok": False,
            "state": "stop-lock-write-failed",
            "advice": "Check free space and write permissions, then retry. If blocked, run "
            "`marketplace-mcp cleanup --artifacts --dry-run`.",
        }
    except TimeoutError:
        return {"ok": False, "state": "timeout"}
    except Exception:
        return {"ok": False, "state": "stop-unverified"}


# END_BLOCK_EXPLICIT_STOP
