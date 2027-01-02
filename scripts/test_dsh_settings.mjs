// START_MODULE_CONTRACT
// PURPOSE: Exercise the packaged host, opt-in registration and real registry projection offline.
// SCOPE: Pure settings, local launcher files and in-memory Cordis ports; never a user profile.
// DEPENDS: Node builtins, M-DSH-SETTINGS; optional --installed-dsh uses public host exports.
// LINKS: R-DSH-SETTINGS.mount; R-DSH-SETTINGS.consent; R-DSH-SETTINGS.diagnostics;
// R-DSH-SETTINGS.compatibility; R-CREDENTIALS; R-OFFLINE.
// END_MODULE_CONTRACT
// START_MODULE_MAP
// host: In-memory service ports; commands and issued writes are observable, no child starts.
// Tests: exercise settings, credentials, activation, user decisions, diagnostics and disposal.
// --installed-dsh: verify compatibility, parse both shipped patches and load real Cordis in memory.
// --packed-root: load only unpacked release code and installed DSH; no repository or profile required.
// END_MODULE_MAP

import assert from 'node:assert/strict'
import { readFileSync, readdirSync, realpathSync } from 'node:fs'
import { createRequire } from 'node:module'
import { basename, dirname, join } from 'node:path'
import { test } from 'node:test'
import { fileURLToPath, pathToFileURL } from 'node:url'

