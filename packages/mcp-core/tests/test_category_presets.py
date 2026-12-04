"""Offline tests for category source presets in mcp_core.sources and source_selection.

START_MODULE_CONTRACT
PURPOSE: Prove R-SOURCE-CATEGORY-PRESETS.registry and R-SOURCE-CATEGORY-PRESETS.selection:
         every marketplace SourceSpec declares categories, CATEGORY_PRESETS/KNOWN_CATEGORIES
         derive from the registry (including grocery ready for incoming grocery stores),
         MARKETPLACE_SOURCES expands @<category> presets cleanly, and unknown @presets fail loudly.
SCOPE: Pure registry inspection and env-based source_selection; no network, no connector imports.
DEPENDS: pytest; mcp_core.sources; mcp_core.source_selection.
LINKS: M-SOURCES; M-SOURCE-SELECTION; R-SOURCE-CATEGORY-PRESETS.
END_MODULE_CONTRACT
START_MODULE_MAP
  test_every_marketplace_declares_valid_categories: Verify categories on every marketplace SourceSpec.
  test_category_presets_derive_from_registry_and_include_grocery: Verify derived preset map.
  test_marketplace_sources_expands_category_presets: Verify @hardware, @electronics,ozon, @grocery in env.
  test_unknown_preset_raises_listing_valid_presets: Verify loud failure with valid preset names.
END_MODULE_MAP
"""

from __future__ import annotations

import pytest
from mcp_core import source_selection, sources
from mcp_core.source_selection import ENV_VAR, SourceSelectionError


@pytest.mark.req("R-SOURCE-CATEGORY-PRESETS", "R-SOURCE-CATEGORY-PRESETS.registry")
def test_every_marketplace_declares_valid_categories() -> None:
    expected_categories = {
        "general",
        "hardware",
        "electronics",
        "fashion",
        "kids",
        "classifieds",
        "real_estate",
        "cross_border",
        "aggregator",
        "grocery",
        "pharmacy",
        "books",
        "diy",
        "beauty",
        "digital",
    }
    assert expected_categories <= set(sources.KNOWN_CATEGORIES)

    marketplaces = [spec for spec in sources.SOURCES if spec.kind == "marketplace"]
    assert len(marketplaces) >= 51
    assert len(marketplaces) == len(sources.SOURCE_CATEGORIES)
    for spec in marketplaces:
        assert isinstance(spec.categories, tuple)
        assert spec.categories, f"{spec.name} must declare at least one category"
        assert set(spec.categories) <= set(sources.KNOWN_CATEGORIES), spec
        assert sources.SOURCE_CATEGORIES[spec.name] == spec.categories

    for spec in sources.SOURCES:
        if spec.kind == "profile":
            assert spec.categories == ()


@pytest.mark.req("R-SOURCE-CATEGORY-PRESETS", "R-SOURCE-CATEGORY-PRESETS.registry")
def test_category_presets_derive_from_registry_and_include_grocery() -> None:
    presets = sources.CATEGORY_PRESETS
    assert set(presets) == set(sources.KNOWN_CATEGORIES)
    assert set(presets["general"]) == {"wildberries", "ozon", "yandex_market", "megamarket"}
    assert set(presets["hardware"]) == {
        "dns",
        "citilink",
        "regard",
        "compday",
        "bit28",
        "kns",
        "nix",
        "onlinetrade",
        "vseinstrumenti",
    }
    assert set(presets["electronics"]) == {
        "dns",
        "citilink",
        "regard",
        "mvideo",
        "eldorado",
        "kns",
        "nix",
        "onlinetrade",
    }
    assert presets["fashion"] == ("lamoda",)
    assert presets["kids"] == ("detsky_mir",)
    assert set(presets["classifieds"]) == {"avito", "youla"}
    assert presets["real_estate"] == ("cian",)
    assert set(presets["cross_border"]) == {"taobao", "aliexpress"}
    assert presets["aggregator"] == ("priceru",)
    assert isinstance(presets["grocery"], tuple)
    assert {
        "vkusvill",
        "globus",
        "magnit",
        "lenta",
        "auchan",
        "metro",
        "pyaterochka",
        "perekrestok",
        "av",
        "dixy",
        "lavka",
        "yandex_eda",
    } <= set(presets["grocery"])
    assert set(presets["pharmacy"]) == {"uteka", "zdravcity", "eapteka", "apteka"}
    assert set(presets["books"]) == {"chitaigorod"}
    assert set(presets["diy"]) == {
        "petrovich",
        "vseinstrumenti",
        "domlenta",
        "baucenter",
        "maxidom",
        "lemanapro",
    }
    assert set(presets["beauty"]) == {"goldapple"}
    assert set(presets["digital"]) == {"plati", "ggsel", "wmcentre", "funpay", "playerok"}


@pytest.mark.req("R-SOURCE-CATEGORY-PRESETS", "R-SOURCE-CATEGORY-PRESETS.selection")
def test_marketplace_sources_expands_category_presets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV_VAR, "@hardware")
    assert source_selection.selected() == set(sources.CATEGORY_PRESETS["hardware"])

    monkeypatch.setenv(ENV_VAR, " @Electronics , ozon , WB , compare ")
    assert source_selection.selected() == set(sources.CATEGORY_PRESETS["electronics"]) | {
        "ozon",
        "wildberries",
        "compare",
    }

    monkeypatch.setenv(ENV_VAR, "@cross-border")
    assert source_selection.selected() == {"taobao", "aliexpress"}

    monkeypatch.setenv(ENV_VAR, "@grocery")
    assert source_selection.selected() == set(sources.CATEGORY_PRESETS["grocery"])

    monkeypatch.setenv(ENV_VAR, "@grocery,ozon")
    assert source_selection.selected() == set(sources.CATEGORY_PRESETS["grocery"]) | {"ozon"}


@pytest.mark.req("R-SOURCE-CATEGORY-PRESETS", "R-SOURCE-CATEGORY-PRESETS.selection")
@pytest.mark.parametrize("raw", ["@unknown", "@", "@hardware,@bogus", "ozon,@not_a_cat"])
def test_unknown_preset_raises_listing_valid_presets(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    monkeypatch.setenv(ENV_VAR, raw)
    with pytest.raises(SourceSelectionError) as exc_info:
        source_selection.selected()
    message = str(exc_info.value)
    assert "preset" in message.lower()
    for preset in ("@hardware", "@electronics", "@general", "@grocery"):
        assert preset in message
