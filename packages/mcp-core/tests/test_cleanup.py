"""Real temporary service files, no production profile or external process."""
# START_MODULE_CONTRACT
# PURPOSE: Exercise both phases of the narrow artifact cleaner and doctor integration.
# SCOPE: Synthetic files and injected PID/listener and runtime locations only.
# DEPENDS: pytest; mcp_core.doctor,lifecycle,transport.cleanup,transport.cdp_port.
# LINKS: M-SAFE-CLEANUP; M-DOCTOR; R-MANAGED-LIFECYCLE.
# END_MODULE_CONTRACT

from __future__ import annotations

import json
import os
import time
from types import SimpleNamespace

import pytest
from mcp_core import doctor
from mcp_core.transport import cdp_port
from mcp_core.transport.cdp_probe import CdpPortState, CdpProbe


def age(path, days=8):
    old = time.time() - days * 86400
    os.utime(path, (old, old))
    return path


def stale(path, data=b""):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return age(path)


@pytest.fixture
def local(tmp_path, monkeypatch):
    from mcp_core import lifecycle
    from mcp_core.transport import cleanup

    profile, checkout, tmp = (tmp_path / name for name in ("Chrome-Scraping", "checkout", "temp"))
    for path in (profile, checkout, tmp):
        path.mkdir()
    state = SimpleNamespace(profile=profile, repo=checkout, temp=tmp, cleanup=cleanup, alive=set(), free=True)
    monkeypatch.setenv("CHROME_SCRAPING_PROFILE", str(profile))
    monkeypatch.setenv("CHROME_CDP_HOST", "127.0.0.1")
    monkeypatch.setattr(cdp_port, "default_profile_dir", lambda: profile)
    monkeypatch.setattr(cleanup, "_checkout", lambda: checkout)
    monkeypatch.setattr(cleanup, "_temp_root", lambda: tmp)
    monkeypatch.setattr(lifecycle, "pid_exists", lambda pid: pid in state.alive)
    monkeypatch.setattr(cdp_port, "is_loopback_port_free", lambda host, port: state.free)
    return state


@pytest.mark.req("R-MANAGED-LIFECYCLE.cleanup")
async def test_default_plan_does_not_mutate_and_apply_is_narrow_and_repeatable(local):
    p = local.profile
    assert cdp_port.write_persisted_port(p, 9223, pid=45321)
    port = age(cdp_port.port_file_path(p))
    temp = stale(p / ".cdp-port.abc_3456.tmp", port.read_bytes())
    lock = stale(local.repo / ".live-budget.json.lock", b"45321\n")
    preflight = local.temp / "live-preflight-abcd1234"
    stale(preflight / "write-check", b"preflight\n")
    age(preflight)
    fallback = local.repo / ".tmp" / "live" / "live-preflight-a123_d34"
    stale(fallback / "write-check", b"preflight\r\n")
    age(fallback)
    keep = [
        stale(p / "Cookies"),
        stale(p / "Default" / "Sessions" / "tab"),
        stale(p / ".cdp-port.notes.tmp", b"private"),
        stale(local.repo / ".live-budget.json"),
        stale(local.repo / "uv.lock"),
        stale(local.repo / "mcp.json"),
        stale(local.repo / "history.db"),
        stale(local.repo / ".live-audit" / "1" / "C1" / "audit.json"),
        stale(local.repo / ".live-recordings" / "private" / "case.json"),
        stale(local.repo / "eval" / "cases" / "one.json"),
        stale(local.repo / "tests" / "fixtures" / "data"),
        stale(local.temp / "live-preflight-abcd1235" / "write-check", b"other"),
        stale(local.temp / "live-preflight-abcd1236" / "private"),
    ]
    plan = local.cleanup.plan_cleanup()
    candidates = [port, temp, lock, preflight, fallback]
    assert all(item.exists() for item in candidates + keep)
    report = plan.public()
    assert report["dry_run"] and report["candidates"] == len(candidates)
    assert report["reclaimable_bytes"] >= port.stat().st_size * 2 and report["temp_free_bytes"] > 0
    assert "private" not in json.dumps(report) and str(p) not in json.dumps(report)
    applied = await local.cleanup.apply_cleanup(plan)
    assert applied["ok"] and applied["removed"] == len(candidates)
    assert all(not item.exists() for item in candidates) and all(item.exists() for item in keep)
    assert local.cleanup.plan_cleanup().public()["candidates"] == 0


