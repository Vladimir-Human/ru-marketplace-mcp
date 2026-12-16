"""R-GUIDE-CONTRACTS: resources/read and public tools/call must tell the same story.

Only upstream transports are replaced. Real tools, parsers, comparison adapters,
MCP serialization and resource registration run unchanged. Captured HTML/JSON
fixtures are replayed offline alongside small synthetic API/DOM answers.
"""
# START_MODULE_CONTRACT
# PURPOSE: Verify every guide against actual MCP replies and synthetic source failures.
# SCOPE: Serialized fields/aliases/envelopes, conditional and partial prices, AliExpress challenges.
# DEPENDS: pytest; FastMCP Client; connector servers; existing offline fixtures.
# LINKS: M-RESOURCES; R-GUIDE-CONTRACTS; R-OFFLINE; R-NO-FABRICATION; R-OZON-SEARCH-NUMERIC.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _prepare: Replace upstream reads, never public tool implementations.
# _check_fields: Compare documented keys/types with concrete MCP structured content.
# test_each_guide_matches_public_tool_answer: Exercise every reference resource and its real tool.
# test_aliexpress_challenge_guide_matches_wire_error: Check challenge code and healthy recovery.
# test_price_and_partial_notes_match_wire: Check Wallet, unknown, partial and metadata semantics.
# END_MODULE_MAP

from __future__ import annotations

import copy
import importlib
import json
import re
from pathlib import Path

import httpx
import pytest
from fastmcp import Client
from mcp_core.cache import TTLCache
from mcp_core.resources import GUIDES, guide_uri
from mcp_core.transport import browser_handoff, chrome_cdp

PACKAGES = Path(__file__).resolve().parents[2]
CALLS = {
    "aliexpress_card": {"item_id_or_url": "1005010003103368"},
    "aliexpress_search": {"query": "laptop"},
    "apteka_card": {"product_id_or_url": "6311fa7f67328a6d3bd4bf4b"},
    "apteka_search": {"query": "ибупрофен 400"},
    "auchan_card": {"slug_or_url": "moloko-m-ultrapasterizovannoe-3-2-950-g"},
    "auchan_search": {"query": "молоко"},
    "av_card": {"product_id_or_url": "232715"},
    "av_search": {"query": "молоко"},
    "avito_card": {"item_id_or_url": "4612345678"},
    "avito_search": {"query": "laptop"},
    "avito_seller": {"seller_id_or_url": "seller123"},
    "baucenter_card": {"article_or_url": "706000602"},
    "baucenter_search": {"query": "шуруповерт"},
    "bit28_card": {"product_id_or_url": "https://28bit.ru/protsessor-amd-ryzen-7-9700x-oem-100-000001404/"},
    "bit28_search": {"query": "ryzen"},
    "chitaigorod_card": {"product_id_or_url": "2926100"},
    "chitaigorod_search": {"query": "Мастер и Маргарита"},
    "cian_card": {"offer_id_or_url": "331002424"},
    "cian_search": {"deal": "sale"},
    "citilink_card": {"product_url": "1234567"},
    "citilink_search": {"query": "laptop"},
    "compare_basket": {"items": ["Demo laptop", "laptop"], "sources": ["wildberries"]},
    "compare_browser_snapshot": {"handoff_id": "synthetic_handle_123", "include_image": True},
    "compare_from_url": {"url": "https://www.ozon.ru/product/demo-laptop-1234/", "sources": ["wildberries"]},
    "compare_price_history": {"source": "ozon", "product_id": "1234", "current_price_rub": 1234},
    "compare_prices": {"query": "laptop", "sources": ["wildberries"]},
    "compare_review_signals": {"reviews": [{"rating": 5, "text": "Отличный товар, без брака", "date": "2026-11-01"}]},
    "compare_watchlist": {
        "action": "evaluate",
        "query": "Demo laptop",
        "target_price_rub": 1500,
        "current_best_rub": 1234,
        "current_source": "ozon",
        "current_title": "Demo laptop",
        "current_link": "https://www.ozon.ru/product/demo-laptop-1234/",
    },
    "compare_sources": {},
    "compare_verify_offer": {
        "source": "ozon",
        "product_id_or_url": "1234",
        "expected_price_rub": 1234,
        "expected_identity": {"brand": "Demo"},
    },
    "compday_card": {"product_id_or_url": "https://www.compday.ru/komplektuyuszie/protsessory/482304.htm"},
    "compday_search": {"query": "ryzen"},
    "decision_inspect": {"source": "ozon", "product_id_or_url": "1234"},
    "detmir_card": {"product_id": 1234},
    "detmir_categories": {},
    "detmir_category": {"alias": "toys"},
    "dixy_card": {"product_slug_or_url": "moloko-domik-v-derevne-32-950ml-ultrapasterizovannoe-2000066819"},
    "dixy_search": {"query": "молоко"},
    "dns_card": {"product_url": "b7a1667f9b19ed20"},
    "dns_search": {"query": "laptop"},
    "domlenta_card": {"product_id_or_url": "5859"},
    "domlenta_search": {"query": "шуруповерт"},
    "eapteka_card": {"goods_id_or_url": "519998"},
    "eapteka_search": {"query": "ибупрофен 400"},
    "eldorado_card": {"product_url": "400451018"},
    "eldorado_search": {"query": "dyson v15"},
    "funpay_card": {"offer_id_or_url": "82796224"},
    "funpay_search": {"query": "Steam"},
    "ggsel_card": {"product_id_or_url": "3992406"},
    "ggsel_search": {"query": "Cyberpunk 2077"},
    "globus_card": {"product_id_or_url": "https://www.globus.ru/products/moloko-viola-uht-32-973ml-713696_ST"},
    "globus_search": {"query": "молоко"},
    "goldapple_card": {"item_id_or_url": "3216800006"},
    "goldapple_search": {"query": "тушь vivienne sabo"},
    "kns_card": {"slug_or_url": "processor-intel-core-i5-14600kf-oem"},
    "kns_search": {"query": "i5-14600K"},
    "lamoda_card": {"sku_or_url": "MP002XM1RMM3"},
    "lamoda_search": {"query": "laptop"},
    "lavka_card": {"product_id_or_url": "c6d535a8d64041f6879dc3c82b4642a8000100010001"},
    "lavka_search": {"query": "молоко"},
    "lemanapro_card": {"product_id_or_url": "89348554"},
    "lemanapro_search": {"query": "шуруповерт"},
    "lenta_card": {"product_id_or_url": "359472"},
    "lenta_search": {"query": "молоко"},
    "magnit_card": {"product_id_or_url": "8000008410"},
    "magnit_search": {"query": "молоко"},
    "marketplace_health": {},
    "marketplace_sources": {},
    "maxidom_card": {"product_id_or_url": "https://www.maxidom.ru/catalog/dreli-shurupoverty-setevye/1001604252/"},
    "maxidom_search": {"query": "шуруповерт"},
    "megamarket_card": {"item_id_or_url": "1234567"},
    "megamarket_search": {"query": "laptop"},
    "metro_card": {"item_id_or_url": "3-2-prof-line-ekoniva-bzmzh-1l"},
    "metro_search": {"query": "молоко"},
    "mvideo_card": {"product_url": "400839571"},
    "mvideo_search": {"query": "dyson v15"},
    "nix_card": {"good_id_or_url": "https://www.nix.ru/autocatalog/intel/CPU-Intel-Core-i5-14600K_756942.html"},
    "nix_search": {"query": "i5-14600K"},
    "onlinetrade_card": {"product_id_or_url": "3954067"},
    "onlinetrade_search": {"query": "Intel Core i5-14600K"},
    "ozon_card": {"sku_or_path": "1234"},
    "ozon_reviews": {"sku_or_path": "1234", "limit": 2},
    "ozon_seller": {"seller_id": 42},
    "ozon_search": {"query": "laptop"},
    "perekrestok_card": {"product_id_or_url": "2059346"},
    "perekrestok_search": {"query": "кофе"},
    "petrovich_card": {"product_id_or_url": "612668"},
    "petrovich_search": {"query": "шуруповерт makita"},
    "plati_card": {"product_id_or_url": "4758641"},
    "plati_search": {"query": "Cyberpunk 2077"},
    "playerok_card": {"item_id_or_url": "2093788ce896-minecraft-java-bedrock-licenziya-polnyy-dostup-pochta"},
    "playerok_search": {"query": "Minecraft"},
    "priceru_card": {"item_id_or_url": "131846"},
    "priceru_search": {"query": "dyson v15"},
    "pyaterochka_card": {"product_id_or_url": "4333821"},
    "pyaterochka_search": {"query": "молоко"},
    "regard_card": {"product_id_or_url": "702624"},
    "regard_search": {"query": "ryzen"},
    "taobao_card": {"item_id_or_url": "123456789012"},
    "taobao_search": {"query": "laptop"},
    "uteka_card": {"product_id_or_url": "381556"},
    "uteka_search": {"query": "ибупрофен 400"},
    "vkusvill_card": {"slug_or_url": "moloko-3-49759"},
    "vkusvill_search": {"query": "молоко"},
    "vseinstrumenti_card": {"product_id_or_url": "1712"},
    "vseinstrumenti_search": {"query": "шуруповерт makita"},
    "wb_card": {"nm_ids": [1234]},
    "wb_categories": {},
    "wb_category_products": {"shard": "electronic", "query": "cat=1"},
    "wb_questions": {"imt_id": 1234},
    "wb_reviews": {"imt_id": 1234},
    "wb_root_info": {"nm_id": 1234},
    "wb_search": {"query": "laptop"},
    "wb_seller": {"supplier_id": 1234},
    "wmcentre_card": {"product_id_or_url": "3564688"},
    "wmcentre_search": {"query": "Cyberpunk 2077"},
    "yandex_card": {"product_id": "4315891968"},
    "yandex_eda_card": {"product_id_or_url": "perekryostok_dn3hm/09fe3ce5-77db-4edd-ab53-18beabd501ba"},
    "yandex_eda_search": {"query": "молоко"},
    "yandex_search": {"query": "laptop"},
    "youla_card": {"item_id_or_url": "69ee08d398da3b020102cd9d"},
    "youla_search": {"query": "laptop"},
    "zdravcity_card": {"alias_or_url": "nekst-uno-jekspress-forte-kapsuly-400mg-20sht-0225578"},
    "zdravcity_search": {"query": "ибупрофен 400"},
}


