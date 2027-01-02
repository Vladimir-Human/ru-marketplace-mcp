"""Rejected responses must not poison the next public tool call inside its TTL.

START_MODULE_CONTRACT
PURPOSE: Prove R-CACHE-VALIDATED at transport seams, with real parsing and validation.
SCOPE: Every registry server with a module-level TTLCache; no live I/O or parser fakes.
DEPENDS: pytest; stdlib importlib,json,copy,pathlib; mcp_core.cache,sources.
LINKS: M-SOURCES; M-CACHE; R-CACHE-VALIDATED.
END_MODULE_CONTRACT
START_MODULE_MAP
Case: Describe one source's public tool and offline transport responses.
responses: Build captured API bodies or representative extracted DOM payloads.
test_rejected_response_is_not_cached: Bad then good, and a cached positive control.
test_every_response_cache_has_a_case: Fail closed when a registry cache lacks coverage.
END_MODULE_MAP
"""

from __future__ import annotations

import importlib
import json
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest
from fastmcp.exceptions import ToolError
from mcp_core.cache import TTLCache
from mcp_core.sources import BY_NAME, SOURCES

# START_BLOCK_CASES
ROOT = Path(__file__).resolve().parents[4]


@dataclass(frozen=True)
class Case:
    source: str
    tool: str
    transport: str
    args: dict[str, Any]
    error: str
    good_path: tuple[str | int, ...]
    good_value: Any
    variant: str = ""
    sync: bool = False