@pytest.mark.req("R-MANAGED-LIFECYCLE.cleanup")
@pytest.mark.parametrize(
    "bad",
    [
        b"{",
        b"{}",
        b"[]",
        b"x" * 5000,
        b'{"port":false}',
        b'{"host":"outside.invalid","port":9223}',
        b'{"port":65536}',
        b'{"port":1234,"pid":-99}',
        b'{"port":9222,"port":9223}',
        b'{"port":9223,"updated_at":1e999}',
        b"[" * 1500 + b"]" * 1500,
    ],
)
async def test_invalid_port_metadata_is_reported_and_never_dialed_or_trusted(local, monkeypatch, bad):
    target = stale(cdp_port.port_file_path(local.profile), bad)
    monkeypatch.setattr(cdp_port, "is_loopback_port_free", lambda *args: pytest.fail("untrusted port"))
    assert cdp_port.read_persisted_port(local.profile) is None
    plan = local.cleanup.plan_cleanup()
    assert "invalid" in json.dumps(plan.public()) and not plan.public()["candidates"]
    await local.cleanup.apply_cleanup(plan)
    assert target.read_bytes() == bad


@pytest.mark.req("R-MANAGED-LIFECYCLE.cleanup")
@pytest.mark.parametrize("race", ["changed-file", "live-pid", "new-listener", "fresh-lock", "new-child"])
async def test_apply_revalidates_plan_and_never_cleans_new_entries(local, race):
    assert cdp_port.write_persisted_port(local.profile, 9223, pid=45321)
    port = age(cdp_port.port_file_path(local.profile))
    lock = stale(local.repo / ".live-budget.json.lock", b"45321\n")
    directory = local.temp / "live-preflight-87654321"
    marker = stale(directory / "write-check", b"preflight\n")
    age(directory)
    plan = local.cleanup.plan_cleanup(processes=False)
    assert plan.public()["candidates"] == 3
    new = stale(local.profile / ".cdp-port.ccdd1122.tmp")
    keep = [new]
    if race == "changed-file":
        stale(port, b"not-metadata")
        keep.append(port)
    if race == "live-pid":
        local.alive.add(45321)
        keep.extend([port, lock])
    if race == "new-listener":
        local.free = False
        keep.append(port)
    if race == "fresh-lock":
        lock.touch()
        keep.append(lock)
    if race == "new-child":
        keep.extend([stale(directory / "user-file"), marker])
    result = await local.cleanup.apply_cleanup(plan)
    assert not result["ok"] and result["skipped"] >= 1
    assert all(item.exists() for item in keep)


@pytest.mark.req("R-MANAGED-LIFECYCLE.cleanup")
async def test_links_unknown_files_and_configured_database_are_not_cleanup_targets(local, monkeypatch):
    protected = stale(local.repo / "history.db", b"45321\n")
    alias = local.repo / ".live-budget.json.lock"
    alias.hardlink_to(protected)
    db = stale(local.repo / ".live-metrics.lock")
    monkeypatch.setenv("MCP_PRICE_HISTORY_DB", str(db))
    state = local.profile / ".cdp-lifecycle"
    state.mkdir()
    unknown = stale(state / "user-notes.lock", b"45321\n")
    before = local.cleanup.plan_cleanup()
    assert before.public()["candidates"] == 0
    await local.cleanup.apply_cleanup(before)
    assert all(p.exists() for p in [alias, protected, db, unknown])


@pytest.mark.req("R-MANAGED-LIFECYCLE.cleanup")
async def test_age_and_dead_owner_required_for_lock_and_lease_cleanup(local):
    lock = local.repo / ".live-budget.json.lock"
    lock.write_bytes(b"45321\n")
    gate = stale(local.profile / ".cdp-lifecycle" / "stopping.lock", b"45678\n")
    local.alive.add(45678)
    assert not local.cleanup.plan_cleanup().public()["candidates"]
    age(lock)
    local.alive.clear()
    plan = local.cleanup.plan_cleanup()
    assert plan.public()["candidates"] == 2 and "stale" in json.dumps(plan.public())
    assert (await local.cleanup.apply_cleanup(plan))["ok"]
    assert not lock.exists() and not gate.exists()


