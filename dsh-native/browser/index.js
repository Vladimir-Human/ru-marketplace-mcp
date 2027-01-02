// START_MODULE_CONTRACT
// PURPOSE: Offer one opt-in public catalog read to trusted host integrations, never an agent tool.
// SCOPE: Source consent, projection validation, cancellation and a gated single-card human command.
// DEPENDS: Public Cordis service effects, commands and userQuestions; Node child pipes; M-DSH-READER.
// LINKS: M-DSH-BROWSER, M-DSH-PROVIDER, R-DSH-BROWSER, R-BROWSER-BRIDGE, R-CREDENTIALS.
// END_MODULE_CONTRACT
// START_MODULE_MAP
// browserStatus: Closed diagnostics only, never browser names, identifiers, paths or exceptions.
// createBrowserBridge: Match the Python public reader protocol using an explicitly supplied owner.
// installBrowser, apply: Bind the project service and revoke reads when its owner unloads.
// installCardCommand: Ask for one specific PLU, recheck the grant and use a fresh isolated worker.
// END_MODULE_MAP

import { spawn } from 'node:child_process'
import { mkdtemp, rm } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'

// DSH 0.4.0-rc.2 dsh-doc references/packages.md describes dsh-browser-use as a
// name registration slot. A provider name (or having a Playwright MCP tool)
// does not grant a context. Both services below are project contracts, not
// assumed built-ins. No reader, no navigation. There is no generic tools/call
// or RPC tunnel back from the stdio server.
const SOURCE = 'pyaterochka'
const READ = ['navigate', 'wait_for_dom', 'dom_snapshot', 'isolated_context', 'manual_handoff']
const FIELDS = ['version', 'source', 'operation', 'value', 'wait_ms', 'timeout_ms', 'max_body_bytes']
const MAX_BYTES = 2 * 1024 * 1024

function granted(config) {
  return config?.enabled === true && Array.isArray(config.sources) && config.sources.includes(SOURCE)
}

function metadata(status, capabilities = [], active_session = null) {
  return { provider: 'dsh', status, capabilities, active_session }
}

function describe(reader) {
  try {
    if (typeof reader?.status !== 'function') return metadata('unavailable')
    const state = reader.status()
    if (state?.status === 'disabled' || state?.status === 'permission_denied') return metadata('disabled')
    if (state?.status === 'unavailable') return metadata('unavailable')
    if (state?.status !== 'ready' && state?.status !== 'incompatible') return metadata('disabled')
    const caps = READ.filter(cap => Array.isArray(state.capabilities) && state.capabilities.includes(cap))
    const ready = state.status === 'ready' && caps.length === READ.length
    return metadata(ready ? 'ready' : 'incompatible', caps,
      typeof state.active_session === 'boolean' ? state.active_session : null)
  } catch {
    return metadata('disabled')
  }
}

export function browserStatus(bridge = null) {
  return bridge ? describe(bridge) : metadata('disabled')
}

function record(value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
}

function exact(object, keys) {
  return record(object) && Object.keys(object).length === keys.length && keys.every(k => Object.hasOwn(object, k))
}

function bound(value, min, max) {
  return Number.isSafeInteger(value) && value >= min && value <= max
}

function publicText(value) {
  return typeof value === 'string' && value.length <= 2000 && value.isWellFormed() &&
    !/[\x00-\x1f\x7f]|(?:password|passwd|session|token|cookie|authorization|api[_-]?key)\s*[:=]|Bearer\s+|:\/\/[^\s/]+:[^\s/]+@/i.test(value)
}

