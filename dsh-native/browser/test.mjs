// START_MODULE_CONTRACT
// PURPOSE: Check the optional host boundary without any installed profile, tool or browser.
// SCOPE: A recording isolated reader supplies only a captured public product projection.
// DEPENDS: node:test, node:assert, node:fs, M-DSH-BROWSER.
// LINKS: R-DSH-BROWSER, R-BROWSER-BRIDGE, R-READ-ONLY.
// END_MODULE_CONTRACT
// START_MODULE_MAP
// owner: Fixed public reader fixture, not a DSH browser implementation.
// END_MODULE_MAP

import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import { browserStatus, createBrowserBridge } from './index.js'

const source = 'pyaterochka'
const sources = [source]
const capabilities = ['navigate', 'wait_for_dom', 'dom_snapshot', 'isolated_context', 'manual_handoff']
const root = new URL('../../packages/pyaterochka-connector/tests/fixtures/', import.meta.url)
const { plu, name, prices, is_available, uom } = JSON.parse(readFileSync(new URL('card_milk.json', root), 'utf8'))
const snapshot = JSON.stringify({ product: { plu, name, prices, is_available, uom } })
const card = { version: 1, source, operation: 'card', value: '4333821', wait_ms: 500, timeout_ms: 8000, max_body_bytes: 8192 }
const success = { status: 'ok', final_url: 'https://5ka.ru/product/--4333821/', snapshot }

function owner(run = () => success) {
  const calls = []
  const reader = {
    status: () => ({ status: 'ready', active_session: true, capabilities: [...capabilities, 'javascript'], private: 'fixture' }),
    async readPublicPage(request, { signal }) {
      calls.push(request)
      return run(request, signal)
    },
  }
  return { reader, calls, bridge: createBrowserBridge({ enabled: true, sources, reader }) }
}

test('default, a missing reader, a name and an incomplete reader do not grant access', async () => {
  assert.deepEqual(browserStatus(), { provider: 'dsh', status: 'disabled', capabilities: [], active_session: null })
  const { reader, calls } = owner()
  for (const config of [{ reader, sources }, { enabled: true, reader }, { enabled: true, sources: [], reader },
                         { enabled: '1', sources, reader }]) {
    const bridge = createBrowserBridge(config)
    assert.equal(bridge.status().status, 'disabled')
    assert.deepEqual(await bridge.read(card), { status: 'permission_denied' })
  }
  for (const missing of [null, { providerName: "playwright" }]) {
    const bridge = createBrowserBridge({ enabled: true, sources, reader: missing })
    assert.equal(bridge.status().status, 'unavailable')
  }
  reader.status = () => ({ status: 'ready', capabilities: ['navigate'] })
  const bridge = createBrowserBridge({ enabled: true, sources, reader })
  assert.equal(bridge.status().status, 'incompatible')
  assert.deepEqual(await bridge.read(card), { status: 'incompatible' })
  assert.equal(calls.length, 0)
})

test('host controls the browser; only one fixed public URL and the budgets reach the reader', async () => {
  const { bridge, calls } = owner()
  const info = browserStatus(bridge)
  assert.equal(info.provider, 'dsh')
  assert.equal(info.status, 'ready')
  assert.equal(info.active_session, true)
  assert.deepEqual([...info.capabilities].sort(), [...capabilities].sort())
  assert.ok(!JSON.stringify(info).includes('fixture'))
  assert.equal(calls.length, 0)
  assert.deepEqual(await bridge.read(card), success)
  assert.equal(JSON.parse(snapshot).product.prices[0].value, '159.99')
  assert.deepEqual(calls, [{ source, url: success.final_url, operation: "card", wait_ms: 500, timeout_ms: 8000, max_body_bytes: 8192 }])
  assert.deepEqual(Object.keys(bridge).sort(), ['read', 'status'])
})

