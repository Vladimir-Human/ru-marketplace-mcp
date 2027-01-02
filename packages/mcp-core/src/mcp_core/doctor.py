"""Self-contained local fleet diagnostic runner for ru-marketplace-mcp.

Inspects runtime versions, dynamically registered marketplace source inventory
from ``mcp_core.sources``, read-only local Chrome CDP reachability (respecting
``CHROME_CDP_PORT`` and persisted ``.cdp-port.json`` via ``cdp_port.py``), and
opt-in feature flags without ever leaking secret values, machine paths, or
writing to ``stdout``.
"""

# START_MODULE_CONTRACT
# PURPOSE: Run local read-only fleet diagnostics and format structured JSON/text reports without stdout writes or secret leakage.
# SCOPE: Runtime versions, dynamic source + browser provider inventory, safe CDP and cleanup previews, boolean-only opt-in feature flags, next-step hints.
# DEPENDS: pydantic; mcp_core.__version__, redact, sources, transport.cdp_port, transport.cdp_probe, transport.cleanup, transport.providers; stdlib collections.abc, os, pathlib, re, sys, typing.
# LINKS: M-DOCTOR; M-SAFE-CLEANUP; R-MANAGED-LIFECYCLE.diagnostics; M-SOURCES; M-CDP-PORT; M-CDP-PROBE; M-REDACT; R-CLI-DOCTOR.inventory; R-CLI-DOCTOR.cdp-safe; R-CLI-DOCTOR.no-secrets-no-stdout; R-STDOUT; M-PROVIDERS; R-BROWSER-PROVIDER; R-DSH-BROWSER; R-DIAGNOSTIC-REDACTION.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# SourceInventory: Dynamic counts of registered marketplace sources by access tier and category.
# CdpStatus: Read-only local Chrome CDP endpoint reachability and safe remediation advice.
# FeatureFlags: Strictly boolean opt-in feature flags (official APIs, CBR FX, price history, HTTP CORS) with zero secret values.
# LiveProbeStatus: Optional caller-injected live probe outcome (skipped by default).
# DoctorReport: JSON-serializable top-level diagnostic snapshot.
# _browser_providers / _provider_lines: Source-filtered browser capability and fallback decisions without navigation.
# run_doctor: Collect versions, source counts, CDP reachability, feature flags and actionable next steps.
# format_doctor_text: Render a crisp plain-text report from DoctorReport without calling print().
# END_MODULE_MAP

from __future__ import annotations

import os
import re
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from mcp_core import __version__ as MCP_CORE_VERSION
from mcp_core import sources as _sources
from mcp_core.redact import SECRET_ENV_VARS, redact_error_text, redact_value
from mcp_core.trace_export import observability_status
from mcp_core.transport import cdp_port as _cdp_port
from mcp_core.transport.cdp_probe import CdpPortState, CdpProbe, held_port_advice, probe_cdp_port
from mcp_core.transport.cleanup import format_plan, plan_cleanup

_TRUTHY_ENV: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_FALSY_ENV: frozenset[str] = frozenset({"0", "false", "no", "off"})
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f\u200e\u200f\u202a-\u202e\u2066-\u2069]")

__all__ = [
    "CdpStatus",
    "DoctorReport",
    "FeatureFlags",
    "LiveProbeStatus",
    "SourceInventory",
    "format_doctor_text",
    "run_doctor",
]


# START_BLOCK_MODELS


class SourceInventory(BaseModel):
    """Dynamic counts computed straight from ``mcp_core.sources``."""

    total: int = Field(default=0, description="Total registered marketplace sources (excluding profile servers).")
    http: int = Field(default=0, description="Pure Tier-1 anonymous HTTP sources.")
    hybrid: int = Field(default=0, description="HTTP/GraphQL-first sources with optional Chrome CDP fallback.")
    cdp: int = Field(default=0, description="Sources that strictly require Chrome CDP.")
    compare_capable: int = Field(default=0, description="Sources participating in cross-marketplace comparison.")
    by_tier: dict[str, int] = Field(default_factory=dict, description="Source counts grouped by access tier.")
    by_category: dict[str, int] = Field(default_factory=dict, description="Source counts grouped by declared category.")


