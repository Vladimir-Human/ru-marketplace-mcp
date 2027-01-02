// START_MODULE_CONTRACT
// PURPOSE: Give one Cordis companion a single anonymous offline Pyaterochka card read.
// SCOPE: Host-owned Playwright Browser and captured JSON only. No launch, user session, scripts or network.
// DEPENDS: Public Cordis effects, Playwright Browser supplied by the host, Node builtins.
// LINKS: M-DSH-READER-EXAMPLE, M-DSH-BROWSER, R-DSH-BROWSER, R-BROWSER-BRIDGE, R-READ-ONLY.
// END_MODULE_CONTRACT
// START_MODULE_MAP
// project: Read only public scalar fields. All pricing decisions belong to the connector.
// render: Fulfill one intercepted document in a new offline context; never continue a request.
// playwrightReader: Bind a single grant to the plugin lifetime and await teardown on disposal.
// END_MODULE_MAP

const capabilities = ['navigate', 'wait_for_dom', 'dom_snapshot', 'isolated_context', 'manual_handoff']
const fields = ['source', 'operation', 'url', 'wait_ms', 'timeout_ms', 'max_body_bytes']
const denied = Object.freeze({ status: 'permission_denied' })
const failed = Object.freeze({ status: 'transport_down' })
const limit = 65536

function exact(value, keys) {
  return value !== null && typeof value === 'object' && !Array.isArray(value) &&
    Reflect.ownKeys(value).length === keys.length && keys.every(k => Object.hasOwn(value, k))
}

function bound(value, min, max) {
  return Number.isSafeInteger(value) && value >= min && value <= max
}

function permitted(request, url) {
  return exact(request, fields) && request.source === 'pyaterochka' && request.operation === 'card' &&
    request.url === url && bound(request.timeout_ms, 1, 60000) && bound(request.wait_ms, 0, 60000) &&
    bound(request.max_body_bytes, 1, 2097152)
}

function publicValue(value) {
  if (value == null || Number.isFinite(value)) return true
  const sensitive = /[\x00-\x1f\x7f]|(?:password|passwd|session|token|cookie|authorization|api[_-]?key)\s*[:=]|Bearer\s+|:\/\/[^\s/]+:[^\s/]+@/i
  return typeof value === 'string' && value.length <= 2000 && value.isWellFormed() && !sensitive.test(value)
}

function project(text, plu, maxBytes) {
  const { product } = JSON.parse(JSON.parse(text).props.pageProps.props.productStore)
  const { name, uom, is_available, package_quantity, property_clarification, price_unit_label } = product
  if (String(product.plu) !== plu || !['number', 'string'].includes(typeof product.plu) ||
      typeof name !== 'string' || typeof uom !== 'string' || ![true, false, null].includes(is_available) ||
      !Array.isArray(product.prices) || product.prices.length > 100) return null
  const prices = product.prices.map(({ value, placement_type, price_signature }) =>
    ({ value, placement_type, price_signature }))
  const units = product.promo?.rebate?.units_to_activate
  const promo = units == null ? null : { rebate: { units_to_activate: units } }
  // Destructuring alone would still forward an object hidden in a supposedly scalar field.
  const values = [name, uom, package_quantity, property_clarification, price_unit_label, units, ...prices.flatMap(Object.values)]
  if (!values.every(publicValue)) return null
  const snapshot = JSON.stringify({ product: { plu: product.plu, name, uom, is_available, package_quantity,
    property_clarification, price_unit_label, prices, promo } })
  return Buffer.byteLength(snapshot) <= Math.min(maxBytes, limit) ? snapshot : null
}

