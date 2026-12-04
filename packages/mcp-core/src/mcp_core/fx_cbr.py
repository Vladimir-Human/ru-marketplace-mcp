"""Official keyless Central Bank of Russia (CBR) daily FX reference client.

Fetches official daily reference rates (EUR, USD, CNY, etc. -> RUB) anonymously
from ``https://www.cbr.ru/scripts/XML_daily.asp`` with strict host pinning,
no redirects, bounded streaming reads, DTD/ENTITY-refusing stdlib XML parsing,
and a 12-hour validated in-memory TTL cache.

Never fabricates a fallback rate on failure: unavailable rates surface cleanly
as typed errors or explicit unavailable resolution states.
"""
# START_MODULE_CONTRACT
# PURPOSE: Fetch, parse and cache official CBR daily FX XML rates safely and expose opt-in EUR/RUB and indicative CNY/RUB helpers.
# SCOPE: Anonymous read-only HTTPS GET to www.cbr.ru only; strict stdlib Expat parsing refusing DTD/ENTITY; 12h validated TTLCache; zero rate fabrication.
# DEPENDS: httpx; pydantic; mcp_core.cache,errors,http,kit,logging,redact,transport.http_tier; stdlib datetime,decimal,math,os,re,urllib.parse,xml.parsers.expat.
# LINKS: M-FX-CBR; M-CORE; M-CACHE; M-ERRORS; M-KIT; M-HTTP-TIER; R-FX-CBR; R-CACHE-VALIDATED; R-NO-FABRICATION; R-NAV-HOSTS.invariant.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# CbrRate: Normalized nominal-aware currency rate (per 1 unit in RUB).
# CbrDailySnapshot: Parsed CBR daily rate table keyed by ISO CharCode.
# EurRubResolution: Result of explicit -> env -> opt-in CBR EUR/RUB resolution without fabrication.
# IndicativeCnyConversion: Indicative CNY->RUB reference preserving source CNY price and disclaimer.
# parse_cbr_daily_xml: Pure, DTD/ENTITY-refusing, depth/size-bounded XML parser for CBR XML_daily.asp.
# fetch_cbr_daily_rates: Host-pinned, no-redirect, body-capped, 12h-cached CBR daily XML fetch.
# get_cbr_rate: Retrieve one validated currency rate from CBR without fabricating missing codes.
# cbr_auto_fx_enabled: Read opt-in COMPARE_AUTO_CBR_FX setting cleanly.
# resolve_eur_rub_rate: Resolve explicit > COMPARE_EUR_RUB_RATE > opt-in CBR EUR/RUB rate.
# convert_cny_to_rub_indicative: Compute indicative CNY->RUB reference via CBR without fabricating on failure.
# clear_cbr_cache: Clear the process-local CBR FX TTL cache.
# END_MODULE_MAP

from __future__ import annotations

import datetime as dt
import math
import os
import re
import xml.parsers.expat as expat
from collections.abc import Mapping
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Literal
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, Field

from mcp_core.cache import TTLCache, normalize_cache_key
from mcp_core.errors import (
    BadRequestError,
    ConnectorError,
    NotFoundError,
    ParserDriftError,
    RateLimitedError,
    TransportDownError,
    UpstreamTimeoutError,
)
from mcp_core.http import parse_retry_after
from mcp_core.kit import url_on_hosts
from mcp_core.logging import log_event
from mcp_core.pacing import HostCooldowns, host_cooldowns
from mcp_core.redact import redact_error_text
from mcp_core.transport.http_tier import DEFAULT_USER_AGENT, build_client, proxy_from_env

__all__ = [
    "CBR_ALLOWED_HOSTS",
    "CBR_CACHE_TTL_S",
    "CBR_DAILY_URL",
    "CBR_MAX_BODY_BYTES",
    "CbrDailySnapshot",
    "CbrRate",
    "EurRubResolution",
    "IndicativeCnyConversion",
    "cbr_auto_fx_enabled",
    "clear_cbr_cache",
    "convert_cny_to_rub_indicative",
    "fetch_cbr_daily_rates",
    "get_cbr_rate",
    "parse_cbr_daily_xml",
    "resolve_eur_rub_rate",
]

