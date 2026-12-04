"""Reference half of tool descriptions, served as MCP resources.

Every tool description is paid by the agent on EVERY request, so the text that
only matters while parsing one specific answer — the ``## Return Format`` field
list and the ``## Error Format`` mapping — does not belong in ``tools/list``.
It moves here, one text resource per tool, paid when it is actually read.

What stays in the docstring is the core: the first paragraph, the invariants
that change the decision (a missing price is ``None`` and never ``0``, a
conditional price does not rank, zero results are not an error) and one line
naming the tool's own guide. That last line is the contract between the two
halves: the docstring may drop the reference prose only while it still tells the
agent where the guide lives.

URIs are concrete rather than templated, and take their source from the tool
name's own prefix (``wb_card`` -> ``guide://wb/wb_card``). That prefix is
already unique on a mounted server — tool names are — so the same URI means the
same tool in a standalone connector, in compare, in decision and in the unified
server, and ``mount()`` cannot collide two tools onto one URI. A template
(``guide://{source}/{tool}``) would list one row instead of forty, but a client
cannot read a template without first parsing the prose to fill it in, and does
not need to: ``resources/list`` is a separate request the agent pays only when
it wants the reference at all.

The error reference is built from :class:`~mcp_core.errors.ErrorCode` and the
classes that raise it, never hand-copied. ``GUIDES`` holds behavioral notes and
error conditions, not a second typed field inventory. Registration derives the
full serialization schema from each tool's return annotation (including wire
aliases and nested fields) and preserves any SDK result envelope. Untyped dict
and image-metadata answers still need explicit prose. In-process resource/tool
contract tests check these guides against synthetic upstream answers.
"""
# START_MODULE_CONTRACT
# PURPOSE: Serve behavioral guides with generated serialized fields and the error taxonomy.
# SCOPE: Wire aliases/envelopes, field schemas, resource registration, one shared error URI per profile.
# DEPENDS: mcp_core.errors, mcp_core.output_schema; Pydantic, FastMCP resources/tools/transforms; json, typing.
# LINKS: M-RESOURCES; M-ERRORS; M-OUTPUT-SCHEMA; M-CORE; R-TOOL-RESOURCES; R-GUIDE-CONTRACTS; R-COMPARE-SOURCE-SELECTION; R-OZON-SEARCH-NUMERIC; R-OLD-BUILD-INFO; R-ERROR-NEXT-STEP.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# GUIDE_SCHEME: URI scheme of the per-tool guides.
# ERROR_REFERENCE_URI: The single shared URI carrying the error table.
# ERROR_REFERENCE_HEADING: Opening line of that resource.
# REFERENCE_POINTER: One line naming the shared error table, repeated in each guide.
# GUIDES: Per-tool reference text, keyed by tool name.
# guide_uri: Build the guide URI for a tool name.
# guide_pointer: The docstring line that names a tool's own guide.
# tool_has_guide: Whether this module serves a guide for the tool.
# _native_output_schema: Explicit native keys for untyped dictionaries/images, excluding SDK service fields.
# _guide_output_schema: Recover model serialization aliases and nested fields, retaining SDK result wrapping.
# render_guide: Behavioral notes, serialized fields and generated class-to-wire error mappings for one tool.
# render_error_reference: Render the shared error table from the error taxonomy.
# SharedErrorReference: Hide a mounted child's copy of the shared error table.
# SHARED_ERROR_REFERENCE: The one transform instance mount_child applies.
# mount_child: Mount a child while keeping one owner of the shared error URI.
# register_reference_resources: Register the guides and the error table on a server.
# END_MODULE_MAP

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from typing import Any, get_type_hints

from fastmcp import FastMCP
from fastmcp.resources import Resource
from fastmcp.server.providers.fastmcp_provider import FastMCPProvider
from fastmcp.server.transforms import Transform
from fastmcp.tools import Tool, ToolResult
from pydantic import TypeAdapter

