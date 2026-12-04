import asyncio
import json
import logging
import os
import time
import tomllib
from datetime import datetime
from pathlib import Path

import pytest
from fastmcp.exceptions import ToolError
from mcp_core.logging import make_stderr_logger
from mcp_core.transport import chrome_cdp
from mcp_core.transport.cdp_budget import NavigationBudget
from ozon_connector import server
from pydantic import SecretStr

# Every _sync_call_in_process call in this module boots a brand-new interpreter,
# and that cost belongs to the host rather than to the code under test: a loaded
# windows-latest runner was measured spending over 2s on the spawn and teardown
# alone, on a leg that took 110s to run a suite Linux finishes in 8s. The tests
# below assert behaviour — the timeout fires, the child's env is scrubbed, error
# text is redacted — and never latency, so their budget is deliberately far larger
# than any plausible spawn. A tight budget here proves nothing; it only lets
# runner load turn the build red.
CHILD_SPAWN_BUDGET_S = 30.0

# What the timeout test actually needs is a child that outlives its deadline by so
# much that "the timeout was enforced" and "we waited for the child" cannot be
# confused by a slow spawn. The old pairing — a 5s child under a 2s ceiling — left
# only ~3s of headroom for spawn overhead that has since been seen above 2s, so it
# failed at 2.079s while the timeout was working perfectly.
_TIMEOUT_CHILD_SLEEP_S = 60.0
_TIMEOUT_RETURN_CEILING_S = 20.0


def test_server_version_matches_pyproject():
    pyproject = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text())
    assert pyproject["project"]["version"] == server.SERVER_VERSION


@pytest.fixture(autouse=True)
def clear_cache():
    """Composer reads are cached, so scenarios must not inherit each other's bodies."""
    server._cache.clear()
    yield
    server._cache.clear()


def _run(coro):
    return asyncio.run(coro)


async def _open_breaker(host: str, *, cooldown_s: float = 47.0) -> NavigationBudget:
    """Drive a real budget through its public API until its breaker opens.

    A dedicated instance with a frozen clock: two 4xx refusals with a 2-refusal
    threshold open the breaker, leaving ``cooldown_s`` seconds of pause and the
    refusal count the mapped error must report. Created inside the scenario's
    event loop (ozon tests drive coroutines with asyncio.run), and the real
    ``server.open_page`` (``chrome_cdp.open_page``) then maps the budget's
    refusal, exactly as in a live run.
    """
    budget = NavigationBudget(breaker_threshold=2, breaker_cooldown_s=cooldown_s, clock=lambda: 1000.0)
    for _ in range(2):
        slot = await budget.acquire(host)
        slot.refused(403)
        slot.release()
    return budget


def _reviews_body(*, reviews=None, next_button=None):
    paging = {"total": 5}
    if next_button:
        paging["nextButton"] = next_button
    return json.dumps(
        {
            "widgetStates": {
                "webListReviews-1": json.dumps(
                    {
                        "paging": paging,
                        "reviews": reviews or [],
                    }
                ),
                "webReviewProductScore-1": json.dumps(
                    {
                        "totalScore": 4.7,
                        "reviewsCount": 5,
                        "score": [{"title": "5 звезд", "value": 4}],
                    }
                ),
            },
        }
    )


def test_sync_call_in_process_times_out_and_next_call_still_works():
    start = time.monotonic()
    try:
        server._sync_call_in_process(time.sleep, (_TIMEOUT_CHILD_SLEEP_S,), 0.05)
    except server._SyncCallTimeout:
        pass
    else:
        raise AssertionError("slow child must time out")
    elapsed = time.monotonic() - start

    # The point of the clock here is to catch a timeout that stopped cutting the
    # child short — that regression waits out the full sleep and blows the ceiling
    # by 40s, so a generous ceiling costs no sensitivity. Report the measurement on
    # failure: the previous bare assert made a slow runner look like a broken one.
    assert elapsed < _TIMEOUT_RETURN_CEILING_S, (
        f"timeout was not enforced: returned after {elapsed:.2f}s, "
        f"ceiling {_TIMEOUT_RETURN_CEILING_S}s, child sleep {_TIMEOUT_CHILD_SLEEP_S}s"
    )
    # A killed child must not poison the next call — that is the "still works" half
    # of this test, and it needs the full spawn budget for the same reason as above.
    assert server._sync_call_in_process(abs, (-3,), CHILD_SPAWN_BUDGET_S) == 3


def test_sync_call_in_process_scrubs_child_env(monkeypatch):
    monkeypatch.setenv("OZON_SENTINEL_SECRET", "leak")

    assert server._sync_call_in_process(os.getenv, ("OZON_SENTINEL_SECRET",), CHILD_SPAWN_BUDGET_S) is None


def test_sync_call_in_process_redacts_url_userinfo_from_child_errors():
    try:
        server._sync_call_in_process(
            exec,
            ("raise RuntimeError('https://user:secret@example.com/path?token=x')",),
            CHILD_SPAWN_BUDGET_S,
        )
    except server._SyncCallError as exc:
        message = str(exc)
    else:
        raise AssertionError("child exception expected")

    assert "user:secret" not in message
    assert "token=x" not in message
    assert "<redacted-query>" in message


def test_run_sync_bounded_rejects_local_callables():
    async def scenario():
        def local():
            return 1

        try:
            await server._run_sync_bounded(local, timeout_s=0.1)
        except server._SyncCallError:
            pass
        else:
            raise AssertionError("local callable must not fall back to to_thread")

    asyncio.run(scenario())


def test_canonical_composer_path_rejects_unsafe_search_query_keys():
    assert server._canonical_composer_path("/search/?text=abc&page=1") == "/search/?text=abc&page=1"

    for path in (
        "/search/?text=abc&redirect=https://attacker.example",
        "/search/?url=//attacker.example",
        "https://www.ozon.ru/search/?text=abc",
    ):
        try:
            server._canonical_composer_path(path)
        except ValueError:
            pass
        else:
            raise AssertionError(f"unsafe path accepted: {path}")


