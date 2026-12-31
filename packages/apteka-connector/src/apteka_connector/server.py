"""Apteka.ru online pharmacy MCP connector (Tier-2 Chrome CDP).

Apteka.ru sits behind QRATOR: anonymous HTTP requests receive HTTP 302 ->
``https://err.apteka.ru/432?...`` and ``api.apteka.ru`` answers HTTP 432.
Verified live 2026-12-04: real read-only Chrome over CDP renders search grids
and product cards cleanly with zero CAPTCHA and zero login.

Data-truth invariants:
  - Read-only pharmacy catalog & price facts ONLY — zero medical advice or
    dosing guidance.
  - Multi-variant search tiles (``от X ₽``) set ``min_price_rub``,
    ``is_from_price=True`` and keep ``price_rub=None``.
  - Product cards match strictly the requested 24-hex SKU offer so sibling
    dosage variants (e.g. 200 mg vs 400 mg) are never conflated.
  - Empty searches (``Увы, ничего не найдено``) drop ``.SearchNotFound`` promo
    carousels; reviewer personal names are omitted (R-NO-PERSONAL-DATA).
  - Qrator 432 / ``err.apteka.ru`` raises ``ChallengeRequiredError`` without
    solving challenges or poisoning ``_cache`` (R-CACHE-VALIDATED).

NEVER write to stdout in a stdio MCP server — it corrupts JSON-RPC.
"""
# START_MODULE_CONTRACT
# PURPOSE: Expose read-only Apteka.ru pharmacy search, product cards and CLI-only tri-state selfcheck over CDP.
# SCOPE: Paced CDP browser rendering, validated TTL cache admission, Qrator wall detection and FastMCP wiring.
# DEPENDS: FastMCP; mcp_core CDP/cache/errors/kit/logging/output_schema/pacing/redact/resilience/resources/sources; extract; models_output; settings.
# LINKS: M-APTEKA; M-APTEKA-EXTRACT; M-KIT; M-DOM; M-CACHE; R-NO-FABRICATION; R-NO-PERSONAL-DATA; R-CACHE-VALIDATED; R-SELFCHECK-GATES-PRICE; R-NAV-HOSTS.invariant.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _polite_wait: Enforce this connector's live pacing floor via mcp_core.kit.polite_wait.
# _reject_qrator_wall: Invalidate cached Qrator/err.apteka.ru walls and raise ChallengeRequiredError.
# _cdp_render: Delegate paced browser navigation and JS extraction to mcp_core.kit.render_json.
# _raise_nav_blocked: Map HTTP 404/429/432 navigation refusals onto typed ToolErrors.
# apteka_search: Render search results, distinguish empty search from drift, cache only healthy payloads.
# apteka_card: Validate 24-hex SKU/URL, render canonical /product/<id>/ card, cache only healthy cards.
# apteka_selfcheck: Uncached tri-state CLI canary gated on R.price_gate; not an MCP tool.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
import datetime
import os
from typing import Annotated, Any

from fastmcp import Context, FastMCP
from mcp.types import ToolAnnotations
from mcp_core import resilience as R
from mcp_core.cache import TTLCache
from mcp_core.errors import (
    BadRequestError,
    ChallengeRequiredError,
    NotFoundError,
    ParserDriftError,
    RateLimitedError,
    ToolError,
    TransportDownError,
    raise_tool_error,
    raise_tool_error_from,
)
from mcp_core.kit import polite_wait, render_json
from mcp_core.output_schema import apply_compact_output_schemas
from mcp_core.pacing import Pacer, host_cooldowns
from mcp_core.redact import redact_error_text as _redact
from mcp_core.resources import register_reference_resources
from mcp_core.sources import BY_NAME
from mcp_core.transport.chrome_cdp import NavBlocked
from pydantic import Field

from apteka_connector import extract
from apteka_connector.models_output import (
    AptekaCardResponse,
    AptekaSearchResponse,
    AptekaSelfcheckEntry,
    AptekaSelfcheckResponse,
    MetaOut,
)
from apteka_connector.settings import get_settings

# START_BLOCK_RUNTIME_STATE
_settings = get_settings()

SERVER_VERSION = "3.1.2"
SERVER_STARTED_AT = datetime.datetime.now(datetime.UTC).isoformat().replace("+00:00", "Z")

ALLOWED_HOSTS: tuple[str, ...] = BY_NAME["apteka"].page_hosts if "apteka" in BY_NAME else extract.ALLOWED_HOSTS
SITE_BASE = extract.SITE_BASE
_SEARCH_EXTRACT_JS = extract.SEARCH_EXTRACT_JS
_CARD_EXTRACT_JS = extract.CARD_EXTRACT_JS
_min_gap = _settings.min_gap

