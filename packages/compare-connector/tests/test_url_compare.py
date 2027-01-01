"""Offline requirement tests for universal URL-to-compare engine (R-COMPARE-FROM-URL).

Fakes used (narrow boundary-only):
- Injected ``card_fetcher`` async stub: returns realistic source-native card dicts
  without hitting live marketplace HTTP/CDP endpoints.
- Injected ``price_comparer`` async stub: returns deterministic ``CompareResponse``
  objects built through the real ``compare_connector.models_output`` models.
"""

from __future__ import annotations

from typing import Any

import pytest
from compare_connector.models_output import CompareResponse, MarketOffer, SourceOutcome
from compare_connector.url_compare import (
    compare_from_url,
    extract_canonical_query,
    resolve_product_url,
)
from mcp_core.errors import BadRequestError


@pytest.mark.req("R-COMPARE-FROM-URL.host-guard")
class TestResolveProductUrl:
    @pytest.mark.parametrize(
        ("url", "expected_source", "expected_card_tool"),
        [
            ("https://www.wildberries.ru/catalog/12345678/detail.aspx", "wildberries", "wb_card"),
            ("https://wildberries.ru/catalog/998877/detail.aspx?size=1", "wildberries", "wb_card"),
            ("https://www.ozon.ru/product/smartfon-apple-iphone-15-123456/", "ozon", "ozon_card"),
            ("https://m.ozon.ru/product/123456/", "ozon", "ozon_card"),
            ("https://market.yandex.ru/card/ssd-samsung/10234567", "yandex_market", "yandex_card"),
            ("https://www.detmir.ru/product/index/id/3184091/", "detsky_mir", "detmir_card"),
            ("https://www.regard.ru/product/456789/processor-intel", "regard", "regard_card"),
            ("https://28bit.ru/amd-ryzen-7-7800x3d-oem/", "bit28", "bit28_card"),
            ("https://www.mvideo.ru/products/noutbuk-400839571", "mvideo", "mvideo_card"),
            ("https://www.eldorado.ru/products/71654321", "eldorado", "eldorado_card"),
            ("https://price.ru/katalog/item-123/", "priceru", "priceru_card"),
            ("https://youla.ru/moskva/elektronika/smartfon-12345", "youla", "youla_card"),
            ("https://www.kns.ru/product/intel-core-i5-14600k/", "kns", "kns_card"),
            ("https://www.nix.ru/autocatalog/intel/CPU-Intel_67890.html", "nix", "nix_card"),
            ("https://www.onlinetrade.ru/catalogue/item-12345.html", "onlinetrade", "onlinetrade_card"),
            ("https://www.dns-shop.ru/product/abc123/item/", "dns", "dns_card"),
            ("https://www.citilink.ru/product/item-12345/", "citilink", "citilink_card"),
            ("https://item.taobao.com/item.htm?id=123456789", "taobao", "taobao_card"),
        ],
    )
    def test_resolves_supported_marketplace_urls(self, url: str, expected_source: str, expected_card_tool: str) -> None:
        resolved = resolve_product_url(url)
        assert resolved.source == expected_source
        assert resolved.card_tool == expected_card_tool
        assert resolved.url == url

    @pytest.mark.parametrize(
        "bad_url",
        [
            "",
            "   ",
            "https://evil.example/product/123",
            "https://evil.example?https://www.regard.ru/product/123",
            "https://www.regard.ru@evil.example/product/123",
            "https://www.regard.ru.evil.example/product/123",
            "https://.regard.ru/product/123",
            "https://www.regard.ru../product/123",
            "https://www.regard.ru:8443/product/123",
            "http://www.ozon.ru:8080/product/123",
            "https://www.ozon.ru:22/product/123",
            "https://user:pass@www.regard.ru/product/123",
            "https://www.regard.ru\\@evil.example/product/123",
            "https://www.regard.ru/product/123\r\nX-Test: 1",
            "file:///etc/passwd",
            "javascript:alert(1)",
            "ftp://www.regard.ru/product/123",
            "www.regard.ru/product/123",
            "//www.regard.ru/product/123",
            "https://www.ozon.ru/",
            "https://www.wildberries.ru",
            # API-only hosts are NOT in page_hosts and must be refused.
            "https://card.wb.ru/cards/v4/detail?nm=123",
            "https://api.detmir.ru/v2/products/123",
            "https://api-gw.youla.ru/graphql",
            # Sources without card comparison (real estate / Tmall).
            "https://www.cian.ru/sale/flat/123456/",
            "https://detail.tmall.com/item.htm?id=123456",
        ],
    )
    def test_rejects_ssrf_off_host_api_only_and_unsupported_urls(self, bad_url: str) -> None:
        with pytest.raises(BadRequestError):
            resolve_product_url(bad_url)


