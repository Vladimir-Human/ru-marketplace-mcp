"""Exercise card identity and cooldown recovery through actual MCP stdio sessions."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastmcp import Client
from fastmcp.client.transports import StdioTransport
from mcp.types import TextContent
from mcp_types.version import MODERN_PROTOCOL_VERSIONS

FIXTURES = Path(__file__).parent / "fixtures"
MILK = {"slug_or_url": "moloko-3-49759"}
MILK_PATH = "/goods/moloko-3-49759/"


@pytest.fixture(params=["legacy", "auto"], ids=["handshake", "sessionless"])
def stdio_mode(request: pytest.FixtureRequest) -> str:
    return request.param


def _client(mode: str, scenario: str, directory: Path) -> Client:
    transport = StdioTransport(
        command=sys.executable,
        args=[str(Path(__file__).resolve()), scenario, str(directory)],
        env={"MCP_TRANSPORT": "stdio"},
        keep_alive=False,
    )
    return Client(transport, mode=mode, timeout=30)


def _check_protocol(client: Client, mode: str) -> None:
    assert (client.protocol_version in MODERN_PROTOCOL_VERSIONS) is (mode == "auto")


async def _error(client: Client, **kwargs: Any) -> dict[str, Any]:
    result = await client.call_tool("vkusvill_card", kwargs or MILK, raise_on_error=False)
    assert result.is_error, result.structured_content
    assert isinstance(result.content[0], TextContent)
    return json.loads(result.content[0].text)


def _calls(directory: Path) -> list[str]:
    return (directory / "calls").read_text(encoding="utf-8").splitlines()


async def _assert_recovered(client: Client) -> None:
    for _ in range(2):
        result = (await client.call_tool("vkusvill_card", MILK)).structured_content
        assert result is not None
        assert result["product_id"] == "49759"
        assert result["price_rub"] == 115.0
        assert result["url"] == f"https://vkusvill.ru{MILK_PATH}"
        assert result["meta"]["healthy"] is True


@pytest.mark.req("R-VKUSVILL-CONNECTOR", "R-VKUSVILL-CONNECTOR.isolation")
@pytest.mark.req("R-CACHE-VALIDATED")
async def test_foreign_card_is_refused_before_cache_then_correct_card_caches(stdio_mode: str, tmp_path: Path) -> None:
    async with _client(stdio_mode, "identity", tmp_path) as client:
        _check_protocol(client, stdio_mode)
        error = await _error(client)
        assert error["error"] == "parser_drift"
        assert error["provider"] == "vkusvill"
        await _assert_recovered(client)
    assert _calls(tmp_path) == [MILK_PATH, MILK_PATH]


@pytest.mark.req("R-VKUSVILL-CONNECTOR", "R-VKUSVILL-CONNECTOR.isolation")
@pytest.mark.req("R-CACHE-AND-FAULT-ISOLATION", "R-CACHE-AND-FAULT-ISOLATION.cooldown-propagation")
async def test_429_reports_initial_wait_and_refuses_io_until_expiry(stdio_mode: str, tmp_path: Path) -> None:
    clock = tmp_path / "clock"
    clock.write_text("100", encoding="utf-8")
    async with _client(stdio_mode, "cooldown", tmp_path) as client:
        _check_protocol(client, stdio_mode)
        for now, wait in ((100, 40), (101, 39), (139.5, 0.5)):
            clock.write_text(str(now), encoding="utf-8")
            error = await _error(client, slug_or_url="syr-probe-92177" if now == 101 else MILK["slug_or_url"])
            assert error["error"] == "rate_limited"
            assert error["provider"] == "vkusvill"
            assert error["status_code"] == 429
            assert error["retry_after_s"] == wait
            assert _calls(tmp_path) == [MILK_PATH]
        clock.write_text("140", encoding="utf-8")
        await _assert_recovered(client)
    assert _calls(tmp_path) == [MILK_PATH, MILK_PATH]


def _serve(scenario: str, directory: Path) -> int:
    """Fake only socket I/O and the cooldown clock, in the isolated stdio child."""
    from mcp_core import pacing
    from vkusvill_connector import server
    from vkusvill_connector.__main__ import main

    assert scenario in {"identity", "cooldown"}
    server._limiter.min_gap_s = 0.0
    if scenario == "cooldown":
        pacing._SHARED_COOLDOWNS = pacing.HostCooldowns(
            clock=lambda: float((directory / "clock").read_text(encoding="utf-8"))
        )
    total = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal total
        total += 1
        with (directory / "calls").open("a", encoding="utf-8") as log:
            log.write(f"{request.url.path}\n")
        assert request.method == "GET"
        assert request.url.host == "vkusvill.ru"
        assert request.url.path == MILK_PATH
        if total == 1 and scenario == "cooldown":
            return httpx.Response(429, headers={"Retry-After": "40"}, text="Try later")
        filename = "card_orange_bulk.html" if total == 1 else "card_milk.html"
        return httpx.Response(200, text=(FIXTURES / filename).read_text(encoding="utf-8"))

    def client(**kwargs: Any) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(respond))

    server.build_client = client
    return main()


if __name__ == "__main__":
    raise SystemExit(_serve(sys.argv[1], Path(sys.argv[2])))
