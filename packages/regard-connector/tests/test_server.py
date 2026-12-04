"""Offline tool, transport-classification, cache, selfcheck and schema tests for Regard.

Transport fakes sit strictly at the HTTP seam (``_post_text_with_retries`` and
``get_text_with_retries``), so every test executes the real JSON decoding, real
``parser.py`` normalization, real resilience validators, and real TTL cache.
"""

from __future__ import annotations

import copy
import json
import re
import tomllib
import warnings
from pathlib import Path
from typing import Any

import httpx
import mcp_core
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from fastmcp.tools import Tool
from mcp.shared.exceptions import MCPDeprecationWarning
from mcp_core.errors import RateLimitedError
from mcp_core.output_schema import registered_tools
from mcp_core.pacing import host_cooldowns
from mcp_core.sources import MARKETPLACE_PRICE_WORDING
from mcp_core.transport.http_tier import BodyTooLargeError
from regard_connector import server

FIXTURES = Path(__file__).parent / "fixtures"
REPO_ROOT = Path(__file__).resolve().parents[3]


def load_text(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def load_json(name: str) -> Any:
    return json.loads(load_text(name))


def error_payload(err: ToolError) -> dict[str, Any]:
    return json.loads(str(err))


@pytest.fixture(autouse=True)
def clear_cache_and_gap(monkeypatch: pytest.MonkeyPatch):
    server._cache.clear()
    host_cooldowns().reset()
    monkeypatch.setattr(server._limiter, "min_gap_s", 0.0)
    yield
    server._cache.clear()
    host_cooldowns().reset()


def stub_post(
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    body: str,
    *,
    retry_after: float | None = None,
    captured: list[dict[str, Any]] | None = None,
) -> None:
    async def fake_post(
        client: Any, url: str, *, payload: dict[str, Any], **kwargs: Any
    ) -> tuple[int, str, float | None]:
        if captured is not None:
            captured.append({"url": url, "payload": payload})
        return status, body, retry_after

    monkeypatch.setattr(server, "_post_text_with_retries", fake_post)


def stub_get(
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    body: str,
    *,
    captured: list[str] | None = None,
) -> None:
    async def fake_get(client: Any, url: str, **kwargs: Any) -> tuple[int, str]:
        if captured is not None:
            captured.append(url)
        return status, body

    monkeypatch.setattr(server, "get_text_with_retries", fake_get)


# ----------------------------------------------------------- contract / wire --


@pytest.mark.req("R-REGARD-CONNECTOR")
def test_version_matches_pyproject() -> None:
    pyproject = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["version"] == server.SERVER_VERSION == mcp_core.__version__


@pytest.mark.req("R-REGARD-CONNECTOR")
async def test_mcp_surface_annotations_descriptions_and_schemas() -> None:
    async with Client(server.mcp) as client:
        tools = await client.list_tools()

    names = {tool.name for tool in tools}
    assert names == {"regard_search", "regard_card"}
    assert "regard_selfcheck" not in names

    for tool in tools:
        assert isinstance(tool.title, str) and tool.title.strip()
        assert tool.annotations is not None
        assert tool.annotations.title is None
        assert tool.annotations.readOnlyHint is True
        assert tool.annotations.destructiveHint is False
        assert tool.annotations.idempotentHint is True
        assert tool.annotations.openWorldHint is True

        desc = tool.description or ""
        assert 20 <= len(desc) <= 1600
        assert f"Full field list and error codes: `guide://regard/{tool.name}`." in desc
        assert "## Return Format" not in desc
        assert "## Error Format" not in desc

        for param, schema in (tool.inputSchema.get("properties") or {}).items():
            assert isinstance(schema.get("description"), str) and schema["description"].strip(), f"{tool.name}.{param}"

    # Verify shared discount wording and absence of personal-data field names on original schemas.
    sensitive = re.compile(
        r"user|author|name|phone|e_?mail|contact|reviewer|owner|^(?:seller|vendor|merchant|shop|agent|publisher)$|(?:^|_)inn$",
        re.IGNORECASE,
    )
    checked_discount = 0

    def walk(node: Any) -> None:
        nonlocal checked_discount
        if isinstance(node, dict):
            props = node.get("properties")
            if isinstance(props, dict):
                for prop_name, prop_schema in props.items():
                    assert not sensitive.search(prop_name), f"sensitive field name in output schema: {prop_name}"
                    if prop_name in ("old_price_rub", "discount_percent"):
                        checked_discount += 1
                        assert MARKETPLACE_PRICE_WORDING in prop_schema.get("description", "")
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    for tool in registered_tools(server.mcp):
        walk(Tool.from_function(tool.fn).output_schema)
    assert checked_discount >= 4


@pytest.mark.req("R-REGARD-CONNECTOR")
async def test_fixture_search_emits_no_mcp_logging_deprecation(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_post(monkeypatch, 200, load_text("search_ryzen_live.json"))
    monkeypatch.setattr(server.mcp, "client_log_level", "debug")
    with warnings.catch_warnings():
        warnings.simplefilter("error", MCPDeprecationWarning)
        async with Client(server.mcp) as client:
            for _ in range(2):
                reply = await client.call_tool("regard_search", {"query": "Ryzen 7 9700X"})
                assert reply.structured_content is not None
                assert reply.structured_content["items"][0]["price_rub"] == 23990.0


@pytest.mark.req("R-REGARD-CONNECTOR")
def test_skills_parity_and_byte_identity() -> None:
    primary = REPO_ROOT / "skills" / "regard-connector" / "SKILL.md"
    mirror = REPO_ROOT / "dsh" / "skills" / "regard-connector" / "SKILL.md"
    assert primary.is_file() and mirror.is_file()
    raw_primary = primary.read_bytes()
    assert raw_primary == mirror.read_bytes(), "skills/ and dsh/skills/ must be byte-for-byte identical"

    text = raw_primary.decode("utf-8")
    assert "never 0" in text.lower().replace("`", "")
    assert "RU_MARKETPLACE_MCP_FULL=1" in text
    assert "regard_search" in text and "regard_card" in text and "regard_selfcheck" in text
    mentioned = set(re.findall(r"\bregard_[a-z0-9_]+\b", text))
    assert mentioned <= {"regard_search", "regard_card", "regard_selfcheck"}


# ------------------------------------------------------------------ search ----


@pytest.mark.req("R-REGARD-CONNECTOR")
async def test_search_returns_parsed_products_and_builds_request(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[dict[str, Any]] = []
    stub_post(monkeypatch, 200, load_text("search_i5_cost_live.json"), captured=seen)

    res = await server.regard_search(query="Intel Core i5-14600K", page=2, limit=10, sort="price_asc")

    assert res.returned == 2
    assert res.total_available == 2
    assert res.has_next_page is False
    assert res.meta.healthy is True
    assert res.meta.cached is False
    assert [i.price_rub for i in res.items] == [21700.0, 22830.0]
    assert seen[0]["url"] == server.SEARCH_ENDPOINT
    assert seen[0]["payload"] == {
        "start": 10,
        "length": 10,
        "scope": {"search": "Intel Core i5-14600K", "orderByCost": "asc"},
    }


@pytest.mark.req("R-REGARD-CONNECTOR")
async def test_search_include_out_of_stock_sets_show_hidden(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[dict[str, Any]] = []
    stub_post(monkeypatch, 200, load_text("search_ryzen_live.json"), captured=seen)

    await server.regard_search(query="Ryzen 7 9700X", include_out_of_stock=True)
    assert seen[0]["payload"]["scope"]["showHidden"] is True


@pytest.mark.req("R-REGARD-CONNECTOR")
async def test_search_discount_fixture_reports_promo_and_null_rating(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_post(monkeypatch, 200, load_text("search_discount_live.json"))

    res = await server.regard_search(query="B760M GAMING WIFI6E")

    assert res.meta.healthy is True
    assert res.items[1].product_id == "1066134"
    assert res.items[1].price_rub == 11871.0
    assert res.items[1].old_price_rub == 13190.0
    assert res.items[1].discount_percent == 10
    assert res.items[1].rating is None


@pytest.mark.req("R-REGARD-CONNECTOR")
async def test_search_honest_empty_is_healthy_with_info_note(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_post(monkeypatch, 200, load_text("search_empty_live.json"))

    res = await server.regard_search(query="zzzznonexistent98765")

    assert res.returned == 0
    assert res.total_available == 0
    assert res.meta.healthy is True
    assert any(w.startswith("info:no_results:") for w in res.meta.warnings)


@pytest.mark.req("R-REGARD-CONNECTOR")
async def test_search_rejects_short_whitespace_query(monkeypatch: pytest.MonkeyPatch) -> None:
    called: list[dict[str, Any]] = []
    stub_post(monkeypatch, 200, load_text("search_ryzen_live.json"), captured=called)

    with pytest.raises(ToolError) as exc:
        await server.regard_search(query=" a ")

    assert error_payload(exc.value)["error"] == "bad_request"
    assert called == []


# -------------------------------------------------------------------- card ----


@pytest.mark.req("R-REGARD-CONNECTOR")
async def test_card_reads_in_stock_product_from_url(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []
    stub_get(monkeypatch, 200, load_text("card_ryzen_live.json"), captured=seen)

    card = await server.regard_card(
        product_id_or_url="https://www.regard.ru/product/702624/processor-amd-ryzen-7-9700x-oem"
    )

    assert seen == ["https://www.regard.ru/api/site/goods/702624"]
    assert card.product_id == "702624"
    assert card.brand == "AMD"
    assert card.mpn == "100-000001404"
    assert card.price_rub == 23990.0
    assert card.in_stock is True
    assert card.meta.healthy is True
    assert len(card.specs) > 10


@pytest.mark.req("R-REGARD-CONNECTOR")
async def test_card_http_410_out_of_stock_returns_null_price(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_get(monkeypatch, 410, load_text("card_out_of_stock_live.json"))

    card = await server.regard_card(product_id_or_url="705214")

    assert card.product_id == "705214"
    assert card.in_stock is False
    assert card.price_rub is None
    assert card.old_price_rub is None
    assert card.meta.healthy is True
    assert any(w.startswith("info:out_of_stock:") for w in card.meta.warnings)


@pytest.mark.req("R-REGARD-CONNECTOR")
async def test_card_http_410_nonexistent_raises_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_get(monkeypatch, 410, load_text("card_not_found_live.json"))

    with pytest.raises(ToolError) as exc:
        await server.regard_card(product_id_or_url="999999999")

    err = error_payload(exc.value)
    assert err["error"] == "not_found"
    assert err["retryable"] is False


@pytest.mark.req("R-REGARD-CONNECTOR")
@pytest.mark.parametrize(
    "hostile",
    [
        "https://example.com/product/702624/",
        "https://www.regard.ru@example.com/product/702624/",
        "https://www.regard.ru.evil.com/product/702624/",
        "http://127.0.0.1:9222/json/version",
        "file:///product/702624/",
        "//example.com/product/702624/",
        "702624/../secret",
    ],
)
async def test_card_rejects_hostile_inputs_before_transport(hostile: str, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []
    stub_get(monkeypatch, 200, load_text("card_ryzen_live.json"), captured=seen)

    with pytest.raises(ToolError) as exc:
        await server.regard_card(product_id_or_url=hostile)

    assert error_payload(exc.value)["error"] == "bad_request"
    assert seen == []


# ---------------------------------------------- error classification & cache --


@pytest.mark.req("R-REGARD-CONNECTOR")
async def test_error_classification_keeps_transport_rate_limit_and_drift_apart(monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. HTTP 429 -> rate_limited (retryable, keeps Retry-After)
    stub_post(monkeypatch, 429, "Too Many Requests", retry_after=42.0)
    with pytest.raises(ToolError) as exc_429:
        await server.regard_search(query="Ryzen 7 9700X")
    err_429 = error_payload(exc_429.value)
    assert err_429["error"] == "rate_limited"
    assert err_429["retryable"] is True
    assert err_429["retry_after_s"] == 42.0

    # 2. HTTP 503 -> transport_down (retryable)
    stub_post(monkeypatch, 503, "Service Unavailable")
    with pytest.raises(ToolError) as exc_503:
        await server.regard_search(query="Ryzen 7 9700X")
    assert error_payload(exc_503.value)["error"] == "transport_down"
    assert error_payload(exc_503.value)["retryable"] is True

    # 3. Non-JSON WAF HTML on 200 -> transport_down (NOT parser_drift)
    stub_post(monkeypatch, 200, "<html><title>Just a moment...</title>DDoS-Guard</html>")
    with pytest.raises(ToolError) as exc_waf:
        await server.regard_search(query="Ryzen 7 9700X")
    assert error_payload(exc_waf.value)["error"] == "transport_down"

    # 4. Non-JSON broken page without challenge markers -> parser_drift (not retryable)
    stub_post(monkeypatch, 200, "<html><body>completely redesigned</body></html>")
    with pytest.raises(ToolError) as exc_drift:
        await server.regard_search(query="Ryzen 7 9700X")
    assert error_payload(exc_drift.value)["error"] == "parser_drift"
    assert error_payload(exc_drift.value)["retryable"] is False

    # 5. Timeout / BodyTooLargeError
    async def raise_timeout(*args: Any, **kwargs: Any) -> Any:
        raise httpx.ReadTimeout("timed out")

    monkeypatch.setattr(server, "_post_text_with_retries", raise_timeout)
    with pytest.raises(ToolError) as exc_to:
        await server.regard_search(query="Ryzen 7 9700X")
    assert error_payload(exc_to.value)["error"] == "timeout"

    async def raise_cap(*args: Any, **kwargs: Any) -> Any:
        raise BodyTooLargeError(4_000_000)

    monkeypatch.setattr(server, "get_text_with_retries", raise_cap)
    with pytest.raises(ToolError) as exc_cap:
        await server.regard_card(product_id_or_url="702624")
    assert error_payload(exc_cap.value)["error"] == "transport_down"


@pytest.mark.req("R-REGARD-CONNECTOR")
async def test_rejected_responses_never_poison_ttl_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """R-CACHE-VALIDATED: bad card/search never caches; good response caches and replays."""
    calls = 0

    async def fake_get(client: Any, url: str, **kwargs: Any) -> tuple[int, str]:
        nonlocal calls
        calls += 1
        if calls == 1:
            return 410, load_text("card_not_found_live.json")
        return 200, load_text("card_ryzen_live.json")

    monkeypatch.setattr(server, "get_text_with_retries", fake_get)

    with pytest.raises(ToolError) as exc:
        await server.regard_card(product_id_or_url="702624")
    assert error_payload(exc.value)["error"] == "not_found"
    assert len(server._cache) == 0

    second = await server.regard_card(product_id_or_url="702624")
    assert second.price_rub == 23990.0
    assert second.meta.cached is False
    assert calls == 2
    assert len(server._cache) == 1

    third = await server.regard_card(product_id_or_url="702624")
    assert third.price_rub == 23990.0
    assert third.meta.cached is True
    assert calls == 2


@pytest.mark.req("R-REGARD-CONNECTOR")
async def test_priceless_in_stock_search_never_poisons_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """R-CACHE-VALIDATED: unhealthy priceless in-stock search never enters _cache; honest empty still caches."""
    priceless = copy.deepcopy(load_json("search_ryzen_live.json"))
    priceless["data"][0]["price"] = 0
    priceless["data"][0]["discounted_price"] = None
    good_body = load_text("search_ryzen_live.json")
    calls = 0

    async def fake_post(
        client: Any, url: str, *, payload: dict[str, Any], **kwargs: Any
    ) -> tuple[int, str, float | None]:
        nonlocal calls
        calls += 1
        if calls == 1:
            return 200, json.dumps(priceless), None
        return 200, good_body, None

    monkeypatch.setattr(server, "_post_text_with_retries", fake_post)

    first = await server.regard_search(query="Ryzen 7 9700X")
    assert first.meta.healthy is False
    assert any("no_prices_on_page" in w for w in first.meta.warnings)
    assert len(server._cache) == 0, "unhealthy priceless search must not poison TTL cache"

    second = await server.regard_search(query="Ryzen 7 9700X")
    assert second.meta.healthy is True
    assert second.items[0].price_rub == 23990.0
    assert second.meta.cached is False
    assert calls == 2
    assert len(server._cache) == 1

    third = await server.regard_search(query="Ryzen 7 9700X")
    assert third.meta.cached is True
    assert calls == 2

    # Honest empty search remains cacheable.
    server._cache.clear()
    empty_calls = 0

    async def fake_empty(
        client: Any, url: str, *, payload: dict[str, Any], **kwargs: Any
    ) -> tuple[int, str, float | None]:
        nonlocal empty_calls
        empty_calls += 1
        return 200, load_text("search_empty_live.json"), None

    monkeypatch.setattr(server, "_post_text_with_retries", fake_empty)
    e1 = await server.regard_search(query="zzzznonexistent98765")
    e2 = await server.regard_search(query="zzzznonexistent98765")
    assert e1.meta.healthy is True and e1.meta.cached is False
    assert e2.meta.healthy is True and e2.meta.cached is True
    assert empty_calls == 1


@pytest.mark.req("R-REGARD-CONNECTOR")
async def test_priceless_in_stock_card_never_poisons_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """R-CACHE-VALIDATED: unhealthy priceless in-stock card never enters _cache; honest OOS card still caches."""
    priceless = copy.deepcopy(load_json("card_ryzen_live.json"))
    priceless["price"] = 0
    priceless["discounted_price"] = None
    good_body = load_text("card_ryzen_live.json")
    calls = 0

    async def fake_get(client: Any, url: str, **kwargs: Any) -> tuple[int, str]:
        nonlocal calls
        calls += 1
        if calls == 1:
            return 200, json.dumps(priceless)
        return 200, good_body

    monkeypatch.setattr(server, "get_text_with_retries", fake_get)

    first = await server.regard_card(product_id_or_url="702624")
    assert first.in_stock is True
    assert first.price_rub is None
    assert first.meta.healthy is False
    assert len(server._cache) == 0, "unhealthy priceless in-stock card must not poison TTL cache"

    second = await server.regard_card(product_id_or_url="702624")
    assert second.meta.healthy is True
    assert second.price_rub == 23990.0
    assert second.meta.cached is False
    assert calls == 2
    assert len(server._cache) == 1

    # Honest OOS HTTP 410 card remains cacheable.
    server._cache.clear()
    oos_calls = 0

    async def fake_oos(client: Any, url: str, **kwargs: Any) -> tuple[int, str]:
        nonlocal oos_calls
        oos_calls += 1
        return 410, load_text("card_out_of_stock_live.json")

    monkeypatch.setattr(server, "get_text_with_retries", fake_oos)
    o1 = await server.regard_card(product_id_or_url="705214")
    o2 = await server.regard_card(product_id_or_url="705214")
    assert o1.in_stock is False and o1.price_rub is None and o1.meta.healthy is True and o1.meta.cached is False
    assert o2.in_stock is False and o2.price_rub is None and o2.meta.healthy is True and o2.meta.cached is True
    assert oos_calls == 1


@pytest.mark.req("R-REGARD-CONNECTOR")
async def test_selfcheck_bypasses_cache_across_consecutive_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    """R-SELFCHECK-GATES-PRICE: consecutive selfcheck calls reflect live upstream truth without cache replay."""
    priceless = copy.deepcopy(load_json("search_ryzen_live.json"))
    priceless["data"][0]["price"] = 0
    priceless["data"][0]["discounted_price"] = None
    priceless_body = json.dumps(priceless)
    healthy_body = load_text("search_ryzen_live.json")
    card_body = load_text("card_ryzen_live.json")

    # Sequence 1: priceless -> healthy (without clearing _cache)
    stub_get(monkeypatch, 200, card_body)
    stub_post(monkeypatch, 200, priceless_body)
    r1 = await server.regard_selfcheck()
    assert r1.status == "drift_detected"
    assert r1.checks["search"].state == "drift"
    assert r1.checks["search"].model_dump().get("reason") == "no_prices"
    assert len(server._cache) == 0

    stub_post(monkeypatch, 200, healthy_body)
    r2 = await server.regard_selfcheck()
    assert r2.status == "success"
    assert r2.checks["search"].state == "healthy"
    assert r2.checks["card"].state == "healthy"
    assert len(server._cache) == 0

    # Sequence 2: healthy -> priceless (without clearing _cache; must not mask live drift)
    stub_post(monkeypatch, 200, priceless_body)
    r3 = await server.regard_selfcheck()
    assert r3.status == "drift_detected"
    assert r3.checks["search"].state == "drift"
    assert r3.checks["search"].model_dump().get("reason") == "no_prices"
    assert len(server._cache) == 0

    # Unhealthy search with a readable price (e.g. price_conflict warning) still gates to drift.
    conflicted = copy.deepcopy(load_json("search_ryzen_live.json"))
    conflicted["data"][0]["discounted_price"] = 99999
    stub_post(monkeypatch, 200, json.dumps(conflicted))
    r4 = await server.regard_selfcheck()
    assert r4.status == "drift_detected"
    assert r4.checks["search"].state == "drift"
    assert r4.checks["search"].model_dump().get("reason") is None


# ------------------------------------------------------- tri-state selfcheck --


@pytest.mark.req("R-REGARD-CONNECTOR")
async def test_selfcheck_success_chains_search_into_card(monkeypatch: pytest.MonkeyPatch) -> None:
    seen_card_urls: list[str] = []
    stub_post(monkeypatch, 200, load_text("search_ryzen_live.json"))
    stub_get(monkeypatch, 200, load_text("card_ryzen_live.json"), captured=seen_card_urls)

    report = await server.regard_selfcheck()

    assert report.status == "success"
    assert report.checks["search"].state == "healthy"
    assert report.checks["card"].state == "healthy"
    assert seen_card_urls == ["https://www.regard.ru/api/site/goods/702624"]
    assert report.tool_count == 2


@pytest.mark.req("R-REGARD-CONNECTOR")
async def test_selfcheck_priceless_listing_reports_drift_no_prices(monkeypatch: pytest.MonkeyPatch) -> None:
    """R-SELFCHECK-GATES-PRICE: identified items with zero readable prices -> drift(no_prices)."""
    stripped = copy.deepcopy(load_json("search_ryzen_live.json"))
    for row in stripped["data"]:
        row["price"] = 0
        row["discounted_price"] = None
    stub_post(monkeypatch, 200, json.dumps(stripped))
    stub_get(monkeypatch, 200, load_text("card_ryzen_live.json"))

    report = await server.regard_selfcheck()

    assert report.status == "drift_detected"
    assert report.checks["search"].state == "drift"
    assert report.checks["search"].model_dump().get("reason") == "no_prices"


@pytest.mark.req("R-REGARD-CONNECTOR")
async def test_selfcheck_transport_block_is_inconclusive_never_healthy(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_post(monkeypatch, 503, "Service Unavailable")

    report = await server.regard_selfcheck()

    assert report.status == "inconclusive"
    assert report.checks["search"].state == "inconclusive"
    assert report.checks["card"].state == "inconclusive"


@pytest.mark.req("R-REGARD-CONNECTOR")
async def test_selfcheck_parser_drift_is_drift_detected(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_post(monkeypatch, 200, '{"unexpected_envelope": []}')

    report = await server.regard_selfcheck()

    assert report.status == "drift_detected"
    assert report.checks["search"].state == "drift"


# ---------------------------------------------- POST transport invariants ----


@pytest.mark.req("R-REGARD-CONNECTOR")
async def test_post_helper_never_retries_429_retries_503_and_caps_body() -> None:
    """Exercise _post_text_with_retries through httpx.MockTransport directly."""
    attempts = 0

    def handler_429(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(429, text="rate limited", headers={"Retry-After": "15"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler_429)) as client:
        status, _text, retry_after = await server._post_text_with_retries(
            client,
            server.SEARCH_ENDPOINT,
            payload={"start": 0, "length": 1, "scope": {"search": "Ryzen"}},
            max_bytes=1024,
            retries=2,
            backoff_s=0.0,
            limiter=server._limiter,
        )
    assert status == 429
    assert retry_after == 15.0
    assert attempts == 1, "HTTP 429 must never be retried"

    # Active HostCooldowns recorded by the 429 must fast-fail the next request before hitting upstream.
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler_429)) as client:
        with pytest.raises(RateLimitedError):
            await server._post_text_with_retries(
                client,
                server.SEARCH_ENDPOINT,
                payload={"start": 0, "length": 1, "scope": {"search": "Ryzen"}},
                max_bytes=1024,
                retries=2,
                backoff_s=0.0,
                limiter=server._limiter,
            )
    assert attempts == 1, "active HostCooldowns window must fast-fail without hitting upstream"
    host_cooldowns().reset()

    attempts_503 = 0

    def handler_503_then_200(request: httpx.Request) -> httpx.Response:
        nonlocal attempts_503
        attempts_503 += 1
        if attempts_503 == 1:
            return httpx.Response(503, text="overloaded")
        return httpx.Response(200, text='{"data":[],"recordsFiltered":0}')

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler_503_then_200)) as client:
        status2, text2, _ = await server._post_text_with_retries(
            client,
            server.SEARCH_ENDPOINT,
            payload={"start": 0, "length": 1, "scope": {"search": "Ryzen"}},
            max_bytes=1024,
            retries=2,
            backoff_s=0.0,
            limiter=server._limiter,
        )
    assert status2 == 200
    assert attempts_503 == 2
    assert '"recordsFiltered":0' in text2

    def handler_huge(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"x" * 2048)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler_huge)) as client:
        with pytest.raises(BodyTooLargeError):
            await server._post_text_with_retries(
                client,
                server.SEARCH_ENDPOINT,
                payload={"start": 0, "length": 1, "scope": {"search": "Ryzen"}},
                max_bytes=512,
                retries=0,
                backoff_s=0.0,
                limiter=server._limiter,
            )
