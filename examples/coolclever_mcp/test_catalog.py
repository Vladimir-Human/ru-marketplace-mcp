"""Offline unit checks for the example. Generated data, no captured shop or account pages."""

import json
import unittest
from unittest.mock import patch

import catalog
import httpx
from fastmcp.exceptions import ToolError

CITY = "Примерск"
HEADING = f'<span class="test_locationText">{CITY}</span>'
SKU = "00000001"
SLUG = "moloko-" + SKU
PRODUCT = "https://www.coolclever.ru/catalog/product/" + SLUG
CATEGORY = "https://www.coolclever.ru/catalog/myasnov/moloko"
PERIOD = {"startDate": "2000-01-01T00:00:00Z", "endDate": "2099-01-01T00:00:00Z"}


def product(region=0):
    return {
        "name": "Молоко",
        "translit": SLUG,
        "nsiCode": SKU,
        "dataPrice": {"unit": 1, "measure": "шт", "price": 120, "actionPrice": 80, "lu4Add": 10},
        "actions": [{"action": "2+1", "description": "Третий в подарок", "region": region, "price": 80, **PERIOD}],
    }


def chunks(**fields):
    text = json.dumps(fields, separators=(",", ":"))
    return "".join(f"<script>self.__next_f.push({json.dumps([1, part])})</script>" for part in (text[:5], text[5:]))


def listing(price=120, url=PRODUCT):
    offer = {"priceCurrency": "RUB", "price": price, "availability": "https://schema.org/InStock"}
    item = {"name": "Молоко", "url": url, "offers": offer}
    data = {"@type": "ItemList", "itemListElement": [{"item": item}]}
    return '<script type="application/ld+json">' + json.dumps(data) + "</script>"


def offers():
    rows = [{"id": i, "isPersonal": i == 2, "template": {"header": "Скидки"}, **PERIOD} for i in (1, 2, 3)]
    return HEADING + '<a href="/actions/1"></a><a href="/actions/2"></a>' + chunks(offersProps=rows)