if (process.argv.includes('--packed-root')) {
  assert.ok(process.argv.length === 4 && process.argv[2] === '--packed-root' && process.argv[3], 'Expected --packed-root ROOT')
  assert.ok(process.env.DSH_INSTALL_DIR, 'Set DSH_INSTALL_DIR to the installed DSH package root')
  test('both packed bundles compose, mount and unload under isolated DSH', t => checkPackedRelease(t, process.argv[3]))
} else {
// START_BLOCK_WORKTREE
assert.ok(process.argv.length === 2 || (process.argv.length === 3 && process.argv[2] === '--installed-dsh'),
  'Expected no flags, --installed-dsh, or --packed-root ROOT')
const plugin = await import('../dsh-native/setup/index.js')
const { resolveSettings, serverEntry } = await import('../dsh-native/setup/settings.js')
const { inspectLocal } = await import('../dsh-native/setup/local.js')

const root = fileURLToPath(new URL('../', import.meta.url))
const manifest = JSON.parse(readFileSync(join(root, 'dsh-native', 'package.json'), 'utf8'))
const validate = plugin.Config['~standard'].validate
const checkout = { enabled: true, runner: 'checkout', checkout: root }
const canary = 'DO_NOT_ECHO_THE_TEST_VALUE'
const script = command => basename(command).replace(/\.exe$/, '')

test('no automatic mount; all legacy flag combinations retain the old priority', () => {
  for (const full of ['', '1']) {
    for (const decision of ['', '1']) {
      const env = { RU_MARKETPLACE_MCP_FULL: full, RU_MARKETPLACE_MCP_DECISION: decision }
      const settings = resolveSettings({}, env)
      assert.equal(settings.enabled, false)
      assert.equal(settings.profile, full ? 'full' : decision ? 'decision' : 'compare')
      assert.equal(serverEntry(settings), null)
    }
  }
  for (const [profile, binary] of [['compare', 'compare-mcp'], ['decision', 'decision-mcp'], ['full', 'marketplace-mcp']]) {
    const settings = resolveSettings({ ...checkout, profile }, { RU_MARKETPLACE_MCP_FULL: '1' })
    const entry = serverEntry(settings)
    assert.equal(entry.transport, 'stdio')
    assert.equal(script(entry.command), binary)
    assert.deepEqual(entry.args, [])
    assert.equal(entry.env.MCP_TRANSPORT, 'stdio')
    assert.ok(!('enabled' in entry) && !('serverName' in entry))
  }
})

test('local doctor checks the real synced checkout, not a subprocess or just the directory', () => {
  for (const profile of ['compare', 'decision', 'full']) {
    const settings = resolveSettings({ ...checkout, profile }, {})
    const deps = inspectLocal(settings, { PATH: '' })
    assert.equal(deps.checkout, true)
    assert.equal(deps.python, true)
    assert.equal(deps.launcher, true)
    assert.equal(deps.uv, false) // Already synced: no uv invocation is needed to start.
    assert.ok(!JSON.stringify(deps).includes(root))
  }
  const other = resolveSettings({ ...checkout, checkout: join(root, 'scripts') }, {})
  assert.equal(inspectLocal(other, { PATH: '' }).checkout, false)
})

test('only server-backed knobs reach the child and unset values fall back to its environment', () => {
  const env = Object.freeze({ MARKETPLACE_SOURCES: 'wb,@grocery', MARKETPLACE_GROCERY_TOOLS: '1',
    WB_API_KEY: canary, DSH_TOKEN: canary, MCP_PRICE_HISTORY_DB: canary })
  const inherited = resolveSettings(checkout, env)
  assert.equal(inherited.selected.includes('wildberries'), true)
  assert.equal(inherited.selected.includes('pyaterochka'), true)
  assert.equal(inherited.selected.includes('ozon'), false)
  assert.equal(serverEntry(inherited).env.MARKETPLACE_GROCERY_TOOLS, '1')
  const chosen = resolveSettings({
    ...checkout, sources: ['@grocery'], groceryTools: false, priceHistory: false,
    browserProvider: 'playwright', browserStrategy: 'http_first', region: 'RU-SPE',
    location: { lat: 55.7602, lon: 37.6085 }, sourceTimeoutSeconds: 18,
    toolCallTimeoutMs: 70000, reconnectAttempts: 0,
  }, env)
  const entry = serverEntry(chosen)
  assert.equal(entry.env.MARKETPLACE_SOURCES, '@grocery')
  assert.equal(entry.env.MARKETPLACE_GROCERY_TOOLS, '0')
  assert.equal(entry.env.MARKETPLACE_BROWSER_PROVIDER, 'playwright')
  assert.equal(entry.env.MARKETPLACE_BROWSER_STRATEGY, 'http_first')
  assert.equal(entry.env.DETMIR_REGION, 'RU-SPE')
  assert.equal(entry.env.LAVKA_LAT, '55.7602')
  assert.equal(entry.env.YANDEX_EDA_LON, '37.6085')
  assert.equal(entry.env.COMPARE_SOURCE_TIMEOUT, '18')
  assert.equal(entry.toolCallTimeoutMs, 70000)
  assert.equal(entry.reconnect.enabled, false)
  assert.equal(entry.env.MCP_PRICE_HISTORY, '0')
  assert.equal(entry.env.MCP_PRICE_HISTORY_DB, '')
  assert.equal(entry.env.MARKETPLACE_PRICE_HISTORY_DB, '')
  assert.ok(!JSON.stringify([inherited, chosen, entry]).includes(canary))
  assert.throws(() => resolveSettings({ ...checkout, sources: ['ozon'] }, env))
  const preset = resolveSettings({ ...checkout, shopperProfile: 'grocery' }, {})
  assert.deepEqual(preset.selected, chosen.selected)
})

test('credentials are references for only the enabled providers; Docker never auto-pulls or forwards secrets', () => {
  const options = { ...checkout, officialApis: ['ozon', 'wildberries'], priceHistory: true, historyMaxDays: 30 }
  const entry = serverEntry(resolveSettings(options, { OZON_API_KEY: canary }))
  assert.equal(entry.env.OZON_API_KEY, '${credential:OZON_API_KEY}')
  assert.equal(entry.env.OZON_CLIENT_ID, '${credential:OZON_CLIENT_ID}')
  assert.equal(entry.env.WB_API_KEY, '${credential:WB_API_KEY}')
  assert.equal(entry.env.AVITO_CLIENT_SECRET, undefined)
  assert.equal(entry.env.MCP_PRICE_HISTORY, '1')
  assert.equal(entry.env.MCP_PRICE_HISTORY_MAX_DAYS, '30')
  assert.ok(!JSON.stringify(entry).includes(canary))
  const choice = { enabled: true, runner: 'docker', profile: 'full', sources: ['ozon'] }
  const docker = serverEntry(resolveSettings(choice, { WB_API_KEY: canary }))
  assert.equal(docker.command, 'docker')
  assert.equal(docker.env.MCP_TRANSPORT, 'stdio')
  assert.deepEqual(docker.args.slice(0, 4), ['run', '--rm', '-i', '--pull=never'])
  assert.ok(docker.args.includes('MCP_TRANSPORT') && docker.args.includes('MARKETPLACE_SOURCES'))
  assert.ok(!docker.args.some(arg => arg.includes('=ozon') || arg.startsWith('--mount')))
  assert.deepEqual(docker.args.slice(-2), ['ghcr.io/vladimir-human/ru-marketplace-mcp:' + manifest.version, 'marketplace-mcp'])
  assert.ok(!JSON.stringify(docker).includes(canary))
})

test('malformed values and undeclared or secret-bearing inputs fail without reflecting them', () => {
  assert.equal(plugin.Config['~standard'].version, 1)
  assert.deepEqual(validate({ enabled: false }).value, { enabled: false })
  const bad = [
    null, [], { enabled: 'false' }, { profile: 'bigger' }, { runner: 'shell' }, { checkout: '.' },
    { checkout: '//remote/share' }, { checkout: join(root, '${credential:OTHER}') },
    { sources: [] }, { sources: ['@imaginary'] }, { sources: ['__proto__'] },
    { sources: ['wildberries'], shopperProfile: 'grocery' }, { sources: ['ozon,' + canary] },
    { location: { lat: 100, lon: 30 } }, { location: { lat: 2 } }, { region: canary },
    { reconnectAttempts: -1 }, { toolCallTimeoutMs: NaN }, { sourceTimeoutSeconds: true },
    { historyMaxDays: 0 }, { browserProvider: canary }, { officialApis: [canary] },
    { runner: 'docker', priceHistory: true }, { runner: 'docker', officialApis: ['ozon'] },
    { env: { WB_API_KEY: canary } }, { [canary]: canary }, { credentials: canary },
    JSON.parse('{"__proto__":{"enabled":true}}'), { publicReader: 'yes' },
  ]
  for (const raw of bad) {
    const verdict = validate(raw)
    assert.ok(verdict.issues?.length)
    assert.ok(!JSON.stringify(verdict).includes(canary))
  }
  assert.equal({}.enabled, undefined)
})

// The fake services model only the public Host boundaries. No command here can start a
// process, edit a profile, ask a real person or call a marketplace. The real Config,
// launch plan, filesystem checks, command handlers and diagnostics run unmodified.
async function host(raw = { enabled: false }, options = {}) {
  const registrations = [], writes = [], questions = [], actions = [], cleanup = [], mounted = []
  const entry = { options: { id: 'ru-marketplace-setup' } }
  const agent = {}
  const commands = new Map()
  const state = { view: options.view ?? { state: 'connected', toolCount: 10 } }
  const manager = {
    list() {
      return options.taken || registrations.length
        ? [{ name: 'rumarket', configured: true, status: state.view, authorization: { authorizationUrl: canary } }]
        : []
    },
    register(name, server) {
      assert.equal(name, 'rumarket')
      assert.ok(!options.taken)
      if (options.registrationError) throw Error(canary)
      registrations.push(server)
    },
    async restart(name) { actions.push(['restart', name]) },
    async probe(name, spec) {
      actions.push(['probe', name])
      assert.ok(spec.signal && spec.timeoutMs > 0)
      return options.probe ?? { ok: true, serverInfo: { name: canary, version: '3.2.1' },
        toolNames: [canary], truncated: false, closeConfirmed: true }
    },
  }
  const services = {
    commands: { register(value) { commands.set(value.name, value) } },
    ruMarketplacePublicReader: options.reader,
    configEditor: {
      entries: () => [entry],
      async edit(target, change) {
        assert.equal(target, entry)
        if (options.writeError) throw Error(canary)
        writes.push(change(structuredClone(options.current ?? raw), {}))
      },
    },
    userQuestions: {
      async ask(request) {
        assert.equal(request.agent, agent)
        assert.ok(request.signal)
        assert.equal(request.wait, undefined)
        assert.equal(request.timeoutMs, undefined)
        questions.push(request.questions)
        return { answers: request.questions.map(q => {
          if (q.intent) {
            assert.equal(q.intent.kind, 'approval')
            assert.equal(request.questions.length, 1)
            assert.ok(q.detail)
            return { id: q.id, selected: options.approve ? [q.intent.approve] : [] }
          }
          if (q.id === 'checkout') return { id: q.id, selected: [], custom: root }
          if (options.preferences) {
            const answer = options.preferences[q.id]
            return q.id === 'sources' ? { id: q.id, selected: [], custom: answer }
              : { id: q.id, selected: answer ? [answer] : [] }
          }
          return { id: q.id, selected: [{ profile: 'decision', runner: 'checkout' }[q.id]] }
        }) }
      },
    },
    tools: { getRegistration(name) { return options.visible?.includes(name) ? { name } : undefined } },
    mcpManager: manager,
  }
  if (options.missing) delete services[options.missing]
  const ctx = {
    ...services, fiber: { entry }, get: key => services[key],
    provide(key, value) { services[key] = value },
    inject(keys, callback) {
      if (keys.every(key => services[key])) mounted.push(Promise.resolve(callback(this)))
    },
    effect(mount) { cleanup.push(mount()) },
  }
  const input = validate(raw)
  assert.equal(input.issues, undefined)
  await plugin.apply(ctx, input.value)
  await Promise.all(mounted)
  const command = commands.get('marketplace')
  assert.equal(command.name, 'marketplace')
  assert.equal(command.recordInput, false)
  const run = async (rawInput, signal = new AbortController().signal) => {
    const result = await command.handler({ agent, rawInput, signal })
    assert.ok(!result.text.includes(canary) && !result.text.includes(root) && !result.text.includes(JSON.stringify(root).slice(1, -1)))
    return result
  }
  const json = async input => JSON.parse((await run(' ' + input + ' --json')).text)
  return { run, json, state, registrations, writes, questions, actions, commands,
    dispose: () => { for (const off of cleanup.reverse()) off() } }
}

test('read-only views do not mount, edit, probe or promise an active connection', async () => {
  const h = await host()
  const status = await h.json('status')
  assert.equal(status.state, 'disabled')
  assert.equal(status.activeProfile, null)
  assert.equal(status.version, manifest.version)
  assert.equal(status.serverVersion, null)
  const report = await h.json('doctor compare_prices')
  assert.equal(report.toolReason, 'disabled')
  assert.ok(report.nextSteps.some(step => step.includes('/marketplace setup')))
  assert.ok((await h.json('status')).lastDoctor)
  assert.equal((await h.run('sources')).kind, 'success')
  assert.equal((await h.run('restart')).kind, 'error')
  assert.equal((await h.run('probe')).kind, 'error')
  assert.deepEqual([h.registrations, h.writes, h.questions, h.actions], [[], [], [], []])
})

test('setup gets an explicit human decision; store only the validated plugin row', async () => {
  const denied = await host()
  await denied.run('setup')
  assert.equal(denied.writes.length, 0)
  assert.equal(denied.questions.at(-1)[0].intent.kind, 'approval')
  const h = await host({ enabled: false, groceryTools: true }, { approve: true })
  assert.equal((await h.run('setup')).kind, 'success')
  assert.deepEqual(h.writes, [{ ...checkout, profile: 'decision', groceryTools: true }])
  assert.equal(h.registrations.length, 0) // DSH, not the command, reconciles a save.
  const existing = await host({ ...checkout, priceHistory: false }, { approve: true })
  assert.equal((await existing.run(' profile full')).kind, 'success')
  assert.deepEqual(existing.writes, [{ ...checkout, priceHistory: false, profile: 'full' }])
  const advanced = await host(checkout, { approve: true })
  assert.equal((await advanced.run('setup {"sources":["ozon"],"diagnostics":"detailed"}')).kind, 'success')
  assert.deepEqual(advanced.writes, [{ ...checkout, sources: ['ozon'], diagnostics: 'detailed' }])
  assert.equal((await advanced.run('setup off')).kind, 'success')
  assert.deepEqual(advanced.writes[1], { ...checkout, enabled: false })
})

test('unknown input, skipped or missing approval, stale rows and editor failures cannot save', async () => {
  const h = await host(checkout, { approve: true })
  for (const raw of ['profile '+canary, 'setup {"token":"'+canary+'"}', 'setup '+canary, 'probe now']) {
    assert.equal((await h.run(raw)).kind, 'error')
  }
  assert.equal(h.questions.length, 0)
  assert.equal(h.writes.length, 0)
  for (const options of [{}, { missing: 'userQuestions' }, { missing: 'configEditor', approve: true },
    { current: { ...checkout, profile: 'decision' }, approve: true }, { writeError: true, approve: true }]) {
    const p = await host(checkout, options)
    assert.equal((await p.run('profile full')).kind, 'error')
    assert.deepEqual(p.writes, [])
  }
  assert.equal((await h.run('profile full', AbortSignal.abort())).kind, 'error')
  assert.deepEqual(h.writes, [])
})

test('never control an existing server; registration failure and missing dependencies are explicit', async () => {
  const h = await host(checkout, { taken: true, approve: true })
  assert.equal((await h.json('status')).state, 'conflict')
  for (const op of ['probe', 'restart']) assert.equal((await h.run(op)).kind, 'error')
  assert.deepEqual([h.registrations, h.actions], [[], []])
  const missing = await host(checkout, { missing: 'mcpManager' })
  assert.equal((await missing.json('doctor')).state, 'manager-unavailable')
  const bad = await host({ ...checkout, checkout: join(root, 'scripts') })
  assert.equal((await bad.json('doctor')).state, 'missing-dependencies')
  assert.deepEqual(bad.registrations, [])
})

test('doctor distinguishes requested, deselected, registered, disconnected and unverified sources', async () => {
  const h = await host({ ...checkout, profile: 'full', sources: ['compare', 'wb', 'ozon'] },
    { visible: ['mcp__rumarket__wb_card', 'mcp__rumarket__compare_prices'] })
  assert.equal(h.registrations.length, 1)
  const info = await h.json('sources')
  assert.equal(info.activeProfile, 'full')
  assert.deepEqual(info.sources.registered, ['wildberries'])
  assert.deepEqual(info.sources.unverified, ['ozon'])
  assert.ok(info.sources.deselected.includes('magnit'))
  assert.equal((await h.json('doctor compare_prices')).toolReason, 'registered')
  assert.equal((await h.json('doctor decision_inspect')).toolReason, 'profile-decision')
  assert.equal((await h.json('doctor magnit_card')).toolReason, 'source-disabled')
  assert.equal((await h.json('doctor compare_grocery_deals')).toolReason, 'grocery-opt-in')
  assert.equal((await h.json('doctor')).browser.status, 'unverified')
  h.state.view = { state: 'waiting-credentials', lastError: canary }
  const down = await h.json('doctor compare_prices')
  assert.equal(down.toolReason, 'waiting-credentials')
  assert.equal(down.activeProfile, null)
  assert.deepEqual((await h.json('sources')).sources.registered, [])
  const partial = await host({ ...checkout, profile: 'full', sources: ['@grocery'] })
  assert.equal((await partial.json('doctor compare_prices')).toolReason, 'source-disabled')
  const small = await host({ ...checkout, profile: 'compare', browserProvider: 'dsh' })
  assert.equal((await small.json('doctor ozon_card')).toolReason, 'profile-full')
  assert.equal((await small.json('doctor')).browser.status, 'disabled')
})

test('only approved operations reach the owned manager; no raw status, tool names or versions leak', async () => {
  const blocked = await host(checkout)
  for (const op of ['probe', 'restart']) assert.equal((await blocked.run(op)).kind, 'error')
  assert.deepEqual(blocked.actions, [])
  const h = await host(checkout, { approve: true })
  assert.equal((await h.run('probe')).kind, 'success')
  assert.equal((await h.json('status')).serverVersion, '3.2.1')
  assert.equal((await h.run('restart')).kind, 'success')
  assert.deepEqual(h.actions, [['probe', 'rumarket'], ['restart', 'rumarket']])
  assert.equal((await h.json('status')).serverVersion, null)
  h.dispose()
  assert.equal((await h.run('restart')).kind, 'error')
  assert.equal(h.actions.length, 2)
  const bad = await host(checkout, { approve: true, probe: { ok: true, closeConfirmed: false,
    cleanupError: canary, serverInfo: { name: canary, version: canary }, toolNames: [canary] } })
  assert.equal((await bad.run('probe')).kind, 'error')
  assert.equal((await bad.json('status')).serverVersion, null)
})

test('a missing registry is not proof that a connected server omitted the tool', async () => {
  const h = await host(checkout, { missing: 'tools' })
  assert.equal((await h.json('doctor compare_prices')).toolReason, 'registry-unavailable')
  const broken = await host(checkout, { registrationError: true, approve: true })
  assert.equal((await broken.json('status')).state, 'registration-failed')
  assert.equal((await broken.run('restart')).kind, 'error')
  assert.deepEqual(broken.actions, [])
})

test('the public reader requires deliberate provider and supported-source opt-in', () => {
  for (const raw of [{}, { browserProvider: 'dsh' }, { sources: ['pyaterochka'] },
    { browserProvider: 'dsh', sources: ['ozon'] }]) {
    assert.ok(validate({ ...raw, publicReader: true }).issues?.length)
  }
  const reader = { publicReader: true, browserProvider: 'dsh', sources: ['5ka'] }
  assert.deepEqual(validate(reader).value, reader)
  assert.throws(() => resolveSettings(reader, { MARKETPLACE_SOURCES: 'ozon' }))
})

const dshPair = { publicReader: true, browserProvider: 'dsh', sources: ['pyaterochka', 'perekrestok'] }

function checkReaderNotice(text) {
  assert.match(text, /MCP browser default: dsh.*all selected sources/i)
  assert.match(text, /no reader.*MCP stdio/i)
  assert.match(text, /publicReader: on.*local only/i)
  assert.match(text, /marketplace-card.*one Pyaterochka card.*approval.*separate process/i)
  assert.match(text, /publicReader.*false.*browserProvider/i)
}

test('setup explains the separate card grant and server-wide dsh policy before approval', async () => {
  const h = await host(checkout)
  await h.run('setup ' + JSON.stringify(dshPair))
  checkReaderNotice(h.questions.at(-1)[0].detail)
  assert.deepEqual(h.writes, [])
})

test('a ready local card reader is not an MCP browser binding for either store', async () => {
  const reader = {
    status: () => ({ status: 'ready', capabilities: ['navigate', 'wait_for_dom', 'dom_snapshot', 'isolated_context', 'manual_handoff'] }),
    readPublicPage: () => assert.fail('Local diagnostics must not read a page'),
  }
  const h = await host({ ...checkout, ...dshPair }, { reader })
  assert.ok(h.commands.has('marketplace-card'))
  const [{ env }] = h.registrations
  assert.equal(env.MARKETPLACE_BROWSER_PROVIDER, 'dsh')
  assert.equal(env.MARKETPLACE_SOURCES, 'pyaterochka,perekrestok')
  for (const action of ['status', 'doctor']) {
    const view = await h.json(action)
    assert.deepEqual(view.browser, { provider: 'dsh', status: 'ready' })
    checkReaderNotice(view.nextSteps.join(' '))
    const { text } = await h.run(action)
    assert.match(text, /local reader: dsh \/ ready/i)
    checkReaderNotice(text)
  }
  assert.deepEqual([h.actions, h.questions, h.writes], [[], [], []])
  h.dispose()
})

test('the MCP warning follows the requested dsh policy even without a card grant', async () => {
  for (const provider of ['dsh', 'chrome_cdp']) {
    const h = await host({ ...checkout, browserProvider: provider })
    const { text } = await h.run('status')
    assert.equal(text.includes('no reader to MCP stdio'), provider === 'dsh')
    assert.ok(!text.includes('/marketplace-card'))
    assert.equal(h.registrations[0].env.MARKETPLACE_BROWSER_PROVIDER, provider)
  }
})

test('setup options are editable via native choices, and status does not disclose a location', async () => {
  const h = await host(checkout, { approve: true, preferences: {
    sources: '@grocery,wb', browserProvider: 'playwright', priceHistory: 'Off', groceryTools: 'On',
  } })
  assert.equal((await h.run('setup options')).kind, 'success')
  assert.deepEqual(h.writes, [{
    ...checkout, sources: ['@grocery', 'wb'], browserProvider: 'playwright', priceHistory: false, groceryTools: true,
  }])
  assert.ok(h.questions.at(-1)[0].detail.includes('playwright'))
  const settings = { ...h.writes[0], reconnectAttempts: 0, location: { lat: 55.7602, lon: 37.6085 } }
  const active = await host(settings)
  const info = await active.json('status')
  assert.equal(info.settings.locationConfigured, true)
  assert.equal(info.settings.priceHistory, false)
  assert.equal(info.settings.reconnectAttempts, 0)
  assert.ok(!JSON.stringify(info).includes('55.7602'))
  const skipped = await host(checkout, { approve: true, preferences: {} })
  await skipped.run('setup options')
  assert.deepEqual(skipped.writes, [])
})

test('failure reasons and saved controls are visible without copying manager diagnostics', async () => {
  const h = await host(checkout, { approve: true, view: { state: 'failed', reason: 'cleanup', lastError: canary } })
  assert.equal((await h.json('doctor')).reason, 'cleanup')
  h.state.view = { state: 'failed', reason: canary }
  assert.equal((await h.json('status')).reason, undefined)
  const update = await h.run('setup {"toolCallTimeoutMs":90000,"reconnectAttempts":3}')
  assert.equal(update.kind, 'success')
  const consent = h.questions.at(-1)[0].detail
  assert.match(consent, /90000/)
  assert.match(consent, /3 reconnect/)
})

test('the native checkout shares the Python history default only after explicit approval', async () => {
  const setup = 'setup {"groceryTools":true,"priceHistory":true}'
  const denied = await host(checkout)
  assert.equal((await denied.run(setup)).kind, 'error')
  assert.deepEqual(denied.writes, [])
  const approved = await host(checkout, { approve: true })
  assert.equal((await approved.run(setup)).kind, 'success')
  const consent = approved.questions.at(-1)[0].detail
  assert.match(consent, /watchlist/i)
  assert.match(consent, /MARKETPLACE_GROCERY_TOOLS=1/)
  const restarted = await host(approved.writes[0])
  const child = restarted.registrations[0].env
  assert.equal(child.MARKETPLACE_DSH_WATCHLIST_HISTORY, '1')
  assert.equal(child.MCP_PRICE_HISTORY_DB, undefined)
  assert.equal(child.MARKETPLACE_PRICE_HISTORY_DB, undefined)
  assert.equal((await restarted.json('status')).storage.readiness, 'unverified')
  const ambient = Object.freeze({ MCP_PRICE_HISTORY: '1', MARKETPLACE_DSH_WATCHLIST_HISTORY: '1' })
  for (const options of [{ groceryTools: true }, { priceHistory: true }, { groceryTools: true, priceHistory: false }]) {
    const entry = serverEntry(resolveSettings({ ...checkout, ...options }, ambient))
    assert.equal(entry.env.MARKETPLACE_DSH_WATCHLIST_HISTORY, '0')
  }
  const docker = serverEntry(resolveSettings({ enabled: true, runner: 'docker', groceryTools: true }, ambient))
  assert.equal(docker.env.MARKETPLACE_DSH_WATCHLIST_HISTORY, undefined)
  assert.ok(!docker.args.includes('MARKETPLACE_DSH_WATCHLIST_HISTORY'))
  for (const field of ['db_path', 'priceHistoryDB', 'watchlistPath']) assert.ok(validate({ [field]: canary }).issues)
})

test('status separates local history intent, environment and unknown readiness from skill discovery', async () => {
  const { report, render } = await import('../dsh-native/setup/diagnostics.js')
  function inspectSettings(raw, env = {}) {
    const settings = resolveSettings({ ...checkout, ...raw }, Object.freeze(env))
    const view = report({ settings, state: 'manager-unavailable' }, {}, {}, 'status')
    const text = render(view)
    assert.ok(!JSON.stringify([settings, view, text]).includes(canary))
    assert.match(text, /watchlist/i)
    assert.match(text, /skill.*MARKETPLACE_GROCERY_TOOLS=1/i)
    return view
  }
  const native = inspectSettings({ groceryTools: true, priceHistory: true })
  assert.equal(native.settings.priceHistory, true)
  assert.equal(native.storage.watchlistSource, 'history-default')
  assert.equal(native.storage.readiness, 'unverified')
  assert.equal(native.grocerySkillCatalog.hostOptIn, false)
  const inherited = inspectSettings({}, { MCP_PRICE_HISTORY: '0', MCP_PRICE_HISTORY_DB: canary,
    MARKETPLACE_PRICE_HISTORY_DB: canary, MARKETPLACE_GROCERY_TOOLS: '1' })
  assert.equal(inherited.settings.priceHistory, null)
  assert.deepEqual(inherited.storage.environment, {
    historyFlag: 'off', historyDatabaseSet: true, watchlistDatabaseSet: true,
  })
  assert.equal(inherited.storage.watchlistSource, 'environment')
  assert.equal(inherited.grocerySkillCatalog.hostOptIn, true)
  assert.equal(inherited.grocerySkillCatalog.readiness, 'unverified')
  const off = inspectSettings({ priceHistory: false }, { MCP_PRICE_HISTORY: '1', MCP_PRICE_HISTORY_DB: canary })
  assert.equal(off.storage.environment.historyFlag, 'on')
  assert.equal(off.storage.watchlistSource, 'disabled')
  const malformed = inspectSettings({}, { MCP_PRICE_HISTORY: canary })
  assert.equal(malformed.storage.environment.historyFlag, 'unknown')
  assert.equal(inspectSettings({ runner: 'docker' }).storage.watchlistSource, 'unsupported')
})

test('the host catalog switch is not recorded as user consent for watches or tools', async () => {
  const { report, render } = await import('../dsh-native/setup/diagnostics.js')
  const env = { MARKETPLACE_GROCERY_TOOLS: '1', MCP_PRICE_HISTORY: '1' }
  const settings = resolveSettings(checkout, env)
  const runtime = { state: 'manager-unavailable', config: checkout, settings }
  const view = report(runtime, {}, {}, 'doctor', 'compare_watchlist_scan')
  assert.equal(view.groceryTools, true)
  assert.equal(view.settings.groceryTools, null)
  assert.equal(view.settings.priceHistory, null)
  assert.equal(view.storage.watchlistSource, 'disabled')
  assert.equal(serverEntry(settings).env.MARKETPLACE_DSH_WATCHLIST_HISTORY, '0')
  assert.match(render(view), /MCP grocery tools: inherit/i)
  assert.ok(view.nextSteps.some(step => step.includes('/marketplace setup options')))
})

// Explicit local smoke, not an npm dependency. Only public exports from the known installation;
// no Launcher, profile, credentials provider, real Session or server is created.
if (process.argv.includes('--installed-dsh')) {
  test('installed DSH accepts the patches, version boundary, server schemas and command lifecycle', async () => {
    const req = createRequire(join(process.env.DSH_INSTALL_DIR, 'package.json'))
    const load = name => import(pathToFileURL(req.resolve('@deepseek-ai/' + name)).href)
    const { Context } = await load('cordis')
    const { parseEntryYaml, applyEntryPatches } = await load('cordis-plugin-include')
    const { evaluatePluginCompatibility } = await load('dsh-app-boot')
    const { default: Commands } = await load('dsh-commands')
    const { default: Manager } = await load('dsh-mcp-manager')
    const patch = dir => parseEntryYaml(readFileSync(join(root, dir, 'cordis.patch.yml'), 'utf8'))
    const { data } = applyEntryPatches([], [...patch('dsh'), ...patch('dsh-native')])
    assert.equal(new Set(data.map(row => row.id)).size, data.length)
    const row = data.find(item => item.id === 'ru-marketplace-setup')
    assert.equal(row.name, manifest.name + '/setup')
    assert.equal(evaluatePluginCompatibility(manifest), undefined)
    for (const version of ['0.4.0-rc.2', '0.4.0', '0.4.1']) {
      assert.equal(evaluatePluginCompatibility(manifest, {}, version), undefined)
    }
    for (const version of ['0.1.0-rc.6', '0.4.0-rc.1', '0.5.0']) {
      assert.equal(evaluatePluginCompatibility(manifest, {}, version).requirements['engines.dsh'], manifest.engines.dsh)
    }
    for (const raw of [checkout, { ...checkout, profile: 'decision', officialApis: ['ozon'] },
      { enabled: true, runner: 'docker', profile: 'full' }]) {
      const plan = serverEntry(resolveSettings(raw, {}))
      const config = Manager.Config({ servers: { rumarket: { ...plan, enabled: false } } })
      assert.equal(config.servers.get().rumarket.enabled, false)
    }
    const ctx = new Context()
    try {
      await ctx.plugin(Commands)
      const fiber = await ctx.plugin(plugin, row.config)
      const agent = {} // Scope identity only. Do not dispatch session-writing execute().
      const cmd = ctx.commands.find(agent, 'marketplace')
      assert.equal(cmd.recordInput, false)
      const reply = await cmd.handler({ agent, rawInput: ' status --json', signal: new AbortController().signal })
      assert.equal(JSON.parse(reply.text).state, 'disabled')
      await fiber.dispose()
      assert.equal(ctx.commands.find(agent, 'marketplace'), undefined)
    } finally {
      await ctx.fiber.dispose()
    }
  })
}
// END_BLOCK_WORKTREE
}

