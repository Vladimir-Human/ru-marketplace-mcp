# Authenticated transport: driving your own Chrome

Some marketplaces refuse datacenter traffic outright. Ozon answers
`composer-api.bx` with an endless 307 redirect loop; no amount of TLS impersonation
clears it. The reliable answer is not a better fingerprint — it is to run the fetch
**inside a browser you already trust**, over the Chrome DevTools Protocol.

Out of 51 shipped stores, **30 run purely over anonymous HTTP** without Chrome
(Wildberries also auto-falls back to Chrome on API refusal — HTTP 401, 403, 498
or edge HTML wall — when `WB_DOM_FALLBACK=1` is left on). The remaining **21 stores** can use your local Chrome over CDP:

- **18 CDP-only stores** (no anonymous tier exists):
  - **2 require a shopper login in Chrome:** `taobao` (signed mtop API), `megamarket` (ServicePipe + authenticated session).
  - **16 require no account login:** `avito` (cards/sellers always CDP; search has HTTP tier 1), `dns`, `citilink`, `aliexpress`, `cian`, `onlinetrade`, `lenta`, `pyaterochka`, `perekrestok`, `av` (Azbuka Vkusa), `dixy`, `apteka`, `petrovich`, `vseinstrumenti`, `goldapple`, and `lemanapro`.
- **3 hybrid HTTP → CDP stores:** `ozon` (TLS impersonation first, CDP fallback when challenged), `yandex_eda` (retail search over anonymous HTTP, product cards over CDP), and `lamoda` (cards try anonymous GraphQL first and fall back once to CDP; search uses CDP).

## Read this before you enable it

CDP hands **any local process full control of the Chrome profile it is attached
to**, including every session logged into that profile. If you attach it to your
daily browser, a bug or a hostile local process inherits your banking, email and
work sessions.

So the setup below uses a **dedicated scraping profile**. That is not a nicety; it
is the entire mitigation. The other three layers:

| Mitigation | What it prevents |
|---|---|
| Separate `--user-data-dir` | Blast radius beyond the marketplaces you log into |
| `--remote-debugging-address=127.0.0.1` | Any LAN access to the debugging port |
| Scheme guard in `open_page` | An authenticated browser being aimed at `file:///` |
| Per-connector host allowlists | A crafted SKU becoming a request for `/api/personal/orders` |

**No credentials are ever stored, read or transmitted by this project.** You log in
by hand, in a browser you control. There is no credential store to leak.

## Setup

### Optional challenge handoff

Set `CHROME_CHALLENGE_HANDOFF_S=120` in the MCP server's environment to retain
DOM-detected Lamoda search and Taobao search/card challenge tabs for up to two
minutes. Default `0` disables retention; the hard maximum is 300 seconds, including
initial browser attachment/navigation. A headed Chrome and a client the server can
recognise between calls are required: an MCP session on handshake-era connections
(protocol 2025-11-25 and older), or, on sessionless 2026-07-28 connections, the
stdio server process itself, since one stdio process serves one client. A
sessionless HTTP connection names no client between requests, so there the
challenge is reported without retaining the tab. This mode does not solve CAPTCHA
or log into accounts.

An error with `handoff_expires_at` confirms a retained tab. Complete the interaction
in that tab, then repeat the same operation and arguments from the same client.
The connector reads that exact page without navigating again; a successful read
closes it. For comparison, repeat the original query with only the affected source.
Pending handoffs take precedence over successful-result caches, so another
session's cached response cannot bypass the retained page.
The original expiry never extends on retries. Different sessions and operations
receive independent tabs; at most four handoffs are active per process. Concurrent
reads of one lease or a full registry report a busy transport error.

The runtime attempts to reveal the owned browser window and prevents unrelated
connector calls from hiding it while the handoff is active. Foreground activation
is best-effort, especially for remote browsers. Expiry, errors, cancellation and
graceful shutdown close owned tabs; a hard process kill cannot guarantee expiry
in an external Chrome. Without `handoff_expires_at`, use the ordinary retry flow:
HTTP errors rejected before DOM extraction, headless runs, CLI calls and
sessionless HTTP calls do not retain a tab. No cookies, screenshots or browser profile copies
are written by the handoff runtime. A retained error also carries an opaque
`handoff_id`; a vision-capable MCP client may pass it to
`compare_browser_snapshot(handoff_id)` to receive the current viewport as an
image plus metadata. The snapshot does not solve or interpret the challenge.

### 1. Start Chrome with remote debugging

**Windows (PowerShell):**

```powershell
.\scripts\start_chrome_cdp.ps1
```

**Linux / macOS:**

```bash
./scripts/start_chrome_cdp.sh
```

Both create a scraping-only profile and bind the debugging port to localhost:

