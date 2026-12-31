// START_MODULE_CONTRACT
// PURPOSE: Verify the optional human command without a live profile, website or installed MCP server.
// SCOPE: A fake manager and deliberate test answers. --installed-dsh uses real Cordis and Commands.
// DEPENDS: M-DSH-SETTINGS; M-DSH-BROWSER; M-DSH-READER; offline DOM owner; node:test.
// LINKS: R-DSH-BROWSER; R-BROWSER-BRIDGE; R-LIVE-BUDGET; R-CREDENTIALS.
// END_MODULE_CONTRACT
// START_MODULE_MAP
// ports: Isolated manager registration and approval fixtures; no real Session or user answers.
// host: Portable service container for CI; tests below also exercise installed command dispatch.
// END_MODULE_MAP

import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { join } from 'node:path'
import test from 'node:test'
import { fileURLToPath, pathToFileURL } from 'node:url'
import * as setup from '../dsh-native/setup/index.js'
import { createFixtureReader, PLU } from '../examples/dsh-public-reader/fixture-reader.mjs'

const checkout = fileURLToPath(new URL('../', import.meta.url))
const config = { enabled: true, runner: 'checkout', checkout, publicReader: true, browserProvider: 'dsh', sources: ['pyaterochka'] }
const command = 'marketplace-card'
const secret = 'private-command-marker'
for (const key of ['MARKETPLACE_SOURCES', 'RU_MARKETPLACE_MCP_DIR', 'RU_MARKETPLACE_MCP_FULL', 'RU_MARKETPLACE_MCP_DECISION']) {
  delete process.env[key]
}

function ports(options = {}) {
  const registry = [], questions = [], reads = [], audit = []
  const agent = { session: { append(type, data) { audit.push({ type, data }) } } }
  const owner = createFixtureReader({ consent: true })
  const state = { registered: true }
  const services = {
    mcpManager: {
      list: () => state.registered && registry.length ? [{ name: 'rumarket', configured: true, status: { state: 'connected' } }] : [],
      register(name, entry) { registry.push({ name, entry }) },
    },
    userQuestions: {
      async ask(request) {
        assert.equal(request.agent, agent)
        assert.ok(!request.signal.aborted && !request.wait)
        assert.equal(request.questions.length, 1)
        const [question] = request.questions
        assert.equal(question.intent.kind, 'approval')
        questions.push(question)
        const choice = await options.approve?.(request, state)
        return { answers: [{ id: question.id, selected: choice === 'yes' ? [question.intent.approve] : [],
          ...(choice === 'custom' ? { custom: question.intent.approve } : {}) }] }
      },
    },
    ruMarketplacePublicReader: {
      status: options.status ?? owner.status,
      async readPublicPage(request, context) {
        reads.push(request)
        return await (options.read ?? owner.readPublicPage)(request, context)
      },
    },
  }
  if (options.absent) delete services[options.absent]
  return { services, agent, questions, reads, registry, audit, state }
}

async function host(overrides = {}, options = {}) {
  const h = ports(options)
  const commands = new Map(), mounts = [], effects = []
  const ctx = {
    ...h.services, fiber: {},
    commands: { register(entry) { commands.set(entry.name, entry) } },
    get: name => ctx[name],
    provide: (name, service) => { ctx[name] = service },
    effect(mount) { effects.push(mount()) },
    inject(keys, apply) { if (keys.every(k => ctx[k])) mounts.push(Promise.resolve(apply(ctx))) },
  }
  setup.apply(ctx, { ...config, ...overrides })
  for (const mount of mounts) await mount
  const definition = commands.get(command)
  const run = async (rawInput, signal = new AbortController().signal) => {
    assert.ok(definition, 'explicit reader configuration must register the human command')
    const result = await definition.handler({ agent: h.agent, rawInput, signal, attachments: [] })
    assert.ok(!result.text.includes(checkout) && !result.text.includes(secret))
    return result
  }
  return { ...h, run, definition, commands, async dispose() { for (const off of effects.reverse()) await off() } }
}

test('the only new command requires an explicitly enabled trusted checkout; manager stdio stays ordinary', async () => {
  const h = await host()
  assert.deepEqual([...h.commands.keys()].sort(), ['marketplace', command])
  assert.equal(h.definition.recordInput, false)
  assert.equal(h.registry.length, 1)
  assert.equal(h.registry[0].entry.transport, 'stdio')
  assert.deepEqual(h.registry[0].entry.args, [])
  assert.doesNotMatch(JSON.stringify(h.registry), /marketplace_connector.dsh_reader/)
  assert.equal(h.questions.length + h.reads.length, 0)
  await h.dispose()
  for (const option of [{ enabled: false }, { publicReader: false }, { runner: "docker" },
                        { checkout: join(checkout, 'scripts') }, { publicReader: false, sources: ['dns'] }]) {
    const other = await host(option)
    assert.equal(other.definition, undefined)
    await other.dispose()
  }
})

test('reject malformed or broad inputs, an absent/incompatible reader and missing consent without a read', async () => {
  const h = await host({}, { approve: () => 'yes' })
  for (const raw of ['', '0', '9', '0001234', '١٢٣', '1234567890123', '12.4', '123 --json', '1/2',
                     'https://5ka.ru/product/--3485660/', '3485660\n', '{"plu":"3485660"}', secret]) {
    assert.equal((await h.run(' ' + raw)).kind, 'error')
  }
  assert.equal(h.questions.length, 0)
  assert.equal(h.reads.length, 0)
  await h.dispose()
  for (const options of [{ absent: 'ruMarketplacePublicReader' }, { absent: 'userQuestions' },
    { status: () => ({ status: 'ready', capabilities: ['navigate'] }) }, { status: () => { throw new Error(secret) } }]) {
    const missing = await host({}, { ...options, approve: () => 'yes' })
    assert.equal((await missing.run(' ' + PLU)).kind, 'error')
    assert.equal(missing.questions.length + missing.reads.length, 0)
    await missing.dispose()
  }
})