class CdpStatus(BaseModel):
    """Safe read-only summary of local Chrome CDP availability."""

    checked: bool = Field(default=False, description="Whether CDP reachability was probed.")
    reachable: bool = Field(default=False, description="True only when /json/version answered READY.")
    state: str = Field(default="skipped", description="ready, held, unreachable, or skipped.")
    host: str = Field(default="127.0.0.1", description="Configured CDP loopback/target host.")
    port: int = Field(default=_cdp_port.DEFAULT_CDP_PORT, description="Active or configured CDP TCP port.")
    used_persisted_port: bool = Field(
        default=False, description="True when a READY port from .cdp-port.json was reused."
    )
    browser_version: str | None = Field(default=None, description="Browser string from /json/version when READY.")
    advice: str | None = Field(default=None, description="Safe next step when Chrome is closed or port is held.")


class FeatureFlags(BaseModel):
    """Boolean-only opt-in feature indicators; never carries secret values or local paths."""

    official_apis_configured: dict[str, bool] = Field(
        default_factory=dict,
        description="Per-provider boolean indicating whether required runtime official API credentials are set.",
    )
    cbr_fx_enabled: bool = Field(default=False, description="True when COMPARE_AUTO_CBR_FX is truthy.")
    price_history_db_configured: bool = Field(
        default=False,
        description="True when opt-in local SQLite price history is enabled via environment variables.",
    )
    http_cors_enabled: bool = Field(default=False, description="True when MCP_HTTP_CORS is truthy.")
    selected_sources: list[str] | None = Field(
        default=None,
        description="Canonical source subset from MARKETPLACE_SOURCES, or None when all sources are enabled.",
    )
    partial_official_api_warnings: list[str] = Field(
        default_factory=list,
        description="Safe env-var-name hints when only half of a two-key official API credential pair is set.",
    )


class LiveProbeStatus(BaseModel):
    """Status of optional live checks (strictly off unless requested)."""

    requested: bool = Field(default=False, description="Whether live probing was requested.")
    executed: bool = Field(default=False, description="Whether a live probe actually ran.")
    status: str = Field(default="skipped", description="skipped, ok, error, or unavailable.")
    summary: str = Field(default="", description="Short redacted outcome summary.")
    details: dict[str, Any] = Field(default_factory=dict, description="Optional structured probe metadata.")


class DoctorReport(BaseModel):
    """JSON-serializable local fleet diagnostic report."""

    python_version: str
    platform: str
    mcp_core_version: str
    package_version: str
    sources: SourceInventory
    cdp: CdpStatus
    features: FeatureFlags
    browser_providers: dict[str, dict[str, Any]] = Field(
        default_factory=dict,
        description="Preflight per selected browser-backed source, not a live site check.",
    )
    observability: dict[str, Any] = Field(
        default_factory=dict, description="Local and optional external trace sinks, without paths or endpoints."
    )
    cleanup: dict[str, Any] = Field(default_factory=dict, description="Read-only managed Chrome and cleanup preview.")
    live_probe: LiveProbeStatus = Field(default_factory=LiveProbeStatus)
    next_steps: list[str] = Field(default_factory=list)


# END_BLOCK_MODELS

# START_BLOCK_COLLECTORS


def _package_version() -> str:
    return MCP_CORE_VERSION


def _collect_source_inventory() -> SourceInventory:
    marketplace_specs = [spec for spec in _sources.SOURCES if getattr(spec, "kind", "marketplace") == "marketplace"]
    http_count = 0
    hybrid_count = 0
    cdp_count = 0
    category_counts: dict[str, int] = {}

    for spec in marketplace_specs:
        access = str(getattr(spec, "access", "") or "").strip().lower()
        requires_cdp = bool(getattr(spec, "requires_cdp", False))
        if requires_cdp or access == "cdp":
            cdp_count += 1
        elif access in {"http_or_cdp", "graphql_or_cdp"}:
            hybrid_count += 1
        else:
            http_count += 1

        raw_cats = getattr(spec, "categories", ()) or ()
        for category in raw_cats:
            cat = str(category).strip().lower()
            if cat:
                category_counts[cat] = category_counts.get(cat, 0) + 1

    sorted_categories = dict(sorted(category_counts.items()))
    return SourceInventory(
        total=len(marketplace_specs),
        http=http_count,
        hybrid=hybrid_count,
        cdp=cdp_count,
        compare_capable=len(_sources.COMPARE_SOURCES),
        by_tier={"http": http_count, "hybrid": hybrid_count, "cdp": cdp_count},
        by_category=sorted_categories,
    )