CASES = (
    Case(
        "avito",
        "avito_search",
        "_sync_curl_get",
        {"query": "ноутбук"},
        "transport_down",
        ("items", 0, "title"),
        "Ноутбук Lenovo ThinkBook 16 G6 Новый",
        sync=True,
    ),
    Case(
        "avito",
        "avito_search",
        "_cdp_fetch",
        {"query": "ноутбук"},
        "transport_down",
        ("items", 0, "title"),
        "Ноутбук Lenovo ThinkBook 16 G6 Новый",
        variant="cdp",
    ),
    Case(
        "aliexpress",
        "aliexpress_card",
        "_cdp_card",
        {"item_id_or_url": "1005010003103368"},
        "parser_drift",
        ("title",),
        "Realme Watch 5 смарт-часы",
    ),
    Case(
        "aliexpress",
        "aliexpress_card",
        "_cdp_card",
        {"item_id_or_url": "1005010003103368"},
        "price_missing",
        ("price_rub",),
        2939.0,
        variant="no-price",
    ),
    Case(
        "aliexpress",
        "aliexpress_card",
        "_cdp_card",
        {"item_id_or_url": "1005010003103368"},
        "title_missing",
        ("title",),
        "Realme Watch 5 смарт-часы",
        variant="no-title",
    ),
    Case(
        "aliexpress",
        "aliexpress_search",
        "_cdp_render_search",
        {"query": "realme watch"},
        "parser_drift",
        ("items", 0, "price_rub"),
        2939.0,
        variant="search",
    ),
    Case(
        "aliexpress",
        "aliexpress_search",
        "_cdp_render_search",
        {"query": "realme watch"},
        "transport_down",
        ("items", 0, "price_rub"),
        2939.0,
        variant="search-invalid-tile",
    ),
    Case(
        "lamoda",
        "lamoda_search",
        "open_page",
        {"query": "sneakers"},
        "parser_drift",
        ("items", 0, "title"),
        "Sneakers",
        variant="search",
    ),
    Case(
        "lamoda",
        "lamoda_card",
        "_graphql_via_https",
        {"sku_or_url": "MP002XM0VY5M"},
        "transport_down",
        ("title",),
        "Sneakers",
        variant="invalid-product",
    ),
    Case(
        "yandex_market",
        "yandex_card",
        "get_text_with_retries",
        {"product_id": "763970960"},
        "parser_drift",
        ("title",),
        "Стиральная машина узкая Tuvio, инверторный мотор, 14 программ, 7 кг, WFS74MW61",
    ),
    Case(
        "wildberries",
        "wb_category_products",
        "_impersonated_get_text",
        {"shard": "electronic58", "query": "cat=9845"},
        "parser_drift",
        ("items", 0, "nm_id"),
        1280469586,
    ),
    Case(
        "ozon",
        "ozon_search",
        "_run_sync_bounded",
        {"query": "iphone"},
        "parser_drift",
        ("items", 0, "sku"),
        3497076095,
    ),
    Case(
        "ozon",
        "ozon_reviews",
        "_run_sync_bounded",
        {"sku_or_path": "123456"},
        "parser_drift",
        ("reviews", 0, "text"),
        "Good review",
        variant="reviews",
    ),
    Case(
        "ozon",
        "ozon_reviews",
        "_run_sync_bounded",
        {"sku_or_path": "123456"},
        "transport_down",
        ("reviews", 0, "text"),
        "Good review",
        variant="invalid-review",
    ),
    Case(
        "detsky_mir",
        "detmir_card",
        "get_text_with_retries",
        {"product_id": 1000},
        "not_found",
        ("product", "price_rub"),
        699.0,
    ),
    Case(
        "cian",
        "cian_card",
        "_cdp_page_config",
        {"offer_id_or_url": "331002424"},
        "parser_drift",
        ("offer_id",),
        331002424,
    ),
    Case(
        "dns",
        "dns_card",
        "_cdp_render",
        {"product_url": "https://www.dns-shop.ru/product/b7a1667f9b19ed20/"},
        "parser_drift",
        ("title",),
        "Ноутбук Lenovo IdeaPad 3",
    ),
    Case(
        "citilink",
        "citilink_card",
        "_cdp_render",
        {"product_url": "https://www.citilink.ru/product/noutbuk-123456/"},
        "parser_drift",
        ("title",),
        "Ноутбук Lenovo IdeaPad 3",
    ),
    Case(
        "taobao", "taobao_card", "_cdp_render", {"item_id_or_url": "123456789012"}, "parser_drift", ("title",), "Phone"
    ),
    Case(
        "lamoda",
        "lamoda_card",
        "_graphql_via_https",
        {"sku_or_url": "MP002XM0VY5M"},
        "parser_drift",
        ("title",),
        "Sneakers",
    ),
    Case(
        "megamarket",
        "megamarket_card",
        "_cdp_post_json",
        {"item_id_or_url": "123456"},
        "not_found",
        ("title",),
        "Phone",
    ),
    Case(
        "regard",
        "regard_card",
        "get_text_with_retries",
        {"product_id_or_url": "702624"},
        "parser_drift",
        ("title",),
        "Процессор AMD Ryzen 7 9700X OEM",
    ),
    Case(
        "compday",
        "compday_card",
        "get_text_with_retries",
        {"product_id_or_url": "https://www.compday.ru/komplektuyuszie/protsessory/482304.htm"},
        "parser_drift",
        ("title",),
        "AMD Ryzen 7 9700X OEM",
    ),
    Case(
        "bit28",
        "bit28_card",
        "get_text_with_retries",
        {"product_id_or_url": "https://28bit.ru/protsessor-amd-ryzen-7-9700x-oem-100-000001404/"},
        "parser_drift",
        ("title",),
        "Процессор AMD Ryzen 7 9700X OEM 100-000001404",
    ),
    Case(
        "mvideo",
        "mvideo_card",
        "_fetch_card_detail",
        {"product_url": "400839571"},
        "parser_drift",
        ("title",),
        "Ноутбук H-book 14 IPK4 (T54E4WО)",
    ),
    Case(
        "eldorado",
        "eldorado_card",
        "_fetch_text",
        {"product_url": "400451018"},
        "parser_drift",
        ("title",),
        "Пылесос ручной Dyson V15 Detect Gold Absolute",
    ),
    Case(
        "priceru",
        "priceru_search",
        "_request_raw",
        {"query": "dyson v15"},
        "parser_drift",
        ("items", 0, "item_id"),
        "4812596",
    ),
    Case(
        "youla",
        "youla_search",
        "_request_raw",
        {"query": "laptop"},
        "parser_drift",
        ("items", 0, "item_id"),
        "6b11cace8f7ed4310e03b165",
    ),
    Case(
        "kns",
        "kns_card",
        "get_text_with_retries",
        {"slug_or_url": "processor-intel-core-i5-14600kf-oem"},
        "parser_drift",
        ("title",),
        "Процессор Intel Core i5 14600KF OEM",
    ),
    Case(
        "nix",
        "nix_card",
        "_get_bytes_with_retries",
        {"good_id_or_url": "https://www.nix.ru/autocatalog/intel/CPU-Intel-Core-i5-14600K_756942.html"},
        "parser_drift",
        ("title",),
        "Процессор Intel Core i5 14600K OEM (CM8071504821015)",
    ),
    Case(
        "onlinetrade",
        "onlinetrade_card",
        "_cdp_render",
        {"product_id_or_url": "3954067"},
        "parser_drift",
        ("title",),
        "Процессор INTEL Core i5-14600KF LGA1700 OEM",
    ),
    Case(
        "vkusvill",
        "vkusvill_card",
        "get_text_with_retries",
        {"slug_or_url": "moloko-3-49759"},
        "parser_drift",
        ("title",),
        "Молоко 3,2% с крышкой,1 л",
    ),
    Case(
        "globus",
        "globus_card",
        "_fetch_raw",
        {"product_id_or_url": "https://www.globus.ru/products/moloko-viola-uht-32-973ml-713696_ST"},
        "parser_drift",
        ("title",),
        "Молоко Viola UHT 3,2%, 973мл",
    ),
    Case(
        "magnit",
        "magnit_card",
        "_send_request",
        {"product_id_or_url": "8000008410"},
        "parser_drift",
        ("title",),
        "Молотый кофе натуральный жареный Голд Арабика Monarch 200г",
    ),
    Case(
        "lenta",
        "lenta_card",
        "_cdp_api_call",
        {"product_id_or_url": "359472"},
        "parser_drift",
        ("title",),
        "Молоко пастеризованное ПРАВИЛЬНОЕ МОЛОКО 3,2–4%, без змж, 2000мл",
    ),
    Case(
        "auchan",
        "auchan_card",
        "_request_raw",
        {"slug_or_url": "moloko-m-ultrapasterizovannoe-3-2-950-g"},
        "parser_drift",
        ("title",),
        "Молоко ультрапастеризованное питьевое «М» нормализованное стерилизованное 3,2% БЗМЖ, 950 г",
    ),
    Case(
        "metro",
        "metro_card",
        "_request_raw",
        {"item_id_or_url": "3-2-prof-line-ekoniva-bzmzh-1l"},
        "parser_drift",
        ("title",),
        "Молоко Эконива Профессиональная линия ультрапастеризованное 3.2%, 1л",
    ),
    Case(
        "pyaterochka",
        "pyaterochka_card",
        "_cdp_render",
        {"product_id_or_url": "4333821"},
        "parser_drift",
        ("title",),
        "Молоко Лебедяньмолоко 3.2% БЗМЖ",
    ),
    Case(
        "perekrestok",
        "perekrestok_card",
        "_cdp_fetch",
        {"product_id_or_url": "2059346"},
        "parser_drift",
        ("title",),
        "Молоко Домик в деревне стерилизованное 3.2% , 950г",
    ),
    Case(
        "av",
        "av_card",
        "_cdp_fetch",
        {"product_id_or_url": "232715"},
        "parser_drift",
        ("title",),
        "Бананы, «Просто Азбука»",
    ),
    Case(
        "dixy",
        "dixy_card",
        "_cdp_fetch",
        {"product_slug_or_url": "moloko-domik-v-derevne-32-950ml-ultrapasterizovannoe-2000066819"},
        "parser_drift",
        ("title",),
        "Молоко Домик в деревне 3,2% 950мл ультрапастеризованное",
    ),
    Case(
        "lavka",
        "lavka_card",
        "_post_json",
        {"product_id_or_url": "c6d535a8d64041f6879dc3c82b4642a8000100010001"},
        "parser_drift",
        ("title",),
        "Молоко 2,5% «Простоквашино» пастеризованное",
    ),
    Case(
        "yandex_eda",
        "yandex_eda_card",
        "_cdp_fetch_card",
        {"product_id_or_url": "perekryostok_dn3hm/09fe3ce5-77db-4edd-ab53-18beabd501ba"},
        "parser_drift",
        ("title",),
        "Молоко пастеризованное Простоквашино 2.5% 930 мл",
    ),
    Case(
        "uteka",
        "uteka_card",
        "_request_raw",
        {"product_id_or_url": "381556"},
        "parser_drift",
        ("title",),
        "Ибупрофен, 400 мг, таблетки, покрытые пленочной оболочкой, 20\xa0шт.",
    ),
    Case(
        "zdravcity",
        "zdravcity_card",
        "_request_raw",
        {"alias_or_url": "nekst-uno-jekspress-forte-kapsuly-400mg-20sht-0225578"},
        "parser_drift",
        ("title",),
        "Некст Уно Экспресс Форте капсулы 400мг 20шт",
    ),
    Case(
        "eapteka",
        "eapteka_card",
        "_request_raw",
        {"goods_id_or_url": "519998"},
        "parser_drift",
        ("title",),
        "Ибупрофен таблетки покрыт.плен.об. 400 мг 20 шт",
    ),
    Case(
        "apteka",
        "apteka_card",
        "_cdp_render",
        {"product_id_or_url": "6311fa7f67328a6d3bd4bf4b"},
        "parser_drift",
        ("title",),
        "Ибупрофен Канон 400 мг 20 шт. капсулы",
    ),
    Case(
        "chitaigorod",
        "chitaigorod_card",
        "_get_api_json",
        {"product_id_or_url": "2926100"},
        "parser_drift",
        ("title",),
        "Мастер и Маргарита: роман",
    ),
    Case(
        "petrovich",
        "petrovich_card",
        "_cdp_fetch_json",
        {"product_id_or_url": "612668"},
        "parser_drift",
        ("title",),
        "Шуруповерт аккумуляторный Makita LXT DDF083Z 18 В без АКБ и ЗУ",
    ),
    Case(
        "vseinstrumenti",
        "vseinstrumenti_card",
        "_cdp_render",
        {"product_id_or_url": "1712"},
        "parser_drift",
        ("title",),
        "Перфоратор Bosch GBH 2-26 DRE 0.611.253.708 0611253708",
    ),
    Case(
        "goldapple",
        "goldapple_card",
        "_cdp_fetch_json",
        {"item_id_or_url": "3216800006"},
        "parser_drift",
        ("title",),
        "VIVIENNE SABO Cabaret premiere — Тушь для ресниц с эффектом сценического объёма",
    ),
    Case(
        "domlenta",
        "domlenta_card",
        "_post_json_with_retries",
        {"product_id_or_url": "5859"},
        "parser_drift",
        ("title",),
        "Шуруповерт аккумуляторная Worx wx242 4В 1*1,5Ач",
    ),
    Case(
        "baucenter",
        "baucenter_search",
        "_fetch_html",
        {"query": "шуруповерт"},
        "parser_drift",
        ("items", 0, "product_id"),
        "706000602",
    ),
    Case(
        "maxidom",
        "maxidom_card",
        "_fetch_html",
        {"product_id_or_url": "https://www.maxidom.ru/catalog/dreli-shurupoverty-setevye/1001604252/"},
        "parser_drift",
        ("title",),
        "дрель-шуруповерт ИНТЕРСКОЛ ДШ-10/320Э2 320Вт",
    ),
    Case(
        "lemanapro",
        "lemanapro_card",
        "_cdp_render",
        {"product_id_or_url": "89348554"},
        "parser_drift",
        ("title",),
        "Дрель-шуруповерт аккумуляторная бесщеточная Neolaser NCDB-63, 20 В Li-ion 2x4 Ач",
    ),
    Case(
        "plati",
        "plati_card",
        "_get_text_with_retries",
        {"product_id_or_url": "4758641"},
        "parser_drift",
        ("title",),
        "Cyberpunk 2077 STEAM GIFT МИР КРОМЕ РУ И РБ + ВЫБОР ИЗДАНИЯ",
    ),
    Case(
        "ggsel",
        "ggsel_card",
        "_request_text_with_retries",
        {"product_id_or_url": "3992406"},
        "parser_drift",
        ("title",),
        "Cyberpunk 2077 +ВЫБОР ИЗДАНИЯ · STEAM GIFT · АВТО",
    ),
    Case(
        "wmcentre",
        "wmcentre_card",
        "_get_html_once",
        {"product_id_or_url": "3564688"},
        "parser_drift",
        ("title",),
        "💳 Cyberpunk 2077 (PS4/RUS) П3-Активация",
    ),
    Case(
        "funpay",
        "funpay_card",
        "_fetch_html",
        {"offer_id_or_url": "82796224"},
        "parser_drift",
        ("title",),
        "⚡ АВТОВЫДАЧА 24/7 | Land of Puzzles: Castles (STEAM КЛЮЧ, GLOBAL) | +1 К ИГРАМ (НЕ DLC!) 🎮",
    ),
    Case(
        "playerok",
        "playerok_card",
        "_request_json",
        {"item_id_or_url": "2093788ce896-minecraft-java-bedrock-licenziya-polnyy-dostup-pochta"},
        "parser_drift",
        ("title",),
        "❄️ Minecraft Java + Bedrock [Лицензия] ✅ | Полный доступ 🔐+ Почта🎄",
    ),
)

