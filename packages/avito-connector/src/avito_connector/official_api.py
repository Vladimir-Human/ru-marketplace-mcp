"""Opt-in read-only Avito Official OAuth2 API adapter.

Active ONLY when the operator supplies ``AVITO_CLIENT_ID`` and
``AVITO_CLIENT_SECRET`` at runtime (or sets ``AVITO_API_MODE=official``).
When unset in default ``auto`` mode, every helper returns ``(None, None)``
immediately with zero network calls so keyless CDP/HTTP behavior is unchanged.

Verified official endpoints (developers.avito.ru, read-only):
- ``POST https://api.avito.ru/token`` (OAuth2 ``client_credentials``)
- ``GET  https://api.avito.ru/core/v1/accounts/self``
- ``GET  https://api.avito.ru/core/v1/items``
- ``GET  https://api.avito.ru/core/v1/accounts/{user_id}/items/{item_id}/``
- ``GET  https://api.avito.ru/ratings/v1/info``

Privacy & scope honesty: Avito API reads ONLY the authenticated account's own
listings and rating summary. Email, phone, and private-person names are NEVER
exposed (``avito_connector.privacy.public_seller_name`` enforces company/shop
name disclosure). Access tokens stay strictly in memory.
"""

# START_MODULE_CONTRACT
# PURPOSE: Adapt opt-in read-only Avito OAuth2 API endpoints into Avito public MCP response models.
# SCOPE: Account-owned item card, seller profile and own-listings search over api.avito.ru with in-memory token cache.
# DEPENDS: httpx; mcp_core.errors,official_api,resilience,logging; avito_connector.models_output,parse,privacy,settings.
# LINKS: M-AVITO-OFFICIAL; M-AVITO; M-AVITO-PRIVACY; M-OFFICIAL-API; R-OFFICIAL-API-OPTIN; R-NO-FABRICATION; R-NO-PERSONAL-DATA.avito.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# clear_caches: Reset process-local OAuth2 token cache for tests.
# try_card: Read an account-owned item via /core/v1/items and /core/v1/accounts/{uid}/items/{id}/.
# try_seller: Read the authenticated seller account via /core/v1/accounts/self and /ratings/v1/info.
# try_search: Search authenticated account's own listings in official mode; stay web/CDP in auto mode with an info note.
# END_MODULE_MAP

from __future__ import annotations

import logging
from typing import Any, Literal

import httpx
from mcp_core import resilience as R
from mcp_core.errors import (
    AuthMissingError,
    ConnectorError,
    NotFoundError,
    ParserDriftError,
    PermissionDeniedError,
    raise_tool_error,
)
from mcp_core.logging import log_event
from mcp_core.official_api import (
    ApiMode,
    OAuth2ClientCredentialsCache,
    read_secret_env,
    request_json,
    resolve_api_mode,
    should_use_official,
)

from avito_connector.models_output import (
    AvitoCardResponse,
    AvitoSearchItemOut,
    AvitoSearchResponse,
    AvitoSellerOut,
    AvitoSellerResponse,
    MetaOut,
)
from avito_connector.parse import SITE_BASE, _avito_page_link, seller_handle
from avito_connector.privacy import public_seller_name
from avito_connector.settings import AvitoSettings

OFFICIAL_HOSTS: frozenset[str] = frozenset({"api.avito.ru"})
_BASE = "https://api.avito.ru"
_TOKEN_URL = f"{_BASE}/token"
_SELF_URL = f"{_BASE}/core/v1/accounts/self"
_ITEMS_URL = f"{_BASE}/core/v1/items"
_RATINGS_INFO_URL = f"{_BASE}/ratings/v1/info"
_ENV_HINT = "AVITO_CLIENT_ID and AVITO_CLIENT_SECRET"
_SCOPE_NOTE = (
    "info:official_api_scope: Avito official API reads only the authenticated account's own listings and profile"
)
_TOKEN_CACHE = OAuth2ClientCredentialsCache()


def clear_caches() -> None:
    """Clear in-memory OAuth2 access tokens."""
    _TOKEN_CACHE.clear()


def _build_client(*, timeout_s: float, proxy: str | None) -> httpx.AsyncClient | None:
    """Seam for offline MockTransport injection; returns None in prod so request_json owns its client."""
    return None


