"""Offline tests for Yandex Eda Retail MCP server shell, render_json, SmartCaptcha, 429 cooldowns and selfcheck."""

from __future__ import annotations

import copy
import json
import tomllib
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import mcp_core
import pytest
from fastmcp.exceptions import ToolError
from mcp_core.errors import ChallengeRequiredError, raise_tool_error
from mcp_core.pacing import host_cooldowns
from yandex_eda_connector import server

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def _load(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _err(exc: ToolError) -> dict[str, Any]:
    return json.loads(str(exc))


@pytest.fixture(autouse=True)
def reset_state(monkeypatch: pytest.MonkeyPatch) -> None:
    server._cache.clear()
    server._pacer.reset()
    host_cooldowns().clear(server.API_HOST)
    monkeypatch.setattr(server, "_min_gap", 0.0)


@pytest.mark.req("R-YANDEX-EDA-CONNECTOR.hosts-and-identity")
async def test_eda_version_tools_and_docstrings() -> None:
    pyproject = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["version"] == server.SERVER_VERSION == mcp_core.__version__
    tools = await server.mcp.list_tools()
    assert {t.name for t in tools} == {"yandex_eda_search", "yandex_eda_card"}
    for tool in tools:
        desc = tool.description or ""
        assert "Full field list and error codes: `guide://" in desc
        assert tool.annotations is not None
        assert tool.annotations.readOnlyHint is True
        assert tool.annotations.destructiveHint is False


@pytest.mark.req("R-YANDEX-EDA-CONNECTOR.prices", "R-NO-FABRICATION")
async def test_eda_open_shop_does_not_confirm_item_stock(monkeypatch):
    payload = _load("search_milk.json")
    opened, closed = payload["blocks"][0]["payload"]
    unknown, available, sold = opened["items"]
    del unknown["in_stock"]
    del available["in_stock"]
    available["available"] = True
    sold["available"] = False  # Overrides a positive count.
    closed["available"] = False
    closed["items"][0]["available"] = True

    async def post(url, label, body):
        return payload

    monkeypatch.setattr(server, "_post_json", post)
    result = await server.yandex_eda_search("молоко")
    assert result.meta.healthy and result.count == 6 and result.stores_count == 2
    first, second, *unavailable = result.items
    assert first.in_stock is None and first.is_available is None and first.price_rub == 125
    assert second.in_stock is None and second.is_available is True and second.price_rub == 208
    assert all(item.is_available is False and item.price_rub is None for item in unavailable)


@pytest.mark.req("R-YANDEX-EDA-CONNECTOR.js-and-transport", "R-CACHE-VALIDATED.recovery")
@pytest.mark.parametrize("kind", ["wrapped", "partial", "places", "entry", "empty", "header", "restaurant", "sold"])
async def test_eda_structural_search_recovers_inside_ttl(monkeypatch, kind):
    good = _load("search_apples.json")
    changed = copy.deepcopy(good)
    shops = changed["blocks"][0]["payload"]
    if kind == "places":
        changed["blocks"][0]["payload"] = {"rows": shops}
    if kind == "header":
        changed["header"] = _load("search_empty.json")["header"]
    for shop in shops:
        if kind == "wrapped" or (kind == "partial" and shop is shops[0]):
            shop["items"] = {"rows": shop["items"]}
        elif kind == "entry":
            shop["items"] = [None]
        elif kind == "empty":
            shop["items"] = []
        elif kind == "restaurant":
            shop.update(business="restaurant", items={"rows": shop["items"]})
        elif kind == "sold":
            for item in shop["items"]:
                item["in_stock"] = 0
    replies = [changed, good]

    async def post(url, label, body):
        return replies.pop(0)

    monkeypatch.setattr(server, "_post_json", post)

    async def read():
        return await server.yandex_eda_search(query="яблоки", limit=10)

    if kind in {"empty", "header", "restaurant", "sold"}:
        first = await read()
        assert first.meta.healthy and first.count == (6 if kind == "sold" else 0)
        assert all(item.is_available is False for item in first.items)
        assert (await read()).tier_used == "cache" and len(replies) == 1
        return
    if kind == "partial":
        partial = await read()
        assert partial.count == 3 and partial.stores_count == 1 and not partial.meta.healthy
        assert any(w.startswith("shape_drift:") for w in partial.meta.warnings)
    else:
        with pytest.raises(ToolError) as exc:
            await read()
        assert _err(exc.value)["error"] == "parser_drift"
    repaired = await read()
    assert repaired.meta.healthy and repaired.tier_used == "http_json" and repaired.count == 6
    assert (await read()).tier_used == "cache" and not replies


@pytest.mark.req("R-YANDEX-EDA-CONNECTOR.prices", "R-CACHE-VALIDATED.recovery")
@pytest.mark.parametrize("kind", ["null", "missing_slug", "invalid_slug"])
@pytest.mark.parametrize("with_sibling", [False, True])
async def test_eda_unreadable_place_does_not_poison_search_cache(monkeypatch, kind, with_sibling):
    from mcp_core.offer_context import observe_offers

    good = _load("search_apples.json")
    damaged = copy.deepcopy(good)
    places = damaged["blocks"][0]["payload"]
    if kind == "null":
        places[0] = None
    elif kind == "missing_slug":
        del places[0]["slug"]
    else:
        places[0]["slug"] = "bad/slug"
    if not with_sibling:
        del places[1:]
    replies = [damaged, good, damaged]

    async def post(url, label, body):
        return replies.pop(0)

    monkeypatch.setattr(server, "_post_json", post)

    async def read():
        return await server.yandex_eda_search("яблоки")

    async def check_damaged():
        if not with_sibling:
            with pytest.raises(ToolError) as exc:
                await read()
            assert _err(exc.value)["error"] == "parser_drift"
            return
        page = await read()
        assert not page.meta.healthy and any(w.startswith("shape_drift:") for w in page.meta.warnings)
        assert page.count == 3 and page.stores_count == 1
        assert [item.product_id for item in page.items] == [row["public_id"] for row in places[1]["items"]]
        assert all(item.place_slug == item.quoted_place_slug == places[1]["slug"] for item in page.items)

    await check_damaged()
    assert not len(server._cache)
    repaired = await read()
    assert repaired.tier_used == "http_json" and repaired.meta.healthy and repaired.count == 6
    with observe_offers(refresh=True):
        await check_damaged()
    reused = await read()
    assert reused.tier_used == "cache" and reused.meta.healthy and reused.items == repaired.items
    assert not replies


@pytest.mark.req("R-YANDEX-EDA-CONNECTOR.js-and-transport", "R-CACHE-VALIDATED.recovery")
@pytest.mark.parametrize("products", [[], {"rows": []}, [None]])
async def test_place_structural_search_rejects_unreadable_products(monkeypatch, products):
    async def post(url, label, body):
        return {"place": {"slug": "shop_1"}, "blocks": [{"payload": {"products": products}}]}

    monkeypatch.setattr(server, "_post_json", post)
    if products == []:
        result = await server.yandex_eda_search(query="яблоки", place_slug="shop_1")
        assert result.meta.healthy and result.count == 0
    else:
        with pytest.raises(ToolError) as exc:
            await server.yandex_eda_search(query="яблоки", place_slug="shop_1")
        assert _err(exc.value)["error"] == "parser_drift"


@pytest.mark.req("R-YANDEX-EDA-CONNECTOR.js-and-transport", "R-CACHE-VALIDATED.recovery")
@pytest.mark.parametrize("card", [False, True])
async def test_failed_structural_refresh_retains_good_response(monkeypatch, card):
    from mcp_core.offer_context import observe_offers

    good = _load("card_milk.json" if card else "search_apples.json")
    replies = [good, {}]

    async def fetch(*args, **kwargs):
        return replies.pop(0)

    monkeypatch.setattr(server, "_cdp_fetch_card" if card else "_post_json", fetch)

    async def read():
        if card:
            return await server.yandex_eda_card("perekryostok_dn3hm/09fe3ce5-77db-4edd-ab53-18beabd501ba")
        return await server.yandex_eda_search("яблоки")

    first = await read()
    assert first.meta.healthy
    with observe_offers(refresh=True), pytest.raises(ToolError) as exc:
        await read()
    assert _err(exc.value)["error"] == "parser_drift"
    assert not replies
    reused = await read()
    assert reused.tier_used == "cache" and reused.meta.healthy
    assert reused.items == first.items if not card else reused.price_rub == first.price_rub


@pytest.mark.req("R-YANDEX-EDA-CONNECTOR.js-and-transport")
async def test_eda_search_caches_healthy_and_rejects_drift_from_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    async def fake_post(url: str, label: str, body: dict[str, Any]) -> Any:
        nonlocal calls
        calls += 1
        return _load("search_apples.json")

    monkeypatch.setattr(server, "_post_json", fake_post)
    r1 = await server.yandex_eda_search(query="яблоки", limit=10)
    r2 = await server.yandex_eda_search(query="яблоки", limit=10)
    assert r1.meta.healthy is True and r1.tier_used == "http_json"
    assert r2.meta.healthy is True and r2.tier_used == "cache"
    assert calls == 1

    # Unhealthy drift (no prices on active items) must NOT be cached
    server._cache.clear()
    broken = _load("search_apples.json")
    for pl in broken["blocks"][0]["payload"]:
        for it in pl["items"]:
            it["price"] = None
            it["decimal_price"] = None
    drift_calls = 0

    async def fake_drift(url: str, label: str, body: dict[str, Any]) -> Any:
        nonlocal drift_calls
        drift_calls += 1
        return broken if drift_calls == 1 else _load("search_apples.json")

    monkeypatch.setattr(server, "_post_json", fake_drift)
    d1 = await server.yandex_eda_search(query="яблоки", limit=10)
    assert d1.meta.healthy is False
    d2 = await server.yandex_eda_search(query="яблоки", limit=10)
    assert d2.meta.healthy is True and d2.tier_used == "http_json"
    assert drift_calls == 2


@pytest.mark.req("R-YANDEX-EDA-CONNECTOR.js-and-transport")
async def test_eda_card_via_render_json_and_smartcaptcha_and_429(monkeypatch: pytest.MonkeyPatch) -> None:
    import mcp_core.transport.chrome_cdp as chrome_cdp

    milk_card_json = json.dumps(_load("card_milk.json"), ensure_ascii=False)
    envelope_state: dict[str, Any] = {
        "ok": True,
        "status": 200,
        "content_type": "application/json",
        "captcha_header": "",
        "retry_after": "",
        "bytes": len(milk_card_json.encode("utf-8")),
        "text": milk_card_json,
        "page_url": "https://eda.yandex.ru/moscow/retail",
    }

    class FakePage:
        url = "https://eda.yandex.ru/moscow/retail"

        async def evaluate(self, expression: str, arg: object = None) -> Any:
            assert "JSON.stringify" in expression
            assert "new TextEncoder().encode(text).length" in expression
            return json.dumps(envelope_state)

    @asynccontextmanager
    async def fake_open_page(url: str, **kwargs: Any):
        assert url == server.RETAIL_NAV_URL
        assert kwargs.get("allowed_hosts") == server.ALLOWED_HOSTS
        yield FakePage()

    monkeypatch.setattr(chrome_cdp, "open_page", fake_open_page)

    # 1. Valid card through real mcp_core.kit.render_json -> parses, caches, clears cooldown
    card1 = await server.yandex_eda_card("perekryostok_dn3hm/09fe3ce5-77db-4edd-ab53-18beabd501ba")
    assert card1.meta.healthy is True
    assert card1.tier_used == "cdp_fetch"
    assert card1.price_rub == 125.0
    assert server._pacer.consecutive_refusals == 0

    card2 = await server.yandex_eda_card("perekryostok_dn3hm/09fe3ce5-77db-4edd-ab53-18beabd501ba")
    assert card2.tier_used == "cache"

    # 2. SmartCaptcha from /api/v2/menu/product -> ChallengeRequiredError(smartcaptcha), never cached
    server._cache.clear()
    envelope_state.update({"ok": False, "status": 403, "captcha_header": "403", "text": "<html>403</html>"})
    with pytest.raises(ToolError) as esc:
        await server.yandex_eda_card("perekryostok_dn3hm/09fe3ce5-77db-4edd-ab53-18beabd501ba")
    sc = _err(esc.value)
    assert sc["error"] == "challenge_required"
    assert sc["challenge_type"] == "smartcaptcha"

    # 3. 429 from /api/v2/menu/product -> RateLimitedError + host_cooldowns recorded
    envelope_state.update({"ok": False, "status": 429, "captcha_header": "", "retry_after": "50", "text": ""})
    with pytest.raises(ToolError) as e429:
        await server.yandex_eda_card("perekryostok_dn3hm/09fe3ce5-77db-4edd-ab53-18beabd501ba")
    assert _err(e429.value)["error"] == "rate_limited"
    assert _err(e429.value)["retry_after_s"] == 50.0
    assert host_cooldowns().active(server.API_HOST) is not None


@pytest.mark.req("R-YANDEX-EDA-CONNECTOR.js-and-transport")
async def test_eda_http_429_cooldown_no_retry_and_smartcaptcha(monkeypatch: pytest.MonkeyPatch) -> None:
    hits = 0
    mode = {"step": "429"}

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal hits
        hits += 1
        if mode["step"] == "429":
            return httpx.Response(429, text="rate limit")
        if mode["step"] == "smartcaptcha":
            return httpx.Response(403, text="<html>Вы не робот</html>", headers={"x-yandex-captcha": "captcha"})
        return httpx.Response(200, json=_load("search_apples.json"))

    monkeypatch.setattr(
        server,
        "build_client",
        lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(handler), headers=kw.get("headers")),
    )

    with pytest.raises(ToolError) as e_place:
        await server.yandex_eda_search(query="молоко", place_slug="bad/slug!")
    assert _err(e_place.value)["error"] == "bad_request"

    with pytest.raises(ToolError) as e1:
        await server.yandex_eda_search(query="яблоки")
    assert _err(e1.value)["error"] == "rate_limited"
    assert _err(e1.value)["retry_after_s"] == 30.0
    assert hits == 1
    assert server._pacer.consecutive_refusals == 1

    # Second call fast-fails via host_cooldowns without touching HTTP
    with pytest.raises(ToolError) as e2:
        await server.yandex_eda_search(query="яблоки")
    assert _err(e2.value)["error"] == "rate_limited"
    assert hits == 1
    assert server._pacer.consecutive_refusals == 1

    # SmartCaptcha raises challenge_required(smartcaptcha)
    host_cooldowns().clear(server.API_HOST)
    mode["step"] = "smartcaptcha"
    with pytest.raises(ToolError) as e3:
        await server.yandex_eda_search(query="яблоки")
    assert _err(e3.value)["error"] == "challenge_required"
    assert _err(e3.value)["challenge_type"] == "smartcaptcha"

    # Valid 200 clears pacer and cooldown
    mode["step"] = "ok"
    ok = await server.yandex_eda_search(query="яблоки")
    assert ok.meta.healthy is True
    assert server._pacer.consecutive_refusals == 0
    assert host_cooldowns().active(server.API_HOST) is None