def test_parse_search_tile_reads_textds_tile_name():
    item = {
        "sku": 1576326039,
        "action": {"link": "/product/example-1576326039/"},
        "mainState": [
            {"type": "priceV2", "priceV2": {"price": [{"text": "2 890 ₽"}]}},
            {
                "type": "textDS",
                "id": "name",
                "textDS": {
                    "text": "Network filter AGNI 5 sockets",
                    "testInfo": {"automatizationId": "tile-name"},
                },
            },
            {
                "type": "textDS",
                "textDS": {
                    "text": "1577 шт осталось",
                    "testInfo": {"automatizationId": "tile-stock"},
                },
            },
            {
                "type": "labelListV2",
                "labelListV2": {
                    "testInfo": {"automatizationId": "tile-list-rating"},
                    "items": [
                        {"type": "text", "text": {"text": "4.9"}},
                        {"type": "text", "text": {"text": "19189 reviews"}},
                    ],
                },
            },
        ],
    }

    parsed = server._parse_search_tile(item)

    assert parsed["title"] == "Network filter AGNI 5 sockets"
    assert parsed["price"] == 2890.0
    assert parsed["rating"] == 4.9
    assert parsed["rating_count"] == 19189
    assert parsed["stock"] == "1577 шт осталось"


def test_parse_search_tile_exposes_canonical_card_input_for_slug_link():
    item = {
        "sku": 1576326039,
        "action": {"link": "/product/example-name-1576326039/"},
        "mainState": [
            {
                "type": "textDS",
                "id": "name",
                "textDS": {
                    "text": "Network filter AGNI 5 sockets",
                    "testInfo": {"automatizationId": "tile-name"},
                },
            },
        ],
    }

    parsed = server._parse_search_tile(item)

    assert parsed["url"] == "https://www.ozon.ru/product/example-name-1576326039/"
    assert parsed["canonical_path"] == "/product/1576326039/"
    assert parsed["card_input"] == "/product/1576326039/"


def test_canonical_product_path_ignores_relative_query_digits():
    canonical, error = server._canonical_product_path_from_input("/product/real-123?ref=-456")

    assert error is None
    assert canonical == "/product/123/"


def test_parse_search_tile_canonicalizes_absolute_ozon_product_link():
    parsed = server._parse_search_tile(
        {
            "sku": 1576326039,
            "action": {"link": "https://m.ozon.ru/product/example-name-1576326039/?from=search"},
            "mainState": [],
        }
    )

    assert parsed["url"] == "https://www.ozon.ru/product/1576326039/"
    assert parsed["canonical_path"] == "/product/1576326039/"
    assert parsed["card_input"] == "/product/1576326039/"


def test_parse_search_tile_omits_unsafe_or_non_product_links():
    for link in (
        "javascript:alert(1)",
        "https://example.com/product/example-name-1576326039/",
        "https://user:pass@www.ozon.ru/product/example-name-1576326039/",
        "/category/electronics/",
    ):
        parsed = server._parse_search_tile(
            {
                "sku": 1576326039,
                "action": {"link": link},
                "mainState": [],
            }
        )

        assert "url" not in parsed
        assert "canonical_path" not in parsed
        assert "card_input" not in parsed


def test_parse_search_tile_ignores_hostile_nested_shapes():
    item = {
        "sku": {"object": "not hashable"},
        "id": ["not", "scalar"],
        "action": {"link": {"not": "a string"}},
        "mainState": [
            "not an atom",
            {
                "type": "priceV2",
                "priceV2": {"price": [{"text": {"rich": "object"}}]},
            },
            {
                "type": "textDS",
                "id": "name",
                "textDS": {
                    "text": "safe title",
                    "testInfo": ["not", "a", "dict"],
                },
            },
            {
                "type": "labelList",
                "labelList": {"items": [{"title": {"rich": "object"}}]},
            },
            {
                "type": "labelListV2",
                "labelListV2": {
                    "testInfo": {"automatizationId": "tile-list-rating"},
                    "items": [{"type": "text", "text": {"text": {"rich": "object"}}}],
                },
            },
        ],
    }

    parsed = server._parse_search_tile(item)

    assert "sku" not in parsed
    assert "url" not in parsed
    assert parsed["title"] == "safe title"
    assert parsed["price"] is None
    assert parsed["rating"] is None
    assert parsed["stock"] is None


def test_parse_search_tile_non_dict_returns_empty():
    assert server._parse_search_tile(["not", "a", "tile"]) == {}


def test_parse_search_tile_non_list_main_state_no_crash():
    parsed = server._parse_search_tile({"sku": 1, "mainState": 123})

    assert parsed["sku"] == 1
    assert parsed["title"] is None


def test_safe_review_page_path_rejects_non_string_next_button():
    assert server._safe_review_page_path("123", {"page": 2}) is None
    assert server._safe_review_page_path("123", ["?page=2"]) is None


def test_sync_curl_get_closes_non_context_manager_response(monkeypatch):
    class FakeResponse:
        status_code = 200
        encoding = "utf-8"
        closed = False

        def iter_content(self, chunk_size):
            yield b'{"ok": true}'

        def close(self):
            self.closed = True

    fake = FakeResponse()

    def fake_get(*args, **kwargs):
        return fake

    monkeypatch.setattr(server.cffi, "get", fake_get)

    status, body = server._sync_curl_get("https://www.ozon.ru/api/test")

    assert status == 200
    assert body == '{"ok": true}'
    assert fake.closed is True


def test_cdp_fetch_json_times_out_open_page_and_releases_lock(monkeypatch):
    class HangingOpenPage:
        async def __aenter__(self):
            await asyncio.sleep(10)

        async def __aexit__(self, exc_type, exc, tb):
            return None

    async def scenario():
        lock = asyncio.Lock()
        monkeypatch.setattr(server, "_cdp_lock", lock)
        monkeypatch.setattr(server, "TIMEOUT", 0.01)
        monkeypatch.setattr(server, "open_page", lambda *args, **kwargs: HangingOpenPage())

        status, body = await asyncio.wait_for(
            server._cdp_fetch_json("https://www.ozon.ru/api/test", None),
            timeout=0.2,
        )

        assert status == 0
        assert "timeout" in body.lower()
        assert not lock.locked()

    _run(scenario())


