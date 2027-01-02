"""Explicitly opt in to grocery discovery and local reports on one comparison server."""

# START_MODULE_CONTRACT
# PURPOSE: Expose the existing grocery engines without changing the default MCP surface or source policy.
# SCOPE: Registration and strict binding only; no direct transport, account writes or automatic watch scans.
# REQUIREMENTS: R-GROCERY-TOOLS.opt-in; R-GROCERY-TOOLS.dispatch; R-GROCERY-TOOLS.guides; R-INTERFACE-GUARDS.
#               R-GROCERY-LOCATION.routing; R-GROCERY-LOCATION.privacy; R-OFFER-FRESHNESS.verification.
# DEPENDS: FastMCP, MCP ToolAnnotations, Pydantic, mcp_core errors/resources/feedback, local comparison engines.
# LINKS: M-GROCERY-TOOLS; M-GROCERY-GUIDES; M-GROCERY-ADVISOR; M-COMPARE-DEALS; M-COMPARE-FEEDBACK.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _text / _options / _intent: Bind the compact query and options envelope to a strict business model.
# _wire_fields / _feedback: Keep the closed input vocabulary and reuse the validated local-only submitter.
# _bounded: Enforce the wire limit after whole-item fitting by the engines.
# _publish / register_grocery_tools: Pair each enabled handler with one server-local reference.
# END_MODULE_MAP

from __future__ import annotations

import json
import os
from collections.abc import Awaitable, Callable
from typing import Annotated, Any

from fastmcp import FastMCP
from mcp.types import ToolAnnotations
from mcp_core.errors import BadRequestError, ConnectorError, raise_tool_error
from mcp_core.feedback import feedback_enabled
from mcp_core.resources import guide_pointer
from pydantic import BaseModel, BeforeValidator, Field, WithJsonSchema

from compare_connector.advisor_models import AdvisorRequest, AdvisorResponse
from compare_connector.deal_models import DealRequest, DealResult
from compare_connector.deals import search_deals
from compare_connector.decide import ANSWER_CHAR_LIMIT
from compare_connector.feedback import FeedbackInput, FeedbackReceipt, _validate_signal, submit_feedback
from compare_connector.grocery_advisor import recommend_products
from compare_connector.grocery_guides import register_grocery_guide
from compare_connector.grocery_location import grocery_location

__all__ = ["register_grocery_tools"]


# START_BLOCK_STRICT_BINDING
def _text(value: object) -> str:
    if not isinstance(value, str):
        raise_tool_error(BadRequestError("query must be plain text"))
    return value


def _options(value: object) -> dict[str, Any] | None:
    if value is None:
        return None
    if isinstance(value, dict) and "query" not in value:
        return value
    raise_tool_error(BadRequestError("options must be an object; pass query separately"))


def _wire_fields(model: type[BaseModel], description: str) -> WithJsonSchema:
    # Advertise the closed set of keys without repeating the full validation schema on every model request.
    fields: dict[str, Any] = {key: {} for key in model.model_fields if key != "query"}
    schema: dict[str, Any] = {
        "type": ["object", "null"],
        "description": description,
        "properties": fields,
        "additionalProperties": False,
    }
    if model is FeedbackInput:
        # Do not advertise arbitrary metadata inside a report, even in the compact form.
        full = model.model_json_schema(mode="validation")
        schema.update(type="object", required=full["required"])
        fields["observed"] = {
            "type": "object",
            "additionalProperties": False,
            "properties": {k: {} for k in full["properties"]["observed"]["properties"]},
        }
    return WithJsonSchema(schema)


Query = Annotated[str, BeforeValidator(_text)]
Options = Annotated[dict[str, Any] | None, BeforeValidator(_options)]


def _intent[T: (AdvisorRequest, DealRequest)](model: type[T], query: str | None, options: Options) -> T:
    try:
        return model.model_validate({"query": query, **(options or {})})
    except ValueError:
        # The failing key itself can contain private data. Do not reflect validation details or inputs.
        raise_tool_error(
            BadRequestError("Invalid query or options; check the tool guide for supported fields and types.")
        )


def _bounded[T: BaseModel](answer: T) -> T:
    if len(json.dumps(answer.model_dump(mode="json", by_alias=True), ensure_ascii=False)) > ANSWER_CHAR_LIMIT:
        raise_tool_error(BadRequestError("Result exceeds the answer limit; narrow options.sources or filters."))
    return answer


# END_BLOCK_STRICT_BINDING


# START_BLOCK_REGISTRATION
def _feedback(
    feedback: Annotated[
        FeedbackInput,
        BeforeValidator(_validate_signal),
        _wire_fields(FeedbackInput, "One dispute: source, operation, category and opaque IDs. No private text."),
    ],
) -> FeedbackReceipt:
    return submit_feedback(feedback)