def _resolve(settings: AvitoSettings) -> tuple[ApiMode, str, str]:
    mode = resolve_api_mode(settings.api_mode, "AVITO_API_MODE")
    client_id = read_secret_env(None, "AVITO_CLIENT_ID")
    client_secret = read_secret_env(None, "AVITO_CLIENT_SECRET")
    return mode, client_id, client_secret


async def _authed_get(
    url: str,
    settings: AvitoSettings,
    client_id: str,
    client_secret: str,
    *,
    params: dict[str, Any] | None = None,
    proxy: str | None,
    client: httpx.AsyncClient | None,
) -> Any:
    token = await _TOKEN_CACHE.get_token(
        _TOKEN_URL,
        client_id=client_id,
        client_secret=client_secret,
        allowed_hosts=OFFICIAL_HOSTS,
        provider="avito",
        timeout_s=settings.timeout,
        proxy=proxy,
        client=client,
    )
    try:
        resp = await request_json(
            "GET",
            url,
            allowed_hosts=OFFICIAL_HOSTS,
            provider="avito",
            headers={"Authorization": f"Bearer {token}"},
            params=params,
            timeout_s=settings.timeout,
            max_bytes=settings.max_body_bytes,
            proxy=proxy,
            client=client,
            extra_secrets=(client_id, client_secret, token),
        )
        return resp.data
    except AuthMissingError:
        _TOKEN_CACHE.invalidate(_TOKEN_URL, client_id, client_secret)
        raise


def _extract_resources(data: Any) -> list[dict[str, Any]]:
    if not isinstance(data, dict):
        raise ParserDriftError("Avito /core/v1/items response is not a JSON object", provider="avito")
    resources = data.get("resources")
    if resources is None and isinstance(data.get("data"), dict):
        resources = data["data"].get("resources")
    if not isinstance(resources, list):
        raise ParserDriftError("Avito /core/v1/items response missing resources list", provider="avito")
    return [row for row in resources if isinstance(row, dict)]


def _map_availability(status: Any) -> tuple[Literal["active", "reserved", "unknown"], list[str]]:
    norm = str(status or "").strip().lower()
    if norm == "active":
        return "active", ["official_api:status=active"]
    if norm:
        return "unknown", [f"official_api:status={norm}"]
    return "unknown", []


def _extract_self_account(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict) or R.coerce_int(data.get("id")) is None:
        raise ParserDriftError("Avito /core/v1/accounts/self response missing numeric id", provider="avito")
    return data


def _seller_matches_self(requested_url: str, requested_id: str | None, account: dict[str, Any]) -> bool:
    acc_id = str(R.coerce_int(account.get("id")) or "")
    profile_url = str(account.get("profile_url") or "")
    self_handle = seller_handle(profile_url) if profile_url else None
    candidates = {c.casefold() for c in (acc_id, f"user/{acc_id}", self_handle or "") if c}
    if requested_id and requested_id.casefold() in candidates:
        return True
    return bool(profile_url and requested_url.rstrip("/").casefold() == profile_url.rstrip("/").casefold())


# START_BLOCK_PUBLIC_ADAPTERS


