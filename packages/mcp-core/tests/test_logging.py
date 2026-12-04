"""Direct stderr JSON formatting, redaction and stdout-purity tests for mcp_core.logging.

START_MODULE_CONTRACT
PURPOSE: Prove log_event writes valid redacted JSON exclusively to stderr and leaves stdout byte-empty.
SCOPE: Real subprocess stdout/stderr capture and logger configuration checks.
DEPENDS: mcp_core.logging; pytest; stdlib json, logging, subprocess, sys.
LINKS: M-LOGGING; R-STDOUT; R-SECRET-REDACTION.
END_MODULE_CONTRACT
START_MODULE_MAP
  test_log_event_emits_redacted_json_to_stderr_and_zero_bytes_to_stdout: Real OS pipe capture of stdout/stderr.
  test_make_stderr_logger_reuses_single_handler_without_propagation: Verify idempotent non-propagating logger setup.
END_MODULE_MAP
"""

from __future__ import annotations

import json
import logging
import subprocess
import sys

import pytest
from mcp_core.logging import make_stderr_logger


@pytest.mark.req("R-STDOUT", "R-SECRET-REDACTION")
def test_log_event_emits_redacted_json_to_stderr_and_zero_bytes_to_stdout() -> None:
    """Real subprocess pipe capture: stdout stays completely empty while stderr carries valid redacted JSON."""
    script = (
        "from mcp_core.logging import log_event\n"
        "class _Opaque:\n"
        "    def __str__(self):\n"
        "        return 'proxy http://alice:s3cr3tpass@proxy.local:8080 failed'\n"
        "log_event('probe.check', token='Bearer secret-bearer-token-999', detail=_Opaque(), count=3)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == "", f"log_event must never write to stdout, got {result.stdout!r}"
    lines = [line for line in result.stderr.splitlines() if line.strip()]
    assert len(lines) == 1, result.stderr
    record = json.loads(lines[0])
    assert record["level"] == "INFO"
    assert record["logger"] == "mcp_connector"
    assert isinstance(record["ts"], str) and record["ts"]
    msg = record["msg"]
    assert msg["event"] == "probe.check"
    assert msg["count"] == 3
    assert "secret-bearer-token-999" not in result.stderr
    assert "s3cr3tpass" not in result.stderr
    assert "proxy.local:8080" in msg["detail"]


@pytest.mark.req("R-STDOUT")
def test_make_stderr_logger_reuses_single_handler_without_propagation() -> None:
    make_stderr_logger.cache_clear()
    name = "mcp_core.test_logging_purity_probe"
    existing = logging.getLogger(name)
    existing.handlers.clear()
    try:
        first = make_stderr_logger(name)
        second = make_stderr_logger(name)
        assert first is second
        assert first.propagate is False
        assert len(first.handlers) == 1
        handler = first.handlers[0]
        assert isinstance(handler, logging.StreamHandler)
        assert handler.stream is sys.stderr
    finally:
        existing.handlers.clear()
        make_stderr_logger.cache_clear()
