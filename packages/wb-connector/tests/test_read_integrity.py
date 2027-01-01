"""Exercise WB public reads with synthetic extractor and v9 replies only."""

# START_MODULE_CONTRACT
# PURPOSE: Check card identity, recovery inside the DOM TTL and truthful nonempty search totals.
# SCOPE: Keep real render, parsing, validation and in-memory caching; no browser, keys or network.
# DEPENDS: pytest, FastMCP Client, mcp_core.cache/offer_context, WB, test_dom_transport page fakes.
# LINKS: M-WB; R-WB-CARD-INTEGRITY.identity; R-CACHE-VALIDATED.recovery; R-CACHE-AND-FAULT-ISOLATION.cache;
#        R-OFFER-FRESHNESS.cache; R-NO-FABRICATION; R-WARNING-BUDGET; R-TOOL-SCHEMA.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# test_dom_card_*: Conflicting final path or article label, then a correctly identified product.
# test_dom_search_*: Repaired and cached results, coalescing and failed refresh isolation.
# test_v9_*: Public MCP wire count with and without an upstream total.
# END_MODULE_MAP

import asyncio
import json
from contextlib import asynccontextmanager

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from mcp_core.cache import TTLCache
from mcp_core.offer_context import observe_offers
from wb_connector import dom_transport as dom
from wb_connector import server

from .test_dom_transport import _FakePage, _patch_page_sequence


@pytest.fixture(autouse=True)
def keyless(monkeypatch):
    monkeypatch.setenv("WB_API_MODE", "web")
    monkeypatch.delenv("WB_API_KEY", raising=False)
    monkeypatch.setattr(server._settings, "transport", "dom")
    monkeypatch.setattr(dom, "_dom_cache", TTLCache(ttl_s=120))
    monkeypatch.setattr(dom, "_dom_lock", asyncio.Lock())


# START_BLOCK_DOM
def _card(landed, label):
    lines = ["Бренд / Товар", "1 000 ₽", "Добавить в корзину"]
    if label is not None:
        lines.extend(["Артикул", str(label)])
    url = f"https://wildberries.ru/catalog/{landed}/detail.aspx?from=/catalog/43/detail.aspx#offer"
    probe = {"state": "ok", "sku": label is not None, "rub": True, "store": True, "offers": True}
    return _FakePage([probe], {"url": url, "lines": lines})


@pytest.mark.req("R-WB-CARD-INTEGRITY.identity", "R-CACHE-VALIDATED.recovery")
@pytest.mark.parametrize(("landed", "label"), [(43, None), (43, 42), (42, 43)])
async def test_dom_card_rejects_conflicting_identity_then_recovers(monkeypatch, landed, label):
    opened, _ = _patch_page_sequence(monkeypatch, [_card(landed, label), _card(42, 42)])
    rejected = await server.wb_card([42])
    assert rejected.items == [] and rejected.count == 0
    assert not rejected.meta.healthy and any("43" in w and "42" in w for w in rejected.meta.warnings)
    recovered = await server.wb_card([42])
    assert recovered.meta.healthy and recovered.count == 1
    assert (recovered.items[0].nm_id, recovered.items[0].price_rub) == (42, 1000)
    assert await server.wb_card([42]) == recovered
    assert opened == [dom.card_url(42)] * 2


@pytest.mark.req("R-CACHE-AND-FAULT-ISOLATION.cache")
async def test_dom_card_cancelled_batch_never_commits_the_first_page(monkeypatch):
    async def cancelled(expression):
        raise asyncio.CancelledError

    interrupted = _card(43, 43)
    monkeypatch.setattr(interrupted, "evaluate", cancelled)
    opened, _ = _patch_page_sequence(monkeypatch, [_card(42, 42), interrupted, _card(42, 42)])
    with pytest.raises(asyncio.CancelledError):
        await server.wb_card([42, 43])
    assert (await server.wb_card([42])).items[0].price_rub == 1000
    assert opened == [dom.card_url(nm) for nm in (42, 43, 42)]


@pytest.mark.req("R-CACHE-VALIDATED.recovery", "R-OFFER-FRESHNESS.cache")
async def test_dom_card_unhealthy_batch_cannot_replace_previous_quotes(monkeypatch):
    changed = _card(42, 42)
    changed._extract["lines"][1] = "900 ₽"
    opened, _ = _patch_page_sequence(monkeypatch, [_card(42, 42), changed, _card(44, 44)])
    first = await server.wb_card([42])
    with observe_offers(refresh=True):
        partial = await server.wb_card([42, 43])
    assert not partial.meta.healthy and partial.items[0].price_rub == 900
    assert (await server.wb_card([42])) == first
    assert opened == [dom.card_url(nm) for nm in (42, 42, 43)]