async def try_card(
    settings: AvitoSettings,
    item_id: int,
    fallback_url: str,
    photos: int,
    *,
    proxy: str | None,
) -> tuple[AvitoCardResponse | None, str | None]:
    """Attempt avito_card via Avito official /core/v1/items + /core/v1/accounts/{uid}/items/{id}/."""
    try:
        mode, client_id, client_secret = _resolve(settings)
        if not should_use_official(mode, bool(client_id and client_secret), provider="avito", env_hint=_ENV_HINT):
            return None, None
        client = _build_client(timeout_s=settings.timeout, proxy=proxy)
        account = _extract_self_account(
            await _authed_get(_SELF_URL, settings, client_id, client_secret, proxy=proxy, client=client)
        )
        user_id = R.coerce_int(account.get("id"))
        items_data = await _authed_get(
            _ITEMS_URL,
            settings,
            client_id,
            client_secret,
            params={"per_page": 100, "page": 1, "status": "active,old,blocked,removed"},
            proxy=proxy,
            client=client,
        )
        resources = _extract_resources(items_data)
        matched = next((r for r in resources if R.coerce_int(r.get("id")) == item_id), None)
        detail: dict[str, Any] = {}
        if user_id is not None and matched is not None:
            try:
                raw_detail = await _authed_get(
                    f"{_BASE}/core/v1/accounts/{user_id}/items/{item_id}/",
                    settings,
                    client_id,
                    client_secret,
                    proxy=proxy,
                    client=client,
                )
                if isinstance(raw_detail, dict):
                    detail = raw_detail
            except NotFoundError:
                detail = {}
        if matched is None:
            if mode == "auto":
                return (
                    None,
                    "info:official_api_fallback: item not in authenticated Avito account; read via CDP",
                )
            raise NotFoundError(
                f"Avito item {item_id} was not found in the authenticated account's listings",
                provider="avito",
            )
        status_str = detail.get("status") or matched.get("status")
        if str(status_str or "").strip().lower() in {"removed", "closed", "blocked", "rejected"}:
            raise NotFoundError(f"Avito item {item_id} is closed/inactive (status={status_str})", provider="avito")
        availability, evidence = _map_availability(status_str)
        price_rub = R.coerce_price(matched.get("price"))
        item_url = (
            _avito_page_link(detail.get("url") or matched.get("url"))
            or _avito_page_link(fallback_url)
            or f"{SITE_BASE}/{item_id}"
        )
        profile_url = _avito_page_link(account.get("profile_url"))
        is_company = str(account.get("type") or "").strip().lower() == "company" or (
            bool(profile_url) and "/brands/" in (profile_url or "")
        )
        seller = AvitoSellerOut(
            name=public_seller_name(account.get("name"), is_company or None, profile_url),
            seller_id=seller_handle(profile_url) or (f"user/{user_id}" if user_id else None),
            is_company=True if is_company else None,
            profile_url=profile_url,
        )
        title_val = str(matched.get("title") or "") or None
        warnings = [*R.validate_offer({"title": title_val, "price_rub": price_rub}), _SCOPE_NOTE]
        if photos > 0:
            warnings.append("info:official_api_no_photos: Avito official API does not expose gallery photo URLs")
        log_event("[M-AVITO-OFFICIAL][BLOCK_PUBLIC_ADAPTERS] avito_card.done", level=logging.DEBUG, item_id=item_id)
        card = AvitoCardResponse(
            status="success",
            item_id=item_id,
            title=title_val,
            price_rub=price_rub,
            location=str(matched.get("address") or "") or None,
            posted_at=str(detail.get("start_time") or "") or None,
            seller=seller,
            url=item_url,
            tier_used="official_api",
            availability=availability,
            availability_evidence=evidence,
            photos_status=None,
        )
        card.meta = MetaOut(
            source="avito_card",
            healthy=not R.health_warnings(warnings),
            warnings=warnings,
            source_tier="official_api",
        )
        return card, None
    except ConnectorError as exc:
        raise_tool_error(exc)