def _has_non_empty(env: Mapping[str, str], *keys: str) -> bool:
    return any(bool((env.get(key) or "").strip()) for key in keys)


def _is_truthy(env: Mapping[str, str], key: str) -> bool:
    return (env.get(key) or "").strip().lower() in _TRUTHY_ENV


def _parse_selected_sources(env: Mapping[str, str]) -> list[str] | None:
    raw = (env.get("MARKETPLACE_SOURCES") or "").strip()
    if not raw:
        return None
    result: list[str] = []
    seen: set[str] = set()
    for chunk in raw.split(","):
        token = chunk.strip().lower()
        if not token:
            continue
        if token.startswith("@") and len(token) <= 33 and token[1:].replace("_", "").isalnum():
            canonical = token
        else:
            cleaned = token.replace("-", "_")
            canonical = _sources.ALIASES.get(token, _sources.ALIASES.get(cleaned, cleaned))
            if canonical not in _sources.MOUNTABLE:
                continue
        if canonical not in seen:
            seen.add(canonical)
            result.append(canonical)
    return result


def _collect_feature_flags(env: Mapping[str, str]) -> FeatureFlags:
    wb_ok = _has_non_empty(env, "WB_API_KEY")
    ozon_id = _has_non_empty(env, "OZON_CLIENT_ID")
    ozon_key = _has_non_empty(env, "OZON_API_KEY")
    ym_ok = _has_non_empty(env, "YANDEX_MARKET_API_KEY", "YANDEX_API_KEY")
    avito_id = _has_non_empty(env, "AVITO_CLIENT_ID")
    avito_sec = _has_non_empty(env, "AVITO_CLIENT_SECRET")

    partial_warnings: list[str] = []
    if ozon_id != ozon_key:
        partial_warnings.append("Ozon official API requires both OZON_CLIENT_ID and OZON_API_KEY.")
    if avito_id != avito_sec:
        partial_warnings.append("Avito official API requires both AVITO_CLIENT_ID and AVITO_CLIENT_SECRET.")

    hist_flag = (env.get("MCP_PRICE_HISTORY") or "").strip().lower()
    if hist_flag in _FALSY_ENV:
        price_history_configured = False
    else:
        price_history_configured = (
            hist_flag in _TRUTHY_ENV
            or _has_non_empty(env, "MCP_PRICE_HISTORY_DB")
            or _has_non_empty(env, "MARKETPLACE_PRICE_HISTORY_DB")
        )

    return FeatureFlags(
        official_apis_configured={
            "wildberries": bool(wb_ok),
            "ozon": bool(ozon_id and ozon_key),
            "yandex_market": bool(ym_ok),
            "avito": bool(avito_id and avito_sec),
        },
        cbr_fx_enabled=_is_truthy(env, "COMPARE_AUTO_CBR_FX"),
        price_history_db_configured=bool(price_history_configured),
        http_cors_enabled=_is_truthy(env, "MCP_HTTP_CORS"),
        selected_sources=_parse_selected_sources(env),
        partial_official_api_warnings=partial_warnings,
    )


def _scrub_text(text: str, env: Mapping[str, str]) -> str:
    cleaned = text
    secrets = sorted(
        {
            val
            for key in (*SECRET_ENV_VARS, "MCP_HTTP_TENANT_ID", "MCP_PRICE_HISTORY_DB", "MARKETPLACE_PRICE_HISTORY_DB")
            for raw in (env.get(key) or "",)
            for val in (raw, raw.strip())
            if len(val) >= 6 and val not in "<redacted>"
        },
        key=len,
        reverse=True,
    )
    for secret in secrets:
        cleaned = cleaned.replace(secret, "<redacted>")
    return redact_error_text(cleaned)


_MAX_SCRUB_DEPTH = 40


