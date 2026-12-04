"""Offline tests for local fleet diagnostics (R-CLI-DOCTOR)."""

from __future__ import annotations

import ast
import json
from dataclasses import dataclass
from pathlib import Path

import mcp_core.sources as sources_mod
import pytest
from mcp_core.doctor import DoctorReport, format_doctor_text, run_doctor
from mcp_core.transport.cdp_port import write_persisted_port
from mcp_core.transport.cdp_probe import CdpPortState, CdpProbe


@dataclass(frozen=True)
class _FakeSpec:
    name: str
    kind: str
    access: str
    requires_cdp: bool
    card_tool: str | None = "x_card"
    categories: tuple[str, ...] = ()


@pytest.mark.req("R-CLI-DOCTOR.inventory")
def test_inventory_reads_sources_registry_dynamically(tmp_path: Path) -> None:
    report = run_doctor(
        check_cdp=False,
        probe_live=False,
        env={},
        profile_dir=tmp_path,
    )
    assert isinstance(report, DoctorReport)
    marketplace_specs = [s for s in sources_mod.SOURCES if s.kind == "marketplace"]
    assert report.sources.total == len(marketplace_specs)
    assert report.sources.http + report.sources.hybrid + report.sources.cdp == len(marketplace_specs)
    assert report.sources.cdp == sum(1 for s in marketplace_specs if s.requires_cdp or s.access == "cdp")
    assert report.sources.compare_capable == len(sources_mod.COMPARE_SOURCES)
    assert report.python_version
    assert report.mcp_core_version
    assert report.package_version
    # Must serialize cleanly to JSON.
    dumped = json.loads(report.model_dump_json())
    assert dumped["sources"]["total"] == len(marketplace_specs)


