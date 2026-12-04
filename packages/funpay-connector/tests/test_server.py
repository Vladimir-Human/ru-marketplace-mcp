"""Offline server, cooldown, cache, OOS and selfcheck tests for FunPay.com."""

from __future__ import annotations

import json
import pathlib
from typing import Any

import httpx
import pytest
from fastmcp.exceptions import ToolError
from funpay_connector import server
from mcp_core.output_schema import registered_tools
from mcp_core.pacing import host_cooldowns

FIXTURES = pathlib.Path(__file__).resolve().parent / "fixtures"


def _fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


@pytest.mark.req("R-FUNPAY-CONNECTOR.games-and-lots")
@pytest.mark.asyncio
async def test_funpay_search_promo_filter_to_section_and_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str]] = []

    async def fake_raw(method: str, url: str, **kwargs: Any) -> tuple[int, str, dict[str, str]]:
        calls.append((method, url))
        if "promoFilter" in url:
            return 200, _fixture("promo_filter_steam.json"), {}
        return 200, _fixture("lots_steam_keys.html"), {}

    monkeypatch.setattr(server, "_request_raw", fake_raw)

    resp = await server.funpay_search(query="Steam ключи", limit=10)
    assert resp.meta.healthy is True
    assert resp.resolved_game == "Steam"
    assert resp.resolved_category == "Ключи"
    assert resp.resolved_section_id == 1008
    assert resp.count == 4
    assert len(resp.matched_games) == 4
    assert len(calls) == 2

    # Second identical call hits TTL cache (zero extra upstream requests).
    resp2 = await server.funpay_search(query="Steam ключи", limit=10)
    assert resp2.count == 4
    assert len(calls) == 2


@pytest.mark.req("R-FUNPAY-CONNECTOR.games-and-lots")
@pytest.mark.asyncio
async def test_funpay_search_honest_empty_and_chips_unit_note(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_empty(method: str, url: str, **kwargs: Any) -> tuple[int, str, dict[str, str]]:
        return 200, json.dumps({"html": ""}), {}

    monkeypatch.setattr(server, "_request_raw", fake_empty)
    empty = await server.funpay_search(query="nonexistentgame999")
    assert empty.count == 0
    assert empty.items == []
    assert empty.meta.healthy is True
    assert any(w.startswith("info:no_results") for w in empty.meta.warnings)

    async def fake_chips(method: str, url: str, **kwargs: Any) -> tuple[int, str, dict[str, str]]:
        return 200, _fixture("chips_aion.html"), {}

    monkeypatch.setattr(server, "_request_raw", fake_chips)
    chips_resp = await server.funpay_search(section_id=6, section_type="chips")
    assert chips_resp.meta.healthy is True
    assert chips_resp.count == 3
    assert chips_resp.items[0].unit_label == "1кк"
    assert any("per_unit_currency" in w for w in chips_resp.meta.warnings)


@pytest.mark.req("R-FUNPAY-CONNECTOR.hosts-card-id-and-oos")
@pytest.mark.asyncio
async def test_funpay_search_all_oos_stays_healthy_with_info(monkeypatch: pytest.MonkeyPatch) -> None:
    oos_html = (
        _fixture("chips_aion.html")
        .replace(">4000 ", ">0 ")
        .replace(">9 008 557 ", ">0 ")
        .replace(">4 434 ", ">0 ")
        .replace(">1 000 ", ">0 ")
    )
    # Zero out every tc-amount value cleanly to simulate an all-OOS section.
    import re

    oos_html = re.sub(r'(<div class="tc-amount"[^>]*>)(.*?)(</div>)', r"\1 0 кк \3", oos_html, flags=re.S)
    oos_html = re.sub(
        r'(<div class="tc-price"[^>]*>)(.*?)(</div>\s*</a>)', r"\1 <div>0 ₽</div> \3", oos_html, flags=re.S
    )

    async def fake_raw(method: str, url: str, **kwargs: Any) -> tuple[int, str, dict[str, str]]:
        return 200, oos_html, {}

    monkeypatch.setattr(server, "_request_raw", fake_raw)
    resp = await server.funpay_search(section_id=6, section_type="chips")
    assert resp.count == 3
    assert all(it.in_stock is False for it in resp.items)
    assert resp.meta.healthy is True
    assert any("info: all_out_of_stock" in w for w in resp.meta.warnings)


@pytest.mark.req("R-FUNPAY-CONNECTOR.hosts-card-id-and-oos")
@pytest.mark.asyncio
async def test_funpay_card_id_mismatch_raises_drift_and_not_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    async def fake_raw(method: str, url: str, **kwargs: Any) -> tuple[int, str, dict[str, str]]:
        nonlocal calls
        calls += 1
        # Returns offer 82796224 even though caller asked for 99999999.
        return 200, _fixture("card_steam_key_auto.html"), {}

    monkeypatch.setattr(server, "_request_raw", fake_raw)
    with pytest.raises(ToolError, match="parser_drift"):
        await server.funpay_card("99999999")
    with pytest.raises(ToolError, match="parser_drift"):
        await server.funpay_card("99999999")
    assert calls == 2

    with pytest.raises(ToolError, match="bad_request"):
        await server.funpay_card("https://sfunpay.com/lots/offer?id=82796224")


@pytest.mark.req("R-FUNPAY-CONNECTOR.transport-cache-selfcheck")
@pytest.mark.asyncio
async def test_429_records_cooldown_no_retry_and_200_clears(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "_min_gap", 0.0)
    sent = 0

    class FakeResponse:
        def __init__(self, status_code: int, body: str, headers: dict[str, str] | None = None) -> None:
            self.status_code = status_code
            self._body = body.encode("utf-8")
            self.headers = headers or {}
            self.encoding = "utf-8"

        async def aiter_bytes(self):
            yield self._body

        async def aclose(self) -> None:
            return None

    responses: list[FakeResponse] = [
        FakeResponse(429, "Too Many Requests", {"Retry-After": "45"}),
    ]

    class FakeClient:
        async def __aenter__(self) -> FakeClient:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        def build_request(self, method: str, url: str, **kwargs: Any) -> tuple[str, str]:
            return (method, url)

        async def send(self, req: Any, stream: bool = True) -> FakeResponse:
            nonlocal sent
            sent += 1
            return responses.pop(0)

    monkeypatch.setattr(server, "build_client", lambda **kw: FakeClient())

    # First 429 must NOT retry and must record Retry-After cooldown (45s).
    with pytest.raises(ToolError, match="rate_limited"):
        await server.funpay_card("82796224")
    assert sent == 1
    assert server._pacer.consecutive_refusals == 1
    active = host_cooldowns().active("funpay.com")
    assert active is not None and 40.0 <= active.remaining_s <= 45.0

    # Subsequent call during cooldown fast-fails WITHOUT hitting the network!
    with pytest.raises(ToolError, match="rate_limited"):
        await server.funpay_card("82796224")
    assert sent == 1

    # Default 30s cooldown when Retry-After is absent.
    host_cooldowns().reset()
    responses.append(FakeResponse(429, "Too Many Requests", {}))
    with pytest.raises(ToolError, match="rate_limited"):
        await server.funpay_card("82796224")
    active_default = host_cooldowns().active("funpay.com")
    assert active_default is not None and 25.0 <= active_default.remaining_s <= 30.0

    # Once cooldown clears, a valid 200 resets pacer refusals and clears cooldown.
    host_cooldowns().reset()
    responses.append(FakeResponse(200, _fixture("card_steam_key_auto.html"), {}))
    card = await server.funpay_card("82796224")
    assert card.meta.healthy is True
    assert server._pacer.consecutive_refusals == 0
    assert host_cooldowns().active("funpay.com") is None


@pytest.mark.req("R-FUNPAY-CONNECTOR.transport-cache-selfcheck")
@pytest.mark.asyncio
async def test_timeout_maps_to_upstream_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "_min_gap", 0.0)
    monkeypatch.setattr(server._settings, "net_retries", 0)

    class TimeoutClient:
        async def __aenter__(self) -> TimeoutClient:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        def build_request(self, method: str, url: str, **kwargs: Any) -> tuple[str, str]:
            return (method, url)

        async def send(self, req: Any, stream: bool = True) -> Any:
            raise httpx.ReadTimeout("timed out")

    monkeypatch.setattr(server, "build_client", lambda **kw: TimeoutClient())
    with pytest.raises(ToolError, match="timeout"):
        await server.funpay_card("82796224")