# START_BLOCK_SYNTHETIC_UPSTREAM
class OfflineNetworkGuard(BaseException):
    """A forgotten transport stub must fail, not become an expected tool error."""


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    def refuse(*args, **kwargs):
        raise OfflineNetworkGuard("guide contracts must not open a browser or a network connection")

    monkeypatch.setattr(chrome_cdp, "open_page", refuse)
    monkeypatch.setattr(httpx.AsyncClient, "send", refuse)
    monkeypatch.setenv("COMPARE_SNAPSHOT_IMAGES", "auto")


def _fixture(source, name):
    return (PACKAGES / f"{source}-connector/tests/fixtures" / name).read_text(encoding="utf-8")


def _stub(monkeypatch, module, name, payload):
    async def answer(*args, **kwargs):
        return copy.deepcopy(payload)

    monkeypatch.setattr(module, name, answer)


def _module(tool_name):
    if tool_name == "decision_inspect":
        return importlib.import_module("compare_connector.decision_server")
    if tool_name.startswith("yandex_eda_"):
        return importlib.import_module("yandex_eda_connector.server")
    return importlib.import_module(f"{tool_name.split('_', 1)[0]}_connector.server")


def _prepare(monkeypatch, tool_name, mode="normal"):
    module = _module(tool_name)
    prefix = "yandex_eda" if tool_name.startswith("yandex_eda_") else tool_name.split("_", 1)[0]
    if hasattr(module, "_cache"):
        monkeypatch.setattr(module, "_cache", TTLCache(ttl_s=60))
    if hasattr(module, "_polite_wait"):
        _stub(monkeypatch, module, "_polite_wait", None)
    if prefix in ("compare", "decision"):
        _prepare(monkeypatch, "ozon_card", mode)
        _prepare(monkeypatch, "wb_search", mode)
        _stub(
            monkeypatch,
            browser_handoff,
            "snapshot_handoff",
            {
                "image_data": "/9j/2Q==",
                "mime_type": "image/jpeg",
                "width": 1,
                "height": 1,
                "captured_at": "2026-11-02T00:00:00+00:00",
                "handoff_expires_at": "2026-11-02T00:01:00+00:00",
                "operation": "synthetic",
                "page_origin": "https://example.com",
            },
        )
    elif prefix == "wb":
        monkeypatch.setattr(module, "_settings", module._settings.model_copy(update={"transport": "api"}))
        product = {
            "id": 1234,
            "name": "Demo laptop",
            "brand": "Demo",
            "supplier": "Shop",
            "supplierId": 3,
            "totalQuantity": 2,
            "sizes": [{"price": {"product": 123400, "basic": 150000}}],
        }
        if mode == "unknown":
            product["sizes"] = []
            product.pop("totalQuantity")

        async def wb_read(client, url, *args, **kwargs):
            if "feedbacks" in url:
                data = {
                    "feedbacks": [{"productValuation": 5, "text": "Useful", "wbUserDetails": {"name": "Buyer"}}],
                    "feedbackCount": 1,
                    "valuation": 5,
                    "valuationDistribution": {"5": 1},
                }
            elif "questions" in url:
                data = {"count": 1, "questions": [{"id": "q1", "text": "Size?", "answer": {"text": "Large"}}]}
            elif "card.json" in url:
                data = {"imt_id": 1234, "options": [{"name": "Material", "value": "Steel"}]}
            elif "supplier" in url:
                data = {"supplierName": "Shop", "inn": "1234567890"}
            elif "menu" in url:
                data = [{"id": 1, "name": "Electronics", "shard": "electronic", "query": "cat=1", "childs": []}]
            else:
                data = {"products": [product], "total": 1}
            return 200, json.dumps(data), None

        monkeypatch.setattr(module, "_safe_get_text", wb_read)
        if mode == "wallet":
            monkeypatch.setattr(module, "_settings", module._settings.model_copy(update={"transport": "dom"}))
            _stub(
                monkeypatch,
                module.dom_transport,
                "render",
                {
                    "title": "Wildberries",
                    "tiles": [
                        {
                            "nm": "1234",
                            "label": "Demo laptop",
                            "lines": ["1 000 ₽", "1 500 ₽", "с WB Кошельком", "Demo", "/", "Demo laptop"],
                            "del": ["1 500 ₽"],
                            "wallet": [],
                        }
                    ],
                },
            )
    elif prefix == "ozon":
        review = {"itemId": 1234, "score": 4, "content": {"comment": "Useful"}, "author": {"firstName": "Buyer"}}
        paging = {"total": 1}
        if mode == "partial":
            paging = {"total": 2, "nextButton": "?page=2&page_key=abc&sort=published_at_desc"}
        widgets = {
            "webPrice-1": {"price": "1 234 ₽", "cardPrice": "1 000 ₽", "originalPrice": "1 500 ₽", "isAvailable": True},
            "webProductHeading-1": {"title": "Demo laptop"},
            "webListReviews-1": {"paging": paging, "reviews": [review]},
            "webReviewProductScore-1": {"totalScore": 4, "reviewsCount": 1, "score": []},
            "tileGridDesktop-1": {
                "items": [
                    {
                        "sku": 1234,
                        "mainState": [
                            {"type": "textDS", "id": "name", "textDS": {"text": "Demo laptop"}},
                        ],
                    }
                ]
            },
        }
        if tool_name == "ozon_seller":
            monkeypatch.setenv("OZON_API_MODE", "web")
            widgets = {"textBlock-1": {"body": [{"textAtom": {"text": "ООО Ромашка\nИНН: 0123456789"}}]}}
        if tool_name == "ozon_search":
            # R-OZON-SEARCH-NUMERIC: exercise non-null wire types on real captured atoms.
            captured = json.loads(_fixture("ozon", "search_composer_live.json"))["widgetStates"]
            widgets.update({key: json.loads(value) for key, value in captured.items()})
            del widgets["tileGridDesktop-1"]
        calls = []

        async def composer(path, ctx):
            calls.append(path)
            if mode == "partial" and len(calls) > 1:
                return 503, "unavailable", "synthetic"
            return 200, json.dumps({"widgetStates": {k: json.dumps(v) for k, v in widgets.items()}}), "synthetic"

        monkeypatch.setattr(module, "_fetch_composer", composer)
    elif prefix == "yandex":
        filename = "card_washer.html" if tool_name.endswith("card") else "search_kettle.html"
        if mode == "empty":
            filename = "search_empty.html"
        page = _fixture("yandex", filename)
        if mode in ("plus", "regular"):
            price = {"mainPrice": {"price": {"value": 900, "currency": "RUR"}}, "oldPrices": []}
            if mode == "regular":
                price["oldPrices"] = [{"type": "regular", "price": {"value": 1500, "currency": "RUR"}}]
            collections = {
                "price": {"p": price},
                "titleV2": {"t": {"title": "Demo laptop"}},
                "allPrices": {"a": {"baobab": {"productId": "123456", "skuId": "sku1"}}},
            }
            page = (
                '<html><noframes data-apiary="patch">' + json.dumps({"collections": collections}) + "</noframes></html>"
            )
        _stub(monkeypatch, module, "_fetch_html", page)
    elif prefix == "detmir":
        product = {"id": 1234, "title": "Demo toy", "price": {"price": 1234, "currency": "RUB"}}
        payload = (
            {"item": product}
            if tool_name.endswith("card")
            else {
                "items": [product],
                "meta": {"length": 1},
            }
        )
        if tool_name.endswith("categories"):
            payload = {"data": [{"id": 1, "alias": "toys", "title": "Toys"}], "meta": {"total": 1}}
        _stub(monkeypatch, module, "_fetch_json", payload)
    elif prefix == "avito":
        product = {
            "@type": "Product",
            "sku": "4612345678",
            "name": "Demo laptop",
            "offers": {"price": "1234", "priceCurrency": "RUB"},
        }
        html = '<script type="application/ld+json">' + json.dumps(product) + "</script>"
        if tool_name.endswith("seller"):
            html = _fixture("avito", "seller_profile_brands_27696b66.html")
        _stub(monkeypatch, module, "_fetch_item_page", (200, html, "cdp"))
        _stub(
            monkeypatch,
            module,
            "_fetch",
            (
                200,
                json.dumps(
                    {
                        "totalCount": 1,
                        "items": [
                            {"id": 4612345678, "title": "Demo laptop", "price": 1234, "seller": {"name": "Shop"}},
                        ],
                    }
                ),
                "synthetic",
            ),
        )
    elif prefix == "cian":
        search = json.loads(_fixture("cian", "search_sale_live.json"))
        card = json.loads(_fixture("cian", "card_sale_live.json"))
        _stub(monkeypatch, module, "_fetch_search", (200, json.dumps(search), "cdp"))
        _stub(
            monkeypatch,
            module,
            "_fetch_card",
            (
                200,
                json.dumps(
                    {
                        "kind": "ok",
                        "title": "Sale",
                        "url": "https://www.cian.ru/sale/flat/331002424/",
                        "offerData": card["offerData"],
                    }
                ),
                "cdp",
            ),
        )
    elif prefix == "megamarket":

        async def same_url(url, ctx=None):
            return url

        monkeypatch.setattr(module, "_final_catalog_url", same_url)
        monkeypatch.setattr(module, "_USE_PROFILE_ADDRESS", False)
        item = {"id": 1234567, "title": "Demo laptop", "price": 1234, "isAvailable": True}
        _stub(
            monkeypatch,
            module,
            "_post",
            {"goods": item} if tool_name.endswith("card") else {"items": [item], "total": 1},
        )
    elif prefix == "lamoda":
        _stub(
            monkeypatch,
            module,
            "_graphql_card",
            {
                "sku": "MP002XM1RMM3",
                "name": "Demo shoes",
                "price_amount": 1234,
                "sizes": [{"size": "40", "is_available": True}],
            },
        )
        _stub(
            monkeypatch,
            module,
            "_cdp_render_search",
            {
                "title": "Lamoda",
                "items": [
                    {"sku": "MP002XM1RMM3", "title": "Demo shoes", "price_rub": 1234},
                ],
            },
        )
    elif prefix in ("dns", "citilink"):
        payload = {"title": "Demo laptop", "page_title": "Product", "price_rub": 1234, "is_available": True}
        if tool_name.endswith("search"):
            payload = {
                "title": "Catalog",
                "items": [
                    {
                        "product_id": "1234567",
                        "title": "Demo laptop",
                        "price_meta": "1234",
                        "price_text": "1 234 ₽",
                        "price_texts": {"attached": ["1 234 ₽"], "other": []},
                    }
                ],
            }
        _stub(monkeypatch, module, "_cdp_render", payload)
    elif prefix == "taobao":
        item = {
            "item_id": "123456789012",
            "title": "Demo laptop",
            "price_cny": 1234,
            "url": "https://item.taobao.com/item.htm?id=123456789012",
        }
        payload = {"title": "Product", "page_title": "Product", "price_cny": 1234, "description_images": 2}
        if tool_name.endswith("search"):
            payload = {"title": "Catalog", "grid_loading": False, "items": [item], "anchors_total": 100}
        _stub(monkeypatch, module, "_cdp_render", payload)
    elif prefix == "aliexpress":
        item = {
            "item_id": "1005010003103368",
            "title": "Demo laptop",
            "price_texts": {"attached": ["1 234 ₽", "1 500 ₽"], "other": []},
        }
        payload = {"punish": False, **item, "rating_text": "4,5"}
        if tool_name.endswith("search"):
            payload = {"punish": False, "page_title": "Catalog", "items": [item]}
        if mode == "challenge":
            payload = {"punish": True, "page_title": "Check", "items": []}
        method = "_cdp_card" if tool_name.endswith("card") else "_cdp_render_search"
        _stub(monkeypatch, module, method, payload)
    elif prefix == "regard":
        monkeypatch.setattr(module._limiter, "min_gap_s", 0.0)
        _stub(monkeypatch, module, "_post_text_with_retries", (200, _fixture("regard", "search_ryzen_live.json"), None))
        _stub(monkeypatch, module, "get_text_with_retries", (200, _fixture("regard", "card_ryzen_live.json")))
    elif prefix == "compday":
        filename = "card_482304.html" if tool_name.endswith("card") else "search_9700x.html"
        _stub(monkeypatch, module, "_fetch_html", _fixture("compday", filename))
    elif prefix == "bit28":
        filename = "card_9700x.html" if tool_name.endswith("card") else "search_9700x.html"
        _stub(monkeypatch, module, "_fetch_html", _fixture("bit28", filename))
    elif prefix == "mvideo":
        monkeypatch.setattr(module._limiter, "min_gap_s", 0.0)
        search_ids = json.loads(_fixture("mvideo", "search_ids.json"))
        details = json.loads(_fixture("mvideo", "details_list.json"))
        prices = json.loads(_fixture("mvideo", "prices.json"))
        card = json.loads(_fixture("mvideo", "card.json"))

        async def mvideo_req(method, url, label, **kwargs):
            if "/bff/products/v2/search" in url:
                return copy.deepcopy(search_ids)
            if "/bff/product-details/list" in url:
                return copy.deepcopy(details)
            if "/bff/products/prices" in url:
                return copy.deepcopy(prices)
            return copy.deepcopy(card)

        monkeypatch.setattr(module, "_request_json", mvideo_req)
    elif prefix == "eldorado":
        monkeypatch.setattr(module._limiter, "min_gap_s", 0.0)
        filename = "card_data.json" if tool_name.endswith("card") else "search_data.json"
        _stub(monkeypatch, module, "_fetch_text", (200, _fixture("eldorado", filename)))
    elif prefix == "priceru":
        monkeypatch.setattr(module._limiter, "min_gap_s", 0.0)
        search_txt = _fixture("priceru", "search_dyson_live.json")
        model_txt = _fixture("priceru", "model_card_live.json")
        offers_txt = _fixture("priceru", "model_offers_live.json")

        async def priceru_raw(method, url, **kwargs):
            if url.endswith("/v4/search"):
                return 200, search_txt
            if "/offers" in url:
                return 200, offers_txt
            return 200, model_txt

        monkeypatch.setattr(module, "_request_raw", priceru_raw)
    elif prefix == "youla":
        monkeypatch.setattr(module._limiter, "min_gap_s", 0.0)
        filename = "card_dyson_live.json" if tool_name.endswith("card") else "search_laptop_live.json"
        _stub(monkeypatch, module, "_request_raw", (200, _fixture("youla", filename)))
    elif prefix == "kns":
        monkeypatch.setattr(module._limiter, "min_gap_s", 0.0)
        _stub(monkeypatch, module, "_get_with_location", (200, _fixture("kns", "search_i5_14600k.html"), ""))
        _stub(monkeypatch, module, "get_text_with_retries", (200, _fixture("kns", "card_i5_14600kf.html")))
    elif prefix == "nix":
        monkeypatch.setattr(module._limiter, "min_gap_s", 0.0)
        card_bytes = _fixture("nix", "card_i5_14600k.html").encode("cp1251", errors="replace")
        _stub(monkeypatch, module, "_ensure_anon_cookie", "fixture-cookie")
        _stub(monkeypatch, module, "_post_fast_search", (200, _fixture("nix", "search_i5_14600k.json")))
        _stub(monkeypatch, module, "_get_bytes_with_retries", (200, card_bytes, "windows-1251", ""))
    elif prefix == "onlinetrade":
        monkeypatch.setattr(module, "_min_gap", 0.0)
        item = {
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
            "url": "https://www.onlinetrade.ru/catalogue/protsessory-c342/intel/protsessor_intel_core_i5_14600kf_lga1700_oem_cm8071504821014-3954067.html",
            "canonical_url": "https://www.onlinetrade.ru/catalogue/protsessory-c342/intel/protsessor_intel_core_i5_14600kf_lga1700_oem_cm8071504821014-3954067.html",
            "image_url": "",
        }
        payload = item if tool_name.endswith("card") else {"page_title": "Поиск", "items": [item]}
        _stub(monkeypatch, module, "_cdp_render", payload)
    elif prefix == "vkusvill":
        monkeypatch.setattr(module._limiter, "min_gap_s", 0.0)
        filename = "card_milk.html" if tool_name.endswith("card") else "search_milk.html"
        _stub(monkeypatch, module, "get_text_with_retries", (200, _fixture("vkusvill", filename)))
    elif prefix == "globus":
        monkeypatch.setattr(module._limiter, "min_gap_s", 0.0)
        filename = "card_viola_live.html" if tool_name.endswith("card") else "search_milk_live.html"
        _stub(monkeypatch, module, "_fetch_raw", (200, _fixture("globus", filename)))
    elif prefix == "magnit":
        monkeypatch.setattr(module._limiter, "min_gap_s", 0.0)
        filename = "card_coffee_regular.json" if tool_name.endswith("card") else "search_milk.json"
        _stub(monkeypatch, module, "_send_request", (200, _fixture("magnit", filename)))
    elif prefix == "lenta":
        monkeypatch.setattr(module, "_min_gap", 0.0)
        filename = "card_milk.json" if tool_name.endswith("card") else "search_milk.json"
        _stub(monkeypatch, module, "_cdp_api_call", (200, _fixture("lenta", filename), ""))
    elif prefix == "auchan":
        monkeypatch.setattr(module._limiter, "min_gap_s", 0.0)
        filename = "card_milk_live.json" if tool_name.endswith("card") else "search_milk_live.json"
        _stub(monkeypatch, module, "_request_raw", (200, _fixture("auchan", filename)))
    elif prefix == "metro":
        monkeypatch.setattr(module._limiter, "min_gap_s", 0.0)
        filename = "card_milk_tiers_live.json" if tool_name.endswith("card") else "search_milk_live.json"
        _stub(monkeypatch, module, "_request_raw", (200, _fixture("metro", filename)))
    elif prefix == "pyaterochka":
        monkeypatch.setattr(module, "_min_gap", 0.0)
        is_card = tool_name.endswith("card")
        data = json.loads(_fixture("pyaterochka", "card_milk.json" if is_card else "search_milk.json"))
        _stub(
            monkeypatch,
            module,
            "_cdp_render",
            {
                "page_url": "https://5ka.ru/product/moloko--4333821/"
                if is_card
                else "https://5ka.ru/search/?text=test",
                "page_title": "Пятёрочка",
                "next_page": "/product/[pluWithSlug]" if is_card else "/search",
                "is_not_found": False,
                "servicepipe_wall": False,
                "parse_error": False,
                "search_result": None if is_card else data,
                "product": data if is_card else None,
            },
        )
    elif prefix == "perekrestok":
        monkeypatch.setattr(module, "_min_gap", 0.0)
        is_card = tool_name.endswith("card")
        url = (
            "https://www.perekrestok.ru/api/customer/1.4.1.0/catalog/product/plu2059346"
            if is_card
            else "https://www.perekrestok.ru/api/customer/1.4.1.0/catalog/product/feed"
        )
        _stub(
            monkeypatch,
            module,
            "_cdp_fetch",
            (200, _fixture("perekrestok", "card_milk.json" if is_card else "search_coffee.json"), url),
        )
    elif prefix == "av":
        monkeypatch.setattr(module, "_min_gap", 0.0)
        if tool_name.endswith("card"):
            text = _fixture("av", "card_banana_232715.json")
            ct, url = "application/json", "https://av.ru/occ/api/products/232715"
        else:
            raw_list = [
                ["ShallowReactive", 1],
                {"data": 2},
                ["ShallowReactive", 3],
                {"catalog-/search": 4},
                json.loads(_fixture("av", "search_milk.json")),
            ]
            text = f'<!DOCTYPE html><html><body><script id="__NUXT_DATA__" type="application/json">{json.dumps(raw_list, ensure_ascii=False)}</script></body></html>'
            ct, url = "text/html; charset=utf-8", "https://av.ru/search?freeText=milk"
        _stub(
            monkeypatch,
            module,
            "_cdp_fetch",
            {
                "status": 200,
                "retry_after": None,
                "content_type": ct,
                "final_url": url,
                "text": text,
                "body_cap_exceeded": False,
            },
        )
    elif prefix == "dixy":
        monkeypatch.setattr(module, "_min_gap", 0.0)
        is_card = tool_name.endswith("card")
        _stub(
            monkeypatch,
            module,
            "_cdp_fetch",
            {
                "status": 200,
                "retry_after": None,
                "content_type": "text/html; charset=utf-8" if is_card else "application/json; charset=utf-8",
                "final_url": "https://dixy.ru/product/moloko-domik-v-derevne-32-950ml-ultrapasterizovannoe-2000066819/"
                if is_card
                else "https://dixy.ru/ajax/listing-json.php",
                "text": _fixture("dixy", "card_milk.html" if is_card else "search_milk.json"),
                "body_cap_exceeded": False,
            },
        )
    elif prefix == "lavka":
        monkeypatch.setattr(module, "_min_gap", 0.0)
        filename = "card_milk.json" if tool_name.endswith("card") else "search_milk.json"
        _stub(monkeypatch, module, "_post_json", json.loads(_fixture("lavka", filename)))
    elif prefix == "yandex_eda":
        monkeypatch.setattr(module, "_min_gap", 0.0)
        if tool_name.endswith("card"):
            _stub(monkeypatch, module, "_cdp_fetch_card", json.loads(_fixture("yandex-eda", "card_milk.json")))
        else:
            _stub(monkeypatch, module, "_post_json", json.loads(_fixture("yandex-eda", "search_milk.json")))
    elif prefix == "uteka":
        monkeypatch.setattr(module._limiter, "min_gap_s", 0.0)
        is_card = tool_name.endswith("card")
        fname = "card_ibuprofen_381556_live.html" if is_card else "search_ibuprofen400_live.html"
        url = "https://uteka.ru/product/ibuprofen-381556/" if is_card else "https://uteka.ru/search/"
        _stub(monkeypatch, module, "_request_raw", (200, _fixture("uteka", fname), url))
    elif prefix == "zdravcity":
        monkeypatch.setattr(module._limiter, "min_gap_s", 0.0)
        fname = "card_nekst_348881_live.html" if tool_name.endswith("card") else "search_ibuprofen400_live.html"
        _stub(monkeypatch, module, "_request_raw", (200, _fixture("zdravcity", fname)))
    elif prefix == "eapteka":
        monkeypatch.setattr(module._limiter, "min_gap_s", 0.0)
        fname = "card_ibuprofen_519998_live.html" if tool_name.endswith("card") else "search_ibuprofen400_live.html"
        _stub(monkeypatch, module, "_request_raw", (200, _fixture("eapteka", fname)))
    elif prefix == "apteka":
        monkeypatch.setattr(module, "_min_gap", 0.0)
        if tool_name.endswith("card"):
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
            payload = {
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
        else:
            payload = {
                "url": "https://apteka.ru/search/?q=ibuprofen",
                "page_title": "Поиск",
                "qrator_wall": False,
                "empty_banner": False,
                "total_text": "1",
                "items": [
                    {
                        "product_id": "68a3049499593048ebf62918",
                        "slug": "ibuprofen-400-mg-20-sht-68a3049499593048ebf62918",
                        "title": "ИБУПРОФЕН 400 мг 20 шт.",
                        "brand": "Шрея",
                        "variants": [],
                        "is_from_price": False,
                        "price_text": "132₽",
                        "price_texts": {"attached": ["132"], "other": []},
                        "href": "/product/ibuprofen-400-mg-20-sht-68a3049499593048ebf62918/",
                    }
                ],
            }
        _stub(monkeypatch, module, "_cdp_render", payload)
    elif prefix == "chitaigorod":
        monkeypatch.setattr(module._limiter, "min_gap_s", 0.0)
        fname = "card_master_live.json" if tool_name.endswith("card") else "search_master_live.json"
        _stub(monkeypatch, module, "_get_api_json", json.loads(_fixture("chitaigorod", fname)))
    elif prefix == "petrovich":
        monkeypatch.setattr(module, "_min_gap", 0.0)
        fname = "card_makita_live.json" if tool_name.endswith("card") else "search_makita_live.json"
        _stub(monkeypatch, module, "_cdp_fetch_json", (200, _fixture("petrovich", fname)))
    elif prefix == "vseinstrumenti":
        monkeypatch.setattr(module, "_min_gap", 0.0)
        if tool_name.endswith("card"):
            payload = {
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
                "canonical_url": "https://www.vseinstrumenti.ru/product/perforator-bosch-1712/",
                "page_url": "https://www.vseinstrumenti.ru/product/perforator-bosch-1712/",
                "not_found": False,
                "servicepipe_wall": False,
            }
        else:
            payload = {
                "title": "Поиск",
                "page_url": "https://www.vseinstrumenti.ru/search/?what=makita",
                "empty_notice": False,
                "servicepipe_wall": False,
                "items": [
                    {
                        "product_id": "1712",
                        "title": "Перфоратор Bosch GBH 2-26 DRE",
                        "price_text": "24 280 ₽",
                        "price_texts": {"attached": ["24 280 ₽"], "other": []},
                        "is_available": True,
                        "url": "https://www.vseinstrumenti.ru/product/perforator-bosch-1712/",
                    }
                ],
            }
        _stub(monkeypatch, module, "_cdp_render", payload)
    elif prefix == "goldapple":
        monkeypatch.setattr(module, "_min_gap", 0.0)
        fname = "card_sale.json" if tool_name.endswith("card") else "search_vivienne.json"
        _stub(monkeypatch, module, "_cdp_fetch_json", (200, _fixture("goldapple", fname), False))
    elif prefix == "domlenta":
        monkeypatch.setattr(module, "_min_gap", 0.0)
        fname = "card_drill_live.json" if tool_name.endswith("card") else "search_drill_live.json"
        _stub(monkeypatch, module, "_post_json_with_retries", (200, _fixture("domlenta", fname), None))
    elif prefix == "baucenter":
        monkeypatch.setattr(module, "_min_gap", 0.0)
        search_html = _fixture("baucenter", "search_drill_live.html")
        article_html = _fixture("baucenter", "search_by_article_live.html")
        card_html = _fixture("baucenter", "card_drill_live.html")

        async def baucenter_fetch(url, label):
            if label == "baucenter_card":
                return article_html if "query=" in url else card_html
            return search_html

        monkeypatch.setattr(module, "_fetch_html", baucenter_fetch)
    elif prefix == "maxidom":
        monkeypatch.setattr(module, "_min_gap", 0.0)
        fname = "card_drill_live.html" if tool_name.endswith("card") else "search_drill_live.html"
        _stub(monkeypatch, module, "_fetch_html", _fixture("maxidom", fname))
    elif prefix == "lemanapro":
        monkeypatch.setattr(module, "_min_gap", 0.0)
        if tool_name.endswith("card"):
            payload = {
                "has_state": True,
                "qrator_wall": False,
                "not_found": False,
                "status_code": 200,
                "product_id": "89348554",
                "title": "Дрель-шуруповерт аккумуляторная бесщеточная Neolaser NCDB-63",
                "main_price": 11968,
                "previous_price": None,
                "main_uom_rus": "шт.",
                "eligibility": {"homeDeliveryEligible": True, "webEligible": True},
                "canonical_url": "https://lemanapro.ru/product/drel-89348554/",
                "page_url": "https://lemanapro.ru/product/drel-89348554/",
            }
        else:
            payload = {
                "has_state": True,
                "qrator_wall": False,
                "empty_notice": False,
                "total_count": 1,
                "page_url": "https://lemanapro.ru/search/?q=shurupovert",
                "page_title": "Поиск",
                "products": [
                    {
                        "product_id": "89348554",
                        "title": "Дрель-шуруповерт Neolaser NCDB-63",
                        "brand": "NEOLASER",
                        "main_price": 11968,
                        "previous_price": None,
                        "main_uom_rus": "шт.",
                        "eligibility": {"homeDeliveryEligible": True, "webEligible": True},
                        "url": "/product/drel-89348554/",
                    }
                ],
            }
        _stub(monkeypatch, module, "_cdp_render", payload)
    elif prefix == "plati":
        monkeypatch.setattr(module, "_min_gap", 0.0)
        fname = "card_cyberpunk_rub_live.json" if tool_name.endswith("card") else "search_cyberpunk_live.json"
        _stub(monkeypatch, module, "_get_text_with_retries", (200, _fixture("plati", fname), None))
    elif prefix == "ggsel":
        monkeypatch.setattr(module, "_min_gap", 0.0)
        fname = "card_cyberpunk_live.json" if tool_name.endswith("card") else "search_cyberpunk_live.json"
        _stub(monkeypatch, module, "_request_text_with_retries", (200, _fixture("ggsel", fname), None))
    elif prefix == "wmcentre":
        monkeypatch.setattr(module, "_min_gap", 0.0)
        fname = "card_cyberpunk_ps4_live.html" if tool_name.endswith("card") else "search_cyberpunk_live.html"
        _stub(monkeypatch, module, "_get_html_once", (200, _fixture("wmcentre", fname), None, None))
    elif prefix == "funpay":
        monkeypatch.setattr(module, "_min_gap", 0.0)
        if tool_name.endswith("card"):
            _stub(monkeypatch, module, "_fetch_html", _fixture("funpay", "card_steam_key_auto.html"))
        else:
            promo = json.loads(_fixture("funpay", "promo_filter_steam.json"))
            _stub(monkeypatch, module, "_fetch_promo_filter", module.parser.parse_promo_filter_games(promo["html"]))
            _stub(monkeypatch, module, "_fetch_html", _fixture("funpay", "lots_steam_keys.html"))
    elif prefix == "playerok":
        monkeypatch.setattr(module, "_min_gap", 0.0)
        fname = "card_minecraft_live.json" if tool_name.endswith("card") else "search_minecraft_live.json"
        _stub(monkeypatch, module, "_request_json", json.loads(_fixture("playerok", fname)))
    elif prefix == "marketplace":
        monkeypatch.setattr(
            chrome_cdp,
            "_probe_cdp_port",
            lambda **kw: chrome_cdp.CdpProbe(chrome_cdp.CdpPortState.READY, "Synthetic Chrome"),
        )
        monkeypatch.setattr(chrome_cdp, "_cdp_http_json", lambda *_args, **_kwargs: [])
    return module


# END_BLOCK_SYNTHETIC_UPSTREAM


# START_BLOCK_WIRE_FIELD_CONTRACT


def _schema(text, answer):
    match = re.search(r"## Serialized output fields.*?```json\n(.*?)\n```", text, re.S)
    if match is None:
        # On old guides report the real R09 mismatch before the missing generated
        # inventory: aliased/native top-level keys, not an import or API failure.
        section = text.partition("## Error Format")[0]
        inventory = re.search(r"\{([^{}]*)\}", section)
        if inventory:
            fields = {field.strip().removesuffix("[]") for field in inventory[1].split(",")}
            assert fields == set(answer), (
                f"guide/wire top-level mismatch: documented={sorted(fields)}, actual={sorted(answer)}"
            )
        assert match is not None, "guide omits the generated serialized field contract"
    return json.loads(match[1])


def _check_fields(value, schema, root=None, path="$"):
    root = schema if root is None else root
    if "$ref" in schema:
        schema = root["$defs"][schema["$ref"].rsplit("/", 1)[1]]
    if "anyOf" in schema:
        for candidate in schema["anyOf"]:
            try:
                _check_fields(value, candidate, root, path)
                return
            except AssertionError:
                pass
        pytest.fail(f"{path}: no documented response variant agrees with {value!r}")
    types = schema.get("type", [])
    types = [types] if isinstance(types, str) else types
    actual_type = (
        "null"
        if value is None
        else (
            "boolean"
            if isinstance(value, bool)
            else "integer"
            if isinstance(value, int)
            else "number"
            if isinstance(value, float)
            else "object"
            if isinstance(value, dict)
            else "array"
            if isinstance(value, list)
            else "string"
        )
    )
    assert not types or actual_type in types or (actual_type == "integer" and "number" in types), (
        path,
        types,
        actual_type,
    )
    if isinstance(value, dict) and "properties" in schema:
        properties = schema["properties"]
        assert set(value) <= set(properties), f"{path}: undocumented fields {set(value) - set(properties)}"
        required = set(schema.get("required", properties))
        # Pydantic serialization includes its default/null fields as well.
        if "additionalProperties" not in schema:
            required = set(properties)
        assert required <= set(value), f"{path}: documented fields absent {required - set(value)}"
        for key, child in value.items():
            _check_fields(child, properties[key], root, f"{path}.{key}")
    elif isinstance(value, list) and "items" in schema:
        for item in value:
            _check_fields(item, schema["items"], root, f"{path}[]")


async def _round_trip(module, tool_name, arguments):
    async with Client(module.mcp) as client:
        text = (await client.read_resource(guide_uri(tool_name)))[0].text
        result = await client.call_tool(tool_name, arguments)
    assert result.structured_content is not None, tool_name
    answer = result.structured_content
    _check_fields(answer, _schema(text, answer))
    return text, answer


@pytest.mark.req("R-GUIDE-CONTRACTS", "R-OZON-SEARCH-NUMERIC.wire")
@pytest.mark.parametrize("tool_name", sorted(CALLS))
async def test_each_guide_matches_public_tool_answer(monkeypatch, tool_name):
    """R-GUIDE-CONTRACTS: no undocumented or phantom serialized fields."""
    assert set(CALLS) == set(GUIDES), "every guide needs a public synthetic scenario"
    module = _prepare(monkeypatch, tool_name)
    text, answer = await _round_trip(module, tool_name, CALLS[tool_name])
    assert text.startswith(f"# {tool_name}\n"), tool_name
    if tool_name in ("compare_verify_offer", "decision_inspect"):
        assert "meta" in answer["card"] and "_meta" not in answer["card"]
        assert "card.meta" in text
        native = _module("ozon_card")
        _, standalone = await _round_trip(native, "ozon_card", CALLS["ozon_card"])
        assert "_meta" in standalone and "meta" not in standalone
        assert set(standalone) - {"_meta"} == set(answer["card"]) - {"meta"}
    if tool_name == "compare_prices":
        assert answer["cheapest"]["price_rub"] == 1234
        assert answer["cheapest_comparable"]["price_rub"] == 1234
    if tool_name == "compare_basket":
        assert answer["best_single_store"] == "wildberries"
        assert answer["best_single_store_total_rub"] == 2468
        assert answer["split_basket_total_rub"] == 2468
        assert answer["split_savings_rub"] == 0
    if tool_name == "compare_from_url":
        assert answer["resolved_source"] == "ozon"
        assert answer["source_price_rub"] == 1234
        assert answer["best_alternative"]["source"] == "wildberries"
    if tool_name == "compare_price_history":
        assert answer["source"] == "ozon"
        assert answer["product_id"] == "1234"
    if tool_name == "compare_review_signals":
        assert answer["sample_size"] == 1
        assert answer["defect_topic_counts"]["defect_brak"] == 0
    if tool_name == "compare_watchlist":
        assert answer["action"] == "evaluate"
        assert answer["alert"]["triggered"] is True
        assert "below_target" in answer["alert"]["reasons"]
    if tool_name == "ozon_search":
        # R-OZON-SEARCH-NUMERIC: JSON numbers/null, not localized display strings.
        assert answer["count"] == 3
        assert {key: answer["items"][0][key] for key in ("price", "price_original", "rating", "rating_count")} == {
            "price": 39534.0,
            "price_original": 66888.0,
            "rating": 5.0,
            "rating_count": 339,
        }
        assert answer["items"][1]["price_original"] is None
        assert "rubles" in text
    if tool_name == "wb_search":
        assert set(answer) == {"result"} and answer["result"]["count"] == 1
    if tool_name == "compare_browser_snapshot":
        assert "structured_content" not in answer and "is_error" not in answer and "meta" not in answer


# END_BLOCK_WIRE_FIELD_CONTRACT


# START_BLOCK_SEMANTIC_CONTRACT
@pytest.mark.req("R-GUIDE-CONTRACTS")
@pytest.mark.parametrize("tool_name", ["aliexpress_card", "aliexpress_search"])
async def test_aliexpress_challenge_guide_matches_wire_error(monkeypatch, tool_name):
    """R-GUIDE-CONTRACTS: x5sec is challenge_required, not transport_down."""
    module = _prepare(monkeypatch, tool_name, "challenge")
    async with Client(module.mcp) as client:
        guide = (await client.read_resource(guide_uri(tool_name)))[0].text
        result = await client.call_tool(tool_name, CALLS[tool_name], raise_on_error=False)
        assert result.is_error
        error = json.loads(result.content[0].text)
        assert error["error"] == "challenge_required"
        assert "ChallengeRequiredError" in guide and f"`{error['error']}`" in guide
        assert "TransportDownError on x5sec" not in guide
        assert error["requires_user_action"] is True and error["retryable_now"] is False
        _prepare(monkeypatch, tool_name)
        recovered = await client.call_tool(tool_name, CALLS[tool_name])
        assert not recovered.is_error
        assert (
            recovered.structured_content["price_rub"] == 1234
            if tool_name.endswith("card")
            else recovered.structured_content["count"] == 1
        )


@pytest.mark.req("R-GUIDE-CONTRACTS")
@pytest.mark.parametrize(
    "tool_name,mode",
    [
        ("wb_search", "wallet"),
        ("wb_card", "unknown"),
        ("ozon_reviews", "partial"),
        ("yandex_search", "empty"),
        ("yandex_card", "plus"),
        ("yandex_card", "regular"),
    ],
)
async def test_price_and_partial_notes_match_wire(monkeypatch, tool_name, mode):
    """R-GUIDE-CONTRACTS: conditional, absent, partial and empty are different."""
    module = _prepare(monkeypatch, tool_name, mode)
    guide, answer = await _round_trip(module, tool_name, CALLS[tool_name])
    if mode == "wallet":
        item = answer["result"]["items"][0]
        assert item["price_kind"] == "wallet" and item["price_rub"] == 1000
        assert item["transport"] == "dom" and "Wallet-only" in guide
        compare = _module("compare_prices")
        _, compared = await _round_trip(compare, "compare_prices", CALLS["compare_prices"])
        assert compared["offers"][0]["price_native"] == 1000
        assert compared["offers"][0]["price_rub"] is None and compared["cheapest"] is None
    elif mode == "unknown":
        item = answer["items"][0]
        assert item["price_rub"] is None and item["total_quantity"] is None and item["in_stock"] is False
        assert "unknown stock" in guide and "total_quantity=null" in guide
    elif mode == "partial":
        assert answer["partial"] is True and answer["returned"] == 1 and answer["last_error"] is not None
        assert answer["_meta"]["healthy"] is True and "PARTIAL SUCCESS" in guide
        assert "it can stay true" in guide and "not pagination completeness" in guide
        assert "pages_fetched" in guide and "requested_item_id" in guide
    elif mode in ("plus", "regular"):
        assert answer["price_with_plus"] == 900 and "conditional (Pay/Plus) price" in guide
        assert answer["price_rub"] == (1500 if mode == "regular" else None)
        _, verified = await _round_trip(
            _module("compare_verify_offer"),
            "compare_verify_offer",
            {
                "source": "yandex_market",
                "product_id_or_url": "123456",
                "expected_price_rub": 1500,
                "expected_variant_id": "sku1",
            },
        )
        verification = verified["price_verification"]
        if mode == "plus":
            assert verification["price_kind"] == "subscription"
            assert verification["observed_price_rub"] is None and verification["matches"] is None
        else:
            assert verification["observed_price_rub"] == 1500 and verification["delta_rub"] == 0
            assert verification["matches"] is True
    else:
        assert answer["returned"] == 0 and answer["meta"]["healthy"] is True
        assert any(w.startswith("info:no_results") for w in answer["meta"]["warnings"])
        assert "info:no_results" in guide and "stays healthy" in guide


# END_BLOCK_SEMANTIC_CONTRACT
