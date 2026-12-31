// START_MODULE_CONTRACT
// PURPOSE: Exercise the offline SDK reader through installed Cordis, Commands, the companion and Python MCP.
// SCOPE: One disposable headless Chrome, two captured products. No profile, real manager, approval or store.
// DEPENDS: M-DSH-READER-EXAMPLE, M-DSH-BROWSER, M-DSH-READER, installed DSH and external playwright-core.
// LINKS: R-DSH-BROWSER, R-BROWSER-BRIDGE, R-LIVE-BUDGET, R-FIXTURES.
// END_MODULE_CONTRACT
// START_MODULE_MAP
// mounted: Observe actual browser contexts and requests for one isolated reader grant.
// commands: Substitute only manager registration, approval input and the agent, not dispatch or pricing.
// END_MODULE_MAP

import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { isAbsolute, join } from 'node:path'
import test, { after, before } from 'node:test'
import { fileURLToPath, pathToFileURL } from 'node:url'
import * as setup from '../dsh-native/setup/index.js'
import { playwrightReader } from '../examples/dsh-public-reader/playwright-reader.mjs'

function anchor(key) {
  const dir = process.env[key]
  assert.ok(dir && isAbsolute(dir), `Set ${key} to an absolute directory`)
  return createRequire(join(dir, 'package.json'))
}
const dsh = anchor('DSH_INSTALL_DIR')
assert.equal(dsh('./package.json').name, '@deepseek-ai/dsh')
const load = name => import(pathToFileURL(dsh.resolve('@deepseek-ai/' + name)).href)
const { Context } = await load('cordis')
const { default: Commands } = await load('dsh-commands')
const { chromium } = anchor('PLAYWRIGHT_SDK_DIR')('playwright-core')
const checkout = fileURLToPath(new URL('../', import.meta.url))
const config = { enabled: true, runner: 'checkout', checkout, publicReader: true, browserProvider: 'dsh', sources: ['pyaterochka'] }
for (const key of ['MARKETPLACE_SOURCES', 'RU_MARKETPLACE_MCP_DIR', 'RU_MARKETPLACE_MCP_FULL', 'RU_MARKETPLACE_MCP_DECISION']) {
  delete process.env[key]
}

let browser
before(async () => {
  const env = {}
  for (const name of ['SystemRoot', 'TEMP', 'TMP', 'TMPDIR']) {
    if (process.env[name]) env[name] = process.env[name]
  }
  browser = await chromium.launch({ channel: 'chrome', headless: true, env })
})
after(async () => { await browser?.close() })

function capture(key) {
  const fixtures = new URL('../packages/pyaterochka-connector/tests/fixtures/', import.meta.url)
  const body = readFileSync(new URL(`card_${key}.json`, fixtures), 'utf8')
  const { ground_truth } = JSON.parse(readFileSync(new URL(`card_${key}.provenance.json`, fixtures), 'utf8'))
  const plu = ground_truth.product_id
  return { plu, document: { status: 'ok', url: `https://5ka.ru/product/--${plu}/`, body }, expected: ground_truth }
}
const promo = capture('promo_multibuy')
const milk = capture('milk')
const request = { source: 'pyaterochka', operation: 'card', url: promo.document.url,
  wait_ms: 8000, timeout_ms: 20000, max_body_bytes: 65536 }

async function mounted(grant, check) {
  const ctx = new Context()
  const opened = [], requests = [], closed = []
  const observe = context => {
    opened.push(context)
    context.once('close', () => closed.push(context))
    context.on('request', req => requests.push([req.method(), req.url(), req.resourceType(), req.redirectedFrom()]))
  }
  browser.on('context', observe)
  try {
    const owner = await ctx.plugin(playwrightReader({ browser, consent: true, plu: promo.plu, document: promo.document, ...grant }))
    const reader = ctx.get('ruMarketplacePublicReader')
    assert.ok(reader)
    const read = (changes, signal = new AbortController().signal) => reader.readPublicPage({ ...request, ...changes }, { signal })
    await check({ ctx, reader, read, opened, requests, owner })
  } finally {
    await ctx.fiber.dispose()
    browser.off('context', observe)
  }
  assert.equal(browser.isConnected(), true)
  assert.equal(browser.contexts().length, 0)
  assert.deepEqual(closed, opened)
}

