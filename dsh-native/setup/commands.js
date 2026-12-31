// START_MODULE_CONTRACT
// PURPOSE: Human /marketplace command; never register an agent tool or dispatch another tool.
// SCOPE: Blocking user decisions, compare-and-edit of our own row, controls on our own server only.
// DEPENDS: Public commands, userQuestions, configEditor and mcpManager; M-DSH-SETTINGS.
// LINKS: R-DSH-SETTINGS.consent; R-DSH-SETTINGS.diagnostics; R-CREDENTIALS.
// END_MODULE_CONTRACT
// START_MODULE_MAP
// wizard/approve: Live human decisions, no default or unattended approvals.
// save: Validate a patch, check ownership and commit via Config Editor after consent.
// control: Delegate restart/probe to the same manager registration.
// command: Suppress raw input logging and contain exceptions before DSH records the result.
// END_MODULE_MAP

import { isDeepStrictEqual } from 'node:util'
import { Config, image, resolveSettings, scripts } from './settings.js'
import { inspectLocal } from './local.js'
import { prerequisiteHint, render, report, serverName } from './diagnostics.js'

const help = '/marketplace status | setup [options|off|reset|{…}] | profile compare|decision|full | sources | doctor [tool] | probe | restart. Append --json to a read-only view. Never enter credentials.'
const ok = text => ({ kind: 'success', text })
const error = text => ({ kind: 'error', text })
const cancelled = () => error('Not confirmed. No action taken.')
const options = labels => labels.map(label => ({ label }))

async function ask({ ctx, agent, signal }, questions) {
  const users = ctx.get('userQuestions')
  if (!users || !agent || signal.aborted) return []
  // Deliberately no wait or timeout. A permission decision must never become a continued question.
  const reply = await users.ask({ agent, signal, questions })
  return signal.aborted ? [] : reply.answers
}

async function approve(request, question, detail) {
  const answers = await ask(request, [{ id: 'confirm', question, detail,
    options: options(['Cancel', 'Apply']), intent: { kind: 'approval', reject: 'Cancel', approve: 'Apply' } }])
  return answers.length === 1 && answers[0].id === 'confirm' && !answers[0].custom
    && answers[0].selected?.length === 1 && answers[0].selected[0] === 'Apply'
}

async function wizard(request) {
  const choices = await ask(request, [
    { id: 'runner', question: 'How should DSH run the local read-only MCP server?',
      detail: 'Use a trusted, already synced checkout or a cached Docker image. No installation or automatic pulls.',
      options: options(['checkout', 'docker']) },
    { id: 'profile', question: 'Which marketplace tools should be available?',
      detail: 'compare: price and basket tools. decision: also inspect a shortlist. full: individual store tools, larger context.',
      options: options(Object.keys(scripts)) },
  ])
  const choice = id => {
    const answer = choices.find(item => item.id === id)
    if (answer?.selected?.length === 1 && !answer.custom) return answer.selected[0]
  }
  const runner = choice('runner'), profile = choice('profile')
  if (!['checkout', 'docker'].includes(runner) || !Object.hasOwn(scripts, profile)) return null
  const candidate = { ...request.runtime.config, enabled: true, runner, profile }
  if (runner === 'docker') {
    delete candidate.checkout
  } else {
    const [path] = await ask(request, [{ id: 'checkout', question: 'Absolute path to the trusted ru-marketplace-mcp checkout?',
      detail: 'DSH will save this local directory and execute the selected .venv launcher. Never use an untrusted checkout.' }])
    if (path?.id !== 'checkout' || !path.custom) return null
    candidate.checkout = path.custom
  }
  return candidate
}

