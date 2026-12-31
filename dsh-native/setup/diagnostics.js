// START_MODULE_CONTRACT
// PURPOSE: Explain the selected profile, source filters and missing tools without connecting to a store.
// SCOPE: Project only known enums, counts and package metadata. No upstream text, paths or credentials.
// DEPENDS: M-DSH-SETTINGS, public MCP manager status and scoped tool-registration views.
// LINKS: R-DSH-SETTINGS.diagnostics; R-CREDENTIALS; R-SOURCE-REGISTRY; R-READ-ONLY.
// END_MODULE_CONTRACT
// START_MODULE_MAP
// connection: Separate ownership and live connection state from a configured profile.
// dshReaderNotice: Explain the local reader grant separately from the MCP browser policy.
// inventory/toolReason: Report observable registration, not marketplace availability.
// report/render: One sanitized view shared by JSON, text and last-doctor summaries.
// END_MODULE_MAP

import { image, marketplaces, version } from './settings.js'
import { inspectLocal } from './local.js'

export const serverName = 'rumarket'
const prefix = 'mcp__' + serverName + '__'
const states = new Set(['connected', 'connecting', 'reconnecting', 'disabled', 'closed',
  'failed', 'waiting-credentials', 'waiting-authorization'])
const failureReasons = new Set(['load', 'cleanup', 'gave-up', 'reconnect-disabled', 'unclosed-generation'])
const grocery = new Set(['compare_grocery_advisor', 'compare_grocery_deals', 'compare_watchlist_scan', 'compare_feedback'])

export function connection(runtime) {
  if (!runtime.owner) return { state: runtime.state }
  try {
    const row = runtime.owner.list().find(item => item.name === serverName)
    if (!row?.configured) return { state: 'not-registered' }
    const { state, toolCount, reason } = row.status
    if (state === 'failed' && failureReasons.has(reason)) return { state, reason }
    if (state === 'connected' && Number.isSafeInteger(toolCount) && toolCount >= 0) return { state, toolCount }
    if (states.has(state)) return { state }
  } catch {
    // The manager owns the diagnostic; it can contain server stderr or a private location.
  }
  return { state: 'unknown' }
}

function browserStatus(settings, runtime) {
  const provider = settings.browserProvider
  if (provider !== 'dsh') return { provider, status: 'unverified' }
  if (!settings.enabled || !settings.publicReader) return { provider, status: 'disabled' }
  try {
    const status = runtime.bridge?.status().status
    if (['ready', 'disabled', 'incompatible'].includes(status)) return { provider, status }
  } catch { /* A missing or failing bridge is not evidence of a working browser. */ }
  return { provider, status: 'unavailable' }
}

export function dshReaderNotice(settings) {
  const policy = 'MCP browser default: dsh for all selected sources. This setup connects no reader to MCP stdio, ' +
    'so browser calls relying on dsh are unavailable.'
  if (!settings.publicReader) return policy + ' For MCP browser access, explicitly choose a supported browserProvider.'
  return policy + ' publicReader: on (local only). With an explicitly saved checkout, /marketplace-card reads ' +
    'one Pyaterochka card per approval in a separate process. For MCP browser access, set publicReader to false ' +
    'and explicitly choose a supported browserProvider.'
}

function inventory(settings, published) {
  const selected = [], deselected = [], registered = [], unverified = [], unsupported = []
  for (const [source, row] of Object.entries(marketplaces)) {
    if (!settings.selected.includes(source)) {
      deselected.push(source)
      continue
    }
    if (settings.profile !== 'full' && source === 'cian') {
      unsupported.push(source)
      continue
    }
    selected.push(source)
    if (settings.profile === 'full' && published(row.marker)) registered.push(source)
    else unverified.push(source)
  }
  return { selected, deselected, registered, unverified, unsupported }
}

