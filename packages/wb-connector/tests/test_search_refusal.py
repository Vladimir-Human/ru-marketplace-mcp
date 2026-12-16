"""WB v9 API-only refusals stop at the refusing response, even if another route would succeed."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastmcp import Client
from mcp_core import pacing
from mcp_core.cache import TTLCache
from wb_connector import server

V9 = "/exactmatch/ru/common/v9/search"
SEARCH = (Path(__file__).parent / "fixtures" / "search_v9_live.json").read_bytes()
WALL = b"<html>Access denied</html>"


@pytest.fixture
def search_io(monkeypatch):
    """Replace only transport I/O; an unexpected extra HTTP call sees a convincing success."""
    replies = []
    hits = []

    def respond(transport, request):
        hits.append((transport, request.url.host, request.url.path))
        status, body = replies.pop(0) if replies else (200, SEARCH)
        if status == 0:
            raise OSError("synthetic connection failure")
        return httpx.Response(status, content=body)

    def curl_get(url, **kwargs):
        assert kwargs["stream"] and not kwargs["allow_redirects"]
        response = respond("curl", httpx.Request("GET", url))
        return SimpleNamespace(
            status_code=response.status_code,
            headers=response.headers,
            iter_content=lambda: iter([response.content]),
            close=response.close,
        )

    async def forbidden_dom(*args, **kwargs):
        pytest.fail("an API-only search must not open Chrome")

    monkeypatch.setenv("WB_API_MODE", "web")
    monkeypatch.setattr(
        server, "_settings", server._settings.model_copy(update={"transport": "api", "dom_fallback": False})
    )
    monkeypatch.setattr(pacing, "_SHARED_COOLDOWNS", pacing.HostCooldowns())
    monkeypatch.setattr(server, "_min_gap", 0)
    monkeypatch.setattr(server, "_pacer", pacing.Pacer(0))
    monkeypatch.setattr(server, "_cache", TTLCache(ttl_s=300, max_entries=16))
    monkeypatch.setattr(server.curl_requests, "get", curl_get)
    monkeypatch.setattr(server.dom_transport, "render", forbidden_dom)
    transport = httpx.MockTransport(lambda request: respond("httpx", request))
    monkeypatch.setattr(server, "_wb_client", lambda: httpx.AsyncClient(transport=transport, trust_env=False))
    return replies, hits


@pytest.mark.req("R-WB-DOM-FALLBACK")
@pytest.mark.parametrize("status,body", [(401, b""), (403, b""), (498, b""), (498, WALL), (200, WALL)])
@pytest.mark.parametrize("first", [None, 500, 0], ids=["initial", "after-500", "after-network"])
async def test_api_only_v9_refusal_stops_before_any_further_dispatch(search_io, status, body, first):
    """An explicit refusal outranks an earlier transient error and ends the search."""
    replies, hits = search_io
    expected = [("curl", "search.wb.ru", V9)]
    if first is not None:
        replies.append((first, b"server error"))
        expected.append(("httpx", "search.wb.ru", V9))
    replies.append((status, body))
    async with Client(server.mcp) as client:
        reply = await client.call_tool_mcp("wb_search", {"query": "test"})
    assert hits == expected
    assert reply.is_error
    error = json.loads(reply.content[0].text)
    assert error["error"] == "transport_down" and error["status_code"] == status
    assert error["provider"] == "wb" and "not falling back" in error["message"]
    assert server._pacer.consecutive_refusals == 1


@pytest.mark.req("R-WB-DOM-FALLBACK")
@pytest.mark.parametrize("status,body", [(200, SEARCH), (500, b"server error"), (500, b"<html>500</html>"), (0, b"")])
async def test_api_only_v9_ordinary_response_or_transient_recovers(search_io, status, body):
    replies, hits = search_io
    replies.append((status, body))
    async with Client(server.mcp) as client:
        reply = await client.call_tool_mcp("wb_search", {"query": "test"})
    assert not reply.is_error
    result = json.loads(reply.content[0].text)
    assert result["count"] == 3 and result["meta"]["healthy"]
    expected = [("curl", "search.wb.ru", V9)]
    if status != 200:
        expected.append(("httpx", "search.wb.ru", V9))
    assert hits == expected
    assert server._pacer.consecutive_refusals == 0


@pytest.mark.req("R-WB-DOM-FALLBACK")
async def test_api_only_v9_429_even_with_html_preserves_cooldown(search_io):
    replies, hits = search_io
    replies.append((429, WALL))
    async with Client(server.mcp) as client:
        reply = await client.call_tool_mcp("wb_search", {"query": "test"})
    assert hits == [("curl", "search.wb.ru", V9)]
    assert reply.is_error
    error = json.loads(reply.content[0].text)
    assert error["error"] == "rate_limited" and error["retry_after_s"] > 0


@pytest.mark.req("R-WB-DOM-FALLBACK")
@pytest.mark.parametrize(
    "status,body,state,reason",
    [
        (401, b"", "inconclusive", "transport_down"),
        (403, b"", "inconclusive", "transport_down"),
        (498, b"", "inconclusive", "transport_down"),
        (200, WALL, "inconclusive", "transport_down"),
        (429, WALL, "inconclusive", "rate_limited"),
        (200, b"not JSON", "drift", "parse_error"),
        (200, SEARCH, "healthy", None),
    ],
)
async def test_api_only_v9_selfcheck_distinguishes_refusal_from_drift(search_io, status, body, state, reason):
    """The CLI v9 probe reads the same endpoint once; a wall is not a changed JSON schema."""
    from wb_connector import selfcheck

    replies, hits = search_io
    replies.append((status, body))
    checks = {}
    await selfcheck._probe_search_v9(checks, False, "test")
    assert hits == [("curl", "search.wb.ru", V9)]
    result = checks["search_v9"]
    assert (result["state"], result.get("reason")) == (state, reason)
    if body == WALL:
        assert "Access denied" not in str(result)


@pytest.mark.req("R-WB-DOM-FALLBACK", "R-ERRORS")
async def test_498_reaches_pacer_and_legacy_fallback_stops(search_io, monkeypatch):
    """HTTP 498 counts as a pacer refusal everywhere and stops legacy fallback paths."""
    replies, _hits = search_io
    monkeypatch.setattr(server._settings, "dom_fallback", True)
    replies.append((498, b""))
    replies.append((498, b""))
    async with server._wb_client() as client:
        status, _, _ = await server._safe_get_text(client, "https://card.wb.ru/cards/v4/detail?nm=1")
    assert status == 498
    assert server._pacer.consecutive_refusals == 1

    replies.clear()
    replies.append((498, b""))
    with pytest.raises(server.ToolError) as sg_err:
        await server._search_via_search_goods("test", server.WB_DEFAULT_DEST, 1, None)
    assert "refused (HTTP 498)" in str(sg_err.value)

    replies.clear()
    replies.append((200, b"[5535522]"))
    replies.append((498, b""))
    replies.append((498, b""))
    with pytest.raises(server.ToolError) as card_err:
        await server._search_via_search_goods("test", server.WB_DEFAULT_DEST, 1, None)
    assert "refused (HTTP 498)" in str(card_err.value)


@pytest.mark.req("R-WB-DOM-FALLBACK", "R-DRIFT", "R-ERRORS")
@pytest.mark.parametrize("probe", ["search_v9", "card", "search_goods", "reviews", "root_basket"])
async def test_default_dom_fallback_selfcheck_classifies_html_wall_as_inconclusive(search_io, monkeypatch, probe):
    """Under default WB_DOM_FALLBACK=1, an HTTP 200 Angie HTML wall must stay inconclusive, not drift."""
    from wb_connector import selfcheck

    replies, _hits = search_io
    monkeypatch.setattr(server._settings, "dom_fallback", True)
    replies.extend([(200, WALL), (200, WALL), (200, WALL)])
    checks = {}
    if probe == "search_v9":
        await selfcheck._probe_search_v9(checks, False, "test")
    elif probe == "card":
        await selfcheck._probe_card(checks, False)
    elif probe == "search_goods":
        await selfcheck._probe_search_goods(checks, False)
    elif probe == "reviews":
        await selfcheck._probe_reviews(checks)
    else:
        await selfcheck._probe_root_basket(checks, server._SELFCHECK_NM)
    result = checks[probe]
    assert (result["state"], result.get("reason")) == ("inconclusive", "transport_down")
    if probe == "root_basket":
        assert "HTML wall" in " ".join(result.get("notes", []))
    assert "Access denied" not in str(result)


@pytest.mark.req("R-LIVE-BUDGET", "R-TRANSPORT")
async def test_impersonated_get_closes_stream_and_reraises_budget_exhausted(search_io, monkeypatch):
    """Streamed curl_cffi responses close on all paths; BudgetExhausted never triggers a second HTTP call."""
    import sys

    _replies, hits = search_io
    closed = []

    def make_resp(chunks):
        return SimpleNamespace(
            status_code=200,
            headers={"content-type": "application/json"},
            iter_content=lambda: iter(chunks),
            close=lambda: closed.append(True),
        )

    monkeypatch.setattr(server.curl_requests, "get", lambda url, **kw: make_resp([b'{"ok":true}']))
    st, text, err = await server._impersonated_get_text("https://card.wb.ru/cards/v4/detail?nm=1")
    assert (st, text, err) == (200, '{"ok":true}', None)
    assert len(closed) == 1

    monkeypatch.setattr(server, "MAX_BODY_BYTES", 4)
    monkeypatch.setattr(server.curl_requests, "get", lambda url, **kw: make_resp([b"12345"]))
    st, text, err = await server._impersonated_get_text("https://card.wb.ru/cards/v4/detail?nm=1")
    assert err and "exceeded" in err
    assert len(closed) == 2

    class _FakeBudgetExhausted(RuntimeError):
        pass

    monkeypatch.setitem(sys.modules, "live_budget", SimpleNamespace(BudgetExhausted=_FakeBudgetExhausted))
    monkeypatch.setattr(server._settings, "dom_fallback", True)

    def raise_budget(url, **kw):
        hits.append(("curl", "card.wb.ru", "/cards/v4/detail"))
        raise _FakeBudgetExhausted("cap hit")

    monkeypatch.setattr(server.curl_requests, "get", raise_budget)
    hits.clear()
    async with server._wb_client() as client:
        with pytest.raises(_FakeBudgetExhausted):
            await server._safe_get_text(client, "https://card.wb.ru/cards/v4/detail?nm=2")
    assert hits == [("curl", "card.wb.ru", "/cards/v4/detail")]


@pytest.mark.req("R-WB-CARD-COOLDOWN", "R-ERRORS", "R-DRIFT")
async def test_wb_card_wall_status_questions_cooldown_and_v9_drift_precedence(search_io, monkeypatch):
    """wb_card keeps status_code on walls, wb_questions honours Retry-After, v9 drift beats fallback refusal."""
    replies, _hits = search_io
    replies.extend([(200, WALL), (200, WALL)])
    async with Client(server.mcp) as client:
        card_reply = await client.call_tool_mcp("wb_card", {"nm_ids": [5535522]})
    assert card_reply.is_error
    card_err = json.loads(card_reply.content[0].text)
    assert card_err["error"] == "transport_down" and card_err.get("status_code") == 200

    # wb_questions 429 with explicit Retry-After: 75 must report remaining ~75s, not hardcoded 30s.
    def questions_429(request):
        return httpx.Response(429, headers={"Retry-After": "75"})

    monkeypatch.setattr(
        server,
        "_wb_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(questions_429), trust_env=False),
    )
    async with Client(server.mcp) as client:
        q_reply = await client.call_tool_mcp("wb_questions", {"imt_id": 1002173489})
    assert q_reply.is_error
    q_err = json.loads(q_reply.content[0].text)
    assert q_err["error"] == "rate_limited" and 70.0 < q_err["retry_after_s"] <= 75.0

    # v9 ParserDriftError must not be masked by a legacy search-goods 403 refusal.
    async def fake_v9_and_sg(client, url):
        if "search.wb.ru" in url:
            return 200, "not-json", None
        return 403, "", None

    monkeypatch.setattr(server, "_safe_get_text", fake_v9_and_sg)
    async with Client(server.mcp) as client:
        s_reply = await client.call_tool_mcp("wb_search", {"query": "drift-check"})
    assert s_reply.is_error
    assert json.loads(s_reply.content[0].text)["error"] == "parser_drift"