from mcp_core.errors import (
    AuthMissingError,
    BadRequestError,
    ChallengeRequiredError,
    ConnectorError,
    ErrorCode,
    NotFoundError,
    ParserDriftError,
    PermissionDeniedError,
    RateLimitedError,
    TransportDownError,
    UpstreamTimeoutError,
    error_next_step,
)
from mcp_core.guides import GUIDES as GUIDES
from mcp_core.output_schema import registered_tools

# The scheme names the channel, not the marketplace: the path carries the source.
GUIDE_SCHEME = "guide"
# Shared, not per source: the taxonomy is provider-neutral and identical in
# every connector, so one URI means one document in every profile.
ERROR_REFERENCE_URI = "marketplace://errors"
ERROR_REFERENCE_HEADING = "# Marketplace error reference"

# Each guide names the taxonomy's home in one line instead of repeating a
# nine-row table in each of forty guides. The table itself is the resource.
REFERENCE_POINTER = f"The full error taxonomy, with retryability: `{ERROR_REFERENCE_URI}`."

# One short line per code, for the "what it means" column. The wire value,
# retryability and status come from the taxonomy; this is the only prose.
_CODE_NOTES = {
    "auth_missing": "the operator has to configure the credential this source needs",
    "rate_limited": "the marketplace throttled us; `retry_after_s` always gives the delay; follow `next_step`",
    "timeout": "our own deadline expired before the marketplace answered",
    "transport_down": "refused or blocked, not answered — a different source or route may work",
    "parser_drift": "the payload changed shape; the connector needs updating, retrying will not help",
    "bad_request": "the call itself was wrong; fix the arguments before retrying",
    "permission_denied": "the marketplace authenticated us and still said no",
    "challenge_required": "a human must pass the challenge in the operator's Chrome, then retry",
    "not_found": "the listing, card or review page does not exist upstream",
}

# The classes that raise each code, in the order the reference lists them.
# Imported names rather than a string table: a renamed or removed class stops
# this import instead of silently dropping a row the agent will look for.
# Each class takes only the message; the code and status are fixed by the class.
_ERROR_CLASSES: tuple[Callable[[str], ConnectorError], ...] = (
    AuthMissingError,
    RateLimitedError,
    UpstreamTimeoutError,
    TransportDownError,
    ParserDriftError,
    BadRequestError,
    PermissionDeniedError,
    ChallengeRequiredError,
    NotFoundError,
)


def guide_uri(tool_name: str) -> str:
    """The guide URI for one registered tool name.

    The prefix before the first underscore is the tool's source namespace
    (``compare_prices`` -> ``compare``), the same split
    ``scripts/gen_tools_doc.py`` groups the published tables by, and unique per
    mounted server because tool names are.
    """
    return f"{GUIDE_SCHEME}://{tool_name.partition('_')[0]}/{tool_name}"


def guide_pointer(tool_name: str) -> str:
    """The one docstring line that names a tool's guide.

    Fixed wording, so the docstring line and the registered URI cannot say
    different things: ``test_tool_docstring_sections.py`` compares this string
    with the live description of every mounted tool.
    """
    return f"Full field list and error codes: `{guide_uri(tool_name)}`."


def tool_has_guide(tool_name: str) -> bool:
    """Whether this module serves reference text for the tool."""
    return tool_name in GUIDES