| Platform | Default profile location |
|---|---|
| Windows | `%LOCALAPPDATA%\Chrome-Scraping` |
| macOS | `~/Library/Application Support/Chrome-Scraping` |
| Linux | `${XDG_DATA_HOME:-~/.local/share}/chrome-scraping` |

Useful flags: `--port 9333`, `--profile /path/to/dir`, `--headless`.

Headless is off by default and should stay off: anti-bot systems detect headless
Chrome readily, which defeats the purpose of using a real browser.

**You do not need to close your everyday Chrome.** The launcher starts a second
Chrome with its own `--user-data-dir`, which Chrome allows next to another
profile. It refuses only the one case that cannot work: another Chrome already
holding *this* profile, which would refuse to start a second time. If a CDP
endpoint already answers on the port, the launcher says so and exits without
starting anything.

### Linux server without a physical display

A server can run normal, headed Chrome on a virtual X display; a monitor and a
browser on the MCP client's computer are not required. For example, on Debian or
Ubuntu with Chrome already installed, choose an unused display and run as your
ordinary user:

```bash
sudo apt-get install xvfb xauth
umask 077
export DISPLAY=:99
export XAUTHORITY="${XDG_DATA_HOME:-$HOME/.local/share}/chrome-scraping.Xauthority"
mkdir -p "$(dirname "$XAUTHORITY")"
touch "$XAUTHORITY"
xauth -f "$XAUTHORITY" add "$DISPLAY" . "$(mcookie)"
Xvfb "$DISPLAY" -screen 0 1280x900x24 -nolisten tcp -noreset -auth "$XAUTHORITY" &
export CHROME_HEADLESS=0
```

When Xvfb is ready, run `./scripts/start_chrome_cdp.sh` in that shell.
Keep `DISPLAY`, `XAUTHORITY`
and the same `CHROME_SCRAPING_PROFILE` in the environment of the MCP server too.
For unattended operation, supervise Xvfb and Chrome with your service manager,
starting Chrome after Xvfb. Run Chrome as an ordinary user with its sandbox.

If a site needs human interaction, view this server display through a VNC/noVNC
service bound to loopback and an authenticated SSH tunnel. Keep CDP and the viewer
off the public network. The browser and its persistent profile stay on the Linux
server. A virtual display does not guarantee that a site's browser check will pass.

### 2. The window and the two ways to reach it

The launcher scripts start the manual Chrome **on-screen** so you can log in.
`-Hidden` (PowerShell) parks it off-screen instead, `--hidden` (shell) hides the
app with ⌘H on macOS and changes nothing on Linux, and
`-Visible` is still accepted as a no-op. The connector's own autostart is
different: on Windows it deliberately parks the window off-screen so it never
takes focus. That is the window you cannot see. Logging in or clearing a check
that does not clear itself needs a human. These verbs answer that:

```console
marketplace-mcp browser start    # launch the scraping Chrome on-screen (--hidden: off-screen)
marketplace-mcp browser status   # is the endpoint reachable, which Chrome, how many tabs, where is the window
marketplace-mcp browser show     # un-minimize the window, move it on-screen, activate its first tab
```

`browser start` exits 0 when CDP answers at the end (also when it was already
running; it then points at `browser show`), and 1 with the reason otherwise.
`browser status` exits 0 when the endpoint answers and 1 when it does not, and
then prints how to start the scraping Chrome, or, when another program holds the
port, how to pick a free one. `browser show` sends browser-level
CDP commands only: it opens no page and requests nothing from any website.

### 3. Log into the marketplaces that need a session — and nothing else

In the window that opens, **only Taobao (`taobao.com`) and Megamarket
(`megamarket.ru`) strictly require a shopper login**. Other CDP stores (Ozon,
Avito, DNS, Citilink, AliExpress, Cian, OnlineTrade, Lenta, Pyaterochka,
Perekrestok, Azbuka Vkusa, Dixy, Apteka.ru, Petrovich, VseInstrumenti, Gold
Apple, Lemana PRO, Lamoda, Yandex Eda cards) work without signing into an
account once Qrator / ServicePipe checks clear in the browser. One dedicated
profile serves all of them. **Do not** sign into banking, email, or work
accounts here. Keeping it single-purpose is what bounds the risk.

DNS does not need a manual visit first. The transport waits up to about 10 s for
Qrator's HTTP 401 page to reload itself into the real page. If the check does not
clear, open dns-shop.ru in this scraping-profile Chrome, pass the check, then retry.

When `doctor` reports a wall, `marketplace-mcp unblock <source>` opens that
source's page in a new tab and waits while you pass the check or log in; it then
re-runs only that source's selfcheck. It opens pages and re-checks — it never
solves or automates a site's check.

