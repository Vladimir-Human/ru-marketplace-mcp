// START_MODULE_CONTRACT
// PURPOSE: Connect an isolated Cordis reader to a single in-memory MCP card call in a private child.
// SCOPE: No server, arbitrary command, profile, endpoints, tool discovery or public browser RPC.
// DEPENDS: Official @deepseek-ai/cordis from the installed DSH package; project companion; Node builtins.
// LINKS: M-DSH-READER-EXAMPLE, M-DSH-BROWSER, R-DSH-BROWSER, R-BROWSER-BRIDGE, R-LIVE-BUDGET.
// END_MODULE_CONTRACT
// START_MODULE_MAP
// readAttachedCard: Bounded one-request exchange with a fixed interpreter, worker and tool.
// runFixture: Compose a private Cordis container without modifying a DSH profile.
// END_MODULE_MAP

import { spawn } from 'node:child_process'
import { mkdtemp, rm } from 'node:fs/promises'
import { createRequire } from 'node:module'
import { tmpdir } from 'node:os'
import { isAbsolute, join, resolve } from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'
import * as companion from '../../dsh-native/browser/index.js'
import { CARD, createFixtureReader, PLU, SOURCE } from './fixture-reader.mjs'

const root = fileURLToPath(new URL('../../', import.meta.url))
const python = join(root, '.venv', process.platform === 'win32' ? 'Scripts/python.exe' : 'bin/python')
const worker = fileURLToPath(new URL('./connector.py', import.meta.url))
const errors = new Set(['cancelled', 'permission_denied', 'not_found', 'rate_limited', 'timeout', 'challenge_required', 'transport_down'])

function childEnvironment(cwd) {
  // Neither the DSH process environment nor an operator’s .env is visible to the connector.
  const env = {
    TEMP: cwd, TMP: cwd, TMPDIR: cwd, HOME: cwd, USERPROFILE: cwd, APPDATA: cwd, LOCALAPPDATA: cwd,
    CHROME_SCRAPING_PROFILE: join(cwd, 'unused'), CHROME_NAV_TIMEOUT_MS: '20000',
    CHROME_CHALLENGE_HANDOFF_S: '0', MARKETPLACE_SOURCES: SOURCE,
  }
  if (process.env.SystemRoot) env.SystemRoot = process.env.SystemRoot
  return env
}

function encodeReply(reply) {
  // Rebuild only the approved envelope. Never serialize a provider-owned object or error.
  const status = reply?.status
  let frame
  if (status === 'ok' && Object.keys(reply).length === 3 && reply.final_url === CARD &&
      typeof reply.snapshot === 'string' && Buffer.byteLength(reply.snapshot) < 8192) {
    frame = { status, final_url: CARD, snapshot: reply.snapshot }
  } else if (errors.has(status)) {
    const delay = reply.retry_after_s
    frame = status === 'rate_limited' && Number.isFinite(delay) && delay > 0 && delay <= 86400
      ? { status, retry_after_s: delay } : { status }
  } else {
    throw new Error('Invalid public reply')
  }
  const encoded = JSON.stringify(frame)
  if (Buffer.byteLength(encoded) >= 8192) throw new Error('Oversized card')
  return encoded + '\n'
}

function receipt(frame) {
  if (frame?.reads !== 1 || frame.bookings !== 1) throw new Error('Unexpected accounting')
  const { status, reads, bookings } = frame
  if (errors.has(status)) return { status, reads, bookings }
  const { tool, product_id, price_rub, old_price_rub, card_price_rub } = frame
  if (status !== 'ok' || tool !== 'pyaterochka_card' || product_id !== PLU ||
      ![price_rub, old_price_rub, card_price_rub].every(x => x === null || Number.isFinite(x))) {
    throw new Error('Invalid card receipt')
  }
  return { status, tool, product_id, price_rub, old_price_rub, card_price_rub, reads, bookings }
}

async function exchange(cwd, bridge, status, signal) {
  const child = spawn(python, ['-I', '-B', '-u', '-X', 'utf8', worker, '--allow-public-fixture'], {
    cwd, env: childEnvironment(cwd), stdio: ['pipe', 'pipe', 'ignore'], shell: false, windowsHide: true, timeout: 40000,
  })
  const closed = new Promise(resolve => {
    child.once('error', () => resolve(-1))
    child.once('close', resolve)
  })
  child.stdin.on('error', () => { /* The child exit and required receipt are checked below. */ })
  let pending = '', answered = false, result
  try {
    child.stdin.write(JSON.stringify(status) + '\n')
    for await (const chunk of child.stdout.setEncoding('utf8')) {
      pending += chunk
      if (Buffer.byteLength(pending) > 2048) throw new Error('Oversized child frame')
      while (pending.includes('\n')) {
        const end = pending.indexOf('\n')
        const frame = JSON.parse(pending.slice(0, end))
        pending = pending.slice(end + 1)
        if (!answered) {
          if (frame?.version !== 1 || frame.source !== SOURCE || frame.operation !== 'card' || frame.value !== PLU) {
            throw new Error('Only the captured card is permitted')
          }
          // The production companion validates the exact remaining fields and normalizes the reply.
          const reply = await bridge.read(frame, { signal })
          child.stdin.end(encodeReply(reply))
          answered = true
        } else {
          if (result) throw new Error('Only one card is permitted')
          result = receipt(frame)
        }
      }
    }
    if (pending || !result || await closed !== 0) throw new Error('Incomplete fixture exchange')
    return result
  } finally {
    // EOF releases a waiting read. Killing the Windows venv launcher first can leave the
    // interpreter holding cwd open. The spawn deadline still bounds unexpected failures.
    if (!child.stdin.writableEnded) child.stdin.end()
    await closed
  }
}

export async function readAttachedCard(bridge, { consent = false, signal } = {}) {
  if (consent !== true) return { status: 'permission_denied' }
  if (signal?.aborted) return { status: 'cancelled' }
  if (bridge?.status?.()?.provider !== 'dsh' || typeof bridge.read !== 'function') return { status: 'unavailable' }
  const status = companion.browserStatus(bridge)
  if (status.status !== 'ready') return { status: status.status }
  const cwd = await mkdtemp(join(tmpdir(), 'marketplace-fixture-'))
  try {
    return await exchange(cwd, bridge, status, signal)
  } finally {
    await rm(cwd, { recursive: true, force: true })
  }
}

export async function runFixture({ consent = false, signal } = {}) {
  if (consent !== true) return { status: 'permission_denied' }
  const install = process.env.DSH_INSTALL_DIR
  if (!install || !isAbsolute(install)) return { status: 'unavailable' }
  const anchor = createRequire(join(install, 'package.json'))
  if (anchor('./package.json').name !== '@deepseek-ai/dsh') return { status: 'unavailable' }
  const { Context } = await import(pathToFileURL(anchor.resolve('@deepseek-ai/cordis')).href)
  const ctx = new Context()
  try {
    await ctx.plugin(companion, { enabled: true, sources: [SOURCE] })
    await ctx.plugin(scope => { scope.provide('ruMarketplacePublicReader', createFixtureReader({ consent })) })
    return await readAttachedCard(ctx.get('ruMarketplaceBrowser'), { consent, signal })
  } finally {
    await ctx.fiber.dispose()
  }
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  try {
    const consent = process.argv.length === 3 && process.argv[2] === '--allow-public-fixture'
    process.stdout.write(JSON.stringify(await runFixture({ consent })) + '\n')
  } catch {
    process.stderr.write('Fixture unavailable. Check the local DSH installation and frozen workspace dependencies.\n')
    process.exitCode = 1
  }
}