def _scrub_value(
    value: Any,
    env: Mapping[str, str],
    *,
    _seen: set[int] | None = None,
    _depth: int = 0,
) -> Any:
    if isinstance(value, str):
        return _scrub_text(value, env)
    if _depth >= _MAX_SCRUB_DEPTH:
        return "<truncated>"
    if isinstance(value, (Mapping, list, tuple)):
        seen = set() if _seen is None else _seen
        obj_id = id(value)
        if obj_id in seen:
            return "<cycle>"
        seen.add(obj_id)
        try:
            if isinstance(value, Mapping):
                return {str(k): _scrub_value(v, env, _seen=seen, _depth=_depth + 1) for k, v in value.items()}
            return [_scrub_value(item, env, _seen=seen, _depth=_depth + 1) for item in value]
        finally:
            seen.discard(obj_id)
    return redact_value(value)


def _sanitize_browser_version(raw: str | None, env: Mapping[str, str]) -> str | None:
    if not raw:
        return None
    cleaned = _CONTROL_RE.sub("", _scrub_text(raw, env)).strip()
    return cleaned[:120] if cleaned else None


def _check_cdp(
    *,
    check_cdp: bool,
    env: Mapping[str, str],
    profile_dir: str | Path | None,
    cdp_probe_fn: Callable[[str, int], CdpProbe] | None,
) -> CdpStatus:
    host = _cdp_port.host_from_env(env)
    configured_port = _cdp_port.port_from_env(env)
    if not check_cdp:
        return CdpStatus(checked=False, reachable=False, state="skipped", host=host, port=configured_port)

    probe_fn = (lambda h, p: probe_cdp_port(h, p, timeout_s=1.5)) if cdp_probe_fn is None else cdp_probe_fn
    env_profile = (env.get("CHROME_SCRAPING_PROFILE") or "").strip()
    resolved_profile: str | Path = (
        profile_dir if profile_dir is not None else (env_profile or _cdp_port.default_profile_dir())
    )
    is_loopback = host in _cdp_port.LOOPBACK_HOSTS

    try:
        resolved_port, probe, _ = _cdp_port.resolve_ready_port(
            host=host,
            current_port=configured_port,
            active_fallback_port=None,
            is_loopback=is_loopback,
            profile_dir=resolved_profile,
            probe_current=lambda: probe_fn(host, configured_port),
            probe_other=probe_fn,
            environ=env,
        )
    except Exception:
        return CdpStatus(
            checked=True,
            reachable=False,
            state="unreachable",
            host=host,
            port=configured_port,
            advice="Start the dedicated scraping Chrome with `marketplace-mcp browser start`.",
        )

    if probe.state is CdpPortState.READY:
        return CdpStatus(
            checked=True,
            reachable=True,
            state="ready",
            host=host,
            port=resolved_port,
            used_persisted_port=resolved_port != configured_port,
            browser_version=_sanitize_browser_version(probe.version, env),
        )
    if probe.state is CdpPortState.HELD:
        return CdpStatus(
            checked=True,
            reachable=False,
            state="held",
            host=host,
            port=resolved_port,
            advice=held_port_advice(host, resolved_port),
        )
    return CdpStatus(
        checked=True,
        reachable=False,
        state="unreachable",
        host=host,
        port=resolved_port,
        advice="Start the dedicated scraping Chrome with `marketplace-mcp browser start`.",
    )


def _run_live_probe(
    *,
    probe_live: bool,
    env: Mapping[str, str],
    live_probe_fn: Callable[[], dict[str, Any]] | None,
) -> LiveProbeStatus:
    if not probe_live:
        return LiveProbeStatus(
            requested=False,
            executed=False,
            status="skipped",
            summary="Offline mode; pass probe_live=True or run `marketplace-mcp doctor` for live connector checks.",
        )
    if live_probe_fn is None:
        return LiveProbeStatus(
            requested=True,
            executed=False,
            status="unavailable",
            summary="Live connector selfchecks run through `marketplace-mcp doctor [source]`.",
        )
    try:
        raw = live_probe_fn()
    except Exception as exc:
        return LiveProbeStatus(
            requested=True,
            executed=True,
            status="error",
            summary=_scrub_text(f"Live probe failed ({type(exc).__name__}): {exc}", env),
        )
    scrubbed = _scrub_value(raw, env) if isinstance(raw, Mapping) else {}
    safe_details = dict(scrubbed) if isinstance(scrubbed, Mapping) else {}
    return LiveProbeStatus(
        requested=True,
        executed=True,
        status="ok",
        summary=str(safe_details.get("summary") or "Live probe completed."),
        details=safe_details,
    )


