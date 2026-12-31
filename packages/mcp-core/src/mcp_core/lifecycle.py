"""Local process evidence for a detached, dedicated Chrome. No process lookup by port alone."""
# START_MODULE_CONTRACT
# PURPOSE: Verify OS process creation time, image, argv, user, TCP owner and connected peer.
# SCOPE: Read-only browser inventory; only already-attributed browser trees may be signalled by handle.
# DEPENDS: mcp_core.process; stdlib; OS process tables, local CIM and Darwin libproc/lsof.
# LINKS: M-PROCESS-LIFECYCLE; M-BROWSER-LIFECYCLE; M-PROCESS; R-CROSS-PLATFORM; R-MANAGED-LIFECYCLE.platform.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# Process: Immutable OS identity, not a stored PID or unverified port-file claim.
# birth_us / pid_exists: Distinguish a dead PID from access denied or uncertainty.
# browser_processes: Read one local browser inventory for process tree and profile conflicts.
# windows_tree_owned: Check the current user and generation on pinned handles only for the selected tree.
# owns_endpoint: Require the exact loopback listener and optionally the remote end of our connected socket.
# signal_tree: Pin identities before any forced shutdown; never signal a numeric PID or an entire group.
# END_MODULE_MAP

from __future__ import annotations

import ctypes
import errno
import json
import os
import re
import signal
import socket
import struct
import subprocess
import sys
from collections.abc import Iterable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mcp_core.process import taskkill_env, windows_system_dir

BROWSER_NAMES = frozenset(
    {
        "chrome",
        "chrome.exe",
        "msedge",
        "msedge.exe",
        "chromium",
        "chromium.exe",
        "google chrome",
        "microsoft edge",
        "google-chrome",
        "google-chrome-stable",
        "chromium-browser",
        "microsoft-edge",
    }
)


@dataclass(frozen=True)
class Process:
    pid: int
    created_us: int
    executable: str
    argv: tuple[str, ...]
    parent: int


def valid_pid(pid: object) -> bool:
    return type(pid) is int and 1 < pid < 2**31


# START_BLOCK_PROCESS_IDENTITY


def _primitive(module: Any, name: str) -> Any:
    fn = getattr(module, name, None)
    if fn is None:
        raise OSError("process primitive unavailable")
    return fn


def _linux_stat(pid: int) -> tuple[int, int]:
    # comm is parenthesized and can itself contain spaces and closing parentheses.
    fields = (Path("/proc") / str(pid) / "stat").read_bytes().rsplit(b") ", 1)[1].split()
    if fields[0] in (b"Z", b"X"):
        raise ProcessLookupError
    with Path("/proc/stat").open("rb") as stream:
        boot = next(int(line.split()[1]) for line in stream if line.startswith(b"btime "))
    ticks = _primitive(os, "sysconf")("SC_CLK_TCK")
    return boot * 1_000_000 + int(fields[19]) * 1_000_000 // ticks, int(fields[1])


def _win_dll(name: str) -> Any:
    return _primitive(ctypes, "WinDLL")(name, use_last_error=True)


@contextmanager
def _win_handle(pid: int, *, terminate: bool = False) -> Iterator[tuple[Any, ctypes.c_void_p]]:
    kernel = _win_dll("kernel32")
    kernel.OpenProcess.restype = ctypes.c_void_p
    # SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION [| PROCESS_TERMINATE].
    handle = ctypes.c_void_p(kernel.OpenProcess(0x101000 | int(terminate), False, pid))
    if not handle:
        if _primitive(ctypes, "get_last_error")() == 87:  # ERROR_INVALID_PARAMETER: nonexistent PID
            raise ProcessLookupError
        raise PermissionError
    try:
        result = kernel.WaitForSingleObject(handle, 0)
        if result == 0:
            raise ProcessLookupError
        if result != 258:  # WAIT_TIMEOUT is the only proof the process is live.
            raise OSError
        yield kernel, handle
    finally:
        kernel.CloseHandle(handle)


def _win_birth(kernel: Any, handle: ctypes.c_void_p) -> int:
    times = [ctypes.c_uint64() for _ in range(4)]
    if not kernel.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
        raise OSError
    return (times[0].value - 116444736000000000) // 10  # FILETIME to Unix microseconds