# START_BLOCK_CONSTANTS_AND_MODELS
CBR_DAILY_URL = "https://www.cbr.ru/scripts/XML_daily.asp"
CBR_ALLOWED_HOSTS: tuple[str, ...] = ("www.cbr.ru",)
CBR_CACHE_TTL_S = 12 * 3600.0
CBR_MAX_BODY_BYTES = 512 * 1024
CBR_TIMEOUT_S = 10.0
CBR_MAX_XML_DEPTH = 16
CBR_MAX_XML_ELEMENTS = 5000

CBR_HEADERS: dict[str, str] = {
    "User-Agent": DEFAULT_USER_AGENT,
    "Accept": "application/xml, text/xml;q=0.9, */*;q=0.8",
    "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
}

_TRUTHY_ENV = frozenset({"1", "true", "yes", "on"})
_CHAR_CODE_RE = re.compile(r"^[A-Z]{3}$")
_DECIMAL_RE = re.compile(r"^\d+(?:[.,]\d+)?$")
_FORBIDDEN_XML_DECL_RE = re.compile(r"<!\s*(?:DOCTYPE|ENTITY|ELEMENT|ATTLIST|NOTATION)\b", re.IGNORECASE)
_CONTROL_OR_SPACE_RE = re.compile(r"[\x00-\x1f\x7f\s]")


class CbrRate(BaseModel):
    """One official CBR daily FX rate normalized to RUB per 1 unit of currency."""

    char_code: str = Field(description="ISO-4217 uppercase 3-letter currency code (e.g. EUR, USD, CNY).")
    num_code: str = Field(default="", description="ISO-4217 numeric code from CBR XML.")
    name: str = Field(default="", description="Russian currency name reported by CBR.")
    nominal: int = Field(gt=0, description="Currency nominal units quoted by CBR (e.g. 1 or 100).")
    value_rub: float = Field(gt=0, description="CBR official RUB value for `nominal` units.")
    rate_rub: float = Field(gt=0, description="Official RUB rate per 1 unit (`value_rub / nominal`).")
    rate_decimal_str: str = Field(description="Exact normalized decimal string for RUB per 1 unit.")


class CbrDailySnapshot(BaseModel):
    """Parsed official CBR daily currency table."""

    as_of_date: str = Field(description="ISO-8601 date (YYYY-MM-DD) reported on ValCurs/@Date.")
    cbr_date_raw: str = Field(description="Original DD.MM.YYYY date string from CBR XML.")
    source: str = Field(default="cbr", description="Rate authority identifier.")
    url: str = Field(default=CBR_DAILY_URL, description="CBR XML endpoint queried.")
    fetched_at: str = Field(default="", description="UTC ISO-8601 timestamp when fetched.")
    rates: dict[str, CbrRate] = Field(default_factory=dict, description="Rates keyed by uppercase ISO CharCode.")

    def rate_for(self, currency: str) -> CbrRate | None:
        code = (currency or "").strip().upper()
        return self.rates.get(code)


class EurRubResolution(BaseModel):
    """Outcome of resolving an EUR/RUB rate without ever fabricating a fallback."""

    rate: float | None = Field(default=None, description="Positive finite EUR/RUB rate, or None if unavailable.")
    source: Literal["explicit", "env", "cbr", "unavailable", "none"] = Field(
        default="none",
        description="Origin of the resolved rate: explicit, env, cbr, unavailable, or none.",
    )
    as_of_date: str | None = Field(default=None, description="CBR rate date (YYYY-MM-DD) when source='cbr'.")
    from_cache: bool = Field(default=False, description="True when served from the 12h in-memory CBR cache.")
    error: str | None = Field(default=None, description="Bad-request validation error for invalid explicit input.")
    warning: str | None = Field(default=None, description="Informational note or diagnostic warning.")


