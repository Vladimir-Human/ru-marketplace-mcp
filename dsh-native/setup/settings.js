// START_MODULE_CONTRACT
// PURPOSE: Validate a native Cordis row and turn it into one fixed, read-only stdio launch.
// SCOPE: No profile, credentials, .env, browser or process I/O. Only read packaged metadata.
// DEPENDS: Node builtins; public Standard Schema v1; M-SOURCES via the parity-tested catalog.
// LINKS: M-DSH-SETTINGS; R-DSH-SETTINGS.mount; R-CREDENTIALS; R-COMPARE-SOURCE-SELECTION.
// END_MODULE_CONTRACT
// START_MODULE_MAP
// Config: Strict value allowlist shared by Loader and human configuration commands.
// storagePlan: Separate declared consent from inherited hints without retaining any path.
// resolveSettings: Explicit row over non-secret environment over server defaults.
// serverEntry: Project settings once into a public mcpManager.register entry, not a client.
// END_MODULE_MAP

import { readFileSync } from 'node:fs'
import { isAbsolute, join } from 'node:path'

const readJSON = file => JSON.parse(readFileSync(new URL(file, import.meta.url), 'utf8'))
export const { version } = readJSON('../package.json')
export const { marketplaces, aliases } = readJSON('./catalog.json')
export const image = 'ghcr.io/vladimir-human/ru-marketplace-mcp:' + version
export const scripts = { compare: 'compare-mcp', decision: 'decision-mcp', full: 'marketplace-mcp' }
const categories = new Map()
for (const [source, row] of Object.entries(marketplaces)) {
  for (const category of row.categories) {
    if (!categories.has(category)) categories.set(category, [])
    categories.get(category).push(source)
  }
}

// The row selects providers, never arbitrary credential keys, environment names or values.
const official = {
  wildberries: ['WB_API_KEY'], ozon: ['OZON_CLIENT_ID', 'OZON_API_KEY'],
  yandex_market: ['YANDEX_MARKET_API_KEY'], avito: ['AVITO_CLIENT_ID', 'AVITO_CLIENT_SECRET'],
}

function canonical(value) {
  if (typeof value !== 'string' || value.length > 64) return null
  const name = value.trim().toLowerCase().replaceAll('-', '_')
  if (name.startsWith('@')) return categories.has(name.slice(1)) ? name : null
  if (name === 'compare' || Object.hasOwn(marketplaces, name)) return name
  return Object.hasOwn(aliases, name) ? aliases[name] : null
}

function expand(tokens) {
  if (!tokens) return [...Object.keys(marketplaces), 'compare']
  return [...new Set(tokens.flatMap(token => token.startsWith('@') ? categories.get(token.slice(1)) : token))]
}