test('quoted search input stays one public query component', async () => {
  const { products } = JSON.parse(readFileSync(new URL('search_milk.json', root), 'utf8'))
  const { plu, name, prices, uom, is_available } = products[0]
  const search = JSON.stringify({ search_result: { products: [{ plu, name, prices, uom, is_available }] } })
  const { bridge, calls } = owner(({ url }) => ({ status: 'ok', final_url: url, snapshot: search }))
  const value = 'молоко 3.2% & #/!'
  assert.equal((await bridge.read({ ...card, operation: 'search', value })).snapshot, search)
  assert.equal(calls[0].url, 'https://5ka.ru/search/?text=%D0%BC%D0%BE%D0%BB%D0%BE%D0%BA%D0%BE%203.2%25%20%26%20%23%2F%21')
})

test('invalid, overbroad or private requests fail before the reader', async () => {
  const { bridge, calls } = owner()
  for (const override of [{ version: 2 }, { source: 'other' }, { operation: 'evaluate' }, { script: 'ignored' },
                          { value: '12/../profile' }, { value: '00' }, { url: 'https://outside.invalid/' },
                          { headers: {} }, { timeout_ms: 0 }, { timeout_ms: Infinity }, { max_body_bytes: 0 },
                          { operation: 'search', value: 'Cookie: sample' }, { wait_ms: -1 }]) {
    assert.deepEqual(await bridge.read({ ...card, ...override }), { status: 'permission_denied' })
  }
  assert.equal(calls.length, 0)
})

test('never pass private metadata, foreign pages, oversized results or underlying errors', async () => {
  for (const result of [{ ...success, headers: {} }, { ...success, final_url: 'https://outside.invalid/' },
                        { ...success, snapshot: 'x'.repeat(8193) }, { ...success, snapshot: 'not json' },
                        { ...success, snapshot: JSON.stringify({ product: { plu, name, prices, is_available, uom, token: 'x' } }) },
                        { ...success, snapshot: snapshot.replace(name, 'Cookie: private_fixture') }, null]) {
    const { bridge, calls } = owner(() => result)
    assert.deepEqual(await bridge.read(card), { status: 'transport_down' })
    assert.equal(calls.length, 1)
  }
  const { bridge } = owner(() => { throw new Error('private_fixture') })
  assert.deepEqual(await bridge.read(card), { status: 'transport_down' })
})

test('manual handoff and refusal are terminal, bounded and not retried', async () => {
  for (const result of [{ status: 'challenge_required' }, { status: 'rate_limited', retry_after_s: 117 },
                        { status: 'permission_denied' }]) {
    const { bridge, calls } = owner(() => result)
    assert.deepEqual(await bridge.read(card), result)
    assert.equal(calls.length, 1)
  }
})

test('abort and deadline cancel only the admitted operation and never trigger a second call', async () => {
  for (const cancel of [true, false]) {
    const stop = new AbortController()
    const started = Promise.withResolvers()
    const { bridge, calls } = owner((_, signal) => {
      started.resolve(signal)
      return new Promise(() => {})
    })
    const pending = bridge.read({ ...card, wait_ms: 0, timeout_ms: cancel ? 8000 : 20 }, { signal: stop.signal })
    const signal = await started.promise
    if (cancel) stop.abort('private reason')
    assert.deepEqual(await pending, { status: cancel ? 'cancelled' : 'timeout' })
    assert.equal(signal.aborted, true)
    stop.abort()
    assert.deepEqual(await bridge.read(card, { signal: stop.signal }), { status: 'cancelled' })
    assert.equal(calls.length, 1)
  }
})

test('a challenge URL or explicit wall flag cannot be normalized as successful catalog data', async () => {
  for (const result of [{ ...success, final_url: 'https://5ka.ru/xpvnsulc/' },
                        { ...success, snapshot: JSON.stringify({ servicepipe_wall: true }) }]) {
    const { bridge, calls } = owner(() => result)
    assert.deepEqual(await bridge.read(card), { status: 'challenge_required' })
    assert.equal(calls.length, 1)
  }
})