class IndicativeCnyConversion(BaseModel):
    """Indicative CNY -> RUB conversion using official CBR daily rate, preserving native CNY."""

    available: bool = Field(description="True only when both CNY price and official CBR CNY/RUB rate are valid.")
    price_cny: float | None = Field(default=None, description="Original positive CNY price, preserved unchanged.")
    indicative_price_rub: float | None = Field(
        default=None,
        description="Indicative RUB equivalent (price_cny * cny_rub_rate), rounded to 2 decimals; None when unavailable.",
    )
    cny_rub_rate: float | None = Field(
        default=None, description="Official CBR RUB per 1 CNY rate; None when unavailable."
    )
    rate_source: str = Field(default="cbr_daily", description="Authority providing the indicative FX reference.")
    as_of_date: str | None = Field(default=None, description="CBR ValCurs date (YYYY-MM-DD) when available.")
    indicative: bool = Field(
        default=True, description="Always True: reference rate excludes FX spread/shipping/customs."
    )
    note: str = Field(default="", description="Transparent indicative disclaimer or unavailability reason.")
    error_code: str | None = Field(default=None, description="Structured connector error code when CBR fetch failed.")


_cbr_cache: TTLCache[CbrDailySnapshot] = TTLCache(ttl_s=CBR_CACHE_TTL_S, max_entries=16)


def clear_cbr_cache() -> None:
    """Clear the process-local CBR daily FX cache."""
    _cbr_cache.clear()


# END_BLOCK_CONSTANTS_AND_MODELS


# START_BLOCK_SAFE_XML_PARSER
class _UnsafeXmlError(Exception):
    """Raised immediately by Expat handlers on forbidden DTD/ENTITY or structure bounds."""


def _parse_positive_float(raw: object) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        try:
            number = float(raw)
        except OverflowError:
            return None
    elif isinstance(raw, str):
        text = raw.strip()
        if not text or len(text) > 64:
            return None
        try:
            number = float(text)
        except (ValueError, OverflowError):
            return None
    else:
        return None
    return number if math.isfinite(number) and number > 0.0 else None


def _parse_cbr_decimal(raw: str) -> Decimal | None:
    cleaned = raw.strip().replace("\u00a0", "").replace("\u202f", "").replace(" ", "")
    if not cleaned or len(cleaned) > 32 or not _DECIMAL_RE.fullmatch(cleaned):
        return None
    try:
        dec = Decimal(cleaned.replace(",", "."))
    except InvalidOperation:
        return None
    if not dec.is_finite() or dec <= 0:
        return None
    return dec


