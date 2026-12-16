"""Read and validate the public Ozon seller disclosure."""

# START_MODULE_CONTRACT
# PURPOSE: Register ozon_seller, validate its inputs and expose only parsed public legal fields.
# SCOPE: One paced public request or an explicitly selected open tab, no disclosure cache or body logging.
# DEPENDS: M-OZON-OPEN-CARD; M-OZON-SELLER; M-ERRORS; M-RESILIENCE; M-LOGGING; M-OFFICIAL-API; local models_output.
# LINKS: M-OZON-SELLER-TOOL; R-OZON-SELLER.open-card; R-OZON-SELLER.disclosure; R-ERROR-PASSTHROUGH; R-CACHE-VALIDATED.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _require_public_id: Reject malformed IDs without quoting client input on the wire.
# register_seller: Bind the tool to this server's settings, transport and common response decoder.
# read_seller: Validate mode/ID, perform one read, and construct a typed, minimized result.
# END_MODULE_MAP

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Annotated, Any

from fastmcp import Context, FastMCP
from fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from mcp_core.errors import BadRequestError, NotFoundError, ParserDriftError, raise_tool_error, raise_tool_error_from
from mcp_core.logging import log_event
from mcp_core.official_api import resolve_api_mode
from mcp_core.resilience import health_warnings
from pydantic import BeforeValidator, Field

from ozon_connector import open_card
from ozon_connector.models_output import OzonSellerResponse
from ozon_connector.seller import MAX_SELLER_ID, parse_about, parse_disclosure
from ozon_connector.seller import seller_id as parse_seller_id

Fetch = Callable[[str, Context | None], Awaitable[tuple[int, str, str]]]
Decode = Callable[[int, str, str], dict[str, Any]]


def _require_public_id(value: object) -> int:
    # Pydantic's default validation error includes the original input value.
    # Raise the same public error before type coercion and on direct calls.
    if type(value) is not int or parse_seller_id(value) is None:
        raise_tool_error(BadRequestError("seller_id must be a positive Ozon seller ID"))
    return value


def register_seller(
    mcp: FastMCP, api_mode: str, fetch: Fetch, decode: Decode
) -> Callable[..., Awaitable[OzonSellerResponse]]:
    @mcp.tool(
        name="ozon_seller",
        annotations=ToolAnnotations(
            read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=True
        ),
    )
    async def ozon_seller(
        seller_id: Annotated[
            int,
            Field(gt=0, le=MAX_SELLER_ID, strict=True, description="Public seller ID from ozon_card."),
            BeforeValidator(_require_public_id),
        ],
        ctx: Context | None = None,
    ) -> OzonSellerResponse:
        """Read an Ozon seller's public legal disclosure.

        Full field list and error codes: `guide://ozon/ozon_seller`.
        """
        log_event("ozon_seller.start")
        try:
            response = await read_seller(seller_id, ctx, api_mode, fetch, decode)
        except ToolError:
            log_event("ozon_seller.error", exc_type="ToolError")
            raise
        except Exception as exc:
            # Validation errors and upstream exceptions can include the entire disclosure.
            log_event("ozon_seller.error", exc_type=type(exc).__name__)
            raise_tool_error_from(exc, "Ozon seller lookup failed", provider="ozon")
        log_event("ozon_seller.done", tier=response.tier_used, healthy=response.meta.healthy)
        return response

    return ozon_seller


async def read_seller(
    seller_id: int, ctx: Context | None, api_mode: str, fetch: Fetch, decode: Decode
) -> OzonSellerResponse:
    seller_id = _require_public_id(seller_id)
    try:
        mode = resolve_api_mode(api_mode, "OZON_API_MODE")
    except BadRequestError:
        raise_tool_error(BadRequestError("OZON_API_MODE must be auto, official, or web"))
    if mode == "official":
        raise_tool_error(BadRequestError("ozon_seller reads the public storefront; use OZON_API_MODE=auto or web"))
    if selected := open_card.selected_sku(api_mode):
        row = await open_card.read(selected, seller_id=seller_id)
        fields, warnings = parse_about(row.get("about"))
        tier = open_card.TIER
    else:
        status, body, tier = await fetch(f"/modal/shop-in-shop-info?seller_id={seller_id}", ctx)
        if status == 404:
            raise_tool_error(NotFoundError("No Ozon seller disclosure for this seller ID", provider="ozon"))
        fields, warnings = parse_disclosure(decode(status, body, tier)["widgetStates"])
    if not fields and not warnings:
        raise_tool_error(ParserDriftError("Ozon seller disclosure widgets were not recognized", provider="ozon"))
    foreign_codes = {key: fields.pop(key) for key in ("uscc", "unp", "bin") if key in fields}
    if not fields.get("inn") and not foreign_codes:
        warnings.append("info:no_tax_id: no recognized tax identifier disclosed by Ozon")
    return OzonSellerResponse.model_validate(
        {
            **fields,
            "seller_id": seller_id,
            "tier_used": tier,
            "foreign_codes": foreign_codes,
            "meta": {"source": "ozon_seller", "healthy": not health_warnings(warnings), "warnings": warnings},
        }
    )
