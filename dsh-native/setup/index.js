// START_MODULE_CONTRACT
// PURPOSE: Small opt-in Cordis Host plugin. DSH owns every MCP connection and its cleanup.
// SCOPE: No second client, settings file access, background checks or automatic installs.
// DEPENDS: Public Cordis lifecycle, commands, configEditor, mcpManager; optional public-reader bridge.
// LINKS: M-DSH-SETTINGS; R-DSH-SETTINGS.mount; R-DSH-SETTINGS.consent; R-DSH-SETTINGS.compatibility.
// END_MODULE_CONTRACT
// START_MODULE_MAP
// reserved: Refuse collisions even for disabled manager entries and the legacy environment mount.
// cardOptions: Revalidate the fixed local runner, source permission and manager ownership on every approval.
// apply: Keep /marketplace independent of both the MCP manager and optional Web client.
// END_MODULE_MAP

import { command } from './commands.js'
import { serverName } from './diagnostics.js'
import { inspectLocal } from './local.js'
import { resolveSettings, serverEntry } from './settings.js'

export { Config } from './settings.js'
export const name = 'ru-marketplace-setup'

function reserved(ctx, manager) {
  if (manager.list().some(row => row.name === serverName)) return true
  if (!process.env.RU_MARKETPLACE_MCP_DIR) return false
  // The original three dsh-mcp-client rows are not managed. Check only their identities,
  // never their configs. In an opaque composition with this legacy switch, fail closed.
  const rows = ctx.get('configEditor')?.entries()
  return !rows || rows.some(row => /^ru-marketplace-(compare|decision|full)$/.test(row.options.id))
}

// A human command is a separate opt-in. In particular, the legacy environment
// mount or a directory supplied in command input is not checkout authority.
function cardOptions(runtime, manager, lifetime) {
  const { settings, config } = runtime
  if (settings.runner !== 'checkout' || !config.checkout || config.checkout !== settings.checkout) return undefined
  return {
    checkout: config.checkout,
    timeoutMs: Math.min(settings.toolCallTimeoutMs ?? 45000, 45000),
    registered: enabled => { runtime.cardCommand = enabled ? 'marketplace-card' : null },
    current() {
      if (lifetime.aborted || runtime.owner !== manager) return false
      const live = resolveSettings(config, process.env)
      return live.enabled && live.runner === 'checkout' && live.checkout === settings.checkout
        && live.publicReader === true && live.browserProvider === 'dsh' && live.selected.includes('pyaterochka')
        && manager.list().some(row => row.name === serverName && row.configured && row.status?.state === 'connected')
        && inspectLocal(live, {}).ready
    },
  }
}

export function apply(ctx, config) {
  const lifetime = new AbortController()
  ctx.effect(() => () => lifetime.abort())
  const runtime = {
    config, entry: ctx.fiber.entry, state: 'disabled', owner: null, bridge: null,
    cardCommand: null,
    lastDoctor: null, lastProbe: null, reserved: manager => reserved(ctx, manager),
  }
  try {
    runtime.settings = resolveSettings(config, process.env)
  } catch {
    // An invalid environmental fallback must not turn into an unrestricted launch.
    runtime.settings = resolveSettings(config, {})
    runtime.state = 'invalid-settings'
  }
  ctx.inject(['commands'], child => {
    child.commands.register(command(child, runtime, lifetime.signal))
  })
  const { settings } = runtime
  if (!settings.enabled || runtime.state === 'invalid-settings') return
  runtime.state = 'manager-unavailable'
  ctx.inject(['mcpManager'], async child => {
    child.effect(() => () => {
      runtime.owner = runtime.bridge = runtime.lastProbe = null
      runtime.state = 'manager-unavailable'
    })
    try {
      if (runtime.reserved(child.mcpManager)) {
        runtime.state = 'conflict'
        return
      }
      if (!inspectLocal(settings, process.env).ready) {
        runtime.state = 'missing-dependencies'
        return
      }
      // register owns an effect on this child: Loader unload also withdraws tools and the server.
      child.mcpManager.register(serverName, serverEntry(settings))
      runtime.owner = child.mcpManager
    } catch {
      runtime.state = 'registration-failed'
      return
    }
    if (settings.publicReader && settings.browserProvider === 'dsh' && settings.selected.includes('pyaterochka')) {
      try {
        const { installBrowser } = await import('../browser/index.js')
        if (lifetime.signal.aborted || !runtime.owner) return
        runtime.bridge = installBrowser(child, { enabled: true, sources: ['pyaterochka'] },
          cardOptions(runtime, runtime.owner, lifetime.signal))
      } catch {
        // The optional reader cannot prevent ordinary HTTP-backed comparisons or enable a fallback.
        runtime.bridge = null
      }
    }
  })
}
