"""Direct tests for mcp_core and mcp_core.transport public facades.

START_MODULE_CONTRACT
PURPOSE: Pin complete facade exports, version/release-date metadata and browser-free importability.
SCOPE: mcp_core.__init__ and mcp_core.transport.__init__; real subprocess import test blocking optional browser deps.
DEPENDS: mcp_core, mcp_core.transport; pytest; stdlib datetime, pathlib, subprocess, sys, tomllib.
LINKS: M-CORE; M-TRANSPORT; R-TRANSPORT; R-VERSION; R-OLD-BUILD-INFO.
END_MODULE_CONTRACT
START_MODULE_MAP
  test_mcp_core_facade_exports_and_release_metadata: Pin __all__, canonical bindings, version and release date.
  test_transport_facade_exports_and_imports_without_optional_browser_packages: Prove zero eager playwright/websockets import.
END_MODULE_MAP
"""

from __future__ import annotations

import datetime
import subprocess
import sys
import tomllib
from pathlib import Path

import mcp_core
import mcp_core.errors as errors_mod
import mcp_core.http as http_mod
import mcp_core.logging as logging_mod
import mcp_core.redact as redact_mod
import mcp_core.transport as transport_mod
import mcp_core.transport.cdp_budget as budget_mod
import mcp_core.transport.http_tier as http_tier_mod
import pytest

ROOT = Path(__file__).resolve().parents[3]


@pytest.mark.req("R-VERSION", "R-OLD-BUILD-INFO")
def test_mcp_core_facade_exports_and_release_metadata() -> None:
    expected_all = [
        "AuthMissingError",
        "BadRequestError",
        "ConnectorError",
        "ErrorCode",
        "NotFoundError",
        "ParserDriftError",
        "PermissionDeniedError",
        "RateLimitedError",
        "TransportDownError",
        "UpstreamTimeoutError",
        "classify_http_error",
        "get_timeout",
        "log_event",
        "parse_retry_after",
        "raise_tool_error",
        "redact_error_text",
    ]
    assert mcp_core.__all__ == expected_all
    for name in expected_all:
        exported = getattr(mcp_core, name)
        owner = next(
            (mod for mod in (errors_mod, http_mod, logging_mod, redact_mod) if hasattr(mod, name)),
            None,
        )
        assert owner is not None and exported is getattr(owner, name), name

    root_version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    assert mcp_core.__version__ == root_version
    datetime.date.fromisoformat(mcp_core.__release_date__)


@pytest.mark.req("R-TRANSPORT")
def test_transport_facade_exports_and_imports_without_optional_browser_packages() -> None:
    expected_all = [
        "DEFAULT_USER_AGENT",
        "RETRYABLE_STATUSES",
        "BodyTooLargeError",
        "HostRefusingError",
        "HttpResponse",
        "NavigationBudget",
        "PoliteGate",
        "RateLimiter",
        "budget_snapshot",
        "build_client",
        "get_text_budgeted",
        "get_text_with_retries",
        "navigation_budget",
        "proxy_from_env",
        "read_capped_bytes",
        "read_capped_text",
        "request_with_retries",
    ]
    assert transport_mod.__all__ == expected_all
    for name in expected_all:
        exported = getattr(transport_mod, name)
        owner = next((mod for mod in (http_tier_mod, budget_mod) if hasattr(mod, name)), None)
        assert owner is not None and exported is getattr(owner, name), name

    # Prove in a clean subprocess that importing mcp_core and mcp_core.transport
    # succeeds even when optional browser dependencies (playwright, websockets) are absent.
    probe = (
        "import sys\n"
        "class _BlockOptional:\n"
        "    def find_spec(self, fullname, path, target=None):\n"
        "        top = fullname.split('.')[0]\n"
        "        if top in {'playwright', 'websockets'}:\n"
        "            raise ModuleNotFoundError(f'blocked optional dependency: {fullname}')\n"
        "        return None\n"
        "sys.meta_path.insert(0, _BlockOptional())\n"
        "import mcp_core, mcp_core.transport\n"
        "assert 'mcp_core.transport.chrome_cdp' not in sys.modules\n"
        "assert 'playwright' not in sys.modules\n"
        "assert 'websockets' not in sys.modules\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == "", "importing facades must emit zero bytes to stdout"


@pytest.mark.req("R-TRANSPORT")
def test_lazy_facades_do_not_eagerly_import_fastmcp_or_httpx() -> None:
    """PEP 562 lazy facades keep CLI --help and pure imports off fastmcp/httpx/playwright."""
    probe = (
        "import sys\n"
        "import mcp_core, mcp_core.transport, mcp_core.errors, mcp_core.runtime_cli\n"
        "for heavy in ('fastmcp', 'mcp', 'httpx', 'playwright', 'curl_cffi', 'uvicorn', 'starlette', 'rich'):\n"
        "    assert heavy not in sys.modules, f'eagerly imported {heavy}'\n"
        "assert mcp_core.ErrorCode.TIMEOUT.value == 'timeout'\n"
        "assert 'httpx' not in sys.modules\n"
        "assert 'fastmcp' not in sys.modules\n"
        "assert 'get_timeout' in dir(mcp_core)\n"
        "assert 'request_with_retries' in dir(mcp_core.transport)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