# Reuse each public call and its healthy control, varying only the first response.
IDENTITY_CASES = tuple(
    replace(case, variant=variant)
    for case in CASES
    if case.tool in {"mvideo_card", "eldorado_card", "compday_card"}
    for variant in ("wrong_sku", "missing_sku")
)


# No caching connector is exempt: credentials, Chrome and multi-tier reads can
# all be driven offline at their transport seams. Non-response caches such as
# WB's _page1_fingerprints are metadata, covered by the source's response case.
EXEMPTIONS: dict[str, str] = {}


def fixture(source: str, name: str) -> str:
    return (ROOT / "packages" / BY_NAME[source].package / "tests" / "fixtures" / name).read_text(encoding="utf-8")


def responses(case: Case) -> tuple[Any, Any]:
    """Only HTML is captured markup; DOM dictionaries simulate the transport output."""
    if case.variant in {"wrong_sku", "missing_sku"}:
        wrong = case.variant == "wrong_sku"
        if case.source == "compday":
            cpu = fixture("compday", "card_482304.html")
            bad_html = fixture("compday", "card_570621.html") if wrong else cpu.replace("482304", "")
            return (200, bad_html), (200, cpu)
        if case.source == "mvideo":
            original = json.loads(fixture("mvideo", "card.json"))
            bad_detail = deepcopy(original)
            bad_detail["body"]["productId"] = "999999999" if wrong else None
            return bad_detail, original
        page = fixture("eldorado", "card_data.json")
        other = page.replace("400451018", "999999999" if wrong else "0", 1)
        return (200, other), (200, page)
    if case.source == "avito":
        return (200, '{"status":"error","error":{"message":"upstream unavailable"}}'), (
            200,
            fixture("avito", "js_items_live.json"),
        )
    if case.source == "aliexpress":
        good = {
            "punish": False,
            "title": "Realme Watch 5 смарт-часы",
            "price_texts": {"attached": ["2 939 ₽", "6 967 ₽"], "other": []},
            "rating_text": "4,7",
            "meta_description": "➜ 2334 заказов",
        }
        bad = {**good, "title": None, "price_texts": {"attached": [], "other": []}}
        if case.variant == "no-price":
            bad["title"] = good["title"]
        if case.variant == "no-title":
            bad["price_texts"] = good["price_texts"]
        if case.variant.startswith("search"):
            good = {
                "punish": False,
                "items": [
                    {
                        "item_id": "1005010003103368",
                        "title": good["title"],
                        "price_texts": good["price_texts"],
                        "rating": "4,7",
                        "orders": "2334",
                        "url": "https://aliexpress.ru/item/1005010003103368.html",
                    }
                ],
            }
            bad = {"punish": False, "items": []}
            if case.variant == "search-invalid-tile":
                bad = deepcopy(good)
                bad["items"][0]["sku_id"] = {"unexpected": "object"}
        return bad, good
    if case.source == "yandex_market":
        good = fixture(case.source, "card_washer.html")
        bad = good.replace('"titles"', '"titlesGone"').replace('"title"', '"titleGone"').replace('"name"', '"nameGone"')
        return (200, bad), (200, good)
    if case.source == "wildberries":
        return (200, "{}", None), (200, fixture(case.source, "card_v4_live.json"), None)
    if case.source == "ozon":
        if case.variant:
            reviews = {"reviews": [{"itemId": 123456, "content": {"score": 5, "comment": "Good review"}}]}
            good = {"widgetStates": {"webListReviews-1": json.dumps(reviews)}}
            bad = {}
            if case.variant == "invalid-review":
                reviews["reviews"][0]["content"]["score"] = {"unexpected": "object"}
                bad = {"widgetStates": {"webListReviews-1": json.dumps(reviews)}}
            return (200, json.dumps(bad)), (200, json.dumps(good))
        return (200, "{}"), (200, fixture(case.source, "search_composer_live.json"))
    if case.source == "detsky_mir":
        return (200, '{"status":404}'), (200, fixture(case.source, "card_live.json"))
    if case.source == "cian":
        captured = json.loads(fixture(case.source, "card_sale_live.json"))
        return (200, '{"kind":"ok","offerData":null}'), (
            200,
            json.dumps({"kind": "ok", "offerData": captured["offerData"]}),
        )
    if case.source in ("dns", "citilink"):
        return {}, {
            "title": "Ноутбук Lenovo IdeaPad 3",
            "price_rub": 52999.0,
            "price_text": "52 999 ₽",
            "price_texts": {"attached": ["52 999 ₽"], "other": []},
            "is_available": True,
        }
    if case.source == "taobao":
        return {}, {"title": "Phone", "price_cny": 1999, "page_title": "淘宝", "description_images": 0}
    if case.source == "lamoda":
        if case.variant == "search":
            return {"items": []}, {
                "items": [
                    {"sku": "MP002XM0VY5M", "title": "Sneakers", "price_texts": {"attached": ["2 999 ₽"], "other": []}}
                ]
            }
        good = {"error": None, "result": [{"sku": "MP002XM0VY5M", "name": "Sneakers", "price_amount": 2999}]}
        bad = {"error": "Internal server error"}
        if case.variant == "invalid-product":
            bad = deepcopy(good)
            bad["result"][0]["name"] = {"unexpected": "object"}
        return (200, json.dumps(bad)), (200, json.dumps(good))
    if case.source == "megamarket":
        return (200, '{"goods":{}}'), (200, '{"goods":{"title":"Phone","price":1999}}')
    if case.source == "regard":
        return (200, "{}"), (200, fixture("regard", "card_ryzen_live.json"))
    if case.source == "compday":
        return (200, "<html><body>broken</body></html>"), (200, fixture("compday", "card_482304.html"))
    if case.source == "bit28":
        return (200, "<html><body>broken</body></html>"), (200, fixture("bit28", "card_9700x.html"))
    if case.source == "mvideo":
        return {}, json.loads(fixture("mvideo", "card.json"))
    if case.source == "eldorado":
        return (200, "not-json"), (200, fixture("eldorado", "card_data.json"))
    if case.source == "priceru":
        return (200, "{}"), (200, fixture("priceru", "search_dyson_live.json"))
    if case.source == "youla":
        return (200, '{"errors":[{"message":"boom"}]}'), (200, fixture("youla", "search_laptop_live.json"))
    if case.source == "kns":
        return (200, "<html><body>broken</body></html>"), (200, fixture("kns", "card_i5_14600kf.html"))
    if case.source == "nix":
        return (
            (200, b"<html><body>broken</body></html>", "windows-1251", ""),
            (200, fixture("nix", "card_i5_14600k.html").encode("cp1251", errors="replace"), "windows-1251", ""),
        )
    if case.source == "onlinetrade":
        return (
            {"title": None, "price_text": None, "price_texts": {"attached": [], "other": []}},
            {
                "product_id": "3954067",
                "title": "Процессор INTEL Core i5-14600KF LGA1700 OEM",
                "price_meta": "23149",
                "price_text": "23 149 ₽",
                "old_price_text": "24 949 ₽",
                "old_price_marked": True,
                "club_price_text": None,
                "price_texts": {"attached": ["23 149 ₽", "23 149"], "other": []},
                "mpn": "CM8071504821014",
                "rating_text": "5.0",
                "review_count_text": "7",
                "is_available": True,
                "canonical_url": "https://www.onlinetrade.ru/catalogue/protsessory-c342/intel/protsessor_intel_core_i5_14600kf_lga1700_oem_cm8071504821014-3954067.html",
            },
        )
    if case.source == "vkusvill":
        return (200, "<html><body>broken</body></html>"), (200, fixture("vkusvill", "card_milk.html"))
    if case.source == "globus":
        return (200, "<html><body>broken</body></html>"), (200, fixture("globus", "card_viola_live.html"))
    if case.source == "magnit":
        return (200, "{}"), (200, fixture("magnit", "card_coffee_regular.json"))
    if case.source == "lenta":
        return (200, "{}", ""), (200, fixture("lenta", "card_milk.json"), "")
    if case.source == "auchan":
        return (200, "{}"), (200, fixture("auchan", "card_milk_live.json"))
    if case.source == "metro":
        return (200, '{"errors":[{"message":"boom"}]}'), (200, fixture("metro", "card_milk_tiers_live.json"))
    if case.source == "pyaterochka":
        base = {
            "page_url": "https://5ka.ru/product/moloko--4333821/",
            "page_title": "Пятёрочка",
            "next_page": "/product/[pluWithSlug]",
            "is_not_found": False,
            "servicepipe_wall": False,
            "parse_error": False,
            "search_result": None,
        }
        return {**base, "product": None}, {**base, "product": json.loads(fixture("pyaterochka", "card_milk.json"))}
    if case.source == "perekrestok":
        url = "https://www.perekrestok.ru/api/customer/1.4.1.0/catalog/product/plu2059346"
        return (200, "{}", url), (200, fixture("perekrestok", "card_milk.json"), url)
    if case.source == "av":
        env = {
            "status": 200,
            "retry_after": None,
            "content_type": "application/json",
            "final_url": "https://av.ru/occ/api/products/232715",
            "body_cap_exceeded": False,
        }
        return {**env, "text": "{}"}, {**env, "text": fixture("av", "card_banana_232715.json")}
    if case.source == "dixy":
        env = {
            "status": 200,
            "retry_after": None,
            "content_type": "text/html; charset=utf-8",
            "final_url": "https://dixy.ru/product/moloko-domik-v-derevne-32-950ml-ultrapasterizovannoe-2000066819/",
            "body_cap_exceeded": False,
        }
        return {**env, "text": "<html><body>broken</body></html>"}, {**env, "text": fixture("dixy", "card_milk.html")}
    if case.source == "lavka":
        return {}, json.loads(fixture("lavka", "card_milk.json"))
    if case.source == "yandex_eda":
        return {}, json.loads(fixture("yandex_eda", "card_milk.json"))
    if case.source == "uteka":
        url = "https://uteka.ru/product/ibuprofen-381556/"
        return (200, "<html><body>broken</body></html>", url), (
            200,
            fixture("uteka", "card_ibuprofen_381556_live.html"),
            url,
        )
    if case.source == "zdravcity":
        return (200, "<html><body>broken</body></html>"), (
            200,
            fixture("zdravcity", "card_nekst_348881_live.html"),
        )
    if case.source == "eapteka":
        return (200, "<html><body>broken</body></html>"), (
            200,
            fixture("eapteka", "card_ibuprofen_519998_live.html"),
        )
    if case.source == "apteka":
        bad = {
            "url": "https://apteka.ru/product/ibuprofen-kanon-6311fa7f67328a6d3bd4bf4b/",
            "page_title": "Broken",
            "h1": "",
            "qrator_wall": False,
            "not_found": False,
            "product_json_ld": None,
            "panel_price_text": None,
            "panel_price_texts": {"attached": [], "other": []},
            "basket_status": "",
            "attrs": {},
        }
        good_ld = {
            "@context": "https://schema.org",
            "@type": "Product",
            "sku": "6311fa7f67328a6d3bd4bf4b",
            "name": "Ибупрофен Канон 400 мг 20 шт. капсулы",
            "brand": {"@type": "Brand", "name": "КАНОНФАРМА ПРОДАКШН"},
            "offers": [
                {
                    "@type": "Offer",
                    "url": "/product/ibuprofen-kanon-400-mg-20-sht-kapsuly-6311fa7f67328a6d3bd4bf4b/",
                    "name": "Ибупрофен Канон 400 мг 20 шт. капсулы",
                    "priceCurrency": "RUB",
                    "price": 260,
                    "availability": "https://schema.org/InStock",
                }
            ],
        }
        good = {
            "url": "https://apteka.ru/product/ibuprofen-kanon-6311fa7f67328a6d3bd4bf4b/",
            "page_title": "Ибупрофен Канон 400 мг 20 шт. капсулы",
            "h1": "Ибупрофен Канон 400 мг 20 шт. капсулы",
            "qrator_wall": False,
            "not_found": False,
            "product_json_ld": json.dumps(good_ld, ensure_ascii=False),
            "panel_price_text": "260.00₽",
            "panel_price_texts": {"attached": ["260"], "other": []},
            "basket_status": "available",
            "attrs": {"Производитель": "Канонфарма продакшн ЗАО"},
        }
        return bad, good
    if case.source == "chitaigorod":
        return {}, json.loads(fixture("chitaigorod", "card_master_live.json"))
    if case.source == "petrovich":
        return (200, "{}"), (200, fixture("petrovich", "card_makita_live.json"))
    if case.source == "vseinstrumenti":
        bad = {
            "product_id": None,
            "title": None,
            "price_text": None,
            "price_texts": {"attached": [], "other": []},
            "not_found": False,
            "servicepipe_wall": False,
        }
        good = {
            "product_id": "1712",
            "sku_code": "Код товара: 1712",
            "title": "Перфоратор Bosch GBH 2-26 DRE 0.611.253.708 0611253708",
            "brand": "Bosch",
            "price_meta": "24280",
            "price_text": "24 280 ₽",
            "old_price_text": "27 589 ₽",
            "old_price_marked": True,
            "price_texts": {"attached": ["24 280 ₽"], "other": []},
            "rating_text": "4.7",
            "review_count_text": "526",
            "is_available": True,
            "canonical_url": "https://www.vseinstrumenti.ru/product/perforator-bosch-gbh-2-26-dre-0-611-253-708-1712/",
            "page_url": "https://www.vseinstrumenti.ru/product/perforator-bosch-gbh-2-26-dre-0-611-253-708-1712/",
            "not_found": False,
            "servicepipe_wall": False,
        }
        return bad, good
    if case.source == "goldapple":
        return (200, "{}", False), (200, fixture("goldapple", "card_sale.json"), False)
    if case.source == "domlenta":
        return (200, "{}", None), (200, fixture("domlenta", "card_drill_live.json"), None)
    if case.source == "baucenter":
        return "<html><body>broken</body></html>", fixture("baucenter", "search_drill_live.html")
    if case.source == "maxidom":
        return "<html><body>broken</body></html>", fixture("maxidom", "card_drill_live.html")
    if case.source == "lemanapro":
        bad = {
            "has_state": False,
            "qrator_wall": False,
            "not_found": False,
            "status_code": 200,
            "product_id": None,
            "title": None,
            "main_price": None,
        }
        good = {
            "has_state": True,
            "qrator_wall": False,
            "not_found": False,
            "status_code": 200,
            "product_id": "89348554",
            "title": "Дрель-шуруповерт аккумуляторная бесщеточная Neolaser NCDB-63, 20 В Li-ion 2x4 Ач",
            "main_price": 11968,
            "previous_price": None,
            "main_uom_rus": "шт.",
            "eligibility": {"homeDeliveryEligible": True, "webEligible": True},
            "canonical_url": "https://lemanapro.ru/product/drel-shurupovert-akkumulyatornaya-besshchetochnaya-neolaser-ncdb-63-89348554/",
            "page_url": "https://lemanapro.ru/product/drel-89348554/",
        }
        return bad, good
    if case.source == "plati":
        return (200, "{}", None), (200, fixture("plati", "card_cyberpunk_rub_live.json"), None)
    if case.source == "ggsel":
        return (200, "{}", None), (200, fixture("ggsel", "card_cyberpunk_live.json"), None)
    if case.source == "wmcentre":
        return (200, "<html><body>broken</body></html>", None, None), (
            200,
            fixture("wmcentre", "card_cyberpunk_ps4_live.html"),
            None,
            None,
        )
    if case.source == "funpay":
        return "<html><body>broken</body></html>", fixture("funpay", "card_steam_key_auto.html")
    if case.source == "playerok":
        return {}, json.loads(fixture("playerok", "card_minecraft_live.json"))
    raise AssertionError(case.source)


