# START_MODULE_CONTRACT
# PURPOSE: Emit structured diagnostics without corrupting stdio JSON-RPC stdout.
# SCOPE: Drop request fields, correlate sampled calls, and redact every emitted string before serialization.
# DEPENDS: M-REDACT; M-TRACING; stdlib json,logging,sys,functools,typing.
# LINKS: M-LOGGING; M-CORE; M-RUNTIME; M-REDACT; M-TRACING; R-TRACING.privacy.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _DiagnosticHandler: Recover when stderr is replaced and never dump raw exception chains on a logging error.
# make_stderr_logger: Reuse a logger or configure its stderr JSON formatter.
# _redacted_json_default: Redact the str() of a value json cannot serialize.
# log_event: Redact every string, then serialize an event and caller fields.
# END_MODULE_MAP
from __future__ import annotations

import json
import logging
import re
import sys
from functools import lru_cache
from typing import Any

from mcp_core.redact import redact_error_text, redact_value
from mcp_core.tracing import current_trace

# These are caller fields, not parts of a trace. Even an ordinary search
# query or a public URL may contain private text with no credential pattern.
_PRIVATE_FIELDS = frozenset(
    {
        "query",
        "q",
        "url",
        "input",
        "raw",
        "region",
        "slug",
        "place_slug",
        "address",
        "headers",
        "authorization",
        "cookies",
        "cookie",
        "password",
        "access_token",
        "token",
        "payload",
        "body",
    }
)


class _DiagnosticHandler(logging.StreamHandler):
    def emit(self, record: logging.LogRecord) -> None:
        if getattr(self.stream, "closed", False):
            self.stream = sys.stderr
        super().emit(record)

    def handleError(self, record: logging.LogRecord) -> None:
        # logging's default failure report prints the unredacted exception
        # chain, including any tool failure being handled while we logged.
        return


@lru_cache(maxsize=1)
def make_stderr_logger(name: str = "mcp_connector") -> logging.Logger:
    logger = logging.getLogger(name)
    if logger.handlers:
        return logger
    handler = _DiagnosticHandler(sys.stderr)
    handler.setFormatter(
        logging.Formatter(
            '{"ts":"%(asctime)s","level":"%(levelname)s","logger":"%(name)s","msg":%(message)s}',
            datefmt="%Y-%m-%dT%H:%M:%S",
        )
    )
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    return logger


def _redacted_json_default(value: Any) -> str:
    return redact_error_text(str(value))


def log_event(event: str, *, level: int = logging.INFO, logger_name: str = "mcp_connector", **fields: Any) -> None:
    logger = make_stderr_logger(logger_name)
    context = current_trace()
    private = _PRIVATE_FIELDS
    if context is not None:
        # Some connector diagnostics embed a full URL in the event instead of
        # using the url field. Do not associate that text with a trace ID.
        event = re.sub(r"(?:https?|wss?)://.*", "<redacted>", event, flags=re.I | re.S)
        private = private | {"path", "detail", "error"}
        if context.sampled:
            fields.update(trace_id=context.trace_id, span_id=context.span_id, parent_span_id=context.parent_span_id)
    fields = {key: value for key, value in fields.items() if key.casefold() not in private}
    payload = json.dumps(
        redact_value({"event": event, **fields}),
        default=_redacted_json_default,
        ensure_ascii=False,
    )
    logger.log(level, payload)
