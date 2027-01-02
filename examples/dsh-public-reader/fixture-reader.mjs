// START_MODULE_CONTRACT
// PURPOSE: Demonstrate an anonymous, revocable reader of exactly one captured Pyaterochka card.
// SCOPE: A fresh inert jsdom window for each approved read. No fetch, navigation, scripts or profiles.
// DEPENDS: node:fs/promises, jsdom, the committed public card_promo_multibuy capture.
// LINKS: M-DSH-READER-EXAMPLE, M-DSH-BROWSER, R-DSH-BROWSER, R-BROWSER-BRIDGE, R-FIXTURES.
// END_MODULE_CONTRACT
// START_MODULE_MAP
// projectCard: Select only the registered public projection, without deciding any prices.
// createFixtureReader: Expose consent, owner status, a cancellable read and deterministic teardown.
// END_MODULE_MAP

import { readFile } from 'node:fs/promises'
import { JSDOM } from 'jsdom'

export const SOURCE = 'pyaterochka'
export const PLU = '3485660'
export const CARD = `https://5ka.ru/product/--${PLU}/`
const FIXTURE = new URL('../../packages/pyaterochka-connector/tests/fixtures/card_promo_multibuy.json', import.meta.url)
// Fixture semantics only: navigate means a fixed local lookup; manual control means
// stopping with a typed outcome. These are not claims about a DSH browser installation.
const CAPS = ['navigate', 'wait_for_dom', 'dom_snapshot', 'isolated_context', 'manual_handoff']

function projectCard(document) {
  const payload = JSON.parse(document.querySelector('#__NEXT_DATA__').textContent)
  const { product } = JSON.parse(payload.props.pageProps.props.productStore)
  const { plu, name, uom, is_available, package_quantity, property_clarification } = product
  if (String(plu) !== PLU) throw new Error('Unexpected fixture identity')
  const prices = product.prices.map(({ value, placement_type, price_signature }) =>
    ({ value, placement_type, price_signature }))
  const promo = { rebate: { units_to_activate: product.promo.rebate.units_to_activate } }
  return JSON.stringify({ product: { plu, name, uom, is_available, package_quantity, property_clarification, prices, promo } })
}

export function createFixtureReader({ consent = false } = {}) {
  let active = false
  const allowed = consent === true
  function status() {
    return { status: allowed ? 'ready' : 'disabled', active_session: active, capabilities: allowed ? [...CAPS] : [] }
  }
  async function readPublicPage(request, { signal }) {
    if (!allowed || active || request.source !== SOURCE || request.operation !== 'card' || request.url !== CARD) {
      return { status: 'permission_denied' }
    }
    if (signal.aborted) return { status: 'cancelled' }
    // The URL is an identity check, never an input to a network or filesystem API.
    // The JSON is the actual captured product. Only its __NEXT_DATA__ container is modeled.
    const dom = new JSDOM()
    active = true
    try {
      const text = await readFile(FIXTURE, { encoding: 'utf8', signal })
      signal.throwIfAborted()
      const { document } = dom.window
      const state = document.createElement('script')
      state.id = '__NEXT_DATA__'
      state.type = 'application/json'
      const productStore = JSON.stringify({ product: JSON.parse(text) })
      state.textContent = JSON.stringify({ props: { pageProps: { props: { productStore } } } })
      document.body.append(state)
      const snapshot = projectCard(document)
      if (Buffer.byteLength(snapshot) > request.max_body_bytes) return { status: 'transport_down' }
      return { status: 'ok', final_url: CARD, snapshot }
    } catch {
      return { status: signal.aborted ? 'cancelled' : 'transport_down' }
    } finally {
      dom.window.close()
      active = false
    }
  }
  return Object.freeze({ status, readPublicPage })
}
