"""Close a raw-CDP tab and confirm Chrome dropped it.

Chrome can answer ``Target.closeTarget`` with ``success: true`` and keep the
tab. The CDP simulator (scenario S4, 2026-11-17) caught it: a Citilink 429
whose body never finished left the raw-CDP tab open on Linux and Windows for
as long as the test watched, while macOS closed it. A second close removed
it every time (3 of 3 local runs). So the close is confirmed against
``Target.getTargets`` and repeated a few times, all inside one deadline.
"""
# START_MODULE_CONTRACT
# PURPOSE: Close one raw-CDP page target and confirm it is gone; open a blank one when Chrome has none.
# SCOPE: Target.closeTarget plus a Target.getTargets check over an injected browser-session send; PUT /json/new.
# DEPENDS: stdlib asyncio,collections.abc,math,typing,urllib.request.
# LINKS: M-RAW-TARGETS, M-CHROME-CDP, R-CDP-SIM-S4.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# close_target: Close a target, re-check the target list, ask again until it is gone or attempts run out.
# ensure_page_target: Open a blank tab when Chrome has none, so Playwright can attach.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
import math
import urllib.request
from collections.abc import Awaitable, Callable
from typing import Any

Send = Callable[..., Awaitable[Any]]

CLOSE_ATTEMPTS = 4
RECHECK_S = 0.25


# START_CONTRACT: close_target
# PURPOSE: Leave no raw-CDP tab behind after a call, even when Chrome ignores the first close.
# INPUTS: send(method, params, timeout=...) on the browser session; non-empty page target id; positive finite per-command timeout.
# OUTPUTS: True when the target list no longer holds the id; False for invalid inputs, exhausted attempts or failed commands.
# SIDE_EFFECTS: Up to CLOSE_ATTEMPTS Target.closeTarget and Target.getTargets commands; never raises.
# END_CONTRACT: close_target
async def close_target(send: Send, target_id: str, *, timeout_s: float, recheck_s: float = RECHECK_S) -> bool:
    """Close ``target_id`` and ask again while ``Target.getTargets`` still lists it."""
    if not isinstance(target_id, str) or not target_id.strip():
        return False
    if isinstance(timeout_s, bool) or not math.isfinite(timeout_s) or timeout_s <= 0:
        return False
    delay_s = max(0.0, float(recheck_s)) if not isinstance(recheck_s, bool) and math.isfinite(recheck_s) else RECHECK_S
    for _ in range(CLOSE_ATTEMPTS):
        try:
            await send("Target.closeTarget", {"targetId": target_id}, timeout=timeout_s)
            await asyncio.sleep(delay_s)
            listed = await send("Target.getTargets", {}, timeout=timeout_s)
        except Exception:
            return False
        infos = listed.get("targetInfos") if isinstance(listed, dict) else None
        if not isinstance(infos, list):
            return False
        if all(not isinstance(info, dict) or info.get("targetId") != target_id for info in infos):
            return True
    return False


# START_CONTRACT: ensure_page_target
# PURPOSE: Keep a running Chrome attachable after its last window was closed.
# INPUTS: CDP base URL; page target count, None when the list is unavailable.
# OUTPUTS: None.
# SIDE_EFFECTS: One PUT /json/new when the count is exactly zero; a failed request propagates.
# END_CONTRACT: ensure_page_target
def ensure_page_target(cdp_url: str, page_count: int | None) -> None:
    """Open a blank tab when Chrome has none: Playwright cannot attach to a windowless Chrome."""
    if page_count == 0:
        request = urllib.request.Request(f"{cdp_url}/json/new?about:blank", method="PUT")
        with urllib.request.urlopen(request, timeout=5):
            pass