# START_BLOCK_SERIALIZED_FIELDS
# These tools return untyped dictionaries or SDK image content, so no Pydantic
# field inventory exists. Keep their native keys explicit, not ToolResult's
# service fields. Typed tools below always derive their full serialization schema.
_NATIVE_OUTPUT_FIELDS = {
    "compare_sources": [
        "installed",
        "searchable",
        "not_installed",
        "deselected",
        "categories",
        "presets",
        "notes",
        "source_timeout_s",
        "server_version",
        "server_started_at",
        "process_id",
    ],
    "compare_verify_offer": ["source", "product_id_or_url", "card", "price_verification", "identity_verification"],
    "decision_inspect": ["source", "product_id_or_url", "card"],
    "compare_browser_snapshot": [
        "width",
        "height",
        "captured_at",
        "handoff_expires_at",
        "operation",
        "page_origin",
        "mime_type",
        "image_delivered",
        "image_policy",
        "image_omitted_reason",
    ],
}
_NATIVE_OPTIONAL_FIELDS = {
    "compare_verify_offer": {"identity_verification"},
    "compare_browser_snapshot": {"mime_type"},
}


def _native_output_schema(tool_name: str) -> dict[str, Any] | None:
    fields = _NATIVE_OUTPUT_FIELDS.get(tool_name)
    if fields is None:
        return None
    optional = _NATIVE_OPTIONAL_FIELDS.get(tool_name, set())
    schema: dict[str, Any] = {
        "type": "object",
        "properties": {name: {} for name in fields},
        "required": [name for name in fields if name not in optional],
        "additionalProperties": False,
    }
    if tool_name == "compare_verify_offer":
        schema["properties"]["price_verification"] = {
            "anyOf": [
                {"type": "null"},
                {
                    "type": "object",
                    "properties": {
                        "expected_price_rub": {"type": "number"},
                        "observed_price_rub": {"type": ["number", "null"]},
                        "delta_rub": {"type": ["number", "null"]},
                        "matches": {"type": ["boolean", "null"]},
                        "price_kind": {"type": "string"},
                    },
                    "required": ["expected_price_rub", "observed_price_rub", "delta_rub", "matches"],
                    "additionalProperties": False,
                },
            ]
        }
    return schema


def _guide_output_schema(tool: Tool) -> dict[str, Any] | None:
    """Recover typed fields even after the advertised schema was compacted.

    Serialization mode and by_alias=True describe what tools/call emits, not
    the Python attribute names. ToolResult is SDK plumbing, not native image
    metadata, so its service fields must never become a guide field list.
    """
    native_schema = _native_output_schema(tool.name)
    if native_schema is not None:
        return native_schema
    fn = getattr(tool, "fn", None)
    annotation = get_type_hints(fn).get("return") if fn is not None else None
    if annotation is ToolResult:
        return None
    schema = TypeAdapter(annotation).json_schema(mode="serialization", by_alias=True) if annotation else {}
    advertised = tool.output_schema or {}
    if not (schema.get("properties") or schema.get("$ref") or schema.get("anyOf")):
        # Plain dict annotations have no declared fields; use an explicit tool
        # output schema when available, otherwise keep the untyped prose.
        return advertised if advertised.get("properties") else None
    if advertised.get("x-fastmcp-wrap-result"):
        definitions = schema.pop("$defs", None)
        schema = {
            "type": "object",
            "properties": {"result": schema},
            "required": ["result"],
            "x-fastmcp-wrap-result": True,
            **({"$defs": definitions} if definitions else {}),
        }
    return schema


def render_guide(tool_name: str, output_schema: dict[str, Any] | None = None) -> str:
    """Render behavioral notes plus the tool's generated serialized field schema.

    Untyped dictionaries keep their explicit field prose. A missing guide is a
    programming error; registration checks the table before calling this.
    """
    reference = GUIDES[tool_name]
    error_rows = []
    for factory in _ERROR_CLASSES:
        error = factory("")
        name = type(error).__name__
        if name in reference.partition("## Error Format")[2]:
            error_rows.append(f"| {name} | `{error.code.value}` |")
    codes = ""
    if error_rows:
        codes = "\n\n## Error codes\n\n| Error class | JSON error |\n| --- | --- |\n" + "\n".join(error_rows)
    fields = ""
    if output_schema is not None:
        fields = (
            "\n\n## Serialized output fields\n\n"
            "Typed lists are generated from the tool's serialization model/output schema;\n"
            "untyped native dictionary/image keys are explicit. Property names are actual\n"
            "JSON keys (including aliases); nested definitions retain model types and units.\n"
            "Python None is JSON null: unknown or absent, never an invented zero. A real\n"
            "zero count/stock is distinct from null. Nullable objects have no child fields\n"
            "when null; lists may be empty. Read health/warnings before quoting partial data.\n\n"
            f"```json\n{json.dumps(output_schema, ensure_ascii=False, indent=2)}\n```"
        )
    return f"# {tool_name}\n\n{reference}{fields}{codes}\n\n{REFERENCE_POINTER}\n"