function toolReason(tool, state, settings, published) {
  if (state !== 'connected') return state
  const found = published(tool)
  if (found) return 'registered'
  if (tool.endsWith('_selfcheck')) return 'cli-only'
  if (tool === 'decision_inspect' && settings.profile !== 'decision') return 'profile-decision'
  const source = Object.keys(marketplaces).find(key => tool.startsWith(marketplaces[key].prefix))
  if (settings.profile !== 'full' && (source || tool.startsWith('marketplace_'))) return 'profile-full'
  const compare = settings.profile === 'full' && tool.startsWith('compare_')
  if ((source && !settings.selected.includes(source)) || (compare && !settings.selected.includes('compare'))) {
    return 'source-disabled'
  }
  if (grocery.has(tool) && !settings.groceryTools) return 'grocery-opt-in'
  return found === null ? 'registry-unavailable' : 'not-registered'
}

const advice = {
  disabled: 'Run /marketplace setup to select a trusted checkout or a cached Docker image.',
  'invalid-settings': 'Check the checkout path, source allowlist and browser settings. Use /marketplace setup to configure.',
  'manager-unavailable': 'Use a supported DSH profile with the MCP manager, such as web.',
  conflict: 'rumarket is already reserved. Check the legacy mount and MCP settings; no other entry was changed.',
  'registration-failed': 'Check the MCP manager, credential provider and rumarket namespace in DSH.',
  'registry-unavailable': 'No scoped tool inventory. Check the DSH profile or use /marketplace probe for server discovery.',
  'waiting-credentials': 'Supply the selected partner references in the DSH credentials provider or remove the opt-in. Do not paste values here.',
  'waiting-authorization': 'Check authorization in the DSH MCP manager.',
  'profile-decision': 'Use /marketplace profile decision for the shortlist inspector.',
  'profile-full': 'Use /marketplace profile full for per-store tools and marketplace_sources.',
  'source-disabled': 'Check sources and MARKETPLACE_SOURCES. A restricted full mount also needs compare for comparison tools.',
  'grocery-opt-in': 'Use a compatible server and enable groceryTools in /marketplace setup.',
  'cli-only': 'Per-store selfchecks are operator-only, not MCP tools.',
  'not-registered': 'Check the server release and DSH tool restrictions. Use /marketplace probe to check discovery.',
  connecting: 'The MCP manager is starting the server. Check /marketplace status again after startup.',
  reconnecting: 'The MCP manager is retrying. Check the local runner before requesting a restart.',
  failed: 'Check the local runner and DSH MCP manager before /marketplace restart. Unconfirmed cleanup may require a host restart.',
  closed: 'Use /marketplace restart to request a new connection.',
  unknown: 'Connection state is unavailable. Check the DSH MCP manager.',
}

export function prerequisiteHint(settings) {
  return settings.runner === 'docker'
    ? 'Install Docker, start the local engine and cache the image yourself: docker pull ' + image
    : 'Use Python 3.12+ and uv. In the trusted repository root run uv sync --frozen --all-packages, then /marketplace setup.'
}

