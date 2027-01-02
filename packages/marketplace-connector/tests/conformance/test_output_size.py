"""Fixture-measured budgets for the full unified server, never live traffic.

START_MODULE_CONTRACT
PURPOSE: Guard R-INTERFACE-GUARDS.output-size on real MCP structured content.
SCOPE: Registry-mounted listing/card tools, committed fixtures, declared coverage gaps;
       transport-only fakes, no manufactured full pages, no runtime cutting changes.
DEPENDS: FastMCP; pytest; mcp_core.sources/cache/domtest; existing conformance adapters.
LINKS: M-INTERFACE-GUARDS; M-SOURCES; R-INTERFACE-GUARDS.output-size.
END_MODULE_CONTRACT
START_MODULE_MAP
build_full_server: Copy the unified assembly with every registry mount, without a key.
Sample/Budget: Fixture inputs and dated per-tool measurements with explicit gaps.
install_sample: Reuse offline transports and real DOM extractors/parsers.
observe_tool: Measure full MCP replies, both with and without price checks for RUB cards.
assert_output_fits: Measure the complete structured JSON, including SDK envelopes.
test_*: Check inventory/budgets, fixture outputs, and a planted oversize answer.
END_MODULE_MAP
"""

from __future__ import annotations

import importlib
import json
from dataclasses import dataclass
from functools import wraps
from math import ceil
from typing import Any

import pytest
from fastmcp import Client, FastMCP
from mcp_core.cache import TTLCache
from mcp_core.domtest import JsdomUnavailable, run_extractor
from mcp_core.output_schema import registered_tools
from mcp_core.sources import BY_NAME, SOURCES

from .test_selfcheck_gates_price import ADAPTERS, fixture_path

# START_BLOCK_FULL_PROFILE


def build_full_server(monkeypatch: pytest.MonkeyPatch) -> FastMCP:
    """Use the shipped mount path on a fresh server, not an environment subset.

    No key or token is configured, and all global assembly state is restored.
    """
    monkeypatch.delenv("MARKETPLACE_SOURCES", raising=False)
    marketplace = importlib.import_module("marketplace_connector.server")
    app = FastMCP("interface-guards-full")
    monkeypatch.setattr(marketplace, "mcp", app)
    for attr, value in (("_MOUNTED", []), ("_SKIPPED", {}), ("_MOUNTED_MODULES", {})):
        monkeypatch.setattr(marketplace, attr, value)
    marketplace._mount_all()
    assert not marketplace._SKIPPED, marketplace._SKIPPED
    assert set(marketplace._MOUNTED) == {s.mount for s in SOURCES if s.mount is not None}
    app.add_tool(marketplace.marketplace_sources)
    app.add_tool(marketplace.marketplace_health)
    return app


# END_BLOCK_FULL_PROFILE
# START_BLOCK_MEASUREMENTS
MEASURED_ON = "2026-11-17"
HARD_CAP = 40_000
ADAPTER_BY_SOURCE = {adapter.source: adapter for adapter in ADAPTERS}


@dataclass(frozen=True)
class Sample:
    source: str
    tool: str
    fixture: str
    args: dict[str, Any]
    kind: str = "listing"


@dataclass(frozen=True)
class Budget:
    measured: int | None
    fixture: str
    gap: str
    measured_on: str = MEASURED_ON

    @property
    def cap(self) -> int | None:
        return min(HARD_CAP, ceil(self.measured * 1.25)) if self.measured is not None else None


# Only committed successful fixture responses are measured. Refusal/removed-page
# captures yield ToolError, not structured_content; they cannot bound a success.
# Never multiply rows or synthesize missing card bodies to claim a maximum page.
LISTING_FIXTURES = {
    "wildberries": ("search_v9_live.json",),
    "ozon": ("search_composer_live.json",),
    "yandex_market": ("search_washer.html", "search_iphone.html", "search_kettle.html", "search_telefon_zone.html"),
    "detsky_mir": ("category_live.json",),
    "avito": ("js_items_live.json", "js_items_reserved.json", "js_items_sale.json"),
    "taobao": ("search_grid_live.html", "search_grid_iphone15_live.html", "search_grid.html"),
    "megamarket": ("search_live.json",),
    "lamoda": ("search_grid_live.html", "search_grid.html"),
    "dns": ("search_grid.html",),
    "citilink": ("search_grid.html",),
    "aliexpress": ("search_grid.html",),
    "cian": ("search_sale_live.json", "search_rent_live.json", "search_daily_live.json"),
    "regard": ("search_ryzen_live.json", "search_i5_cost_live.json", "search_discount_live.json"),
    "compday": ("search_9700x.html",),
    "bit28": ("search_9700x.html", "search_rtx3060_oos.html"),
    "mvideo": ("prices.json",),
    "eldorado": ("search_data.json",),
    "priceru": ("search_dyson_live.json",),
    "youla": ("search_laptop_live.json",),
    "kns": ("search_i5_14600k.html",),
    "nix": ("search_i5_14600k.json", "search_b850.json"),
    "onlinetrade": ("search_grid.html",),
    "vkusvill": ("search_milk.html",),
    "globus": ("search_milk_live.html",),
    "magnit": ("search_milk.json",),
    "lenta": ("search_milk.json",),
    "auchan": ("search_milk_live.json",),
    "metro": ("search_milk_live.json",),
    "pyaterochka": ("search_milk.json",),
    "perekrestok": ("search_coffee.json",),
    "av": ("search_milk.json",),
    "dixy": ("search_milk.json",),
    "lavka": ("search_milk.json",),
    "yandex_eda": ("search_milk.json",),
    "uteka": ("search_ibuprofen400_live.html",),
    "zdravcity": ("search_ibuprofen400_live.html",),
    "eapteka": ("search_ibuprofen400_live.html",),
    "apteka": ("search_grid_live.html",),
    "chitaigorod": ("search_master_live.json",),
    "petrovich": ("search_makita_live.json",),
    "vseinstrumenti": ("search_grid.html",),
    "goldapple": ("search_vivienne.json",),
    "domlenta": ("search_drill_live.json",),
    "baucenter": ("search_drill_live.html",),
    "maxidom": ("search_drill_live.html",),
    "lemanapro": ("search_drill_live.html",),
    "plati": ("search_cyberpunk_live.json",),
    "ggsel": ("search_cyberpunk_live.json",),
    "wmcentre": ("search_cyberpunk_live.html",),
    "funpay": ("lots_steam_keys.html",),
    "playerok": ("search_minecraft_live.json",),
}


def listing_samples() -> tuple[Sample, ...]:
    samples = []
    for source in SOURCES:
        for name in LISTING_FIXTURES.get(source.name, ()):
            args = {"query": "fixture query"}
            if source.name == "detsky_mir":
                args = {"alias": "pups", "region": "RU-MOW"}
            elif source.name == "cian":
                args = {"deal": "sale" if "sale" in name else "rent"}
                if "daily" in name:
                    args["deal"] = "daily"
            elif source.name == "funpay":
                args = {"query": "Steam"}
            assert source.listing_tool is not None
            samples.append(Sample(source.name, source.listing_tool, name, args))
    return tuple(samples)


