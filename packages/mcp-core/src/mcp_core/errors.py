# START_MODULE_CONTRACT
# PURPOSE: Encode provider-neutral failures as machine-readable MCP ToolErrors.
# SCOPE: Error taxonomy, retryability, optional status and user-action/challenge metadata;
#        optional old-build information and pure next-call guidance; outgoing string fields are redacted.
# DEPENDS: M-REDACT,M-BUILD-AGE,M-SOURCES; FastMCP ToolError; stdlib json,re,collections.abc,enum,typing.
# LINKS: M-ERRORS; M-CORE; M-HTTP; M-BROWSER-HANDOFF; M-CHALLENGE; M-REDACT; R-OLD-BUILD-INFO; R-ERROR-NEXT-STEP; R-EARLY-BLOCK-HANDOFF.metadata.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# ErrorCode: Enumerate stable wire codes and their retryability.
# ConnectorError: Carry provider/status/retry metadata and serialize failures.
# AuthMissingError: Represent missing authentication with status 401.
# RateLimitedError: Represent provider throttling and optional retry delay.
# UpstreamTimeoutError: Represent upstream request deadlines.
# TransportDownError: Represent transport refusal or outage.
# ParserDriftError: Represent upstream parser/schema drift.
# BadRequestError: Represent invalid requests with status 400.
# NotFoundError: Represent unavailable resources with status 404.
# PermissionDeniedError: Represent forbidden access with status 403.
# ChallengeRequiredError: Add retry timing, user action, challenge and optional handoff metadata.
# error_next_step: Derive one recovery sentence for every ErrorCode from supplied context.
# needs_a_person: Tell a block only a person can clear from a transient transport failure.
# raise_tool_error: Redact and raise a FastMCP ToolError from a serialized connector error.
# raise_tool_error_from: Raise the ToolError for any exception, keeping a ConnectorError's fields.
# END_MODULE_MAP
from __future__ import annotations

import json
import re
from collections.abc import Collection, Mapping, Sequence
from enum import StrEnum
from typing import TYPE_CHECKING, Any, NoReturn

from mcp_core.build_age import old_build_info
from mcp_core.redact import redact_value
from mcp_core.sources import ALIASES, BY_NAME, ROUTE_API, SOURCES, UNBLOCK_PAGES, SourceSpec, source_route

if TYPE_CHECKING:
    from fastmcp.exceptions import ToolError as ToolError


def _resolve_provider_source(provider: str | None) -> SourceSpec | None:
    """Resolve a provider tag, alias or host string to its canonical SourceSpec."""
    if not provider:
        return None
    key = provider.strip().lower()
    if key in BY_NAME:
        return BY_NAME[key]
    if key in ALIASES:
        return BY_NAME[ALIASES[key]]
    for spec in SOURCES:
        if any(
            key == host or (host.startswith(".") and key.endswith(host)) for host in (*spec.page_hosts, *spec.hosts)
        ):
            return spec
    return None


class ErrorCode(StrEnum):
    AUTH_MISSING = "auth_missing"
    RATE_LIMITED = "rate_limited"
    TIMEOUT = "timeout"
    TRANSPORT_DOWN = "transport_down"
    PARSER_DRIFT = "parser_drift"
    BAD_REQUEST = "bad_request"
    PERMISSION_DENIED = "permission_denied"
    CHALLENGE_REQUIRED = "challenge_required"
    NOT_FOUND = "not_found"

    @property
    def retryable(self) -> bool:
        return self in (
            ErrorCode.RATE_LIMITED,
            ErrorCode.TIMEOUT,
            ErrorCode.TRANSPORT_DOWN,
            ErrorCode.CHALLENGE_REQUIRED,
        )