@pytest.mark.req("R-YANDEX-EDA-CONNECTOR.hosts-and-identity")
async def test_eda_card_rejects_bad_host_and_id_mismatch(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ToolError) as e_place:
        await server.yandex_eda_search(query="молоко", place_slug="bad/slug!")
    assert _err(e_place.value)["error"] == "bad_request"

    with pytest.raises(ToolError) as e1:
        await server.yandex_eda_card(
            "https://evil.example/retail/x/product/09fe3ce5-77db-4edd-ab53-18beabd501ba?placeSlug=p"
        )
    assert _err(e1.value)["error"] == "bad_request"

    async def fake_fetch(place_slug: str, pub_id: str, ctx: Any) -> dict[str, Any]:
        return _load("card_milk.json")

    monkeypatch.setattr(server, "_cdp_fetch_card", fake_fetch)
    with pytest.raises(ToolError) as e2:
        await server.yandex_eda_card("perekryostok_dn3hm/11111111-1111-1111-1111-111111111111")
    assert _err(e2.value)["error"] == "parser_drift"


@pytest.mark.req("R-YANDEX-EDA-CONNECTOR.js-and-transport")
async def test_eda_selfcheck_bypasses_cache_and_gates_on_price(monkeypatch: pytest.MonkeyPatch) -> None:
    search_data = _load("search_apples.json")
    card_data = _load("card_apples.json")
    # Put matching item first so search -> card chains cleanly
    first_place = search_data["blocks"][0]["payload"][0]
    first_place["items"] = [
        it for it in first_place["items"] if it.get("public_id") == "72fe49b0-5f8a-46b9-afaa-47e6012bdab8"
    ]
    server._cache.set(f"search:яблоки:*:10:{server._settings.lat:.4f}:{server._settings.lon:.4f}", search_data)
    live_hits: list[str] = []

    async def fake_post(url: str, label: str, body: dict[str, Any]) -> Any:
        live_hits.append("search")
        return search_data

    async def fake_card(place_slug: str, pub_id: str, ctx: Any) -> dict[str, Any]:
        live_hits.append("card")
        return card_data

    monkeypatch.setattr(server, "_post_json", fake_post)
    monkeypatch.setattr(server, "_cdp_fetch_card", fake_card)

    res = await server.yandex_eda_selfcheck()
    assert res.status == "success"
    assert res.healthy is True
    assert live_hits == ["search", "card"]

    # Price gate triggers drift when all search items lose prices
    priceless = copy.deepcopy(search_data)
    for pl in priceless["blocks"][0]["payload"]:
        for it in pl["items"]:
            it["price"] = "0 ₽"
            it["decimal_price"] = "0"

    async def fake_post_priceless(url: str, label: str, body: dict[str, Any]) -> Any:
        return priceless

    monkeypatch.setattr(server, "_post_json", fake_post_priceless)
    dres = await server.yandex_eda_selfcheck()
    assert dres.status == "drift_detected"
    assert dres.checks["search"].reason == "no_prices"

    # SmartCaptcha reports inconclusive
    async def fake_post_sc(url: str, label: str, body: dict[str, Any]) -> Any:
        raise_tool_error(ChallengeRequiredError("sc", provider="yandex_eda", challenge_type="smartcaptcha"))

    monkeypatch.setattr(server, "_post_json", fake_post_sc)
    scres = await server.yandex_eda_selfcheck()
    assert scres.status == "inconclusive"
    assert scres.checks["search"].reason == "challenge_required"


