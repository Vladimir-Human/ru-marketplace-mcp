"""Middle-sized DSH profile: comparison plus one deliberate card inspector.

The decision profile keeps the cheap comparison surface and adds a single
source-native card lookup with optional review sampling. This gives an agent
enough evidence to inspect a shortlist without paying for every marketplace tool schema.

The compare connector mounted here brings its own ``guide://`` resources and the
shared ``marketplace://errors`` reference; this server adds the guide for
``decision_inspect`` and, since it is the entry point of the profile, keeps the
single copy of the shared reference (R-TOOL-RESOURCES).
"""
# START_MODULE_CONTRACT
# PURPOSE: Serve the decision profile: the compare tools plus one card inspector.
# SCOPE: Mount the compare server, add decision_inspect, publish the reference resources.
# DEPENDS: FastMCP; mcp_core logging/output_schema/resources/source_selection; compare_connector server/decide/source_error.
# LINKS: M-DECISION; M-COMPARE; M-RESOURCES; R-DECISION-INSPECT-REVIEWS.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# mcp: The decision-profile server object.
# _review_sample: Read one native review sample, preserving card independence on failure.
# _fit_review_sample: Leave whole review items out when they would exceed the answer budget.
# decision_inspect: Read one shortlisted card, optionally with reviews.
# END_MODULE_MAP

from __future__ import annotations

import json
from typing import Annotated, Any

from fastmcp import FastMCP
from mcp.types import ToolAnnotations
from mcp_core.errors import ParserDriftError
from mcp_core.logging import log_event
from mcp_core.output_schema import apply_compact_output_schemas
from mcp_core.resources import mount_child, register_reference_resources
from mcp_core.source_selection import canonical
from pydantic import Field

from compare_connector import server as compare
from compare_connector.decide import ANSWER_CHAR_LIMIT
from compare_connector.source_error import _source_error

mcp = FastMCP(name="decision-connector", version=compare.SERVER_VERSION, instructions=compare.mcp.instructions)
# mount_child, not mount: the compare server registered `marketplace://errors`
# for its own standalone run, and this profile serves that URI once, for itself
# (R-TOOL-RESOURCES).
mount_child(mcp, compare.mcp)


# START_BLOCK_REVIEW_SAMPLE
_REVIEW_TOOLS = {"wildberries": "wb_reviews", "ozon": "ozon_reviews"}
_REVIEW_LIMIT = 10


async def _review_sample(name: str, product_id_or_url: str, numeric_id: str) -> dict[str, Any]:
    source_tool = _REVIEW_TOOLS.get(name)
    if source_tool is None:
        return {"status": "unsupported", "items": [], "count": 0, "note": "Reviews are not supported for this source."}

    sample: dict[str, Any] = {"status": "ok", "source_tool": source_tool, "items": [], "count": 0}
    try:
        module = compare.SOURCES[name]
        tool = getattr(module, source_tool)
        if name == "wildberries":
            # wb_card exposes the SKU, not the root ID indexing the shared feedback pool.
            root = await module.wb_root_info(nm_id=int(numeric_id))
            imt_id = root.model_dump(mode="json")["imt_id"] if hasattr(root, "model_dump") else root["imt_id"]
            if type(imt_id) is not int or imt_id <= 0:
                raise ParserDriftError("wb_root_info did not return a positive imt_id", provider="wb")
            result = await tool(imt_id=imt_id, limit=_REVIEW_LIMIT)
        else:
            result = await tool(sku_or_path=product_id_or_url, limit=_REVIEW_LIMIT)
        payload = result.model_dump(mode="json", by_alias=False) if hasattr(result, "model_dump") else result
        # Only the native parsed review items cross this boundary, not author-bearing raw data.
        items = payload["feedbacks" if name == "wildberries" else "reviews"][:_REVIEW_LIMIT]
        notes: list[str] = []
        if name == "ozon":
            sku = payload["requested_item_id"]
            own = [item for item in items if sku is not None and item["item_id"] == sku]
            if len(own) < len(items):
                notes.append(f"{len(own)} of {len(items)} sampled reviews are attributed to the requested Ozon SKU.")
            items = own
            if payload.get("partial"):
                sample["status"] = "partial"
                notes.append(f"Ozon returned a partial review sample: {payload['stop_reason']}.")
        sample.update(items=items, count=len(items))
        if notes:
            sample["note"] = " ".join(notes)
    except Exception as exc:
        error = _source_error(exc)
        sample.update(
            status="error", error={key: value for key, value in error.items() if key != "status" and value is not None}
        )
        log_event(
            "[M-DECISION][BLOCK_REVIEW_SAMPLE] review read failed", tool=source_tool, code=error.get("error_code")
        )
    return sample


def _fit_review_sample(answer: dict[str, Any], reviews: dict[str, Any]) -> None:
    """Leave the native card intact and cut only whole review rows, from the end."""
    items = reviews["items"]
    original_count = len(items)
    while items and len(json.dumps(answer, ensure_ascii=False)) > ANSWER_CHAR_LIMIT:
        items.pop()
        reviews.update(count=len(items), omitted=original_count - len(items))


# END_BLOCK_REVIEW_SAMPLE


# START_BLOCK_INSPECT
@mcp.tool(
    name="decision_inspect",
    annotations=ToolAnnotations(
        title="Inspect a Shortlisted Marketplace Card",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def decision_inspect(
    source: Annotated[
        str, Field(description="Marketplace source from compare_prices, e.g. wildberries or yandex_market.")
    ],
    product_id_or_url: Annotated[
        str, Field(min_length=1, max_length=400, description="Product identifier or URL from the shortlist.")
    ],
    include_reviews: Annotated[
        bool, Field(default=False, description="Include source-native reviews when the card supports them.")
    ] = False,
) -> dict[str, Any]:
    """Inspect one shortlisted offer, optionally including its reviews.

    This is intentionally one generic tool: a DSH model can verify the winner
    and seller before spending the context cost of the full marketplace mount.

    Full field list and error codes: `guide://decision/decision_inspect`.
    """
    name = canonical(source)
    payload, numeric_id = await compare._call_card_tool(name, product_id_or_url, include_reviews=include_reviews)
    answer = {"source": name, "product_id_or_url": product_id_or_url, "card": payload}
    if include_reviews and name != "yandex_market":
        reviews = await _review_sample(name, product_id_or_url, numeric_id)
        answer["reviews"] = reviews
        _fit_review_sample(answer, reviews)
    return answer


# END_BLOCK_INSPECT


apply_compact_output_schemas(mcp)

# The reference half of every tool description is served as an MCP resource
# (guide://<source>/<tool>) and the error taxonomy as marketplace://errors, so
# the agent pays for them when it reads them instead of on every request.
register_reference_resources(mcp)