class ConnectorError(Exception):
    def __init__(
        self,
        code: ErrorCode,
        message: str,
        *,
        provider: str | None = None,
        retry_after_s: float | None = None,
        status_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.provider = provider
        self.retry_after_s = retry_after_s
        self.status_code = status_code

    def to_dict(self) -> dict:
        return {
            "error": self.code.value,
            "message": str(self),
            "retryable": self.code.retryable,
            **({"provider": self.provider} if self.provider else {}),
            **({"retry_after_s": self.retry_after_s} if self.retry_after_s is not None else {}),
            **({"status_code": self.status_code} if self.status_code is not None else {}),
        }


class AuthMissingError(ConnectorError):
    def __init__(self, message: str = "authentication missing or invalid", *, provider: str | None = None) -> None:
        super().__init__(ErrorCode.AUTH_MISSING, message, provider=provider, status_code=401)


class RateLimitedError(ConnectorError):
    def __init__(
        self,
        provider: str,
        *,
        retry_after_s: float | None = None,
        message: str | None = None,
    ) -> None:
        super().__init__(
            ErrorCode.RATE_LIMITED,
            message or f"{provider} rate-limited",
            provider=provider,
            retry_after_s=retry_after_s,
            status_code=429,
        )


class UpstreamTimeoutError(ConnectorError):
    def __init__(self, message: str = "upstream request timed out", *, provider: str | None = None) -> None:
        super().__init__(ErrorCode.TIMEOUT, message, provider=provider)


class TransportDownError(ConnectorError):
    def __init__(
        self,
        message: str = "upstream transport error",
        *,
        provider: str | None = None,
        status_code: int | None = None,
        retry_after_s: float | None = None,
    ) -> None:
        super().__init__(
            ErrorCode.TRANSPORT_DOWN, message, provider=provider, status_code=status_code, retry_after_s=retry_after_s
        )


class ParserDriftError(ConnectorError):
    def __init__(self, message: str = "upstream response parser drift", *, provider: str | None = None) -> None:
        super().__init__(ErrorCode.PARSER_DRIFT, message, provider=provider)


class BadRequestError(ConnectorError):
    def __init__(self, message: str = "bad request") -> None:
        super().__init__(ErrorCode.BAD_REQUEST, message, status_code=400)


class NotFoundError(ConnectorError):
    def __init__(self, message: str = "resource not found", *, provider: str | None = None) -> None:
        super().__init__(ErrorCode.NOT_FOUND, message, provider=provider, status_code=404)


class PermissionDeniedError(ConnectorError):
    def __init__(self, message: str = "permission denied") -> None:
        super().__init__(ErrorCode.PERMISSION_DENIED, message, status_code=403)


class ChallengeRequiredError(ConnectorError):
    """A marketplace requires a user-mediated browser challenge completion.

    R-CHALLENGE-ACTION: the serialized fields alone must tell the agent that a
    plain retry now cannot pass the challenge (``retryable_now`` is false even
    though the code stays ``retryable`` as documented), that a human must act,
    what that action is (``user_action`` names the real CLI command or the tab
    this error kept open) and when to call again (``retry_when``). The message
    never promises a tab when retention is off: ``user_action`` is derived from
    the handoff fields, which appear only when ``CHROME_CHALLENGE_HANDOFF_S``
    kept the page, and from the explicit override a source passes when its own
    tier cannot reach the CLI's browser-backed path.
    """

    def __init__(
        self,
        message: str,
        *,
        provider: str | None = None,
        challenge_type: str = "captcha",
        handoff_expires_at: str | None = None,
        handoff_id: str | None = None,
        user_action: str | None = None,
    ) -> None:
        super().__init__(ErrorCode.CHALLENGE_REQUIRED, message, provider=provider, status_code=403)
        self.challenge_type = challenge_type
        self.handoff_expires_at = handoff_expires_at
        self.handoff_id = handoff_id
        # A source whose tier is not the CLI's browser-backed path passes the
        # exact manual step; the derived action below is right for the rest.
        self.user_action = user_action

    def _derived_user_action(self) -> str:
        """The one action that actually unblocks this configuration.

        Retention is the switch: a retained page is completed in place, while
        with retention off the operator opens one through the CLI. Never claim
        a kept-open tab when there is none.
        """
        if self.user_action:
            return self.user_action
        if self.handoff_id or self.handoff_expires_at:
            handle = self.handoff_id or self.handoff_expires_at
            return (
                f"Complete the challenge in the browser tab this tool kept open ({handle}); "
                "run `marketplace-mcp browser show` if the window is off-screen. Then call this "
                "tool again after the user confirms it is done."
            )
        if self.provider:
            spec = _resolve_provider_source(self.provider)
            if spec is not None and spec.name in UNBLOCK_PAGES:
                return (
                    f"Run `marketplace-mcp unblock {spec.name}` to open the challenge page in the "
                    "scraping-profile Chrome and have the user complete it there. Then call this tool "
                    "again after the user confirms it is done."
                )
            if spec is not None and source_route(spec.name) == ROUTE_API:
                return (
                    f"{spec.name} uses anonymous HTTP rather than the scraping-profile Chrome; "
                    "wait before retrying or switch network/proxy if configured, then call this tool again."
                )
            if spec is None:
                return (
                    f"Run `marketplace-mcp unblock {self.provider}` to open the challenge page in the "
                    "scraping-profile Chrome and have the user complete it there. Then call this tool "
                    "again after the user confirms it is done."
                )
        return (
            "Open the source page in the scraping-profile Chrome (run `marketplace-mcp browser show` "
            "if the window is off-screen) and have the user complete the challenge. Then call this "
            "tool again after the user confirms it is done."
        )

    def to_dict(self) -> dict:
        return {
            **super().to_dict(),
            "requires_user_action": True,
            "retryable_now": False,
            "retry_when": "after_user_confirmation",
            "user_action": self._derived_user_action(),
            "challenge_type": self.challenge_type,
            **({"handoff_expires_at": self.handoff_expires_at} if self.handoff_expires_at else {}),
            **({"handoff_id": self.handoff_id} if self.handoff_id else {}),
        }


# START_BLOCK_NEXT_STEP

# A transport_down with this status is the marketplace refusing us, not a hiccup:
# Avito, Cian, Megamarket, Ozon and Lamoda raise it when a check appears, and the
# connector's own message says a person has to clear it in Chrome.
BLOCK_STATUS_CODE = 403

# Name parts that mean nothing on their own when a parameter name is split on
# "_": "item_id_or_url" is one parameter, not four words to look for.
_NAME_STOP_PARTS = frozenset({"or", "and", "of", "to"})


def needs_a_person(code: ErrorCode, payload: Mapping[str, Any]) -> bool:
    """Whether this error is a block only a person can clear.

    A transport_down with status 403 is the marketplace refusing us. The delay
    such an error carries is the source's own advice (Lamoda: 1200); a pacing
    floor of our own would invent one and read as permission to hammer a blocked
    source a couple of seconds later.
    """
    return code == ErrorCode.TRANSPORT_DOWN and payload.get("status_code") == BLOCK_STATUS_CODE


def error_next_step(
    code: ErrorCode,
    tool: str,
    payload: Mapping[str, Any],
    *,
    source: SourceSpec | None = None,
    parameters: Sequence[str] = (),
    available: Collection[str] | None = None,
) -> str:
    """R-ERROR-NEXT-STEP: one recovery sentence, purely from supplied error/context data.

    No clock, environment, connector import or I/O: the middleware supplies the
    source, the tool's real parameter names and the tools this server lists, and
    fills a missing retry delay. A tool the server does not list (a standalone
    server has no `compare_prices` or `marketplace_health`) is never named;
    ``available=None`` means every tool is listed. The challenge's existing
    user_action stays authoritative and unmodified.

    Two rules keep the sentence honest. A block only a person can clear
    (:func:`needs_a_person`) says so instead of quoting a delay of our own, and
    a bad request names a parameter the message actually mentions: its full name,
    or — when the message names no full name — the one parameter of which it
    mentions two distinct name parts. A single shared part names no parameter.
    """

    def listed(name: str | None) -> bool:
        return name is not None and (available is None or name in available)

    if code in (ErrorCode.RATE_LIMITED, ErrorCode.TIMEOUT, ErrorCode.TRANSPORT_DOWN):
        if code == ErrorCode.RATE_LIMITED and source is not None and not source.retry_rate_limit:
            cover = "`compare_prices` covers the other sources; " if listed("compare_prices") else ""
            return f"Do not retry `{tool}` now; {cover}tell the user this source is limited."
        if needs_a_person(code, payload):
            # The block is cleared by a person, not by waiting: the message says
            # what to clear. Only a delay the source supplied is quoted.
            delay = payload.get("retry_after_s")
            wait = (
                f", not before {delay:g} seconds"
                if isinstance(delay, (int, float)) and not isinstance(delay, bool)
                else ""
            )
            return (
                f"A person must clear the block first, as the message says; "
                f"then call `{tool}` again with the same arguments{wait}."
            )
        return f"Call `{tool}` again with the same arguments after {payload['retry_after_s']:g} seconds."
    if code == ErrorCode.PARSER_DRIFT:
        health = "call `marketplace_health` for the source state; " if listed("marketplace_health") else ""
        step = f"Do not retry; {health}this source is unavailable until a fix."
        if payload.get("old_build"):
            step = "Run `uvx ru-marketplace-mcp@latest` if a newer version exists; " + step
        return step
    if code == ErrorCode.NOT_FOUND:
        listing = source.listing_tool if source is not None else None
        if listed(listing):
            return f"Check the id or URL; call `{listing}` to find the item."
        if listed("compare_prices"):
            return "Check the id or URL and source; call `compare_prices` to find an available item."
        return "Check the id or URL; this item is not available from this source."
    if code == ErrorCode.BAD_REQUEST:
        message = str(payload.get("message", ""))
        words = {word.lower() for word in re.findall(r"[A-Za-z0-9]+", message)}
        # (a) The message names a parameter outright: that is the one to fix.
        mentioned = [name for name in parameters if re.search(rf"\b{re.escape(name)}\b", message)]
        if not mentioned:
            # (b) One name part is not enough: "source" belongs to
            # per_source_limit and to sources alike, and naming the wrong one
            # sends the agent to fix an argument the message never mentioned.
            # Two distinct parts are, and only when exactly one parameter has them.
            candidates = [
                name
                for name in parameters
                if len({part for part in name.lower().split("_") if part not in _NAME_STOP_PARTS} & words) >= 2
            ]
            if len(candidates) == 1:
                mentioned = candidates
        if not mentioned:
            # The message names no parameter, not even two parts of one ("too many
            # filters"): guessing would send the agent to fix the wrong argument.
            return f"Correct the arguments the message describes, using `{tool}`'s schema, then call `{tool}` again."
        parameter = ", ".join(mentioned)
        return f"Correct the {parameter} parameter using `{tool}`'s schema, then call `{tool}` again."
    if code == ErrorCode.PERMISSION_DENIED:
        refused = re.sub(r"[.!?]+(?:\s+|$)", "; ", str(payload.get("message", "access"))).strip(" ;")
        return f"Access for `{tool}` is refused ({refused}); do not retry because a retry will not help."
    if code == ErrorCode.AUTH_MISSING:
        if payload.get("provider") == "lavka":
            action = (
                "call `marketplace_sources` to choose another source"
                if listed("marketplace_sources")
                else "use another source"
            )
            return f"Anonymous catalog access is unavailable; do not log in or supply credentials; {action}."
        setting = source.auth_setting if source is not None else None
        action = (
            f"set `{setting}` in the server environment" if setting else "restore the source's authenticated session"
        )
        return f"Ask the user to {action}, then call `{tool}` again; the agent must not set keys."
    if code == ErrorCode.CHALLENGE_REQUIRED:
        return f"Follow `user_action` and wait until the user confirms completion, then call `{tool}` again."
    raise ValueError(f"No next_step policy for {code}")


# END_BLOCK_NEXT_STEP
# START_BLOCK_TOOL_ERROR_MAPPING


def raise_tool_error(err: ConnectorError) -> NoReturn:
    from fastmcp.exceptions import ToolError as _ToolError

    payload = err.to_dict()
    if err.code in (
        ErrorCode.PARSER_DRIFT,
        ErrorCode.TRANSPORT_DOWN,
        ErrorCode.CHALLENGE_REQUIRED,
        ErrorCode.RATE_LIMITED,
    ):
        info = old_build_info()
        if info is not None:
            payload["old_build"] = info
    raise _ToolError(json.dumps(redact_value(payload), ensure_ascii=False))


def raise_tool_error_from(exc: Exception, message: str | None = None, *, provider: str | None = None) -> NoReturn:
    """Raise the ToolError for any exception, keeping a ConnectorError's fields.

    A generic handler that wraps every exception in a fresh TransportDownError
    throws away what the error already knew: a busy browser handoff carries
    409 and retry_after_s, a registry that is full carries its own reason, a
    deadline carries the timeout code, and the provider names the source.
    Those machine fields are what a caller acts on, so a ConnectorError is
    passed through unchanged. Anything else becomes the redacted transport_down
    it always was — an unexpected failure must not invent a taxonomy.

    The handler's provider fills in a missing one, so a connector's own name
    still reaches the answer.
    """
    if isinstance(exc, ConnectorError):
        if provider and not exc.provider:
            exc.provider = provider
        raise_tool_error(exc)
    raise_tool_error(TransportDownError(message or f"{type(exc).__name__}: {exc}", provider=provider))


def __getattr__(name: str) -> Any:
    if name == "ToolError":
        from fastmcp.exceptions import ToolError as _ToolError

        globals()["ToolError"] = _ToolError
        return _ToolError
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# END_BLOCK_TOOL_ERROR_MAPPING