def test_fetch_composer_times_out_blocking_curl_and_falls_back_to_cdp(monkeypatch):
    def blocking_get(url):
        time.sleep(0.3)
        return 200, '{"from": "curl"}'

    async def fake_cdp(api_url, ctx):
        return 200, '{"from": "cdp"}'

    async def scenario():
        monkeypatch.setattr(server, "TIMEOUT", 0.01)
        monkeypatch.setattr(server, "_min_gap", 0)
        monkeypatch.setattr(server, "_sync_curl_get", blocking_get)
        monkeypatch.setattr(server, "_cdp_fetch_json", fake_cdp)

        status, body, tier = await asyncio.wait_for(
            server._fetch_composer("/product/123/", None),
            timeout=0.2,
        )

        assert status == 200
        assert json.loads(body) == {"from": "cdp"}
        assert tier == "cdp"

    _run(scenario())


def test_fetch_composer_reports_cdp_navigation_block_as_blocked(monkeypatch):
    def blocked_get(url):
        return 403, "<html>challenge</html>"

    async def blocked_cdp(api_url, ctx):
        raise server.NavBlocked(403, "https://www.ozon.ru/")

    async def scenario():
        monkeypatch.setattr(server, "_min_gap", 0)
        monkeypatch.setattr(server, "_sync_curl_get", blocked_get)
        monkeypatch.setattr(server, "_cdp_fetch_json", blocked_cdp)

        status, body, tier = await server._fetch_composer("/product/123/", None)

        assert status == 403
        assert "navigation blocked" in body
        assert tier == "cdp_blocked"

    _run(scenario())


def test_ozon_search_reports_actionable_cdp_block(monkeypatch):
    async def blocked_fetch(path, ctx):
        return 403, "navigation blocked: HTTP 403", "cdp_blocked"

    async def scenario():
        monkeypatch.setattr(server, "_fetch_composer", blocked_fetch)

        with pytest.raises(ToolError) as excinfo:
            await server.ozon_search("сетевой фильтр")
        msg = str(excinfo.value)

        assert "transport_down" in msg
        assert "browser session is blocked" in msg
        assert "solve any captcha" in msg
        assert "cdp_blocked" in msg
        assert "403" in msg

    _run(scenario())


@pytest.mark.req("R-CDP-HOST-PAUSE")
def test_search_reports_the_host_pause_with_its_remaining_cooldown(monkeypatch):
    """R-CDP-HOST-PAUSE: an open navigation breaker surfaces as rate_limited
    with retry_after_s through the real _fetch_composer path, not as a generic
    CDP failure. On the pre-guard code _fetch_composer's except Exception
    returned (0, str(exc), "cdp_failed"), which ozon_search reported as
    transport_down ("Tier-1 blocked AND Tier-2 unreachable") with no pause.
    Tier-1 is a local (not subprocess-callable) stub, so it fails and the
    fetch falls through to CDP, where the open breaker refuses."""

    def refused_get(url):
        return 403, "denied"

    async def no_wait():
        return None

    async def scenario():
        monkeypatch.setattr(server, "_polite_wait", no_wait)
        monkeypatch.setattr(server, "_sync_curl_get", refused_get)
        budget = await _open_breaker("www.ozon.ru")
        monkeypatch.setattr(chrome_cdp, "navigation_budget", lambda: budget)

        with pytest.raises(ToolError) as excinfo:
            await server.ozon_search("ноутбук")
        return json.loads(str(excinfo.value))

    error = _run(scenario())
    assert error["error"] == "rate_limited"
    assert error["retryable"] is True
    assert error["retry_after_s"] == 47.0
    assert error["provider"] == "www.ozon.ru"
    assert "paused for 47 s after 2 refusals" in error["message"]


@pytest.mark.req("R-CDP-HOST-PAUSE")
def test_card_reports_the_host_pause_with_its_remaining_cooldown(monkeypatch):
    """R-CDP-HOST-PAUSE: same contract through _fetch_composer and ozon_card,
    whose broad except Exception used to relabel the pause the same way as the
    search path (status 0, tier cdp_failed, transport_down, no pause)."""

    def refused_get(url):
        return 403, "denied"

    async def no_wait():
        return None

    async def scenario():
        monkeypatch.setattr(server, "_polite_wait", no_wait)
        monkeypatch.setattr(server, "_sync_curl_get", refused_get)
        budget = await _open_breaker("www.ozon.ru")
        monkeypatch.setattr(chrome_cdp, "navigation_budget", lambda: budget)

        with pytest.raises(ToolError) as excinfo:
            await server.ozon_card("123456789")
        return json.loads(str(excinfo.value))

    error = _run(scenario())
    assert error["error"] == "rate_limited"
    assert error["retryable"] is True
    assert error["retry_after_s"] == 47.0
    assert error["provider"] == "www.ozon.ru"
    assert "paused for 47 s after 2 refusals" in error["message"]


def test_ozon_search_skips_unhashable_sku_values(monkeypatch):
    widgets = {
        "tileGridDesktop-1": json.dumps(
            {
                "items": [
                    {"sku": [], "mainState": [{"type": "textDS", "id": "name", "textDS": {"text": "Bad list"}}]},
                    {"sku": {}, "mainState": [{"type": "textDS", "id": "name", "textDS": {"text": "Bad dict"}}]},
                    {"sku": False, "mainState": [{"type": "textDS", "id": "name", "textDS": {"text": "Bad bool"}}]},
                    {"sku": 123, "mainState": [{"type": "textDS", "id": "name", "textDS": {"text": "Good int"}}]},
                    {
                        "sku": "123",
                        "mainState": [{"type": "textDS", "id": "name", "textDS": {"text": "Duplicate string"}}],
                    },
                ],
            }
        )
    }

    async def fake_fetch(path, ctx):
        return 200, json.dumps({"widgetStates": widgets}), "fake"

    async def scenario():
        monkeypatch.setattr(server, "_fetch_composer", fake_fetch)
        result = await server.ozon_search("x")
        data = result.model_dump()
        assert data["status"] == "success"
        assert data["count"] == 1
        assert data["items"][0]["sku"] == 123
        assert data["items"][0]["title"] == "Good int"

    _run(scenario())


