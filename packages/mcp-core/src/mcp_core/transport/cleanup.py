"""Two-phase cleanup for a closed inventory of project-owned service artifacts."""
# START_MODULE_CONTRACT
# PURPOSE: Report local resources and reclaim only explicitly approved, unchanged stale project state.
# SCOPE: No arbitrary roots, globs supplied by callers, recursive deletion or reading audit/recording contents.
# DEPENDS: mcp_core.lifecycle,transport.cdp_port,transport.lifecycle; stdlib.
# LINKS: M-SAFE-CLEANUP; M-BROWSER-LIFECYCLE; M-PROCESS-LIFECYCLE; M-DOCTOR; R-MANAGED-LIFECYCLE.cleanup.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# Retention: Explicit day thresholds for unused temporary recording, audit and eval directories.
# _inventory / _describe: Discover only fixed producer names and check age, identity, ownership and liveness.
# _empty_stop_lock: Require an older managed launch and no active leases before legacy partial-lock recovery.
# Plan.public: A path-free projection, never a reusable write instruction.
# plan_cleanup: Non-mutating inventory for CLI and doctor, including space and lease budgets.
# apply_cleanup: Require a preview and re-derive each eligible object before deletion or shutdown.
# format_plan: Render the same safe preview in both CLIs.
# END_MODULE_MAP

from __future__ import annotations

import os
import re
import shutil
import sys
import time
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from itertools import islice
from pathlib import Path
from typing import Any

from mcp_core import lifecycle as native
from mcp_core.transport import cdp_port
from mcp_core.transport import lifecycle as browser

_DAY = 86400
_MAX_ITEMS = 512
_LOCK_ADVICE = (
    "Stop-lock ownership is unverified. Wait for shutdown to finish, then retry "
    "`marketplace-mcp cleanup --artifacts --dry-run`. If still blocked, review the managed launch and lock."
)
_PORT_TEMP = re.compile(r"\.cdp-port\.(?:[a-z0-9_]{8}|[1-9][0-9]{0,9}(?:\.[0-9a-f]{32})?)\.tmp")
_PREFLIGHT = re.compile(r"live-preflight-[a-z0-9_]{8}")
_TEMPORARY = re.compile(r"(?:temp|tmp)-[a-z0-9_]{8}")
_DIRECTORIES = frozenset({"live-preflight", "recording", "audit", "eval"})


@dataclass(frozen=True)
class Retention:
    recording_days: int | None = None
    audit_days: int | None = None
    eval_days: int | None = None

    def __post_init__(self) -> None:
        for days in (self.recording_days, self.audit_days, self.eval_days):
            if days is not None and (type(days) is not int or not 1 <= days <= 36500):
                raise ValueError("retention must be between 1 and 36500 days")


@dataclass(frozen=True)
class Artifact:
    kind: str
    path: Path = field(repr=False)
    state: str
    size: int = 0
    identity: tuple[int, ...] = field(default=(), repr=False)
    marker: tuple[int, ...] = field(default=(), repr=False)

    @property
    def removable(self) -> bool:
        return self.state == "stale" and bool(self.identity)

    @property
    def blocked_gate(self) -> bool:
        return self.kind == "stop-lock" and self.state not in {"stale", "recent", "in-use"}

    def public(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "state": self.state,
            "bytes": self.size,
            "action": "remove" if self.removable else "keep",
            **({"advice": _LOCK_ADVICE} if self.blocked_gate else {}),
        }


@dataclass(frozen=True)
class Plan:
    inspection: browser.Inspection | None
    artifacts: tuple[Artifact, ...]
    retention: Retention
    free_bytes: int | None
    complete: bool

    @property
    def stop(self) -> bool:
        state = self.inspection
        return bool(state and state.owned and state.orphaned and not state.leases.active and not state.leases.stopping)

    def public(self) -> dict[str, Any]:
        candidates = [artifact for artifact in self.artifacts if artifact.removable]
        return {
            "dry_run": True,
            "complete": self.complete,
            "browser": self.inspection.public() if self.inspection else None,
            "browser_action": "stop" if self.stop else "keep",
            "artifacts": [item.public() for item in self.artifacts],
            "temp_free_bytes": self.free_bytes,
            "reclaimable_bytes": sum(item.size for item in candidates),
            "candidates": len(candidates) + int(self.stop),
        }


# START_BLOCK_IDENTIFIED_ARTIFACTS


