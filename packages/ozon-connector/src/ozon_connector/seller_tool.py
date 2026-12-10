"""Read and validate the public Ozon seller disclosure."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable

from fastmcp import Context
from mcp_core.challenge import classify_non_json_response
from mcp_core.errors import BadRequestError, NotFoundError, ParserDriftError, raise_tool_error
from mcp_core.official_api import resolve_api_mode
from mcp_core.resilience import health_warnings

from ozon_connector.models_output import OzonSellerResponse
from ozon_connector.seller import parse_disclosure
from ozon_connector.seller import seller_id as parse_seller_id


async def read_seller(
    seller_id: int,
    ctx: Context | None,
    *,
    api_mode: str,
    fetch: Callable[[str, Context | None], Awaitable[tuple[int, str, str]]],
    check_status: Callable[[int, str, str, int], None],
) -> OzonSellerResponse:
    if type(seller_id) is not int or parse_seller_id(seller_id) is None:
        raise_tool_error(BadRequestError("seller_id must be a positive Ozon seller ID"))
    try:
        mode = resolve_api_mode(api_mode, "OZON_API_MODE")
    except BadRequestError:
        raise_tool_error(BadRequestError("OZON_API_MODE must be auto, official, or web"))
    if mode == "official":
        raise_tool_error(BadRequestError("ozon_seller reads the public storefront; use OZON_API_MODE=auto or web"))
    status, body, tier = await fetch(f"/modal/shop-in-shop-info?seller_id={seller_id}", ctx)
    if status == 404:
        raise_tool_error(NotFoundError("No Ozon seller disclosure for this seller ID", provider="ozon"))
    if (
        status in {200, 403}
        and not body.lstrip().startswith("{")
        and (err := classify_non_json_response(body, provider="ozon", what="seller", tier=tier))
    ):
        raise_tool_error(err)
    # Do not quote raw disclosure text in the shared transport error.
    check_status(status, tier, "", 0)
    try:
        payload = json.loads(body)
    except ValueError:
        raise_tool_error(ParserDriftError("Ozon seller disclosure was not recognized JSON", provider="ozon"))
    if not isinstance(payload, dict) or not isinstance(payload.get("widgetStates"), dict):
        raise_tool_error(ParserDriftError("Ozon seller disclosure is missing widgetStates", provider="ozon"))
    fields, warnings = parse_disclosure(payload["widgetStates"])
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
