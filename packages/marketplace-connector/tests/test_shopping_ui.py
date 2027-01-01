"""Offline native shopping client acceptance at the existing MCP wire.

START_MODULE_CONTRACT
PURPOSE: A user edit requests another scoped compare_basket, never a locally computed quote.
SCOPE: Captured METRO searches through the real parser, compare tools, Markdown export and JS adapter.
       Synthetic offers through the Host and compare_verify_offer; replay legacy receipts without a browser.
DEPENDS: fastmcp.Client; compare_connector.server/export; metro_connector; Node; scripts/test_shopping_ui.mjs.
LINKS: M-DSH-SHOPPING; R-DSH-SHOPPING; R-COMPARE-BASKET.request; R-NO-FABRICATION; R-OFFLINE.
       R-COMPARE-CHECKOUT.basket; R-YANDEX-PAY-WORDING.text; R-COMPARE-LANDED-DUTY.aliexpress; R-COMPARE-LANDED-DUTY.ozon.
KEYWORDS: Wildberries, missing stock, Yandex Pay, selected SKU, replay, import duty.
END_MODULE_CONTRACT
START_MODULE_MAP
  test_result_views_and_action_boundaries: Execute portable Host and Client contract cases.
  test_landed_*: Check card prices against the quoted item, never the total with estimated customs.
  test_*_receipt*: Read product text before and after storage; distinguish missing evidence from explicit facts.
  test_quantity_edit_round_trips_through_mcp: Reprice a real captured offer and keep old clients working.
END_MODULE_MAP
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from compare_connector import server
from compare_connector.export import format_basket_markdown, format_compare_markdown
from fastmcp import Client
from metro_connector.models_output import MetroSearchResponse
from metro_connector.parser import parse_search_payload

ROOT = Path(__file__).resolve().parents[3]
METRO = ROOT / "packages" / "metro-connector" / "tests" / "fixtures"


def _node(*args, value=None):
    result = subprocess.run(
        ["node", "scripts/test_shopping_ui.mjs", *args],
        cwd=ROOT,
        input=json.dumps(value),
        capture_output=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@pytest.mark.req("R-DSH-SHOPPING", "R-READ-ONLY", "R-INPUT-TRUST", "R-NO-FABRICATION")
def test_result_views_and_action_boundaries():
    assert _node() == {"registered": ["compare_prices", "compare_basket", "compare_verify_offer"], "schema": 1}


# START_BLOCK_CARD_PRICE_BASIS
@pytest.mark.req("R-DSH-SHOPPING", "R-COMPARE-LANDED-DUTY.aliexpress", "R-COMPARE-LANDED-DUTY.ozon")
@pytest.mark.parametrize(
    "source,base,duty,observed,verified",
    [
        ("aliexpress", 10_000, 2_200, 10_000, True),
        ("aliexpress", 10_000, 2_200, 12_200, False),
        ("ozon", 68_070, 8_167, 68_070, True),
        ("ozon", 68_070, 8_167, 76_237, False),
    ],
)
async def test_landed_offer_checks_item_price(monkeypatch, source, base, duty, observed, verified):
    offer = {
        "source": source,
        "product_id": "12345",
        "currency": "rub",
        "price_native": base,
        "customs_duty_rub": duty,
        "landed_price_rub": base + duty,
        "price_rub": base + duty,
    }
    [request] = _node("--verify", value={"query": "Example X", "complete": True, "offers": [offer]})

    async def card(**kwargs):
        return {"price": observed, "customs_duty_rub": duty} if source == "ozon" else {"price_rub": observed}

    monkeypatch.setenv("MARKETPLACE_SOURCES", f"{source},compare")
    monkeypatch.setattr(server, "SOURCES", {source: SimpleNamespace(**{f"{source}_card": card})})
    async with Client(server.mcp) as mcp:
        reply = await mcp.call_tool("compare_verify_offer", request)
    check = _node("--selection", value={"verification": reply.content[0].text})
    assert (request.get("expected_price_rub"), check["matches"]) == (base, verified)
    assert (check["observed_price_rub"], check["delta_rub"]) == (observed, observed - base)


@pytest.mark.req("R-DSH-SHOPPING", "R-COMPARE-LANDED-DUTY.ozon", "R-NO-FABRICATION")
def test_landed_card_check_needs_a_known_ruble_item_price():
    row = {"source": "ozon", "product_id": "12345", "price_rub": 76_237}
    landed = {**row, "landed_price_rub": 76_237}
    offers = [
        {**landed, "currency": "rub"},  # No item amount: never substitute the total.
        {**landed, "price_native": 68_070},  # No currency for the native amount.
        {**landed, "price_native": 68_070, "currency": "cny"},
        {**landed, "price_native": 64_503, "currency": "rub", "price_kind": "card"},
        row,  # Ordinary legacy RUB price, no landed estimate or currency field.
    ]
    requests = _node("--verify", value={"query": "Example X", "complete": True, "offers": offers})
    target = {"source": "ozon", "product_id_or_url": "12345"}
    assert requests == [target, target, target, target, {**target, "expected_price_rub": 76_237}]


# END_BLOCK_CARD_PRICE_BASIS


# START_BLOCK_RECEIPT_EVIDENCE
@pytest.mark.req("R-DSH-SHOPPING", "R-NO-FABRICATION")
@pytest.mark.parametrize(("quantity", "label"), [(None, "Наличие неизвестно"), (0, "Нет в наличии"), (3, "В наличии")])
def test_wildberries_receipt_needs_article_and_quantity(quantity, label):
    stock = quantity == 3
    article = {"nm_id": 123, "title": "Термос", "price_rub": 90, "total_quantity": quantity, "in_stock": stock}
    raw = {"source": "wildberries", "product_id_or_url": "123", "card": {"items": [article]}}
    current = _node("--receipt", value={"tool": "verify", "raw": raw})
    for row in (current["initial"][0], current["replay"][0]):
        assert label in row and "Термос" in row and "90 ₽" in row

    # In the old v1 projection, null and zero produced exactly the same flat false flag.
    flat = {"source": "wildberries", "product_id": "123", "title": "Термос", "price_rub": 90, "in_stock": stock}
    for evidence in (
        {},
        {"nm_id": 456, "total_quantity": quantity},
        {"nm_id": 123, "total_quantity": 0 if stock else 3},
    ):
        data = {**raw, "card": {**flat, **evidence}}
        saved = {"v": 1, "tool": "mcp__rumarket__compare_verify_offer", "data": data, "plan": []}
        old = _node("--receipt", value={"tool": "verify", "saved": saved})
        assert "Наличие неизвестно" in old["replay"][0]
        assert old["data"]["card"]["in_stock"] is None


@pytest.mark.req("R-DSH-SHOPPING", "R-YANDEX-PAY-WORDING.text", "R-NO-FABRICATION")
@pytest.mark.parametrize("source", ["yandex_eda", "lavka", "yandex_market"])
@pytest.mark.parametrize("regular", [100, None])
def test_conditional_price_receipt_names_pay_only_on_market(source, regular):
    offer = {
        "source": source,
        "product_id": "12345",
        "title": "Чай",
        "currency": "rub",
        "price_rub": regular,
        "price_kind": "regular" if regular else "subscription",
        "price_native": regular or 70,
        "price_with_subscription_rub": 70,
    }
    raw = {"complete": True, "offers": [offer], "cheapest_comparable": offer if regular else None}
    receipt = _node("--receipt", value={"tool": "prices", "raw": raw})
    for row in (receipt["initial"][0], receipt["replay"][0]):
        assert ("100 ₽" if regular else "Обычная цена неизвестна") in row
        assert ("Лучшее из сопоставимых" in row) is (regular is not None)
        if source == "yandex_market":
            assert "Яндекс Пэй · 70 ₽" in row
        else:
            assert "С условием · 70 ₽" in row and "Пэй" not in row and "Подписка" not in row


@pytest.mark.req("R-DSH-SHOPPING", "R-COMPARE-CHECKOUT.basket", "R-NO-FABRICATION")
@pytest.mark.parametrize("verified", [True, False])
def test_checkout_receipt_uses_only_the_selected_sku_verification(verified):
    facts = {
        "verification_status": "card_verified",
        "price_verified": True,
        "card_in_stock": True,
        "fetched_at": "2026-12-01T18:00:00Z",
        "warnings": ["private"],
    }
    request = {"tool": "basket", "selected": facts if verified else None, "shelf": None if verified else facts}
    receipt = _node("--receipt", value=request)
    assert receipt["bytes"] <= 128 * 1024 and "private" not in json.dumps(receipt)
    assert receipt["data"]["checkout"]["total_rub"] == 120
    for row in (receipt["initial"][0], receipt["replay"][0]):
        assert "free" in row and "cheaper" not in row and "90 ₽" in row
        assert ("Цена совпадает" in row) is verified
        assert ("Не проверено" in row) is not verified
        assert ("На карточке в наличии" in row) is verified
        assert ("2026-12-01" in row) is verified


# END_BLOCK_RECEIPT_EVIDENCE


@pytest.mark.req("R-DSH-SHOPPING", "R-COMPARE-BASKET.request", "R-OFFLINE", "R-FIXTURES")
async def test_quantity_edit_round_trips_through_mcp(monkeypatch):
    # Replace native listing I/O only. Use the pinned store and quantity-tier captures, not synthetic HTML.
    async def search(query, **kwargs):
        fixture = "search_online_levels_live.json" if query == "молоко Распак" else "search_milk_live.json"
        raw = json.loads((METRO / fixture).read_text(encoding="utf-8"))
        return MetroSearchResponse(store_id=10, items=parse_search_payload(raw)["items"])

    monkeypatch.setattr(server, "SOURCES", {"metro": SimpleNamespace(metro_search=search)})
    monkeypatch.setenv("MARKETPLACE_SOURCES", "metro,compare")
    items = [
        {"query": "молоко Распак", "quantity": 3, "unit": "package"},
        {"query": "молоко", "quantity": 2, "unit": "l", "required_attributes": {"fat": "3.2%"}},
    ]
    plan = {"items": items, "sources": ["metro"], "use_online_tiers": True}
    legacy = {"items": [item["query"] for item in items], "sources": ["metro"]}
    async with Client(server.mcp) as mcp:
        offers = await mcp.call_tool("compare_prices", {"query": "молоко", "sources": ["metro"]})
        old = await mcp.call_tool("compare_basket", legacy)
        first = await mcp.call_tool("compare_basket", plan)
        assert first.structured_content["split_basket_total_rub"] == 892
        assert old.structured_content["items"][1]["best_offer"]["purchase"] is None
        assert "молоко" in format_compare_markdown(offers.structured_content).lower()
        assert "молоко" in format_basket_markdown(first.structured_content).lower()
        # DSH persists MCP text for replay, not the transient program value. Check both paths use identical data.
        for answer in (first, old, offers):
            assert json.loads(answer.content[0].text) == answer.structured_content
        request = _node("--edit", value={"plan": plan, "text": first.content[0].text})
        assert request["name"] == "mcp__rumarket__compare_basket"
        assert request["args"] == {**plan, "items": [{**items[0], "quantity": 2}, items[1]]}
        fresh = await mcp.call_tool("compare_basket", request["args"])
        assert fresh.structured_content["split_basket_total_rub"] != first.structured_content["split_basket_total_rub"]
        view = _node(
            "--fresh",
            value={
                "plan": plan,
                "text": first.content[0].text,
                "updated": fresh.structured_content,
                "prices": offers.content[0].text,
                "legacy": old.content[0].text,
            },
        )
        assert view["total"] == fresh.structured_content["split_basket_total_rub"]
        assert view["purchase"]["sale_units"] == 2
        assert (
            view["purchase"]["line_total_rub"]
            == fresh.structured_content["items"][0]["best_offer"]["purchase"]["line_total_rub"]
        )
        assert view["legacy"] == old.structured_content["split_basket_total_rub"]
        assert view["price"] == offers.structured_content["offers"][0]["price_rub"]
        assert view["photo"].startswith("https://cdn.metro-cc.ru/")
        assert view["link"].startswith("https://online.metro-cc.ru/products/")
        assert (await mcp.call_tool("compare_basket", legacy)).structured_content == old.structured_content
