"""Requested browser preferences and effective connector routes are distinct.

START_MODULE_CONTRACT
PURPOSE: Prove that browser preflight reports the existing web route without promising a transport change.
SCOPE: Offline metadata only, with explicit configuration and CDP availability; no connector or browser access.
DEPENDS: M-PROVIDERS; M-SOURCES; pytest.
LINKS: R-BROWSER-PROVIDER; R-CDP-CAPABILITY-TRUTH; R-OFFLINE.
END_MODULE_CONTRACT
START_MODULE_MAP
  test_*: Check preference compatibility, availability, HTTP-only and operation-dependent routes.
END_MODULE_MAP
"""

import pytest
from mcp_core.transport.providers import browser_diagnostics

STRATEGY = "MARKETPLACE_BROWSER_STRATEGY"
PROVIDER = "MARKETPLACE_BROWSER_PROVIDER"


@pytest.mark.req("R-BROWSER-PROVIDER", "R-CDP-CAPABILITY-TRUTH")
@pytest.mark.parametrize("source", ["ozon", "wildberries"])
@pytest.mark.parametrize(
    ("strategy", "preference"),
    [("browser_only", ["browser"]), ("browser_first", ["browser", "http"])],
)
def test_browser_preference_cannot_reorder_an_http_first_connector(source, strategy, preference):
    env = {STRATEGY: "auto", f"{STRATEGY}_{source.upper()}": strategy}
    row = browser_diagnostics(source, env=env, cdp_available=True)
    assert row["strategy"] == strategy and row["route_order"] == preference
    assert row["effective_route_order"] == ["http", "browser"]
    assert row["strategy_status"] == "incompatible" and row["strategy_reason"] == "fixed_http_first"
    assert row["provider"] == "chrome_cdp" and row["fallback_reason"] is None


@pytest.mark.req("R-BROWSER-PROVIDER")
def test_strategy_does_not_turn_provider_unavailability_into_an_http_fallback():
    env = {STRATEGY: "browser_only"}
    hybrid = browser_diagnostics("ozon", env=env, cdp_available=False)
    assert hybrid["route_order"] == [] and hybrid["effective_route_order"] == ["http"]
    assert hybrid["strategy_status"] == "incompatible" and hybrid["reason"] == "unavailable"
    browser = browser_diagnostics("dns", env=env, cdp_available=False)
    assert browser["effective_route_order"] == [] and browser["reason"] == "unavailable"


@pytest.mark.req("R-BROWSER-PROVIDER", "R-CDP-CAPABILITY-TRUTH")
@pytest.mark.parametrize("source", ["avito", "lamoda", "yandex_eda"])
def test_mixed_search_and_card_routes_do_not_promise_one_source_wide_order(source):
    row = browser_diagnostics(source, env={STRATEGY: "browser_only"}, cdp_available=True)
    assert row["effective_route_order"] is None
    assert row["strategy_status"] == "incompatible" and row["strategy_reason"] == "operation_dependent"


@pytest.mark.req("R-BROWSER-PROVIDER", "R-CDP-CAPABILITY-TRUTH")
@pytest.mark.parametrize("source", ["magnit", "wildberries"])
def test_http_only_ignores_browser_settings(source):
    env = {STRATEGY: "browser_only", PROVIDER: "unregistered", "WB_DOM_FALLBACK": "0"}
    row = browser_diagnostics(source, env=env)
    assert row["effective_route_order"] == ["http"] and row["strategy_status"] == "not_applicable"
    assert row["strategy_reason"] == row["reason"] == "http_only"
    assert row["strategy"] == "browser_only" and row["provider"] is None and not row["providers"]


@pytest.mark.req("R-BROWSER-PROVIDER", "R-CDP-CAPABILITY-TRUTH")
@pytest.mark.parametrize(
    ("source", "env", "expected"),
    [
        ("ozon", {}, ["http", "browser"]),
        ("ozon", {STRATEGY: "browser_only", STRATEGY + "_OZON": "auto"}, ["http", "browser"]),
        ("wildberries", {STRATEGY: "browser_only", "WB_TRANSPORT": "dom"}, ["browser"]),
        ("dns", {STRATEGY: "browser_only"}, ["browser"]),
    ],
)
def test_compatible_preferences_leave_native_web_routes_intact(source, env, expected):
    row = browser_diagnostics(source, env=env)
    assert row["effective_route_order"] == row["route_order"] == expected
    assert row["strategy_status"] == "compatible" and row["strategy_reason"] is None
    assert row["provider"] == "chrome_cdp" and row["available"] is None


@pytest.mark.req("R-BROWSER-PROVIDER", "R-DIAGNOSTIC-REDACTION")
def test_invalid_strategy_is_not_reported_as_a_compatible_default():
    row = browser_diagnostics("ozon", env={STRATEGY: "invalid-fixture-value"})
    assert row["strategy_status"] == row["strategy_reason"] == "invalid_configuration"
    assert row["effective_route_order"] == ["http"] and row["provider"] is None
    assert "invalid-fixture-value" not in str(row)


@pytest.mark.req("R-BROWSER-PROVIDER", "R-DIAGNOSTIC-REDACTION")
@pytest.mark.parametrize("provider", ["unregistered", "invalid-name!"])
def test_invalid_provider_cannot_replace_the_requested_strategy_or_expose_its_value(provider):
    env = {STRATEGY: "browser_only", PROVIDER: provider}
    for source in ("ozon", "magnit"):
        row = browser_diagnostics(source, env=env)
        assert row["strategy"] == "browser_only" and row["route_order"] == []
        assert row["effective_route_order"] == ["http"] and provider not in str(row)
        assert row["reason"] == ("http_only" if source == "magnit" else "invalid_configuration")


@pytest.mark.req("R-BROWSER-PROVIDER", "R-DIAGNOSTIC-REDACTION")
def test_selected_card_mode_does_not_change_the_whole_ozon_route():
    env = {STRATEGY: "browser_only", "OZON_API_MODE": "web", "OZON_OPEN_CARD_SKU": "12345678"}
    row = browser_diagnostics("ozon", env=env, cdp_available=True)
    assert row["effective_route_order"] is None and row["strategy_reason"] == "operation_dependent"
    assert row["strategy_status"] == "incompatible" and env["OZON_OPEN_CARD_SKU"] not in str(row)