CARD_SAMPLES = (
    Sample("wildberries", "wb_card", "card_v4_live.json", {}, "wb-api"),
    Sample(
        "yandex_market", "yandex_card", "card_washer.html", {"product_id": "763970960", "include_reviews": True}, "card"
    ),
    Sample(
        "yandex_market",
        "yandex_card",
        "card_no_rating.html",
        {"product_id": "763970960", "include_reviews": True},
        "card",
    ),
    Sample("detsky_mir", "detmir_card", "card_live.json", {"product_id": 1000, "region": "RU-MOW"}, "card"),
    Sample("taobao", "taobao_card", "item_card_live.html", {"item_id_or_url": "1048008062319"}, "card"),
    Sample("taobao", "taobao_card", "item_card.html", {"item_id_or_url": "123456789012"}, "card"),
    Sample(
        "dns",
        "dns_card",
        "card.html",
        {"product_url": "https://www.dns-shop.ru/product/b7a1667f9b19ed20/noutbuk-huawei/"},
        "card",
    ),
    Sample(
        "citilink",
        "citilink_card",
        "card.html",
        {"product_url": "https://www.citilink.ru/product/noutbuk-lenovo-loq-2166619/"},
        "card",
    ),
    Sample(
        "citilink",
        "citilink_card",
        "card_out_of_stock.html",
        {"product_url": "https://www.citilink.ru/product/noutbuk-lenovo-loq-2166619/"},
        "card",
    ),
    Sample("aliexpress", "aliexpress_card", "card.html", {"item_id_or_url": "1005010003103368"}, "card"),
    Sample("regard", "regard_card", "card_ryzen_live.json", {"product_id_or_url": "702624"}, "card"),
    Sample(
        "compday",
        "compday_card",
        "card_482304.html",
        {"product_id_or_url": "https://www.compday.ru/komplektuyuszie/protsessory/482304.htm"},
        "card",
    ),
    Sample(
        "bit28",
        "bit28_card",
        "card_9700x.html",
        {"product_id_or_url": "https://28bit.ru/protsessor-amd-ryzen-7-9700x-oem-100-000001404/"},
        "card",
    ),
    Sample("mvideo", "mvideo_card", "card.json", {"product_url": "400839571"}, "card"),
    Sample("eldorado", "eldorado_card", "card_data.json", {"product_url": "400451018"}, "card"),
    Sample("priceru", "priceru_card", "model_card_live.json", {"item_id_or_url": "131846"}, "card"),
    Sample("youla", "youla_card", "card_dyson_live.json", {"item_id_or_url": "69ee08d398da3b020102cd9d"}, "card"),
    Sample(
        "kns",
        "kns_card",
        "card_i5_14600kf.html",
        {"slug_or_url": "processor-intel-core-i5-14600kf-oem"},
        "card",
    ),
    Sample(
        "nix",
        "nix_card",
        "card_i5_14600k.html",
        {"good_id_or_url": "https://www.nix.ru/autocatalog/intel/CPU-Intel-Core-i5-14600K_756942.html"},
        "card",
    ),
    Sample("onlinetrade", "onlinetrade_card", "card.html", {"product_id_or_url": "3954067"}, "card"),
    Sample("vkusvill", "vkusvill_card", "card_milk.html", {"slug_or_url": "moloko-3-49759"}, "card"),
    Sample(
        "globus",
        "globus_card",
        "card_viola_live.html",
        {"product_id_or_url": "https://www.globus.ru/products/moloko-viola-uht-32-973ml-713696_ST"},
        "card",
    ),
    Sample("magnit", "magnit_card", "card_coffee_regular.json", {"product_id_or_url": "8000008410"}, "card"),
    Sample("lenta", "lenta_card", "card_milk.json", {"product_id_or_url": "359472"}, "card"),
    Sample(
        "auchan",
        "auchan_card",
        "card_milk_live.json",
        {"slug_or_url": "moloko-m-ultrapasterizovannoe-3-2-950-g"},
        "card",
    ),
    Sample(
        "metro",
        "metro_card",
        "card_milk_tiers_live.json",
        {"item_id_or_url": "3-2-prof-line-ekoniva-bzmzh-1l"},
        "card",
    ),
    Sample("pyaterochka", "pyaterochka_card", "card_milk.json", {"product_id_or_url": "4333821"}, "card"),
    Sample("perekrestok", "perekrestok_card", "card_milk.json", {"product_id_or_url": "2059346"}, "card"),
    Sample("av", "av_card", "card_banana_232715.json", {"product_id_or_url": "232715"}, "card"),
    Sample(
        "dixy",
        "dixy_card",
        "card_milk.html",
        {"product_slug_or_url": "moloko-domik-v-derevne-32-950ml-ultrapasterizovannoe-2000066819"},
        "card",
    ),
    Sample(
        "lavka",
        "lavka_card",
        "card_milk.json",
        {"product_id_or_url": "c6d535a8d64041f6879dc3c82b4642a8000100010001"},
        "card",
    ),
    Sample(
        "yandex_eda",
        "yandex_eda_card",
        "card_milk.json",
        {"product_id_or_url": "perekryostok_dn3hm/09fe3ce5-77db-4edd-ab53-18beabd501ba"},
        "card",
    ),
    Sample("uteka", "uteka_card", "card_ibuprofen_381556_live.html", {"product_id_or_url": "381556"}, "card"),
    Sample(
        "zdravcity",
        "zdravcity_card",
        "card_nekst_348881_live.html",
        {"alias_or_url": "nekst-uno-jekspress-forte-kapsuly-400mg-20sht-0225578"},
        "card",
    ),
    Sample("eapteka", "eapteka_card", "card_ibuprofen_519998_live.html", {"goods_id_or_url": "519998"}, "card"),
    Sample(
        "apteka",
        "apteka_card",
        "card_ibuprofen_kanon_live.html",
        {"product_id_or_url": "6311fa7f67328a6d3bd4bf4b"},
        "card",
    ),
    Sample("chitaigorod", "chitaigorod_card", "card_master_live.json", {"product_id_or_url": "2926100"}, "card"),
    Sample("petrovich", "petrovich_card", "card_makita_live.json", {"product_id_or_url": "612668"}, "card"),
    Sample("vseinstrumenti", "vseinstrumenti_card", "card.html", {"product_id_or_url": "1712"}, "card"),
    Sample("goldapple", "goldapple_card", "card_sale.json", {"item_id_or_url": "3216800006"}, "card"),
    Sample("domlenta", "domlenta_card", "card_drill_live.json", {"product_id_or_url": "5859"}, "card"),
    Sample("baucenter", "baucenter_card", "card_drill_live.html", {"article_or_url": "706000602"}, "card"),
    Sample(
        "maxidom",
        "maxidom_card",
        "card_drill_live.html",
        {"product_id_or_url": "https://www.maxidom.ru/catalog/dreli-shurupoverty-setevye/1001604252/"},
        "card",
    ),
    Sample("lemanapro", "lemanapro_card", "card_drill_live.html", {"product_id_or_url": "89348554"}, "card"),
    Sample("plati", "plati_card", "card_cyberpunk_rub_live.json", {"product_id_or_url": "4758641"}, "card"),
    Sample("ggsel", "ggsel_card", "card_cyberpunk_live.json", {"product_id_or_url": "3992406"}, "card"),
    Sample("wmcentre", "wmcentre_card", "card_cyberpunk_ps4_live.html", {"product_id_or_url": "3564688"}, "card"),
    Sample("funpay", "funpay_card", "card_steam_key_auto.html", {"offer_id_or_url": "82796224"}, "card"),
    Sample(
        "playerok",
        "playerok_card",
        "card_minecraft_live.json",
        {"item_id_or_url": "2093788ce896-minecraft-java-bedrock-licenziya-polnyy-dostup-pochta"},
        "card",
    ),
    *(Sample("cian", "cian_card", f"card_{deal}_live.json", {}, "card") for deal in ("sale", "rent", "daily")),
    *(
        Sample("avito", "avito_card", f"{stem}_{item_id}.html", {"item_id_or_url": str(item_id), "photos": 0}, "card")
        for stem, item_id in (
            ("item_page", 7924452716),
            ("item_page_dom", 7931870037),
            ("item_details_company", 9000000033),
            ("item_details_private", 9000000018),
            ("item_state_active", 9000000012),
            ("item_state_reserved", 9000000011),
            ("item_photos_active", 9000000020),
            ("item_sale", 9000000041),
        )
    ),
)
EXTRA_SAMPLES = (
    Sample(
        "wildberries",
        "wb_category_products",
        "card_v4_live.json",
        {"shard": "electronic58", "query": "cat=9845"},
        "category",
    ),
    Sample(
        "avito",
        "avito_seller",
        "seller_profile_brands_27696b66.html",
        {"seller_id_or_url": "https://www.avito.ru/brands/27696b66"},
        "seller",
    ),
)
SAMPLES = listing_samples() + CARD_SAMPLES + EXTRA_SAMPLES