@pytest.mark.req("R-MANAGED-LIFECYCLE.cleanup")
async def test_retention_is_opt_in_and_does_not_remove_saved_evidence(local):
    paths = [local.repo / name / "temp-12345678" for name in (".live-recordings", ".live-audit", ".tmp/eval")]
    for path in paths:
        path.mkdir(parents=True)
        age(path)
    case = stale(local.repo / ".tmp" / "eval" / "temp-12345679" / "saved.json", b"keep")
    age(case.parent)
    assert not local.cleanup.plan_cleanup().public()["candidates"]
    limits = local.cleanup.Retention(recording_days=7, audit_days=7, eval_days=10)
    plan = local.cleanup.plan_cleanup(retention=limits)
    assert plan.public()["candidates"] == 2
    assert (await local.cleanup.apply_cleanup(plan))["ok"]
    assert case.read_bytes() == b"keep" and paths[2].exists()
    assert not any(path.exists() for path in paths[:2])


@pytest.mark.req("R-MANAGED-LIFECYCLE.diagnostics")
def test_local_doctor_has_only_a_redacted_nonmutating_cleanup_summary(local):
    lock = stale(local.repo / ".live-budget.json.lock", b"45321\n")
    report = doctor.run_doctor(
        profile_dir=local.profile, env={}, cdp_probe_fn=lambda host, port: CdpProbe(CdpPortState.UNREACHABLE)
    )
    public = json.loads(report.model_dump_json())
    assert public["cleanup"]["candidates"] == 1 and public["cleanup"]["dry_run"]
    text = doctor.format_doctor_text(report)
    assert "Cleanup" in text and "stale" in text
    assert str(local.profile) not in text + report.model_dump_json() and lock.exists()


@pytest.mark.req("R-MANAGED-LIFECYCLE.cleanup")
@pytest.mark.parametrize(
    "payload",
    [
        b'{"port":9222,"port":9231}',
        b'{"port":9231,"pid":false}',
        b'{"port":9231,"pid":-1}',
        b'{"port":9231,"pid":' + b"[" * 1200 + b"]" * 1200 + b"}",
    ],
)
def test_ambiguous_or_deep_port_records_do_not_select_a_peer(tmp_path, payload):
    cdp_port.port_file_path(tmp_path).write_bytes(payload)
    assert cdp_port.read_persisted_port(tmp_path) is None


@pytest.mark.req("R-MANAGED-LIFECYCLE.diagnostics")
def test_doctor_local_reports_browser_and_temp_state_without_launching(tmp_path, monkeypatch):
    monkeypatch.setattr(cdp_port, "default_profile_dir", lambda: tmp_path)
    snapshot = doctor.run_doctor(
        profile_dir=tmp_path, env={}, cdp_probe_fn=lambda h, p: CdpProbe(CdpPortState.UNREACHABLE)
    )
    report = json.loads(snapshot.model_dump_json())["cleanup"]
    assert report["browser"]["state"] == "unmanaged" and report["browser"]["active_leases"] == 0
    assert report["temp_free_bytes"] is None or report["temp_free_bytes"] > 0
    assert not list(tmp_path.iterdir())


@pytest.mark.req("R-MANAGED-LIFECYCLE.cleanup")
async def test_foreign_state_named_like_a_temp_or_in_a_custom_profile_is_preserved(local, monkeypatch):
    disguised = stale(local.profile / ".cdp-lifecycle" / "write-12345678.tmp", b"keep private content")
    plan = local.cleanup.plan_cleanup()
    assert plan.public()["candidates"] == 0
    await local.cleanup.apply_cleanup(plan)
    assert disguised.read_bytes() == b"keep private content"
    custom = stale(local.temp / "foreign" / ".cdp-lifecycle" / "stopping.lock", b"45321\n")
    monkeypatch.setenv("CHROME_SCRAPING_PROFILE", str(custom.parent.parent))
    assert local.cleanup.plan_cleanup().public()["candidates"] == 0 and custom.exists()


@pytest.mark.req("R-MANAGED-LIFECYCLE.cleanup")
async def test_expired_audit_scratch_never_includes_private_audit_data(local):
    cycle = local.repo / ".live-audit" / "4"
    empty = stale(cycle / "A1" / "audit.json.tmp")
    private = stale(cycle / "B2" / "audit.json.tmp", b"private")
    saved = stale(cycle / "A1" / "audit.json", b"saved")
    assert local.cleanup.plan_cleanup().public()["candidates"] == 0
    plan = local.cleanup.plan_cleanup(retention=local.cleanup.Retention(audit_days=7))
    assert plan.public()["candidates"] == 1
    await local.cleanup.apply_cleanup(plan)
    assert not empty.exists() and private.exists() and saved.exists()