mcp = FastMCP(
    name="apteka-connector",
    version=SERVER_VERSION,
    instructions=(
        "Apteka.ru Russian online pharmacy: read-only search and SKU-matched product cards "
        "(dosage, pack count, active substance, manufacturer and price; never medical advice). "
        "Runs in the operator's Chrome over CDP because Qrator blocks anonymous HTTP. "
        "Every tool's full field list and error codes are MCP resources (`guide://<source>/<tool>`); "
        "all error codes together are `marketplace://errors`."
    ),
)

_cache: TTLCache[Any] = TTLCache(ttl_s=_settings.cache_ttl, max_entries=128)
_pacer = Pacer(_min_gap)
_cdp_lock = asyncio.Lock()
# END_BLOCK_RUNTIME_STATE


# START_BLOCK_TRANSPORT_AND_GUARDS
_APTEKA_HOST = "apteka.ru"
_DEFAULT_429_COOLDOWN_S = 60.0


async def _polite_wait() -> None:
    """Space Apteka.ru navigations out via ``_min_gap``."""
    await polite_wait(_pacer, _min_gap)


def _check_cooldown() -> None:
    """Fast-fail before CDP navigation if apteka.ru has an active host cooldown."""
    active = host_cooldowns().active(_APTEKA_HOST)
    if active is not None:
        raise_tool_error(RateLimitedError("apteka", retry_after_s=active.remaining_s))


def _mark_render_ok() -> None:
    """Reset refusal backoff and clear any expired cooldown after a clean non-wall render."""
    _pacer.record_success()
    host_cooldowns().clear(_APTEKA_HOST)


def _reject_qrator_wall(payload: dict[str, Any], cache_key: Any) -> None:
    """Guard payloads against Qrator 432 / err.apteka.ru refusal pages before mapping."""
    if extract.is_qrator_wall(payload):
        _cache.invalidate(cache_key)
        _pacer.record_refusal()
        raise_tool_error(
            ChallengeRequiredError(
                "Apteka.ru blocked the request via Qrator (err.apteka.ru/432): open https://apteka.ru/ "
                "in the scraping-profile Chrome, clear any check, then retry.",
                provider="apteka",
                challenge_type="qrator",
            )
        )


async def _cdp_render(url: str, extract_js: str, wait_ms: int, ctx: Context | None) -> dict[str, Any]:
    """Open ``url`` in the operator's Chrome over CDP and execute ``extract_js``."""
    _ = ctx
    _check_cooldown()
    return await render_json(
        url,
        extract_js,
        wait_ms,
        lock=_cdp_lock,
        allowed_hosts=ALLOWED_HOSTS,
        wait=_polite_wait,
        max_body_bytes=_settings.max_body_bytes,
        evaluate_timeout=_settings.timeout,
        wait_for_dom_parsed=True,
    )


def _raise_nav_blocked(exc: NavBlocked, *, allow_not_found: bool = False) -> None:
    if allow_not_found and exc.status == 404:
        raise_tool_error(NotFoundError("Apteka.ru product card not found (HTTP 404).", provider="apteka"))
    if exc.status == 429:
        _pacer.record_refusal()
        host_cooldowns().record(_APTEKA_HOST, _DEFAULT_429_COOLDOWN_S, reason="rate_limited", status_code=429)
        raise_tool_error(RateLimitedError("apteka", retry_after_s=_DEFAULT_429_COOLDOWN_S))
    if exc.status == 432:
        _pacer.record_refusal()
        raise_tool_error(
            ChallengeRequiredError(
                "Apteka.ru returned Qrator HTTP 432: open https://apteka.ru/ in the scraping-profile Chrome, then retry.",
                provider="apteka",
                challenge_type="qrator",
            )
        )
    _pacer.record_refusal()
    raise_tool_error(
        TransportDownError(
            f"Apteka.ru navigation blocked (HTTP {exc.status}).", provider="apteka", status_code=exc.status
        )
    )


# END_BLOCK_TRANSPORT_AND_GUARDS