@pytest.mark.req("R-SELFCHECK-GATES-PRICE")
def test_ozon_selfcheck_includes_runtime_identity(monkeypatch):
    search_body = json.dumps(
        {
            "widgetStates": {
                "tileGridDesktop-1": json.dumps(
                    {
                        "items": [
                            {
                                "sku": 123,
                                # The selfcheck's search smoke now also checks the
                                # required-family registry, whose one member is the
                                # tile url; a real capture carries an action link,
                                # so the synthetic tile needs one to stay healthy.
                                "action": {"link": "/product/good-filter-123/"},
                                "mainState": [
                                    {
                                        "type": "textDS",
                                        "id": "name",
                                        "textDS": {"text": "Good filter"},
                                    },
                                    # R-SELFCHECK-GATES-PRICE: a listing whose tiles
                                    # carry no price the search tool can read is
                                    # drift, so a healthy synthetic tile needs one.
                                    {"type": "priceV2", "priceV2": {"price": [{"text": "1 000 ₽"}]}},
                                ],
                            },
                        ],
                    }
                ),
            },
        }
    )
    card_body = json.dumps(
        {
            "widgetStates": {
                "webPrice-1": json.dumps(
                    {
                        "price": "1 000 ₽",
                        "cardPrice": "900 ₽",
                        "isAvailable": True,
                    }
                ),
                "webReviewProductScore-1": json.dumps(
                    {
                        "totalScore": 4.7,
                        "reviewsCount": 5,
                    }
                ),
            },
        }
    )
    reviews_body = _reviews_body(reviews=[{"itemId": "123", "content": {"comment": "ok"}}])

    async def fake_fetch(path, ctx):
        if path.startswith("/search/"):
            return 200, search_body, "fake"
        if "/reviews/" in path:
            return 200, reviews_body, "fake"
        return 200, card_body, "fake"

    async def scenario():
        monkeypatch.setattr(server, "_fetch_composer", fake_fetch)
        result = await server.ozon_selfcheck()
        data = result.model_dump()
        assert data["status"] == "success"
        assert data["checks"]["search"]["smoke"]["parsed_items"] == 1
        assert data["server_version"] == server.SERVER_VERSION
        assert isinstance(data["server_started_at"], str)
        assert data["server_started_at"].endswith("Z")
        datetime.fromisoformat(data["server_started_at"].replace("Z", "+00:00"))
        assert isinstance(data["process_id"], int)
        assert data["process_id"] > 0

    _run(scenario())


def test_card_and_reviews_accept_search_slug_product_url(monkeypatch):
    seen_paths = []

    async def fake_fetch(path, ctx):
        seen_paths.append(path)
        if path.endswith("/reviews/"):
            return 200, _reviews_body(), "fake"
        return 200, json.dumps({"widgetStates": {}}), "fake"

    async def scenario():
        monkeypatch.setattr(server, "_fetch_composer", fake_fetch)

        card = (await server.ozon_card("https://www.ozon.ru/product/example-name-1576326039/")).model_dump()
        reviews = (
            await server.ozon_reviews(
                "https://www.ozon.ru/product/example-name-1576326039/",
                limit=1,
            )
        ).model_dump()

        assert card["status"] == "success"
        assert card["url"] == "https://www.ozon.ru/product/1576326039/"
        assert reviews["status"] == "success"
        assert reviews["url"] == "https://www.ozon.ru/product/1576326039/reviews/"
        assert seen_paths == ["/product/1576326039/", "/product/1576326039/reviews/"]

    _run(scenario())


def test_ozon_tools_reject_non_object_payloads(monkeypatch):
    async def fake_fetch(path, ctx):
        return 200, "[]", "fake"

    async def scenario():
        monkeypatch.setattr(server, "_fetch_composer", fake_fetch)

        for call in (
            server.ozon_card("123"),
            server.ozon_reviews("123", limit=1),
            server.ozon_search("сетевой фильтр"),
        ):
            with pytest.raises(ToolError) as excinfo:
                await call
            assert "parser_drift" in str(excinfo.value)

    _run(scenario())


@pytest.mark.req("R-DRIFT")
@pytest.mark.parametrize("tool_name", ["ozon_card", "ozon_reviews", "ozon_search"])
@pytest.mark.parametrize(
    "payload",
    [
        pytest.param({}, id="missing"),
        pytest.param({"states": {}}, id="renamed"),
        pytest.param({"widgetStates": None}, id="null"),
        pytest.param({"widgetStates": []}, id="list"),
        pytest.param({"widgetStates": ""}, id="string"),
        pytest.param({"widgetStates": 0}, id="number"),
        pytest.param({"widgetStates": False}, id="boolean"),
    ],
)
async def test_ozon_tools_require_widget_states_object(monkeypatch, tool_name, payload):
    async def fake_fetch(path, ctx):
        return 200, json.dumps(payload), "fake"

    monkeypatch.setattr(server, "_fetch_composer", fake_fetch)

    with pytest.raises(ToolError) as excinfo:
        await getattr(server, tool_name)("123")

    assert json.loads(str(excinfo.value))["error"] == "parser_drift"


@pytest.mark.req("R-DRIFT")
@pytest.mark.parametrize("tool_name", ["ozon_card", "ozon_reviews", "ozon_search"])
async def test_ozon_tools_preserve_empty_widget_states_success(monkeypatch, tool_name):
    async def fake_fetch(path, ctx):
        return 200, json.dumps({"widgetStates": {}}), "fake"

    monkeypatch.setattr(server, "_fetch_composer", fake_fetch)

    result = await getattr(server, tool_name)("123")

    assert result.status == "success"
    if tool_name == "ozon_card":
        assert result.meta.healthy is True
        assert result.title is None
        assert result.price is None
    elif tool_name == "ozon_reviews":
        assert result.meta.healthy is True
        assert result.returned == 0
        assert result.reviews == []
        assert result.partial is False
    else:
        assert result.count == 0
        assert result.items == []


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param({}, id="missing"),
        pytest.param({"widgetStates": None}, id="null"),
        pytest.param({"widgetStates": []}, id="list"),
    ],
)
async def test_reviews_missing_widget_states_on_later_page_is_partial(monkeypatch, payload):
    calls = []

    async def fake_fetch(path, ctx):
        calls.append(path)
        if len(calls) == 1:
            return (
                200,
                _reviews_body(
                    reviews=[{"uuid": "r1", "content": {"comment": "good"}}],
                    next_button="?page=2&page_key=abc&sort=published_at_desc",
                ),
                "fake",
            )
        return 200, json.dumps(payload), "fake"

    monkeypatch.setattr(server, "_fetch_composer", fake_fetch)

    result = await server.ozon_reviews("123", limit=5)

    assert result.partial is True
    assert result.stop_reason == "parse"
    assert result.returned == 1
    assert len(calls) == 2


