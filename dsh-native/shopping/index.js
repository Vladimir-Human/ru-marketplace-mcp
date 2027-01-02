/**
 * START_MODULE_CONTRACT
 * PURPOSE: Turn explicit shopping form submissions into fresh, scoped, read-only MCP calls.
 * SCOPE: One human session command. Observe final results without changing tool output or adding model tools.
 *        No private Session API, connector transport, checkout, persisted drafts, direct tool bodies or grants.
 * DEPENDS: DSH commands, tools, tools/result; the shared v1 projector in client.cjs.
 * LINKS: M-DSH-SHOPPING; R-DSH-SHOPPING; R-READ-ONLY; R-INPUT-TRUST; R-COMPARE-BASKET.request.
 *        R-COMPARE-LANDED-DUTY.aliexpress; R-COMPARE-LANDED-DUTY.ozon; R-GROCERY-LOCATION.evidence.
 * KEYWORDS: import duty, compact basket, item price, Lenta branch, registry permissions.
 * END_MODULE_CONTRACT
 * START_MODULE_MAP
 * cardQuoteRub: Select only a known everyday item amount for a card check, not a landed estimate.
 * visibleResult: Bind both results to the observed Lenta store without inventing a new selector.
 * requestFor: Validate a bounded, versioned edit against one of this Agent’s recent actual tool calls.
 * dispatch: Invoke the selected root registry with the same Agent, signal and ordinary permission checks.
 * apply: Observe settled MCP values; pair nested results with their own command, never the latest response.
 * END_MODULE_MAP
 */
import shopping from "./client.cjs";

export const inject = ["commands", "tools"];
const { names, command, project, parse, query, positive, bounded, maxInput } = shopping;
const error = text => ({ kind: "error", text });
const rejected = () => error("No fresh quote. Check the selected sources, tool permissions and availability.");
const only = (obj, allowed) => obj && typeof obj === "object" && !Array.isArray(obj)
  && Object.keys(obj).every(key => allowed.includes(key));
const common = ["v", "from", "action"];

const filters = ["sources", "per_source_limit", "in_stock_only", "sort_by", "eur_rub_rate", "options"];
const lineFields = ["query", "quantity", "unit", "preferred_package_size", "preferred_brands", "preferred_brand",
  "excluded_brands", "required_attributes", "preferred_attributes", "allow_substitutes"];

// The input already passed the selected tool’s schema. Do not silently drop constraints on a schema change,
// or replay an unfamiliar operation in a new command. The Client can supply neither flags nor credentials.
function supported(name, args) {
  if (!bounded(JSON.stringify(args), maxInput)) return false;
  if (name === names.prices) return only(args, [...filters, "query"]);
  return name === names.basket && only(args, [...filters, "items", "use_online_tiers"])
    && Array.isArray(args.items) && args.items.length >= 2 && args.items.length <= 15
    && args.items.every(line => typeof line === "string" || only(line, lineFields));
}

// START_BLOCK_EDITS
/** @typedef {{index: number, query: string, quantity: number}} LineEdit */
/** @typedef {{v: 1, from: string} & (
 *   {action: "recalculate", lines: LineEdit[], source?: string}
 *   | {action: "alternatives" | "verify", index: number}
 *   | {action: "compare", source?: string}
 * )} ShoppingEditV1 */

function editBasket({ args, view }, edit) {
  if (!only(edit, [...common, "source", "lines"]) || !Array.isArray(edit.lines)
      || edit.lines.length < 2 || edit.lines.length > view.plan.length || !view.plan.length) return null;
  const items = [];
  const queries = new Set();
  let previous = -1;
  for (const row of edit.lines) {
    if (!only(row, ["index", "quantity", "query"]) || !Number.isSafeInteger(row.index)
        || row.index <= previous || row.index >= view.plan.length) return null;
    const old = args.items[row.index];
    const text = query(row.query);
    if (!text || text !== row.query || !positive(row.quantity, old.unit) || queries.has(text.toLowerCase())) return null;
    previous = row.index;
    queries.add(text.toLowerCase());
    // Preserve every approved restriction, price-tier opt-in and unit. No SKU pin is implied by search text.
    items.push({ ...old, query: text, quantity: row.quantity });
  }
  return { ...args, items, ...(edit.source ? { sources: [edit.source] } : {}) };
}