# START_BLOCK_MCP_TOOLS
@mcp.tool(
    name="apteka_search",
    title="Apteka.ru Pharmacy Search",
    annotations=ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def apteka_search(
    query: Annotated[
        str,
        Field(
            description="Product name, active substance (МНН), dosage or pack query (e.g. 'ибупрофен 400').",
            min_length=1,
            max_length=200,
        ),
    ],
    limit: Annotated[int, Field(description="Maximum items to return (1..25).", ge=1, le=25)] = 20,
    ctx: Context | None = None,
) -> AptekaSearchResponse:
    """Search Apteka.ru over Chrome CDP for Russian online pharmacy catalog prices.

    Returns read-only catalog facts (title, brand, variants, rating and price) —
    never medical advice or dosing guidance. Multi-variant tiles showing
    ``от X ₽`` populate ``min_price_rub`` with ``is_from_price=True`` and leave
    ``price_rub=None``; call ``apteka_card`` for an exact pack SKU price.
    Missing prices are ``None``, never ``0``. Zero matches is an honest empty result.

    Full field list and error codes: `guide://apteka/apteka_search`.
    """
    clean_query = query.strip()
    if not clean_query:
        raise_tool_error(BadRequestError("query must not be empty"))
    url = extract.build_search_url(clean_query)
    cache_key = ("search", clean_query.lower(), limit)

    async def _fetch_and_parse() -> AptekaSearchResponse:
        _check_cooldown()
        try:
            payload = await _cdp_render(url, _SEARCH_EXTRACT_JS, _settings.render_wait_ms, ctx)
        except NavBlocked as exc:
            _raise_nav_blocked(exc)
            raise AssertionError("unreachable") from exc  # pragma: no cover
        except ToolError:
            raise
        except Exception as exc:
            raise_tool_error_from(exc, f"apteka_search: {_redact(str(exc))}", provider="apteka")
            raise AssertionError("unreachable") from exc  # pragma: no cover

        _reject_qrator_wall(payload, cache_key)
        _mark_render_ok()
        try:
            items, total, is_empty, warnings = extract.search_items_from_payload(payload)
        except ValueError as exc:
            raise_tool_error(ParserDriftError(f"apteka_search: {exc}", provider="apteka"))
            raise AssertionError("unreachable") from exc  # pragma: no cover

        trimmed = items[:limit]
        if not trimmed:
            if is_empty:
                warnings.append("info: Apteka.ru reported 0 matches for this query")
            else:
                raise_tool_error(
                    ParserDriftError(
                        "apteka_search: 0 .catalog-card tiles parsed without empty banner", provider="apteka"
                    )
                )
        elif all(item.min_price_rub is None and item.price_rub is None for item in trimmed):
            warnings.append("no_prices: Apteka.ru returned tiles with zero readable prices")

        meta = MetaOut(
            source="apteka_search", healthy=not R.health_warnings(warnings), warnings=R.bound_warnings(warnings)
        )
        response = AptekaSearchResponse(
            status="success",
            query=clean_query,
            total=total,
            count=len(trimmed),
            items=trimmed,
        )
        response.meta = meta
        return response

    return await _cache.get_or_fetch(cache_key, _fetch_and_parse, cache_if=lambda resp: resp.meta.healthy)


@mcp.tool(
    name="apteka_card",
    title="Apteka.ru Product Card",
    annotations=ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def apteka_card(
    product_id_or_url: Annotated[
        str,
        Field(
            description=(
                "24-hex Apteka.ru SKU id (e.g. '6311fa7f67328a6d3bd4bf4b') or full "
                "https://apteka.ru/product/<slug>-<24hex>/ URL."
            ),
            min_length=1,
            max_length=400,
        ),
    ],
    ctx: Context | None = None,
) -> AptekaCardResponse:
    """Read an Apteka.ru product card matched strictly to the requested pack SKU.

    Returns read-only catalog facts (dosage, release form, pack count, active
    substance, brand, manufacturer, stock, anonymized reviews and exact SKU
    ``price_rub``) — never medical advice. Sibling dosage offers in JSON-LD are
    filtered out by SKU id. Reviewer personal names are omitted.

    Full field list and error codes: `guide://apteka/apteka_card`.
    """
    pid = extract.extract_product_id(product_id_or_url)
    if pid is None:
        raise_tool_error(
            BadRequestError(
                "product_id_or_url must be a valid 24-hex Apteka.ru SKU id or https://apteka.ru/product/... URL"
            )
        )
        raise AssertionError("unreachable")  # pragma: no cover

    url = extract.build_card_url(pid)
    cache_key = ("card", pid)

    async def _fetch_and_parse() -> AptekaCardResponse:
        _check_cooldown()
        try:
            payload = await _cdp_render(url, _CARD_EXTRACT_JS, _settings.render_wait_ms, ctx)
        except NavBlocked as exc:
            _raise_nav_blocked(exc, allow_not_found=True)
            raise AssertionError("unreachable") from exc  # pragma: no cover
        except ToolError:
            raise
        except Exception as exc:
            raise_tool_error_from(exc, f"apteka_card: {_redact(str(exc))}", provider="apteka")
            raise AssertionError("unreachable") from exc  # pragma: no cover

        _reject_qrator_wall(payload, cache_key)
        _mark_render_ok()
        if extract.is_card_not_found(payload):
            raise_tool_error(NotFoundError(f"apteka_card: SKU {pid} not found on Apteka.ru", provider="apteka"))
        try:
            card, warnings = extract.card_from_payload(payload, expected_id=pid)
        except ValueError as exc:
            raise_tool_error(ParserDriftError(f"apteka_card: {exc}", provider="apteka"))
            raise AssertionError("unreachable") from exc  # pragma: no cover

        card.meta = MetaOut(
            source="apteka_card", healthy=not R.health_warnings(warnings), warnings=R.bound_warnings(warnings)
        )
        return card

    return await _cache.get_or_fetch(cache_key, _fetch_and_parse, cache_if=lambda resp: resp.meta.healthy)


# END_BLOCK_MCP_TOOLS


# START_BLOCK_SELFCHECK
async def apteka_selfcheck(ctx: Context | None = None) -> AptekaSelfcheckResponse:
    """Uncached tri-state drift canary for Apteka.ru (CLI-only — NOT registered as an MCP tool)."""
    checks: dict[str, dict[str, Any]] = {}
    query = _settings.selfcheck_query
    first_id: str | None = None

    try:
        search_payload = await _cdp_render(
            extract.build_search_url(query), _SEARCH_EXTRACT_JS, _settings.render_wait_ms, ctx
        )
        _reject_qrator_wall(search_payload, "__selfcheck__")
        _mark_render_ok()
        items, total, _is_empty, _warnings = extract.search_items_from_payload(search_payload)
        R.observe("search", {"items": items})
        identified = len(items)
        priced = sum(1 for item in items if item.price_rub is not None or item.min_price_rub is not None)
        gate = R.price_gate(identified, priced)
        if identified == 0:
            checks["search"] = R.selfcheck_entry(
                "drift", baseline=f"query={query!r}", reason="empty_search", notes=[f"0 tiles parsed (total={total})"]
            )
        elif gate is not None:
            checks["search"] = R.selfcheck_entry(
                "drift",
                baseline=f"query={query!r}",
                reason=gate,
                notes=[f"{identified} tiles parsed, 0 with readable prices"],
                identified=identified,
                priced=priced,
            )
        else:
            checks["search"] = R.selfcheck_entry(
                "healthy",
                baseline=f"query={query!r}",
                notes=[f"{identified} tiles ({priced} priced, total={total})"],
                identified=identified,
                priced=priced,
            )
            first_id = items[0].product_id
    except Exception as exc:
        checks["search"] = R.selfcheck_error_entry(exc, baseline=f"query={query!r}")

    if not first_id:
        checks["card"] = R.selfcheck_entry(
            "inconclusive",
            baseline="chained_from_search",
            reason="skipped",
            notes=["no SKU discovered by search probe"],
        )
    else:
        try:
            card_payload = await _cdp_render(
                extract.build_card_url(first_id), _CARD_EXTRACT_JS, _settings.render_wait_ms, ctx
            )
            _reject_qrator_wall(card_payload, "__selfcheck__")
            _mark_render_ok()
            card, card_warnings = extract.card_from_payload(card_payload, expected_id=first_id)
            R.observe("card", card)
            if not card.title:
                checks["card"] = R.selfcheck_entry(
                    "drift", baseline=first_id, reason="missing_title", notes=["card has no title"]
                )
            elif card.price_rub is None:
                checks["card"] = R.selfcheck_entry(
                    "drift", baseline=first_id, reason="no_prices", notes=["card has no readable SKU price"]
                )
            elif R.health_warnings(card_warnings):
                checks["card"] = R.selfcheck_entry(
                    "drift", baseline=first_id, reason="unhealthy_card", notes=card_warnings[:3]
                )
            else:
                checks["card"] = R.selfcheck_entry(
                    "healthy", baseline=first_id, notes=[f"price={card.price_rub}, in_stock={card.in_stock}"]
                )
        except Exception as exc:
            checks["card"] = R.selfcheck_error_entry(exc, baseline=first_id)

    summary = R.selfcheck_result("apteka", checks, required=("search", "card"))
    return AptekaSelfcheckResponse(
        status=summary["status"],
        connector="apteka",
        checks={name: AptekaSelfcheckEntry.model_validate(entry) for name, entry in summary["checks"].items()},
        server_version=SERVER_VERSION,
        server_started_at=SERVER_STARTED_AT,
        process_id=os.getpid(),
        config_loaded=True,
        tool_count=2,
    )


# END_BLOCK_SELFCHECK

apply_compact_output_schemas(mcp)
register_reference_resources(mcp)