async function preferences(request) {
  const toggle = options(['Keep', 'On', 'Off'])
  const answers = await ask(request, [
    { id: 'sources', question: 'Which stores or categories should be included?',
      detail: 'Enter a comma-separated list such as @grocery,ozon. Include compare for comparison tools on a filtered full server.',
      options: options(['Keep', 'Use allowed defaults']) },
    { id: 'browserProvider', question: 'Which browser provider should be requested?',
      detail: 'Requires support from the server. Selecting a provider does not launch or authorize a browser.',
      options: options(['Keep', 'chrome_cdp', 'playwright', 'dsh', 'agent']) },
    { id: 'priceHistory', question: 'Save prices and, with grocery tools, enable local watchlist storage?',
      detail: 'Trusted checkout only. A watchlist uses an existing database setting or the local price history database.', options: toggle },
    { id: 'groceryTools', question: 'Request optional grocery tools on compatible servers?', options: toggle },
  ])
  const candidate = { ...request.runtime.config }
  for (const { id, selected, custom } of answers) {
    const choice = selected?.length === 1 && !custom ? selected[0] : null
    if (id === 'sources' && (custom || choice === 'Use allowed defaults')) {
      delete candidate.shopperProfile
      if (custom) candidate.sources = custom.split(',').map(item => item.trim())
      else delete candidate.sources
    } else if (id === 'browserProvider' && choice && choice !== 'Keep') {
      candidate.browserProvider = choice
    } else if (['priceHistory', 'groceryTools'].includes(id) && ['On', 'Off'].includes(choice)) {
      candidate[id] = choice === 'On'
    }
  }
  return isDeepStrictEqual(candidate, request.runtime.config) ? null : candidate
}

function change(config, action, input) {
  if (action === 'profile') return Object.hasOwn(scripts, input) ? { ...config, profile: input } : null
  if (input === 'off') return { ...config, enabled: false }
  if (input === 'reset') return { enabled: false }
  if (!input.startsWith('{')) return null
  const fields = JSON.parse(input)
  // Checkout authority comes only from the dedicated human question, never a command string.
  if (Object.hasOwn(fields, 'checkout') || !Object.keys(fields).length) return null
  return { ...config, ...fields }
}

function scope(settings) {
  const target = settings.runner === 'docker' ? image : 'the trusted local .venv launcher'
  const effect = settings.enabled ? 'Start or replace rumarket using ' + target : 'Leave the native server disabled'
  const parts = [effect + ' (' + settings.profile + ', stdio).',
    'Saves this plugin row through DSH; a home override affects other profiles.',
    'Sources: ' + (settings.tokens?.join(', ') ?? 'all') + '.',
    'Browser: ' + settings.browserProvider + ' / ' + settings.browserStrategy + '.',
    'Optional grocery tools: ' + (settings.groceryTools ? 'on.' : 'off.'),
    'Local SQLite history: ' + (settings.priceHistory === undefined ? 'inherit.' : settings.priceHistory ? 'on.' : 'off.')]
  if (settings.shareHistory) parts.push('Allow local watchlist storage in the configured database or the default price history database.')
  if (settings.groceryTools) parts.push('Grocery skills are separate: the declarative bundle needs MARKETPLACE_GROCERY_TOOLS=1 in the DSH host. This setting only affects the MCP child.')
  if (settings.historyMaxDays) parts.push('Retain price observations for up to ' + settings.historyMaxDays + ' days.')
  if (settings.sourceTimeoutSeconds) parts.push('Per-source comparison limit: ' + settings.sourceTimeoutSeconds + ' seconds.')
  if (settings.toolCallTimeoutMs) parts.push('MCP tool timeout: ' + settings.toolCallTimeoutMs + ' ms.')
  if (settings.reconnectAttempts !== undefined) parts.push(settings.reconnectAttempts + ' reconnect attempts per outage.')
  if (settings.diagnostics) parts.push('Diagnostics: ' + settings.diagnostics + '.')
  if (settings.location || settings.region) parts.push('Store the chosen public delivery zone or store region in DSH.')
  if (settings.publicReader) parts.push('Enable the optional public catalog reader for the selected supported sources.')
  if (settings.officialApis?.length) parts.push('Pass DSH partner credentials to this checkout for: ' + settings.officialApis.join(', ') + '.')
  return parts.join(' ')
}