def _darwin_stat(pid: int) -> tuple[int, int, int]:
    # proc_bsdinfo (XNU bsd/sys/proc_info.h): 12 uint32s, comm/name, 6 uint32s, timeval.
    layout = struct.Struct("=12I48x6I2Q")
    lib = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    buf = ctypes.create_string_buffer(layout.size)
    if lib.proc_pidinfo(pid, 3, ctypes.c_uint64(0), buf, len(buf)) != len(buf):
        if ctypes.get_errno() == errno.ESRCH:
            raise ProcessLookupError
        raise OSError
    values = layout.unpack(buf.raw)
    if values[3] != pid:
        raise OSError
    return values[-2] * 1_000_000 + values[-1], values[4], values[5]


def birth_us(pid: int) -> int:
    """Birth in Unix microseconds. Access failures are not evidence of an exit."""
    if not valid_pid(pid):
        raise ValueError("invalid pid")
    if sys.platform == "win32":
        with _win_handle(pid) as (kernel, handle):
            return _win_birth(kernel, handle)
    if sys.platform == "darwin":
        return _darwin_stat(pid)[0]
    if sys.platform.startswith("linux"):
        try:
            return _linux_stat(pid)[0]
        except FileNotFoundError:
            if Path("/proc/self/stat").is_file():
                raise ProcessLookupError from None
            raise
    raise OSError("unsupported process table")


def pid_exists(pid: int) -> bool:
    """Conservative for stale-lock decisions: unknown remains in use."""
    try:
        birth_us(pid)
    except ProcessLookupError:
        return False
    except (OSError, ValueError, IndexError, StopIteration):
        pass
    return True


def _linux_browsers() -> Iterator[Process]:
    uid = _primitive(os, "geteuid")()
    for path in Path("/proc").iterdir():
        if not path.name.isdecimal() or not valid_pid(int(path.name)):
            continue
        pid = int(path.name)
        try:
            if (
                path.stat().st_uid != uid
                or (path / "comm").read_text(errors="replace").strip().lower() not in BROWSER_NAMES
            ):
                continue
            born, parent = _linux_stat(pid)
            args = tuple(os.fsdecode(item) for item in (path / "cmdline").read_bytes().rstrip(b"\0").split(b"\0"))
            try:
                executable = os.readlink(path / "exe")
            except PermissionError:
                # A sandboxed helper may hide its image. It can never be a signal target.
                executable = ""
            if _linux_stat(pid)[0] == born:
                yield Process(pid, born, executable, args, parent)
        except (FileNotFoundError, ProcessLookupError):
            continue


def _system_output(cmd: list[str], *, windows: bool = False) -> str:
    env = taskkill_env() if windows else {"PATH": "/bin:/usr/bin:/usr/sbin", "LC_ALL": "C"}
    if windows:
        env["PSModulePath"] = str(windows_system_dir() / "WindowsPowerShell/v1.0/Modules")
    proc = subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=True,
        timeout=5,
        env=env,
        creationflags=0x08000000 if windows else 0,
    )
    return proc.stdout.decode("utf-8-sig")


def _windows_argv(command: str) -> tuple[str, ...]:
    shell = _win_dll("shell32")
    shell.CommandLineToArgvW.restype = ctypes.POINTER(ctypes.c_wchar_p)
    count = ctypes.c_int()
    items = shell.CommandLineToArgvW(ctypes.c_wchar_p(command), ctypes.byref(count))
    if not items:
        raise OSError
    try:
        return tuple(items[: count.value])
    finally:
        _win_dll("kernel32").LocalFree(items)


# One bounded, fixed projection. Keep all browsers visible for exact profile-conflict checks,
# but never invoke a CIM method per row or interpolate a command line, PID or profile path.
_BROWSER_CIM = (
    "$ErrorActionPreference='Stop'; [Console]::OutputEncoding=[Text.Encoding]::UTF8; "
    "$rows=@(Get-CimInstance Win32_Process -Filter 'Name=''chrome.exe'' OR Name=''msedge.exe'' OR Name=''chromium.exe''' "
    "-Property ProcessId,ParentProcessId,CommandLine,ExecutablePath,CreationDate | ForEach-Object { "
    "[pscustomobject]@{pid=$_.ProcessId; parent=$_.ParentProcessId; exe=$_.ExecutablePath; "
    "args=$_.CommandLine; ticks=$_.CreationDate.ToUniversalTime().ToFileTimeUtc()} }); "
    "ConvertTo-Json -InputObject $rows -Compress"
)