class CatalogTests(unittest.TestCase):
    def setUp(self):
        catalog._sitemap.cache_clear()
        self.addCleanup(catalog._sitemap.cache_clear)
        self.enterContext(patch.object(catalog, "_retry_until", 0.0))
        self.requests = []
        self.responses = []

        def respond(request):
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.url.scheme, "https")
            self.assertEqual(request.url.host, "www.coolclever.ru")
            self.requests.append(request)
            response = self.responses.pop(0)
            if isinstance(response, Exception):
                raise response
            return response if isinstance(response, httpx.Response) else httpx.Response(200, text=response)

        self.enterContext(patch.object(httpx.HTTPTransport, "handle_request", side_effect=respond))
        self.enterContext(patch.object(catalog, "_pace"))

    def test_category_with_verified_city_and_separate_bundle_price(self):
        self.responses = [f"<loc>{CATEGORY}</loc>", HEADING + listing(80) + chunks(catalogItems={"items": [product()]})]
        result = catalog.coolclever_search("молоко", CITY.lower())
        (row,) = result["items"]
        self.assertEqual(str(self.requests[-1].url), CATEGORY)
        self.assertEqual(row["price_rub"], 120)
        self.assertEqual(row["promo_price_rub"], 80)
        self.assertFalse(row["promo_confirmed"])
        self.assertTrue(row["region_matches"])
        self.assertTrue(row["in_stock"])
        self.assertEqual(row["kgl_luch"], 10)
        self.assertEqual(
            row["promotions"][0]["same_sku_bundle"],
            {"quantity": 3, "total_kopecks": 24000, "confirmed": False},
        )

    def test_wrong_city_does_not_publish_price_or_stock(self):
        self.responses = [f"<loc>{CATEGORY}</loc>", listing(80) + chunks(catalogItems={"items": [product()]})]
        (row,) = catalog.coolclever_search("молоко", CITY)["items"]
        self.assertFalse(row["region_matches"])
        self.assertIsNone(row["price_rub"])
        self.assertIsNone(row["in_stock"])
        self.assertNotIn("kgl_luch", row)

    def test_region_switch_in_anonymous_session_before_sku_match(self):
        self.responses = [
            f"<loc>{PRODUCT}</loc>",
            '<span class="test_locationText">Другой</span>',
            httpx.Response(200, json={"success": True}),
            HEADING + chunks(product=product(999)),
        ]
        (row,) = catalog.coolclever_search(SKU, CITY, region_id=999)["items"]
        self.assertEqual(self.requests[2].url.path, "/apiCC/user/set_region")
        self.assertEqual(self.requests[2].url.params["regionId"], "999")
        self.assertEqual(row["sku"], SKU)
        self.assertEqual(row["promo_price_rub"], 80)
        self.assertIsNone(row["in_stock"])

    def test_sku_must_match_and_region_discounts_must_be_known(self):
        self.responses = [f"<loc>{PRODUCT}</loc>", HEADING + chunks(product={**product(), "nsiCode": "2"})]
        with self.assertRaises(ToolError):
            catalog.coolclever_search(SKU, CITY)
        self.assertNotIn("promo_price_rub", catalog._cards([product(999)])[PRODUCT])

    def test_unknown_or_conflicting_prices_not_zero(self):
        self.responses = [f"<loc>{CATEGORY}</loc>", HEADING + listing(1) + chunks(catalogItems={"items": [product()]})]
        (row,) = catalog.coolclever_search("молоко", CITY)["items"]
        self.assertIsNone(row["price_rub"])
        for amount in (0, None, -1, True):
            self.assertIsNone(catalog._listed_price({"priceCurrency": "RUB", "price": amount})[0])
        self.assertIsNone(catalog._listed_price({"priceCurrency": "USD", "price": 12})[0])

    def test_no_cross_sku_or_unrelated_product_enrichment(self):
        for row in (dict(product(), nsiCode="00000002"), dict(product(), name="Хлеб")):
            html = HEADING + listing(120) + chunks(catalogItems={"items": [row]})
            self.assertEqual(catalog._parse(html, ["молоко"], "moloko", CITY, None), [])

    def test_expiry_in_long_description(self):
        row = product()
        row["actions"][0]["description"] = "Детали. " * 100 + "Действует по 01.01.2001"
        data = catalog._cards([row])[PRODUCT]
        self.assertNotIn("promo_price_rub", data)
        self.assertTrue(data["promotions"][0]["description_truncated"])
        self.assertTrue(data["promotions"][0]["dates_differ"])

    def test_expired_terms_override_ongoing_campaign(self):
        row = product()
        row["actions"][0]["description"] = "Действует по 01.01.2001"
        data = catalog._cards([row])[PRODUCT]
        self.assertNotIn("promo_price_rub", data)
        self.assertTrue(data["promotions"][0]["dates_differ"])

    def test_url_injection_and_invalid_input(self):
        bad = "https://example.invalid/catalog/product/" + SLUG
        self.responses = [f"<loc>{CATEGORY}</loc>", HEADING + listing(url=bad)]
        self.assertEqual(catalog.coolclever_search("молоко", CITY)["items"], [])
        for kwargs in ({"limit": True}, {"limit": 0}, {"region_id": -1}, {"region_id": "1/path"}):
            with self.assertRaises(ToolError):
                catalog.coolclever_search("молоко", CITY, **kwargs)
        for kwargs in ({"promotion_id": "../"}, {"promotion_id": True}, {"query": "!"}, {"limit": 51}):
            with self.assertRaises(ToolError):
                catalog.coolclever_promotions(CITY, **kwargs)
        with self.assertRaises(ToolError):
            catalog.coolclever_promotions("  ")
        self.assertEqual(len(self.requests), 2)

    def test_only_explicitly_public_linked_promotions(self):
        self.responses = [offers(), offers(), offers()]
        result = catalog.coolclever_promotions(CITY, query="скид")
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["items"][0]["promotion_id"], 1)
        for number in (2, 3):
            with self.assertRaises(ToolError):
                catalog.coolclever_promotions(CITY, promotion_id=number)
        self.assertEqual([str(req.url) for req in self.requests], ["https://www.coolclever.ru/actions/all"] * 3)

    def test_promotion_details_and_login_redirect(self):
        info = {"id": 1, "isPersonal": False, "template": {"description": [{"type": "PRODUCTS", "value": [product()]}]}}
        self.responses = [
            offers(),
            HEADING + chunks(offerProps=info) + '<div class="test_offerText">По карте</div>',
            offers(),
            httpx.Response(307, headers={"Location": "/login?example"}),
        ]
        (item,) = catalog.coolclever_promotions(CITY, promotion_id=1)["items"]
        self.assertEqual(item["terms"], "По карте")
        self.assertEqual(item["products"][0]["price_rub"], 120)
        (item,) = catalog.coolclever_promotions(CITY, promotion_id=1)["items"]
        self.assertTrue(item["requires_login"])
        self.assertEqual(len(self.requests), 4)

    def test_cooldown_precedes_next_public_request(self):
        self.responses = [httpx.Response(429, headers={"Retry-After": "180"}), offers()]
        with patch.object(catalog, "monotonic", return_value=50):
            for _ in range(2):
                with self.assertRaisesRegex(ToolError, "rate_limited"):
                    catalog.coolclever_promotions(CITY)
        self.assertEqual(len(self.requests), 1)
        with patch.object(catalog, "monotonic", return_value=231):
            self.assertEqual(catalog.coolclever_promotions(CITY)["matched"], 1)

    def test_no_redirect_following_or_raw_errors(self):
        self.responses = [
            httpx.Response(302, headers={"Location": "https://example.invalid/private"}),
            httpx.ConnectError("private"),
            "private" * 600000,
            httpx.Response(429, text="private"),
        ]
        for kind in ("transport_down", "transport_down", "parser_drift", "rate_limited"):
            with self.assertRaisesRegex(ToolError, kind) as error:
                catalog.coolclever_promotions(CITY)
            self.assertNotIn("private", str(error.exception))
        self.assertEqual(len(self.requests), 4)


if __name__ == "__main__":
    unittest.main()