async def try_seller(
    settings: AvitoSettings,
    requested_url: str,
    requested_id: str | None,
    *,
    proxy: str | None,
) -> tuple[AvitoSellerResponse | None, str | None]:
    """Attempt avito_seller via Avito official /core/v1/accounts/self + /ratings/v1/info."""
    try:
        mode, client_id, client_secret = _resolve(settings)
        if not should_use_official(mode, bool(client_id and client_secret), provider="avito", env_hint=_ENV_HINT):
            return None, None
        client = _build_client(timeout_s=settings.timeout, proxy=proxy)
        account = _extract_self_account(
            await _authed_get(_SELF_URL, settings, client_id, client_secret, proxy=proxy, client=client)
        )
        if not _seller_matches_self(requested_url, requested_id, account):
            if mode == "auto":
                return (
                    None,
                    "info:official_api_fallback: requested seller is not the authenticated Avito account; read via CDP",
                )
            raise NotFoundError(
                "requested seller does not match the authenticated Avito account (/core/v1/accounts/self)",
                provider="avito",
            )
        rating_score: float | None = None
        rating_count: int | None = None
        warnings: list[str] = [_SCOPE_NOTE]
        try:
            rating_data = await _authed_get(
                _RATINGS_INFO_URL, settings, client_id, client_secret, proxy=proxy, client=client
            )
            if isinstance(rating_data, dict) and isinstance(rating_data.get("rating"), dict):
                r_obj = rating_data["rating"]
                rating_score = R.coerce_rating(r_obj.get("score"))
                rating_count = R.coerce_int(r_obj.get("reviewsCount", r_obj.get("reviews_count")))
        except PermissionDeniedError:
            warnings.append("info:official_api_ratings_unavailable: Avito /ratings/v1/info scope denied")
        profile_url = _avito_page_link(account.get("profile_url")) or requested_url
        is_company = str(account.get("type") or "").strip().lower() == "company" or (
            bool(profile_url) and "/brands/" in profile_url
        )
        seller = AvitoSellerOut(
            name=public_seller_name(account.get("name"), is_company or None, profile_url),
            seller_id=seller_handle(profile_url) or requested_id,
            is_company=True if is_company else None,
            rating_score=rating_score,
            rating_count=rating_count,
            profile_url=profile_url,
        )
        seller_resp = AvitoSellerResponse(
            status="success",
            seller=seller,
            active_items=None,
            tier_used="official_api",
        )
        seller_resp.meta = MetaOut(
            source="avito_seller",
            healthy=not R.health_warnings(warnings),
            warnings=warnings,
            source_tier="official_api",
        )
        return seller_resp, None
    except ConnectorError as exc:
        raise_tool_error(exc)


async def try_search(
    settings: AvitoSettings,
    query: str,
    page: int,
    location_id: str,
    include_inactive: bool,
    *,
    proxy: str | None,
) -> tuple[AvitoSearchResponse | None, str | None]:
    """Handle avito_search routing: public web/CDP in auto mode, own-listings filter in official mode."""
    try:
        mode, client_id, client_secret = _resolve(settings)
        if not should_use_official(mode, bool(client_id and client_secret), provider="avito", env_hint=_ENV_HINT):
            return None, None
        if mode == "auto":
            return (
                None,
                "info:official_api_unsupported: Avito official API lists only the authenticated account's own ads, "
                "not public Avito search; used web/CDP",
            )
        client = _build_client(timeout_s=settings.timeout, proxy=proxy)
        items_data = await _authed_get(
            _ITEMS_URL,
            settings,
            client_id,
            client_secret,
            params={"per_page": 100, "page": page, "status": "active,old"},
            proxy=proxy,
            client=client,
        )
        resources = _extract_resources(items_data)
        needle = query.strip().casefold()
        out_items: list[AvitoSearchItemOut] = []
        excluded_inactive = 0
        for row in resources:
            title = str(row.get("title") or "")
            addr = str(row.get("address") or "")
            cat_name = str(row["category"].get("name") or "") if isinstance(row.get("category"), dict) else ""
            if needle and needle not in f"{title} {addr} {cat_name}".casefold():
                continue
            avail, _ = _map_availability(row.get("status"))
            if not include_inactive and avail != "active":
                excluded_inactive += 1
                continue
            out_items.append(
                AvitoSearchItemOut(
                    item_id=R.coerce_int(row.get("id")),
                    title=title or None,
                    price_rub=R.coerce_price(row.get("price")),
                    url=_avito_page_link(row.get("url")),
                    location=addr or None,
                    availability=avail,
                )
            )
        warnings = R.validate_items([it.model_dump() for it in out_items], require_title=True) if out_items else []
        warnings.append(
            "info:official_api_seller_catalog_only: Avito official API searched only the authenticated account's own "
            "listings, not public Avito"
        )
        warnings.append(
            "info:official_api_partial_catalog: Avito /core/v1/items scans one page (up to 100 own listings) "
            "without an upstream match total; total_count is omitted"
        )
        search_resp = AvitoSearchResponse(
            status="success",
            query=query,
            page=page,
            location_id=location_id,
            tier_used="official_api",
            count=len(out_items),
            total_count=None,
            items=out_items,
            excluded_inactive=excluded_inactive,
        )
        search_resp.meta = MetaOut(
            source="avito_search",
            healthy=not R.health_warnings(warnings),
            warnings=warnings,
            source_tier="official_api",
        )
        return search_resp, None
    except ConnectorError as exc:
        raise_tool_error(exc)


# END_BLOCK_PUBLIC_ADAPTERS