// Reject network paths, Loader/credential interpolation and control characters before stat or use.
export function localPath(path) {
  return typeof path === 'string' && path.trim() === path && path.length <= 2048 && isAbsolute(path)
    && !/^[\\/]{2}|[\x00-\x1f\x7f`$<>|?*"]/.test(path) && !path.split(/[\\/]/).includes('..')
    && (process.platform !== 'win32' || /^[A-Za-z]:[\\/]/.test(path))
}

const record = value => value !== null && typeof value === 'object' && !Array.isArray(value)
  && [Object.prototype, null].includes(Object.getPrototypeOf(value))
const bool = value => typeof value === 'boolean'
const number = (low, high) => value => Number.isFinite(value) && value >= low && value <= high
const integer = (low, high) => value => Number.isInteger(value) && number(low, high)(value)
const oneOf = (...options) => value => options.includes(value)
const fields = {
  enabled: bool,
  runner: oneOf('checkout', 'docker'),
  checkout: localPath,
  profile: oneOf(...Object.keys(scripts)),
  sources: value => Array.isArray(value) && value.length > 0 && value.length <= 128
    && Array.from(value).every(item => canonical(item) !== null),
  shopperProfile: value => categories.has(value),
  region: value => typeof value === 'string' && /^RU-[A-Z0-9]{2,4}$/.test(value),
  location: value => record(value) && Object.keys(value).length === 2
    && number(-90, 90)(value.lat) && number(-180, 180)(value.lon),
  browserProvider: oneOf('chrome_cdp', 'playwright', 'dsh', 'agent'),
  browserStrategy: oneOf('http_first', 'browser_first', 'browser_only', 'auto'),
  publicReader: bool,
  groceryTools: bool,
  priceHistory: bool,
  historyMaxDays: integer(1, 3650),
  sourceTimeoutSeconds: integer(1, 600),
  toolCallTimeoutMs: integer(1000, 600000),
  reconnectAttempts: integer(0, 10),
  diagnostics: oneOf('brief', 'detailed'),
  officialApis: value => Array.isArray(value) && value.length <= 4
    && Array.from(value).every(key => typeof key === 'string' && Object.hasOwn(official, key)),
}

function validate(raw = {}) {
  // Neither unrecognized names nor invalid values belong in Loader or command diagnostics.
  const invalid = message => ({ issues: [{ message }] })
  if (!record(raw)) return invalid('Expected a marketplace settings object.')
  for (const [key, value] of Object.entries(raw)) {
    if (!Object.hasOwn(fields, key)) return invalid('Unknown marketplace setting. Never supply secrets or custom commands.')
    if (!fields[key](value)) return invalid('Invalid marketplace setting: ' + key + '.')
  }
  if (raw.sources && raw.shopperProfile) return invalid('Use sources or a shopperProfile category, not both.')
  if (raw.publicReader && (raw.browserProvider !== 'dsh' || !raw.sources?.some(s => canonical(s) === 'pyaterochka'))) {
    return invalid('The public reader requires the dsh provider and an explicit pyaterochka source.')
  }
  if (raw.runner === 'docker' && (raw.priceHistory || raw.officialApis?.length)) {
    return invalid('Use a trusted checkout for local history or partner credentials; Docker is disposable and keyless.')
  }
  return { value: structuredClone(raw) }
}

export const Config = { '~standard': { version: 1, vendor: 'ru-marketplace-mcp-dsh-native', validate } }

function storagePlan(runner, priceHistory, shareHistory, env) {
  const flag = (env.MCP_PRICE_HISTORY ?? '').trim().toLowerCase()
  const environment = {
    historyFlag: !flag ? 'unset' : ['1', 'yes', 'on', 'true'].includes(flag) ? 'on'
      : ['0', 'no', 'off', 'false'].includes(flag) ? 'off' : 'unknown',
    historyDatabaseSet: Boolean(env.MCP_PRICE_HISTORY_DB?.trim()),
    watchlistDatabaseSet: Boolean(env.MARKETPLACE_PRICE_HISTORY_DB?.trim()),
  }
  let watchlistSource = 'disabled'
  if (runner === 'docker') watchlistSource = 'unsupported'
  else if (priceHistory !== false) {
    if (environment.watchlistDatabaseSet || environment.historyDatabaseSet) watchlistSource = 'environment'
    else if (shareHistory) watchlistSource = 'history-default'
  }
  return { environment, watchlistSource, readiness: 'unverified' }
}

export function resolveSettings(raw, env) {
  const parsed = validate(raw)
  if (parsed.issues) throw new TypeError(parsed.issues[0].message)
  const config = parsed.value
  const profile = config.profile ?? (env.RU_MARKETPLACE_MCP_FULL ? 'full' : env.RU_MARKETPLACE_MCP_DECISION ? 'decision' : 'compare')
  const runner = config.runner ?? 'checkout'
  const checkout = runner === 'checkout' ? config.checkout ?? (env.RU_MARKETPLACE_MCP_DIR || undefined) : undefined
  if (checkout !== undefined && !localPath(checkout)) throw new TypeError('Select an absolute local checkout.')
  // MARKETPLACE_SOURCES is authorization, not a display preference. Never widen it.
  const ambient = (env.MARKETPLACE_SOURCES ?? '').split(',').map(s => s.trim()).filter(Boolean)
  if (ambient.length && !fields.sources(ambient)) throw new TypeError('Check MARKETPLACE_SOURCES names and categories.')
  const chosen = config.sources ?? (config.shopperProfile ? ['@' + config.shopperProfile] : ambient)
  const tokens = chosen.length ? [...new Set(chosen.map(canonical))] : null
  const selected = expand(tokens)
  if (ambient.length) {
    const allowed = new Set(expand(ambient.map(canonical)))
    if (selected.some(s => !allowed.has(s))) throw new TypeError('Selection is outside MARKETPLACE_SOURCES.')
  }
  const browserProvider = config.browserProvider ?? (env.MARKETPLACE_BROWSER_PROVIDER || 'chrome_cdp')
  const browserStrategy = config.browserStrategy ?? (env.MARKETPLACE_BROWSER_STRATEGY || 'http_first')
  if (!fields.browserProvider(browserProvider) || !fields.browserStrategy(browserStrategy)) {
    throw new TypeError('Check browser provider and strategy.')
  }
  const hostOptIn = env.MARKETPLACE_GROCERY_TOOLS === '1'
  const groceryTools = config.groceryTools ?? hostOptIn
  const shareHistory = runner === 'checkout' && config.priceHistory === true && groceryTools
  return {
    ...config, profile, runner, checkout, tokens, selected, browserProvider, browserStrategy,
    enabled: config.enabled === true,
    groceryTools, shareHistory,
    storage: storagePlan(runner, config.priceHistory, shareHistory, env),
    grocerySkillCatalog: { hostOptIn, readiness: 'unverified' },
  }
}

export function serverEntry(settings) {
  if (!settings.enabled) return null
  const env = { MCP_TRANSPORT: 'stdio', MARKETPLACE_GROCERY_TOOLS: settings.groceryTools ? '1' : '0',
    MARKETPLACE_BROWSER_PROVIDER: settings.browserProvider, MARKETPLACE_BROWSER_STRATEGY: settings.browserStrategy }
  if (settings.tokens) env.MARKETPLACE_SOURCES = settings.tokens.join(',')
  if (settings.region) env.DETMIR_REGION = settings.region
  if (settings.location) {
    env.LAVKA_LAT = env.YANDEX_EDA_LAT = String(settings.location.lat)
    env.LAVKA_LON = env.YANDEX_EDA_LON = String(settings.location.lon)
  }
  if (settings.sourceTimeoutSeconds) env.COMPARE_SOURCE_TIMEOUT = String(settings.sourceTimeoutSeconds)
  if (settings.historyMaxDays) env.MCP_PRICE_HISTORY_MAX_DAYS = String(settings.historyMaxDays)
  if (settings.priceHistory !== undefined) env.MCP_PRICE_HISTORY = settings.priceHistory ? '1' : '0'
  // The watchlist also accepts either DB alias independently of the history switch.
  if (settings.priceHistory === false) env.MCP_PRICE_HISTORY_DB = env.MARKETPLACE_PRICE_HISTORY_DB = ''
  for (const provider of settings.officialApis ?? []) {
    for (const key of official[provider]) env[key] = '${credential:' + key + '}'
  }
  const entry = { transport: 'stdio', env }
  if (settings.toolCallTimeoutMs) entry.toolCallTimeoutMs = settings.toolCallTimeoutMs
  if (settings.reconnectAttempts !== undefined) {
    entry.reconnect = settings.reconnectAttempts ? { maxAttempts: settings.reconnectAttempts } : { enabled: false }
  }
  const script = scripts[settings.profile]
  if (settings.runner === 'docker') {
    // The image defaults to HTTP. Pass names (not values) and explicitly select stdio.
    const args = ['run', '--rm', '-i', '--pull=never', ...Object.keys(env).flatMap(key => ['--env', key]), image, script]
    return { ...entry, command: 'docker', args }
  }
  if (!settings.checkout) throw new TypeError('Select a trusted checkout first.')
  // Only this child gets the permission. Mask any inherited marker when consent is absent.
  // Python owns platform defaults and existing DB aliases; never put a data path in the row.
  env.MARKETPLACE_DSH_WATCHLIST_HISTORY = settings.shareHistory ? '1' : '0'
  // A fixed console script in the verified environment: no shell, uv sync or PATH fallback.
  const scriptPath = process.platform === 'win32' ? ['Scripts', script + '.exe'] : ['bin', script]
  return { ...entry, command: join(settings.checkout, '.venv', ...scriptPath), args: [], cwd: settings.checkout }
}
