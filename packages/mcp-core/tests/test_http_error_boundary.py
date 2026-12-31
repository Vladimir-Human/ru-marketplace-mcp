"""Check HTTP refusals through FastMCP's in-process Streamable HTTP transport."""

import pytest
from fastmcp import FastMCP
from fastmcp.exceptions import McpError
from fastmcp.utilities.tests import asgi_client
from mcp_core.runtime import BearerAuthMiddleware
from mcp_types import INTERNAL_ERROR


@pytest.mark.req("R-HTTP-CORS-PNA.http-auth-and-mcp", "R-CREDENTIALS")
@pytest.mark.parametrize("mode", ["legacy", "auto"])
@pytest.mark.parametrize(
    ("token", "tenant", "message"),
    [
        ("wrong-token", "wrong-tenant", "HTTP bearer authentication required"),
        ("fixture-token", None, "HTTP tenant identity mismatch"),
        ("fixture-token", "wrong-tenant", "HTTP tenant identity mismatch"),
    ],
)
async def test_http_negotiation_refuses_with_only_a_fixed_message(
    mode: str,
    token: str,
    tenant: str | None,
    message: str,
) -> None:
    server = FastMCP("refusal-probe")
    server.add_middleware(BearerAuthMiddleware("fixture-token", "fixture-tenant"))
    headers = {"Authorization": f"Bearer {token}"}
    if tenant is not None:
        headers["X-MCP-Tenant"] = tenant

    with pytest.raises(McpError) as denied:
        async with asgi_client(server, mode=mode, headers=headers):
            pytest.fail("The server admitted a client with an invalid bearer or tenant")
    assert denied.value.error.code == INTERNAL_ERROR
    assert denied.value.error.message == message
    assert denied.value.error.data is None
