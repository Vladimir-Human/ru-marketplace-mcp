"""Public decision_inspect review contract, with only offline marketplace inputs."""

# START_MODULE_CONTRACT
# PURPOSE: Prove the review opt-in, bounded native samples and fail-soft card inspection.
# SCOPE: Call decision_inspect directly or via MCP; fake transport or an individual native tool.
# DEPENDS: compare_connector.decision_server, compare_connector.server; FastMCP Client; pytest; jsonschema.
# LINKS: M-COMPARE; R-DECISION-INSPECT-REVIEWS.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# wb/ozon: Registered connector modules, with fixture-backed or synthetic transport responses and review call spies.
# _inspect: Call the decision tool over MCP and validate its structured response against its contract snapshot.
# test_*: Review opt-in, ordering, attribution, privacy, failures, size and unchanged paths.
# END_MODULE_MAP

import json
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import pytest
from compare_connector import decision_server as server
from compare_connector import server as compare
from fastmcp import Client
from jsonschema import Draft202012Validator
from mcp_core.cache import TTLCache
from mcp_core.errors import RateLimitedError, raise_tool_error

HERE = Path(__file__).resolve().parent
WB_FIXTURE = HERE.parents[1] / "wb-connector/tests/fixtures/card_v4_live.json"
WB_NM, WB_IMT = 1280469586, 476602545
OZON_SKU = 3157082368
OZON_URL = f"https://www.ozon.ru/product/treadmill-{OZON_SKU}/"
CONTRACT = Draft202012Validator(json.loads((HERE / "decision_public_contract.json").read_text(encoding="utf-8")))


# START_BLOCK_OFFLINE_INPUTS
@pytest.fixture(autouse=True)
def all_sources(monkeypatch):
    monkeypatch.delenv("MARKETPLACE_SOURCES", raising=False)


@pytest.fixture
def wb(monkeypatch):
    module = compare.SOURCES["wildberries"]
    calls = []
    card_body = WB_FIXTURE.read_text(encoding="utf-8")
    # Same transport seam and upstream author key as WB's privacy/selfcheck tests.
    feedbacks = [
        {
            "text": f"WB review {i}: " + "т" * 1600,
            "pros": "p" * 550,
            "cons": "c" * 550,
            "productValuation": 5,
            "createdDate": f"2026-07-{20 - i:02d}T09:00:00Z",
            "wbUserDetails": {"name": "Placeholder Person"},
        }
        for i in range(12)
    ]

    async def read(client, url):
        calls.append(url)
        target = urlsplit(url)
        if target.hostname == "card.wb.ru":
            return 200, card_body, None
        if target.path.endswith(f"/{WB_NM}/info/ru/card.json"):
            return 200, json.dumps({"imt_id": WB_IMT}), None
        assert target.path == f"/feedbacks/v2/{WB_IMT}"
        return 200, json.dumps({"feedbacks": feedbacks, "feedbackCount": len(feedbacks)}), None

    @asynccontextmanager
    async def client():
        yield object()

    reviews = AsyncMock(wraps=module.wb_reviews)
    monkeypatch.setattr(module, "wb_reviews", reviews)
    monkeypatch.setattr(module, "_settings", module._settings.model_copy(update={"transport": "api"}))
    monkeypatch.setattr(module, "_cache", TTLCache(ttl_s=60))
    monkeypatch.setattr(module, "_safe_get_text", read)
    monkeypatch.setattr(module, "_wb_client", client)
    monkeypatch.setattr(module, "_polite_wait", AsyncMock())
    return SimpleNamespace(module=module, calls=calls, reviews=reviews)


@pytest.fixture
def ozon(monkeypatch):
    module = compare.SOURCES["ozon"]
    calls = []
    # Composer fake follows the native review tests: one shared pool, mixed itemId shapes.
    entries = [
        {
            "uuid": f"review-{i}",
            "itemId": [str(OZON_SKU), OZON_SKU + 1, OZON_SKU, None][i % 4],
            "author": {"firstName": "Placeholder", "lastName": "Person"},
            "content": {
                "score": 5,
                "comment": f"Ozon review {i}: " + "т" * 1600,
                "positive": "p" * 550,
                "negative": "c" * 550,
            },
        }
        for i in range(12)
    ]
    paging = {"total": len(entries)}
    card_body = json.dumps({"widgetStates": {"webPrice-1": json.dumps({"price": "1 000 ₽", "isAvailable": True})}})

    async def fetch(path, ctx):
        calls.append(path)
        if path == f"/product/{OZON_SKU}/":
            return 200, card_body, "fake"
        assert path == f"/product/{OZON_SKU}/reviews/"
        return (
            200,
            json.dumps({"widgetStates": {"webListReviews-1": json.dumps({"paging": paging, "reviews": entries})}}),
            "fake",
        )

    reviews = AsyncMock(wraps=module.ozon_reviews)
    monkeypatch.setattr(module, "ozon_reviews", reviews)
    monkeypatch.setattr(module, "_cache", TTLCache(ttl_s=60))
    monkeypatch.setattr(module, "_fetch_composer", fetch)
    return SimpleNamespace(module=module, calls=calls, entries=entries, paging=paging, reviews=reviews)


