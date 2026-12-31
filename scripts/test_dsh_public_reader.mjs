// START_MODULE_CONTRACT
// PURPOSE: Exercise an actual DSH-supplied Cordis container and a connected, isolated Python tool.
// SCOPE: One approved saved card, DOM owned by the fixture plugin, private child pipes only.
// DEPENDS: M-DSH-BROWSER, M-DSH-PROVIDER, M-DSH-READER-EXAMPLE, node:test, installed Cordis.
// LINKS: R-DSH-BROWSER, R-BROWSER-BRIDGE, R-LIVE-BUDGET, R-CREDENTIALS.
// END_MODULE_CONTRACT
// START_MODULE_MAP
// connected: Mount the production companion and inject the example owner in an isolated context.
// portable: Exercise the same private exchange on CI without claiming to have a DSH runtime.
// END_MODULE_MAP

import assert from 'node:assert/strict'
import { createRequire } from 'node:module'
import { join } from 'node:path'
import test from 'node:test'
import { pathToFileURL } from 'node:url'
import * as companion from '../dsh-native/browser/index.js'
import { createFixtureReader } from '../examples/dsh-public-reader/fixture-reader.mjs'
import { readAttachedCard, runFixture } from '../examples/dsh-public-reader/run.mjs'

const sources = ['pyaterochka']
const command = { version: 1, source: 'pyaterochka', operation: 'card', value: '3485660',
  wait_ms: 8000, timeout_ms: 20000, max_body_bytes: 2097152 }
const expected = {
  status: 'ok', tool: 'pyaterochka_card', product_id: '3485660',
  price_rub: 94.99, old_price_rub: 119.99, card_price_rub: 76.78, reads: 1, bookings: 1,
}

async function connected(reader, check) {
  const anchor = createRequire(join(process.env.DSH_INSTALL_DIR, 'package.json'))
  const { Context } = await import(pathToFileURL(anchor.resolve('@deepseek-ai/cordis')).href)
  const root = new Context()
  try {
    await root.plugin(companion, { enabled: true, sources })
    const bridge = root.get('ruMarketplaceBrowser')
    assert.equal(bridge.status().status, 'unavailable')
    const owner = await root.plugin(ctx => { ctx.provide('ruMarketplacePublicReader', reader) })
    await check(bridge)
    await owner.dispose()
    assert.equal(bridge.status().status, 'unavailable')
  } finally {
    await root.fiber.dispose()
  }
}

async function portable() {
  const reader = createFixtureReader({ consent: true })
  const bridge = companion.createBrowserBridge({ enabled: true, sources, reader })
  const result = await readAttachedCard(bridge, { consent: true })
  assert.deepEqual(result, expected)
  process.stdout.write(JSON.stringify({ host: 'direct-dom', result }) + '\n')
}

if (process.argv[2] === '--portable-dom') {
  await portable()
} else {
  test('the actual example mounts Cordis and reads the observed card through Python', async () => {
    assert.deepEqual(await runFixture(), { status: 'permission_denied' })
    assert.deepEqual(await runFixture({ consent: 'true' }), { status: 'permission_denied' })
    assert.deepEqual(await runFixture({ consent: true }), expected)
  })

  test('the reader admits one canonical fixture, not arbitrary browser inputs or extra fields', async () => {
    const denied = createFixtureReader()
    assert.equal(denied.status().status, 'disabled')
    const reader = createFixtureReader({ consent: true })
    await connected(reader, async bridge => {
      for (const override of [{ source: 'other' }, { operation: 'search' }, { value: '4333821' },
                              { url: 'https://outside.invalid/' }, { script: 'not-an-operation' }, { cookies: [] }]) {
        assert.deepEqual(await bridge.read({ ...command, ...override }), { status: 'permission_denied' })
      }
      assert.deepEqual(await bridge.read({ ...command, max_body_bytes: 1 }), { status: 'transport_down' })
      const reply = await bridge.read(command)
      assert.deepEqual(Object.keys(reply).sort(), ['final_url', 'snapshot', 'status'])
      assert.equal(reply.final_url, 'https://5ka.ru/product/--3485660/')
      const { product } = JSON.parse(reply.snapshot)
      assert.deepEqual(product.prices.map(row => row.value), ["76.78", "119.99", "94.99"])
      assert.ok(!/image_links|price_labels|attributes|https?:|headers|session|cookie/i.test(reply.snapshot))
      assert.equal(reader.status().active_session, false)
    })
  })

  test('abort after the Python request reaches its owner closes the actual disposable DOM', async () => {
    const control = new AbortController()
    const real = createFixtureReader({ consent: true })
    let observed, finished
    const reader = {
      status: real.status,
      readPublicPage(request, options) {
        observed = options.signal
        finished = real.readPublicPage(request, options)
        assert.equal(real.status().active_session, true)
        control.abort('must not cross the pipe')
        return finished
      },
    }
    await connected(reader, async bridge => {
      const result = await readAttachedCard(bridge, { consent: true, signal: control.signal })
      assert.deepEqual(result, { status: 'cancelled', reads: 1, bookings: 1 })
      assert.equal(observed.aborted, true)
      assert.equal((await finished).status, 'cancelled')
      assert.equal(real.status().active_session, false)
    })
  })

 test('a refusal returns only the human-action outcome, without automatic retry', async () => {
    const reader = createFixtureReader({ consent: true })
    let calls = 0
    await connected({
      status: reader.status,
      async readPublicPage() { calls++; return { status: 'challenge_required' } },
    }, async bridge => {
      assert.deepEqual(await readAttachedCard(bridge, { consent: true }), { status: 'challenge_required', reads: 1, bookings: 1 })
      assert.equal(calls, 1)
    })
  })

  test('an overbroad host reply stops before it can cross the private pipe', async () => {
    await connected(createFixtureReader({ consent: true }), async bridge => {
      const overbroad = {
        status: () => bridge.status(),
        read: async request => ({ ...await bridge.read(request), private: 'must-not-be-forwarded' }),
      }
      await assert.rejects(readAttachedCard(overbroad, { consent: true }), /Invalid public reply/)
    })
  })
}