def _browser_providers(
    env: Mapping[str, str],
    cdp: CdpStatus,
    selected: list[str] | None,
) -> dict[str, dict[str, Any]]:
    """Use only local metadata and the doctor’s existing endpoint result, never a new browser probe."""
    from mcp_core.transport.providers import browser_diagnostics

    enabled: set[str] = set()
    for token in selected or ():
        if token.startswith("@"):
            enabled.update(_sources.CATEGORY_PRESETS.get(token[1:], ()))
        else:
            enabled.add(token)

    rows = {}
    for spec in _sources.SOURCES:
        name = spec.name
        if spec.kind != "marketplace" or (selected is not None and name not in enabled):
            continue
        if _sources.source_route(name, env=env) in {"api", "unknown"}:
            continue
        info = browser_diagnostics(name, env=env, cdp_available=cdp.reachable if cdp.checked else None)
        # Adapter names are validated identifiers, but a caller can also register a private alias.
        info["providers"] = {_scrub_text(key, env): value for key, value in info["providers"].items()}
        rows[name] = _scrub_value(info, env)
    return rows


def _provider_lines(rows: Mapping[str, dict[str, Any]]) -> list[str]:
    """Group identical decisions while keeping source-specific capability gaps visible."""
    if not rows:
        return []
    groups: dict[str, list[str]] = {}
    capabilities: dict[str, str] = {}
    for source, row in rows.items():
        provider = row["provider"]
        requested = row["requested_provider"]
        if provider:
            state = "ready" if row["available"] else "unverified"
            label = f"{provider} ({state})"
            capabilities[provider] = ", ".join(row["capabilities"])
        else:
            label = f"{requested or 'none'} ({row['reason']})"
        if row["fallback_reason"]:
            label = f"{requested} ({row['fallback_reason']}) -> {label}"
        if row["missing_capabilities"]:
            label += "; primary missing: " + ", ".join(row["missing_capabilities"])
        if row["requires_login"]:
            label += "; login required"
        if row["active_session"] is not None:
            label += "; active session: " + ("yes" if row["active_session"] else "no")
        groups.setdefault(label, []).append(source)
    return [
        "",
        "Browser providers (preflight only):",
        *(f"  {', '.join(names)}: {decision}" for decision, names in groups.items()),
        *(f"  {name} capabilities: {caps}" for name, caps in capabilities.items()),
    ]


def _build_next_steps(inventory: SourceInventory, cdp: CdpStatus, features: FeatureFlags) -> list[str]:
    steps: list[str] = []
    if cdp.checked and not cdp.reachable:
        if cdp.state == "held" and cdp.advice:
            steps.append(cdp.advice)
        else:
            steps.append(
                f"Start scraping Chrome (`marketplace-mcp browser start`) to unlock {inventory.cdp} CDP-only sources "
                f"({inventory.http} HTTP-only sources work without Chrome)."
            )
    steps.extend(features.partial_official_api_warnings)
    steps.append(
        "Generate a client config snippet: `marketplace-mcp config --client cursor` (or claude-desktop, codex)."
    )
    if not features.cbr_fx_enabled:
        steps.append("Optional: set `COMPARE_AUTO_CBR_FX=1` for official CBR EUR/RUB customs estimates.")
    if not features.price_history_db_configured:
        steps.append("Optional: set `MCP_PRICE_HISTORY=1` to record opt-in local SQLite price history.")
    return steps


# END_BLOCK_COLLECTORS

# START_BLOCK_PUBLIC_API