def _publish(
    mcp: FastMCP,
    fn: Callable[..., Any],
    name: str,
    title: str,
    summary: str,
    *,
    idempotent: bool = True,
    external: bool = True,
) -> None:
    # As for compare_watchlist, the read-only hint describes marketplaces. Local writes are explicit
    # in the paid description and are marked non-idempotent.
    mcp.tool(
        name=name,
        title=title,
        description=f"{summary}\n\n{guide_pointer(name)}",
        annotations=ToolAnnotations(
            read_only_hint=True, destructive_hint=False, idempotent_hint=idempotent, open_world_hint=external
        ),
    )(fn)
    register_grocery_guide(mcp, name, fn)


# START_CONTRACT: register_grocery_tools
# INPUTS: One FastMCP server, its comparison host and optionally the assembled typed watch handler.
# OUTPUTS: No registration unless MARKETPLACE_GROCERY_TOOLS=1. Feedback also needs explicit queue opt-in.
# SIDE_EFFECTS: Registers tools and guides on mcp before output compaction; never calls stores during registration.
def register_grocery_tools(
    mcp: FastMCP,
    host: Any,
    *,
    watch_scan: Callable[..., Awaitable[BaseModel]] | None = None,
) -> None:
    """Bind only this instance. The host owns source authorization, isolation and native dispatch."""
    if os.environ.get("MARKETPLACE_GROCERY_TOOLS") != "1":
        return

    async def advisor(
        query: Annotated[Query, Field(description="Product name sent to stores; keep exclusions in options.")],
        options: Annotated[
            Options,
            _wire_fields(
                AdvisorRequest,
                "Optional category, grocery sources, pack budget, excluded ingredients and sample limit.",
            ),
        ] = None,
    ) -> AdvisorResponse:
        request = _intent(AdvisorRequest, query, options)
        try:
            with grocery_location(request.location):
                answer = await recommend_products(
                    request,
                    search=host._run_source,
                    card=getattr(host, "_call_grocery_card", host._call_card_tool),
                    resolve_sources=lambda names: host._resolve_compare_sources(names, host.selected()),
                    timeout_s=host.SOURCE_TIMEOUT_S,
                )
        except ConnectorError as exc:
            raise_tool_error(exc)
        return _bounded(answer)

    async def deals(
        query: Annotated[
            Query | None, Field(description="Catalog text; omit to sample categories or default topics.")
        ] = None,
        options: Annotated[
            Options,
            _wire_fields(
                DealRequest, "Optional promotion filters, grocery sources, order and pagination. No credentials."
            ),
        ] = None,
    ) -> DealResult:
        request = _intent(DealRequest, query, options)
        try:
            with grocery_location(request.location):
                answer = await search_deals(
                    request,
                    run_source=host._run_source,
                    resolve_sources=host._resolve_compare_sources,
                    overall_timeout_s=host.OVERALL_TIMEOUT_S,
                    verify_offer=getattr(host, "compare_verify_offer", None),
                    verification_timeout_s=host.SOURCE_TIMEOUT_S,
                )
        except ConnectorError as exc:
            raise_tool_error(exc)
        except ValueError:
            raise_tool_error(BadRequestError("Check options.sources against enabled grocery stores."))
        return _bounded(answer)

    _publish(
        mcp,
        advisor,
        "compare_grocery_advisor",
        "Evaluate Grocery Labels",
        "Rank a sample of olive oil, coffee, cheese or dairy cards without comparing prices. "
        "For exclusions, missing ingredients or trace evidence vetoes recommendations. Never infer safety; check labels.",
    )
    _publish(
        mcp,
        deals,
        "compare_grocery_deals",
        "Find Grocery Promotions",
        "Sample grocery offers, never the full catalog. Conditional quotes stay separate; posted discounts are not verified savings. "
        "Missing prices are null, not zero; check source_outcomes.",
    )
    if feedback_enabled():
        _publish(
            mcp,
            _feedback,
            "compare_feedback",
            "Report a Disputed Result Locally",
            "With user consent, save one structured report to the local feedback queue. IDs become pseudonymous; comments are discarded. Never posts to stores.",
            idempotent=False,
            external=False,
        )
    if watch_scan is not None:
        _publish(
            mcp,
            watch_scan,
            "compare_watchlist_scan",
            "Check Saved Price Watches",
            "Run one price watch check; saves local checkpoints in the opted-in database. Partial scans do not prove no changes. Never schedules or sends alerts.",
            idempotent=False,
        )


# END_CONTRACT: register_grocery_tools
# END_BLOCK_REGISTRATION