@pytest.mark.req("R-CACHE-VALIDATED.recovery", "R-OFFER-FRESHNESS.cache")
async def test_dom_batch_preserves_original_per_page_lifetime(monkeypatch):
    now = 0
    monkeypatch.setattr(dom, "_dom_cache", TTLCache(ttl_s=10, clock=lambda: now))
    second = _card(43, 43)
    evaluate = second.evaluate

    async def delayed(expression):
        nonlocal now
        now = 10
        return await evaluate(expression)

    monkeypatch.setattr(second, "evaluate", delayed)
    opened, _ = _patch_page_sequence(monkeypatch, [_card(42, 42), second, _card(42, 42)])
    assert (await server.wb_card([42, 43])).meta.healthy
    assert (await server.wb_card([42, 43])).meta.healthy
    assert opened == [dom.card_url(nm) for nm in (42, 43, 42)]


@pytest.mark.req("R-CACHE-AND-FAULT-ISOLATION.cache")
async def test_dom_card_concurrent_valid_batches_reuse_both_pages(monkeypatch):
    opened, _ = _patch_page_sequence(monkeypatch, [_card(42, 42), _card(43, 43)])
    first, same = await asyncio.gather(server.wb_card([42, 43]), server.wb_card([42, 43]))
    assert first == same and [item.nm_id for item in same.items] == [42, 43]
    assert opened == [dom.card_url(42), dom.card_url(43)]


@pytest.mark.req("R-WB-CARD-INTEGRITY.identity")
async def test_dom_card_matching_path_without_label_keeps_its_own_price(monkeypatch):
    _patch_page_sequence(monkeypatch, [_card(42, None)])
    result = await server.wb_card([42])
    assert result.meta.healthy and result.count == 1
    assert (result.items[0].nm_id, result.items[0].price_rub) == (42, 1000)


def _grid(nm, *prices):
    tile = {"nm": nm, "label": "Товар", "lines": list(prices)}
    return _FakePage([{"state": "ok", "tiles": 1, "priced": 1}], {"tiles": [tile]})


def _assert_page_count(payload):
    assert type(payload["total_ids"]) is int and payload["total_ids"] == payload["count"] == 1
    warnings = payload["meta"]["warnings"]
    assert payload["meta"]["healthy"] and len(warnings) <= server.WARNING_LIMIT
    notes = [w for w in warnings if w.startswith("info:") and "total_ids" in w]
    assert len(notes) == 1 and "page" in notes[0] and "only" in notes[0] and "unknown" in notes[0]


@pytest.mark.req("R-CACHE-VALIDATED.recovery", "R-CACHE-AND-FAULT-ISOLATION.cache")
@pytest.mark.parametrize("drift", [True, False], ids=["invalid-id", "ambiguous-prices"])
async def test_dom_search_reloads_after_rejected_or_unhealthy_page(monkeypatch, drift):
    bad = _grid("not-a-number", "1 ₽") if drift else _grid("42", "1 000 ₽", "1 500 ₽")
    opened, _ = _patch_page_sequence(monkeypatch, [bad, _grid("42", "1 200 ₽")])
    if drift:
        with pytest.raises(ToolError) as exc:
            await server.wb_search("товар")
        assert json.loads(str(exc.value))["error"] == "parser_drift"
    else:
        warned = await server.wb_search("товар")
        assert not warned.meta.healthy and warned.items[0].price_rub is None
    recovered = await server.wb_search("товар")
    assert recovered.meta.healthy and recovered.count == 1
    assert (recovered.items[0].nm_id, recovered.items[0].price_rub) == (42, 1200)
    assert await server.wb_search("товар") == recovered
    assert opened == [dom.search_url("товар")] * 2


@pytest.mark.req("R-CACHE-VALIDATED.recovery")
async def test_dom_search_does_not_reuse_unvalidated_probe_data(monkeypatch):
    opened, _ = _patch_page_sequence(monkeypatch, [_grid("42", "1 000 ₽", "1 500 ₽"), _grid("42", "1 200 ₽")])
    url = dom.search_url("товар")
    raw = await dom.render(url, dom.SEARCH_EXTRACT_JS, "search")
    assert raw["tiles"][0]["lines"] == ["1 000 ₽", "1 500 ₽"]
    result = await server.wb_search("товар")
    assert result.meta.healthy and result.items[0].price_rub == 1200
    assert opened == [url, url]