def _checkout() -> Path | None:
    # An installed wheel has no checkout. Never guess based on the invocation directory.
    module = Path(__file__).absolute()
    if len(module.parents) < 6:
        return None
    root = module.parents[5]
    if module.relative_to(root).as_posix() != "packages/mcp-core/src/mcp_core/transport/cleanup.py":
        return None
    if browser.safe_directory(root) and (root / "scripts" / "live_check.py").is_file():
        return root
    return None


def _temp_root() -> Path | None:
    # tempfile.gettempdir() may test writability by creating a file. A preview never does that.
    paths = [os.environ.get(name) for name in ("TMPDIR", "TEMP", "TMP")]
    if sys.platform != "win32":
        paths.append("/private/tmp" if sys.platform == "darwin" else "/tmp")
    return next((Path(p) for p in paths if p and browser.safe_directory(Path(p), owned=False)), None)


def _inventory(profile: Path | None, checkout: Path | None, temp: Path | None) -> Iterator[tuple[Path, str]]:
    if profile is not None and browser.safe_directory(profile) and browser.dedicated_profile(profile):
        root = profile / browser.STATE_DIR
        yield cdp_port.port_file_path(profile), "cdp-port"
        for entry in profile.glob(".cdp-port.*.tmp"):
            if _PORT_TEMP.fullmatch(entry.name):
                yield entry, "cdp-port-temp"
        if browser.safe_directory(root):
            # A legacy partial gate needs its launch record as evidence until after its removal.
            yield root / browser.GATE, "stop-lock"
            yield root / browser.LAUNCH, "browser-metadata"
            for entry in root.iterdir():
                if browser.LEASE_NAME.fullmatch(entry.name):
                    yield entry, "browser-lease"
                elif re.fullmatch(r"write-[a-z0-9_]{8}\.tmp", entry.name):
                    yield entry, "state-temp"
    temps = {temp} if temp is not None else set()
    if checkout is not None and browser.safe_directory(checkout):
        yield checkout / ".live-budget.json.lock", "budget-lock"
        yield checkout / ".live-metrics.lock", "metrics-lock"
        temps.add(checkout / ".tmp" / "live")
        for parent, kind in ((".live-recordings", "recording"), (".live-audit", "audit"), (".tmp/eval", "eval")):
            directory = checkout / parent
            if browser.safe_directory(directory):
                for entry in directory.iterdir():
                    if browser.safe_directory(entry):
                        yield entry, kind
                        if kind == "audit" and re.fullmatch(r"[0-9]{1,10}", entry.name):
                            for run in entry.iterdir():
                                if re.fullmatch(r"[ABC][0-9]{1,10}", run.name) and browser.safe_directory(run):
                                    yield run / "audit.json.tmp", "audit-temp"
    for directory in sorted(temps):
        if browser.safe_directory(directory, owned=False):
            for entry in directory.glob("live-preflight-*"):
                if _PREFLIGHT.fullmatch(entry.name):
                    yield entry, "live-preflight"


def _protected(path: Path, env: Mapping[str, str]) -> bool:
    # A DB or operator-configured ledger is never disposable, even with an unfortunate filename.
    for name in ("MCP_PRICE_HISTORY_DB", "MARKETPLACE_PRICE_HISTORY_DB", "LIVE_BUDGET_LEDGER"):
        value = env.get(name)
        if value:
            protected = Path(os.path.abspath(os.path.expanduser(value)))
            if path == protected or path in protected.parents:
                return True
    return False


def _port_state(path: Path, temporary: bool, age: float) -> str:
    raw = browser.read_service_file(path, 4096)
    if temporary:
        producer = path.name.split(".")[2]
        if producer.isdecimal() and native.pid_exists(int(producer)):
            return "in-use"
        if not raw:
            return "stale" if age >= _DAY else "recent"
    data = cdp_port.parse_port_record(raw)
    if not data:
        return "invalid"
    if not cdp_port.project_port_record(data):
        return "unverified"
    if age < _DAY or data["updated_at"] > time.time() + 1:
        return "recent"
    if data["pid"] is not None and native.pid_exists(data["pid"]):
        return "in-use"
    if not temporary and not cdp_port.is_loopback_port_free(data["host"], data["port"]):
        return "in-use"
    return "stale"