# END_BLOCK_SERIALIZED_FIELDS


# START_BLOCK_ERRORS
def _error_rows() -> list[tuple[ErrorCode, int | None]]:
    """Every code with the HTTP status the taxonomy gives it.

    Read off ``ErrorCode`` and the connector error classes rather than copied: a
    code added to ``errors.py`` appears here, and one removed disappears. The
    classes fix the order; a bare code with no dedicated class still makes the
    list.
    """
    rows: list[tuple[ErrorCode, int | None]] = []
    for error_class in _ERROR_CLASSES:
        error = error_class("reference")
        rows.append((error.code, error.status_code))
    seen = {code for code, _ in rows}
    rows.extend((code, None) for code in ErrorCode if code not in seen)
    return rows


def render_error_reference() -> str:
    """The shared error document, generated from the taxonomy.

    Every code of :class:`~mcp_core.errors.ErrorCode` appears with its wire value,
    its HTTP status where it has one, and whether a retry can help. The table is
    derived, so it cannot drift from ``errors.py``.
    """
    lines = [
        ERROR_REFERENCE_HEADING,
        "",
        "Every marketplace tool reports a failure as one FastMCP ToolError whose message is a",
        "JSON object: `{error, message, retryable, tool, next_step, provider?, retry_after_s?, status_code?, old_build?}`.",
        "`tool` is the requested tool name; `next_step` is one sentence naming the next call or human action.",
        "For `rate_limited`, `timeout` and `transport_down`, `retry_after_s` is always present: the supplied",
        "delay, otherwise the source's live pacing floor (3 seconds for an unknown/profile transport).",
        "Except a block a person must clear (`transport_down` with `status_code` 403): it keeps only a delay the",
        "source supplied, and `next_step` says to clear the block first, as the message says.",
        "A source whose rate limit is policy, not a pause (Citilink), says not to retry now; the delay stays.",
        "A tool this server does not list is never named (a standalone server has no `compare_prices`).",
        "`not_found` names the source's registry listing tool (`detmir_category` where there is no search).",
        "`bad_request` names a schema parameter its message names in full (or the one of which it names two",
        "parts) and otherwise names none; `auth_missing` names the configured setting",
        "where one is required; only the user sets keys.",
        "`challenge_required` keeps its existing `user_action`; follow it before calling the named tool again.",
        "Optional `old_build` is informational (`info:old_build`): `version`, `released`, `age_days`, `upgrade`.",
        "Only `parser_drift`, `transport_down`, `challenge_required` and `rate_limited` add it for a build",
        "older than 30 days. An unparseable release date adds nothing. No network call is made.",
        "The upgrade text is: if a newer version exists: uvx ru-marketplace-mcp@latest "
        "(or: pip install -U ru-marketplace-mcp).",
        "A challenge also carries `requires_user_action`, `retryable_now=false`, `retry_when`,",
        "`user_action` and `challenge_type`; while the browser handoff is open it adds",
        "`handoff_id` together with `handoff_expires_at`.",
        "",
        "For old-build parser drift, `next_step` starts with the conditional upgrade command above.",
        "Examples below use `<tool>` and a 3-second pacing floor; actual answers name the requested tool.",
        "",
        "| code | http | retryable | what it means | next_step example |",
        "| --- | --- | --- | --- | --- |",
    ]
    for code, status in _error_rows():
        lines.append(
            f"| `{code.value}` | {status if status is not None else '—'} | "
            f"{'yes' if code.retryable else 'no'} | {_CODE_NOTES.get(code.value, '')} | "
            f"{error_next_step(code, '<tool>', {'retry_after_s': 3.0, 'message': 'access refused'}, parameters=('<parameter>',))} |"
        )
    return "\n".join(lines) + "\n"