# The sole budget table: tool -> largest observed fixture size -> ceil(size*1.25),
# capped at 40000. None is an honest unmeasured gap, NEVER a default 40000 cap.
# Measurements are of actual structured_content (aliases and SDK wrappers intact).
BUDGETS: dict[str, Budget] = {
    "wb_search": Budget(
        2246,
        "search_v9_live.json",
        "3 captured rows; page=20 replays a first-page capture, not a captured last/full page.",
    ),
    "wb_card": Budget(
        805,
        "card_v4_live.json",
        "API capture has 1 row, below schema maxItems=100; DOM fixtures contain only other-seller fragments, not complete measurable cards.",
    ),
    "wb_category_products": Budget(
        915,
        "card_v4_live.json",
        "Card/v4 capture reused as in test_cache_validated; no captured category/full 100-item page.",
    ),
    "ozon_search": Budget(
        2144,
        "search_composer_live.json",
        "3 captured rows; schema has no numeric page maximum (prose says 10); use page=10, no last/full-page capture.",
    ),
    "ozon_card": Budget(None, "", "No committed card fixture; cache tests synthesize composer/card responses."),
    "ozon_seller": Budget(None, "", "No committed disclosure capture; parsed fields are independently bounded."),
    "yandex_search": Budget(
        2131,
        "search_washer.html",
        "Captures do not reach limit=48 or represent page=30; replay the available rows without padding.",
    ),
    "yandex_card": Budget(
        3327,
        "card_washer.html",
        "Reviews limited to the captured server-rendered sample, not every possible card/review length.",
    ),
    "detmir_category": Budget(
        1972, "category_live.json", "3 captured rows, not limit=60; offset=10000 replays the captured first page."
    ),
    "detmir_card": Budget(696, "card_live.json", "One captured product, not all possible card field lengths."),
    "avito_search": Budget(
        1846,
        "js_items_live.json",
        "Short captured listings; page=100 replays first-page fixtures, not a captured last/full page.",
    ),
    "avito_card": Budget(
        2158,
        "item_page_dom_7931870037.html",
        "Structured card fields only; photos=0, no image downloads or maximum-photo evidence.",
    ),
    "avito_seller": Budget(
        393, "seller_profile_brands_27696b66.html", "One captured organization profile; no all-profile bound."
    ),
    "taobao_search": Budget(
        1126,
        "search_grid_iphone15_live.html",
        "Short captured/modelled grids; page=100 has no captured last/full-page evidence.",
    ),
    "taobao_card": Budget(346, "item_card.html", "Captured and pre-existing modelled card; no all-card length bound."),
    "megamarket_search": Budget(
        1532, "search_live.json", "Short captured listing; no page/limit parameter and no full-page fixture."
    ),
    "megamarket_card": Budget(
        None, "", "No committed card fixture; existing cache test uses an invented minimal goods body."
    ),
    "lamoda_search": Budget(
        754,
        "search_grid_live.html",
        "Captured and pre-existing modelled grids; no page/limit parameter or full-page fixture.",
    ),
    "lamoda_card": Budget(
        None, "", "No committed GraphQL card fixture; existing cache tests invent a minimal product."
    ),
    "dns_search": Budget(748, "search_grid.html", "Short captured grid; no page/limit parameter or full-page fixture."),
    "dns_card": Budget(332, "card.html", "One captured card, not all possible card field lengths."),
    "citilink_search": Budget(
        964, "search_grid.html", "Short captured grid; no page/limit parameter or full-page fixture."
    ),
    "citilink_card": Budget(530, "card.html", "Captured in/out-of-stock cards, not all possible card field lengths."),
    "aliexpress_search": Budget(
        1939, "search_grid.html", "Short captured grid; no page/limit parameter or full-page fixture."
    ),
    "aliexpress_card": Budget(
        416, "card.html", "Captured SSR shell has no price module; real tool returns a warned partial card."
    ),
    "cian_search": Budget(
        2584,
        "search_sale_live.json",
        "Short sale/rent/daily captures, not a 28-offer full page; page=100 replays earlier pages.",
    ),
    "cian_card": Budget(
        2362, "card_rent_live.json", "Sale/rent/daily captures only; no all-description/history-length bound."
    ),
    "regard_search": Budget(
        1474,
        "search_discount_live.json",
        "Short captured search listings (1-2 items); limit=48 replays captured rows without padding.",
    ),
    "regard_card": Budget(
        4390,
        "card_ryzen_live.json",
        "Captured product card JSON with grouped specs; no all-card spec-length bound.",
    ),
    "compday_search": Budget(
        1974,
        "search_9700x.html",
        "Trimmed 3-item search capture; limit=50 replays captured rows without padding.",
    ),
    "compday_card": Budget(
        956,
        "card_482304.html",
        "Captured product card HTML with specs; no all-card spec-length bound.",
    ),
    "bit28_search": Budget(
        2089,
        "search_9700x.html",
        "Trimmed 3-item search capture; limit=32 replays captured rows without padding.",
    ),
    "bit28_card": Budget(
        5264,
        "card_9700x.html",
        "Captured product card HTML with specs and 3 author-free reviews; no all-card length bound.",
    ),
    "mvideo_search": Budget(
        1917,
        "prices.json",
        "Captured BFF search/details/prices slice; limit=48 replays captured rows without padding.",
    ),
    "mvideo_card": Budget(
        3332,
        "card.json",
        "Captured BFF product detail and prices JSON; no all-card property-length bound.",
    ),
    "eldorado_search": Budget(
        3655,
        "search_data.json",
        "Captured /search.data single-fetch chunk; limit=60 replays captured rows without padding.",
    ),
    "eldorado_card": Budget(
        3212,
        "card_data.json",
        "Captured /products/<id>.data card with specs and author-free reviews; no all-card bound.",
    ),
    "priceru_search": Budget(
        2037,
        "search_dyson_live.json",
        "Captured /v4/search JSON; limit=50 replays captured rows without padding.",
    ),
    "priceru_card": Budget(
        2815,
        "model_card_live.json",
        "Captured /v4/models card with concrete offers; no all-card offer/review length bound.",
    ),
    "youla_search": Budget(
        1924,
        "search_laptop_live.json",
        "Captured GraphQL search page; limit=30 replays captured rows without padding.",
    ),
    "youla_card": Budget(
        1211,
        "card_dyson_live.json",
        "Captured v1 product card JSON; no all-card description/param bound.",
    ),
    "kns_search": Budget(
        1828,
        "search_i5_14600k.html",
        "Trimmed 3-item search HTML capture; limit=32 replays captured rows without padding.",
    ),
    "kns_card": Budget(
        2110,
        "card_i5_14600kf.html",
        "Captured KNS product card HTML; no all-card description length bound.",
    ),
    "nix_search": Budget(
        1472,
        "search_b850.json",
        "Captured FastSearch JSON page; limit=50 replays captured rows without padding.",
    ),
    "nix_card": Budget(
        1393,
        "card_i5_14600k.html",
        "Captured NIX cp1251 product card HTML with specs; no all-card spec-length bound.",
    ),
    "onlinetrade_search": Budget(
        1165,
        "search_grid.html",
        "Short captured search grid HTML; no full-page fixture.",
    ),
    "onlinetrade_card": Budget(
        494,
        "card.html",
        "Captured OnlineTrade card HTML; no all-card length bound.",
    ),
    "compare_prices": Budget(
        39613,
        "wildberries/search_v9_live.json + ozon/search_composer_live.json + yandex_market/search_washer.html + avito/js_items_live.json + taobao/search_grid_iphone15_live.html + megamarket/search_live.json + lamoda/search_grid_live.html + dns/search_grid.html + citilink/search_grid.html + aliexpress/search_grid.html + regard/search_discount_live.json + compday/search_9700x.html + bit28/search_9700x.html + mvideo/prices.json + eldorado/search_data.json + priceru/search_dyson_live.json + youla/search_laptop_live.json + kns/search_i5_14600k.html + nix/search_b850.json + onlinetrade/search_grid.html + vkusvill/search_milk.html + globus/search_milk_live.html + magnit/search_milk.json + lenta/search_milk.json + auchan/search_milk_live.json + metro/search_milk_live.json + pyaterochka/search_milk.json + perekrestok/search_coffee.json + av/search_milk.json + dixy/search_milk.json + lavka/search_milk.json + yandex_eda/search_milk.json + uteka/search_ibuprofen400_live.html + zdravcity/search_ibuprofen400_live.html + eapteka/search_ibuprofen400_live.html + apteka/search_grid_live.html + chitaigorod/search_master_live.json + petrovich/search_makita_live.json + vseinstrumenti/search_grid.html + goldapple/search_vivienne.json + domlenta/search_drill_live.json + baucenter/search_drill_live.html + maxidom/search_drill_live.html + lemanapro/search_drill_live.html + plati/search_cyberpunk_live.json + ggsel/search_cyberpunk_live.json + wmcentre/search_cyberpunk_live.html + funpay/lots_steam_keys.html + playerok/search_minecraft_live.json",
        "per_source_limit=20, but short native fixtures cannot supply 20 offers each; only the largest-native-fixture combination is measured "
        "(49 searchable sources, capped at 40,000 by _fit_answer; compare-connector tests/test_answer_size.py).",
    ),
    "compare_basket": Budget(
        None,
        "",
        "Multi-item fan-out across 2..15 queries over compare_prices; bounded to 40,000 characters by fit_basket_response (compare-connector tests/test_basket.py).",
    ),
    "compare_from_url": Budget(
        None,
        "",
        "Delegates to one native card read plus compare_prices (bounded to 40,000 characters by _fit_answer; compare-connector tests/test_url_compare.py).",
    ),
    "compare_price_history": Budget(
        None,
        "",
        "Local opt-in SQLite history query bounded by retention and limit (mcp-core tests/test_price_history.py).",
    ),
    "compare_review_signals": Budget(
        None,
        "",
        "Pure summary statistics over at most 1,000 review records with capped cluster samples (compare-connector tests/test_review_signals.py).",
    ),
    "compare_watchlist": Budget(
        None,
        "",
        "Local opt-in SQLite price-drop watchlist and alert evaluator (mcp-core tests/test_watchlist.py).",
    ),
    "compare_verify_offer": Budget(
        5410,
        "card_9700x.html",
        "Only sources with captured native cards are measured; Ozon/Lamoda/Megamarket cards lack fixtures.",
    ),
    "wb_root_info": Budget(None, "", "No committed basket info fixture."),
    "wb_reviews": Budget(None, "", "No committed reviews fixture at limit=100 or any smaller page."),
    "wb_questions": Budget(None, "", "No committed questions fixture at limit=100 or any smaller page."),
    "wb_seller": Budget(None, "", "No committed supplier fixture."),
    "wb_categories": Budget(None, "", "No committed category-tree fixture at max_depth=3."),
    "ozon_reviews": Budget(
        None,
        "",
        "No committed review fixture; existing tests invent review bodies (schema lacks a numeric limit maximum).",
    ),
    "detmir_categories": Budget(None, "", "No committed category-discovery fixture at limit=100."),
    "marketplace_sources": Budget(None, "", "Local inventory, not a fixture-backed listing/card response."),
    "marketplace_health": Budget(
        None, "", "Local/browser diagnostics, excluded: no browser or health probe permitted."
    ),
    "compare_sources": Budget(None, "", "Local inventory, not a fixture-backed listing/card response."),
    "compare_browser_snapshot": Budget(None, "", "Browser/image tool, excluded: no browser or screenshot permitted."),
    "vkusvill_search": Budget(
        2225,
        "search_milk.html",
        "Trimmed captured listing (3 rows); page=20 replays a first-page capture.",
    ),
    "vkusvill_card": Budget(
        1383,
        "card_milk.html",
        "Captured single VkusVill product card fixture.",
    ),
    "globus_search": Budget(
        2751,
        "search_milk_live.html",
        "Trimmed captured __NEXT_DATA__ listing; page=20 replays a first-page capture.",
    ),
    "globus_card": Budget(
        1691,
        "card_viola_live.html",
        "Captured single Globus product card fixture.",
    ),
    "magnit_search": Budget(
        3925,
        "search_milk.json",
        "Trimmed captured webgate v2 listing (4 rows); offset=1000 replays a first-page capture.",
    ),
    "magnit_card": Budget(
        1557,
        "card_coffee_regular.json",
        "Captured single Magnit product card fixture.",
    ),
    "lenta_search": Budget(
        2627,
        "search_milk.json",
        "Trimmed captured api-gateway v1 listing (3 rows); offset=1000 replays a first-page capture.",
    ),
    "lenta_card": Budget(
        2334,
        "card_milk.json",
        "Captured single Lenta product card fixture.",
    ),
    "auchan_search": Budget(
        6037,
        "search_milk_live.json",
        "Trimmed captured /v1/search listing (6 rows); limit=60 replays a trimmed capture.",
    ),
    "auchan_card": Budget(
        3047,
        "card_milk_live.json",
        "Captured single Auchan product card fixture.",
    ),
    "metro_search": Budget(
        4561,
        "search_milk_live.json",
        "Trimmed captured Supergraph listing (4 rows); page=20 replays a first-page capture.",
    ),
    "metro_card": Budget(
        3969,
        "card_milk_tiers_live.json",
        "Captured single Metro product card fixture with wholesale tiers.",
    ),
    "pyaterochka_search": Budget(
        2183,
        "search_milk.json",
        "Trimmed captured #__NEXT_DATA__ v2 listing; limit=50 replays a trimmed capture.",
    ),
    "pyaterochka_card": Budget(
        792,
        "card_milk.json",
        "Captured single Pyaterochka product card fixture.",
    ),
    "perekrestok_search": Budget(
        1979,
        "search_coffee.json",
        "Trimmed captured customer feed listing (3 rows); page=20 replays a first-page capture.",
    ),
    "perekrestok_card": Budget(
        1679,
        "card_milk.json",
        "Captured single Perekrestok product card fixture.",
    ),
    "av_search": Budget(
        1822,
        "search_milk.json",
        "Trimmed captured #__NUXT_DATA__ listing; page=50 replays a first-page capture.",
    ),
    "av_card": Budget(
        1321,
        "card_banana_232715.json",
        "Captured single Azbuka Vkusa OCC card fixture.",
    ),
    "dixy_search": Budget(
        2477,
        "search_milk.json",
        "Trimmed captured listing-json.php response; page=50 replays a first-page capture.",
    ),
    "dixy_card": Budget(
        1329,
        "card_milk.html",
        "Captured single Dixy initElementData product card fixture.",
    ),
    "lavka_search": Budget(
        2548,
        "search_milk.json",
        "Trimmed captured Lavka search listing; limit=50 replays a trimmed capture.",
    ),
    "lavka_card": Budget(
        1277,
        "card_milk.json",
        "Captured single Lavka product card fixture.",
    ),
    "yandex_eda_search": Budget(
        5916,
        "search_milk.json",
        "Trimmed captured multi-store retail listing; limit=50 replays a trimmed capture.",
    ),
    "yandex_eda_card": Budget(
        1422,
        "card_milk.json",
        "Captured single Yandex Eda retail product card fixture.",
    ),
    "uteka_search": Budget(
        3373,
        "search_ibuprofen400_live.html",
        "Trimmed captured Uteka search HTML; page=50 replays a first-page capture.",
    ),
    "uteka_card": Budget(
        1796,
        "card_ibuprofen_381556_live.html",
        "Captured single Uteka product card HTML with pharmacy-chain quotes.",
    ),
    "zdravcity_search": Budget(
        2904,
        "search_ibuprofen400_live.html",
        "Trimmed captured Zdravcity search HTML; page=50 replays a first-page capture.",
    ),
    "zdravcity_card": Budget(
        999,
        "card_nekst_348881_live.html",
        "Captured single Zdravcity product card HTML fixture.",
    ),
    "eapteka_search": Budget(
        2802,
        "search_ibuprofen400_live.html",
        "Trimmed captured EApteka search HTML; page=50 replays a first-page capture.",
    ),
    "eapteka_card": Budget(
        713,
        "card_ibuprofen_519998_live.html",
        "Captured single EApteka product card HTML fixture.",
    ),
    "apteka_search": Budget(
        2517,
        "search_grid_live.html",
        "Trimmed captured Apteka.ru search grid HTML fixture.",
    ),
    "apteka_card": Budget(
        873,
        "card_ibuprofen_kanon_live.html",
        "Captured single Apteka.ru product card HTML fixture.",
    ),
    "chitaigorod_search": Budget(
        4805,
        "search_master_live.json",
        "Trimmed captured Chitai-gorod JSON:API search response; page=30 replays a first-page capture.",
    ),
    "chitaigorod_card": Budget(
        3877,
        "card_master_live.json",
        "Captured single Chitai-gorod product card JSON fixture.",
    ),
    "petrovich_search": Budget(
        2982,
        "search_makita_live.json",
        "Trimmed captured Petrovich catalog JSON response; page=30 replays a first-page capture.",
    ),
    "petrovich_card": Budget(
        2465,
        "card_makita_live.json",
        "Captured single Petrovich product card JSON fixture.",
    ),
    "vseinstrumenti_search": Budget(
        1781,
        "search_grid.html",
        "Short captured VseInstrumenti search grid HTML fixture.",
    ),
    "vseinstrumenti_card": Budget(
        2036,
        "card.html",
        "Captured single VseInstrumenti product card HTML fixture.",
    ),
    "goldapple_search": Budget(
        2945,
        "search_vivienne.json",
        "Captured Gold Apple search autocomplete JSON fixture.",
    ),
    "goldapple_card": Budget(
        2391,
        "card_sale.json",
        "Captured single Gold Apple product card JSON fixture.",
    ),
    "domlenta_search": Budget(
        2293,
        "search_drill_live.json",
        "Trimmed captured DOM Лента offers JSON response; page=30 replays a first-page capture.",
    ),
    "domlenta_card": Budget(
        890,
        "card_drill_live.json",
        "Captured single DOM Лента product card JSON fixture.",
    ),
    "baucenter_search": Budget(
        2348,
        "search_drill_live.html",
        "Trimmed captured Baucenter search HTML fixture; page=30 replays a first-page capture.",
    ),
    "baucenter_card": Budget(
        2855,
        "card_drill_live.html",
        "Captured Baucenter merged card + article-search price HTML fixtures.",
    ),
    "maxidom_search": Budget(
        2468,
        "search_drill_live.html",
        "Trimmed captured Maxidom search HTML fixture; page=30 replays a first-page capture.",
    ),
    "maxidom_card": Budget(
        1355,
        "card_drill_live.html",
        "Captured single Maxidom product card HTML fixture.",
    ),
    "lemanapro_search": Budget(
        2379,
        "search_drill_live.html",
        "Trimmed captured Lemana PRO search HTML fixture; page=20 replays a first-page capture.",
    ),
    "lemanapro_card": Budget(
        4399,
        "card_drill_live.html",
        "Captured single Lemana PRO product card HTML fixture.",
    ),
    "plati_search": Budget(
        2871,
        "search_cyberpunk_live.json",
        "Trimmed captured Plati.market Digiseller search JSON fixture; page=30 replays a first-page capture.",
    ),
    "plati_card": Budget(
        4200,
        "card_cyberpunk_rub_live.json",
        "Captured single Plati.market product card JSON fixture.",
    ),
    "ggsel_search": Budget(
        3173,
        "search_cyberpunk_live.json",
        "Trimmed captured GGSel search JSON fixture; limit=60 replays a trimmed capture.",
    ),
    "ggsel_card": Budget(
        4067,
        "card_cyberpunk_live.json",
        "Captured single GGSel product card JSON fixture.",
    ),
    "wmcentre_search": Budget(
        4923,
        "search_cyberpunk_live.html",
        "Trimmed captured WMCentre search HTML fixture; page=20 replays a first-page capture.",
    ),
    "wmcentre_card": Budget(
        2736,
        "card_cyberpunk_ps4_live.html",
        "Captured single WMCentre product card HTML fixture.",
    ),
    "funpay_search": Budget(
        6618,
        "lots_steam_keys.html",
        "Trimmed captured FunPay section listing HTML fixture; limit=50 replays a trimmed capture.",
    ),
    "funpay_card": Budget(
        2899,
        "card_steam_key_auto.html",
        "Captured single FunPay offer card HTML fixture.",
    ),
    "playerok_search": Budget(
        4226,
        "search_minecraft_live.json",
        "Trimmed captured Playerok GraphQL search JSON fixture; limit=36 replays a trimmed capture.",
    ),
    "playerok_card": Budget(
        2081,
        "card_minecraft_live.json",
        "Captured single Playerok product card JSON fixture.",
    ),
}