test('skips, free text, stale ownership and an aborted approval are not consent', async () => {
  const cancel = new AbortController()
  for (const approve of [() => undefined, () => 'custom', (_, state) => { state.registered = false; return 'yes' },
                         () => { cancel.abort(secret); return 'yes' }]) {
    const h = await host({}, { approve })
    assert.equal((await h.run(' ' + PLU, cancel.signal)).kind, 'error')
    assert.equal(h.questions.length, 1)
    assert.equal(h.reads.length, 0)
    await h.dispose()
  }
})

test('the connected command uses the approved PLU and exposes price tiers but no owner metadata', async () => {
  const h = await host({}, { approve: () => 'yes' })
  const result = await h.run(' ' + PLU)
  assert.equal(result.kind, 'success', result.text)
  assert.ok(h.questions[0].question.includes(PLU))
  for (const expected of [PLU, '94.99', '119.99', '76.78']) assert.ok(result.text.includes(expected))
  assert.match(result.text, /conditional/i)
  assert.doesNotMatch(result.text, /https?:|cookie|token|profile|Молоко/i)
  assert.equal(h.reads.length, 1)
  assert.deepEqual(Object.keys(h.reads[0]).sort(), ["max_body_bytes", "operation", "source", "timeout_ms", "url", "wait_ms"])
  assert.equal(h.reads[0].url, 'https://5ka.ru/product/--3485660/')
  await h.dispose()
})

test('another captured PLU is priced by the real connector, not a fixed example', async () => {
  const file = new URL('../packages/pyaterochka-connector/tests/fixtures/card_milk.json', import.meta.url)
  const { plu, name, uom, is_available, prices } = JSON.parse(readFileSync(file, 'utf8'))
  const h = await host({}, { approve: () => 'yes', read: request => ({status:'ok', final_url: request.url,
    snapshot: JSON.stringify({ product: { plu, name, uom, is_available, prices } }) }) })
  const result = await h.run(' ' + plu)
  assert.equal(result.kind, 'success', result.text)
  assert.match(result.text, /159.99/)
  assert.equal(h.reads.length, 1)
  assert.equal(h.reads[0].url, `https://5ka.ru/product/--${plu}/`)
  await h.dispose()
})

test('a rate limit blocks another command before consent and a human check never triggers fallback', async () => {
  for (const status of ['rate_limited', 'challenge_required', 'permission_denied']) {
    const h = await host({}, { approve: () => 'yes', read: () => ({ status, retry_after_s: 71, private: secret }) })
    const result = await h.run(' ' + PLU)
    assert.equal(result.kind, 'error')
    assert.ok(result.text.includes(status), result.text)
    if (status === 'rate_limited') {
      assert.equal((await h.run(' ' + PLU)).kind, 'error')
      assert.equal(h.questions.length, 1)
    }
    assert.equal(h.reads.length, 1)
    await h.dispose()
  }
})

test('the caller and plugin shutdown can both cancel an admitted read without granting another call', async () => {
  for (const unload of [false, true]) {
    const started = Promise.withResolvers(), control = new AbortController()
    const h = await host({}, { approve: () => 'yes', read: (_, { signal }) => {
      started.resolve(signal)
      return new Promise(resolve => signal.addEventListener('abort', () => resolve({ status: 'cancelled' }), { once: true }))
    } })
    const pending = h.run(' ' + PLU, control.signal)
    const signal = await Promise.race([started.promise, pending.then(() => { throw new Error('no reader admission') })])
    assert.equal((await h.run(' ' + PLU)).kind, 'error')
    if (unload) await h.dispose()
    else control.abort(secret)
    assert.equal((await pending).kind, 'error')
    assert.equal(signal.aborted, true)
    assert.equal(h.reads.length, 1)
    assert.equal(h.questions.length, 1)
    if (!unload) await h.dispose()
  }
})

if (process.argv.includes('--installed-dsh')) {
  test('installed Cordis and DSH Commands execute locally with an isolated synthetic agent', async () => {
    const anchor = createRequire(join(process.env.DSH_INSTALL_DIR, 'package.json'))
    const load = name => import(pathToFileURL(anchor.resolve('@deepseek-ai/' + name)).href)
    const { Context } = await load('cordis')
    const { default: Commands } = await load('dsh-commands')
    const root = new Context()
    const h = ports({ approve: () => 'yes' })
    try {
      await root.plugin(Commands)
      await root.plugin(ctx => { for (const [name, service] of Object.entries(h.services)) ctx.provide(name, service) })
      const ready = Promise.withResolvers()
      root.inject(['ruMarketplaceBrowser'], () => { ready.resolve() })
      const fiber = await root.plugin(setup, config)
      await ready.promise
      const action = root.commands.find(h.agent, command)
      assert.ok(action, 'command not available in installed DSH')
      assert.equal(action.recordInput, false)
      const settled = await root.commands.execute(h.agent, `/${command} ${PLU}`, [], new AbortController().signal)
      assert.equal(settled.result.kind, 'success', settled.result.text)
      assert.match(settled.result.text, /94.99/)
      assert.equal(h.reads.length, 1)
      assert.deepEqual(h.audit.map(row => row.type), ['command/run', 'command/done'])
      assert.equal(h.audit[0].data.args, undefined)
      await fiber.dispose()
      assert.equal(root.commands.find(h.agent, command), undefined)
    } finally {
      await root.fiber.dispose()
    }
  })
}