async def _inspect(source, product, *, include_reviews):
    async with Client(server.mcp) as client:
        reply = await client.call_tool(
            "decision_inspect",
            {"source": source, "product_id_or_url": product, "include_reviews": include_reviews},
        )
    result = reply.structured_content
    CONTRACT.validate(result)
    return result


# END_BLOCK_OFFLINE_INPUTS


# START_BLOCK_REVIEW_CONTRACT
@pytest.mark.req("R-DECISION-INSPECT-REVIEWS.samples")
async def test_wb_recent_root_pool_is_bounded_and_has_no_reviewer_names(wb):
    url = f"https://www.wildberries.ru/catalog/{WB_NM}/detail.aspx"
    result = await _inspect("wb", url, include_reviews=True)
    assert result["source"] == "wildberries" and result["product_id_or_url"] == url
    assert result["card"]["items"][0]["nm_id"] == WB_NM
    reviews = result["reviews"]
    assert (reviews["status"], reviews["source_tool"], reviews["count"]) == ("ok", "wb_reviews", 10)
    assert len(reviews["items"]) == 10
    for i, item in enumerate(reviews["items"]):
        assert item == {
            "rating": 5,
            "text": (f"WB review {i}: " + "т" * 1600)[:1500],
            "pros": "p" * 500,
            "cons": "c" * 500,
            "date": f"2026-07-{20 - i:02d}T09:00:00Z",
        }
    assert "Placeholder Person" not in json.dumps(result)
    wb.reviews.assert_awaited_once()
    assert wb.reviews.call_args.kwargs["imt_id"] == WB_IMT
    assert wb.reviews.call_args.kwargs["limit"] == 10
    assert [urlsplit(url).path for url in wb.calls] == [
        "/cards/v4/detail",
        f"/vol{WB_NM // 100000}/part{WB_NM // 1000}/{WB_NM}/info/ru/card.json",
        f"/feedbacks/v2/{WB_IMT}",
    ]
    assert len(json.dumps(result, ensure_ascii=False)) <= 40_000


@pytest.mark.req("R-DECISION-INSPECT-REVIEWS.samples")
async def test_ozon_keeps_only_reviews_attributed_to_the_requested_sku_in_native_order(ozon):
    result = await _inspect("ozon", OZON_URL, include_reviews=True)
    assert result["card"]["price"] == 1000.0
    reviews = result["reviews"]
    assert (reviews["status"], reviews["source_tool"], reviews["count"]) == ("ok", "ozon_reviews", 5)
    assert len(reviews["items"]) == 5
    for i, item in zip((0, 2, 4, 6, 8), reviews["items"], strict=True):
        assert item == {
            "item_id": OZON_SKU,
            "score": 5,
            "text": (f"Ozon review {i}: " + "т" * 1600)[:1500],
            "positive": "p" * 500,
            "negative": "c" * 500,
            "useful": None,
            "photos": 0,
            "date": None,
        }
    assert "5 of 10" in reviews["note"]
    assert "Placeholder" not in json.dumps(result)
    ozon.reviews.assert_awaited_once()
    assert ozon.reviews.call_args.kwargs["sku_or_path"] == OZON_URL
    assert ozon.reviews.call_args.kwargs["limit"] == 10
    assert ozon.calls == [f"/product/{OZON_SKU}/", f"/product/{OZON_SKU}/reviews/"]


@pytest.mark.req("R-DECISION-INSPECT-REVIEWS.fail-soft")
async def test_review_error_preserves_card_and_reports_native_reason(ozon):
    def fail(**kwargs):
        raise_tool_error(RateLimitedError("ozon", retry_after_s=31))

    ozon.reviews.side_effect = fail
    card_only = await _inspect("ozon", OZON_URL, include_reviews=False)
    result = await _inspect("ozon", OZON_URL, include_reviews=True)
    assert result["card"] == card_only["card"]
    reviews = result["reviews"]
    assert (reviews["status"], reviews["source_tool"], reviews["items"], reviews["count"]) == (
        "error",
        "ozon_reviews",
        [],
        0,
    )
    assert reviews["error"]["error_code"] == "rate_limited"
    assert reviews["error"]["retry_after_s"] == 31
    assert reviews["error"]["detail"]
    ozon.reviews.assert_awaited_once()