# END_BLOCK_MEASUREMENTS
# START_BLOCK_FIXTURE_TRANSPORTS
DOM_SEARCH_URLS = {
    "taobao": "https://s.taobao.com/search?q=fixture",
    "lamoda": "https://www.lamoda.ru/catalogsearch/result/?q=fixture",
    "dns": "https://www.dns-shop.ru/search/?q=fixture",
    "citilink": "https://www.citilink.ru/catalog/noutbuki/",
    "aliexpress": "https://aliexpress.ru/wholesale?SearchText=fixture",
    "onlinetrade": "https://www.onlinetrade.ru/sitesearch.html?query=Intel+Core+i5-14600K",
    "apteka": "https://apteka.ru/search/?q=ibuprofen",
    "vseinstrumenti": "https://www.vseinstrumenti.ru/search/?what=shurupovert",
    "lemanapro": "https://lemanapro.ru/search/?q=shurupovert",
}


def _extract(module: Any, sample: Sample, page_url: str, constant: str) -> Any:
    try:
        return run_extractor(getattr(module, constant), fixture_path(sample.source, sample.fixture), page_url=page_url)
    except JsdomUnavailable as exc:
        pytest.skip(f"{sample.tool}/{sample.fixture}: unproven DOM measurement: {exc}")


def maximum_arguments(tool: Any, sample: Sample) -> dict[str, Any]:
    args = dict(sample.args)
    properties = tool.input_schema.get("properties", {})
    for name in ("limit", "page", "offset", "per_source_limit"):
        if name in properties and "maximum" in properties[name]:
            args[name] = properties[name]["maximum"]
    # Ozon has no maximum in its input schema. This is a declared schema gap,
    # not a claim that default=1 is the maximum; the current public prose says 10.
    if sample.tool == "ozon_search":
        args["page"] = 10
    return args