@pytest.mark.req("R-CACHE-AND-FAULT-ISOLATION.cache", "R-OFFER-FRESHNESS.cache")
async def test_dom_search_failed_refresh_keeps_coalesced_good_page(monkeypatch):
    opened, _ = _patch_page_sequence(monkeypatch, [_grid("42", "900 ₽"), _grid("43", "800 ₽"), _grid("bad", "1 ₽")])
    first, same = await asyncio.gather(server.wb_search("one"), server.wb_search("one"))
    assert first == same and first.items[0].nm_id == 42
    assert (await server.wb_search("two")).items[0].nm_id == 43
    with observe_offers(refresh=True), pytest.raises(ToolError) as exc:
        await server.wb_search("one")
    assert json.loads(str(exc.value))["error"] == "parser_drift"
    assert await server.wb_search("one") == first
    assert opened == [dom.search_url(query) for query in ("one", "two", "one")]


@pytest.mark.req("R-WB-CARD-INTEGRITY.identity")
async def test_dom_card_url_query_does_not_prove_which_article_was_rendered(monkeypatch):
    anonymous = _card(42, None)
    anonymous._extract["url"] = "https://www.wildberries.ru/?return=/catalog/42/detail.aspx"
    _patch_page_sequence(monkeypatch, [anonymous])
    result = await server.wb_card([42])
    assert not result.meta.healthy and not result.items
    assert any("42" in w for w in result.meta.warnings)


@pytest.mark.req("R-CACHE-VALIDATED.recovery")
@pytest.mark.parametrize("invalid", ["0", "²"])
async def test_dom_tile_needs_a_positive_article(monkeypatch, invalid):
    opened, _ = _patch_page_sequence(monkeypatch, [_grid(invalid, "1 ₽"), _grid("42", "120 ₽")])
    with pytest.raises(ToolError) as exc:
        await server.wb_search("товар")
    assert json.loads(str(exc.value))["error"] == "parser_drift"
    assert (await server.wb_search("товар")).items[0].nm_id == 42
    assert len(opened) == 2


@pytest.mark.req("R-NO-FABRICATION", "R-WARNING-BUDGET")
async def test_dom_search_identifies_page_count_without_an_overall_total(monkeypatch):
    _patch_page_sequence(monkeypatch, [_grid("42", "1 200 ₽")])
    _assert_page_count((await server.wb_search("товар")).model_dump())


# END_BLOCK_DOM
# START_BLOCK_V9
@pytest.mark.req("R-NO-FABRICATION", "R-WARNING-BUDGET", "R-TOOL-SCHEMA")
@pytest.mark.parametrize(
    "fields",
    [{}, {"total": "unknown"}, {"total": 0}, {"total": -1}, {"total": 3.5}, {"total": 42}, {"metadata": {"total": 42}}],
)
async def test_v9_search_distinguishes_page_count_from_overall_total(monkeypatch, fields):
    product = {
        "id": 123,
        "name": "Товар",
        "brand": "Бренд",
        "totalQuantity": 5,
        "sizes": [{"price": {"product": 150000}}],
    }
    reads = []

    @asynccontextmanager
    async def fake_client():
        yield object()

    async def read(client, url):
        reads.append(url)
        return 200, json.dumps({"products": [product], **fields}), None

    async def no_wait():
        pass

    monkeypatch.setattr(server._settings, "transport", "api")
    monkeypatch.setattr(server, "_wb_client", fake_client)
    monkeypatch.setattr(server, "_safe_get_text", read)
    monkeypatch.setattr(server, "_polite_wait", no_wait)
    monkeypatch.setattr(server, "_cache", TTLCache(ttl_s=120))
    async with Client(server.mcp) as client:
        reply = await client.call_tool_mcp("wb_search", {"query": "товар"})
    assert not reply.is_error and len(reads) == 1 and "v9/search" in reads[0]
    payload = reply.structured_content["result"]
    assert payload == json.loads(reply.content[0].text)
    assert payload["count"] == len(payload["items"]) == 1 and payload["items"][0]["price_rub"] == 1500
    if fields.get("total") == 42 or "metadata" in fields:
        assert payload["total_ids"] == 42 and payload["meta"]["healthy"]
        assert not any("total_ids" in w for w in payload["meta"]["warnings"])
    else:
        _assert_page_count(payload)


# END_BLOCK_V9