# START_CONTRACT: run_doctor
# PURPOSE: Run local fleet diagnostics and return a secret-free, JSON-serializable DoctorReport.
# INPUTS: check_cdp toggle, probe_live toggle, optional env mapping, optional profile_dir and injectable probe seams.
# OUTPUTS: DoctorReport containing versions, dynamic source inventory, safe CDP status, boolean feature flags and next steps.
# SIDE_EFFECTS: Read-only loopback HTTP /json/version probe and .cdp-port.json read when check_cdp=True; zero Chrome launch, zero stdout.
# END_CONTRACT: run_doctor
def run_doctor(
    *,
    check_cdp: bool = True,
    probe_live: bool = False,
    env: Mapping[str, str] | None = None,
    profile_dir: str | Path | None = None,
    cdp_probe_fn: Callable[[str, int], CdpProbe] | None = None,
    live_probe_fn: Callable[[], dict[str, Any]] | None = None,
) -> DoctorReport:
    """Inspect local runtime, registered sources, Chrome CDP, and opt-in features."""
    source_env = os.environ if env is None else env
    inventory = _collect_source_inventory()
    cdp_status = _check_cdp(
        check_cdp=check_cdp,
        env=source_env,
        profile_dir=profile_dir,
        cdp_probe_fn=cdp_probe_fn,
    )
    features = _collect_feature_flags(source_env)
    live_status = _run_live_probe(probe_live=probe_live, env=source_env, live_probe_fn=live_probe_fn)
    next_steps = _build_next_steps(inventory, cdp_status, features)
    cleanup = plan_cleanup(env=source_env, profile_dir=profile_dir, check_profile=check_cdp).public()
    managed = cleanup["browser"]
    if managed and managed["owned"] and cdp_status.checked and managed["port"] == cdp_status.port:
        managed["responsive"] = cdp_status.reachable
    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"

    return DoctorReport(
        python_version=py_ver,
        platform=sys.platform,
        mcp_core_version=MCP_CORE_VERSION,
        package_version=_package_version(),
        sources=inventory,
        cdp=cdp_status,
        features=features,
        browser_providers=_browser_providers(source_env, cdp_status, features.selected_sources),
        observability=observability_status(source_env),
        cleanup=cleanup,
        live_probe=live_status,
        next_steps=next_steps,
    )


def format_doctor_text(report: DoctorReport) -> str:
    """Format a DoctorReport into crisp human-readable text without writing to stdout."""
    lines: list[str] = [
        "ru-marketplace-mcp doctor",
        f"  Python:      {report.python_version} ({report.platform})",
        f"  Package:     ru-marketplace-mcp {report.package_version} (mcp-core {report.mcp_core_version})",
        "",
        "Sources:",
        (
            f"  Registered:  {report.sources.total} total "
            f"({report.sources.http} http, {report.sources.hybrid} hybrid, {report.sources.cdp} cdp; "
            f"{report.sources.compare_capable} compare-capable)"
        ),
    ]
    if report.sources.by_category:
        cats = ", ".join(f"{name}={count}" for name, count in report.sources.by_category.items())
        lines.append(f"  Categories:  {cats}")

    endpoint = f"{_cdp_port.url_host(report.cdp.host)}:{report.cdp.port}"
    cdp_detail = report.cdp.state
    if report.cdp.reachable and report.cdp.browser_version:
        cdp_detail = f"ready ({report.cdp.browser_version})"
    if report.cdp.used_persisted_port:
        cdp_detail += " [persisted fallback port]"
    lines.extend(["", "Chrome CDP:", f"  Endpoint:    {endpoint} -> {cdp_detail}"])
    if report.cdp.advice:
        lines.append(f"  Advice:      {report.cdp.advice}")
    lines.extend(_provider_lines(report.browser_providers))
    if report.observability:
        state = report.observability
        lines.append(f"Traces: local={state.get('local')}, external={state.get('external')}")
    if report.cleanup:
        lines.extend(["", format_plan(report.cleanup)])

    api_flags = ", ".join(
        f"{provider}={'yes' if configured else 'no'}"
        for provider, configured in report.features.official_apis_configured.items()
    )
    selected_label = (
        ", ".join(report.features.selected_sources) if report.features.selected_sources is not None else "all"
    )
    lines.extend(
        [
            "",
            "Opt-in Features:",
            f"  Official APIs:  {api_flags}",
            f"  CBR auto FX:    {'enabled' if report.features.cbr_fx_enabled else 'disabled'}",
            f"  Price history:  {'configured' if report.features.price_history_db_configured else 'disabled'}",
            f"  HTTP CORS:      {'enabled' if report.features.http_cors_enabled else 'disabled'}",
            f"  Source filter:  {selected_label}",
        ]
    )
    if report.live_probe.requested:
        lines.extend(["", f"Live Probe ({report.live_probe.status}):", f"  {report.live_probe.summary}"])
    if report.next_steps:
        lines.extend(["", "Next Steps:"])
        for step in report.next_steps:
            lines.append(f"  - {step}")
    return "\n".join(lines)


# END_BLOCK_PUBLIC_API