def install_sample(sample: Sample, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    module = importlib.import_module(BY_NAME[sample.source].module)
    monkeypatch.setattr(module, "_cache", TTLCache(ttl_s=300, max_entries=64))
    if hasattr(module, "_min_gap"):
        monkeypatch.setattr(module, "_min_gap", 0.0)
    if hasattr(module, "_limiter"):
        monkeypatch.setattr(module._limiter, "min_gap_s", 0.0)
    if sample.source == "wildberries":
        monkeypatch.setattr(module._settings, "transport", "api")
        # A page-1 fingerprint left by an earlier test would make the replayed
        # first page at page=20 read as WB wrapping past the end (no_results).
        monkeypatch.setattr(module, "_page1_fingerprints", TTLCache(ttl_s=300, max_entries=16))
    text = fixture_path(sample.source, sample.fixture).read_text(encoding="utf-8")
    payload: Any = json.loads(text) if sample.fixture.endswith(".json") else text
    args = dict(sample.args)
    if sample.kind == "listing":
        if sample.source in DOM_SEARCH_URLS:
            payload = _extract(module, sample, DOM_SEARCH_URLS[sample.source], "_SEARCH_EXTRACT_JS")
        ADAPTER_BY_SOURCE[sample.source].install(module, monkeypatch, payload)
        return args
    if sample.kind == "wb-api":
        args["nm_ids"] = [row["id"] for row in payload.get("products", payload.get("data", {}).get("products", []))]
        assert args["nm_ids"], "the captured batch must contain real ids, never duplicated padding"
    if sample.source in {
        "taobao",
        "dns",
        "citilink",
        "aliexpress",
        "onlinetrade",
        "apteka",
        "vseinstrumenti",
        "lemanapro",
    }:
        url = args.get("product_url") or (
            f"https://item.taobao.com/item.htm?id={args['item_id_or_url']}"
            if sample.source == "taobao"
            else f"https://www.onlinetrade.ru/catalogue/p-{args['product_id_or_url']}.html"
            if sample.source == "onlinetrade"
            else f"https://apteka.ru/product/ibuprofen-kanon-{args['product_id_or_url']}/"
            if sample.source == "apteka"
            else f"https://www.vseinstrumenti.ru/product/perforator-bosch-{args['product_id_or_url']}/"
            if sample.source == "vseinstrumenti"
            else f"https://lemanapro.ru/product/drel-{args['product_id_or_url']}/"
            if sample.source == "lemanapro"
            else f"https://aliexpress.ru/item/{args['item_id_or_url']}.html"
        )
        payload = _extract(module, sample, url, "_CARD_EXTRACT_JS")

    async def reply(*a: Any, **kw: Any) -> Any:
        if sample.kind in {"wb-api", "category"}:
            return 200, json.dumps(payload), None
        if sample.source == "avito":
            return 200, text, "cdp"
        if sample.source in {
            "regard",
            "eldorado",
            "youla",
            "kns",
            "vkusvill",
            "globus",
            "magnit",
            "auchan",
            "metro",
            "zdravcity",
            "eapteka",
            "petrovich",
        }:
            return 200, text
        if sample.source == "uteka":
            return 200, text, "https://uteka.ru/product/ibuprofen-381556/"
        if sample.source == "goldapple":
            return 200, text, False
        if sample.source in {"domlenta", "plati", "ggsel"}:
            return 200, text, None
        if sample.source == "wmcentre":
            return 200, text, None, None
        if sample.source in {"maxidom", "funpay"}:
            return text
        if sample.source == "lenta":
            return 200, text, ""
        if sample.source == "perekrestok":
            return 200, text, "https://www.perekrestok.ru/api/customer/1.4.1.0/catalog/product/plu2059346"
        if sample.source == "pyaterochka":
            return {
                "page_url": "https://5ka.ru/product/moloko--4333821/",
                "page_title": "Пятёрочка",
                "next_page": "/product/[pluWithSlug]",
                "is_not_found": False,
                "servicepipe_wall": False,
                "parse_error": False,
                "search_result": None,
                "product": payload,
            }
        if sample.source == "av":
            return {
                "status": 200,
                "retry_after": None,
                "content_type": "application/json",
                "final_url": "https://av.ru/occ/api/products/232715",
                "text": text,
                "body_cap_exceeded": False,
            }
        if sample.source == "dixy":
            return {
                "status": 200,
                "retry_after": None,
                "content_type": "text/html; charset=utf-8",
                "final_url": "https://dixy.ru/product/moloko-domik-v-derevne-32-950ml-ultrapasterizovannoe-2000066819/",
                "text": text,
                "body_cap_exceeded": False,
            }
        if sample.source == "nix":
            return 200, text.encode("cp1251", errors="replace"), "windows-1251", ""
        return payload

    seam = {
        "wildberries": "_safe_get_text" if sample.kind == "wb-api" else "_impersonated_get_text",
        "yandex_market": "_fetch_html",
        "detsky_mir": "_fetch_json",
        "avito": "_fetch_item_page",
        "taobao": "_cdp_render",
        "dns": "_cdp_render",
        "citilink": "_cdp_render",
        "aliexpress": "_cdp_card",
        "cian": "_fetch_card",
        "regard": "get_text_with_retries",
        "compday": "_fetch_html",
        "bit28": "_fetch_html",
        "mvideo": "_request_json",
        "eldorado": "_fetch_text",
        "priceru": "_request_raw",
        "youla": "_request_raw",
        "kns": "get_text_with_retries",
        "nix": "_get_bytes_with_retries",
        "onlinetrade": "_cdp_render",
        "vkusvill": "get_text_with_retries",
        "globus": "_fetch_raw",
        "magnit": "_send_request",
        "lenta": "_cdp_api_call",
        "auchan": "_request_raw",
        "metro": "_request_raw",
        "pyaterochka": "_cdp_render",
        "perekrestok": "_cdp_fetch",
        "av": "_cdp_fetch",
        "dixy": "_cdp_fetch",
        "lavka": "_post_json",
        "yandex_eda": "_cdp_fetch_card",
        "uteka": "_request_raw",
        "zdravcity": "_request_raw",
        "eapteka": "_request_raw",
        "apteka": "_cdp_render",
        "chitaigorod": "_get_api_json",
        "petrovich": "_cdp_fetch_json",
        "vseinstrumenti": "_cdp_render",
        "goldapple": "_cdp_fetch_json",
        "domlenta": "_post_json_with_retries",
        "baucenter": "_fetch_html",
        "maxidom": "_fetch_html",
        "lemanapro": "_cdp_render",
        "plati": "_get_text_with_retries",
        "ggsel": "_request_text_with_retries",
        "wmcentre": "_get_html_once",
        "funpay": "_fetch_html",
        "playerok": "_request_json",
    }[sample.source]
    if sample.source == "baucenter":
        article_html = fixture_path("baucenter", "search_by_article_live.html").read_text(encoding="utf-8")

        async def baucenter_card_reply(url: str, label: str) -> str:
            return article_html if "query=" in url else text

        monkeypatch.setattr(module, seam, baucenter_card_reply)
    elif sample.source == "mvideo":
        prices_payload = json.loads(fixture_path("mvideo", "prices.json").read_text(encoding="utf-8"))

        async def mvideo_card_reply(method: str, url: str, label: str, **kw: Any) -> Any:
            return prices_payload if "/bff/products/prices" in url else payload

        monkeypatch.setattr(module, seam, mvideo_card_reply)
    elif sample.source == "priceru":
        offers_text = fixture_path("priceru", "model_offers_live.json").read_text(encoding="utf-8")

        async def priceru_card_reply(method: str, url: str, **kw: Any) -> tuple[int, str]:
            return (200, offers_text) if "/offers" in url else (200, text)

        monkeypatch.setattr(module, seam, priceru_card_reply)
    elif sample.source == "cian":
        # As in test_cache_validated: the capture is offerData, while the browser
        # seam wraps it with kind=ok. No offer field is fabricated or changed.
        provenance = json.loads(
            fixture_path(sample.source, sample.fixture.replace(".json", ".provenance.json")).read_text(encoding="utf-8")
        )
        args["offer_id_or_url"] = provenance["page"]
        envelope = {"kind": "ok", "offerData": payload["offerData"], "url": provenance["page"]}

        async def card_reply(*a: Any, **kw: Any) -> tuple[int, str, str]:
            return 200, json.dumps(envelope), "cdp"

        monkeypatch.setattr(module, seam, card_reply)
    else:
        monkeypatch.setattr(module, seam, reply)
    return args


# END_BLOCK_FIXTURE_TRANSPORTS
# START_BLOCK_OUTPUT_CHECKS


@dataclass(frozen=True)
class Observation:
    fixture: str
    args: dict[str, Any]
    size: int


def serialized_size(structured_content: Any) -> int:
    assert isinstance(structured_content, dict), "a successful MCP result must have structured_content"
    return len(json.dumps(structured_content, ensure_ascii=False))


def assert_size_fits(tool_name: str, size: int, fixture: str) -> None:
    budget = BUDGETS[tool_name]
    assert budget.cap is not None, f"{tool_name}: no measured fixture budget: {budget.gap}"
    assert size <= budget.cap, (
        f"{tool_name}/{fixture}: {size} characters exceeds cap={budget.cap} (measured={budget.measured}, hard cap={HARD_CAP})"
    )


def assert_output_fits(tool_name: str, structured_content: Any, fixture: str = "planted") -> int:
    size = serialized_size(structured_content)
    assert_size_fits(tool_name, size, fixture)
    return size


async def observe_tool(app: FastMCP, tool_name: str, monkeypatch: pytest.MonkeyPatch) -> list[Observation]:
    observations = []
    if tool_name in {"compare_prices", "compare_verify_offer"}:
        # Re-evaluate real discovery after clearing source selection: another
        # test may have imported compare under a restricted environment earlier.
        module = importlib.import_module(BY_NAME["compare"].module)
        monkeypatch.setattr(module, "SOURCES", module._available_sources())
    async with Client(app) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}
        assert tool_name in tools
        samples = [sample for sample in SAMPLES if sample.tool == tool_name]
        if tool_name == "compare_prices":
            # Keep every real native parser and compare adapter. Select the
            # largest measured native fixture, not manufactured MarketOffers.
            native_samples = [
                next(s for s in SAMPLES if s.tool == source.listing_tool and s.fixture == BUDGETS[s.tool].fixture)
                for source in SOURCES
                if source.text_search and source.card_tool is not None
            ]
            with monkeypatch.context() as mp:
                for sample in native_samples:
                    install_sample(sample, mp)
                args = {
                    "query": "fixture query",
                    "sources": [s.source for s in native_samples],
                    "per_source_limit": tools[tool_name].input_schema["properties"]["per_source_limit"]["maximum"],
                }
                reply = await client.call_tool(tool_name, args)
                observations.append(
                    Observation(
                        " + ".join(f"{s.source}/{s.fixture}" for s in native_samples),
                        args,
                        serialized_size(reply.structured_content),
                    )
                )
        elif tool_name == "compare_verify_offer":
            samples = [s for s in CARD_SAMPLES if s.source != "cian"]
        cases = [(sample, False) for sample in samples]
        if tool_name == "compare_verify_offer":
            cases.extend((s, True) for s in samples if BY_NAME[s.source].currency == "rub")
        for sample, check_price in cases:
            with monkeypatch.context() as mp:
                args = install_sample(sample, mp)
                if tool_name == "compare_verify_offer":
                    product_id = next(iter(args.values()))
                    if sample.source == "wildberries":
                        product_id = args["nm_ids"][0]
                    args = {"source": sample.source, "product_id_or_url": str(product_id)}
                    if check_price:
                        args["expected_price_rub"] = 1.0
                else:
                    args = maximum_arguments(
                        tools[tool_name], Sample(sample.source, sample.tool, sample.fixture, args, sample.kind)
                    )
                reply = await client.call_tool(tool_name, args)
                data = reply.structured_content
                assert isinstance(data, dict)
                body = data.get("result", data)
                if tool_name == "compare_verify_offer":
                    checked = body["price_verification"]
                    if check_price:
                        assert isinstance(checked, dict) and checked["expected_price_rub"] == 1.0
                    else:
                        assert checked is None
                if sample.kind in {"listing", "wb-api", "category"} and tool_name != "compare_verify_offer":
                    assert body.get("items"), f"{tool_name}/{sample.fixture}: must measure real nonempty fixture output"
                observations.append(Observation(sample.fixture, args, serialized_size(data)))
    if tool_name == "compare_verify_offer":
        variants = [
            (sample.source, sample.fixture, expected)
            for sample in CARD_SAMPLES
            if sample.source != "cian"
            for expected in ((False, True) if BY_NAME[sample.source].currency == "rub" else (False,))
        ]
        observed = [(o.args["source"], o.fixture, "expected_price_rub" in o.args) for o in observations]
        assert any(expected for _, _, expected in variants)
        assert any(BY_NAME[source].currency == "cny" for source, _, _ in variants)
        assert sorted(observed) == sorted(variants)
    assert observations, f"{tool_name}: a measured budget must have an executable fixture case"
    return observations