def _empty_stop_lock(path: Path, identity: tuple[int, ...], age: float, env: Mapping[str, str]) -> Artifact:
    """A legacy interrupted PID write left no writer to probe. Age alone cannot authorize removal."""
    refused = Artifact("stop-lock", path, "unverified")
    if age <= 2 * browser.MAX_STOP_SECONDS or browser.read_service_file(path, 32) != b"":
        return refused
    record = path.parent / browser.LAUNCH
    if _protected(record, env):
        return refused
    try:
        launch_identity = browser.file_identity(record)
        if launch_identity[3] > identity[3]:
            return refused
        check = browser.inspect_browser(env=env, profile_dir=path.parent.parent)
        if (
            not check.launch
            or not (check.owned or check.state == "stale")
            or check.launch.created_us * 1000 > identity[3]
            or check.leases.active
            or not check.leases.stopping
            or browser.file_identity(record) != launch_identity
            or browser.file_identity(path) != identity
        ):
            return refused
    except FileNotFoundError:
        return refused
    # Pin both objects to the preview. Replacing either invalidates this exact recovery.
    return Artifact("stop-lock", path, "stale", identity=identity, marker=launch_identity)


def _file_state(path: Path, kind: str, age: float) -> str:
    if kind in {"cdp-port", "cdp-port-temp"}:
        return _port_state(path, kind == "cdp-port-temp", age)
    if kind == "browser-metadata":
        launch = browser.read_launch(path.parent.parent)
        if native.pid_exists(launch.pid) or browser._leases(path.parent).active:
            return "in-use"
        return "stale" if age >= 60 else "recent"
    if kind == "browser-lease":
        pid, _ = browser.read_lease(path)
        if native.pid_exists(pid):
            return "in-use"
        return "stale" if age >= 60 else "recent"
    if kind == "state-temp":
        raw = browser.read_service_file(path)
        if raw:
            try:
                pid, _ = browser.read_lease(path)
            except ValueError:
                pid = browser.parse_launch(raw, path.parent.parent).pid
            if native.pid_exists(pid):
                return "in-use"
        return "stale" if age >= _DAY else "recent"
    raw = browser.read_service_file(path, 32)
    if kind == "metrics-lock":
        # metrics_snapshot.take_lock has no PID and explicitly expires this empty lock after 300s.
        if raw:
            return "invalid"
        return "stale" if age >= 300 else "recent"
    if kind not in {"budget-lock", "stop-lock"} or not re.fullmatch(rb"[1-9][0-9]{0,9}\r?\n", raw):
        return "invalid"
    if not native.valid_pid(int(raw)) or native.pid_exists(int(raw)):
        return "in-use"
    return "stale" if age > 60 else "recent"


def _directory(path: Path, kind: str, retention: Retention) -> Artifact:
    if not browser.safe_directory(path):
        return Artifact(kind, path, "protected")
    info = path.lstat()
    identity = info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns
    age = time.time() - info.st_mtime
    entries = list(islice(path.iterdir(), 2))
    if kind == "live-preflight":
        marker = path / "write-check"
        if entries != [marker] or browser.read_service_file(marker, 16) not in (b"preflight\n", b"preflight\r\n"):
            return Artifact(kind, path, "protected")
        checked = browser.file_identity(marker)
        expired = age >= _DAY and time.time() - checked[3] / 1e9 >= _DAY
        return Artifact(kind, path, "stale" if expired else "recent", checked[2], identity, checked)
    # Private evidence is never inferred disposable from its age. Only empty, explicitly temporary
    # directories below the three project-owned roots participate in the opt-in retention policy.
    days = {"recording": retention.recording_days, "audit": retention.audit_days, "eval": retention.eval_days}[kind]
    if entries or days is None or not _TEMPORARY.fullmatch(path.name):
        return Artifact(kind, path, "retained")
    return Artifact(kind, path, "stale" if age >= days * _DAY else "recent", 0, identity)


def _describe(path: Path, kind: str, retention: Retention, env: Mapping[str, str]) -> Artifact | None:
    try:
        if _protected(path, env) or not browser.safe_directory(path.parent, owned=kind != "live-preflight"):
            return Artifact(kind, path, "protected")
        if kind in _DIRECTORIES:
            return _directory(path, kind, retention)
        identity = browser.file_identity(path)
        age = time.time() - identity[3] / 1e9
        if kind == "stop-lock" and not identity[2]:
            return _empty_stop_lock(path, identity, age, env)
        if kind == "audit-temp":
            # A crashed writer may have left evidence. Only an empty staging file can expire.
            expired = not identity[2] and retention.audit_days is not None and age >= retention.audit_days * _DAY
            state = "stale" if expired else "retained"
        else:
            state = _file_state(path, kind, age)
        return Artifact(kind, path, state, identity[2], identity)
    except FileNotFoundError:
        return None
    except (OSError, ValueError, TypeError, RecursionError):
        return Artifact(kind, path, "invalid")


# END_BLOCK_IDENTIFIED_ARTIFACTS
# START_BLOCK_CLEANUP_PLAN


