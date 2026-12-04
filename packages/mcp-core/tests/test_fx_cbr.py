"""Offline requirement tests for official keyless CBR daily FX client (R-FX-CBR).

Fakes used (narrow transport-only):
- ``httpx.MockTransport``: supplies deterministic HTTP status, headers, raw bytes,
  or raises ``httpx.ReadTimeout`` / ``httpx.ConnectError`` without hitting the network.
- Injectable monotonic clock lambda for ``TTLCache``: verifies 12h TTL expiry deterministically.
"""

from __future__ import annotations

import asyncio
import base64
import json
import math
from datetime import date
from pathlib import Path
from typing import Any

import httpx
import pytest
from mcp_core.cache import TTLCache
from mcp_core.errors import (
    BadRequestError,
    NotFoundError,
    ParserDriftError,
    RateLimitedError,
    TransportDownError,
    UpstreamTimeoutError,
)
from mcp_core.fx_cbr import (
    CBR_CACHE_TTL_S,
    CBR_DAILY_URL,
    CbrDailySnapshot,
    convert_cny_to_rub_indicative,
    fetch_cbr_daily_rates,
    get_cbr_rate,
    parse_cbr_daily_xml,
    resolve_eur_rub_rate,
)
from mcp_core.pacing import HostCooldowns

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "cbr_daily.json"
PROVENANCE_PATH = Path(__file__).parent / "fixtures" / "cbr_daily.provenance.json"


def _load_fixture() -> tuple[dict[str, Any], dict[str, Any]]:
    fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    provenance = json.loads(PROVENANCE_PATH.read_text(encoding="utf-8"))
    return fixture, provenance


def _raw_cbr_bytes() -> bytes:
    fixture, _ = _load_fixture()
    return base64.b64decode(fixture["xml_bytes_b64"])