@pytest.mark.req("R-CLI-DOCTOR.inventory")
def test_inventory_dynamically_tracks_added_sources_and_categories(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    synthetic = (
        _FakeSpec("store_a", "marketplace", "anonymous_http", False, categories=("grocery",)),
        _FakeSpec("store_b", "marketplace", "anonymous_http", False, categories=("grocery", "diy")),
        _FakeSpec("store_c", "marketplace", "http_or_cdp", False, categories=("general",)),
        _FakeSpec("store_d", "marketplace", "cdp", True, categories=("pharmacy",)),
        _FakeSpec("compare", "profile", "", False, card_tool=None),
    )
    monkeypatch.setattr(sources_mod, "SOURCES", synthetic)
    monkeypatch.setattr(sources_mod, "COMPARE_SOURCES", ("store_a", "store_b", "store_c", "store_d"))

    report = run_doctor(check_cdp=False, env={}, profile_dir=tmp_path)
    assert report.sources.total == 4
    assert report.sources.http == 2
    assert report.sources.hybrid == 1
    assert report.sources.cdp == 1
    assert report.sources.by_tier == {"http": 2, "hybrid": 1, "cdp": 1}
    assert report.sources.by_category == {"diy": 1, "general": 1, "grocery": 2, "pharmacy": 1}


@pytest.mark.req("R-CLI-DOCTOR.cdp-safe")
def test_cdp_unreachable_when_chrome_closed_never_crashes(tmp_path: Path) -> None:
    def _closed(host: str, port: int) -> CdpProbe:
        return CdpProbe(CdpPortState.UNREACHABLE, failure="ConnectionRefusedError")

    report = run_doctor(
        check_cdp=True,
        env={"CHROME_CDP_PORT": "9222"},
        profile_dir=tmp_path,
        cdp_probe_fn=_closed,
    )
    assert report.cdp.checked is True
    assert report.cdp.reachable is False
    assert report.cdp.state == "unreachable"
    assert report.cdp.port == 9222
    assert report.cdp.browser_version is None
    assert report.cdp.advice
    assert any("marketplace-mcp config --client" in step for step in report.next_steps)


@pytest.mark.req("R-CLI-DOCTOR.cdp-safe")
def test_cdp_reuses_persisted_ready_port_from_cdp_port_json(tmp_path: Path) -> None:
    assert write_persisted_port(tmp_path, 9225, host="127.0.0.1")

    def _probe(host: str, port: int) -> CdpProbe:
        if port == 9225:
            return CdpProbe(CdpPortState.READY, version="Chrome/158.0.0.0")
        return CdpProbe(CdpPortState.HELD)

    report = run_doctor(
        check_cdp=True,
        env={},
        profile_dir=tmp_path,
        cdp_probe_fn=_probe,
    )
    assert report.cdp.reachable is True
    assert report.cdp.state == "ready"
    assert report.cdp.port == 9225
    assert report.cdp.used_persisted_port is True
    assert report.cdp.browser_version == "Chrome/158.0.0.0"


@pytest.mark.req("R-CLI-DOCTOR.cdp-safe")
def test_cdp_explicit_port_and_held_conflict_and_probe_exception(tmp_path: Path) -> None:
    def _held(host: str, port: int) -> CdpProbe:
        return CdpProbe(CdpPortState.HELD)

    held = run_doctor(
        check_cdp=True,
        env={"CHROME_CDP_PORT": "9333"},
        profile_dir=tmp_path,
        cdp_probe_fn=_held,
    )
    assert held.cdp.reachable is False
    assert held.cdp.state == "held"
    assert held.cdp.port == 9333
    assert held.cdp.advice is not None and "9333" in held.cdp.advice

    def _boom(host: str, port: int) -> CdpProbe:
        raise OSError("unexpected socket failure")

    safe = run_doctor(
        check_cdp=True,
        env={},
        profile_dir=tmp_path,
        cdp_probe_fn=_boom,
    )
    assert safe.cdp.reachable is False
    assert safe.cdp.state == "unreachable"


@pytest.mark.req("R-CLI-DOCTOR.no-secrets-no-stdout")
def test_feature_flags_boolean_only_and_zero_secret_or_path_leakage(tmp_path: Path) -> None:
    secret_env = {
        "WB_API_KEY": "SUPER_SECRET_WB_TOKEN_999111",
        "OZON_CLIENT_ID": "88442211",
        "OZON_API_KEY": "SUPER_SECRET_OZON_KEY_777333",
        "YANDEX_MARKET_API_KEY": "SUPER_SECRET_YM_KEY_555444",
        "AVITO_CLIENT_ID": "SUPER_SECRET_AVITO_ID_222111",
        "AVITO_CLIENT_SECRET": "SUPER_SECRET_AVITO_SEC_666777",
        "COMPARE_AUTO_CBR_FX": "1",
        "MCP_PRICE_HISTORY": "1",
        "MCP_PRICE_HISTORY_DB": r"C:\Users\secret_owner\private\prices.sqlite3",
        "CHROME_SCRAPING_PROFILE": r"C:\Users\secret_owner\AppData\Local\Chrome-Scraping",
        "MCP_HTTP_CORS": "true",
        "MCP_HTTP_AUTH_TOKEN": "SUPER_SECRET_BEARER_888999",
    }

    report = run_doctor(check_cdp=False, probe_live=False, env=secret_env, profile_dir=tmp_path)
    assert report.features.official_apis_configured == {
        "wildberries": True,
        "ozon": True,
        "yandex_market": True,
        "avito": True,
    }
    for value in report.features.official_apis_configured.values():
        assert type(value) is bool
    assert report.features.cbr_fx_enabled is True
    assert report.features.price_history_db_configured is True
    assert report.features.http_cors_enabled is True

    text = format_doctor_text(report)
    raw_json = report.model_dump_json()
    combined = text + "\n" + raw_json
    for key, val in secret_env.items():
        if key in {"COMPARE_AUTO_CBR_FX", "MCP_PRICE_HISTORY", "MCP_HTTP_CORS"}:
            continue
        assert val not in combined, f"Leaked {key} value"
        assert val[:8] not in combined, f"Leaked {key} prefix"
    assert "secret_owner" not in combined
    assert "prices.sqlite3" not in combined
    assert str(tmp_path) not in combined


@pytest.mark.req("R-CLI-DOCTOR.no-secrets-no-stdout")
def test_price_history_zero_override_and_partial_official_api_flags(tmp_path: Path) -> None:
    env = {
        "OZON_CLIENT_ID": "12345678",
        "AVITO_CLIENT_ID": "only_client_id_no_secret",
        "MCP_PRICE_HISTORY": "0",
        "MCP_PRICE_HISTORY_DB": "/tmp/disabled.sqlite3",
        "COMPARE_AUTO_CBR_FX": "0",
    }
    report = run_doctor(check_cdp=False, env=env, profile_dir=tmp_path)
    assert report.features.official_apis_configured == {
        "wildberries": False,
        "ozon": False,
        "yandex_market": False,
        "avito": False,
    }
    assert report.features.price_history_db_configured is False
    assert report.features.cbr_fx_enabled is False
    combined = report.model_dump_json() + format_doctor_text(report)
    assert "12345678" not in combined
    assert "only_client_id_no_secret" not in combined
    assert "/tmp/disabled.sqlite3" not in combined
    assert len(report.features.partial_official_api_warnings) == 2


@pytest.mark.req("R-CLI-DOCTOR.no-secrets-no-stdout")
def test_live_probe_and_browser_version_scrub_env_secrets_and_control_chars(tmp_path: Path) -> None:
    env = {
        "YANDEX_API_KEY": "ym_alias_secret_token_424242",
        "MARKETPLACE_PRICE_HISTORY_DB": "/private/owner/watchlist.sqlite3",
        "MARKETPLACE_SOURCES": "wb, @grocery, ignored_unknown_token",
    }

    def _dirty_cdp(host: str, port: int) -> CdpProbe:
        return CdpProbe(
            CdpPortState.READY,
            version="Chrome/158\x1b[31m\x00 ym_alias_secret_token_424242",
        )

    def _leaky_live() -> dict[str, object]:
        return {
            "summary": "checked with ym_alias_secret_token_424242",
            "nested": ["db=/private/owner/watchlist.sqlite3", {"auth": "Bearer live_bearer_xyz987"}],
        }

    report = run_doctor(
        check_cdp=True,
        probe_live=True,
        env=env,
        profile_dir=tmp_path,
        cdp_probe_fn=_dirty_cdp,
        live_probe_fn=_leaky_live,
    )
    assert report.features.official_apis_configured["yandex_market"] is True
    assert report.features.price_history_db_configured is True
    assert report.features.selected_sources == ["wildberries", "@grocery"]
    assert report.live_probe.executed is True
    assert report.live_probe.status == "ok"
    assert report.cdp.browser_version is not None
    assert "\x00" not in report.cdp.browser_version
    assert "\x1b" not in report.cdp.browser_version

    combined = report.model_dump_json() + format_doctor_text(report)
    assert "ym_alias_secret_token_424242" not in combined
    assert "watchlist.sqlite3" not in combined
    assert "live_bearer_xyz987" not in combined
    assert "ignored_unknown_token" not in combined

    def _failing_live() -> dict[str, object]:
        raise RuntimeError("boom ym_alias_secret_token_424242")

    err_report = run_doctor(
        check_cdp=False,
        probe_live=True,
        env=env,
        profile_dir=tmp_path,
        live_probe_fn=_failing_live,
    )
    assert err_report.live_probe.status == "error"
    assert "ym_alias_secret_token_424242" not in err_report.live_probe.summary


@pytest.mark.req("R-CLI-DOCTOR.no-secrets-no-stdout")
def test_live_probe_handles_cyclic_and_deeply_nested_structures_safely(tmp_path: Path) -> None:
    env = {"WB_API_KEY": "secret_cycle_token_999888"}
    cyclic_dict: dict[str, object] = {"summary": "ok secret_cycle_token_999888"}
    cyclic_dict["self"] = cyclic_dict
    cyclic_list: list[object] = ["secret_cycle_token_999888"]
    cyclic_list.append(cyclic_list)
    cyclic_dict["loop_list"] = cyclic_list

    deep: dict[str, object] = {"leaf": "secret_cycle_token_999888"}
    for _ in range(60):
        deep = {"child": deep}
    cyclic_dict["deep"] = deep

    report = run_doctor(
        check_cdp=False,
        probe_live=True,
        env=env,
        profile_dir=tmp_path,
        live_probe_fn=lambda: cyclic_dict,
    )
    assert report.live_probe.status == "ok"
    assert report.live_probe.details["self"] == "<cycle>"
    combined = report.model_dump_json() + format_doctor_text(report)
    assert "secret_cycle_token_999888" not in combined


@pytest.mark.req("R-CLI-DOCTOR.no-secrets-no-stdout")
def test_doctor_module_has_no_print_or_stdout_writes() -> None:
    src = Path(__file__).resolve().parents[1] / "src" / "mcp_core" / "doctor.py"
    tree = ast.parse(src.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "print":
            pytest.fail("doctor.py must not call print()")
        if isinstance(node, ast.Attribute) and node.attr == "stdout":
            pytest.fail("doctor.py must not write to sys.stdout")