### 4. Verify

```bash
curl -s http://127.0.0.1:9222/json/version
```

You should see Chrome's version JSON. On Windows you can also use
`Test-NetConnection 127.0.0.1 -Port 9222`.

### 5. Confirm the connector sees it

```bash
uv run python -c "
import asyncio
from ozon_connector.server import ozon_selfcheck
print(asyncio.run(ozon_selfcheck()).status)
"
```

`success` means both tiers work. `inconclusive` with a transport message means
Chrome is not reachable — recheck the port. `drift_detected` means Ozon changed its
payload shape and the connector needs updating.

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `CHROME_CDP_PORT` | `9222` | Debugging port (`auto` explicitly enables free-port fallback) |
| `CHROME_CDP_PORT_FALLBACK` | `1` | When `9222` is held by another program on loopback and `CHROME_CDP_PORT` is not pinned to a specific number, automatically reuse a verified ready port from `SCRAPING_PROFILE/.cdp-port.json` or launch on a free loopback port (never attaches to an unrelated Chrome profile); set `0` to disable |
| `CHROME_CDP_PORT_RANGE` | `9223..9232` | Candidate loopback fallback port range (falls back to an OS ephemeral port if all candidates are busy) |
| `CHROME_NAV_TIMEOUT_MS` | `20000` | Initial page-navigation timeout in milliseconds, shared by Playwright and raw CDP unless a connector supplies its own value; finite and greater than zero |
| `ALI_TIMEOUT` | `45` | AliExpress search and card-landing navigation timeout in seconds; overrides the shared navigation setting; finite and greater than zero |
| `CHROME_SCRAPING_PROFILE` | platform default above | Profile directory |
| `CHROME_BINARY` | auto-detected | Explicit path to Chrome/Chromium/Edge |
| `CHROME_STEALTH` | `1` | Windows: park the window off-screen; macOS: open tabs in the background and keep the app hidden (⌘H) so it never steals focus or switches your Space |
| `CHROME_HEADLESS` | `0` | Headless mode — detectable, use only on a display-less host |
| `OZON_CHROME_COMPAT` | `native` | `windows` opts owned Ozon CDP tabs into Windows OS identity; no change to other sources or manually opened tabs |
| `OZON_OPEN_CARD_SKU` | unset | Opt-in numeric Ozon SKU (requires `OZON_API_MODE=web` and loopback Chrome): restricts `ozon_card` and `ozon_seller` to reading that single already-open product tab and its public About Store tooltip without navigating, clicking, refreshing, or falling back over HTTP; unset to restore normal routing |

Auto-detection covers Chrome, Chromium and Edge in the standard locations for all
three platforms. On Linux it also consults `PATH`.

Timeouts must remain finite and positive after unit conversion; a value too small
to represent as raw-CDP seconds is rejected, not rounded to a disabled timeout.
Set timeout variables in the MCP server's environment and restart the server to
reload AliExpress settings. For example, `ALI_TIMEOUT=90` allows up to 90 seconds
for its search or card landing to navigate; it does not remove any page checks.
Playwright still waits for `DOMContentLoaded`. Raw CDP keeps its existing
load-event/main-document-status behavior; changing the budget does not make a
200 response proof that product data is ready. Other connectors keep the shared
20-second default unless `CHROME_NAV_TIMEOUT_MS` is set.

These are navigation limits, not end-to-end tool limits. CDP attachment, settling,
extraction and teardown have separate bounds. `compare_prices` still applies
`COMPARE_SOURCE_TIMEOUT` (45 seconds by default) to the whole source call, and
AliExpress selfchecks keep their 90-second outer limit. A larger navigation setting
does not override those ceilings. If a normal page needs more time, increase the
appropriate budgets rather than blocking the site's anti-bot resources.

### Optional Ozon compatibility on Linux

In a November 2026 Linux-server check, Ozon returned HTTP 403 with a suggestion to
disable VPN even on a direct Russian residential connection. On the same server
and public IP, a fresh dedicated Chrome profile with Windows OS identity could
read the catalog, search and a current product card. This is an observation from
one environment, not proof that every such 403 is caused by the OS identity.

To try that mode, set this in the **MCP server's** environment and restart its
process. Reconnecting a stdio client is sufficient only if it starts a new server
process; reconnecting to an already running HTTP server does not reload settings:

```bash
export OZON_CHROME_COMPAT=windows
```

Only the Ozon connector's owned CDP tabs opt in, before their first navigation.
The override presents Windows in the user agent, `navigator.platform` and UA client
hints while retaining the actual browser's version and brands and leaving language
unchanged. It applies in both Playwright and raw-CDP fallback. Initial and final
origins must be exactly HTTPS `ozon.ru` or `www.ozon.ru` on the default HTTPS port.
Other sources, existing tabs and manually opened `unblock` pages keep their native
identity. The anonymous HTTP tier is unchanged.

