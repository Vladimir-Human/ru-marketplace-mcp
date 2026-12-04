"""Offline server, cooldown, cache, OOS and selfcheck tests for Playerok.com."""

from __future__ import annotations

import copy
import json
import pathlib
from typing import Any

import httpx
import pytest
from fastmcp.exceptions import ToolError
from mcp_core.output_schema import registered_tools
from mcp_core.pacing import host_cooldowns
from playerok_connector import server

FIXTURES = pathlib.Path(__file__).resolve().parent / "fixtures"
_SLUG = "2093788ce896-minecraft-java-bedrock-licenziya-polnyy-dostup-pochta"


def _fixture_text(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


@pytest.mark.req("R-PLAYEROK-CONNECTOR.search-and-clarity")
@pytest.mark.asyncio
async def test_playerok_search_success_empty_and_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    async def fake_raw(url: str, **kwargs: Any) -> tuple[int, str, dict[str, str]]:
        nonlocal calls
        calls += 1
        q = kwargs["json_body"]["filter"]["searchQuery"]
        if q == "empty":
            return 200, _fixture_text("search_empty_live.json"), {}
        return 200, _fixture_text("search_minecraft_live.json"), {}

    monkeypatch.setattr(server, "_request_raw", fake_raw)

    resp = await server.playerok_search(query="Minecraft", sort="price_asc", limit=10)
    assert resp.meta.healthy is True
    assert resp.count == 4
    assert resp.items[0].price_rub == 779.0
    assert calls == 1

    # Second identical search hits TTL cache.
    resp2 = await server.playerok_search(query="Minecraft", sort="price_asc", limit=10)
    assert resp2.count == 4
    assert calls == 1

    empty = await server.playerok_search(query="empty")
    assert empty.count == 0
    assert empty.meta.healthy is True
    assert any(w.startswith("info:no_results") for w in empty.meta.warnings)

    # Warnings must be computed on trimmed items[:limit], not dropped tail items.
    payload_tail_bad = copy.deepcopy(json.loads(_fixture_text("search_minecraft_live.json")))
    for tail_it in payload_tail_bad["items"][1:]:
        tail_it["name"] = ""
        tail_it["price"] = None

    async def fake_tail_bad(url: str, **kwargs: Any) -> tuple[int, str, dict[str, str]]:
        return 200, json.dumps(payload_tail_bad, ensure_ascii=False), {}

    monkeypatch.setattr(server, "_request_raw", fake_tail_bad)
    trimmed_resp = await server.playerok_search(query="Minecraft-trimmed", limit=1)
    assert trimmed_resp.count == 1
    assert trimmed_resp.meta.healthy is True
    assert trimmed_resp.meta.warnings == []


@pytest.mark.req("R-PLAYEROK-CONNECTOR.hosts-card-id-and-oos")
@pytest.mark.asyncio
async def test_playerok_search_all_oos_stays_healthy_with_info(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = copy.deepcopy(json.loads(_fixture_text("search_minecraft_live.json")))
    for it in payload["items"]:
        it["status"] = "SOLD"
        it["price"] = None
        it["rawPrice"] = 999

    async def fake_raw(url: str, **kwargs: Any) -> tuple[int, str, dict[str, str]]:
        return 200, json.dumps(payload, ensure_ascii=False), {}

    monkeypatch.setattr(server, "_request_raw", fake_raw)
    resp = await server.playerok_search(query="Minecraft")
    assert resp.count == 4
    assert all(it.in_stock is False and it.old_price_rub is None for it in resp.items)
    assert resp.meta.healthy is True
    assert any("info: all_out_of_stock" in w for w in resp.meta.warnings)


@pytest.mark.req("R-PLAYEROK-CONNECTOR.hosts-card-id-and-oos")
@pytest.mark.asyncio
async def test_playerok_card_mismatch_not_cached_not_found_and_api_host_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0

    async def fake_raw(url: str, **kwargs: Any) -> tuple[int, str, dict[str, str]]:
        nonlocal calls
        calls += 1
        return 200, _fixture_text("card_minecraft_live.json"), {}

    monkeypatch.setattr(server, "_request_raw", fake_raw)
    with pytest.raises(ToolError, match="parser_drift"):
        await server.playerok_card("wrong-slug-123456")
    with pytest.raises(ToolError, match="parser_drift"):
        await server.playerok_card("wrong-slug-123456")
    assert calls == 2

    # Fetch-only API host strictly rejected on user input.
    with pytest.raises(ToolError, match="bad_request"):
        await server.playerok_card(f"https://api.playerok.com/products/{_SLUG}")

    # GraphQL NOT_FOUND maps to NotFoundError.
    async def fake_nf(url: str, **kwargs: Any) -> tuple[int, str, dict[str, str]]:
        return (
            200,
            json.dumps(
                {
                    "errors": [{"message": "not found", "extensions": {"code": "NOT_FOUND", "statusCode": 404}}],
                    "data": None,
                }
            ),
            {},
        )

    monkeypatch.setattr(server, "_request_raw", fake_nf)
    with pytest.raises(ToolError, match="not_found"):
        await server.playerok_card(_SLUG)


@pytest.mark.req("R-PLAYEROK-CONNECTOR.transport-cache-selfcheck")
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

    responses: list[FakeResponse] = [FakeResponse(429, "Too Many Requests", {"Retry-After": "40"})]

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

    with pytest.raises(ToolError, match="rate_limited"):
        await server.playerok_search(query="Minecraft")
    assert sent == 1
    assert server._pacer.consecutive_refusals == 1
    active = host_cooldowns().active("api.playerok.com")
    assert active is not None and 35.0 <= active.remaining_s <= 40.0

    # Fast-fails during cooldown without network I/O.
    with pytest.raises(ToolError, match="rate_limited"):
        await server.playerok_search(query="Minecraft")
    assert sent == 1

    # Default 30s cooldown when Retry-After is absent.
    host_cooldowns().reset()
    responses.append(FakeResponse(429, "Too Many Requests", {}))
    with pytest.raises(ToolError, match="rate_limited"):
        await server.playerok_search(query="Minecraft")
    active_def = host_cooldowns().active("api.playerok.com")
    assert active_def is not None and 25.0 <= active_def.remaining_s <= 30.0

    # Valid 200 resets pacer refusals and clears cooldown.
    host_cooldowns().reset()
    responses.append(FakeResponse(200, _fixture_text("search_minecraft_live.json"), {}))
    ok = await server.playerok_search(query="Minecraft")
    assert ok.meta.healthy is True
    assert server._pacer.consecutive_refusals == 0
    assert host_cooldowns().active("api.playerok.com") is None


@pytest.mark.req("R-PLAYEROK-CONNECTOR.transport-cache-selfcheck")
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
        await server.playerok_search(query="Minecraft")


@pytest.mark.req("R-PLAYEROK-CONNECTOR.transport-cache-selfcheck")
@pytest.mark.asyncio
async def test_selfcheck_is_cli_only_uncached_and_price_gated(monkeypatch: pytest.MonkeyPatch) -> None:
    assert "playerok_selfcheck" not in {t.name for t in registered_tools(server.mcp)}
    server._cache.set(("card", "slug", _SLUG), "poisoned-cache")
    seen_urls: list[str] = []

    async def fake_raw(url: str, **kwargs: Any) -> tuple[int, str, dict[str, str]]:
        seen_urls.append(url)
        if "graphql" in url:
            return 200, _fixture_text("card_minecraft_live.json"), {}
        return 200, _fixture_text("search_minecraft_live.json"), {}

    monkeypatch.setattr(server, "_request_raw", fake_raw)
    res = await server.playerok_selfcheck()
    assert res.status == "success"
    assert res.checks["search"].state == "healthy"
    assert res.checks["card"].state == "healthy"
    assert len(seen_urls) == 2

    # Zero-price search triggers R.price_gate -> drift_detected!
    priceless = copy.deepcopy(json.loads(_fixture_text("search_minecraft_live.json")))
    for it in priceless["items"]:
        it["price"] = 0

    async def fake_priceless(url: str, **kwargs: Any) -> tuple[int, str, dict[str, str]]:
        return 200, json.dumps(priceless, ensure_ascii=False), {}

    monkeypatch.setattr(server, "_request_raw", fake_priceless)
    drift = await server.playerok_selfcheck()
    assert drift.status == "drift_detected"
    assert drift.checks["search"].reason == "no_prices"