# END_BLOCK_CASES
# START_BLOCK_CONFORMANCE


def value_at(value: Any, path: tuple[str | int, ...]) -> Any:
    for key in path:
        value = value[key]
    return value


@pytest.mark.req("R-CACHE-VALIDATED", "R-CACHE-VALIDATED.recovery")
@pytest.mark.parametrize("case", CASES + IDENTITY_CASES, ids=lambda case: f"{case.source}-{case.variant or case.tool}")
async def test_rejected_response_is_not_cached(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    module = importlib.import_module(BY_NAME[case.source].module)
    # A real, enabled cache with the production capacity isolates tests.
    # The expiration counter below rules out accidental TTL-based recovery.
    monkeypatch.setattr(module, "_cache", TTLCache(ttl_s=300, max_entries=module._cache._max))
    if hasattr(module, "_min_gap"):
        monkeypatch.setattr(module, "_min_gap", 0.0)
    if hasattr(module, "_limiter"):
        monkeypatch.setattr(module._limiter, "min_gap_s", 0.0)
    if case.source == "mvideo":
        prices_payload = json.loads(fixture("mvideo", "prices.json"))

        async def mvideo_prices(*args: Any, **kwargs: Any) -> Any:
            return deepcopy(prices_payload)

        monkeypatch.setattr(module, "_fetch_prices", mvideo_prices)
    bad, good = responses(case)
    calls: list[Any] = []

    def reply(*args: Any, **kwargs: Any) -> Any:
        calls.append(args)
        assert len(calls) <= 2, "a validated response must be cached"
        return deepcopy(bad if len(calls) == 1 else good)

    async def async_reply(*args: Any, **kwargs: Any) -> Any:
        return reply(*args, **kwargs)

    if case.transport == "open_page":

        @asynccontextmanager
        async def fake_page(*args: Any, **kwargs: Any):
            payload = reply(*args, **kwargs)

            class Page:
                async def evaluate(self, script: str) -> str:
                    return json.dumps(payload)

            yield Page()

        monkeypatch.setattr(module, "open_page", fake_page)
    else:
        monkeypatch.setattr(module, case.transport, reply if case.sync else async_reply)
    if case.variant == "cdp":
        # Deliberately unavailable anonymous tier; only CDP supplies payloads.
        def unavailable(*args: Any, **kwargs: Any) -> Any:
            raise ConnectionError("offline tier-1 unavailable")

        monkeypatch.setattr(module, "_sync_curl_get", unavailable)
    tool = getattr(module, case.tool)
    if case.error in ("price_missing", "title_missing"):
        first = await tool(**case.args)
        if case.error == "price_missing":
            assert first.price_rub is None
            assert any(w.startswith("price_missing:") for w in first.meta.warnings)
        else:
            assert first.title is None  # Preserve the existing partial-card contract.
    else:
        with pytest.raises(ToolError) as caught:
            await tool(**case.args)
        assert json.loads(str(caught.value))["error"] == case.error
    assert len(calls) == 1
    rejected_cache_entries = len(module._cache)

    second = await tool(**case.args)
    data = second.model_dump(by_alias=True)
    actual = value_at(data, case.good_path)
    assert actual == case.good_value
    assert len(calls) == 2, "the repaired response must come from transport inside the TTL"
    assert rejected_cache_entries == 0, "rejected data must never enter the response cache"
    assert len(module._cache) == 1
    third = await tool(**case.args)
    assert value_at(third.model_dump(by_alias=True), case.good_path) == actual
    assert len(calls) == 2, "positive control: validated data must still be cached"
    assert module._cache.stats.expirations == 0, "all calls must remain inside the TTL"


@pytest.mark.req("R-CACHE-VALIDATED")
def test_every_response_cache_has_a_case() -> None:
    covered = {case.source for case in CASES}
    caching = set()
    for source in SOURCES:
        module = importlib.import_module(source.module)
        if any(isinstance(value, TTLCache) for value in vars(module).values()):
            caching.add(source.name)
    assert caching <= covered | EXEMPTIONS.keys(), f"missing cache cases: {caching - covered - EXEMPTIONS.keys()}"
    assert not covered - caching, "a case must exercise a real module-level cache"
    assert all(reason.strip() for reason in EXEMPTIONS.values())
    assert not covered & EXEMPTIONS.keys(), "covered sources need no exemption"


# END_BLOCK_CONFORMANCE