@pytest.mark.req("R-YANDEX-EDA-CONNECTOR.js-and-transport")
async def test_eda_cdp_timeouts_abort_and_bad_status_classified_properly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_render_timeout(url: str, js: str, wait_ms: int, ctx: Any) -> dict[str, Any]:
        raise TimeoutError("CDP evaluate timed out")

    monkeypatch.setattr(server, "_cdp_render", fake_render_timeout)
    with pytest.raises(ToolError) as e_to:
        await server.yandex_eda_card("perekryostok_dn3hm/09fe3ce5-77db-4edd-ab53-18beabd501ba")
    assert _err(e_to.value)["error"] == "timeout"

    async def fake_render_abort(url: str, js: str, wait_ms: int, ctx: Any) -> dict[str, Any]:
        return {"ok": False, "status": 0, "fetch_error": "AbortError: The operation was aborted."}

    monkeypatch.setattr(server, "_cdp_render", fake_render_abort)
    with pytest.raises(ToolError) as e_ab:
        await server.yandex_eda_card("perekryostok_dn3hm/09fe3ce5-77db-4edd-ab53-18beabd501ba")
    assert _err(e_ab.value)["error"] == "timeout"

    async def fake_render_bad_status(url: str, js: str, wait_ms: int, ctx: Any) -> dict[str, Any]:
        return {"ok": True, "status": "oops", "text": "{}"}

    monkeypatch.setattr(server, "_cdp_render", fake_render_bad_status)
    with pytest.raises(ToolError) as e_st:
        await server.yandex_eda_card("perekryostok_dn3hm/09fe3ce5-77db-4edd-ab53-18beabd501ba")
    assert _err(e_st.value)["error"] == "parser_drift"


