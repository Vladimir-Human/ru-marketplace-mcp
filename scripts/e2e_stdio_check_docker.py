"""End-to-end stdio MCP check through the published OCI package.

The local e2e check spawns console scripts on PATH. This one proves the exact
artifact the MCP Registry will advertise: `docker run --rm -i <image>` with the
stdio variant of the Dockerfile, defaulting to the unified marketplace server.
Uses only the standard library so it runs on a GitHub-hosted Ubuntu runner
without installing the Python MCP SDK.

Set MCP_DOCKER_IMAGE to the image reference and MCP_EXPECTED_VERSION to the
release version, then run: python scripts/e2e_stdio_check_docker.py
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

from stdio_probe import StdioProbe

REPO_ROOT = Path(__file__).resolve().parents[1]
_FALLBACK_TOOLS = 39
_FALLBACK_MOUNTS = 13


def expected_surface(root: Path = REPO_ROOT) -> tuple[int, int]:
    """Derive (marketplace tools, mounted source count) from sources*.py using stdlib AST only."""
    sources_path = root / "packages" / "mcp-core" / "src" / "mcp_core" / "sources.py"
    if not sources_path.is_file():
        return _FALLBACK_TOOLS, _FALLBACK_MOUNTS
    paths = [sources_path, *sorted(sources_path.parent.glob("sources_*.py"))]
    tools: int | None = None
    mounts = 0
    for path in paths:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "SourceSpec"):
                continue
            fields: dict[str, object] = {}
            for kw in node.keywords:
                if kw.arg in {"name", "mount", "tools"}:
                    try:
                        fields[kw.arg] = ast.literal_eval(kw.value)
                    except (TypeError, ValueError):
                        pass
            if isinstance(fields.get("mount"), str) and fields["mount"]:
                mounts += 1
            if fields.get("name") == "marketplace" and isinstance(fields.get("tools"), int):
                tools = fields["tools"]
    if tools is None or mounts == 0:
        return _FALLBACK_TOOLS, _FALLBACK_MOUNTS
    return tools, mounts


# Derived from packages/mcp-core/src/mcp_core/sources.py via stdlib AST (fallback 39 / 13).
EXPECTED_TOOLS, EXPECTED_MOUNTS = expected_surface()
TIMEOUT_S = 120.0


def probe(image: str, expected_version: str) -> int:
    container = f"mcp-stdio-probe-{uuid.uuid4().hex}"
    try:
        return _probe(image, container, expected_version)
    finally:
        # Killing an attached Docker CLI does not guarantee removal of its container.
        # --rm may already have removed it after normal EOF; that is harmless.
        try:
            subprocess.run(
                ["docker", "rm", "--force", container],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass


def _probe(image: str, container: str, expected_version: str) -> int:
    deadline = time.monotonic() + TIMEOUT_S
    with StdioProbe(["docker", "run", "--rm", "--name", container, "-i", image]) as session:
        initialized = session.initialize("docker-stdio-probe", deadline)
        server_info = initialized.get("serverInfo")
        version = server_info.get("version") if isinstance(server_info, dict) else None
        if version != expected_version:
            raise RuntimeError(f"initialize server version: expected {expected_version}, got {version}")
        tools = session.list_tools(deadline)
        if len(tools) != EXPECTED_TOOLS:
            raise RuntimeError(f"expected {EXPECTED_TOOLS} tools, got {len(tools)}")
        session.send(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "marketplace_sources", "arguments": {}},
            }
        )
        result = session.response(3, deadline)
        if result.get("isError"):
            raise RuntimeError(f"marketplace_sources returned an error: {result}")
        content = result.get("structuredContent") or {}
        version = content.get("server_version")
        if version != expected_version:
            raise RuntimeError(f"marketplace_sources server version: expected {expected_version}, got {version}")
        mounted = content.get("mounted_count") or 0
        if mounted != EXPECTED_MOUNTS:
            raise RuntimeError(f"expected {EXPECTED_MOUNTS} mounted sources, got {mounted}")
        print(f"PASS: docker stdio MCP v{expected_version}, {len(tools)} tools, {mounted} sources mounted")
        return 0


def main() -> int:
    image = os.environ.get("MCP_DOCKER_IMAGE")
    if not image:
        print("MCP_DOCKER_IMAGE is not set", file=sys.stderr)
        return 2
    expected_version = os.environ.get("MCP_EXPECTED_VERSION")
    if not expected_version:
        print("MCP_EXPECTED_VERSION is not set", file=sys.stderr)
        return 2
    print(f"probe {image}")
    try:
        return probe(image, expected_version)
    except Exception as exc:
        print(f"FAIL: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