export function report(runtime, ctx, agent, action, tool) {
  const { settings } = runtime
  const live = connection(runtime)
  const activeProfile = live.state === 'connected' ? settings.profile : null
  const published = name => {
    if (!activeProfile) return false
    try {
      const tools = ctx.get('tools')
      return tools ? Boolean(tools.getRegistration(prefix + name, agent)) : null
    } catch { return null }
  }
  const result = {
    ...live, version, serverVersion: runtime.lastProbe?.serverVersion ?? null,
    profile: settings.profile, activeProfile, runner: settings.runner, transport: 'stdio',
    groceryTools: settings.groceryTools, browser: browserStatus(settings, runtime),
    storage: settings.storage, grocerySkillCatalog: settings.grocerySkillCatalog,
    settings: {
      shopperProfile: settings.shopperProfile ?? null, diagnostics: settings.diagnostics ?? 'brief',
      browserStrategy: settings.browserStrategy, publicReader: settings.publicReader === true,
      locationConfigured: Boolean(settings.location), regionConfigured: Boolean(settings.region),
      groceryTools: runtime.config?.groceryTools ?? null,
      priceHistory: settings.priceHistory ?? null, historyMaxDays: settings.historyMaxDays ?? null,
      toolCallTimeoutMs: settings.toolCallTimeoutMs ?? null, reconnectAttempts: settings.reconnectAttempts ?? null,
      sourceTimeoutSeconds: settings.sourceTimeoutSeconds ?? null,
    },
    lastProbe: runtime.lastProbe, lastDoctor: runtime.lastDoctor,
  }
  const steps = new Set()
  if (advice[live.state]) steps.add(advice[live.state])
  if (live.state === 'missing-dependencies') steps.add(prerequisiteHint(settings))
  if (settings.browserProvider === 'dsh') steps.add(dshReaderNotice(settings))
  if (action === 'doctor' || action === 'sources' || settings.diagnostics === 'detailed') {
    result.sources = live.state === 'invalid-settings' ? null : inventory(settings, published)
  }
  if (action === 'doctor') {
    result.dependencies = inspectLocal(settings, process.env)
    if (!result.dependencies.ready || (settings.runner === 'docker' && !activeProfile)) steps.add(prerequisiteHint(settings))
    if (tool) {
      result.toolReason = toolReason(tool, live.state, settings, published)
      if (advice[result.toolReason]) steps.add(advice[result.toolReason])
      if (tool === 'compare_watchlist_scan' && ['disabled', 'unsupported'].includes(result.storage.watchlistSource)) {
        steps.add('Scan registration does not enable storage. Use /marketplace setup options in a trusted checkout to approve local history and grocery tools.')
      }
    }
    if (result.browser.provider === 'dsh' && result.browser.status !== 'ready') {
      steps.add('The local card command needs an explicitly enabled, compatible public reader. No browser was launched.')
    }
    result.lastDoctor = runtime.lastDoctor = { at: new Date().toISOString(), state: live.state }
  }
  if (activeProfile && result.sources) {
    const inventoryTool = activeProfile === 'full' ? 'marketplace_sources' : 'compare_sources'
    steps.add('For server-reported inventory use ' + prefix + inventoryTool + '. No store was probed.')
  }
  result.nextSteps = [...steps]
  return result
}

export function render(view) {
  const browserLabel = view.browser.provider === 'dsh' ? 'local reader' : 'browser'
  const lines = ['rumarket · ' + view.state + ' · ' + view.runner + ' / stdio · requested: ' + view.profile +
    ' · active: ' + (view.activeProfile ?? 'not confirmed'),
    'Bundle ' + view.version + ' · MCP (last probe): ' + (view.serverVersion ?? 'unknown') +
    ' · ' + browserLabel + ': ' + view.browser.provider + ' / ' + view.browser.status]
  const { environment, watchlistSource, readiness } = view.storage
  const intent = value => value === null ? 'inherit' : value ? 'on' : 'off'
  lines.push('History request: ' + intent(view.settings.priceHistory) + ' · host flag: ' + environment.historyFlag +
    ' · host history DB: ' + (environment.historyDatabaseSet ? 'set' : 'unset') +
    ' · host watchlist DB: ' + (environment.watchlistDatabaseSet ? 'set' : 'unset') +
    ' · watchlist: ' + watchlistSource + ' · storage readiness: ' + readiness)
  lines.push('MCP grocery tools: ' + intent(view.settings.groceryTools) + ' · child setting: ' + intent(view.groceryTools))
  lines.push('Grocery skills: separate declarative bundle and DSH host MARKETPLACE_GROCERY_TOOLS=1 (' +
    (view.grocerySkillCatalog.hostOptIn ? 'set' : 'not set') + '; catalog unverified).')
  if (view.reason) lines.push('Manager: ' + view.reason)
  if (view.toolReason) lines.push('Tool: ' + view.toolReason)
  if (view.dependencies) lines.push('Local checks: ' + JSON.stringify(view.dependencies))
  if (view.sources) {
    for (const key of ['registered', 'unverified', 'deselected', 'unsupported']) {
      if (view.sources[key].length) lines.push(key + ': ' + view.sources[key].join(', '))
    }
  }
  if (view.lastDoctor) lines.push('Last doctor: ' + view.lastDoctor.at + ' · ' + view.lastDoctor.state)
  return [...lines, ...view.nextSteps].join('\n')
}