An already rejected scraping profile may still fail. To compare, stop only that
dedicated Chrome and start it with a **new, separate** `CHROME_SCRAPING_PROFILE`;
keep the original profile intact, and use the same new path for the launcher and
MCP process. This is a diagnostic option, not a promise of access. Real 403s,
CAPTCHAs, host-policy checks, pacing and cooldowns still apply; this mode neither
changes your IP nor solves a challenge. Set `OZON_CHROME_COMPAT=native` and restart
the MCP process to restore the default behavior.

## How it behaves at runtime

The connector starts Chrome automatically on first use if the port is not already
listening, so the launcher scripts are optional convenience. It waits up to 12
seconds for the port to bind.

Chrome is **detached, never closed** by the connector — it is your browser. Each
fetch opens a tab, navigates, reads, and closes that tab.

Every operation is individually bounded (tab creation, navigation, teardown), so a
wedged CDP session cannot hang a tool call indefinitely. A block, auth wall or 5xx
main document raises `NavBlocked` rather than handing a login page to a parser as
though it were data — Playwright resolves `goto()` for those statuses, so this check
is what stands between you and silently parsing a captcha page.

## Troubleshooting

**"Chrome/Chromium not found"** — set `CHROME_BINARY` to the full executable path.

**Chrome started but CDP never answered** — the message says what the started Chrome did:
- *"exited with code 0"*: another Chrome already holds the same profile directory without
  remote debugging on the port; the new Chrome handed its start to that one and quit.
  Close it, or use a different `--profile`.
- *"exited with code N"*: Chrome failed to start; the code (in hex for Windows crash codes)
  is what to search for or report.
- *"Chrome is running … did not answer"*: Chrome is up but slow, or another program holds
  the port (see the next entry).

**Port already in use** — when `CHROME_CDP_PORT` is unset (or `auto`) and
`CHROME_CDP_PORT_FALLBACK=1` (default), loopback autostart automatically picks
a free port from `9223..9232` (or an OS ephemeral port) and persists it in
`SCRAPING_PROFILE/.cdp-port.json` without ever attaching to another browser on
`9222`. If you pinned a specific `CHROME_CDP_PORT` or disabled fallback, pick a
free port such as `--port 9333` and set `CHROME_CDP_PORT=9333` to match.
If `/json/version` returns 404 or does not provide a `webSocketDebuggerUrl`,
the listener is not a usable DevTools endpoint (for example your everyday
browser with remote debugging turned on in `chrome://inspect`). Set
`CHROME_CDP_PORT` to a free port such as `9223` for the scraping Chrome, or
stop the other listener.

**Ozon still blocked with CDP running** — confirm you are logged into ozon.ru *in
the scraping profile* (not your main browser), and that the session has not
expired. Open the page manually in that window to check. A generic "disable VPN"
message is not a routing diagnosis: check the actual egress/proxy settings first.
On Linux, see the optional Ozon compatibility mode above.

**Running in a container as root** — Chrome's sandbox refuses to run as root; the
launcher adds `--no-sandbox` automatically when it detects that case.

## Should you use this at all?

Thirty of the 51 stores — including Wildberries (when its API answers), Yandex
Market, Detsky Mir, Regard, CompDay, 28bit, KNS, NIX, M.Video, Eldorado,
Price.ru, Youla, VkusVill, Globus, Magnit, Auchan, Metro, Yandex Lavka, Uteka,
Zdravcity, EApteka, Chitai-Gorod, DOM Лента, Baucenter, Maxidom, and all five
digital stores (Plati, GGSel, WMCentre, FunPay, Playerok) — work over plain
anonymous HTTP with no Chrome at all. `compare_prices` reports unreachable CDP
stores as blocked and still ranks every store it can read.

You need Chrome CDP for the 18 CDP-only stores (DNS, Citilink, OnlineTrade,
AliExpress, Taobao, Megamarket, Avito cards/sellers, Cian, Lenta, Pyaterochka,
Perekrestok, Azbuka Vkusa, Dixy, Apteka.ru, Petrovich, VseInstrumenti, Gold
Apple, Lemana PRO) and as fallback/cards for Ozon, Lamoda, Yandex Eda, and WB
DOM mode. Only Taobao and Megamarket need a shopper login inside that profile.

A residential IP is the alternative for tier-1 HTTP fallback sources — from a
Russian residential address Ozon's and Avito's tier 1 often work without a
browser. Set `OZON_PROXY`/`AVITO_PROXY` or the standard `HTTPS_PROXY` to route
through one.