@pytest.mark.req("R-FUNPAY-CONNECTOR.transport-cache-selfcheck")
@pytest.mark.asyncio
async def test_selfcheck_is_cli_only_uncached_and_price_gated(monkeypatch: pytest.MonkeyPatch) -> None:
    assert "funpay_selfcheck" not in {t.name for t in registered_tools(server.mcp)}

    # Populate cache first to prove selfcheck bypasses _cache.
    server._cache.set(("card", "lots", "82796224"), "poisoned-cache-entry")
    seen_urls: list[str] = []

    async def fake_raw(method: str, url: str, **kwargs: Any) -> tuple[int, str, dict[str, str]]:
        seen_urls.append(url)
        if "promoFilter" in url:
            return 200, _fixture("promo_filter_steam.json"), {}
        if "/lots/offer" in url:
            return 200, _fixture("card_steam_key_auto.html"), {}
        return 200, _fixture("lots_steam_keys.html"), {}

    monkeypatch.setattr(server, "_request_raw", fake_raw)
    res = await server.funpay_selfcheck()
    assert res.status == "success"
    assert res.checks["search"].state == "healthy"
    assert res.checks["card"].state == "healthy"
    assert len(seen_urls) == 3

    # Priceless search triggers R.price_gate -> drift_detected!
    priceless = _fixture("lots_steam_keys.html").replace("₽", "UNKNOWN_CUR")

    async def fake_priceless(method: str, url: str, **kwargs: Any) -> tuple[int, str, dict[str, str]]:
        if "promoFilter" in url:
            return 200, _fixture("promo_filter_steam.json"), {}
        return 200, priceless, {}

    monkeypatch.setattr(server, "_request_raw", fake_priceless)
    drift_res = await server.funpay_selfcheck()
    assert drift_res.status == "drift_detected"
    assert drift_res.checks["search"].reason == "no_prices"