# END_BLOCK_ERRORS


# START_BLOCK_REGISTER
def _register_text_resource(mcp: FastMCP, uri: str, summary: str, text: str | Callable[[], str]) -> bool:
    """Register one lazily-read text resource unless this server already has it.

    ``Resource.from_function`` only runs its callable when a client reads the
    URI, so passing a zero-argument renderer defers guide schema generation and
    error-table formatting until read time. The duplicate check is not
    theoretical: the unified server is built by importing connector modules that
    each register their own resources, and FastMCP's local provider raises on a
    repeated component key.
    """
    provider = getattr(mcp, "_local_provider", None)
    components: dict[str, Any] = getattr(provider, "_components", {})
    if Resource.make_key(uri) + "@" in components:
        return False
    if callable(text):

        def _read_resource() -> str:
            return text()
    else:
        body = text

        def _read_resource() -> str:
            return body

    mcp.add_resource(Resource.from_function(fn=_read_resource, uri=uri, name=uri, description=summary))
    return True


class SharedErrorReference(Transform):
    """Hide a mounted child's copy of the shared error reference.

    One URI should mean one document. Every connector registers
    ``marketplace://errors`` for its own standalone server, and a server that
    mounts several of them would otherwise list that URI once per child while
    ``resources/read`` can only ever reach the mounting server's own copy.

    A transform rather than deleting the child's component: deleting mutates a
    module that another server, or another test, may still be using in the same
    process, and that leaked — importing the unified server silently stripped
    the resource from a standalone connector's surface.
    """

    async def list_resources(self, resources: Sequence[Resource]) -> Sequence[Resource]:
        return [resource for resource in resources if str(resource.uri) != ERROR_REFERENCE_URI]


SHARED_ERROR_REFERENCE = SharedErrorReference()


def mount_child(parent: FastMCP, child: FastMCP) -> None:
    """Mount ``child`` on ``parent``, hiding the child's shared error reference.

    The parent keeps the one copy of ``marketplace://errors`` its profile
    serves; the child keeps its own for standalone use (R-TOOL-RESOURCES). Like
    ``parent.mount(child)`` in every other respect: the child's lifespan and
    middleware still run, and its tools and guides keep their names.
    """
    parent.add_provider(FastMCPProvider(child).wrap_transform(SHARED_ERROR_REFERENCE))


def _guide_renderer(tool: Tool) -> Callable[[], str]:
    def _render() -> str:
        return render_guide(tool.name, _guide_output_schema(tool))

    return _render


def register_reference_resources(mcp: FastMCP) -> int:
    """Register this server's tool guides and the shared error reference.

    Called after every ``@mcp.tool`` of a server, and after ``mount()`` in the
    unified server, which owns the single copy of the shared table. Returns how
    many resources were added, so a caller can choose to log the surface it
    published.
    """
    added = 0
    for tool in registered_tools(mcp):
        if not tool_has_guide(tool.name):
            continue
        summary = f"Reference for `{tool.name}`: its return format and error mapping."
        if _register_text_resource(mcp, guide_uri(tool.name), summary, _guide_renderer(tool)):
            added += 1
    if _register_text_resource(
        mcp,
        ERROR_REFERENCE_URI,
        "Every error code a marketplace tool can return, with retryability and the JSON envelope.",
        render_error_reference,
    ):
        added += 1
    return added


# END_BLOCK_REGISTER