async function commands(ctx, plu, approve) {
  let registered = false
  const questions = []
  const agent = { session: { append() {} } }
  await ctx.plugin(Commands)
  await ctx.plugin(scope => {
    scope.provide('mcpManager', {
      register(name) { registered = name === 'rumarket' },
      list: () => registered ? [{ name: 'rumarket', configured: true, status: { state: 'connected' } }] : [],
    })
    scope.provide('userQuestions', {
      async ask({ questions: [q] }) {
        questions.push(q.question)
        return { answers: [{ id: q.id, selected: approve ? [q.intent.approve] : [] }] }
      },
    })
  })
  const ready = Promise.withResolvers()
  ctx.inject(['ruMarketplaceBrowser'], () => { ready.resolve() })
  await ctx.plugin(setup, config)
  const timer = setTimeout(() => ready.reject(new Error('Bridge unavailable; check the synchronized checkout')), 10000)
  try { await ready.promise } finally { clearTimeout(timer) }
  assert.equal(ctx.commands.find(agent, 'marketplace-card').recordInput, false)
  const run = async (signal = new AbortController().signal) =>
    (await ctx.commands.execute(agent, `/marketplace-card ${plu}`, [], signal)).result
  return { run, questions }
}

for (const { plu, document, expected } of [promo, milk]) {
  test(`Chrome → companion → Python pyaterochka_card: all price tiers for ${plu}`, async () => {
    await mounted({ plu, document }, async ({ ctx, reader, read, opened, requests }) => {
      const { run, questions } = await commands(ctx, plu, true)
      const result = await run()
      assert.equal(questions.length, 1)
      assert.ok(questions[0].includes(plu))
      const price = value => value === null ? 'not quoted' : `${value} RUB`
      assert.equal(result.kind, 'success', result.text)
      assert.equal(result.text, [`Pyaterochka · PLU ${plu} · in stock · unit: ${expected.unit}`,
        `Everyday: ${price(expected.price_rub)} · Previous: ${price(expected.old_price_rub)}`,
        `Conditional: ${price(expected.card_price_rub)} (store conditions apply).`].join('\n'))
      assert.deepEqual(await read({ url: document.url }), { status: 'permission_denied' })
      assert.equal(reader.status().active_session, false)
      assert.equal(opened.length, 1)
      assert.deepEqual(requests, [['GET', document.url, 'document', null]])
    })
  })
}

test('neither truthy consent nor skipped confirmation can open a context', async () => {
  for (const consent of [false, 'true']) {
    await mounted({ consent }, async ({ reader, read, opened }) => {
      assert.equal(reader.status().status, 'disabled')
      assert.deepEqual(await read(), { status: 'permission_denied' })
      assert.equal(opened.length, 0)
    })
  }
  await mounted({}, async ({ ctx, opened }) => {
    const { run, questions } = await commands(ctx, promo.plu, false)
    assert.match((await run()).text, /cancelled/)
    assert.equal(questions.length, 1)
    assert.equal(opened.length, 0)
  })
})

test('reject broad commands before admission; concurrent reads cannot reuse the grant', async () => {
  await mounted({}, async ({ read, opened, requests }) => {
    for (const change of [{ url: milk.document.url }, { url: request.url + '?' }, { url: request.url + '#fragment' },
      { url: 'https://outside.invalid/' }, { source: 'other' }, { operation: 'search' }, { cookies: [] },
      { script: 'not allowed' }, { timeout_ms: 0 }, { wait_ms: -1 }, { max_body_bytes: 2097153 }]) {
      assert.deepEqual(await read(change), { status: 'permission_denied' })
    }
    assert.equal(opened.length, 0)
    const first = read()
    assert.deepEqual(await read(), { status: 'permission_denied' })
    const reply = await first
    assert.equal(reply.status, 'ok')
    assert.deepEqual(Object.keys(reply).sort(), ['final_url', 'snapshot', 'status'])
    assert.equal(reply.final_url, request.url)
    assert.doesNotMatch(reply.snapshot, /image_links|price_labels|attributes|https?:|headers|session|cookie/i)
    assert.deepEqual(requests, [['GET', request.url, 'document', null]])
  })
})