def _windows_browsers(managed_pid: int) -> Iterator[Process]:
    shell = str(windows_system_dir() / "WindowsPowerShell/v1.0/powershell.exe")
    text = _system_output([shell, "-NoProfile", "-NonInteractive", "-Command", _BROWSER_CIM], windows=True)
    rows = json.loads(text)
    children: dict[int, list[int]] = {}
    for item in rows:
        if not valid_pid(item["pid"]) or not item["args"]:
            raise PermissionError("incomplete browser snapshot")
        children.setdefault(item["parent"], []).append(item["pid"])
    candidates = {managed_pid}
    pending = [managed_pid]
    while pending:
        for child in children.get(pending.pop(), ()):
            if child not in candidates:
                candidates.add(child)
                pending.append(child)
    for item in rows:
        pid = item["pid"]
        argv = _windows_argv(item["args"])
        created = (item["ticks"] - 116444736000000000) // 10
        if pid in candidates:
            if not item["exe"]:
                raise PermissionError("missing browser image")
            # CIM can round. Only the potential launch tree warrants an exact kernel lookup.
            try:
                exact = birth_us(pid)
            except ProcessLookupError:
                continue
            if abs(created - exact) >= 1000:
                raise ValueError("stale process snapshot")
            created = exact
        elif not any("user-data-dir" in arg.lower() for arg in argv):
            continue
        yield Process(pid, created, item["exe"] or "", argv, item["parent"])


def _win_user(kernel: Any, security: Any, handle: ctypes.c_void_p) -> Any:
    """Keep TOKEN_USER and its embedded SID alive only for the in-memory owner comparison."""
    token = ctypes.c_void_p()
    if not security.OpenProcessToken(handle, 0x0008, ctypes.byref(token)):  # TOKEN_QUERY only
        raise PermissionError
    try:
        size = ctypes.c_ulong()
        security.GetTokenInformation(token, 1, None, 0, ctypes.byref(size))  # TokenUser
        if not ctypes.sizeof(ctypes.c_void_p) < size.value <= 4096:
            raise OSError
        info = ctypes.create_string_buffer(size.value)
        if not security.GetTokenInformation(token, 1, info, len(info), ctypes.byref(size)):
            raise OSError
        return info
    finally:
        kernel.CloseHandle(token)


def windows_tree_owned(tree: tuple[Process, ...]) -> bool:
    """Check SID and exact generation on the same handle for just the attributed root and helpers."""
    if not tree:
        return False
    security = _win_dll("advapi32")
    with _win_handle(os.getpid()) as (kernel, handle):
        current = _win_user(kernel, security, handle)
    for proc in tree:
        with _win_handle(proc.pid) as (kernel, handle):
            if _win_birth(kernel, handle) != proc.created_us:
                return False
            owner = _win_user(kernel, security, handle)
            # TOKEN_USER starts with SID_AND_ATTRIBUTES.Sid; the backing buffers own both pointers.
            if not security.EqualSid(ctypes.c_void_p.from_buffer(current), ctypes.c_void_p.from_buffer(owner)):
                return False
    return True


def _darwin_argv(pid: int) -> tuple[str, ...]:
    # KERN_PROCARGS2 starts with argc, the exec path and NUL padding. Do not retain the environment.
    mib = (ctypes.c_int * 3)(1, 49, pid)
    buf = ctypes.create_string_buffer(1024 * 1024)
    size = ctypes.c_size_t(len(buf))
    if ctypes.CDLL(None).sysctl(mib, 3, buf, ctypes.byref(size), None, 0):
        raise OSError
    data = buf.raw[: size.value]
    count = struct.unpack_from("=i", data)[0]
    if not 0 < count <= 4096:
        raise ValueError
    offset = data.index(b"\0", 4)
    args = data[offset:].lstrip(b"\0").split(b"\0", count)
    if len(args) <= count:
        raise ValueError
    return tuple(os.fsdecode(item) for item in args[:count])


