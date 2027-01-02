# One public card through an isolated DSH reader

The default fixture launcher below uses jsdom. For real headless Chrome with local data only, see [the SDK check](#run-the-sdk-check).

This **offline example** connects both sides of the optional browser adapter. It does not start DSH, install a plugin, open Chrome, use a profile or contact a store. The browser owner is a fixture plugin, not a built-in DSH browser. Its only input is the [captured public product](../../packages/pyaterochka-connector/tests/fixtures/card_promo_multibuy.json) for PLU `3485660` ([capture details and expected prices](../../packages/pyaterochka-connector/tests/fixtures/card_promo_multibuy.provenance.json)).

## Run

Use the repository root, the project’s synchronized `.venv`, its locked Node dependencies (`jsdom`), and a trusted installed DSH CLI with `DSH_INSTALL_DIR` pointing to its package directory. A DSH-launched shell supplies that variable. The example was checked with DSH `0.4.0-rc.2` and its `@deepseek-ai/cordis` `4.3.0`.

```sh
node examples/dsh-public-reader/run.mjs --allow-public-fixture
```

Without the explicit flag the result is `permission_denied`. Without the installation anchor it is `unavailable`; the launcher does not invent a host or fall back to a user browser. A successful run reports the single-unit, previous and conditional prices separately, **not current offers**:

```json
{"status":"ok","tool":"pyaterochka_card","product_id":"3485660","price_rub":94.99,"old_price_rub":119.99,"card_price_rub":76.78,"reads":1,"bookings":1}
```

## What crosses the boundary

1. [The launcher](run.mjs) mounts the [project companion](../../dsh-native/browser/index.js) in a fresh Cordis context. A second plugin supplies `ruMarketplacePublicReader`. Both service names belong to this project. The context is disposed after the run.
2. The launcher starts one fixed [Python worker](connector.py) in a disposable directory, sends the checked `ruMarketplaceBrowser.status()` and accepts one typed card request. The worker binds `DshBrowserProvider` before creating an in-memory FastMCP client for `pyaterochka_card`. It installs the real request ledger with a stricter one-request cap, and rejects unexpected network connections and child processes.
3. The production companion checks the command, supplies an abort signal, and calls [the owner](fixture-reader.mjs). The owner maps the exact canonical card URL to a fixed local capture. It models only the JSON container in a fresh inert jsdom document; it executes no page script. It closes the window on success, failure or abort.
4. The companion and Python adapter validate the public projection independently. The native connector computes the prices. Only a bounded receipt returns to the launcher. The private pipes close after this call. They are not an RPC service, a new MCP transport, or access to any existing DSH session.

## Verification

```sh
node --test --test-concurrency=1 scripts/test_dsh_public_reader.mjs
uv run --frozen pytest -q scripts/test_dsh_public_reader.py
```

The Node tests require the installed Cordis package and include cancellation during the owner’s read, a simulated human-check outcome, and rejection of unexpected fields. The Python suite also exercises a portable cross-process DOM-to-MCP path for CI without DSH; it uses the companion directly and does **not** prove Cordis registration. Neither path proves real website access, login, or availability of any external browser plugin.

## Optional: a host-owned Playwright Browser instead of jsdom

[The separate Cordis plugin](playwright-reader.mjs) demonstrates an **offline** SDK integration, not a browser transport for live stores. The trusted host supplies a disposable anonymous Playwright `Browser`, a Boolean grant for one PLU, and one local product JSON string. The plugin neither launches nor closes the browser, attaches to an existing session, nor accepts browser settings, HTML, script, selectors or headers. Do not pass a personal browser or private data. No profile or plugin installation is needed.

```js
import { playwrightReader } from './playwright-reader.mjs'

// In a trusted host with an isolated Cordis ctx and its own disposable browser:
const owner = await ctx.plugin(playwrightReader({
  browser, consent: approvedForThisPlu === true, plu,
  document: { status: 'ok', url: `https://5ka.ru/product/--${plu}/`, body: capturedProductJson },
}))
// Dispose the owner after the one command, including on error, in the host’s finally block.
await owner.dispose()
```

Only a canonical `pyaterochka` card request for that exact string PLU can consume the grant. The service stays mounted for the companion’s receipt check, but a second or concurrent read is denied. The owner can instead supply `{ url, status: 'challenge_required' }` or `{ url, status: 'rate_limited', retry_after_s: 71 }`. These consume the grant without opening a page. The companion enforces the pause; the host must preserve it across restarts and must not regrant a challenge automatically. There is no retry, login, fallback or challenge handling.

The URL identifies a **locally fulfilled** main document. A fresh context is offline with JavaScript, downloads and service workers disabled. The catch-all route can only abort or fulfill a single exact GET with status 200, restrictive CSP and a fixed, escaped `__NEXT_DATA__` container. No upstream response or redirect is followed. Both input JSON and modeled HTML are capped at 64 KiB. A fixed DOM locator reads only the JSON container; the reader returns selected public fields up to the smaller of 64 KiB and the requested bound. Cancellation or expiry stops the read. Disposing the plugin also waits for any late-created context to close.

### Run the SDK check

From the synchronized checkout, use Node 22, an installed Chrome channel, the DSH installation above and a **separate** trusted npm prefix containing `node_modules/playwright-core` (tested with `1.66.1`). No browser download, project dependency change or DSH profile is part of this test. Example PowerShell command for a per-user npm DSH installation and an SDK already installed under `C:\tools\marketplace-sdk`:

```powershell
$env:DSH_INSTALL_DIR = Join-Path $env:APPDATA 'npm/node_modules/@deepseek-ai/dsh'
$env:PLAYWRIGHT_SDK_DIR = 'C:\tools\marketplace-sdk'
node --test --test-concurrency=1 scripts/test_dsh_playwright_reader.mjs
```

[The test host](../../scripts/test_dsh_playwright_reader.mjs) alone launches and closes a fresh headless Chrome. It uses installed Cordis and Commands, [project setup](../../dsh-native/setup/index.js), the [companion](../../dsh-native/browser/index.js), and the [isolated Python worker](../../packages/marketplace-connector/src/marketplace_connector/dsh_reader.py) with the in-memory `pyaterochka_card` MCP tool. Manager registration, the agent and approval answers are test doubles. No real session, manager connection, human approval or live site is tested.

The `/marketplace-card` receipts are checked against capture provenance: [3485660](../../packages/pyaterochka-connector/tests/fixtures/card_promo_multibuy.provenance.json) gives 94.99 RUB per unit, 119.99 previous and 76.78 conditional; [4333821](../../packages/pyaterochka-connector/tests/fixtures/card_milk.provenance.json) gives 159.99 RUB with neither previous nor conditional price. The latter was captured as public product JSON from an API, not as HTML. Both DOM containers are modeled, and neither price is a current quote.