@pytest.mark.req("R-FX-CBR.parse-and-security")
class TestCbrXmlParsing:
    def test_parses_real_captured_bytes_and_str_matching_ground_truth(self) -> None:
        fixture, provenance = _load_fixture()
        truth = provenance["ground_truth"]
        raw = base64.b64decode(fixture["xml_bytes_b64"])

        snap_bytes = parse_cbr_daily_xml(raw)
        snap_str = parse_cbr_daily_xml(fixture["xml"])

        assert snap_bytes.as_of_date == "2026-12-04"
        assert snap_bytes.cbr_date_raw == truth["cbr_date"]
        assert len(snap_bytes.rates) == truth["valute_count"]
        assert snap_str.as_of_date == snap_bytes.as_of_date
        assert len(snap_str.rates) == len(snap_bytes.rates)

        for code in ("EUR", "USD", "CNY", "JPY", "KZT"):
            expected = truth[code]
            rate = snap_bytes.rate_for(code.lower())
            assert rate is not None
            assert rate.char_code == code
            assert rate.nominal == expected["nominal"]
            assert rate.value_rub == pytest.approx(expected["value_rub"], rel=0, abs=1e-6)
            assert rate.rate_rub == pytest.approx(expected["rate_rub"], rel=0, abs=1e-6)
            assert snap_str.rate_for(code) == rate

    def test_nominal_aware_division_preserves_decimal_precision(self) -> None:
        xml = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<ValCurs Date="04.12.2026" name="Foreign Currency Market">'
            "<Valute><CharCode>JPY</CharCode><Nominal>100</Nominal><Name>Иен</Name><Value>51,5162</Value></Valute>"
            "<Valute><CharCode>HUF</CharCode><Nominal>100</Nominal><Name>Форинтов</Name><Value>25,1234</Value></Valute>"
            "</ValCurs>"
        )
        snap = parse_cbr_daily_xml(xml)
        jpy = snap.rate_for("JPY")
        assert jpy is not None
        assert jpy.nominal == 100
        assert jpy.rate_decimal_str == "0.515162"
        assert jpy.rate_rub == pytest.approx(0.515162, rel=0, abs=1e-9)

    @pytest.mark.parametrize(
        "malicious_xml",
        [
            '<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><ValCurs Date="04.12.2026"><Valute><CharCode>EUR</CharCode><Nominal>1</Nominal><Value>&xxe;</Value></Valute></ValCurs>',
            '<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;">]><ValCurs Date="04.12.2026"/>',
            '<?xml version="1.0"?><!doctype ValCurs><ValCurs Date="04.12.2026"/>',
        ],
    )
    def test_refuses_dtd_and_entity_declarations(self, malicious_xml: str) -> None:
        with pytest.raises(ParserDriftError, match=r"DTD|ENTITY"):
            parse_cbr_daily_xml(malicious_xml)

    def test_refuses_utf16_encoded_dtd_via_expat_handler(self) -> None:
        # Bypasses ASCII/latin-1 regex scan; must still be stopped by Expat StartDoctypeDeclHandler!
        utf16_xxe = (
            '<?xml version="1.0" encoding="utf-16"?>'
            '<!DOCTYPE foo [<!ENTITY xxe "boom">]>'
            '<ValCurs Date="04.12.2026"><Valute><CharCode>EUR</CharCode><Nominal>1</Nominal><Value>90,0</Value></Valute></ValCurs>'
        ).encode("utf-16")
        with pytest.raises(ParserDriftError, match=r"DTD|ENTITY"):
            parse_cbr_daily_xml(utf16_xxe)

    def test_refuses_deeply_nested_xml_and_oversized_payload(self) -> None:
        nested = "<a>" * 25 + "x" + "</a>" * 25
        with pytest.raises(ParserDriftError):
            parse_cbr_daily_xml(nested)

        huge = b"<ValCurs Date='04.12.2026'>" + (b" " * 2048) + b"</ValCurs>"
        with pytest.raises(ParserDriftError, match="exceeds"):
            parse_cbr_daily_xml(huge, max_bytes=1024)

    @pytest.mark.parametrize(
        "bad_xml",
        [
            "",
            "<NotValCurs Date='04.12.2026'/>",
            "<ValCurs Date='2026-12-04'><Valute><CharCode>EUR</CharCode><Nominal>1</Nominal><Value>90,0</Value></Valute></ValCurs>",
            "<ValCurs Date='04.12.2026'></ValCurs>",
            "<ValCurs Date='04.12.2026'><Valute><CharCode>EUR</CharCode><Nominal>0</Nominal><Value>90,0</Value></Valute></ValCurs>",
            "<ValCurs Date='04.12.2026'><Valute><CharCode>EUR</CharCode><Nominal>1</Nominal><Value>-5,0</Value></Valute></ValCurs>",
            "<ValCurs Date='04.12.2026'><Valute><CharCode>EUR</CharCode><Nominal>1</Nominal><Value>NaN</Value></Valute></ValCurs>",
            "<ValCurs Date='04.12.2026'><Valute><CharCode>EUR</CharCode><Nominal>"
            + ("9" * 5000)
            + "</Nominal><Value>90,0</Value></Valute></ValCurs>",
            "<ValCurs><Valute><CharCode>EUR</CharCode>",
        ],
    )
    def test_rejects_empty_malformed_or_invalid_xml(self, bad_xml: str) -> None:
        with pytest.raises(ParserDriftError):
            parse_cbr_daily_xml(bad_xml)


