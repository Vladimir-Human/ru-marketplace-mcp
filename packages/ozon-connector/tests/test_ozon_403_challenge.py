"""Offline behavior contracts for Ozon HTTP 403 challenge vs bare-403 handling (#371).

Tests exercise public Ozon MCP tools without importing new internal classifier helpers so
the exact same suite fails on pre-fix code and passes after the fix.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastmcp.exceptions import ToolError
from ozon_connector import server

_SEARCH_FIXTURE = (Path(__file__).resolve().parent / "fixtures" / "search_composer_live.json").read_text(
    encoding="utf-8"
)

_CAPTCHA_SECRET_TOKEN = "abt_secret_leak_check_987654"
_CAPTCHA_URL = f"https://www.ozon.ru/__ozon/abt-complaints/?abt_att={_CAPTCHA_SECRET_TOKEN}"
_JSON_403_CAPTCHA = json.dumps({"error": "blocked", "captchaUrl": _CAPTCHA_URL})
_CF_HTML_403 = (
    "<!doctype html><html><head><title>Just a moment...</title></head>"
    "<body><div id='cf-browser-verification'>Checking</div><script>var cf_chl_opt={};</script></body></html>"
)
_CARD_200_BODY = json.dumps(
    {
        "widgetStates": {
            "webProductHeading-1": json.dumps({"title": "Sample Bit Set"}),
            "webPrice-1": json.dumps({"isAvailable": True, "price": "490 ₽"}),
            "webReviewProductScore-1": json.dumps({"totalScore": 4.9, "reviewsCount": 12}),
        }
    }
)


def _reviews_page(reviews: list[dict], *, next_button: str | None = None) -> str:
    paging: dict[str, object] = {"total": 40}
    if next_button:
        paging["nextButton"] = next_button
    return json.dumps(
        {
            "widgetStates": {
                "webListReviews-1": json.dumps({"paging": paging, "reviews": reviews}),
                "webReviewProductScore-1": json.dumps(
                    {"totalScore": 4.8, "reviewsCount": 40, "score": [{"title": "5 звезд", "value": 40}]}
                ),
            }
        }
    )


@pytest.fixture(autouse=True)
def _clean_ozon_env(monkeypatch: pytest.MonkeyPatch) -> None:
    server._cache.clear()
    monkeypatch.setenv("OZON_API_MODE", "web")
    monkeypatch.setattr(server, "_min_gap", 0.0)


@pytest.mark.req("R-EARLY-BLOCK-HANDOFF.http-403-challenge")
@pytest.mark.parametrize("tool_kind", ["search", "card"])
async def test_ozon_cdp_403_json_captcha_url_is_challenge_required_and_redacted(
    monkeypatch: pytest.MonkeyPatch, tool_kind: str
) -> None:
    monkeypatch.setattr(server, "_fetch_composer", AsyncMock(return_value=(403, _JSON_403_CAPTCHA, "cdp")))
    with pytest.raises(ToolError) as excinfo:
        if tool_kind == "search":
            await server.ozon_search("длинные биты PH00")
        else:
            await server.ozon_card("123456789")
    err = json.loads(str(excinfo.value))
    assert err["error"] == "challenge_required"
    assert err["provider"] == "ozon"
    assert err["requires_user_action"] is True
    assert err["retryable_now"] is False
    assert "marketplace-mcp unblock ozon" in err["user_action"]
    assert _CAPTCHA_SECRET_TOKEN not in str(excinfo.value)
    assert "abt-complaints" not in str(excinfo.value)


@pytest.mark.req("R-EARLY-BLOCK-HANDOFF.http-403-challenge")
async def test_ozon_cdp_403_challenge_html_is_challenge_required_without_html_leak(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(server, "_fetch_composer", AsyncMock(return_value=(403, _CF_HTML_403, "cdp")))
    with pytest.raises(ToolError) as excinfo:
        await server.ozon_search("длинные биты PH00")
    err = json.loads(str(excinfo.value))
    assert err["error"] == "challenge_required"
    assert err["provider"] == "ozon"
    assert err["challenge_type"] == "cloudflare"
    assert "cf_chl_opt" not in str(excinfo.value)


@pytest.mark.req("R-EARLY-BLOCK-HANDOFF.rate-limit", "R-EARLY-BLOCK-HANDOFF.http-403-challenge")
@pytest.mark.parametrize(
    ("body", "expected_present", "forbidden_sub"),
    [
        ("", None, None),
        ("denied", "denied", None),
        ("navigation blocked: HTTP 403", "navigation blocked: HTTP 403", None),
        ("<html><body><h1>403 Forbidden</h1></body></html>", "<html body>", "<h1>"),
        ('{"error": "forbidden", "token": "secret_leak_val"}', "<json body>", "secret_leak_val"),
        (
            "blocked at https://www.ozon.ru/wall?secret=token_leak_777",
            "https://www.ozon.ru/wall?<redacted>",
            "token_leak_777",
        ),
    ],
)
async def test_ozon_bare_403_stays_transport_down_and_sanitizes_detail(
    monkeypatch: pytest.MonkeyPatch,
    body: str,
    expected_present: str | None,
    forbidden_sub: str | None,
) -> None:
    monkeypatch.setattr(server, "_fetch_composer", AsyncMock(return_value=(403, body, "cdp")))
    with pytest.raises(ToolError) as excinfo:
        await server.ozon_search("длинные биты PH00")
    err = json.loads(str(excinfo.value))
    assert err["error"] == "transport_down"
    assert err["status_code"] == 403
    if expected_present is not None:
        assert expected_present in err["message"]
    if forbidden_sub is not None:
        assert forbidden_sub not in str(excinfo.value)


@pytest.mark.req("R-EARLY-BLOCK-HANDOFF.http-403-challenge")
@pytest.mark.parametrize(
    ("tier1_status", "tier1_body"),
    [
        (403, _CF_HTML_403),
        (403, _JSON_403_CAPTCHA),
        (200, _JSON_403_CAPTCHA),
    ],
)
async def test_ozon_tier1_challenge_still_falls_back_to_tier2_cdp(
    monkeypatch: pytest.MonkeyPatch, tier1_status: int, tier1_body: str
) -> None:
    monkeypatch.setattr(server, "_polite_wait", AsyncMock())

    async def fake_runner(func, *args, timeout_s):
        return tier1_status, tier1_body

    cdp_fetch = AsyncMock(return_value=(200, _SEARCH_FIXTURE))
    monkeypatch.setattr(server, "_run_sync_bounded", fake_runner)
    monkeypatch.setattr(server, "_cdp_fetch_json", cdp_fetch)

    result = await server.ozon_search("наушники")
    assert result.status == "success"
    assert result.tier_used == "cdp"
    assert result.count > 0
    cdp_fetch.assert_awaited_once()


@pytest.mark.req("R-EARLY-BLOCK-HANDOFF.http-403-challenge", "R-OZON-CDP-FAILURE-HINT")
async def test_ozon_tier1_challenge_with_unreachable_cdp_reports_start_chrome(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(server, "_polite_wait", AsyncMock())

    async def fake_runner(func, *args, timeout_s):
        return 403, _JSON_403_CAPTCHA

    monkeypatch.setattr(server, "_run_sync_bounded", fake_runner)
    monkeypatch.setattr(server, "_cdp_fetch_json", AsyncMock(side_effect=RuntimeError("connect ECONNREFUSED")))

    with pytest.raises(ToolError) as excinfo:
        await server.ozon_card("123456789")
    err = json.loads(str(excinfo.value))
    assert err["error"] == "transport_down"
    assert "Start Chrome" in err["message"]


@pytest.mark.req("R-EARLY-BLOCK-HANDOFF.http-403-challenge")
async def test_ozon_reviews_page1_403_challenge_raises_and_page2_stays_partial(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(server, "_fetch_composer", AsyncMock(return_value=(403, _JSON_403_CAPTCHA, "cdp")))
    with pytest.raises(ToolError) as excinfo:
        await server.ozon_reviews("123456789", limit=5)
    err = json.loads(str(excinfo.value))
    assert err["error"] == "challenge_required"
    assert _CAPTCHA_SECRET_TOKEN not in str(excinfo.value)

    server._cache.clear()
    page1 = _reviews_page(
        [{"uuid": "r1", "itemId": 123456789, "content": {"comment": "Good", "score": 5}}],
        next_button="?page=2&page_key=abc&sort=usefulness_desc",
    )
    monkeypatch.setattr(
        server,
        "_fetch_composer",
        AsyncMock(side_effect=[(200, page1, "cdp"), (403, _JSON_403_CAPTCHA, "cdp")]),
    )
    partial_res = await server.ozon_reviews("123456789", limit=5)
    assert partial_res.partial is True
    assert partial_res.stop_reason == "blocked"
    assert partial_res.returned == 1
    assert partial_res.last_error is not None
    assert partial_res.last_error.get("challenge_type") == "captcha"
    assert _CAPTCHA_SECRET_TOKEN not in json.dumps(partial_res.last_error)


@pytest.mark.req("R-EARLY-BLOCK-HANDOFF.http-403-challenge")
@pytest.mark.parametrize(
    ("status", "body", "expected_reason"),
    [
        (403, _JSON_403_CAPTCHA, "challenge_required"),
        (403, _CF_HTML_403, "challenge_required"),
        (200, _JSON_403_CAPTCHA, "challenge_required"),
        (403, '{"error": "forbidden"}', "blocked"),
    ],
)
async def test_ozon_selfcheck_classifies_403_and_200_challenges_without_drift(
    monkeypatch: pytest.MonkeyPatch, status: int, body: str, expected_reason: str
) -> None:
    monkeypatch.setattr(server, "_fetch_composer", AsyncMock(return_value=(status, body, "cdp")))
    report = await server.ozon_selfcheck()
    assert report.status == "inconclusive"
    assert report.checks["search"].state == "inconclusive"
    assert report.checks["search"].reason == expected_reason
    assert _CAPTCHA_SECRET_TOKEN not in json.dumps(report.model_dump())


@pytest.mark.req("R-EARLY-BLOCK-HANDOFF.http-403-challenge")
@pytest.mark.parametrize("tool_kind", ["search", "card", "reviews"])
async def test_ozon_200_json_captcha_without_widgets_is_challenge_required_not_drift(
    monkeypatch: pytest.MonkeyPatch, tool_kind: str
) -> None:
    monkeypatch.setattr(server, "_fetch_composer", AsyncMock(return_value=(200, _JSON_403_CAPTCHA, "cdp")))
    with pytest.raises(ToolError) as excinfo:
        if tool_kind == "search":
            await server.ozon_search("длинные биты PH00")
        elif tool_kind == "card":
            await server.ozon_card("123456789")
        else:
            await server.ozon_reviews("123456789")
    err = json.loads(str(excinfo.value))
    assert err["error"] == "challenge_required"
    assert err["provider"] == "ozon"
    assert _CAPTCHA_SECRET_TOKEN not in str(excinfo.value)