test('reject redirects, arbitrary HTML, unbound documents and oversized data without navigation', async () => {
  for (const document of [milk.document, { ...promo.document, status: 302, location: milk.document.url },
    { ...promo.document, headers: {} }, { ...promo.document, body: '<meta http-equiv=refresh content=0>' },
    { ...promo.document, body: 'x'.repeat(65537) }]) {
    await mounted({ document }, async ({ reader, read, opened }) => {
      assert.equal(reader.status().status, 'ready')
      assert.notEqual((await read()).status, 'ok')
      assert.equal(opened.length, 0)
    })
  }
})

test('JSON cannot add DOM resources; reject wrong identity, nested metadata and oversized snapshots', async () => {
  const data = JSON.parse(promo.document.body)
  const markup = '</script><meta http-equiv=refresh content=0><img src="https://outside.invalid/">'
  for (const [change, limit, expected] of [
    [{ ignored: markup }, 65536, 'ok'], [{ plu: milk.plu }, 65536, 'transport_down'],
    [{ prices: [{ value: { private: 1 } }] }, 65536, 'transport_down'], [{}, 1, 'transport_down'],
  ]) {
    const document = { ...promo.document, body: JSON.stringify({ ...data, ...change }) }
    await mounted({ document }, async ({ read, requests }) => {
      const reply = await read({ max_body_bytes: limit })
      assert.equal(reply.status, expected)
      assert.ok(!JSON.stringify(reply).includes('outside.invalid'))
      assert.ok(requests.length <= 1 && requests.every(([, url]) => url === request.url))
    })
  }
})

test('pause and challenge reach the command without navigation or automatic retry', async () => {
  for (const outcome of [{ status: 'rate_limited', retry_after_s: 71 }, { status: 'challenge_required' }]) {
    await mounted({ document: { url: request.url, ...outcome } }, async ({ ctx, opened, read }) => {
      const { run, questions } = await commands(ctx, promo.plu, true)
      assert.ok((await run()).text.includes(outcome.status))
      if (outcome.status === 'rate_limited') assert.match((await run()).text, /rate_limited/)
      assert.equal(questions.length, 1)
      assert.deepEqual(await read(), { status: 'permission_denied' })
      assert.equal(opened.length, 0)
    })
  }
})

test('cancel after the actual Python request opens a page; owner disposal waits for cleanup', async () => {
  await mounted({}, async ({ ctx, reader, owner, opened }) => {
    const { run } = await commands(ctx, promo.plu, true)
    const control = new AbortController()
    browser.once('context', context => context.once('page', () => control.abort()))
    // Installed Commands.execute rejects with the caller's abort reason, unlike a handler-owned stop.
    await assert.rejects(run(control.signal), error => error === control.signal.reason && error.name === 'AbortError')
    assert.equal(control.signal.aborted, true)
    assert.equal(opened.length, 1)
    await owner.dispose()
    assert.equal(reader.status().active_session, false)
    assert.equal(ctx.get('ruMarketplaceBrowser').status().status, 'unavailable')
  })
})

test('withdrawing the owner mid-command cancels the read and revokes the old service', async () => {
  await mounted({}, async ({ ctx, owner, opened, read }) => {
    const { run } = await commands(ctx, promo.plu, true)
    let disposal
    browser.once('context', context => context.once('page', () => { disposal = owner.dispose() }))
    assert.match((await run()).text, /cancelled/)
    assert.equal(opened.length, 1)
    await disposal
    assert.deepEqual(await read(), { status: 'permission_denied' })
  })
})

test('abort before admission and deadline during startup cannot leave a context behind', async () => {
  await mounted({}, async ({ read, opened }) => {
    assert.deepEqual(await read({}, AbortSignal.abort()), { status: 'cancelled' })
    assert.equal(opened.length, 0)
    assert.deepEqual(await read({ timeout_ms: 1 }), { status: 'timeout' })
  })
})
