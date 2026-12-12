"""Offline tests for the unified marketplace server.

The unified server is a mount point, so its tests assert two things: every
installed connector's tools appear under their own names, and a connector that
fails to import is skipped rather than sinking the server.
"""

from __future__ import annotations

import asyncio

from marketplace_connector import server


def test_all_installed_sources_are_mounted():
    tools = asyncio.run(server.mcp.list_tools())
    names = {t.name for t in tools}

    # One definitive tool per installed source. Selfchecks are no longer
    # mounted (they are operator-only diagnostics for `marketplace-mcp doctor`),
    # so a source's mount marker is the first model-facing tool it guarantees.
    expected_markers = {
        "wb_search",
        "ozon_card",
        "yandex_search",
        "detmir_card",
        "avito_search",
        "taobao_search",
        "megamarket_search",
        "lamoda_card",
        "dns_search",
        "citilink_search",
        "regard_search",
        "compday_search",
        "bit28_search",
        "mvideo_search",
        "eldorado_search",
        "priceru_search",
        "youla_search",
        "kns_search",
        "nix_search",
        "onlinetrade_search",
        "vkusvill_search",
        "globus_search",
        "magnit_search",
        "lenta_search",
        "auchan_search",
        "metro_search",
        "pyaterochka_search",
        "perekrestok_search",
        "av_search",
        "dixy_search",
        "lavka_search",
        "yandex_eda_search",
        "uteka_search",
        "zdravcity_search",
        "eapteka_search",
        "apteka_search",
        "chitaigorod_search",
        "petrovich_search",
        "vseinstrumenti_search",
        "goldapple_search",
        "domlenta_search",
        "baucenter_search",
        "maxidom_search",
        "lemanapro_search",
        "plati_search",
        "ggsel_search",
        "wmcentre_search",
        "funpay_search",
        "playerok_search",
        "compare_prices",
    }
    missing = expected_markers - names
    assert not missing, f"sources not mounted: {missing}"


def test_tool_names_keep_their_source_prefixes():
    tools = asyncio.run(server.mcp.list_tools())
    names = {t.name for t in tools}

    assert "wb_search" in names
    assert "ozon_card" in names
    assert "avito_seller" in names
    assert "taobao_search" in names
    assert "compare_prices" in names


def test_the_mounted_count_matches_the_imported_sources():
    tools = asyncio.run(server.mcp.list_tools())
    names = {t.name for t in tools}
    # 121 mounted tools across 52 servers, plus marketplace_sources and
    # marketplace_health, which this server owns rather than mounts.
    # Operator-only *_selfcheck diagnostics are not MCP tools.
    own = {"marketplace_sources", "marketplace_health"}
    assert own <= names
    assert len(tools) == 123, f"expected 121 mounted tools + 2 own, got {len(tools)}"
    assert len(names - own) == 121


def test_marketplace_sources_reports_what_mounted():
    """A skipped source must be visible to the client, not just to stderr."""
    result = asyncio.run(server.marketplace_sources())

    assert result.mounted_count == 52
    assert result.skipped_count == 0
    assert "wildberries" in result.mounted
    assert "citilink" in result.mounted
    assert "aliexpress" in result.mounted
    assert "cian" in result.mounted
    assert result.capabilities["cian"]["requires_cdp"] is True
    assert result.capabilities["cian"]["text_search"] is False
    assert result.skipped == {}
    assert result.server_version == server.SERVER_VERSION
    assert result.capabilities["taobao"]["currency"] == "cny"
    assert result.capabilities["taobao"]["requires_login"] is True
    assert result.capabilities["wildberries"]["text_search"] is True


def test_marketplace_sources_capabilities_mark_skipped_sources(monkeypatch):
    monkeypatch.setattr(server, "_MOUNTED", ["wildberries"])
    monkeypatch.setattr(server, "_SKIPPED", {"ozon": "missing"})

    result = asyncio.run(server.marketplace_sources())

    assert result.capabilities["ozon"]["mounted"] is False
    assert result.capabilities["wildberries"]["mounted"] is True


def test_marketplace_sources_surfaces_a_skipped_source(monkeypatch):
    """Simulate the broken-install case the defensive import exists for."""
    monkeypatch.setattr(server, "_MOUNTED", ["wildberries"])
    monkeypatch.setattr(server, "_SKIPPED", {"taobao": "ModuleNotFoundError: No module named 'playwright'"})

    result = asyncio.run(server.marketplace_sources())

    assert result.mounted == ["wildberries"]
    assert result.skipped_count == 1
    assert "playwright" in result.skipped["taobao"]