@pytest.mark.req("R-COMPARE-FROM-URL.canonical-and-compare")
class TestExtractCanonicalQuery:
    def test_strips_seller_promo_spam_and_preserves_variants(self) -> None:
        card = {
            "title": "🔥 ХИТ ПРОДАЖ! 100% ОРИГИНАЛ Смартфон Apple iPhone 15 256 ГБ черный (официальная гарантия, скидка, быстрая доставка, подарок)!\u200b\u202e",
            "brand": "Apple",
            "price_rub": 79990.0,
            "old_price_rub": 89990.0,
            "in_stock": True,
        }
        res = extract_canonical_query(card, source="ozon")
        low = res.query.lower()
        assert "apple" in low
        assert "iphone 15" in low
        assert "256" in low
        for spam in ("хит", "оригинал", "гарантия", "скидка", "доставка", "подарок"):
            assert spam not in low
        assert res.stripped_spam_tokens
        assert "256GB" in res.extracted_variants["sizes"]
        assert "black" in res.extracted_variants["colors"]
        assert res.source_price_rub == 79990.0
        assert res.source_old_price_rub == 89990.0
        assert res.source_in_stock is True

    def test_never_invents_mpn_or_gtin_from_seller_sku_or_title(self) -> None:
        card = {
            "product_id": "99887766",
            "sku": "SELLER-SKU-12345",
            "article": "ART-777",
            "title": "Накопитель SSD Samsung 990 PRO 1TB MZ-V9P1T0BW EAN 8806094215021",
            "brand": "Samsung",
            "price_rub": 12490.0,
        }
        res = extract_canonical_query(card, source="wildberries")
        # Neither seller SKU nor free-form title tokens may populate typed mpn/gtin!
        assert res.identity.mpn == ""
        assert res.identity.gtin == ""
        assert res.identity.brand == "Samsung"
        assert "1TB" in res.extracted_variants["sizes"]

    def test_uses_typed_brand_model_mpn_gtin_and_dosage_variants(self) -> None:
        card = {
            "brand": "Solgar",
            "model": "Vitamin D3",
            "mpn": "SOL-03340",
            "gtin": "0033984033405",  # valid GTIN-13 check digit
            "title": "Solgar Vitamin D3 1000 МЕ 100 капсул Оригинал Акция",
            "dosage": "1000 МЕ",
            "price_rub": 1450.0,
        }
        res = extract_canonical_query(card, source="yandex_market")
        assert res.identity.brand == "Solgar"
        assert res.identity.model == "Vitamin D3"
        assert res.identity.mpn == "SOL03340"
        assert res.identity.gtin == "0033984033405"
        assert "Solgar" in res.query
        assert "Vitamin D3" in res.query
        assert "1000 МЕ" in res.query

    def test_preserves_title_dosage_with_brand_model_and_native_old_price_keys(self) -> None:
        # Dosage & pack count appear only in title (no explicit `dosage` field), alongside brand+model.
        card = {
            "brand": "Solgar",
            "model": "Vitamin D3",
            "title": "Solgar Vitamin D3 1000 МЕ 100 капсул Оригинал",
            "price_rub": 1450.0,
            "price_original_rub": 1890.0,
        }
        res = extract_canonical_query(card, source="yandex_market")
        assert "1000 МЕ" in res.query
        assert "100 капсул" in res.query
        assert res.source_old_price_rub == 1890.0

        # Also recognize connector-native old-price aliases (Ozon/WB/Bit28/Compday).
        for key in ("price_original", "price_before_discount_rub", "price_old_rub"):
            r_alias = extract_canonical_query(
                {"title": "AMD Ryzen 5 7500F", "price_rub": 14000.0, key: 16500.0},
                source="ozon",
            )
            assert r_alias.source_old_price_rub == 16500.0

    def test_unwraps_wb_and_detmir_envelopes_and_respects_conditional_prices(self) -> None:
        wb_payload = {
            "items": [
                {
                    "nm_id": 111222,
                    "brand": "AMD",
                    "name": "Процессор Ryzen 5 7500F OEM (ХИТ)",
                    "price_rub": 14200.0,
                    "price_kind": "wallet",
                    "in_stock": True,
                }
            ]
        }
        res_wb = extract_canonical_query(wb_payload, source="wildberries", product_id="111222")
        assert res_wb.query.startswith("AMD ")
        assert "OEM" in res_wb.extracted_variants["packaging"]
        # Conditional-only Wallet price must NEVER become everyday source_price_rub.
        assert res_wb.source_price_rub is None
        assert res_wb.source_price_native == 14200.0
        assert res_wb.source_price_kind == "wallet"

        detmir_payload = {
            "product": {
                "product_id": 3184091,
                "brand": "LEGO",
                "title": "Конструктор Technic 42151 Bugatti Bolide",
                "price_rub": 5499.0,
            }
        }
        res_dm = extract_canonical_query(detmir_payload, source="detsky_mir", product_id="3184091")
        assert "LEGO" in res_dm.query
        assert "42151" in res_dm.query
        assert res_dm.source_price_rub == 5499.0

    def test_raises_bad_request_when_card_has_no_identifying_fields(self) -> None:
        with pytest.raises(BadRequestError):
            extract_canonical_query({"price_rub": 1000.0}, source="ozon")


