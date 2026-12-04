"""Offline server, CDP transport, cache, selfcheck, and schema tests for Petrovich.

Transport fakes sit strictly at the CDP JSON fetch seam (``_cdp_fetch_json``),
so every test executes real status classification, real JSON decoding, real
``parser.py`` normalization, real resilience validators, and the real TTL cache.
"""

from __future__ import annotations

import copy
import json
import tomllib
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import mcp_core
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from mcp_core.output_schema import registered_tools
from mcp_core.pacing import host_cooldowns
from mcp_core.sources import MARKETPLACE_PRICE_WORDING
from mcp_core.transport import chrome_cdp
from petrovich_connector import server

FIXTURES = Path(__file__).parent / "fixtures"
PACKAGE_ROOT = Path(__file__).resolve().parents[1]


def load_text(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def load_json(name: str) -> Any:
    return json.loads(load_text(name))


def error_payload(err: ToolError) -> dict[str, Any]:
    return json.loads(str(err))


@pytest.fixture(autouse=True)
def reset_state(monkeypatch: pytest.MonkeyPatch):
    server._cache.clear()
    host_cooldowns().clear("api.petrovich.ru")
    server._pacer.record_success()
    monkeypatch.setattr(server, "_min_gap", 0.0)
    yield
    server._cache.clear()
    host_cooldowns().clear("api.petrovich.ru")
    server._pacer.record_success()


def stub_cdp(
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    body: str,
    *,
    captured: list[str] | None = None,
) -> None:
    async def fake_fetch(api_url: str, label: str, ctx: Any = None) -> tuple[int, str]:
        if captured is not None:
            captured.append(api_url)
        return status, body

    monkeypatch.setattr(server, "_cdp_fetch_json", fake_fetch)


# ----------------------------------------------------------- contract / wire --


@pytest.mark.req("R-PETROVICH-CONNECTOR.cdp-diy")
def test_version_and_mcp_contract() -> None:
    pyproject = tomllib.loads((PACKAGE_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["version"] == server.SERVER_VERSION == mcp_core.__version__

    tools = {tool.name: tool for tool in registered_tools(server.mcp)}
    assert set(tools) == {"petrovich_search", "petrovich_card"}
    for name, tool in tools.items():
        ann = tool.annotations
        assert ann is not None
        assert ann.readOnlyHint is True
        assert ann.destructiveHint is False
        assert ann.idempotentHint is True
        assert ann.openWorldHint is True
        assert f"guide://petrovich/{name}" in (tool.description or "")

    assert MARKETPLACE_PRICE_WORDING in (server.PetrovichCardResponse.model_fields["old_price_rub"].description or "")
    assert MARKETPLACE_PRICE_WORDING in (server.PetrovichProduct.model_fields["old_price_rub"].description or "")


# --------------------------------------------------------------- search tool --


@pytest.mark.req("R-PETROVICH-CONNECTOR.cdp-diy")
async def test_search_returns_parsed_products_and_caches_healthy(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    stub_cdp(monkeypatch, 200, load_text("search_makita_live.json"), captured=calls)

    first = await server.petrovich_search(query="шуруповерт makita", page=1, limit=5, sort="relevance")
    assert first.returned == 5
    assert first.total_available == 33
    assert first.has_next_page is True
    assert first.meta.healthy is True
    assert first.meta.cached is False
    assert first.items[0].product_id == "612668"
    assert first.items[0].price_rub == 9590.0
    assert first.items[0].brand == "Makita"
    assert first.items[0].mpn == "DDF083Z"
    assert len(calls) == 1
    assert "sort=natural_desc" in calls[0]

    second = await server.petrovich_search(query="шуруповерт makita", page=1, limit=5, sort="relevance")
    assert second.meta.cached is True
    assert len(calls) == 1


@pytest.mark.req("R-NO-FABRICATION")
async def test_search_preserves_club_and_alt_unit_prices_separately(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_cdp(monkeypatch, 200, load_text("search_club_price_live.json"))
    club_res = await server.petrovich_search(query="цемент м500", limit=4)
    by_id = {item.product_id: item for item in club_res.items}
    assert by_id["903264"].price_rub == 603.0
    assert by_id["903264"].card_price_rub == 589.0

    stub_cdp(monkeypatch, 200, load_text("search_alt_unit_live.json"))
    tile_res = await server.petrovich_search(query="керамогранит", limit=4)
    t = {item.product_id: item for item in tile_res.items}["1084188"]
    assert t.unit == "упак"
    assert t.price_rub == 1699.68
    assert t.card_price_rub == 1650.48
    assert t.alt_unit == "м2"
    assert t.alt_unit_price_rub == 1071.0
    assert t.alt_unit_card_price_rub == 1040.0


@pytest.mark.req("R-PETROVICH-CONNECTOR.cdp-diy")
async def test_search_empty_result_is_healthy_not_error(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_cdp(monkeypatch, 200, load_text("search_empty_live.json"))
    res = await server.petrovich_search(query="zzzzzxq9918273notexist")
    assert res.returned == 0
    assert res.total_available == 0
    assert res.meta.healthy is True
    assert any("info:no_results" in w for w in res.meta.warnings)


@pytest.mark.req("R-PETROVICH-CONNECTOR.cdp-diy")
async def test_search_validates_query_and_sort(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    stub_cdp(monkeypatch, 200, load_text("search_makita_live.json"), captured=calls)

    with pytest.raises(ToolError) as exc_q:
        await server.petrovich_search(query=" ")
    assert error_payload(exc_q.value)["error"] == "bad_request"

    with pytest.raises(ToolError) as exc_s:
        await server.petrovich_search(query="цемент", sort="bogus")  # type: ignore[arg-type]
    assert error_payload(exc_s.value)["error"] == "bad_request"
    assert calls == []


# ----------------------------------------------------------------- card tool --


@pytest.mark.req("R-PETROVICH-CONNECTOR.cdp-diy")
async def test_card_accepts_code_and_url(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    stub_cdp(monkeypatch, 200, load_text("card_makita_live.json"), captured=calls)

    res = await server.petrovich_card("https://moscow.petrovich.ru/product/612668/")
    assert res.product_id == "612668"
    assert res.brand == "Makita"
    assert res.mpn == "DDF083Z"
    assert res.price_rub == 9590.0
    assert res.meta.healthy is True
    assert "/catalog/v5/products/612668?" in calls[0]


@pytest.mark.req("R-NAV-HOSTS.invariant")
async def test_card_rejects_foreign_and_fetch_only_hosts_before_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    stub_cdp(monkeypatch, 200, load_text("card_makita_live.json"), captured=calls)

    for bad in (
        "https://evil.example/product/612668/",
        "https://api.petrovich.ru/product/612668/",
        "not-a-code",
    ):
        with pytest.raises(ToolError) as exc:
            await server.petrovich_card(bad)
        assert error_payload(exc.value)["error"] == "bad_request"
    assert calls == []


@pytest.mark.req("R-PETROVICH-CONNECTOR.cdp-diy")
async def test_card_404_raises_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_cdp(monkeypatch, 404, load_text("card_not_found_live.json"))
    with pytest.raises(ToolError) as exc:
        await server.petrovich_card("999999999")
    assert error_payload(exc.value)["error"] == "not_found"


# ------------------------------------------------ transport & block statuses --


@pytest.mark.req("R-PETROVICH-CONNECTOR.cdp-diy")
async def test_status_classification_separates_429_406_qrator_and_drift(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_cdp(monkeypatch, 429, "Too Many Requests")
    with pytest.raises(ToolError) as exc_429:
        await server.petrovich_search("цемент")
    assert error_payload(exc_429.value)["error"] == "rate_limited"

    stub_cdp(monkeypatch, 406, '{"state":{"code":10001,"title":"Session is not started"}}')
    with pytest.raises(ToolError) as exc_406:
        await server.petrovich_search("цемент")
    assert error_payload(exc_406.value)["error"] == "transport_down"

    stub_cdp(monkeypatch, 200, '<script src="/__qrator/qauth.js"></script>')
    with pytest.raises(ToolError) as exc_qr:
        await server.petrovich_search("цемент")
    assert error_payload(exc_qr.value)["error"] == "challenge_required"

    stub_cdp(monkeypatch, 200, "not-json")
    with pytest.raises(ToolError) as exc_drift:
        await server.petrovich_search("цемент")
    assert error_payload(exc_drift.value)["error"] == "parser_drift"


# --------------------------------------------------------- R-CACHE-VALIDATED --


@pytest.mark.req("R-CACHE-VALIDATED")
async def test_priceless_search_is_never_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    broken = copy.deepcopy(load_json("search_makita_live.json"))
    for prod in broken["data"]["products"]:
        prod["price"]["retail"] = 0
        prod["price"]["gold"] = 0

    calls = 0

    async def fake_fetch(api_url: str, label: str, ctx: Any = None) -> tuple[int, str]:
        nonlocal calls
        calls += 1
        if calls == 1:
            return 200, json.dumps(broken, ensure_ascii=False)
        return 200, load_text("search_makita_live.json")

    monkeypatch.setattr(server, "_cdp_fetch_json", fake_fetch)

    bad = await server.petrovich_search("шуруповерт makita", limit=5)
    assert bad.meta.healthy is False
    assert any("no_prices_on_page" in w for w in bad.meta.warnings)

    good = await server.petrovich_search("шуруповерт makita", limit=5)
    assert good.meta.healthy is True
    assert good.meta.cached is False
    assert calls == 2


# --------------------------------------------------- R-SELFCHECK-GATES-PRICE --


@pytest.mark.req("R-SELFCHECK-GATES-PRICE")
async def test_selfcheck_healthy_priceless_drift_and_inconclusive(monkeypatch: pytest.MonkeyPatch) -> None:
    async def healthy_fetch(api_url: str, label: str, ctx: Any = None) -> tuple[int, str]:
        if "/search-d?" in api_url:
            return 200, load_text("search_makita_live.json")
        return 200, load_text("card_makita_live.json")

    monkeypatch.setattr(server, "_cdp_fetch_json", healthy_fetch)
    ok = await server.petrovich_selfcheck()
    assert ok.status == "success"
    assert ok.checks["search"].state == "healthy"
    assert ok.checks["card"].state == "healthy"

    # Strip all prices from search -> must report drift_detected with no_prices
    stripped = copy.deepcopy(load_json("search_makita_live.json"))
    for prod in stripped["data"]["products"]:
        prod["price"]["retail"] = 0
        prod["price"]["gold"] = 0

    async def stripped_fetch(api_url: str, label: str, ctx: Any = None) -> tuple[int, str]:
        if "/search-d?" in api_url:
            return 200, json.dumps(stripped, ensure_ascii=False)
        return 200, load_text("card_makita_live.json")

    monkeypatch.setattr(server, "_cdp_fetch_json", stripped_fetch)
    drift = await server.petrovich_selfcheck()
    assert drift.status == "drift_detected"
    assert drift.checks["search"].state == "drift"
    assert drift.checks["search"].model_dump().get("reason") == "no_prices"

    # Qrator challenge -> inconclusive (never false drift)
    stub_cdp(monkeypatch, 200, '<script src="/__qrator/qauth.js"></script>')
    inc = await server.petrovich_selfcheck()
    assert inc.status == "inconclusive"
    assert inc.checks["search"].state == "inconclusive"


@pytest.mark.req("R-CACHE-VALIDATED")
async def test_priceless_card_is_never_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    broken = copy.deepcopy(load_json("card_makita_live.json"))
    broken["data"]["product"]["price"]["retail"] = 0
    broken["data"]["product"]["price"]["gold"] = 0
    calls = 0

    async def fake_fetch(api_url: str, label: str, ctx: Any = None) -> tuple[int, str]:
        nonlocal calls
        calls += 1
        if calls == 1:
            return 200, json.dumps(broken, ensure_ascii=False)
        return 200, load_text("card_makita_live.json")

    monkeypatch.setattr(server, "_cdp_fetch_json", fake_fetch)
    bad = await server.petrovich_card("612668")
    assert bad.meta.healthy is False

    good = await server.petrovich_card("612668")
    assert good.meta.healthy is True
    assert good.meta.cached is False
    assert calls == 2


@pytest.mark.req("R-PETROVICH-CONNECTOR.cdp-diy")
async def test_cdp_fetch_json_enforces_hosts_and_maps_nav_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    seen_hosts: list[Any] = []

    class FakePage:
        async def evaluate(self, js: str, arg: Any = None) -> str:
            return json.dumps({"status": 200, "body": '{"ok":true}'})

    @asynccontextmanager
    async def ok_open_page(url: str, *, allowed_hosts: Any, **kwargs: Any):
        seen_hosts.append(tuple(allowed_hosts))
        yield FakePage()

    monkeypatch.setattr(chrome_cdp, "open_page", ok_open_page)
    status, body = await server._cdp_fetch_json("https://api.petrovich.ru/catalog/v5/search-d?q=a", "petrovich_search")
    assert status == 200
    assert body == '{"ok":true}'
    assert seen_hosts == [server.ALLOWED_HOSTS]

    @asynccontextmanager
    async def nav_blocked_401(url: str, **kwargs: Any):
        raise chrome_cdp.NavBlocked(401, url)
        yield  # pragma: no cover

    monkeypatch.setattr(chrome_cdp, "open_page", nav_blocked_401)
    with pytest.raises(ToolError) as exc_qr:
        await server._cdp_fetch_json("https://api.petrovich.ru/catalog/v5/search-d?q=a", "petrovich_search")
    assert error_payload(exc_qr.value)["error"] == "challenge_required"

    @asynccontextmanager
    async def nav_blocked_429(url: str, **kwargs: Any):
        raise chrome_cdp.NavBlocked(429, url)
        yield  # pragma: no cover

    monkeypatch.setattr(chrome_cdp, "open_page", nav_blocked_429)
    with pytest.raises(ToolError) as exc_429:
        await server._cdp_fetch_json("https://api.petrovich.ru/catalog/v5/search-d?q=a", "petrovich_search")
    assert error_payload(exc_429.value)["error"] == "rate_limited"
    assert host_cooldowns().active("api.petrovich.ru") is not None
    host_cooldowns().clear("api.petrovich.ru")

    @asynccontextmanager
    async def nav_timeout(url: str, **kwargs: Any):
        raise TimeoutError("cdp timed out")
        yield  # pragma: no cover

    monkeypatch.setattr(chrome_cdp, "open_page", nav_timeout)
    with pytest.raises(ToolError) as exc_to:
        await server._cdp_fetch_json("https://api.petrovich.ru/catalog/v5/search-d?q=a", "petrovich_search")
    assert error_payload(exc_to.value)["error"] == "timeout"


@pytest.mark.req("R-PETROVICH-CONNECTOR.cdp-diy")
async def test_mcp_client_end_to_end_call(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_cdp(monkeypatch, 200, load_text("search_makita_live.json"))
    async with Client(server.mcp) as client:
        res = await client.call_tool("petrovich_search", {"query": "шуруповерт makita", "limit": 5})
    assert res.structured_content is not None
    assert res.structured_content["returned"] == 5
    assert res.structured_content["items"][0]["price_rub"] == 9590.0


@pytest.mark.req("R-PETROVICH-CONNECTOR.cdp-diy")
async def test_pacer_resets_consecutive_refusals_after_http_200(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_cdp(monkeypatch, 406, '{"state":{"code":10001,"title":"Session is not started"}}')
    with pytest.raises(ToolError):
        await server.petrovich_search("цемент")
    assert server._pacer.consecutive_refusals >= 1

    stub_cdp(monkeypatch, 200, load_text("search_makita_live.json"))
    res = await server.petrovich_search("шуруповерт makita", limit=5)
    assert res.meta.healthy is True
    assert server._pacer.consecutive_refusals == 0


@pytest.mark.req("R-CACHE-AND-FAULT-ISOLATION.cooldown-propagation")
async def test_429_records_host_cooldown_and_fast_fails_before_opening_chrome(monkeypatch: pytest.MonkeyPatch) -> None:
    open_calls = 0

    class Fake429Page:
        async def evaluate(self, js: str, arg: Any = None) -> str:
            return json.dumps({"status": 429, "body": "Too Many Requests", "retryAfter": "23"})

    @asynccontextmanager
    async def spy_open_page(url: str, **kwargs: Any):
        nonlocal open_calls
        open_calls += 1
        yield Fake429Page()

    monkeypatch.setattr(chrome_cdp, "open_page", spy_open_page)

    with pytest.raises(ToolError) as first_exc:
        await server.petrovich_search("цемент")
    first_payload = error_payload(first_exc.value)
    assert first_payload["error"] == "rate_limited"
    assert first_payload["retry_after_s"] == 23.0
    assert open_calls == 1
    assert host_cooldowns().active("api.petrovich.ru") is not None

    # Second call MUST fast-fail from host_cooldowns() WITHOUT opening Chrome again.
    with pytest.raises(ToolError) as second_exc:
        await server.petrovich_search("цемент")
    assert error_payload(second_exc.value)["error"] == "rate_limited"
    assert open_calls == 1


@pytest.mark.req("R-PETROVICH-CONNECTOR.cdp-diy")
def test_inpage_fetch_js_caps_utf8_bytes_not_utf16_length() -> None:
    assert "TextEncoder" in server._INPAGE_FETCH_JS
    assert "text.length > maxBytes" not in server._INPAGE_FETCH_JS