def test_reviews_marks_partial_when_later_page_fails(monkeypatch):
    calls = []
    first_page_review = {
        "uuid": "r1",
        "content": {"score": 5, "comment": "good"},
        "author": {"firstName": "Placeholder Person"},
        "usefulness": {"useful": 1},
        "publishedAt": 0,
    }

    async def fake_fetch(path, ctx):
        calls.append(path)
        if len(calls) == 1:
            return (
                200,
                _reviews_body(
                    reviews=[first_page_review],
                    next_button="?page=2&page_key=abc&sort=published_at_desc",
                ),
                "fake",
            )
        return 500, "upstream failed", "fake"

    async def scenario():
        monkeypatch.setattr(server, "_fetch_composer", fake_fetch)

        result = await server.ozon_reviews("123", limit=5)
        data = result.model_dump()

        assert data["status"] == "success"
        assert data["returned"] == 1
        assert data["partial"] is True
        assert data["requested_limit"] == 5
        assert data["stop_reason"] == "http"
        assert data["last_error"]["code"] == 500

    _run(scenario())


@pytest.mark.req("R-SECRET-REDACTION")
def test_reviews_redacts_the_failing_page_body_in_last_error(monkeypatch):
    """last_error is part of a successful answer, so the upstream body it quotes
    must be redacted: an Ozon error page can echo a token back, and before the
    fix that text travelled to the agent verbatim."""
    calls = []
    first_page_review = {
        "uuid": "r1",
        "content": {"score": 5, "comment": "good"},
        "author": {"firstName": "Placeholder Person"},
        "usefulness": {"useful": 1},
        "publishedAt": 0,
    }

    async def fake_fetch(path, ctx):
        calls.append(path)
        if len(calls) == 1:
            return (
                200,
                _reviews_body(
                    reviews=[first_page_review],
                    next_button="?page=2&page_key=abc&sort=published_at_desc",
                ),
                "fake",
            )
        return 500, 'upstream refused: "Bearer abc.def.ghi" https://ozon.ru/x?token=abc.def.ghi', "fake"

    async def scenario():
        monkeypatch.setattr(server, "_fetch_composer", fake_fetch)

        data = (await server.ozon_reviews("123", limit=5)).model_dump()

        assert data["partial"] is True
        assert data["stop_reason"] == "http"
        assert data["last_error"]["code"] == 500
        assert "abc.def.ghi" not in json.dumps(data)
        assert "<redacted>" in data["last_error"]["preview"]

    _run(scenario())


@pytest.mark.req("R-SECRET-REDACTION", "R-NO-MCP-LOGGING.diagnostics")
def test_fetch_composer_redacts_a_tier1_exception_in_the_stderr_log(monkeypatch, caplog):
    """Tier-1 diagnostics use redacted stdlib stderr logging, even without Context."""

    async def exploding_bounded(func, *args, timeout_s):
        raise RuntimeError("proxy htp://user:Bearer abc.def.ghi@host refused")

    async def fake_cdp(api_url, ctx):
        return 200, '{"from": "cdp"}'

    async def scenario():
        monkeypatch.setattr(server, "_min_gap", 0)
        monkeypatch.setattr(server, "_run_sync_bounded", exploding_bounded)
        monkeypatch.setattr(server, "_cdp_fetch_json", fake_cdp)

        logger = make_stderr_logger(server.__name__)
        logger.addHandler(caplog.handler)
        try:
            with caplog.at_level(logging.DEBUG, logger=server.__name__):
                status, body, tier = await server._fetch_composer("/product/123/", None)
        finally:
            logger.removeHandler(caplog.handler)

        assert (status, tier) == (200, "cdp")
        assert json.loads(body) == {"from": "cdp"}
        records = [record for record in caplog.records if record.name == server.__name__]
        assert records and all(record.levelno == logging.DEBUG for record in records)
        logged = [json.loads(record.getMessage())["event"] for record in records]
        assert logged and "abc.def.ghi" not in " ".join(logged)
        assert "<redacted>" in logged[0]

    _run(scenario())


def test_reviews_tag_each_item_with_the_variant_it_describes(monkeypatch):
    """A pooled review must be attributable to the SKU it is actually about.

    Ozon serves one review pool per card family, and the neighbours are often
    other brands entirely — a live card for a 1500 W Huter returned 100 reviews
    of which zero were about the Huter. Without item_id a caller reads those as
    the product's own and repeats a rating that belongs to someone else.
    """
    body = json.dumps(
        {
            "widgetStates": {
                "webListReviews-1": json.dumps(
                    {
                        "paging": {"total": 3},
                        "products": {
                            "123": {"name": "Asked-for product"},
                            "456": {"name": "Neighbour in the same pool"},
                        },
                        "reviews": [
                            {"uuid": "a", "itemId": 123, "content": {"score": 5, "comment": "mine"}},
                            {"uuid": "b", "itemId": 456, "content": {"score": 1, "comment": "not mine"}},
                            {"uuid": "c", "content": {"score": 4, "comment": "no item id"}},
                        ],
                    }
                ),
                "webReviewProductScore-1": json.dumps({"totalScore": 4.7, "reviewsCount": 3, "score": []}),
            },
        }
    )

    async def fake_fetch(path, ctx):
        return 200, body, "fake"

    async def scenario():
        monkeypatch.setattr(server, "_fetch_composer", fake_fetch)
        data = (await server.ozon_reviews("123", limit=5)).model_dump()

        assert data["requested_item_id"] == 123
        assert [r["item_id"] for r in data["reviews"]] == [123, 456, None]
        assert data["own_reviews"] == 1
        assert data["pool_variants"] == {
            "123": "Asked-for product",
            "456": "Neighbour in the same pool",
        }

    _run(scenario())