function cardQuoteRub(offer, legacyBasket) {
  // The projector clears price_rub on conditional and foreign rows. Never promote their native amount.
  if (offer.price_rub == null) return null;
  // A compact BasketOfferRef drops the duty fields even when its ranking amount includes duty.
  if ((legacyBasket || offer.landed_price_rub != null) && ["aliexpress", "ozon"].includes(offer.source)) {
    return offer.currency === "rub" ? offer.price_native : null;
  }
  return offer.price_rub;
}

function verifyArgs(offer, location, legacyBasket) {
  if (!offer || !(offer.product_id || offer.url)) return null;
  // These native cards take a slug, not necessarily the numeric listing id (compare_connector.source_meta).
  const bySlug = ["vkusvill", "auchan", "dixy"].includes(offer.source);
  const target = bySlug && offer.url ? offer.url : offer.product_id || offer.url;
  const args = { source: offer.source, product_id_or_url: target };
  if (location != null) args.location = location;
  const expected = cardQuoteRub(offer, legacyBasket);
  if (expected != null) args.expected_price_rub = expected;
  if (offer.source === "yandex_market" && offer.variant_id) args.expected_variant_id = offer.variant_id;
  if (Object.keys(offer.identity).length) args.expected_identity = offer.identity;
  return args;
}

function requestFor(snapshot, edit) {
  const { view, args } = snapshot;
  const { data, tool } = view;
  if (!supported(tool, args)) return null;
  if (data.paused || data.source_outcomes?.some(row => row.requires_user_action)) return null;
  if (Object.hasOwn(edit, "source") && (!edit.source || !data.sources_queried?.includes(edit.source))) return null;
  const i = edit.index;
  const validIndex = Number.isSafeInteger(i) && i >= 0;
  switch (edit.action) {
    case "recalculate":
      return tool === names.basket ? { name: tool, args: editBasket(snapshot, edit) } : null;
    case "verify": {
      if (!validIndex || !only(edit, [...common, "index"])) return null;
      const row = data.offers?.[i] ?? data.items?.[i]?.best_offer;
      const legacyBasket = tool === names.basket && typeof args.items[i] === "string";
      return { name: names.verify, args: verifyArgs(row, args.options?.location, legacyBasket),
        lentaStore: row?.source === "lenta" ? row.store_key : "" };
    }
    case "alternatives": {
      if (tool !== names.basket || !validIndex || !only(edit, [...common, "index"])) return null;
      const text = query(data.items[i]?.query);
      if (!text || !data.sources_queried.length) return null;
      const options = {};
      for (const key of ["location", "freshness"]) {
        if (args.options?.[key] != null) options[key] = args.options[key];
      }
      return { name: names.prices, args: { query: text, sources: data.sources_queried,
        ...(Object.keys(options).length ? { options } : {}),
        ...(args.in_stock_only ? { in_stock_only: true } : {}) } };
    }
    case "compare":
      if (tool !== names.prices || !only(edit, [...common, "source"]) || !query(data.query)) return null;
      return { name: tool, args: { ...args, query: data.query, ...(edit.source ? { sources: [edit.source] } : {}) } };
    default: return null;
  }
}

function corresponds(view, args, source) {
  if (!view) return false;
  const { data, tool } = view;
  if (tool === names.verify) return data.source === args.source && data.product_id_or_url === args.product_id_or_url
    && data.price_verification.expected_price_rub === (args.expected_price_rub ?? null);
  if (source && (data.sources_queried.length !== 1 || data.sources_queried[0] !== source
      || data.offers?.some(row => row.source !== source)
      || data.items?.some(row => row.best_offer && row.best_offer.source !== source)
      || data.single_store_totals?.some(row => row.source !== source))) return false;
  if (tool === names.prices) return data.query === args.query;
  return view.plan.length === args.items.length && data.items.every(({ best_offer }, index) => {
    if (!best_offer) return true; // explicitly unpriced, not a successful substitute
    const { quantity, unit } = args.items[index];
    return best_offer.purchase?.requested_quantity === quantity && best_offer.purchase.unit === unit;
  });
}
// END_BLOCK_EDITS