@pytest.mark.req("R-INTERFACE-GUARDS.output-size")
async def test_every_listed_tool_has_a_measured_budget_or_declared_gap(monkeypatch: pytest.MonkeyPatch) -> None:
    app = build_full_server(monkeypatch)
    async with Client(app) as client:
        names = {tool.name for tool in await client.list_tools()}
    assert names == BUDGETS.keys(), f"missing={names - BUDGETS.keys()}, stale={BUDGETS.keys() - names}"
    assert {s.listing_tool for s in SOURCES if s.listing_tool} <= names
    assert {s.card_tool for s in SOURCES if s.card_tool} <= names
    for name, budget in BUDGETS.items():
        assert budget.gap.strip(), f"{name}: state the fixture's maximum-page/coverage limitation"
        assert budget.measured_on == MEASURED_ON
        if budget.measured is not None:
            assert 0 < budget.measured <= HARD_CAP, (
                f"STOP: {name}/{budget.fixture} exceeds 40000; report before cutting code"
            )
            assert budget.fixture
            assert budget.cap == min(HARD_CAP, ceil(budget.measured * 1.25))


@pytest.mark.req("R-INTERFACE-GUARDS.output-size")
@pytest.mark.parametrize("tool_name", [name for name, b in BUDGETS.items() if b.measured is not None])
async def test_fixture_output_stays_within_its_measured_budget(tool_name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    app = build_full_server(monkeypatch)
    for observation in await observe_tool(app, tool_name, monkeypatch):
        assert_size_fits(tool_name, observation.size, f"{observation.fixture} {observation.args}")


@pytest.mark.req("R-INTERFACE-GUARDS.output-size")
async def test_output_guard_rejects_a_planted_oversize_tool_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    app = build_full_server(monkeypatch)
    tool_name = "yandex_search"
    sample = next(s for s in SAMPLES if s.tool == tool_name)
    install_sample(sample, monkeypatch)
    module = importlib.import_module(BY_NAME[sample.source].module)
    tool = next(t for t in registered_tools(module.mcp) if t.name == tool_name)
    original = tool.fn
    cap = BUDGETS[tool_name].cap
    assert cap is not None

    @wraps(original)
    async def oversize(*args: Any, **kwargs: Any) -> Any:
        answer = await original(*args, **kwargs)
        return answer.model_copy(update={"query": "x" * (cap + 1)})

    monkeypatch.setattr(tool, "fn", oversize)
    async with Client(app) as client:
        reply = await client.call_tool(tool_name, sample.args)
    with pytest.raises(AssertionError, match=r"yandex_search.*exceeds cap"):
        assert_output_fits(tool_name, reply.structured_content)


# END_BLOCK_OUTPUT_CHECKS