def _darwin_browsers() -> Iterator[Process]:
    rows = _system_output(["/bin/ps", "-axww", "-o", "pid=,comm="])
    lib = ctypes.CDLL("/usr/lib/libproc.dylib")
    for line in rows.splitlines():
        number, name = line.strip().split(None, 1)
        if Path(name).name.lower() not in BROWSER_NAMES:
            continue
        pid = int(number)
        try:
            born, parent, uid = _darwin_stat(pid)
            if uid != _primitive(os, "geteuid")():
                continue
            buf = ctypes.create_string_buffer(4096)
            if lib.proc_pidpath(pid, buf, len(buf)) <= 0:
                raise OSError
            args = _darwin_argv(pid)
            if _darwin_stat(pid)[0] == born:
                yield Process(pid, born, os.fsdecode(buf.value), args, parent)
        except ProcessLookupError:
            continue


def browser_processes(managed_pid: int) -> tuple[Process, ...]:
    if sys.platform == "win32":
        return tuple(_windows_browsers(managed_pid))
    if sys.platform == "darwin":
        return tuple(_darwin_browsers())
    if sys.platform.startswith("linux"):
        return tuple(_linux_browsers())
    raise OSError("unsupported process table")


# END_BLOCK_PROCESS_IDENTITY
# START_BLOCK_ENDPOINT_OWNER


def _linux_owns(rows: Iterable[str], inodes: set[int], port: int, peer: int | None) -> bool:
    local = f"0100007F:{port:04X}"
    listeners, connections = [], []
    for line in rows:
        cols = line.split()
        if len(cols) < 10 or cols[1] not in {local, f"00000000:{port:04X}"}:
            continue
        ours = cols[1] == local and int(cols[9]) in inodes
        if cols[3] == "0A":
            listeners.append(ours)
        elif peer is not None and cols[3] == "01" and cols[2] == f"0100007F:{peer:04X}":
            connections.append(ours)
    return listeners == [True] and (peer is None or connections == [True])


def _windows_owns(data: bytes, pid: int, port: int, peer: int | None) -> bool:
    count = struct.unpack_from("<I", data)[0]
    listeners, connections = [], []
    # MIB_TCPROW_OWNER_PID, network-order port fields.
    for i in range(count):
        state, addr, local, remote, remote_port, owner = struct.unpack_from("<6I", data, 4 + 24 * i)
        if socket.ntohs(local & 65535) != port or addr not in (0, 0x0100007F):
            continue
        ours = addr == 0x0100007F and owner == pid
        if state == 2:
            listeners.append(ours)
        elif state == 5 and peer is not None and remote == addr and socket.ntohs(remote_port & 65535) == peer:
            connections.append(ours)
    return listeners == [True] and (peer is None or connections == [True])


def _darwin_owns(output: str, pid: int, port: int, peer: int | None) -> bool:
    endpoint = f"127.0.0.1:{port}"
    owner, name = "", ""
    listeners, connections = [], []
    for line in output.splitlines():
        if line.startswith("p"):
            owner = line[1:]
        elif line.startswith("f"):
            name = ""
        elif line.startswith("n"):
            name = line[1:]
        elif line == "TST=LISTEN" and name in (endpoint, f"*:{port}"):
            listeners.append(name == endpoint and owner == str(pid))
        elif line == "TST=ESTABLISHED" and peer is not None and name == f"{endpoint}->127.0.0.1:{peer}":
            connections.append(owner == str(pid))
    return listeners == [True] and (peer is None or connections == [True])


def owns_endpoint(proc: Process, port: int, peer: int | None = None) -> bool:
    """The unique IPv4 loopback listener and, when given, the exact accepted TCP connection."""
    if sys.platform == "win32":
        table = _win_dll("iphlpapi").GetExtendedTcpTable
        size = ctypes.c_ulong()
        if table(None, ctypes.byref(size), False, socket.AF_INET, 5, 0) != 122 or size.value > 16 * 1024 * 1024:
            return False
        buf = ctypes.create_string_buffer(size.value)
        if table(buf, ctypes.byref(size), False, socket.AF_INET, 5, 0):
            return False
        return _windows_owns(buf.raw, proc.pid, port, peer)
    if sys.platform == "darwin":
        output = _system_output(["/usr/sbin/lsof", "-nP", f"-i4TCP:{port}", "-FpfnT"])
        return _darwin_owns(output, proc.pid, port, peer)
    if sys.platform.startswith("linux"):
        sockets = set()
        for fd in (Path("/proc") / str(proc.pid) / "fd").iterdir():
            try:
                link = os.readlink(fd)
            except FileNotFoundError:
                continue
            if match := re.fullmatch(r"socket:\[(\d+)\]", link):
                sockets.add(int(match[1]))
        with Path("/proc/net/tcp").open(encoding="ascii") as stream:
            return _linux_owns(stream, sockets, port, peer)
    return False