// START_BLOCK_PACKED_RELEASE
// Extract each *trusted* npm pack archive, without its package/ prefix, into
// ROOT/node_modules/<package-name>/ and run this file with --packed-root ROOT.
// Resolve both from that anchor only. No workspace dependencies or profile files.
function packedFiles(directory, prefix = '') {
  return readdirSync(directory, { withFileTypes: true }).flatMap(entry => {
    const path = prefix + entry.name
    if (entry.isDirectory()) return packedFiles(join(directory, entry.name), path + '/')
    assert.ok(entry.isFile(), 'Not a regular package file: ' + path)
    return [path]
  }).sort()
}

function checkNativeFiles(pkg, files, resolveExport) {
  const exports = {
    '.': 'shopping/index.js', './client': 'shopping/client.cjs', './icon': 'shopping/icon.svg',
    './setup': 'setup/index.js', './setup/icon': 'shopping/icon.svg', './browser': 'browser/index.js',
    './browser/index.js': 'browser/index.js', './package.json': 'package.json',
  }
  const expected = new Set(['README.md', 'cordis.patch.yml', 'setup/catalog.json', 'setup/commands.js',
    'setup/settings.js', 'setup/local.js', 'setup/diagnostics.js', ...Object.values(exports)])
  for (const [key, file] of Object.entries(exports)) {
    assert.equal(pkg.exports?.[key], './' + file, 'Invalid native export ' + key)
    resolveExport(pkg.name + key.slice(1), file)
  }
  for (const scope of ['', 'setup/']) for (const lang of ['en', 'ru']) {
    const file = scope + 'locale/' + lang + '.json'
    resolveExport(pkg.name + '/' + file, file)
    expected.add(file)
  }
  assert.deepEqual(files, [...expected].sort(), 'Unexpected or missing files in the native archive')
}