async function save(request, action, input) {
  const { runtime, ctx, signal } = request
  const editor = ctx.get('configEditor')
  if (!runtime.entry || !editor) return error('This DSH profile cannot edit the native setup row.')
  const guided = action === 'setup' && (!input || input === 'options')
  const next = guided ? await (input ? preferences : wizard)(request) : change(runtime.config, action, input)
  if (!next) return guided ? cancelled() : error(help)
  const validated = Config['~standard'].validate(next)
  if (validated.issues) return error(validated.issues[0].message)
  let settings
  try { settings = resolveSettings(validated.value, next.enabled ? process.env : {}) }
  catch { return error('Check the local path, source allowlist and browser provider.') }
  if (settings.enabled && !runtime.owner) {
    const manager = ctx.get('mcpManager')
    if (!manager) return error('A profile with the DSH MCP manager is required.')
    if (runtime.reserved(manager)) return error('rumarket is already reserved. No existing server was changed.')
  }
  if (!await approve(request, 'Save these marketplace settings?', scope(settings))) return cancelled()
  if (settings.enabled && !inspectLocal(settings, process.env).ready) return error(prerequisiteHint(settings))
  if (signal.aborted) return cancelled()
  await editor.edit(runtime.entry, current => {
    // Config Editor synchronizes external edits before this callback. Never clobber a newer choice.
    const live = Config['~standard'].validate(current)
    if (signal.aborted || live.issues || !isDeepStrictEqual(live.value, runtime.config)) {
      throw new Error('Settings changed during confirmation.')
    }
    return validated.value
  })
  return ok('Marketplace settings saved. Run /marketplace status to check the active connection.')
}

async function control(request, action) {
  const { runtime, signal } = request
  const owner = runtime.owner
  const owned = () => owner && owner === runtime.owner && !signal.aborted
    && owner.list().some(row => row.name === serverName && row.configured)
  if (!owned()) return error('No native rumarket registration. Check /marketplace status.')
  const operation = action === 'probe' ? 'Start a temporary MCP client, list tools and close it' : 'Replace the live MCP process'
  if (!await approve(request, 'Allow marketplace ' + action + '?', operation + ' for the native rumarket entry only.') || !owned()) {
    return cancelled()
  }
  runtime.lastProbe = null
  if (action === 'restart') {
    await owner.restart(serverName)
    return ok('Restart requested. Check /marketplace status.')
  }
  const result = await owner.probe(serverName, { timeoutMs: 30000, signal })
  if (!owned()) return cancelled()
  const clean = result.closeConfirmed === true && result.cleanupError === undefined
  const success = result.ok === true && clean
  const version = result.serverInfo?.version
  runtime.lastProbe = {
    at: new Date().toISOString(), ok: success, cleanupConfirmed: clean,
    serverVersion: success && typeof version === 'string' && /^\d{1,6}\.\d{1,6}\.\d{1,6}$/.test(version) ? version : null,
  }
  if (!clean) return error('Probe cleanup was not confirmed. Check the DSH MCP manager before restarting.')
  if (!success) return error(result.stage === 'list' ? 'Server failed tool discovery.' : 'Server connection failed. Check /marketplace doctor.')
  return ok('MCP discovery and cleanup succeeded. See /marketplace status for the last probe.')
}

export function command(ctx, runtime, lifetime) {
  return {
    name: 'marketplace', description: 'Configure the marketplace MCP server or check local status without visiting stores.',
    input: { hint: 'setup [options] | profile | status | sources | doctor [tool] [--json] | probe | restart' },
    recordInput: false,
    async handler({ rawInput, agent, signal }) {
      try {
        if (lifetime.aborted || signal.aborted) return cancelled()
        if (typeof rawInput !== 'string' || rawInput.length > 4096) return error(help)
        const request = { ctx, agent, runtime, signal: AbortSignal.any([lifetime, signal]) }
        const line = rawInput.trim() || 'status'
        const action = line.split(/\s/, 1)[0]
        const input = line.slice(action.length).trim()
        if (action === 'setup' || action === 'profile') return await save(request, action, input)
        if ((action === 'restart' || action === 'probe') && !input) return await control(request, action)
        if (!['doctor', 'sources', 'status'].includes(action)) return error(help)
        const args = input ? input.split(/\s+/) : []
        const asJSON = args.at(-1) === '--json'
        if (asJSON) args.pop()
        if (args.length && (action !== 'doctor' || args.length !== 1 || !/^[a-z][a-z0-9_]{0,95}$/.test(args[0]))) return error(help)
        const tool = args[0]?.replace(/^mcp__rumarket__/, '')
        const result = report(runtime, ctx, agent, action, tool)
        return ok(asJSON ? JSON.stringify(result) : render(result))
      } catch {
        // DSH records thrown command messages. Never forward an editor, manager or parser exception.
        return error('Could not apply the request. Check /marketplace status and retry with current settings; do not paste credentials.')
      }
    },
  }
}