// START_BLOCK_REGISTRY
// A canonical MCP value is not authorization to reveal data a post-execute policy filtered from its text.
// Require the same projected evidence on both surfaces. Never parse an arbitrary program’s inspect output.
function visibleResult(name, result, args, lentaStore) {
  const content = result?.content;
  if (result?.isError !== false || content?.length !== 1 || content[0]?.type !== "text") return null;
  const payload = parse(content[0].text);
  const structured = result.value?.structuredContent;
  // A region can serve several Lenta branches. Compare the actual quote before projection drops
  // store_id; this evidence is neither a request argument nor a new field in a saved receipt.
  if (lentaStore && ![payload, structured].every(raw => {
    const branch = raw?.card?.store_id;
    return (Number.isSafeInteger(branch) || typeof branch === "string")
      && /^[1-9][0-9]{0,11}$/u.test(lentaStore) && String(branch) === lentaStore;
  })) return null;
  const visible = project(name, payload, args);
  if (!visible) return null;
  const canonical = project(name, structured, args);
  return JSON.stringify(visible) === JSON.stringify(canonical) ? canonical : null;
}

async function dispatch(tools, { agent, signal }, call) {
  const { name, id } = call;
  const raw = JSON.stringify(call.args);
  if (!bounded(raw, maxInput) || !Object.values(names).includes(name) || raw.includes('"__proto__":')) return null;
  const native = tools.get(name, agent);
  if (!native && (!tools.get("run_code", agent) || !tools.getRegistration(name, agent))) return null;
  // PTC-only roots reject a direct binding. The sole program is a fixed wire name and one JSON literal,
  // never a command string, seller prompt, inspect() output, policy override or a registry bypass.
  const input = native ? raw : JSON.stringify({
    code: `await tools.${name}(${raw})`, description: "Request an updated read-only marketplace quote",
  });
  const { results } = await tools.execute({ agent, signal, calls: [{
    type: "tool-call", id, name: native ? name : "run_code", arguments: input,
  }] });
  const settled = results[0];
  if (signal.aborted || settled?.callId !== id || settled.result.isError !== false) return null;
  return native ? visibleResult(name, settled.result, call.args, call.lentaStore) : call.nested;
}

export function apply(ctx) {
  // Authorization belongs to DSH. This bounded, weakly owned index only keeps form edits tied to live
  // Agent inputs. Historical cards remain readable; an expired reference cannot replay another session’s call.
  const byAgent = new WeakMap();
  const pending = new WeakMap();
  function remember(agent, key, view, args) {
    let recent = byAgent.get(agent);
    if (!recent) byAgent.set(agent, recent = new Map());
    recent.set(key, { view, args });
    if (recent.size > 16) recent.delete(recent.keys().next().value);
  }

  ctx.on("tools/result", (exec, result) => {
    if (!exec.agent || !Object.values(names).includes(exec.name)) return;
    const current = pending.get(exec.agent);
    if (current && current.id === exec.rootCallId) {
      if (current.name === exec.name && !result.isError && exec.callId !== current.id
          && JSON.stringify(exec.arguments) === JSON.stringify(current.args)) {
        current.nested = visibleResult(exec.name, result, current.args, current.lentaStore);
      }
      return;
    }
    const key = `call:${exec.callId}`;
    byAgent.get(exec.agent)?.delete(key);
    if (result.isError || !supported(exec.name, exec.arguments)) return;
    const view = visibleResult(exec.name, result, exec.arguments);
    if (view) remember(exec.agent, key, view, exec.arguments);
  });

  ctx.commands.register({
    name: command, recordInput: false,
    description: "Update or verify a marketplace quote using its shopping controls. No orders.",
    async handler(invocation) {
      const { agent, commandId, signal, rawInput } = invocation;
      if (!agent || signal.aborted || pending.has(agent)) return rejected();
      const edit = parse(rawInput, maxInput);
      const snapshot = edit?.v === 1 && byAgent.get(agent)?.get(edit.from);
      if (!snapshot) return error("Shopping controls expired. Request a new comparison in this session.");
      try {
        const request = requestFor(snapshot, edit);
        if (!request?.args) return error("Invalid selection or paused source. No request was made.");
        const call = { ...request, id: `shopping:${commandId}` };
        pending.set(agent, call);
        const view = await dispatch(ctx.tools, invocation, call);
        if (!corresponds(view, call.args, edit.source)) return rejected();
        // A merchandise-only response cannot replace a previously selected checkout after an edit.
        if (call.name === names.basket && snapshot.view.data.checkout && !view.data.checkout) return rejected();
        if (view.tool !== names.verify) remember(agent, `command:${commandId}`, view, call.args);
        return { kind: "success", text: JSON.stringify(view) };
      } catch {
        // Tool errors can contain transport URLs or private diagnostics. Do not echo them into command history.
        return rejected();
      } finally { pending.delete(agent); }
    },
  });
}
// END_BLOCK_REGISTRY