def test_reviews_report_zero_own_reviews_when_the_pool_is_all_neighbours(monkeypatch):
    """own_reviews=0 is the honest answer, not an error and not an empty result."""
    body = json.dumps(
        {
            "widgetStates": {
                "webListReviews-1": json.dumps(
                    {
                        "paging": {"total": 2},
                        "products": {"456": {"name": "Neighbour"}},
                        "reviews": [
                            {"uuid": "a", "itemId": 456, "content": {"score": 5, "comment": "theirs"}},
                            {"uuid": "b", "itemId": 456, "content": {"score": 5, "comment": "theirs too"}},
                        ],
                    }
                ),
                "webReviewProductScore-1": json.dumps({"totalScore": 4.8, "reviewsCount": 2, "score": []}),
            },
        }
    )

    async def fake_fetch(path, ctx):
        return 200, body, "fake"

    async def scenario():
        monkeypatch.setattr(server, "_fetch_composer", fake_fetch)
        data = (await server.ozon_reviews("123", limit=5)).model_dump()

        assert data["status"] == "success"
        assert data["returned"] == 2
        assert data["own_reviews"] == 0
        assert data["rating_score"] == 4.8  # pool-wide, and now visibly so

    _run(scenario())


@pytest.mark.req("R-OZON-REVIEW-ITEM-ID")
def test_reviews_tolerate_drifted_item_id_and_products_shapes(monkeypatch):
    """A drifted non-numeric itemId/products must degrade to None/{} and flag the all-null sample."""
    body = json.dumps(
        {
            "widgetStates": {
                "webListReviews-1": json.dumps(
                    {
                        "paging": {"total": 2},
                        "products": ["not", "a", "mapping"],
                        "reviews": [
                            {"uuid": "a", "itemId": "not-a-sku", "content": {"score": 5, "comment": "bad string id"}},
                            {"uuid": "b", "itemId": {"bad": "shape"}, "content": {"score": 5, "comment": "dict id"}},
                        ],
                    }
                ),
                "webReviewProductScore-1": json.dumps({"totalScore": 4.7, "reviewsCount": 2, "score": []}),
            },
        }
    )

    async def fake_fetch(path, ctx):
        return 200, body, "fake"

    async def scenario():
        monkeypatch.setattr(server, "_fetch_composer", fake_fetch)
        result = await server.ozon_reviews("123", limit=5)
        data = result.model_dump()

        assert data["returned"] == 2
        assert [r["item_id"] for r in data["reviews"]] == [None, None]
        assert data["own_reviews"] == 0
        assert data["pool_variants"] == {}
        assert result.meta.healthy is False
        assert any(w.startswith("review_item_id_missing:") for w in result.meta.warnings)

    _run(scenario())


@pytest.mark.req("R-OZON-REVIEW-ITEM-ID")
def test_parse_review_item_normalizes_int_and_decimal_string_item_ids_and_rejects_malformed():
    """R-OZON-REVIEW-ITEM-ID (#214): integer and decimal-string itemId values
    normalize to the same positive integer SKU; booleans, non-positive integers
    and malformed values become None."""
    for valid in (3157082368, "3157082368", " 3157082368 "):
        parsed = server._parse_review_item({"itemId": valid, "content": {"score": 5}})
        assert parsed["item_id"] == 3157082368

    for invalid in (
        None,
        True,
        False,
        0,
        "0",
        -1,
        "-3157082368",
        "3157082368.0",
        "3157082368abc",
        "²",
        "",
        "   ",
        {"id": 3157082368},
        [3157082368],
        3157082368.0,
    ):
        parsed = server._parse_review_item({"itemId": invalid, "content": {"score": 5}})
        assert parsed["item_id"] is None, f"expected None for {invalid!r}, got {parsed['item_id']!r}"


@pytest.mark.req("R-OZON-REVIEW-ITEM-ID")
def test_reviews_count_own_reviews_across_decimal_string_and_int_item_ids(monkeypatch):
    """R-OZON-REVIEW-ITEM-ID (#214): through public ozon_reviews, decimal-string
    and integer itemId values both attribute reviews to their variant SKU and
    contribute to own_reviews; a partial unattributed record is noted with info:
    without marking the attributed sample unhealthy."""
    body = json.dumps(
        {
            "widgetStates": {
                "webListReviews-1": json.dumps(
                    {
                        "paging": {"total": 4},
                        "products": {
                            "3157082368": {"name": "OXYGEN FITNESS FALCO"},
                            "3157082999": {"name": "Neighbour treadmill"},
                        },
                        "reviews": [
                            {"uuid": "r1", "itemId": "3157082368", "content": {"score": 5, "comment": "string own"}},
                            {"uuid": "r2", "itemId": 3157082368, "content": {"score": 4, "comment": "int own"}},
                            {
                                "uuid": "r3",
                                "itemId": "3157082999",
                                "content": {"score": 2, "comment": "string neighbour"},
                            },
                            {"uuid": "r4", "itemId": True, "content": {"score": 1, "comment": "boolean rejected"}},
                        ],
                    }
                ),
                "webReviewProductScore-1": json.dumps({"totalScore": 4.7, "reviewsCount": 4, "score": []}),
            },
        }
    )

    async def fake_fetch(path, ctx):
        return 200, body, "fake"

    async def scenario():
        monkeypatch.setattr(server, "_fetch_composer", fake_fetch)
        result = await server.ozon_reviews("3157082368", limit=10)
        data = result.model_dump()

        assert data["requested_item_id"] == 3157082368
        assert [r["item_id"] for r in data["reviews"]] == [3157082368, 3157082368, 3157082999, None]
        assert data["own_reviews"] == 2
        assert result.meta.healthy is True
        assert "info:review_item_id_missing: 1/4 returned reviews have item_id=None" in result.meta.warnings

    _run(scenario())


