"""Offline contracts with synthetic Smart catalog rows and no browser or network."""

import asyncio
import json
import unittest
from unittest.mock import patch

import httpx
from fastmcp import Client
from fastmcp.exceptions import ToolError
from mcp_core.pacing import host_cooldowns

from examples.smart_mcp import smart_server as smart


def table(name, *rows):
    return {"TableName": name, "Data": list(rows)}


def response(*tables, **metadata):
    return httpx.Response(200, json={"Success": True, "Data": list(tables), **metadata})


CITY = "Тестоград"
TOWN = {"Наименование": CITY, "Код": 7, "ЕстьТорговыйОбъект": True}
PRODUCT = {
    "Артикул": "001",
    "Наименование": "Крупа 800 г",
    "ЕдИзм": "шт",
    "Цена": 60,
    "ЦенаСоСкидкой": 48,
    "Тег": "По карте 5шт",
}


class SmartParserTests(unittest.TestCase):
    def test_volume_and_half_up_rounding_keep_their_units(self):
        milk = dict(PRODUCT, Наименование="Молоко 2,5% 900мл", Цена=78.9, Вес=0.925)
        (item,) = smart._offers([milk], CITY, 1)
        self.assertEqual(item["pack"], 900)
        self.assertEqual(item["pack_unit"], "мл")
        self.assertEqual(item["comparison_unit"], "л")
        self.assertEqual(item["price_per_unit_rub"], 87.67)

    def test_unknown_or_sub_kopeck_prices_never_become_zero(self):
        for value in (0, None, -1, float("nan"), "10–20", True):
            self.assertIsNone(smart._price(value))
        large = dict(PRODUCT, Наименование="Крупа 25 кг", Цена=0.01)
        (item,) = smart._offers([large], CITY, 1)
        self.assertIsNone(item.get("price_per_unit_rub"))


class SmartTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.requests = []
        self.towns = [dict(TOWN, Наименование="Другой", Код=3), TOWN]
        self.sale = response(table("Товары", PRODUCT), PageCount=3)

        def handle(request):
            self.requests.append(request)
            self.assertEqual(request.url.host, "smart.swnn.ru")
            self.assertEqual(request.url.scheme, "https")
            if request.method == "GET":
                self.assertEqual(request.url.path, "/WS/hs/exchange/getTerritoriesIndividuals/")
                return response(table("ТерриторииФизическихЛиц", *self.towns))
            self.assertEqual(request.method, "POST")
            return self.sale

        # Keep the real mcp_core HTTP tier, validation, error mapping and request encoding.
        self.enterContext(
            patch.object(smart, "_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handle)))
        )
        self.enterContext(patch.object(smart.PACING, "min_gap_s", 0))
        self.addCleanup(host_cooldowns().clear, "smart.swnn.ru")

    async def test_mcp_contract_and_anonymous_search(self):
        async with Client(smart.mcp) as client:
            tools = await client.list_tools()
            self.assertEqual({tool.name for tool in tools}, {"smart_search", "smart_product", "smart_promotions"})
            for tool in tools:
                self.assertTrue(tool.annotations.read_only_hint)
                self.assertFalse(tool.annotations.destructive_hint)
                self.assertIn("city", tool.input_schema["required"])
            result = await client.call_tool("smart_search", {"city": CITY.lower(), "query": " крупа ", "limit": 1})
            (row,) = result.data["items"]
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(self.requests[-1].url.path, "/WS/hs/exchange/searchByLine/1/1/1")
        args = json.loads(self.requests[-1].content)
        self.assertEqual(args["КодТерритории"], 7)
        self.assertEqual(args["СтрокаПоиска"], "крупа")
        self.assertEqual(args["РазмерСтраницы"], 1)
        self.assertEqual(row["url"], "https://smart.swnn.ru/product/001")
        self.assertEqual(row["region"], CITY)
        self.assertIsNone(row["in_stock"])

    async def test_city_must_be_unambiguous_and_have_a_shop(self):
        for towns in ([], [dict(TOWN, ЕстьТорговыйОбъект=False)], [TOWN, dict(TOWN, Код=2)]):
            self.towns = towns
            with self.assertRaisesRegex(ToolError, "bad_request"):
                await smart.smart_search(CITY, "крупа")
        self.assertEqual([req.method for req in self.requests], ["GET"] * 3)

    async def test_card_prices_stay_conditional_across_tools(self):
        (row,) = (await smart.smart_search(CITY, "крупа"))["items"]
        page = await smart.smart_promotions(CITY, page=2, limit=10)
        self.assertEqual(page["page_count"], 3)
        self.assertEqual(page["items"], [row])
        self.assertEqual(self.requests[-1].url.path, "/WS/hs/exchange/getItems/1/1/1")
        body = json.loads(self.requests[-1].content)
        self.assertEqual(body["ТипГруппы"], "catalog_sale")
        self.assertEqual(body["НомерСтраницы"], 2)
        product = dict(PRODUCT)
        product["ценаСоСкидкой"] = product.pop("ЦенаСоСкидкой")
        self.sale = response(
            table("Товары", product),
            table("МногострочныеСвойства", {"name": "Состав", "value": "Овёс"}),
            table("ПитательныеВещества", {"name": "Калории", "count": "500 кДж / 120 ккал", "unit": "ккал"}),
        )
        item = (await smart.smart_product(CITY, "001"))["item"]
        self.assertEqual(self.requests[-1].url.path, "/WS/hs/exchange/getItem/1/1/1")
        self.assertEqual(json.loads(self.requests[-1].content)["Артикул"], "001")
        self.assertEqual({key: item[key] for key in row}, row)
        self.assertEqual(item["ingredients"], "Овёс")
        self.assertFalse(item["ingredients_truncated"])
        self.assertEqual(item["nutrition_per_100g"][0]["amount"], "500 кДж / 120 ккал")
        self.assertEqual(item["price_rub"], 60)
        self.assertEqual(item["card_price_rub"], 48)
        self.assertEqual(item["price_per_unit_rub"], 75)
        self.assertEqual(item["card_price_per_unit_rub"], 60)
        self.assertNotIn("promo_quantity", item)
        self.assertNotIn("promo_price_rub", item)
        self.assertFalse(item["promo_confirmed"])

    async def test_long_ingredient_list_is_marked_incomplete(self):
        self.sale = response(
            table("Товары", PRODUCT),
            table("МногострочныеСвойства", {"name": "Состав", "value": "а" * 3000 + " орехи"}),
        )
        item = (await smart.smart_product(CITY, "001"))["item"]
        self.assertEqual(len(item["ingredients"]), 3000)
        self.assertTrue(item["ingredients_truncated"])

    async def test_multi_buy_does_not_imply_pack_size(self):
        sale = dict(PRODUCT, Тег="При покупке 2-х", Наименование="Набор 3 х 200г", ДатаОкончания="2030-02-01T12:00:00")
        self.sale = response(table("Товары", sale), PageCount=1)
        (item,) = (await smart.smart_promotions(CITY))["items"]
        self.assertEqual(item["promo_price_rub"], 48)
        self.assertEqual(item["promo_quantity"], 2)
        self.assertEqual(item["promo_end_date"], "2030-02-01")
        self.assertNotIn("pack", item)
        with self.assertRaisesRegex(ToolError, "bad_request"):
            await smart.smart_promotions(CITY, page=2)

    async def test_invalid_arguments_do_not_make_requests(self):
        async with Client(smart.mcp) as client:
            for tool, args in [
                ("smart_product", {"sku": "../001"}),
                ("smart_promotions", {"page": 0}),
                ("smart_promotions", {"limit": 21}),
                ("smart_search", {"query": "  "}),
                ("smart_search", {"query": "чай", "city": " "}),
            ]:
                result = await client.call_tool(tool, {"city": CITY, **args}, raise_on_error=False)
                self.assertTrue(result.is_error)
        self.assertEqual(self.requests, [])

    async def test_ambiguous_quantity_and_missing_price_are_not_guessed(self):
        for title in (
            "Сыр 200–300 г",
            "Сыр 2 уп. 500 г",
            "Сыр 3 шт по 50 г",
            "Чай 50 г + 10 г",
            "Сок 200 мл х 4",
            "Молоко",
        ):
            row = dict(PRODUCT, Наименование=title, Вес=0.925, Цена=0, ЦенаСоСкидкой=True)
            self.sale = response(table("Товары", row, dict(PRODUCT, Артикул="../bad")))
            (item,) = (await smart.smart_search(CITY, "набор"))["items"]
            self.assertIsNone(item["price_rub"])
            self.assertNotIn("card_price_rub", item)
            self.assertNotIn("pack", item)

    async def test_empty_and_invalid_outputs_are_distinct(self):
        self.sale = response(table("Товары"))
        self.assertEqual((await smart.smart_search(CITY, "чай"))["items"], [])
        for self.sale in (
            response(table("Разделы")),
            response(table("Товары", {})),
            httpx.Response(200, json={"Success": False}),
        ):
            with self.assertRaisesRegex(ToolError, "parser_drift"):
                await smart.smart_search(CITY, "чай")
        self.sale = response(table("Товары", PRODUCT))
        with self.assertRaisesRegex(ToolError, "parser_drift"):
            await smart.smart_product(CITY, "004")
        with self.assertRaisesRegex(ToolError, "parser_drift"):
            await smart.smart_promotions(CITY)

    async def test_no_redirect_no_raw_error_body_and_no_retry_on_throttle(self):
        self.sale = httpx.Response(302, headers={"Location": "https://invalid.example/"}, text="untrusted-marker")
        with self.assertRaisesRegex(ToolError, "transport_down") as error:
            await smart.smart_search(CITY, "чай")
        self.assertNotIn("untrusted-marker", str(error.exception))
        self.sale = httpx.Response(429, headers={"Retry-After": "30"})
        for _ in range(2):
            with self.assertRaisesRegex(ToolError, "rate_limited"):
                await smart.smart_search(CITY, "чай")
        self.assertEqual(len(self.requests), 4)

    async def test_concurrent_call_respects_first_calls_cooldown(self):
        async def throttled(request):
            self.requests.append(request)
            # Let the other task start before the response installs the host cooldown.
            await asyncio.sleep(0)
            return httpx.Response(429, headers={"Retry-After": "30"})

        with patch.object(smart, "_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(throttled))):
            results = await asyncio.gather(
                smart.smart_search(CITY, "чай"), smart.smart_promotions(CITY), return_exceptions=True
            )
        self.assertEqual(len(self.requests), 1)
        for result in results:
            self.assertIsInstance(result, ToolError)
            self.assertIn("rate_limited", str(result))

    async def test_html_and_oversized_results_do_not_become_empty_lists(self):
        for self.sale in (
            httpx.Response(200, text="<html>blocked</html>"),
            httpx.Response(200, content=b"x" * 4_194_305),
        ):
            with self.assertRaisesRegex(ToolError, "transport_down"):
                await smart.smart_search(CITY, "чай")