def _format_decimal_plain(value: Decimal) -> str:
    normalized = value.normalize()
    text = format(normalized, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _parse_cbr_date(raw: str) -> str:
    text = raw.strip()
    try:
        parsed = dt.datetime.strptime(text, "%d.%m.%Y").date()
    except ValueError as exc:
        raise ParserDriftError(f"CBR XML has invalid ValCurs Date attribute: {text!r}", provider="cbr") from exc
    return parsed.isoformat()


def _parse_valute_entry(entry: Mapping[str, str]) -> CbrRate | None:
    code = entry.get("CharCode", "").strip().upper()
    if not _CHAR_CODE_RE.fullmatch(code):
        return None
    nominal_raw = entry.get("Nominal", "").strip()
    if not nominal_raw.isdigit() or len(nominal_raw) > 9:
        return None
    nominal = int(nominal_raw)
    if nominal <= 0:
        return None
    value_dec = _parse_cbr_decimal(entry.get("Value", ""))
    if value_dec is None:
        return None
    unit_dec = value_dec / Decimal(nominal)
    value_f = float(value_dec)
    unit_f = float(unit_dec)
    if not (math.isfinite(value_f) and value_f > 0 and math.isfinite(unit_f) and unit_f > 0):
        return None
    return CbrRate(
        char_code=code,
        num_code=entry.get("NumCode", "").strip(),
        name=entry.get("Name", "").strip(),
        nominal=nominal,
        value_rub=value_f,
        rate_rub=unit_f,
        rate_decimal_str=_format_decimal_plain(unit_dec),
    )


# START_CONTRACT: parse_cbr_daily_xml
# PURPOSE: Parse CBR XML_daily.asp bytes or text into a validated CbrDailySnapshot while refusing DTD/ENTITY and XML bombs.
# INPUTS: Raw bytes (e.g. windows-1251) or decoded str, optional url/fetched_at/max_bytes.
# OUTPUTS: CbrDailySnapshot with nominal-aware positive finite rates.
# SIDE_EFFECTS: None (pure deterministic parsing; raises ParserDriftError on unsafe, empty or malformed XML).
def parse_cbr_daily_xml(
    payload: bytes | str,
    *,
    url: str = CBR_DAILY_URL,
    fetched_at: str = "",
    max_bytes: int = CBR_MAX_BODY_BYTES,
) -> CbrDailySnapshot:
    """Safely parse CBR daily FX XML without allowing DTD, ENTITY, or unbounded nesting."""
    if isinstance(payload, bytes):
        raw_len = len(payload)
        probe_text = payload.decode("latin-1", errors="ignore")
    elif isinstance(payload, str):
        raw_len = len(payload.encode("utf-8"))
        probe_text = payload
    else:
        raise ParserDriftError("CBR XML payload must be bytes or str", provider="cbr")

    if raw_len == 0:
        raise ParserDriftError("CBR XML response body is empty", provider="cbr")
    if raw_len > max_bytes:
        raise ParserDriftError(f"CBR XML payload exceeds {max_bytes} bytes", provider="cbr")
    if _FORBIDDEN_XML_DECL_RE.search(probe_text):
        raise ParserDriftError("CBR XML contains forbidden DTD/ENTITY declaration", provider="cbr")

    stack: list[str] = []
    element_count = 0
    root_tag: str | None = None
    cbr_date_raw = ""
    current_valute: dict[str, list[str]] | None = None
    raw_valutes: list[dict[str, str]] = []

    def _reject_unsafe(*_args: object, **_kwargs: object) -> None:
        raise _UnsafeXmlError("CBR XML contains forbidden DTD/ENTITY construct")

    def _reject_external(*_args: object) -> int:
        raise _UnsafeXmlError("CBR XML contains forbidden external entity reference")

    def _start_element(name: str, attrs: dict[str, str]) -> None:
        nonlocal element_count, root_tag, cbr_date_raw, current_valute
        element_count += 1
        if element_count > CBR_MAX_XML_ELEMENTS:
            raise _UnsafeXmlError(f"CBR XML exceeds {CBR_MAX_XML_ELEMENTS} elements")
        stack.append(name)
        if len(stack) > CBR_MAX_XML_DEPTH:
            raise _UnsafeXmlError(f"CBR XML exceeds nesting depth {CBR_MAX_XML_DEPTH}")
        if len(stack) == 1:
            root_tag = name
            cbr_date_raw = str(attrs.get("Date") or "")
        elif len(stack) == 2 and root_tag == "ValCurs" and name == "Valute":
            current_valute = {}

    def _char_data(data: str) -> None:
        if current_valute is not None and len(stack) == 3:
            field = stack[2]
            if field in {"CharCode", "NumCode", "Nominal", "Name", "Value"}:
                current_valute.setdefault(field, []).append(data)

    def _end_element(name: str) -> None:
        nonlocal current_valute
        if len(stack) == 2 and name == "Valute" and current_valute is not None:
            raw_valutes.append({k: "".join(parts).strip() for k, parts in current_valute.items()})
            current_valute = None
        if stack:
            stack.pop()

    parser = expat.ParserCreate()
    parser.StartDoctypeDeclHandler = _reject_unsafe
    parser.EntityDeclHandler = _reject_unsafe
    parser.UnparsedEntityDeclHandler = _reject_unsafe
    parser.NotationDeclHandler = _reject_unsafe
    parser.ExternalEntityRefHandler = _reject_external
    parser.StartElementHandler = _start_element
    parser.EndElementHandler = _end_element
    parser.CharacterDataHandler = _char_data

    try:
        parser.Parse(payload, True)
    except _UnsafeXmlError as exc:
        raise ParserDriftError(str(exc), provider="cbr") from exc
    except expat.ExpatError as exc:
        raise ParserDriftError(f"CBR XML parse failed: {exc}", provider="cbr") from exc

    if root_tag != "ValCurs":
        raise ParserDriftError(f"CBR XML unexpected root element: {root_tag!r}", provider="cbr")
    as_of_date = _parse_cbr_date(cbr_date_raw)

    rates: dict[str, CbrRate] = {}
    for entry in raw_valutes:
        parsed_rate = _parse_valute_entry(entry)
        if parsed_rate is not None:
            rates[parsed_rate.char_code] = parsed_rate

    if not rates:
        raise ParserDriftError("CBR XML contained no valid currency rates", provider="cbr")

    return CbrDailySnapshot(
        as_of_date=as_of_date,
        cbr_date_raw=cbr_date_raw.strip(),
        url=url,
        fetched_at=fetched_at,
        rates=rates,
    )


# END_CONTRACT: parse_cbr_daily_xml
# END_BLOCK_SAFE_XML_PARSER


# START_BLOCK_HTTP_FETCH_AND_CACHE
def _validate_cbr_url(url: str) -> str:
    """Enforce HTTPS on www.cbr.ru exclusively, rejecting userinfo, backslashes and control chars."""
    if not isinstance(url, str):
        raise BadRequestError("CBR URL must be a string")
    cleaned = url.strip()
    if not cleaned or _CONTROL_OR_SPACE_RE.search(cleaned):
        raise BadRequestError("CBR URL must not be blank or contain whitespace/control characters")
    try:
        parts = urlsplit(cleaned)
        _ = parts.port
    except ValueError as exc:
        raise BadRequestError(f"CBR URL is malformed: {exc}") from exc
    if parts.scheme != "https" or parts.username is not None or parts.password is not None:
        raise BadRequestError("CBR FX client allows HTTPS URLs on www.cbr.ru without credentials only")
    raw_host = parts.hostname or ""
    if not raw_host or raw_host.startswith(".") or ".." in raw_host:
        raise BadRequestError("CBR FX client rejects malformed hostname labels")
    if parts.port not in (None, 443):
        raise BadRequestError("CBR FX client allows standard HTTPS port 443 only")
    if not url_on_hosts(cleaned, CBR_ALLOWED_HOSTS, allow_schemeless=False):
        raise BadRequestError("CBR FX client allows only host www.cbr.ru")
    return cleaned


def _is_valid_snapshot(snapshot: CbrDailySnapshot) -> bool:
    return bool(snapshot.as_of_date and snapshot.rates)


def _build_request_url(url: str, date_req: dt.date | None) -> str:
    validated = _validate_cbr_url(url)
    if date_req is None:
        return validated
    sep = "&" if "?" in validated else "?"
    return _validate_cbr_url(f"{validated}{sep}date_req={date_req.strftime('%d/%m/%Y')}")


# START_CONTRACT: fetch_cbr_daily_rates
# PURPOSE: Fetch and parse official CBR daily FX rates with strict host guard, no redirects, streaming byte cap and 12h validated cache.
# INPUTS: Optional url/date_req, optional injected httpx.AsyncClient, optional TTLCache, timeout_s, max_bytes, use_cache.
# OUTPUTS: (CbrDailySnapshot, from_cache) tuple; raises typed ConnectorError on failure and never caches failed/empty parses.
# SIDE_EFFECTS: Anonymous read-only HTTPS GET to www.cbr.ru on cache miss; updates process-local TTL cache on validated success.
async def fetch_cbr_daily_rates(
    *,
    url: str = CBR_DAILY_URL,
    date_req: dt.date | None = None,
    client: httpx.AsyncClient | None = None,
    cache: TTLCache[CbrDailySnapshot] | None = None,
    cooldowns: HostCooldowns | None = None,
    timeout_s: float = CBR_TIMEOUT_S,
    max_bytes: int = CBR_MAX_BODY_BYTES,
    use_cache: bool = True,
) -> tuple[CbrDailySnapshot, bool]:
    """Fetch official CBR daily FX rates with 12h validated in-memory caching."""
    request_url = _build_request_url(url, date_req)
    active_cache = _cbr_cache if cache is None else cache
    active_cooldowns = host_cooldowns() if cooldowns is None else cooldowns
    cache_key = normalize_cache_key("cbr_daily_fx", request_url)

    async def _fetch_once() -> CbrDailySnapshot:
        raw_bytes = await _download_cbr_bytes(
            request_url,
            client=client,
            cooldowns=active_cooldowns,
            timeout_s=timeout_s,
            max_bytes=max_bytes,
        )
        fetched_at = dt.datetime.now(dt.UTC).isoformat().replace("+00:00", "Z")
        snapshot = parse_cbr_daily_xml(raw_bytes, url=request_url, fetched_at=fetched_at, max_bytes=max_bytes)
        log_event("fx_cbr.fetched", as_of_date=snapshot.as_of_date, currencies=len(snapshot.rates))
        return snapshot

    if not use_cache:
        return await _fetch_once(), False
    return await active_cache.get_or_fetch_with_status(cache_key, _fetch_once, cache_if=_is_valid_snapshot)


# END_CONTRACT: fetch_cbr_daily_rates


async def _download_cbr_bytes(
    request_url: str,
    *,
    client: httpx.AsyncClient | None,
    cooldowns: HostCooldowns,
    timeout_s: float,
    max_bytes: int,
) -> bytes:
    """Stream raw bytes from www.cbr.ru with follow_redirects=False, HostCooldowns and hard byte cap."""
    active_cd = cooldowns.active("www.cbr.ru")
    if active_cd is not None:
        raise RateLimitedError("cbr", retry_after_s=active_cd.remaining_s)

    owns_client = client is None
    active_client = (
        build_client(
            timeout_s=timeout_s,
            headers=CBR_HEADERS,
            proxy=proxy_from_env("CBR_PROXY"),
            follow_redirects=False,
        )
        if client is None
        else client
    )
    try:
        request = active_client.build_request("GET", request_url, headers=CBR_HEADERS)
        try:
            response = await active_client.send(request, stream=True, follow_redirects=False)
        except httpx.TimeoutException as exc:
            raise UpstreamTimeoutError("CBR daily FX request timed out", provider="cbr") from exc
        except httpx.TransportError as exc:
            raise TransportDownError(
                redact_error_text(f"CBR daily FX transport error ({type(exc).__name__}): {exc}"),
                provider="cbr",
            ) from exc

        try:
            status = response.status_code
            if 300 <= status < 400:
                raise TransportDownError(
                    f"CBR daily FX refused redirect (HTTP {status})",
                    provider="cbr",
                    status_code=status,
                )
            if status == 429:
                retry_after = parse_retry_after(response.headers.get("retry-after"))
                if retry_after is not None and retry_after > 0:
                    cooldowns.record("www.cbr.ru", retry_after, reason="rate_limited", status_code=429)
                raise RateLimitedError("cbr", retry_after_s=retry_after)
            if status == 404:
                raise NotFoundError("CBR daily FX endpoint returned HTTP 404", provider="cbr")
            if status != 200:
                raise TransportDownError(
                    f"CBR daily FX returned HTTP {status}",
                    provider="cbr",
                    status_code=status,
                )
            cooldowns.clear("www.cbr.ru")
            chunks: list[bytes] = []
            total = 0
            try:
                async for chunk in response.aiter_bytes():
                    total += len(chunk)
                    if total > max_bytes:
                        raise TransportDownError(
                            f"CBR daily FX response body exceeded {max_bytes} bytes",
                            provider="cbr",
                        )
                    chunks.append(chunk)
            except httpx.TimeoutException as exc:
                raise UpstreamTimeoutError("CBR daily FX stream timed out", provider="cbr") from exc
            except httpx.TransportError as exc:
                raise TransportDownError(
                    redact_error_text(f"CBR daily FX stream error ({type(exc).__name__}): {exc}"),
                    provider="cbr",
                ) from exc
            return b"".join(chunks)
        finally:
            await response.aclose()
    finally:
        if owns_client:
            await active_client.aclose()


async def get_cbr_rate(
    currency: str,
    *,
    url: str = CBR_DAILY_URL,
    date_req: dt.date | None = None,
    client: httpx.AsyncClient | None = None,
    cache: TTLCache[CbrDailySnapshot] | None = None,
    cooldowns: HostCooldowns | None = None,
    timeout_s: float = CBR_TIMEOUT_S,
    use_cache: bool = True,
) -> tuple[CbrRate, CbrDailySnapshot, bool]:
    """Return ``(rate, snapshot, from_cache)`` for a validated 3-letter ISO currency code."""
    code = (currency or "").strip().upper()
    if not _CHAR_CODE_RE.fullmatch(code):
        raise BadRequestError(f"currency must be a 3-letter ISO-4217 code, got {currency!r}")
    snapshot, from_cache = await fetch_cbr_daily_rates(
        url=url,
        date_req=date_req,
        client=client,
        cache=cache,
        cooldowns=cooldowns,
        timeout_s=timeout_s,
        use_cache=use_cache,
    )
    rate = snapshot.rate_for(code)
    if rate is None:
        raise ParserDriftError(f"CBR daily XML missing currency {code}", provider="cbr")
    return rate, snapshot, from_cache


# END_BLOCK_HTTP_FETCH_AND_CACHE


# START_BLOCK_OPT_IN_HELPERS
def cbr_auto_fx_enabled(env: Mapping[str, str] | None = None) -> bool:
    """Return True only when ``COMPARE_AUTO_CBR_FX`` is explicitly set to a truthy value."""
    source = os.environ if env is None else env
    raw = (source.get("COMPARE_AUTO_CBR_FX") or "").strip().lower()
    return raw in _TRUTHY_ENV


async def resolve_eur_rub_rate(
    explicit: object = None,
    *,
    env_raw: str | None = None,
    auto_cbr: bool | None = None,
    env: Mapping[str, str] | None = None,
    client: httpx.AsyncClient | None = None,
    cache: TTLCache[CbrDailySnapshot] | None = None,
    cooldowns: HostCooldowns | None = None,
    timeout_s: float = CBR_TIMEOUT_S,
) -> EurRubResolution:
    """Resolve EUR/RUB: explicit parameter -> COMPARE_EUR_RUB_RATE -> opt-in CBR daily rate.

    Never overrides a valid caller-supplied rate and never fabricates a fallback on failure.
    """
    if explicit is not None:
        parsed = _parse_positive_float(explicit)
        if parsed is None:
            return EurRubResolution(
                rate=None,
                source="unavailable",
                error="eur_rub_rate must be a finite positive number",
            )
        return EurRubResolution(rate=parsed, source="explicit")

    source_env = os.environ if env is None else env
    raw_env_rate = source_env.get("COMPARE_EUR_RUB_RATE") if env_raw is None else env_raw
    if raw_env_rate is not None and raw_env_rate.strip():
        parsed = _parse_positive_float(raw_env_rate)
        if parsed is None:
            return EurRubResolution(
                rate=None,
                source="unavailable",
                warning="invalid_eur_rub_rate: COMPARE_EUR_RUB_RATE must be a finite positive number; ignored",
            )
        return EurRubResolution(rate=parsed, source="env")

    use_cbr = cbr_auto_fx_enabled(source_env) if auto_cbr is None else bool(auto_cbr)
    if not use_cbr:
        return EurRubResolution(rate=None, source="none")

    try:
        rate, snapshot, from_cache = await get_cbr_rate(
            "EUR",
            client=client,
            cache=cache,
            cooldowns=cooldowns,
            timeout_s=timeout_s,
        )
    except ConnectorError as exc:
        return EurRubResolution(
            rate=None,
            source="unavailable",
            warning=f"cbr_fx_unavailable: {exc.code.value}: {redact_error_text(str(exc))}",
        )
    return EurRubResolution(
        rate=rate.rate_rub,
        source="cbr",
        as_of_date=snapshot.as_of_date,
        from_cache=from_cache,
        warning=f"info:cbr_fx_rate: EUR/RUB {rate.rate_rub:.4f} (official CBR {snapshot.as_of_date})",
    )


async def convert_cny_to_rub_indicative(
    price_cny: object,
    *,
    snapshot: CbrDailySnapshot | None = None,
    client: httpx.AsyncClient | None = None,
    cache: TTLCache[CbrDailySnapshot] | None = None,
    cooldowns: HostCooldowns | None = None,
    timeout_s: float = CBR_TIMEOUT_S,
) -> IndicativeCnyConversion:
    """Return an indicative CNY -> RUB reference via official CBR rates, preserving native CNY.

    Never fabricates a fallback rate on failure or invalid input.
    """
    valid_cny = _parse_positive_float(price_cny)
    if valid_cny is None:
        return IndicativeCnyConversion(
            available=False,
            price_cny=None,
            indicative_price_rub=None,
            note="CNY price missing or invalid; indicative RUB reference unavailable",
        )

    if snapshot is not None:
        rate = snapshot.rate_for("CNY")
        if rate is None:
            return IndicativeCnyConversion(
                available=False,
                price_cny=valid_cny,
                indicative_price_rub=None,
                error_code="parser_drift",
                note="CBR snapshot missing CNY rate; keeping native CNY price without conversion",
            )
        active_snapshot = snapshot
    else:
        try:
            rate, active_snapshot, _ = await get_cbr_rate(
                "CNY",
                client=client,
                cache=cache,
                cooldowns=cooldowns,
                timeout_s=timeout_s,
            )
        except ConnectorError as exc:
            return IndicativeCnyConversion(
                available=False,
                price_cny=valid_cny,
                indicative_price_rub=None,
                error_code=exc.code.value,
                note=f"CBR CNY/RUB rate unavailable ({exc.code.value}); keeping native CNY price without conversion",
            )

    try:
        converted = (Decimal(str(valid_cny)) * Decimal(rate.rate_decimal_str)).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        converted_float = float(converted)
    except (InvalidOperation, OverflowError, ValueError):
        return IndicativeCnyConversion(
            available=False,
            price_cny=valid_cny,
            indicative_price_rub=None,
            cny_rub_rate=rate.rate_rub,
            as_of_date=active_snapshot.as_of_date,
            note="CNY price overflowed conversion bounds; keeping native CNY price without conversion",
        )
    if not math.isfinite(converted_float) or converted_float <= 0.0:
        return IndicativeCnyConversion(
            available=False,
            price_cny=valid_cny,
            indicative_price_rub=None,
            cny_rub_rate=rate.rate_rub,
            as_of_date=active_snapshot.as_of_date,
            note="CNY conversion produced a non-finite or non-positive value; keeping native CNY price",
        )
    return IndicativeCnyConversion(
        available=True,
        price_cny=valid_cny,
        indicative_price_rub=converted_float,
        cny_rub_rate=rate.rate_rub,
        as_of_date=active_snapshot.as_of_date,
        indicative=True,
        note=(
            f"Indicative CBR reference ({active_snapshot.as_of_date}, 1 CNY = {rate.rate_rub:.4f} RUB); "
            "excludes bank FX spread, shipping and customs duty"
        ),
    )


# END_BLOCK_OPT_IN_HELPERS