@pytest.mark.req("R-OZON-REVIEW-ITEM-ID")
def test_selfcheck_flags_reviews_when_item_id_is_missing_or_unparseable(monkeypatch):
    """R-OZON-REVIEW-ITEM-ID (#214): ozon_selfcheck reports drift on reviews and
    reviews_sort when review texts parse but every item_id is None."""
    search_body = json.dumps(
        {
            "widgetStates": {
                "tileGridDesktop-1": json.dumps(
                    {
                        "items": [
                            {
                                "sku": 123,
                                "action": {"link": "/product/good-filter-123/"},
                                "mainState": [
                                    {"type": "textDS", "id": "name", "textDS": {"text": "Good filter"}},
                                ],
                            },
                        ],
                    }
                ),
            },
        }
    )
    card_body = json.dumps(
        {
            "widgetStates": {
                "webPrice-1": json.dumps({"price": "1 000 ₽", "cardPrice": "900 ₽", "isAvailable": True}),
                "webReviewProductScore-1": json.dumps({"totalScore": 4.7, "reviewsCount": 5}),
            },
        }
    )
    reviews_body = _reviews_body(reviews=[{"content": {"comment": "text without itemId"}}])

    async def fake_fetch(path, ctx):
        if path.startswith("/search/"):
            return 200, search_body, "fake"
        if "/reviews/" in path:
            return 200, reviews_body, "fake"
        return 200, card_body, "fake"

    async def scenario():
        monkeypatch.setattr(server, "_fetch_composer", fake_fetch)
        result = await server.ozon_selfcheck()

        assert result.status == "drift_detected"
        assert result.checks["reviews"].state == "drift"
        assert result.checks["reviews"].smoke["shape_drift"] == "shape_drift: ozon_reviews: missing reviews[].item_id"
        assert result.checks["reviews_sort"].state == "drift"

    _run(scenario())


def test_reviews_tolerates_malformed_uuid_next_button_and_score(monkeypatch):
    body = json.dumps(
        {
            "widgetStates": {
                "webListReviews-1": json.dumps(
                    {
                        "paging": {"total": 1, "nextButton": {"bad": "shape"}},
                        "reviews": [
                            {"uuid": ["not-hashable"], "content": {"score": 5, "comment": "ok"}},
                        ],
                    }
                ),
                "webReviewProductScore-1": json.dumps(
                    {
                        "totalScore": 4.7,
                        "reviewsCount": 1,
                        "score": 1,
                    }
                ),
            },
        }
    )

    async def fake_fetch(path, ctx):
        return 200, body, "fake"

    async def scenario():
        monkeypatch.setattr(server, "_fetch_composer", fake_fetch)
        result = await server.ozon_reviews("123", limit=5)
        data = result.model_dump()
        assert data["status"] == "success"
        assert data["returned"] == 1
        assert data["partial"] is True
        assert data["stop_reason"] == "invalid_next_button"
        assert data["distribution"] == {}

    _run(scenario())


def _patch_tier1(monkeypatch, impl):
    """Route tier-1 through ``impl`` directly.

    ``_run_sync_bounded`` executes its target in a subprocess by module+qualname,
    so a locally-defined test double is deliberately rejected as un-callable.
    Patching the runner itself is the seam that lets a test drive tier-1 to a
    *success*; patching ``_sync_curl_get`` alone only ever exercises the
    fall-through to CDP.
    """

    async def fake_runner(func, *args, timeout_s):
        return impl(*args)

    monkeypatch.setattr(server, "_run_sync_bounded", fake_runner)


def test_fetch_composer_serves_a_repeat_read_from_cache(monkeypatch):
    """A cache hit skips a Cloudflare challenge and a whole CDP round-trip."""
    calls = {"n": 0}

    def counting_get(url, proxy=None):
        calls["n"] += 1
        return 200, '{"widgetStates": {}}'

    async def scenario():
        monkeypatch.setattr(server, "_min_gap", 0)
        _patch_tier1(monkeypatch, counting_get)

        first = await server._fetch_composer("/product/123/", None)
        second = await server._fetch_composer("/product/123/", None)

        assert first[0] == 200 and first[2] == "curl_cffi"
        assert second[0] == 200
        assert second[2] == "cache", "a repeat read must be reported as served from cache"
        assert calls["n"] == 1

    _run(scenario())


def test_fetch_composer_does_not_cache_a_block(monkeypatch):
    """A cached 403 would keep reporting a block after the challenge cleared."""
    attempts = {"n": 0}

    def blocked_then_ok(url, proxy=None):
        attempts["n"] += 1
        if attempts["n"] == 1:
            return 403, "<html>challenge</html>"
        return 200, '{"widgetStates": {}}'

    async def failing_cdp(api_url, ctx):
        raise server.NavBlocked(403, "https://www.ozon.ru/")

    async def scenario():
        monkeypatch.setattr(server, "_min_gap", 0)
        _patch_tier1(monkeypatch, blocked_then_ok)
        monkeypatch.setattr(server, "_cdp_fetch_json", failing_cdp)

        status, _, tier = await server._fetch_composer("/product/123/", None)
        assert status == 403 and tier == "cdp_blocked"

        # The block must not have been stored: the retry reaches tier 1 again.
        status, _, tier = await server._fetch_composer("/product/123/", None)
        assert (status, tier) == (200, "curl_cffi")
        assert attempts["n"] == 2

    _run(scenario())


def test_fetch_composer_caches_a_successful_cdp_body(monkeypatch):
    """CDP is the expensive tier, so its successes are exactly what caching is for."""
    cdp_calls = {"n": 0}

    def always_blocked(url, proxy=None):
        return 403, "<html>challenge</html>"

    async def ok_cdp(api_url, ctx):
        cdp_calls["n"] += 1
        return 200, '{"widgetStates": {}}'

    async def scenario():
        monkeypatch.setattr(server, "_min_gap", 0)
        _patch_tier1(monkeypatch, always_blocked)
        monkeypatch.setattr(server, "_cdp_fetch_json", ok_cdp)

        first = await server._fetch_composer("/product/123/", None)
        second = await server._fetch_composer("/product/123/", None)

        assert first[2] == "cdp"
        assert second[2] == "cache"
        assert cdp_calls["n"] == 1

    _run(scenario())