@pytest.mark.req("R-DECISION-INSPECT-REVIEWS.fail-soft")
async def test_wb_root_failure_keeps_card_without_guessing_a_review_id(wb, monkeypatch):
    root = AsyncMock(side_effect=RuntimeError("root lookup failed"))
    monkeypatch.setattr(wb.module, "wb_root_info", root)
    result = await _inspect("wildberries", str(WB_NM), include_reviews=True)
    assert result["card"]["items"][0]["nm_id"] == WB_NM
    reviews = result["reviews"]
    assert reviews["status"] == "error" and reviews["count"] == 0
    assert reviews["error"]["detail"] == "root lookup failed"
    root.assert_awaited_once_with(nm_id=WB_NM)
    wb.reviews.assert_not_awaited()


@pytest.mark.req("R-DECISION-INSPECT-REVIEWS.fail-soft")
async def test_ozon_partial_sample_keeps_native_stop_reason(ozon):
    del ozon.entries[1:]
    ozon.paging["nextButton"] = "invalid next button"  # The native tool refuses this cursor before I/O.
    result = await _inspect("ozon", OZON_URL, include_reviews=True)
    assert result["card"]["price"] == 1000.0
    reviews = result["reviews"]
    assert (reviews["status"], reviews["count"]) == ("partial", 1)
    assert "invalid_next_button" in reviews["note"]
    ozon.reviews.assert_awaited_once()
    assert len(ozon.calls) == 2


@pytest.mark.req("R-DECISION-INSPECT-REVIEWS.size")
async def test_review_sample_yields_whole_items_to_keep_the_native_card_under_the_size_budget(ozon, monkeypatch):
    card = {"price": 1000.0, "description": "д" * 35_000}
    monkeypatch.setattr(ozon.module, "ozon_card", AsyncMock(return_value=card))
    result = await _inspect("ozon", OZON_URL, include_reviews=True)
    assert result["card"] == card
    assert len(json.dumps(result, ensure_ascii=False)) <= 40_000
    reviews = result["reviews"]
    assert reviews["count"] == len(reviews["items"]) == 1
    assert reviews["omitted"] == 4
    assert len(reviews["items"][0]["text"]) == 1500
    ozon.reviews.assert_awaited_once()


@pytest.mark.req("R-DECISION-INSPECT-REVIEWS.unsupported")
async def test_source_without_a_review_route_says_so_without_changing_card(monkeypatch):
    payload = {"price_rub": 1000, "meta": {"healthy": True}}
    card = AsyncMock(return_value=payload)
    monkeypatch.setattr(compare, "SOURCES", {"dns": SimpleNamespace(dns_card=card)})
    url = "https://www.dns-shop.ru/product/example/"
    result = await _inspect("dns", url, include_reviews=True)
    assert result["card"] == payload
    reviews = result["reviews"]
    assert (reviews["status"], reviews["items"], reviews["count"]) == ("unsupported", [], 0)
    assert "not supported" in reviews["note"]
    card.assert_awaited_once_with(product_url=url)


@pytest.mark.req("R-DECISION-INSPECT-REVIEWS.opt-in")
@pytest.mark.parametrize("source,product,fixture", [("wildberries", str(WB_NM), "wb"), ("ozon", OZON_URL, "ozon")])
async def test_review_opt_out_keeps_the_old_shape_and_only_calls_the_card(source, product, fixture, request):
    mocked = request.getfixturevalue(fixture)
    result = await _inspect(source, product, include_reviews=False)
    assert set(result) == {"source", "product_id_or_url", "card"}
    assert len(mocked.calls) == 1
    mocked.reviews.assert_not_awaited()


@pytest.mark.req("R-DECISION-INSPECT-REVIEWS.opt-in")
@pytest.mark.parametrize("include_reviews", [False, True])
async def test_yandex_keeps_the_native_include_reviews_behavior(monkeypatch, include_reviews):
    payload = {"price_rub": 1000, "meta": {"healthy": True}}
    if include_reviews:
        payload["reviews"] = [{"text": "Native Yandex review"}]
    card = AsyncMock(return_value=payload)
    monkeypatch.setattr(compare, "SOURCES", {"yandex_market": SimpleNamespace(yandex_card=card)})
    result = await _inspect("yandex_market", "123", include_reviews=include_reviews)
    assert result == {"source": "yandex_market", "product_id_or_url": "123", "card": payload}
    card.assert_awaited_once_with(product_id="123", include_reviews=include_reviews)


# END_BLOCK_REVIEW_CONTRACT
