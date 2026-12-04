"""Tests for the small HTTP helpers in mcp_core.http."""

from __future__ import annotations

import datetime
import time

import httpx
import pytest
from mcp_core.errors import (
    AuthMissingError,
    BadRequestError,
    ConnectorError,
    ErrorCode,
    RateLimitedError,
    TransportDownError,
)
from mcp_core.http import classify_http_error, get_timeout, parse_retry_after


@pytest.mark.req("R-TRANSPORT")
def test_parse_retry_after_reads_seconds():
    assert parse_retry_after("120") == 120.0
    assert parse_retry_after(" 30 ") == 30.0


@pytest.mark.req("R-TRANSPORT")
def test_parse_retry_after_never_returns_a_non_finite_or_negative_delay():
    """The Retry-After header is wire-authored: a hostile or drifted ``1e999``
    must not become an infinite sleep, ``nan`` is no delay at all, and a
    negative delay is a moment in the past — clamp it exactly like the date
    branch already does instead of handing it to a scheduler."""
    assert parse_retry_after("1e999") is None
    assert parse_retry_after("inf") is None
    assert parse_retry_after("nan") is None
    assert parse_retry_after("-5") == 0.0


@pytest.mark.req("R-TRANSPORT")
def test_parse_retry_after_absent_or_junk_is_none():
    assert parse_retry_after(None) is None
    assert parse_retry_after("") is None
    assert parse_retry_after("yesterday-ish") is None


@pytest.mark.req("R-TRANSPORT")
def test_parse_retry_after_parses_http_dates_in_utc(monkeypatch):
    """HTTP-date values (future GMT, past GMT, and naive dates without timezone) use UTC and clamp past dates to 0.0."""
    fixed_now = datetime.datetime(2026, 12, 3, 12, 0, 0, tzinfo=datetime.UTC).timestamp()
    monkeypatch.setattr(time, "time", lambda: fixed_now)

    assert parse_retry_after("Thu, 03 Dec 2026 12:01:30 GMT") == pytest.approx(90.0)
    assert parse_retry_after("Thu, 03 Dec 2026 11:55:00 GMT") == 0.0
    # Naive HTTP-date (missing TZ or -0000): RFC 9110 treats HTTP-date as GMT/UTC, never local TZ.
    assert parse_retry_after("Thu, 03 Dec 2026 12:01:00") == pytest.approx(60.0)
    assert parse_retry_after("Thu, 03 Dec 2026 12:01:00 -0000") == pytest.approx(60.0)
    # Pre-1970 naive date on Windows raises OSError in datetime.timestamp() if left unguarded.
    assert parse_retry_after("Thu, 01 Jan 1960 00:00:00") == 0.0
    assert parse_retry_after("Thu, 01 Jan 1960 00:00:00 GMT") == 0.0


@pytest.mark.req("R-TRANSPORT")
def test_get_timeout_options_and_cache_behavior():
    get_timeout.cache_clear()
    default_t = get_timeout()
    assert isinstance(default_t, httpx.Timeout)
    assert default_t.connect == 5.0
    assert default_t.read == 15.0
    assert default_t.write == 5.0
    assert default_t.pool == 2.0
    # Repeated call with identical arguments returns the cached object.
    assert get_timeout() is default_t

    custom = get_timeout(20.0, connect_s=3.0, read_s=25.0, write_s=4.0, pool_s=1.5)
    assert custom.connect == 3.0
    assert custom.read == 25.0
    assert custom.write == 4.0
    assert custom.pool == 1.5
    assert custom is not default_t


@pytest.mark.req("R-ERRORS")
def test_classify_http_error_covers_every_status_family():
    for status in (401, 403):
        err = classify_http_error(status, provider="wb")
        assert isinstance(err, AuthMissingError)
        assert err.code == ErrorCode.AUTH_MISSING
        assert err.provider == "wb"
        assert str(status) in str(err)

    rate = classify_http_error(429, provider="ozon")
    assert isinstance(rate, RateLimitedError)
    assert rate.code == ErrorCode.RATE_LIMITED
    assert rate.provider == "ozon"
    assert rate.status_code == 429

    rate_default = classify_http_error(429)
    assert isinstance(rate_default, RateLimitedError)
    assert rate_default.provider == "upstream"

    not_found = classify_http_error(404, provider="dns")
    assert isinstance(not_found, ConnectorError)
    assert not_found.code == ErrorCode.NOT_FOUND
    assert not_found.status_code == 404
    assert not_found.provider == "dns"

    long_body = "x" * 300
    bad = classify_http_error(422, provider="avito", body=long_body)
    assert isinstance(bad, BadRequestError)
    assert bad.code == ErrorCode.BAD_REQUEST
    assert "422" in str(bad)
    assert len(str(bad)) < 250

    for status in (500, 502, 503):
        down = classify_http_error(status, provider="lamoda")
        assert isinstance(down, TransportDownError)
        assert down.code == ErrorCode.TRANSPORT_DOWN
        assert down.status_code == status
        assert down.provider == "lamoda"

    unexpected = classify_http_error(302, provider="citilink")
    assert isinstance(unexpected, TransportDownError)
    assert unexpected.status_code == 302
    assert unexpected.provider == "citilink"