def test_cache_is_keyed_by_canonical_path_not_raw_input(monkeypatch):
    """Two spellings of the same product must share one cache entry."""
    calls = {"n": 0}

    def counting_get(url, proxy=None):
        calls["n"] += 1
        return 200, '{"widgetStates": {}}'

    async def scenario():
        monkeypatch.setattr(server, "_min_gap", 0)
        _patch_tier1(monkeypatch, counting_get)

        await server._fetch_composer("/product/123/", None)
        # Same product, no trailing slash: canonicalisation collapses them.
        _, _, tier = await server._fetch_composer("/product/123", None)

        assert tier == "cache"
        assert calls["n"] == 1

    _run(scenario())


def test_tier1_proxy_is_passed_as_an_argument_not_an_env_var(monkeypatch):
    """safe_child_env strips proxy vars, so the value must travel as an argument."""
    seen = {}

    def capturing_get(url, proxy=None):
        seen["proxy"] = proxy
        return 200, '{"widgetStates": {}}'

    async def scenario():
        monkeypatch.setattr(server, "_min_gap", 0)
        monkeypatch.setattr(server._settings, "proxy", SecretStr("http://ozon-proxy:8080"))
        _patch_tier1(monkeypatch, capturing_get)

        await server._fetch_composer("/product/123/", None)

        assert seen["proxy"] == "http://ozon-proxy:8080"

    _run(scenario())


def test_ozon_proxy_falls_back_to_standard_variables(monkeypatch):
    monkeypatch.setattr(server._settings, "proxy", SecretStr(""))
    monkeypatch.delenv("OZON_PROXY", raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "http://generic:8080")
    assert server._proxy() == "http://generic:8080"


# The product page's current cursor (live 2026-11-06): sortings offered
# usefulness_desc / score_desc / score_asc and nextButton carried this sort.
_CURRENT_NEXT = "?page=2&page_key=CLW0iv0QEgwI-__YzwYQyIylugMYBQ&sort=usefulness_desc"


@pytest.mark.req("R-NO-PERSONAL-DATA.removed")
async def test_public_reviews_omit_author(monkeypatch):
    from fastmcp import Client

    review = {
        "uuid": "placeholder",
        "itemId": 123,
        "content": {"comment": "Useful", "score": 5},
        "author": {"firstName": "Placeholder", "lastName": "Person"},
    }

    async def fake_fetch(path, ctx):
        return 200, _reviews_body(reviews=[review]), "fixture"

    monkeypatch.setattr(server, "_fetch_composer", fake_fetch)
    async with Client(server.mcp) as client:
        result = (await client.call_tool("ozon_reviews", {"sku_or_path": "123", "limit": 1})).structured_content
    assert result is not None
    assert len(result["reviews"]) == 1
    assert "author" not in result["reviews"][0]
    assert result["reviews"][0]["text"] == "Useful"
    assert result["reviews"][0]["item_id"] == 123
    assert "Placeholder" not in json.dumps(result)


def _thirty(page):
    return [{"uuid": f"p{page}-{i}", "content": {"comment": f"text {i}", "score": 5}} for i in range(30)]


async def test_reviews_follow_the_current_usefulness_cursor(monkeypatch):
    calls = []

    async def fake_fetch(path, ctx):
        calls.append(path)
        page = len(calls)
        return 200, _reviews_body(reviews=_thirty(page), next_button=_CURRENT_NEXT if page == 1 else None), "fake"

    monkeypatch.setattr(server, "_fetch_composer", fake_fetch)

    result = await server.ozon_reviews("123", limit=35)

    assert calls == [
        "/product/123/reviews/",
        "/product/123/reviews/?page=2&page_key=CLW0iv0QEgwI-__YzwYQyIylugMYBQ&sort=usefulness_desc",
    ]
    assert result.returned == 35
    assert result.pages_fetched == 2
    assert result.partial is False
    assert result.stop_reason is None
    assert result.sort == "usefulness_desc"


async def test_reviews_reaching_the_limit_is_not_partial_whatever_the_cursor(monkeypatch):
    calls = []

    async def fake_fetch(path, ctx):
        calls.append(path)
        return 200, _reviews_body(reviews=_thirty(1), next_button="?page=2&page_key=abc&sort=unknown_order"), "fake"

    monkeypatch.setattr(server, "_fetch_composer", fake_fetch)

    result = await server.ozon_reviews("123", limit=2)

    assert len(calls) == 1
    assert result.returned == 2
    assert result.partial is False
    assert result.stop_reason is None


@pytest.mark.parametrize("sort", ["recent", "default", "published_at_desc", "usefulness_desc"])
async def test_reviews_default_order_aliases_open_the_plain_first_page(monkeypatch, sort):
    calls = []

    async def fake_fetch(path, ctx):
        calls.append(path)
        return 200, _reviews_body(reviews=_thirty(1)), "fake"

    monkeypatch.setattr(server, "_fetch_composer", fake_fetch)

    result = await server.ozon_reviews("123", limit=1, sort=sort)

    assert calls == ["/product/123/reviews/"]
    assert result.sort == "usefulness_desc"


def test_review_cursor_is_rebuilt_from_validated_parts_only():
    assert server._safe_review_page_path("123", _CURRENT_NEXT) == (
        "/product/123/reviews/?page=2&page_key=CLW0iv0QEgwI-__YzwYQyIylugMYBQ&sort=usefulness_desc"
    )
    for value in (
        "https://evil.invalid/?page=2&page_key=abc&sort=usefulness_desc",
        "?page=2&page_key=../../x&sort=usefulness_desc",
        "?page=2&page_key=abc&sort=evil",
        "?page=0&page_key=abc&sort=usefulness_desc",
    ):
        assert server._safe_review_page_path("123", value) is None


def test_canonical_product_path_rejects_zero_and_oversized_ids() -> None:
    for bad in ("0", "0000", "/product/0/", "https://www.ozon.ru/product/item-0/", "9" * 5000):
        path, err = server._canonical_product_path_from_input(bad)
        assert path is None and err is not None, f"expected reject for {bad[:30]!r}, got {path!r}"