@pytest.mark.req("R-YANDEX-EDA-CONNECTOR.js-and-transport")
async def test_eda_selfcheck_picks_priced_canary_and_gates_on_health_warnings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    card_data = _load("card_apples.json")
    mixed_search = copy.deepcopy(_load("search_apples.json"))
    first_place = mixed_search["blocks"][0]["payload"][0]
    first_place["slug"] = "perekryostok_dn3hm"
    priced_item = next(
        it for it in first_place["items"] if it.get("public_id") == "72fe49b0-5f8a-46b9-afaa-47e6012bdab8"
    )
    first_place["items"] = [
        {
            "public_id": "oos-first-111111",
            "title": "Нет в наличии",
            "decimal_price": "99",
            "in_stock": 0,
        },
        priced_item,
    ]
    mixed_search["blocks"][0]["payload"] = [first_place]
    probed: list[tuple[str, str]] = []

    async def fake_post(url: str, label: str, body: dict[str, Any]) -> Any:
        return mixed_search

    async def fake_card(place_slug: str, pub_id: str, ctx: Any) -> dict[str, Any]:
        probed.append((place_slug, pub_id))
        return card_data

    monkeypatch.setattr(server, "_post_json", fake_post)
    monkeypatch.setattr(server, "_cdp_fetch_card", fake_card)
    res = await server.yandex_eda_selfcheck()
    assert res.status == "success"
    assert res.healthy is True
    assert probed == [("perekryostok_dn3hm", "72fe49b0-5f8a-46b9-afaa-47e6012bdab8")]

    # Search health warning (title-less OOS item) MUST flip selfcheck to drift_detected
    broken = copy.deepcopy(mixed_search)
    broken["blocks"][0]["payload"][0]["items"][0]["title"] = ""

    async def fake_post_broken(url: str, label: str, body: dict[str, Any]) -> Any:
        return broken

    monkeypatch.setattr(server, "_post_json", fake_post_broken)
    dres = await server.yandex_eda_selfcheck()
    assert dres.status == "drift_detected"
    assert dres.checks["search"].state == "drift"
