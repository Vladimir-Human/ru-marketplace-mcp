// START_MODULE_CONTRACT
// PURPOSE: Check fixed local prerequisites without executing the checkout, browsers or package managers.
// SCOPE: File kind and executable access only. Do not read application data or report local paths.
// DEPENDS: Node fs/path; M-DSH-SETTINGS launch plan.
// LINKS: M-DSH-SETTINGS; R-DSH-SETTINGS.diagnostics; R-CROSS-PLATFORM; R-OFFLINE.
// END_MODULE_CONTRACT
// START_MODULE_MAP
// inspectLocal: Distinguish synced checkout, PATH utilities and unprobed Docker daemon/image.
// END_MODULE_MAP

import { accessSync, constants, statSync } from 'node:fs'
import { delimiter, join } from 'node:path'
import { localPath, serverEntry } from './settings.js'

const windows = process.platform === 'win32'

function file(path, executable = false) {
  try {
    if (!statSync(path).isFile()) return false
    accessSync(path, executable ? constants.X_OK : constants.R_OK)
    return true
  } catch {
    return false
  }
}

export function inspectLocal(settings, env) {
  const dirs = (env.PATH || '').split(delimiter).filter(localPath).slice(0, 128)
  const available = name => dirs.some(dir => file(join(dir, windows ? name + '.exe' : name), true))
  const uv = available('uv')
  if (settings.runner === 'docker') {
    const docker = available('docker')
    return { uv, docker, image: 'unverified', python: null, launcher: null, checkout: null, ready: docker }
  }
  const dir = settings.checkout
  const checkout = Boolean(dir) && ['pyproject.toml', 'uv.lock', 'packages/mcp-core/src/mcp_core/sources.py']
    .every(path => file(join(dir, path)))
  const python = checkout && file(join(dir, '.venv', windows ? 'Scripts/python.exe' : 'bin/python'), true)
  const launcher = checkout && file(serverEntry({ ...settings, enabled: true }).command, true)
  return { uv, checkout, python, launcher, ready: checkout && python && launcher }
}