async function mountPacked(host, load, rows, count) {
  const { Context } = await host('cordis')
  const ctx = new Context()
  const agent = {} // Only a key for scoped lookup. No command/run or Session events.
  const fibers = []
  try {
    for (const id of ['dsh-session-data-persisted', 'dsh-session-projection', 'dsh-system-prompt',
      'dsh-tools', 'dsh-tool-registry-native', 'dsh-commands', 'dsh-skill', 'dsh-mcp-manager']) {
      const mod = await host(id)
      await ctx.plugin(mod.default ?? mod)
    }
    assert.equal(ctx.get('sessionPersistence'), undefined)
    for (const { name, config } of rows) {
      // Fail before mounting a changed default, spawning a client or scanning other roots.
      if (name === '@deepseek-ai/dsh-skill-filesystem') {
        assert.equal(config.includeDefaultRoots, false)
        assert.equal(config.watch, false)
        fibers.push(await ctx.plugin(await host('dsh-skill-filesystem'), config))
      } else {
        assert.ok(['ru-marketplace-mcp-dsh-native/setup', 'ru-marketplace-mcp-dsh-native'].includes(name))
        if (name.endsWith('/setup')) assert.equal(config.enabled, false)
        fibers.push(await ctx.plugin(await load(name), config))
      }
    }
    const catalog = await ctx.skills.snapshot()
    assert.ok(catalog.complete)
    assert.equal(catalog.skills.length, count)
    for (const skill of catalog.skills) assert.ok((await ctx.skills.get(skill.name)).content.length)
    const commands = ctx.commands.list(agent).map(item => item.name)
    assert.deepEqual(commands, count === 53 ? ['marketplace'] : ['marketplace', 'rumarket-shopping'])
    const cmd = ctx.commands.find(agent, 'marketplace')
    assert.equal(cmd.recordInput, false)
    const result = await cmd.handler({ agent, rawInput: ' status --json', signal: new AbortController().signal })
    assert.equal(JSON.parse(result.text).state, 'disabled')
    assert.deepEqual(ctx.mcpManager.list(), [])
    assert.equal(ctx.tools.getAll().length, 0)
    for (const fiber of fibers.reverse()) await fiber.dispose()
    assert.deepEqual(ctx.commands.list(agent), [])
    assert.equal((await ctx.skills.snapshot()).skills.length, 0)
  } finally {
    await ctx.fiber.dispose()
  }
}