// Only exact canonical public operations can name a destination. The reader
// must refuse every out-of-policy hop before sending it, use an isolated
// anonymous task and return a wall as challenge_required, never clear it.
function authorize(command) {
  if (!exact(command, FIELDS) || command.version !== 1 || command.source !== SOURCE) return null
  const { operation, value, wait_ms, timeout_ms, max_body_bytes } = command
  if (!bound(wait_ms, 0, 60000) || !bound(timeout_ms, 1, 60000) ||
      !bound(max_body_bytes, 1, MAX_BYTES) || !publicText(value)) return null
  let url
  if (operation === 'card' && /^[1-9][0-9]{1,11}$/.test(value)) {
    url = `https://5ka.ru/product/--${value}/`
  } else if (operation === 'search' && value.trim() === value && bound([...value].length, 1, 200)) {
    // Match urllib.parse.quote(..., safe="") in the connector’s URL builder.
    const text = encodeURIComponent(value).replace(/[!'()*]/g, c => '%' + c.charCodeAt(0).toString(16).toUpperCase())
    url = `https://5ka.ru/search/?text=${text}`
  } else {
    return null
  }
  return Object.freeze({ source: SOURCE, url, operation, wait_ms, timeout_ms, max_body_bytes })
}

// START_BLOCK_PUBLIC_PROJECTION
// Reject whole-page dumps, arbitrary metadata and private fields on the host
// side too. Leave price, stock and unit interpretation to the connector.
const REQUIRED = ['plu', 'name', 'uom', 'is_available', 'prices']
const PRODUCT = new Set([...REQUIRED,
  'step', 'property_clarification', 'package_quantity', 'price_unit_label', 'stock_limit', 'promo',
  'cpd_labels', 'labels', 'rating', 'prices_cpd', 'attributes', 'nutrients', 'navigation_section',
])
const CHILD = new Set([
  'regular', 'discount', 'cpd_promo_price', 'cpd_promo_price_from_sum_cart', 'value', 'placement_type',
  'price_signature', 'rebate', 'units_to_activate', 'label', 'rating_average', 'rates_count', 'reviews_count',
  'name', 'text', 'uom',
])

function field(value, depth = 0) {
  if (depth > 4) return false
  if (typeof value === 'string') return publicText(value)
  if (Array.isArray(value)) return value.length <= 100 && value.every(item => field(item, depth + 1))
  if (record(value)) return Object.entries(value).every(([key, item]) => CHILD.has(key) && field(item, depth + 1))
  return value === null || typeof value === 'boolean' || Number.isFinite(value)
}

function product(row, card) {
  return record(row) && REQUIRED.every(key => Object.hasOwn(row, key)) &&
    (typeof row.plu === 'string' || Number.isSafeInteger(row.plu)) &&
    Object.keys(row).every(key => PRODUCT.has(key)) && /^[1-9][0-9]{1,11}$/.test(String(row.plu)) &&
    typeof row.name === 'string' && typeof row.uom === 'string' &&
    (row.is_available === null || typeof row.is_available === 'boolean') &&
    (card ? Array.isArray(row.prices) : record(row.prices)) && Object.values(row).every(item => field(item))
}

function validSnapshot(data, request) {
  if (request.operation === 'card') {
    return exact(data, ['product']) && product(data.product, true) &&
      request.url === `https://5ka.ru/product/--${data.product.plu}/`
  }
  if (!exact(data, ['search_result']) || !exact(data.search_result, ['products'])) return false
  const rows = data.search_result.products
  return Array.isArray(rows) && rows.length <= 100 && rows.every(row => product(row, false))
}

function normalize(reply, request) {
  const failed = { status: 'transport_down' }
  const status = reply?.status
  if (['challenge_required', 'permission_denied', 'timeout', 'cancelled', 'not_found'].includes(status)) {
    return { status }
  }
  if (status === 'rate_limited') {
    const delay = reply.retry_after_s
    return Number.isFinite(delay) && delay > 0 && delay <= 86400 ? { status, retry_after_s: delay } : { status }
  }
  if (status === 'ok' && typeof reply.final_url === 'string' && reply.final_url.length <= 2500 &&
      /^https:\/\/(www\.)?5ka\.ru\//.test(reply.final_url) &&
      /\/xpvnsulc\/|[?&]oirutpsp(?:ca|sc|id)=/i.test(reply.final_url)) {
    return { status: 'challenge_required' }
  }
  if (status !== 'ok' || !exact(reply, ['status', 'final_url', 'snapshot']) || reply.final_url !== request.url ||
      typeof reply.snapshot !== 'string' || Buffer.byteLength(reply.snapshot) > request.max_body_bytes) return failed
  const data = JSON.parse(reply.snapshot)
  if (data?.servicepipe_wall === true) return { status: 'challenge_required' }
  if (!validSnapshot(data, request)) return failed
  const snapshot = JSON.stringify(data)
  if (Buffer.byteLength(snapshot) > request.max_body_bytes) return failed
  return { status, final_url: request.url, snapshot }
}
// END_BLOCK_PUBLIC_PROJECTION

async function readOnce(reader, request, caller, lifetime) {
  const controller = new AbortController()
  let timer
  let stop
  const stopped = new Promise(resolve => {
    stop = status => {
      resolve({ status })
      controller.abort()
    }
  })
  const cancel = () => stop('cancelled')
  try {
    caller?.addEventListener('abort', cancel, { once: true })
    lifetime?.addEventListener('abort', cancel, { once: true })
    timer = setTimeout(() => stop('timeout'), request.timeout_ms)
    const pending = Promise.resolve(reader.readPublicPage(request, { signal: controller.signal }))
      .then(reply => normalize(reply, request))
    return await Promise.race([pending, stopped])
  } finally {
    clearTimeout(timer)
    caller?.removeEventListener('abort', cancel)
    lifetime?.removeEventListener('abort', cancel)
  }
}

export function createBrowserBridge(config = {}, lifetime) {
  const enabled = granted(config)
  const reader = config.reader
  function status() {
    if (!enabled || lifetime?.aborted) return metadata('disabled')
    if (typeof reader?.readPublicPage !== 'function') return metadata('unavailable')
    return describe(reader)
  }
  async function read(command, { signal } = {}) {
    try {
      if (signal?.aborted) return { status: 'cancelled' }
      const request = authorize(command)
      if (!request) return { status: 'permission_denied' }
      const availability = status().status
      if (availability === 'disabled') return { status: 'permission_denied' }
      if (availability !== 'ready') return { status: availability }
      return await readOnce(reader, request, signal, lifetime)
    } catch {
      return { status: 'transport_down' }
    }
  }
  return Object.freeze({ status, read })
}

// START_CONTRACT: installBrowser
// PURPOSE: Publish a project-local port, not an unrestricted tool or a DSH browser provider claim.
// INPUTS: An isolated Cordis context and explicit enabled/sources options only.
// OUTPUTS: Synchronous service with status() and read(command, {signal}); no read during setup.
// SIDE_EFFECTS: Fiber-owned service and optional reader injection, cancelled on unload.
// END_CONTRACT: installBrowser
export function installBrowser(ctx, config = {}, card) {
  const options = { enabled: granted(config), sources: [SOURCE] }
  const empty = createBrowserBridge(options)
  let active = empty
  let ownerSignal = null
  const bridge = Object.freeze({
    status: () => active.status(),
    read: (request, options) => active.read(request, options),
  })
  ctx.provide('ruMarketplaceBrowser', bridge)
  if (options.enabled) {
    ctx.inject(['ruMarketplacePublicReader'], scope => {
      const lifetime = new AbortController()
      const owned = createBrowserBridge({ ...options, reader: scope.ruMarketplacePublicReader }, lifetime.signal)
      active = owned
      ownerSignal = lifetime.signal
      scope.effect(() => () => {
        if (active === owned) { active = empty; ownerSignal = null }
        lifetime.abort()
      })
    })
    if (card) ctx.inject(['commands'], scope => installCardCommand(scope, card, bridge, () => ownerSignal))
  }
  return bridge
}

export function apply(ctx, config) {
  installBrowser(ctx, config)
}

// START_BLOCK_CARD_COMMAND
// This is a one-shot human command, not a reverse channel on the manager’s MCP connection.
// The Host owns the grant and browser. The child sees one limited projection and no profile.
const failure = text => ({ kind: 'error', text })
const stopped = () => failure('cancelled: no public card result.')
const unavailable = () => failure('Public reader unavailable or incompatible. Check /marketplace status.')
const failed = () => failure('transport_down: unable to complete the public card read.')
const fields = ['price_rub', 'old_price_rub', 'card_price_rub']
const terminal = new Set(['cancelled', 'timeout', 'permission_denied', 'not_found', 'parser_drift', 'transport_down',
  'rate_limited', 'challenge_required'])

function cardResult(frame, plu) {
  if (!record(frame) || frame.bookings !== 1) return failed()
  if (frame.status === 'challenge_required') return failure('challenge_required: the owner needs human action. Do not retry automatically.')
  if (frame.status === 'rate_limited') return failure('rate_limited: the reader requested a pause. No fallback attempted.')
  if (terminal.has(frame.status)) return failure(frame.status + ': no public card returned.')
  if (frame.status !== 'ok' || frame.product_id !== plu || !fields.every(k => frame[k] === null ||
      (Number.isFinite(frame[k]) && frame[k] > 0))) return failed()
  // No seller-authored strings, arbitrary URLs, paths or error details go to the command log.
  const price = value => value === null ? 'not quoted' : `${value} RUB`
  const unit = ['шт', '100 г', 'кг', 'л'].includes(frame.unit) ? frame.unit : 'unknown'
  const stock = frame.is_available === false ? 'out of stock' : frame.is_available === true ? 'in stock' : 'stock unknown'
  return { kind: 'success', text: [`Pyaterochka · PLU ${plu} · ${stock} · unit: ${unit}`,
    `Everyday: ${price(frame.price_rub)} · Previous: ${price(frame.old_price_rub)}`,
    `Conditional: ${price(frame.card_price_rub)} (store conditions apply).`].join('\n') }
}

async function approveCard(ctx, agent, signal, plu) {
  const service = ctx.get('userQuestions')
  if (!agent || !service || signal.aborted) return false
  const id = 'marketplace-card', approve = 'Read once', reject = 'Cancel'
  let stop
  const cancelled = new Promise(resolve => { stop = () => resolve(null) })
  signal.addEventListener('abort', stop, { once: true })
  try {
    const answer = service.ask({ agent, signal, questions: [{
      id, question: `Read public Pyaterochka card ${plu} once?`,
      detail: 'Use the configured trusted checkout and the anonymous reader for this PLU. No login or fallback. The command result records the PLU and prices.',
      options: [{ label: reject }, { label: approve }], intent: { kind: 'approval', approve, reject },
    }] })
    const reply = await Promise.race([answer, cancelled])
    const decision = reply?.answers?.[0]
    return !signal.aborted && Array.isArray(reply?.answers) && reply.answers.length === 1 && decision?.id === id
      && !decision.custom && Array.isArray(decision.selected) && decision.selected.length === 1 && decision.selected[0] === approve
  } finally {
    signal.removeEventListener('abort', stop)
  }
}

function workerEnvironment(cwd) {
  // Use a clean cwd as well: some connector settings consult a relative .env.
  const env = {
    TEMP: cwd, TMP: cwd, TMPDIR: cwd, HOME: cwd, USERPROFILE: cwd, APPDATA: cwd, LOCALAPPDATA: cwd,
    CHROME_SCRAPING_PROFILE: join(cwd, 'unused'), CHROME_NAV_TIMEOUT_MS: '20000',
    CHROME_CHALLENGE_HANDOFF_S: '0', MARKETPLACE_SOURCES: SOURCE, MCP_PRICE_HISTORY: '0',
  }
  if (process.env.SystemRoot) env.SystemRoot = process.env.SystemRoot
  return env
}

async function answerCard(frame, operation) {
  const { plu, bridge, signal, deadline, budget, valid } = operation
  const request = authorize(frame)
  if (!request || request.operation !== 'card' || frame.value !== plu || !valid()) throw new Error('Invalid grant')
  const remaining = Math.floor(deadline - performance.now())
  if (remaining <= 0 || signal.aborted) throw new Error('Expired grant')
  // Per-owner counters are anonymous. No agent or command input is retained between calls.
  budget.used++
  budget.next = performance.now() + 3000
  const reply = await bridge.read({ ...frame, timeout_ms: Math.min(frame.timeout_ms, remaining),
    max_body_bytes: Math.min(frame.max_body_bytes, 65536) }, { signal })
  if (reply.status === 'rate_limited') {
    budget.next = performance.now() + Math.max(3, reply.retry_after_s ?? 60) * 1000
  }
  // The service is the bridge created in this module. It already validated and rebuilt the reply.
  const encoded = JSON.stringify(reply)
  if (Buffer.byteLength(encoded) >= 131072) throw new Error('Oversized projection')
  return encoded + '\n'
}

async function exchangeCard(cwd, operation) {
  const { checkout, plu, bridge, signal, valid, deadline } = operation
  if (!valid()) return unavailable()
  const python = join(checkout, '.venv', process.platform === 'win32' ? 'Scripts/python.exe' : 'bin/python')
  const child = spawn(python, ['-I', '-B', '-m', 'marketplace_connector.dsh_reader'], {
    cwd, env: workerEnvironment(cwd), shell: false, windowsHide: true, stdio: ['pipe', 'ignore', 'ignore', 'pipe'],
    timeout: Math.max(1, Math.ceil(deadline - performance.now())) + 9000,
  })
  // The separate, inherited pipe is not stdout, diagnostics, a socket listener, or a reusable transport.
  const channel = child.stdio[3]
  const closed = new Promise(resolve => {
    child.once('error', () => resolve(-1))
    child.once('close', resolve)
  })
  child.stdin.on('error', () => { /* Require clean close and a complete receipt below. */ })
  const stop = () => {
    if (!child.stdin.writableEnded) child.stdin.end()
    channel.destroy()
  }
  signal.addEventListener('abort', stop, { once: true })
  let pending = '', answered = false, receipt
  try {
    child.stdin.write(JSON.stringify({ version: 1, source: SOURCE, plu, reader: bridge.status() }) + '\n')
    for await (const chunk of channel.setEncoding('utf8')) {
      pending += chunk
      if (Buffer.byteLength(pending) > 2048) throw new Error('Oversized worker frame')
      while (pending.includes('\n')) {
        const end = pending.indexOf('\n')
        const frame = JSON.parse(pending.slice(0, end))
        pending = pending.slice(end + 1)
        if (!answered) {
          const reply = await answerCard(frame, operation)
          if (signal.aborted) return stopped()
          child.stdin.end(reply)
          answered = true
        } else {
          if (receipt || !record(frame)) throw new Error('Extra worker frame')
          receipt = frame
        }
      }
    }
    if (pending || !receipt || await closed !== 0 || !valid()) return failed()
    return cardResult(receipt, plu)
  } finally {
    signal.removeEventListener('abort', stop)
    // First close the pipe cooperatively: killing a Windows venv launcher before EOF can
    // leave the interpreter alive. Bound teardown even if the checked-out worker fails.
    stop()
    let guard
    try {
      await Promise.race([closed, new Promise((_, reject) => {
        guard = setTimeout(() => {
          child.kill()
          reject(new Error('Worker teardown deadline'))
        }, 8000)
      })])
    } finally { clearTimeout(guard) }
  }
}

function installCardCommand(ctx, card, bridge, readerLifetime) {
  const lifetime = new AbortController()
  const budget = { next: 0, used: 0 }
  let pending = null
  async function invoke({ rawInput, agent, signal: caller, attachments }) {
    if (typeof rawInput !== 'string' || rawInput.length > 32 || !/^[ \t]*[1-9][0-9]{1,11}$/.test(rawInput)
        || attachments?.length) return failure('Usage: /marketplace-card <numeric Pyaterochka PLU>')
    if (!agent || !caller || caller.aborted || lifetime.signal.aborted) return stopped()
    const plu = rawInput.trimStart(), owner = readerLifetime()
    if (!owner || owner.aborted || !card.current() || bridge.status().status !== 'ready') return unavailable()
    if (budget.used >= 8 || budget.next > performance.now()) return failure('rate_limited: public reader paused.')
    const active = AbortSignal.any([caller, lifetime.signal, owner])
    const approval = AbortSignal.any([active, AbortSignal.timeout(60000)])
    if (!await approveCard(ctx, agent, approval, plu) || approval.aborted) return stopped()
    const deadline = performance.now() + card.timeoutMs
    const signal = AbortSignal.any([active, AbortSignal.timeout(card.timeoutMs)])
    const valid = () => !signal.aborted && owner === readerLifetime() && card.current()
      && bridge.status().status === 'ready'
    if (!valid()) return unavailable()
    const cwd = await mkdtemp(join(tmpdir(), 'marketplace-card-'))
    let outcome
    try {
      outcome = await exchangeCard(cwd, { checkout: card.checkout, plu, bridge, signal, deadline, valid, budget })
    } catch { outcome = failed() }
    finally { await rm(cwd, { recursive: true, force: true }) }
    if (active.aborted) return stopped()
    if (signal.aborted) return failure('timeout: public card read expired.')
    return outcome
  }
  ctx.commands.register({
    name: 'marketplace-card', description: 'Read one public Pyaterochka card after confirmation. No login or fallback.',
    input: { hint: '<numeric PLU>' }, recordInput: false,
    handler(invocation) {
      if (pending) return failure('A public card request is already in progress.')
      pending = invoke(invocation).catch(failed).finally(() => { pending = null })
      return pending
    },
  })
  card.registered(true)
  ctx.effect(() => async () => {
    card.registered(false)
    lifetime.abort()
    await pending
  })
}
// END_BLOCK_CARD_COMMAND
