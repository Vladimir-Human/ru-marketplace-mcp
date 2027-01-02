// START_MODULE_CONTRACT
// PURPOSE: Boot and unload only the companion in an isolated, installed Cordis context.
// SCOPE: Real Cordis, an in-process public reader fixture, no DSH profile, registry, sockets or user tabs.
// DEPENDS: @deepseek-ai/cordis resolved from the installed CLI only by this optional test.
// LINKS: M-DSH-BROWSER, R-DSH-BROWSER.
// END_MODULE_CONTRACT
// START_MODULE_MAP
// test: Exercise injection, real effect teardown, owner cancellation and absence.
// END_MODULE_MAP

import assert from 'node:assert/strict'
import { createRequire } from 'node:module'
import { join } from 'node:path'
import test from 'node:test'
import { pathToFileURL } from 'node:url'
import * as plugin from './index.js'

const anchor = createRequire(join(process.env.DSH_INSTALL_DIR, 'package.json'))
const { Context } = await import(pathToFileURL(anchor.resolve('@deepseek-ai/cordis')).href)

test('Cordis activates with no provider, and removing an injected reader cancels its read', async () => {
  const root = new Context()
  const started = Promise.withResolvers()
  const reader = {
    status: () => ({ status: 'ready', active_session: true,
      capabilities: ['navigate', 'wait_for_dom', 'dom_snapshot', 'isolated_context', 'manual_handoff'] }),
    readPublicPage(_, { signal }) {
      started.resolve(signal)
      return new Promise(() => {})
    },
  }
  try {
    const fiber = await root.plugin(plugin, { enabled: true, sources: ['pyaterochka'] })
    const bridge = root.get('ruMarketplaceBrowser')
    assert.equal(bridge.status().status, 'unavailable')
    const owner = await root.plugin(ctx => { ctx.provide('ruMarketplacePublicReader', reader) })
    assert.equal(bridge.status().status, 'ready')
    const pending = bridge.read({ version: 1, source: 'pyaterochka', operation: 'card', value: '4333821',
                                  wait_ms: 0, timeout_ms: 3000, max_body_bytes: 8192 })
    const signal = await started.promise
    await owner.dispose()
    assert.deepEqual(await pending, { status: 'cancelled' })
    assert.equal(signal.aborted, true)
    assert.equal(bridge.status().status, 'unavailable')
    await fiber.dispose()
    assert.equal(root.get('ruMarketplaceBrowser'), undefined)
  } finally {
    await root.fiber.dispose()
  }
})