@pytest.mark.req("R-COMPARE-FROM-URL.canonical-and-compare")
class TestCompareFromUrl:
    @pytest.mark.parametrize(
        ("source", "status", "available"),
        [
            ("avito", "reserved", False),
            ("youla", "sold", False),
            ("youla", "inactive", False),
            ("avito", "active", None),
            ("youla", "unknown", None),
        ],
    )
    async def test_unavailable_ad_cannot_be_a_savings_baseline(self, source, status, available):
        url = (
            "https://www.avito.ru/moskva/telefony/iphone_16_8609346018"
            if source == "avito"
            else "https://youla.ru/moskva/telefony/iphone-16-6823a0d1b2c3d4e5f6071829"
        )

        async def card(shop, address):
            assert shop == source and address == url
            return {"title": "iPhone 16", "price_rub": 69000, "availability": status}, ""

        async def compare(**kwargs):
            alt = MarketOffer(source="citilink", product_id="2001", title="iPhone 16", price_rub=61000, in_stock=True)
            return CompareResponse(
                query=kwargs["query"],
                sources_queried=["citilink"],
                sources_ok=["citilink"],
                complete=True,
                total_offers=1,
                offers=[alt],
                server_version="2.12.0",
            )

        answer = await compare_from_url(url, sources=["citilink"], card_fetcher=card, price_comparer=compare)
        assert answer.best_alternative.product_id == "2001"
        assert answer.source_in_stock is available
        if available is False:
            assert answer.source_price_rub is None and not answer.cheaper_comparable_offers
            assert answer.savings_rub is answer.savings_pct is None
        else:
            assert answer.source_price_rub == 69000 and answer.savings_rub == 8000

    async def test_bad_url_fails_before_invoking_card_fetcher(self) -> None:
        fetched = 0

        async def stub_card(source: str, url: str) -> tuple[dict[str, Any], str]:
            nonlocal fetched
            fetched += 1
            return {}, ""

        with pytest.raises(BadRequestError):
            await compare_from_url("https://evil.example/product/1", card_fetcher=stub_card)
        with pytest.raises(BadRequestError):
            await compare_from_url("https://www.regard.ru/product/1", eur_rub_rate=10**400, card_fetcher=stub_card)  # type: ignore[arg-type]
        assert fetched == 0

    async def test_finds_cheaper_comparable_alternatives_and_filters_traps(self) -> None:
        seen_calls: list[dict[str, Any]] = []

        async def stub_card(source: str, url: str) -> tuple[dict[str, Any], str]:
            assert source == "ozon"
            return (
                {
                    "title": "Смартфон Apple iPhone 15 256 ГБ черный ОРИГИНАЛ ХИТ ПРОДАЖ",
                    "brand": "Apple",
                    "price": 82000.0,
                    "is_available": True,
                },
                "123456",
            )

        async def stub_compare(**kwargs: Any) -> CompareResponse:
            seen_calls.append(kwargs)
            offers = [
                # Trap 1: accessory (must be excluded from comparable alternatives)
                MarketOffer(
                    source="wildberries",
                    product_id="acc-1",
                    title="Чехол силиконовый для Apple iPhone 15 256GB черный",
                    brand="NoName",
                    price_rub=490.0,
                    in_stock=True,
                ),
                # Trap 2: wrong storage capacity 128GB (must be excluded)
                MarketOffer(
                    source="yandex_market",
                    product_id="ym-128",
                    title="Смартфон Apple iPhone 15 128 ГБ черный",
                    brand="Apple",
                    price_rub=68000.0,
                    in_stock=True,
                ),
                # Real cheaper comparable offer from another store!
                MarketOffer(
                    source="yandex_market",
                    product_id="ym-256",
                    title="Смартфон Apple iPhone 15 256 ГБ черный",
                    brand="Apple",
                    price_rub=74500.0,
                    in_stock=True,
                    url="https://market.yandex.ru/card/iphone-15-256/999",
                ),
                # Same store (Ozon) cheaper listing — should NOT be best_alternative from another store
                MarketOffer(
                    source="ozon",
                    product_id="oz-other",
                    title="Смартфон Apple iPhone 15 256 ГБ черный",
                    brand="Apple",
                    price_rub=73000.0,
                    in_stock=True,
                ),
                # More expensive alternative
                MarketOffer(
                    source="mvideo",
                    product_id="mv-256",
                    title="Смартфон Apple iPhone 15 256 ГБ черный",
                    brand="Apple",
                    price_rub=85990.0,
                    in_stock=True,
                ),
            ]
            return CompareResponse(
                query=kwargs["query"],
                sources_queried=["wildberries", "yandex_market", "ozon", "mvideo"],
                sources_ok=["wildberries", "yandex_market", "ozon", "mvideo"],
                complete=True,
                total_offers=len(offers),
                cheapest=offers[0],
                cheapest_comparable=offers[3],
                offers=offers,
                source_outcomes=[
                    SourceOutcome(source=s, status="ok", offers_returned=1)
                    for s in ("wildberries", "yandex_market", "ozon", "mvideo")
                ],
                server_version="2.12.0",
            )

        res = await compare_from_url(
            "https://www.ozon.ru/product/iphone-15-256gb-123456/",
            per_source_limit=10,
            in_stock_only=True,
            eur_rub_rate=95.0,
            card_fetcher=stub_card,
            price_comparer=stub_compare,
        )

        assert res.resolved_source == "ozon"
        assert res.card_tool == "ozon_card"
        assert res.source_price_rub == 82000.0
        assert seen_calls[0]["per_source_limit"] == 10
        assert seen_calls[0]["in_stock_only"] is True
        assert seen_calls[0]["eur_rub_rate"] == 95.0
        assert res.best_alternative is not None
        assert res.best_alternative.source == "yandex_market"
        assert res.best_alternative.product_id == "ym-256"
        assert res.best_alternative.price_rub == 74500.0
        assert res.savings_rub == 7500.0
        assert res.savings_pct == pytest.approx(9.15, abs=0.05)
        assert [o.product_id for o in res.cheaper_comparable_offers] == ["ym-256"]

    async def test_foreign_currency_source_card_does_not_fabricate_rub_savings(self) -> None:
        async def stub_card(source: str, url: str) -> tuple[dict[str, Any], str]:
            return ({"title": "Sony WH-1000XM5 Wireless Headphones", "price_cny": 1899.0}, "123")

        async def stub_compare(**kwargs: Any) -> CompareResponse:
            offer = MarketOffer(
                source="wildberries",
                product_id="wb-1",
                title="Наушники Sony WH-1000XM5",
                brand="Sony",
                price_rub=29990.0,
            )
            return CompareResponse(
                query=kwargs["query"],
                sources_queried=["wildberries"],
                sources_ok=["wildberries"],
                complete=True,
                total_offers=1,
                cheapest=offer,
                cheapest_comparable=offer,
                offers=[offer],
                server_version="2.12.0",
            )

        res = await compare_from_url(
            "https://item.taobao.com/item.htm?id=123456",
            card_fetcher=stub_card,
            price_comparer=stub_compare,
        )
        assert res.resolved_source == "taobao"
        assert res.source_currency == "cny"
        assert res.source_price_rub is None
        assert res.source_price_native == 1899.0
        assert res.best_alternative is not None
        assert res.best_alternative.source == "wildberries"
        # Cannot fabricate RUB savings when source quotes CNY.
        assert res.savings_rub is None
        assert res.savings_pct is None
        assert res.cheaper_comparable_offers == []

    async def test_exclude_source_store_and_more_expensive_alternative_report_no_negative_savings(self) -> None:
        seen_sources: list[list[str] | None] = []

        async def stub_card(source: str, url: str) -> tuple[dict[str, Any], str]:
            return ({"brand": "AMD", "model": "Ryzen 7 7800X3D", "color": "black", "price_rub": 32000.0}, "42")

        async def stub_compare(**kwargs: Any) -> CompareResponse:
            seen_sources.append(kwargs["sources"])
            pricier = MarketOffer(
                source="kns",
                product_id="k1",
                title="Процессор AMD Ryzen 7 7800X3D",
                brand="AMD",
                price_rub=35500.0,
            )
            return CompareResponse(
                query=kwargs["query"],
                sources_queried=kwargs["sources"] or [],
                sources_ok=["kns"],
                complete=True,
                total_offers=1,
                cheapest=pricier,
                cheapest_comparable=pricier,
                offers=[pricier],
                server_version="2.12.0",
            )

        res = await compare_from_url(
            "https://www.regard.ru/product/42/ryzen-7-7800x3d",
            sources=["regard", "kns", "nix"],
            exclude_source_store=True,
            card_fetcher=stub_card,
            price_comparer=stub_compare,
        )
        assert seen_sources == [["kns", "nix"]]
        assert res.best_alternative is not None
        assert res.best_alternative.source == "kns"
        assert res.savings_rub is None
        assert res.savings_pct is None
        assert res.cheaper_comparable_offers == []

    async def test_exclude_source_store_respects_marketplace_sources_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("MARKETPLACE_SOURCES", "ozon,wildberries,yandex_market")
        seen_sources: list[list[str] | None] = []

        async def stub_card(source: str, url: str) -> tuple[dict[str, Any], str]:
            return ({"brand": "Apple", "model": "iPhone 15 256GB", "price_rub": 80000.0}, "101")

        async def stub_compare(**kwargs: Any) -> CompareResponse:
            seen_sources.append(kwargs["sources"])
            return CompareResponse(
                query=kwargs["query"],
                sources_queried=kwargs["sources"] or [],
                sources_ok=[],
                complete=True,
                total_offers=0,
                offers=[],
                server_version="2.12.0",
            )

        await compare_from_url(
            "https://www.ozon.ru/product/iphone-15-101/",
            exclude_source_store=True,
            card_fetcher=stub_card,
            price_comparer=stub_compare,
        )
        assert seen_sources == [["wildberries", "yandex_market"]]
