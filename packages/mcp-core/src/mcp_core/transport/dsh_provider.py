"""Optional port for the companion’s ruMarketplaceBrowser service, not a DSH tool client.

DSH web 0.4.0-rc.2: the installed dsh-doc references/packages.md lists
@deepseek-ai/dsh-browser-use as *name registration*. The installed CLI could
not resolve it or the experimental Playwright / Chrome DevTools providers.
@deepseek-ai/dsh-mcp-client/README.md describes registering server tools on
ctx.tools, not an inbound browser RPC. No profile or browser session is inferred
from the environment. Only an explicitly supplied trusted reader port can read.
"""
# START_MODULE_CONTRACT
# PURPOSE: Recognize only the project’s explicit DSH service contract at the agent boundary.
# SCOPE: Local adapter, no setup, profile access, arbitrary tools, transports, session copying or evaluation.
# DEPENDS: M-BROWSER-BRIDGE; stdlib collections.abc.
# LINKS: M-DSH-PROVIDER; M-DSH-BROWSER; R-DSH-BROWSER; R-BROWSER-BRIDGE; R-CREDENTIALS.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# DshBrowserProvider: Require an affirmative DSH service identity and inherit source-scoped public reads.
# END_MODULE_MAP

from __future__ import annotations

from collections.abc import Mapping

from mcp_core.transport.browser_bridge import AgentBrowserBridge, PublicReader


class DshBrowserProvider(AgentBrowserBridge):
    """Bind via use_browser_provider only in a trusted host adapter’s request scope."""

    name = "dsh"

    def _advertisement(self, reader: PublicReader) -> Mapping[str, object]:
        info = reader.status()
        if info.get("provider") != self.name:
            return {"status": "disabled"}
        return info