def plan_cleanup(
    *,
    processes: bool = True,
    artifacts: bool = True,
    retention: Retention = Retention(),
    env: Mapping[str, str] | None = None,
    profile_dir: str | Path | None = None,
    check_profile: bool = True,
) -> Plan:
    """A preview contains no arbitrary deletion roots or CLI-supplied process IDs."""
    settings = os.environ if env is None else env
    profile = browser._profile(settings, profile_dir) if check_profile and browser._local_host(settings) else None
    inspection = browser.inspect_browser(env=settings, profile_dir=profile_dir) if processes and check_profile else None
    if not artifacts:
        return Plan(inspection, (), retention, None, True)
    objects = []
    complete = True
    free = None
    try:
        temp = _temp_root()
        if temp is not None:
            free = shutil.disk_usage(temp).free
        for i, (path, kind) in enumerate(_inventory(profile, _checkout(), temp)):
            if i >= _MAX_ITEMS:
                complete = False
                break
            candidate = _describe(path, kind, retention, settings)
            if candidate is not None:
                objects.append(candidate)
                if candidate.blocked_gate:
                    complete = False
    except (OSError, ValueError):
        complete = False
    return Plan(inspection, tuple(objects), retention, free, complete)


def _remove(artifact: Artifact, retention: Retention) -> bool:
    path = artifact.path
    if not artifact.removable or artifact != _describe(path, artifact.kind, retention, os.environ):
        return False
    if artifact.kind in _DIRECTORIES:
        if artifact.marker:
            browser._unlink_same(path / "write-check", artifact.marker)
        if not browser.safe_directory(path) or (path.stat().st_dev, path.stat().st_ino) != artifact.identity[:2]:
            return False
        path.rmdir()  # never recursive: a concurrent arrival is a refusal, not collateral damage
    else:
        if artifact.kind == "browser-metadata" and (path.parent / browser.GATE).exists():
            return False  # Never retire the launch proof beneath a remaining or newly created gate.
        browser._unlink_same(path, artifact.identity)
    return True


async def apply_cleanup(plan: Plan, *, timeout_s: float = 20.0) -> dict[str, Any]:
    """Intersect the preview with a fresh allowlist. No new object enters this apply."""
    if not plan.complete:
        blocked = any(item.blocked_gate for item in plan.artifacts)
        return {
            "ok": False,
            "dry_run": False,
            "removed": 0,
            "skipped": plan.public()["candidates"] + int(blocked),
            "browser": None,
            **({"advice": _LOCK_ADVICE} if blocked else {}),
        }
    removed = skipped = 0
    process = None
    if plan.stop and plan.inspection and plan.inspection.launch:
        process = await browser.stop_browser(timeout_s=timeout_s, expected=plan.inspection.launch, orphaned_only=True)
        if not process["ok"]:
            skipped += 1
    chosen = [item for item in plan.artifacts if item.removable]
    if chosen:
        fresh = plan_cleanup(processes=False, retention=plan.retention)
        current = set(fresh.artifacts) if fresh.complete else set()
        for item in chosen:
            try:
                if item in current and _remove(item, plan.retention):
                    removed += 1
                    continue
            except (OSError, ValueError):
                pass
            skipped += 1
    return {
        "ok": skipped == 0 and plan.complete,
        "dry_run": False,
        "browser": process,
        "removed": removed,
        "skipped": skipped,
    }


def format_plan(report: Mapping[str, Any]) -> str:
    lines = [
        f"Cleanup (dry-run): {report['candidates']} candidate(s); {report['reclaimable_bytes']} reclaimable bytes; "
        f"temp free bytes: {report['temp_free_bytes'] if report['temp_free_bytes'] is not None else 'unknown'}."
    ]
    if state := report.get("browser"):
        lines.append(
            f"  Browser: {state['state']}; owned={state['owned']} pid={state['pid']} age_s={state['age_s']} "
            f"orphaned={state['orphaned']} -> {report['browser_action']}"
        )
        if state.get("responsive") is False:
            lines.append("  Managed Chrome is unresponsive on its verified CDP endpoint.")
        lines.append(
            f"  Active leases: {state['active_leases']}; stale: {state['stale_leases']}; "
            f"handoff seconds remaining: {state['handoff_remaining_s']}"
        )
    for i, item in enumerate(report["artifacts"], 1):
        lines.append(f"  {i}. {item['kind']} ({item['state']}, {item['bytes']} bytes) -> {item['action']}")
        if item.get("advice"):
            lines.append(f"     {item['advice']}")
    if not report["complete"]:
        lines.append("  Inventory incomplete; refusing to apply.")
    return "\n".join(lines)


# END_BLOCK_CLEANUP_PLAN