@pytest.mark.req("R-FX-CBR.transport-and-cache")
class TestCbrFetchTransportAndCache:
    @pytest.mark.parametrize(
        "bad_url",
        [
            "http://www.cbr.ru/scripts/XML_daily.asp",
            "https://cbr.ru/scripts/XML_daily.asp",
            "https://evil.com/scripts/XML_daily.asp",
            "https://www.cbr.ru.evil.com/scripts/XML_daily.asp",
            "https://www.cbr.ru@evil.com/scripts/XML_daily.asp",
            "https://user:pass@www.cbr.ru/scripts/XML_daily.asp",
            "https://www.cbr.ru\\@evil.com/scripts/XML_daily.asp",
            "https://www.cbr.ru/scripts/XML_daily.asp\r\nX-Injected: 1",
            "https://.www.cbr.ru/scripts/XML_daily.asp",
            "https://www.cbr.ru../scripts/XML_daily.asp",
            "https://www.cbr.ru:8443/scripts/XML_daily.asp",
            "file:///etc/passwd",
            "//www.cbr.ru/scripts/XML_daily.asp",
        ],
    )
    async def test_strict_host_guard_rejects_before_network(self, bad_url: str) -> None:
        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(200, content=_raw_cbr_bytes())

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(BadRequestError):
                await fetch_cbr_daily_rates(url=bad_url, client=client, use_cache=False)
        assert calls == 0

    async def test_refuses_redirects_instead_of_following(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(302, headers={"Location": "https://evil.example/xml"})

        # Even if a caller passes follow_redirects=True, send(..., follow_redirects=False) refuses redirects.
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
            with pytest.raises(TransportDownError) as exc_info:
                await fetch_cbr_daily_rates(client=client, use_cache=False)
        assert exc_info.value.status_code == 302

    async def test_enforces_streaming_body_cap(self) -> None:
        raw = _raw_cbr_bytes()

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=raw)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(TransportDownError, match="exceeded"):
                await fetch_cbr_daily_rates(client=client, max_bytes=256, use_cache=False)

    async def test_catches_timeout_before_transport_error(self) -> None:
        def timeout_handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("timed out")

        def connect_handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection refused")

        async with httpx.AsyncClient(transport=httpx.MockTransport(timeout_handler)) as client:
            with pytest.raises(UpstreamTimeoutError):
                await fetch_cbr_daily_rates(client=client, use_cache=False)

        async with httpx.AsyncClient(transport=httpx.MockTransport(connect_handler)) as client:
            with pytest.raises(TransportDownError):
                await fetch_cbr_daily_rates(client=client, use_cache=False)

    async def test_classifies_429_404_and_5xx(self) -> None:
        def make_client(status: int, headers: dict[str, str] | None = None) -> httpx.AsyncClient:
            return httpx.AsyncClient(
                transport=httpx.MockTransport(lambda req: httpx.Response(status, headers=headers or {}))
            )

        async with make_client(429, {"Retry-After": "120"}) as client:
            cooldowns = HostCooldowns()
            with pytest.raises(RateLimitedError) as exc_429:
                await fetch_cbr_daily_rates(client=client, cooldowns=cooldowns, use_cache=False)
            assert exc_429.value.retry_after_s == 120.0
            # Cooldown recorded -> subsequent call fast-fails without touching transport.
            calls = 0

            def counting_handler(request: httpx.Request) -> httpx.Response:
                nonlocal calls
                calls += 1
                return httpx.Response(200, content=_raw_cbr_bytes())

            async with httpx.AsyncClient(transport=httpx.MockTransport(counting_handler)) as c2:
                with pytest.raises(RateLimitedError):
                    await fetch_cbr_daily_rates(client=c2, cooldowns=cooldowns, use_cache=False)
            assert calls == 0

        async with make_client(404) as client:
            with pytest.raises(NotFoundError):
                await fetch_cbr_daily_rates(client=client, cooldowns=HostCooldowns(), use_cache=False)

        async with make_client(503) as client:
            with pytest.raises(TransportDownError) as exc_503:
                await fetch_cbr_daily_rates(client=client, cooldowns=HostCooldowns(), use_cache=False)
            assert exc_503.value.status_code == 503

    async def test_12h_ttl_cache_coalesces_misses_and_never_caches_failures(self) -> None:
        assert CBR_CACHE_TTL_S == 12 * 3600.0
        now = 1000.0
        cache: TTLCache[CbrDailySnapshot] = TTLCache(ttl_s=CBR_CACHE_TTL_S, clock=lambda: now)
        calls = 0
        fail_first = True

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls, fail_first
            calls += 1
            if fail_first:
                fail_first = False
                return httpx.Response(200, content=b"<ValCurs Date='04.12.2026'></ValCurs>")
            return httpx.Response(200, content=_raw_cbr_bytes())

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            # First call returns empty ValCurs -> ParserDriftError, MUST NOT cache.
            with pytest.raises(ParserDriftError):
                await fetch_cbr_daily_rates(client=client, cache=cache)
            assert len(cache) == 0

            # Second call succeeds and caches; third call within 12h hits cache.
            snap1, cached1 = await fetch_cbr_daily_rates(client=client, cache=cache)
            snap2, cached2 = await fetch_cbr_daily_rates(client=client, cache=cache)
            assert cached1 is False
            assert cached2 is True
            assert snap1 == snap2
            assert calls == 2

            # Advance past 12h TTL -> re-fetches cleanly.
            now += CBR_CACHE_TTL_S + 1.0
            _, cached3 = await fetch_cbr_daily_rates(client=client, cache=cache)
            assert cached3 is False
            assert calls == 3

    async def test_date_req_parameter_formats_cbr_query(self) -> None:
        seen_urls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen_urls.append(str(request.url))
            return httpx.Response(200, content=_raw_cbr_bytes())

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await fetch_cbr_daily_rates(date_req=date(2026, 12, 4), client=client, use_cache=False)

        assert seen_urls == [f"{CBR_DAILY_URL}?date_req=04/12/2026"]

    async def test_single_flight_coalesces_concurrent_misses(self) -> None:
        cache: TTLCache[CbrDailySnapshot] = TTLCache(ttl_s=CBR_CACHE_TTL_S)
        calls = 0
        in_flight = asyncio.Event()
        release = asyncio.Event()

        async def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            in_flight.set()
            await release.wait()
            return httpx.Response(200, content=_raw_cbr_bytes())

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            t1 = asyncio.create_task(fetch_cbr_daily_rates(client=client, cache=cache))
            await in_flight.wait()
            t2 = asyncio.create_task(fetch_cbr_daily_rates(client=client, cache=cache))
            t3 = asyncio.create_task(fetch_cbr_daily_rates(client=client, cache=cache))
            await asyncio.sleep(0)
            release.set()
            results = await asyncio.gather(t1, t2, t3)
        assert calls == 1
        assert sum(1 for _, hit in results if hit) == 2

    async def test_get_cbr_rate_rejects_bad_currency_and_missing_code(self) -> None:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda req: httpx.Response(200, content=_raw_cbr_bytes()))
        ) as client:
            with pytest.raises(BadRequestError):
                await get_cbr_rate("EURO", client=client, use_cache=False)
            with pytest.raises(ParserDriftError, match="missing currency"):
                await get_cbr_rate("ZZZ", client=client, use_cache=False)