# END_BLOCK_ENDPOINT_OWNER
# START_BLOCK_PINNED_SHUTDOWN


def _darwin_token(proc: Process) -> Any:
    """Use the task *name* right only for its opaque kernel identity, never for browser memory."""
    lib = ctypes.CDLL(None)
    system = ctypes.CDLL("/usr/lib/libproc.dylib")
    caller = ctypes.c_uint32.in_dll(lib, "mach_task_self_")
    name = ctypes.c_uint32()
    if lib.task_name_for_pid(caller, proc.pid, ctypes.byref(name)):
        raise PermissionError
    try:
        token = (ctypes.c_uint32 * 8)()
        count = ctypes.c_uint32(len(token))
        if lib.task_info(name, 15, token, ctypes.byref(count)) or count.value != len(token):  # TASK_AUDIT_TOKEN
            raise OSError
        buf = ctypes.create_string_buffer(4096)
        if system.proc_pidpath_audittoken(token, buf, len(buf)) <= 0:
            raise OSError
        if os.fsdecode(buf.value) != proc.executable or birth_us(proc.pid) != proc.created_us:
            raise ProcessLookupError
        return token
    finally:
        lib.mach_port_deallocate(caller, name)


def _darwin_signal(token: Any, force: bool) -> None:
    # libproc checks the opaque token (including the PID generation) in the kernel.
    library = ctypes.CDLL("/usr/lib/libproc.dylib")
    if library.proc_signal_with_audittoken(token, _primitive(signal, "SIGKILL" if force else "SIGTERM")):
        raise OSError


def signal_tree(tree: tuple[Process, ...], *, force: bool) -> None:
    """Pin every already attributed member first. There is deliberately no kill(pid) fallback."""
    if not tree or any(not valid_pid(p.pid) or p.pid == os.getpid() for p in tree):
        raise ValueError("unsafe process")
    root = tree[0]
    if (
        Path(root.executable).name.lower() not in BROWSER_NAMES
        or "--remote-debugging-address=127.0.0.1" not in root.argv
        or not any(re.fullmatch(r"--ru-marketplace-instance=[0-9a-f]{32}", a) for a in root.argv)
    ):
        raise ValueError("missing managed process")
    parents = {root.pid}
    for proc in tree[1:]:
        if proc.parent not in parents or proc.executable != root.executable or proc.created_us < root.created_us:
            raise ValueError("not a browser helper")
        parents.add(proc.pid)
    with ExitStack() as stack:
        if sys.platform == "win32":
            handles = []
            for proc in tree:
                kernel, handle = stack.enter_context(_win_handle(proc.pid, terminate=True))
                if _win_birth(kernel, handle) != proc.created_us:
                    raise ProcessLookupError
                handles.append(handle)
            for handle in reversed(handles):
                if not kernel.TerminateProcess(handle, 1):
                    raise OSError
        elif sys.platform.startswith("linux"):
            descriptors = []
            for proc in tree:
                fd = _primitive(os, "pidfd_open")(proc.pid)
                stack.callback(os.close, fd)
                if birth_us(proc.pid) != proc.created_us or os.readlink(f"/proc/{proc.pid}/exe") != proc.executable:
                    raise ProcessLookupError
                descriptors.append(fd)
            sig = getattr(signal, "SIGKILL" if force else "SIGTERM")
            for fd in reversed(descriptors):
                _primitive(signal, "pidfd_send_signal")(fd, sig)
        elif sys.platform == "darwin":
            tokens = [_darwin_token(proc) for proc in tree]
            for token in reversed(tokens):
                _darwin_signal(token, force)
        else:
            raise OSError("no pinned process handle")


# END_BLOCK_PINNED_SHUTDOWN
