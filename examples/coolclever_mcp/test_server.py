"""Exercise both MCP surfaces in memory with an isolated cache."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import cool_account
import purchases
from fastmcp import Client
from server import build


class Surface(unittest.IsolatedAsyncioTestCase):
    async def test_public_default_and_private_opt_in(self):
        public = {"coolclever_search", "coolclever_promotions"}
        async with Client(build()) as client:
            self.assertEqual({t.name for t in await client.list_tools()}, public)
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.object(cool_account, "CACHE", Path(folder) / "cache.json"),
            patch.object(purchases, "HISTORY", Path(folder) / "history.json"),
        ):
            async with Client(build(True)) as client:
                tools = await client.list_tools()
                self.assertEqual(
                    {t.name for t in tools},
                    public | {"coolclever_account", "purchase_history", "purchase_summary", "product_history"},
                )
                for tool in tools:
                    self.assertTrue(tool.annotations.read_only_hint)
                    self.assertEqual(tool.annotations.open_world_hint, tool.name in public)
                    self.assertFalse(
                        {"path", "url", "profile", "cookies", "token"} & tool.input_schema["properties"].keys()
                    )
                status = await client.call_tool("coolclever_account", {"section": "balance"})
                self.assertEqual(status.structured_content["status"], "not_configured")
                history = await client.call_tool("purchase_history", {"store": "coolclever"})
                self.assertFalse(history.is_error)