@pytest.mark.req("R-FX-CBR.opt-in-no-fabrication")
class TestFxResolutionHelpers:
    async def test_resolve_eur_rub_never_overrides_explicit_and_respects_opt_in(self) -> None:
        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(200, content=_raw_cbr_bytes())

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            # Explicit rate wins even when COMPARE_AUTO_CBR_FX=1 -> 0 network calls.
            res_explicit = await resolve_eur_rub_rate(
                102.5,
                env={"COMPARE_EUR_RUB_RATE": "99.0", "COMPARE_AUTO_CBR_FX": "1"},
                client=client,
            )
            assert res_explicit.rate == 102.5
            assert res_explicit.source == "explicit"
            assert res_explicit.error is None
            assert calls == 0

            # Invalid explicit returns bad_request error, never fetches.
            for bad in (0, -5, True, math.nan, math.inf, "nope"):
                res_bad = await resolve_eur_rub_rate(bad, env={"COMPARE_AUTO_CBR_FX": "1"}, client=client)
                assert res_bad.rate is None
                assert res_bad.error is not None
            assert calls == 0

            # Default (opt-in unset): returns none, 0 network calls.
            res_off = await resolve_eur_rub_rate(None, env={}, client=client)
            assert res_off.rate is None
            assert res_off.source == "none"
            assert calls == 0

            # Env COMPARE_EUR_RUB_RATE takes priority over auto-CBR.
            res_env = await resolve_eur_rub_rate(
                None,
                env={"COMPARE_EUR_RUB_RATE": "95.25", "COMPARE_AUTO_CBR_FX": "1"},
                client=client,
            )
            assert res_env.rate == 95.25
            assert res_env.source == "env"
            assert calls == 0

            # Invalid COMPARE_EUR_RUB_RATE emits warning and never fabricates.
            res_bad_env = await resolve_eur_rub_rate(None, env={"COMPARE_EUR_RUB_RATE": "not-a-rate"}, client=client)
            assert res_bad_env.rate is None
            assert res_bad_env.warning is not None
            assert "invalid_eur_rub_rate" in res_bad_env.warning
            assert calls == 0

            # Opt-in COMPARE_AUTO_CBR_FX=1 fetches official CBR EUR/RUB.
            cache: TTLCache[CbrDailySnapshot] = TTLCache(ttl_s=CBR_CACHE_TTL_S)
            res_cbr = await resolve_eur_rub_rate(None, env={"COMPARE_AUTO_CBR_FX": "1"}, client=client, cache=cache)
            assert res_cbr.rate == pytest.approx(89.9289, rel=0, abs=1e-6)
            assert res_cbr.source == "cbr"
            assert res_cbr.as_of_date == "2026-12-04"
            assert res_cbr.warning is not None and res_cbr.warning.startswith("info:cbr_fx_rate:")
            assert calls == 1

    async def test_resolve_eur_rub_never_fabricates_on_cbr_failure(self) -> None:
        def failing(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("cbr unreachable")

        async with httpx.AsyncClient(transport=httpx.MockTransport(failing)) as client:
            res = await resolve_eur_rub_rate(None, auto_cbr=True, client=client, cache=TTLCache(ttl_s=60.0))

        assert res.rate is None
        assert res.source == "unavailable"
        assert res.error is None
        assert res.warning is not None
        assert "cbr_fx_unavailable" in res.warning
        assert "timeout" in res.warning

    async def test_convert_cny_to_rub_indicative_success_and_honest_failure(self) -> None:
        snap = parse_cbr_daily_xml(_raw_cbr_bytes())

        ok = await convert_cny_to_rub_indicative(100.0, snapshot=snap)
        assert ok.available is True
        assert ok.indicative is True
        assert ok.price_cny == 100.0
        assert ok.cny_rub_rate == pytest.approx(12.4213, rel=0, abs=1e-6)
        assert ok.indicative_price_rub == 1242.13
        assert ok.as_of_date == "2026-12-04"
        assert "indicative" in ok.note.lower()

        # Invalid/non-positive/bool/extreme-overflow CNY price never fabricates 0 or inf.
        for bad in (None, 0, -10, True, math.nan, math.inf, 1e308, 10**400):
            bad_res = await convert_cny_to_rub_indicative(bad, snapshot=snap)
            assert bad_res.available is False
            assert bad_res.indicative_price_rub is None

        # Upstream error preserves source CNY price and never fabricates RUB rate.
        def fail_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(503)

        async with httpx.AsyncClient(transport=httpx.MockTransport(fail_handler)) as client:
            failed = await convert_cny_to_rub_indicative(250.0, client=client, cache=TTLCache(ttl_s=60.0))
        assert failed.available is False
        assert failed.price_cny == 250.0
        assert failed.indicative_price_rub is None
        assert failed.cny_rub_rate is None
        assert failed.error_code == "transport_down"

    async def test_helpers_forward_isolated_cooldowns_without_touching_global_state(self) -> None:
        isolated = HostCooldowns()
        isolated.record("www.cbr.ru", 120.0, reason="rate_limited", status_code=429)
        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(200, content=_raw_cbr_bytes())

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(RateLimitedError):
                await get_cbr_rate("EUR", client=client, cooldowns=isolated, use_cache=False)

            eur_res = await resolve_eur_rub_rate(
                None,
                auto_cbr=True,
                client=client,
                cache=TTLCache(ttl_s=60.0),
                cooldowns=isolated,
            )
            assert eur_res.rate is None
            assert eur_res.source == "unavailable"
            assert eur_res.warning is not None and "rate_limited" in eur_res.warning

            cny_res = await convert_cny_to_rub_indicative(
                100.0,
                client=client,
                cache=TTLCache(ttl_s=60.0),
                cooldowns=isolated,
            )
            assert cny_res.available is False
            assert cny_res.error_code == "rate_limited"
        assert calls == 0