async function render(browser, url, plu, body, request, signal) {
  const context = await browser.newContext({
    offline: true, javaScriptEnabled: false, serviceWorkers: 'block', acceptDownloads: false,
  })
  let closing
  const close = () => { closing ??= context.close() }
  signal.addEventListener('abort', close, { once: true })
  try {
    signal.throwIfAborted()
    let page, served = false, refused = false
    // No upstream response, redirect, subresource, fallback or host-supplied headers. Even if a
    // product string looks like markup, it stays inside the inert JSON text node.
    await context.route('**/*', async (route, req) => {
      try {
        if (!page || served || refused || signal.aborted || req.redirectedFrom() || req.method() !== 'GET' || req.url() !== url ||
            !req.isNavigationRequest() || req.resourceType() !== 'document' || req.frame() !== page.mainFrame()) {
          refused = true
          await route.abort()
          return
        }
        served = true
        await route.fulfill({
          status: 200, contentType: 'text/html; charset=utf-8', body,
          headers: { 'Content-Security-Policy': "default-src 'none'; base-uri 'none'; form-action 'none'; sandbox" },
        })
      } catch {
        refused = true
        close()
      }
    })
    signal.throwIfAborted()
    page = await context.newPage()
    signal.throwIfAborted()
    const response = await page.goto(url, { waitUntil: 'domcontentloaded', timeout: request.timeout_ms })
    if (!served || refused || response?.status() !== 200 || response.url() !== url ||
        response.request().redirectedFrom() || page.url() !== url) return failed
    const text = await page.locator('script#__NEXT_DATA__[type="application/json"]').textContent({ timeout: request.timeout_ms })
    const snapshot = project(text, plu, request.max_body_bytes)
    return !refused && page.url() === url && snapshot !== null
      ? { status: 'ok', final_url: url, snapshot } : failed
  } finally {
    signal.removeEventListener('abort', close)
    close()
    await closing
  }
}

async function readDocument(browser, url, plu, document, request, signal) {
  if (document?.url !== url) return denied
  if (document.status === 'challenge_required' && exact(document, ['url', 'status'])) return { status: 'challenge_required' }
  if (document.status === 'rate_limited' && exact(document, ['url', 'status', 'retry_after_s']) &&
      Number.isFinite(document.retry_after_s) && document.retry_after_s > 0 && document.retry_after_s <= 86400) {
    return { status: 'rate_limited', retry_after_s: document.retry_after_s }
  }
  if (!exact(document, ['url', 'status', 'body']) || document.status !== 'ok' ||
      typeof document.body !== 'string' || Buffer.byteLength(document.body) > limit) return denied
  const product = JSON.parse(document.body)
  if (product?.servicepipe_wall === true) return { status: 'challenge_required' }
  const productStore = JSON.stringify({ product })
  const state = JSON.stringify({ props: { pageProps: { props: { productStore } } } }).replaceAll('<', '\\u003c')
  const body = `<!doctype html><script id="__NEXT_DATA__" type="application/json">${state}</script>`
  if (Buffer.byteLength(body) > limit) return failed
  return render(browser, url, plu, body, request, signal)
}

// Supply the SDK by closure, never through model inputs or serializable plugin configuration.
export function playwrightReader({ browser, consent = false, plu, document } = {}) {
  const enabled = consent === true && typeof plu === 'string' && /^[1-9][0-9]{1,11}$/.test(plu) &&
    typeof browser?.newContext === 'function'
  const url = enabled ? `https://5ka.ru/product/--${plu}/` : null
  let used = false
  return function offlineCard(ctx) {
    const lifetime = new AbortController()
    let pending = null
    function status() {
      // The companion rechecks readiness before returning the receipt. Readiness identifies
      // the mounted service, not a second grant; used is never reset, even on cancellation.
      const ready = enabled && !lifetime.signal.aborted
      return { status: ready ? 'ready' : 'disabled', active_session: pending !== null, capabilities: ready ? [...capabilities] : [] }
    }
    async function readPublicPage(request, { signal } = {}) {
      if (!enabled || used || lifetime.signal.aborted || !permitted(request, url) || !(signal instanceof AbortSignal)) return denied
      if (signal.aborted) return { status: 'cancelled' }
      used = true
      const deadline = AbortSignal.timeout(request.timeout_ms)
      const stop = AbortSignal.any([signal, lifetime.signal, deadline])
      const stopped = () => ({ status: stop.reason === deadline.reason ? 'timeout' : 'cancelled' })
      // Creation itself is not abortable. A late context must still close, and unload joins it.
      let cancel
      const cancelled = new Promise(resolve => { cancel = () => resolve(stopped()) })
      stop.addEventListener('abort', cancel, { once: true })
      pending = readDocument(browser, url, plu, document, { ...request }, stop)
        .catch(error => error?.name === 'TimeoutError' ? { status: 'timeout' } : failed)
        .finally(() => { pending = null })
      try {
        const reply = await Promise.race([pending, cancelled])
        return stop.aborted ? stopped() : reply
      } finally {
        stop.removeEventListener('abort', cancel)
      }
    }
    ctx.provide('ruMarketplacePublicReader', Object.freeze({ status, readPublicPage }))
    ctx.effect(() => async () => {
      lifetime.abort()
      await pending
    })
  }
}