async function checkPackedRelease(t, directory) {
  const install = createRequire(join(process.env.DSH_INSTALL_DIR, 'package.json'))
  const host = id => import(pathToFileURL(install.resolve('@deepseek-ai/' + id)).href)
  const base = realpathSync(directory), modules = join(base, 'node_modules')
  const legacy = 'ru-marketplace-mcp-dsh', native = legacy + '-native'
  // Anchor inside a staged package, not the checkout that happens to contain the fixture.
  // Otherwise Node's package self-reference can silently load the unpackaged native source.
  const baseUrl = pathToFileURL(join(modules, legacy, 'package.json')).href
  const packed = createRequire(baseUrl)
  const load = id => import(pathToFileURL(packed.resolve(id)).href)
  const readManifest = id => {
    const actual = realpathSync(packed.resolve(id + '/package.json'))
    assert.equal(actual, join(modules, id, 'package.json'), 'Must resolve inside the extracted archive')
    const pkg = JSON.parse(readFileSync(actual, 'utf8'))
    assert.equal(pkg.name, id)
    assert.equal(pkg.dsh.bundle.patch, './cordis.patch.yml')
    return pkg
  }
  const original = readManifest(legacy), addon = readManifest(native)
  assert.equal(original.version, addon.version)
  const files = packedFiles(join(modules, legacy))
  const skills = files.filter(path => /^skills\/[a-z0-9-]+\/SKILL\.md$/.test(path))
  assert.equal(skills.length, 53)
  assert.deepEqual(files, [...skills, 'README.md', 'package.json', 'cordis.patch.yml',
    'grocery-skills/grocery-buyer/SKILL.md', 'grocery-skills/product-advisor/SKILL.md'].sort())
  const nativeFiles = packedFiles(join(modules, native))
  const resolveExport = (id, file) => assert.equal(realpathSync(packed.resolve(id)), join(modules, native, file))
  checkNativeFiles(addon, nativeFiles, resolveExport)
  // A present client file alone is insufficient. Pin the release gate against a missing export.
  const broken = structuredClone(addon)
  delete broken.exports['./client']
  assert.throws(() => checkNativeFiles(broken, nativeFiles, resolveExport), /Invalid native export \.\/client/)

  const boot = await host('dsh-app-boot')
  const { parseEntryYaml } = await host('cordis-plugin-include')
  const { interpolate, validateOptions } = await host('cordis-plugin-loader')
  const layers = []
  const append = (pkg, dir) => {
    assert.equal(boot.evaluatePluginCompatibility(pkg), undefined)
    layers.push(boot.bundlePatchPaths(dir, pkg.dsh.bundle).flatMap(file => parseEntryYaml(readFileSync(file, 'utf8'))))
  }
  for (const id of ['@deepseek-ai/dsh-base', '@deepseek-ai/dsh-web-app']) {
    const file = install.resolve(id + '/package.json')
    append(JSON.parse(readFileSync(file, 'utf8')), dirname(file))
  }
  for (const pkg of [original, addon]) append(pkg, join(modules, pkg.name))
  const full = boot.composeEntries(layers, message => assert.fail(message))
  assert.equal(new Set(full.map(row => row.id)).size, full.length)
  const rows = full.filter(row => row.id.startsWith('ru-marketplace-'))
  assert.equal(rows.length, 7)
  for (const row of rows) assert.deepEqual(validateOptions(row, ':', true), [])
  for (const id of [native, native + '/setup']) {
    const meta = boot.readPluginMeta(id, baseUrl)
    assert.ok(meta?.title.en && meta.title.ru && meta.description.en && meta.description.ru && meta.icon && !meta.error)
  }
  assert.equal((await load(native + '/client')).default.id, native)
  assert.equal((await load(native + '/browser')).browserStatus().status, 'disabled')
  const evaluate = env => {
    const scope = { baseUrl, process: { env, getBuiltinModule: process.getBuiltinModule } }
    const active = rows.filter(row => !interpolate(scope, row.disabled)).map(row => ({
      name: row.name, config: interpolate(scope, row.config),
    }))
    const providers = active.filter(row => row.name === '@deepseek-ai/dsh-skill-filesystem')
    const extra = env.MARKETPLACE_GROCERY_TOOLS === '1' ? [join(modules, legacy, 'grocery-skills')] : []
    assert.deepEqual(providers.map(({ config }) => [config.providerName, config.customSkillDirs]), [
      ['ru-marketplace', [join(modules, legacy, 'skills')]], ['ru-marketplace-grocery', extra],
    ])
    assert.equal(active.some(row => row.name === native), env.RU_MARKETPLACE_MCP_SHOPPING_UI === '1',
      'The shopping UI must have its own opt-in')
    return active
  }
  // Both on/off together would also accept a broken patch coupling independent switches.
  evaluate({ MARKETPLACE_GROCERY_TOOLS: '1' })
  evaluate({ RU_MARKETPLACE_MCP_SHOPPING_UI: '1' })
  for (const dir of ['', base]) for (const decision of ['', '1']) for (const all of ['', '1']) {
    const candidates = evaluate({ RU_MARKETPLACE_MCP_DIR: dir, RU_MARKETPLACE_MCP_DECISION: decision, RU_MARKETPLACE_MCP_FULL: all })
    const scripts = candidates.filter(row => row.name === '@deepseek-ai/dsh-mcp-client').map(row => row.config.args.at(-1))
    assert.deepEqual(scripts, dir ? [all ? 'marketplace-mcp' : decision ? 'decision-mcp' : 'compare-mcp'] : [])
  }
  await mountPacked(host, load, evaluate({}), 53)
  await mountPacked(host, load, evaluate({ MARKETPLACE_GROCERY_TOOLS: '1', RU_MARKETPLACE_MCP_SHOPPING_UI: '1' }), 55)
  t.diagnostic(`DSH ${boot.getDshRuntimeVersion()}: ${full.length} composed rows; packed ${files.length}+${nativeFiles.length} files; 53/55 skills`)
}
// END_BLOCK_PACKED_RELEASE
