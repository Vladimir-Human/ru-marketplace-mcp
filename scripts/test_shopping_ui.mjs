/**
 * START_MODULE_CONTRACT
 * PURPOSE: Exercise the DSH shopping registration, v1 data boundary and scoped action/replay route.
 * SCOPE: No real profile or storefront. Default: pure domain cases and small Host/Client seams. --installed:
 *        also boot installed Cordis and React against memory-only fixtures with the locked project jsdom.
 * DEPENDS: Node built-ins; optional installed DSH public exports and jsdom; dsh-native/shopping.
 * LINKS: M-DSH-SHOPPING; R-DSH-SHOPPING; R-COMPARE-BASKET.request; R-INPUT-TRUST; R-NO-FABRICATION.
 *        R-COMPARE-LANDED-DUTY.aliexpress; R-COMPARE-LANDED-DUTY.ozon.
 *        R-COMPARE-CHECKOUT.delivery; R-GROCERY-LOCATION.evidence; R-YANDEX-PRICE-ROLE.
 * KEYWORDS: Wildberries, legacy receipts, tier replacement, currency, branch, import duty.
 * END_MODULE_CONTRACT
 * START_MODULE_MAP
 * projectionCases: Quotes, variant evidence, stock, partial results, old messages and untrusted strings.
 * receiptEvidence: Collect item and whole-quote text on initial display and replay without a DOM.
 * recheck: Return the actual Host card request and its visible command receipt.
 * hostCases: Tool permissions, action scope, replay, denial, failure and stale or concurrent commands.
 * catalogChecks: Capture compare_verify_offer requests for the catalog’s selected rows.
 * fromMcp: Consume real FastMCP responses passed by pytest and send the edited request back to that client.
 * installed: Exercise the actual DSH tool/command services and shipped React renderer without activating a profile.
 * END_MODULE_MAP
 */
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { join } from "node:path";
import { pathToFileURL } from "node:url";

const pkg = "ru-marketplace-mcp-dsh-native";
const command = "rumarket-shopping";
const names = ["compare_prices", "compare_basket", "compare_verify_offer"];
const [prices, basket, verify] = names.map(name => `mcp__rumarket__${name}`);
const { default: ui } = await import("../dsh-native/shopping/client.cjs");
const bundle = await import("../dsh-native/shopping/index.js");
const { readTool, readCommand } = ui;

// START_BLOCK_DOMAIN
const milk = {
  source: "metro", product_id: "milk-a", store_key: "10", title: "Молоко 950 мл", brand: "Луга",
  price_rub: 111, unit_price_rub: 116.84, unit_price_unit: "l", package_quantity: 0.95,
  image_url: "https://cdn.metro-cc.ru/ru/ru_pim_561457001001_01.png",
  url: "https://online.metro-cc.ru/products/milk-a", in_stock: null,
  identity: { model: "Fresh", variant_attributes: { size: "M", notes: "not an attribute" } },
};
const pear = { ...milk, source: "lenta", product_id: "fruit", store_key: "20", title: "Груши", price_rub: 201 };
const cheese = { ...milk, product_id: "cheese", title: "Сыр", in_stock: false, price_rub: null };
const offers = {
  query: "молоко", complete: false, sources_queried: ["metro", "wildberries", "lenta", "yandex_market"],
  offers: [
    { source: "wildberries", product_id: "7", title: "Молоко", price_kind: "wallet", price_native: 89,
      currency: "rub", in_stock: true, price_rub: null },
    { ...milk, variant_id: "small", price_rub: 91 },
    { ...milk, variant_id: "large" },
    { source: "yandex_market", product_id: "95", variant_id: "134", title: "Молоко Плюс",
      price_rub: 120, price_with_subscription_rub: 99.5, in_stock: false },
  ],
  source_outcomes: [{ source: "metro", observed_at: "2026-12-01T20:15:30Z", status: "ok" },
    { source: "lenta", status: "timeout", detail: "private diagnostic" }],
};
offers.cheapest = offers.offers[1];
offers.cheapest_comparable = offers.offers[2];
const plan = { items: [
  { query: "молоко", quantity: 2, unit: "package", required_attributes: { fat: "3.2%" } },
  { query: "груши", quantity: 0.5, unit: "kg", allow_substitutes: false },
  { query: "сыр", quantity: 1, unit: "package" },
], sources: ["metro", "lenta"], use_online_tiers: true };
const quote = {
  items: [
    { query: "молоко", best_offer: { ...milk, purchase: { unit: "package", basis: "pack", sale_units: 2,
      requested_quantity: 2, purchased_quantity: 2, surplus: 0, line_total_rub: 193, regular_total_rub: 222,
      applied_min_qty: 2, available_sale_units: 7, estimated: false } } },
    { query: "груши", best_offer: { ...pear, purchase: { unit: "kg", basis: "weight_step", sale_units: 3,
      requested_quantity: 0.5, purchased_quantity: 0.6, surplus: 0.1, line_total_rub: 125, estimated: true } } },
    { query: "сыр", best_offer: null, sources_failed: ["lenta"] },
  ],
  sources_queried: plan.sources, complete: false, split_complete: false, split_missing_items: ["сыр"],
  single_store_totals: [{ source: "metro", store_key: "10", complete_coverage: false, total_rub: 193,
    item_offers: { молоко: milk }, matched_items: ["молоко"], missing_items: ["груши", "сыр"] }],
  split_basket_total_rub: 318, split_savings_rub: null, best_single_store: null, best_single_store_total_rub: null,
};
const edit = { v: 1, from: "call:initial", action: "recalculate", source: "metro", lines: [
  { index: 0, query: "молоко отборное", quantity: 3 }, { index: 1, query: "груши", quantity: 0.5 },
] };
const updated = { ...quote, items: [
  { query: "молоко отборное", best_offer: { ...milk, purchase: { ...quote.items[0].best_offer.purchase,
      requested_quantity: 3, sale_units: 3, purchased_quantity: 3, line_total_rub: 284 } } },
  { query: "груши", best_offer: { ...milk, product_id: "fruit", title: "Груши",
    purchase: { ...quote.items[1].best_offer.purchase, line_total_rub: 139 } } },
], complete: true, split_complete: true, split_missing_items: [], sources_queried: ["metro"],
  split_basket_total_rub: 423, split_savings_rub: 0, best_single_store_total_rub: 423, best_single_store: "metro",
  single_store_totals: [{ source: "metro", store_key: "10", total_rub: 423, complete_coverage: true }] };

function toolProps(name, data, args = {}, callId = "initial") {
  const text = typeof data === "string" ? data : JSON.stringify(data);
  return { sessionId: "isolated", callId, toolName: name, phase: "result", block: {
    name, callId, kind: "tool-result", isError: false, content: [{ type: "text", text }],
    call: { name, argsRaw: JSON.stringify(args) },
  } };
}
function view(name, raw, args) { return readTool(toolProps(name, raw, args)); }
function projectionCases() {
  const rows = view(prices, offers);
  assert.equal(rows.v, 1);
  assert.equal(rows.data.complete, false);
  assert.equal(ui.winner(rows.data), 2); // not cheapest, same product id, different SKU
  assert.equal(rows.data.offers[0].price_rub, null);
  assert.equal(rows.data.offers[0].price_native, 89);
  assert.equal(rows.data.offers[0].price_kind, "wallet");
  assert.equal(rows.data.offers[2].in_stock, null);
  assert.equal(rows.data.offers[2].unit_price_rub, 116.84);
  assert.equal(rows.data.offers[2].observed_at, "2026-12-01T20:15:30Z");
  assert.equal(rows.data.offers[3].price_with_subscription_rub, 99.5);
  assert.equal(rows.data.offers[3].in_stock, false);
  assert.doesNotMatch(JSON.stringify(rows), /private diagnostic|not an attribute/);
  for (const bad of [null, false, 0, -1, "90"]) {
    const invalid = { ...milk, price_rub: bad };
    const data = view(prices, { ...offers, offers: [invalid], cheapest_comparable: invalid }).data;
    assert.equal(data.offers[0].price_rub, null);
    assert.equal(ui.winner(data), -1);
  }
  assert.equal(ui.winner(view(prices, { ...offers, cheapest_comparable: offers.offers[3] }).data), -1);
  assert.equal(ui.winner(view(prices, { ...offers, cheapest_comparable: null }).data), -1);
  const partial = view(basket, quote, plan);
  assert.equal(partial.data.split_complete, false);
  assert.equal(partial.data.split_basket_total_rub, 318);
  assert.equal(partial.data.items[2].best_offer, null);
  assert.equal(partial.data.delivery, null);
  assert.equal(partial.data.items[0].best_offer.purchase.line_total_rub, 193);
  assert.equal(partial.data.items[1].best_offer.purchase.estimated, true);
  assert.equal(partial.data.single_store_totals[0].store_key, "10");
  assert.equal(partial.data.split_savings_rub, null);
  const check = view(verify, { source: "metro", product_id_or_url: "milk-a", card: milk,
    price_verification: { matches: null, price_kind: "wallet", observed_price_rub: null, expected_price_rub: 111 },
    identity_verification: { match: { status: "likely" } } });
  assert.equal(check.data.price_verification.matches, null);
  assert.equal(check.data.identity_verification.match.status, "likely");
  const wallet = view(verify, { source: "wildberries", product_id_or_url: "7",
    card: { items: [{ nm_id: 8, title: "Unrelated", price_rub: 1 },
      { nm_id: 7, title: "Молоко", price_rub: 89, price_kind: "wallet" }] },
    price_verification: { price_kind: "wallet", matches: null, observed_price_rub: null, expected_price_rub: 111 } });
  assert.equal(wallet.data.card.price_rub, null);
  assert.equal(wallet.data.card.price_native, 89);
  assert.equal(wallet.data.card.price_kind, "wallet");
  assert.equal(wallet.data.card.currency, "rub");
  assert.doesNotMatch(JSON.stringify(wallet), /Unrelated/);
  assert.deepEqual(readCommand(JSON.stringify(wallet)), wallet);
  const malformed = view(verify, { source: "wildberries", product_id_or_url: "7",
    card: { items: [{ nm_id: { toString: "7" }, title: "Other", price_rub: 10 }] } });
  assert.equal(malformed.data.card.price_rub, null);
  assert.equal(malformed.data.card.title, "");
  assert.equal(view(prices, "plain old Markdown"), null);
  assert.equal(view(prices, { ...offers, schema_version: 9 }), null);
  assert.equal(view("mcp__other__compare_prices", offers), null);
  assert.equal(view(basket, { ...quote, items: Array(16).fill(quote.items[0]) }), null);
  assert.equal(view(prices, { ...offers, extra: "x".repeat(140000) }), null);
  assert.equal(readCommand(JSON.stringify({ ...rows, v: 2 })), null);
  assert.equal(readCommand("not JSON"), null);
  const broken = toolProps(prices, offers);
  broken.block.isError = true;
  assert.equal(readTool(broken), null);
}

function quoteEvidenceCases() {
  const group = { source: "metro", store_key: "10", lines: [1, 2], method: "delivery",
    goods_rub: 423, fee_rub: 0, service_fee_rub: 15, small_order_fee_rub: 0, other_fee_rub: 2,
    total_rub: 440, provenance: "manual", subscription: "private", time_slot: "private" };
  const scenario = { groups: [group], goods_rub: 423, extra_rub: 17, total_rub: 440 };
  const delivery = { complete: false, recommendation: null, gaps: ["unknown_fee"], plans: [scenario],
    unpriced: { ...scenario, total_rub: null, groups: [{ ...group, fee_rub: null, total_rub: null }] } };
  const report = view(basket, { ...updated, checkout: { delivery }, address: "private" }).data.delivery;
  assert.equal(report.complete, false);
  assert.equal(report.plans[0].total_rub, 440);
  assert.equal(report.plans[0].groups[0].fee_rub, 0);
  assert.equal(report.plans[0].groups[0].service_fee_rub, 15);
  assert.equal(report.plans[0].groups[0].min_order_rub, null);
  assert.equal(report.unpriced.total_rub, null);
  assert.doesNotMatch(JSON.stringify(report), /private/);
  const stale = { ...milk, in_stock: true, freshness: { status: "expired", price_status: "stale",
    card_in_stock: false, verification_status: "verification_mismatch", cache_hit: true,
    fetched_at: "2026-12-01T18:00:00+03:00", warnings: ["private"] } };
  const result = view(prices, { ...offers, offers: [stale], cheapest_comparable: stale }).data;
  assert.equal(ui.winner(result), -1);
  assert.equal(result.offers[0].freshness.card_in_stock, false);
  assert.equal(result.offers[0].freshness.fetched_at, stale.freshness.fetched_at);
  assert.doesNotMatch(JSON.stringify(result), /private/);
}

function privateCases() {
  for (const link of ["javascript:alert(1)", "http://127.0.0.1/file", "data:text/html,hi",
    "https://online.metro-cc.ru.bad.invalid/products/milk-a", "https://online.metro-cc.ru:8080/products/milk-a",
    "https://alice@online.metro-cc.ru/products/milk-a", "https://online.metro-cc.ru/products/x?token=private",
    "https://online.metro-cc.ru/products/%2F..", "https://cdn.metro-cc.ru/ru/private.png?X-Signature=secret",
    "https://cdn.metro-cc.ru/x.svg", "https://cdn.metro-cc.ru/ru/milk.png#private"]) {
    const poisoned = { ...milk, title: "Authorization: Bearer private", brand: "alice@example.com",
      url: link, image_url: link, phone: "+7 (000) 000-00-00", token: "secret", address: "private",
      identity: { variant_attributes: { color: "alice@example.com" } },
    };
    const safe = view(prices, { ...offers, offers: [poisoned], cheapest_comparable: null });
    assert.equal(safe.data.offers[0].url, "");
    assert.equal(safe.data.offers[0].image_url, "");
    assert.doesNotMatch(JSON.stringify(safe), /secret|private|example[.]com|Bearer|000-00-00/);
  }
}
// END_BLOCK_DOMAIN

// START_BLOCK_ADAPTER
function canonical(data) {
  const content = [{ type: "text", text: JSON.stringify(data) }];
  return { isError: false, value: { content, structuredContent: data }, content };
}

// DSH-free CI port: capture registration, route a scoped ToolBatch and emit its final result.
// No tools are run by name outside that batch, including in the PTC branch.
function harness(response = updated, ptc = false) {
  const agent = {};
  const events = new Map();
  const calls = [];
  const controller = new AbortController();
  let definition;
  const registry = new Set([prices, basket, verify]);
  const emit = (name, args, data, callId = "initial", subject = agent) => events.get("tools/result")(
    { name, arguments: args, callId, rootCallId: callId, agent: subject }, canonical(data));
  const ctx = {
    on(event, handler) { events.set(event, handler); },
    commands: { register(value) { assert.ok(!definition); definition = value; } },
    tools: {
      get(name, scope) {
        assert.equal(scope, agent);
        if (ptc ? name === "run_code" : registry.has(name)) return { name };
      },
      getRegistration(name, scope) { assert.equal(scope, agent); if (registry.has(name)) return { name }; },
      async execute(batch) {
        assert.equal(batch.agent, agent);
        assert.equal(batch.signal.aborted, false);
        assert.equal(batch.log, undefined);
        assert.equal(batch.calls.length, 1);
        const [{ type, name, id, arguments: raw }] = batch.calls;
        assert.equal(type, "tool-call");
        const args = JSON.parse(raw);
        calls.push({ name, args });
        const answer = typeof response === "function" ? await response(calls.at(-1)) : canonical(response);
        if (ptc) {
          assert.equal(name, "run_code");
          const match = /^await tools[.](mcp__rumarket__compare_basket)[(](.*)[)];?$/u.exec(args.code);
          assert.ok(match); // inspect one literal invocation; never evaluate generated programs
          events.get("tools/result")({ agent, rootCallId: id, callId: `${id}:ptc:0`, name: match[1],
            arguments: JSON.parse(match[2]) }, answer);
          return { results: [{ callId: id, result: canonical({}) }] };
        }
        assert.ok(registry.has(name));
        events.get("tools/result")({ agent, callId: id, rootCallId: id, name, arguments: args }, answer);
        return { results: [{ callId: id, result: answer }] };
      },
    },
  };
  bundle.apply(ctx);
  assert.equal(definition.name, command);
  assert.equal(definition.recordInput, false);
  function run(body, subject = agent, id = "cmd-1") {
    return definition.handler({ agent: subject, commandId: id, signal: controller.signal,
      rawInput: " " + (typeof body === "string" ? body : JSON.stringify(body)) });
  }
  return { agent, emit, calls, run, registry, controller };
}

// Feed the Host a comparison and return the actual card requests for the in-process MCP verifier.
async function catalogChecks(raw) {
  const host = harness(() => ({ isError: true, content: [] }));
  host.emit(prices, { query: raw.query }, raw);
  for (const index of raw.offers.keys()) {
    await host.run({ v: 1, from: "call:initial", action: "verify", index }, host.agent, `check-${index}`);
  }
  assert.equal(host.calls.length, raw.offers.length);
  return host.calls.map(({ name, args }) => {
    assert.equal(name, verify);
    return args;
  });
}

async function hostCases() {
  const original = JSON.stringify(quote);
  const trial = harness();
  trial.emit(basket, plan, quote);
  assert.equal((await trial.run(edit, {})).kind, "error"); // another session cannot reuse this id
  const line = edit.lines[0];
  for (const invalid of ["{", " ".repeat(50000), { ...edit, v: 2 }, { ...edit, from: "call:stale" },
    { ...edit, source: "other" }, { ...edit, action: "order" }, { ...edit, tool: "mcp__other__buy" },
    { ...edit, lines: [line] }, { ...edit, lines: [line, line] },
    ...[0, -1, 0.5, false, 1000001, "3"].map(quantity => ({ ...edit, lines: [{ ...line, quantity }, edit.lines[1]] })),
    { ...edit, lines: [{ ...line, query: "https://example.com/private" }, edit.lines[1]] },
    { ...edit, lines: [{ ...line, price_rub: 1 }, edit.lines[1]] },
  ]) assert.equal((await trial.run(invalid)).kind, "error");
  assert.equal(trial.calls.length, 0);
  const result = await trial.run(edit);
  assert.equal(result.kind, "success");
  assert.equal(trial.calls.length, 1);
  const expected = { name: basket, args: { ...plan, sources: ["metro"],
    items: [{ ...plan.items[0], query: "молоко отборное", quantity: 3 }, plan.items[1]] } };
  assert.deepEqual(trial.calls[0], expected);
  assert.equal(readCommand(result.text).data.split_basket_total_rub, 423);
  assert.equal(readCommand(result.text).data.split_savings_rub, 0);
  assert.equal(JSON.stringify(quote), original);
  const next = await trial.run({ ...edit, from: "command:cmd-1" }, trial.agent, "cmd-2");
  assert.equal(next.kind, "success");
  const noTool = harness();
  noTool.emit(basket, plan, quote);
  noTool.registry.delete(basket);
  assert.equal((await noTool.run(edit)).kind, "error");
  assert.equal(noTool.calls.length, 0);
  const denied = harness(() => ({ isError: true, error: { message: "Authorization: private" }, content: [] }));
  denied.emit(basket, plan, quote);
  const failure = await denied.run(edit);
  assert.equal(failure.kind, "error");
  assert.doesNotMatch(failure.text, /private|318|423/);
  assert.equal(denied.calls.length, 1);
  const mismatch = harness(quote);
  mismatch.emit(basket, plan, quote);
  assert.equal((await mismatch.run(edit)).kind, "error"); // stale or unrelated quote
  const interrupted = harness();
  interrupted.emit(basket, plan, quote);
  interrupted.controller.abort();
  assert.equal((await interrupted.run(edit)).kind, "error");
  assert.equal(interrupted.calls.length, 0);
  const ptc = harness(updated, true);
  ptc.emit(basket, plan, quote);
  assert.equal(readCommand((await ptc.run(edit)).text).data.split_basket_total_rub, 423);
  assert.deepEqual(JSON.parse(ptc.calls[0].args.code.match(/[(](.*)[)]/u)[1]), expected.args);
  let resume;
  const concurrent = harness(() => new Promise(resolve => { resume = resolve; }));
  concurrent.emit(basket, plan, quote);
  const pending = concurrent.run(edit);
  assert.equal((await concurrent.run(edit)).kind, "error");
  assert.equal(concurrent.calls.length, 1);
  resume(canonical(updated));
  assert.equal((await pending).kind, "success");
}

async function followUpCases() {
  const picker = harness(offers);
  picker.emit(basket, plan, quote);
  const base = { v: 1, from: "call:initial" };
  assert.equal((await picker.run({ ...base, action: "alternatives", index: 0 })).kind, "success");
  assert.deepEqual(picker.calls[0], { name: prices, args: { query: "молоко", sources: plan.sources } });
  const byStore = harness({ ...offers, sources_queried: ["metro"], offers: [milk] });
  byStore.emit(prices, { query: "молоко", sources: plan.sources }, offers);
  assert.equal((await byStore.run({ ...base, action: "compare", source: "metro" })).kind, "success");
  assert.deepEqual(byStore.calls[0], { name: prices, args: { query: "молоко", sources: ["metro"] } });
  const check = harness({ source: "yandex_market", product_id_or_url: "95", card: { title: "Молоко" },
    price_verification: { matches: false, observed_price_rub: 127, expected_price_rub: 120 } });
  check.emit(prices, { query: "молоко" }, offers);
  const result = await check.run({ ...base, action: "verify", index: 3 });
  assert.equal(result.kind, "success");
  assert.deepEqual(check.calls[0], { name: verify, args: { source: "yandex_market", product_id_or_url: "95",
    expected_price_rub: 120, expected_variant_id: "134" } });
  assert.equal(readCommand(result.text).data.price_verification.matches, false);
  const url = "https://dixy.ru/product/moloko-950/";
  const local = harness({ source: "metro", product_id_or_url: "milk-a", card: milk,
    price_verification: { matches: true, observed_price_rub: 111, expected_price_rub: 111 } });
  const location = { stores: { metro: "10" } };
  local.emit(prices, { query: "молоко", options: { location, checkout: { profile: {} } } }, offers);
  assert.equal((await local.run({ ...base, action: "verify", index: 2 })).kind, "success");
  assert.deepEqual(local.calls[0].args.location, location);
  assert.ok(!Object.hasOwn(local.calls[0].args, "checkout"));
  const slug = harness({ source: "dixy", product_id_or_url: url, card: { title: "Молоко" } });
  slug.emit(prices, { query: "молоко" }, { ...offers, sources_queried: ["dixy"],
    offers: [{ source: "dixy", product_id: "23", url, title: "Молоко" }] });
  assert.equal((await slug.run({ ...base, action: "verify", index: 0 })).kind, "success");
  assert.equal(slug.calls[0].args.product_id_or_url, url);
  const raw = harness(offers);
  raw.emit(prices, {}, { ...offers, source_outcomes: [{ source: "metro", requires_user_action: true }] });
  assert.equal((await raw.run({ ...base, action: "verify", index: 2 })).kind, "error");
  assert.equal(raw.calls.length, 0);
}

async function scopeAndReplayCases() {
  const options = { location: { code: "R1" }, checkout: { rates: [], subscriptions: ["private"] } };
  const preserve = harness(updated);
  preserve.emit(basket, { ...plan, options }, quote);
  const answer = await preserve.run(edit);
  assert.equal(answer.kind, "success");
  assert.deepEqual(preserve.calls[0].args.options, options);
  assert.doesNotMatch(answer.text, /private|location|subscriptions/);
  const wrongStore = harness({ ...updated, sources_queried: ["lenta"] });
  wrongStore.emit(basket, plan, quote);
  assert.equal((await wrongStore.run(edit)).kind, "error");
  const retry = harness(updated);
  retry.emit(basket, plan, { ...quote, warnings: ["source_paused: metro requires verification"] });
  assert.equal((await retry.run(edit)).kind, "error");
  assert.equal(retry.calls.length, 0);
  const unsafe = harness(updated);
  unsafe.emit(basket, { ...plan, callback_url: "https://example.invalid/private" }, quote);
  assert.equal((await unsafe.run(edit)).kind, "error");
  assert.deepEqual(unsafe.calls, []);
  // A policy that removes the content must not be undone using a still-present execution-local value.
  const filtered = harness(() => ({ ...canonical(updated), content: [{ type: "text", text: "redacted" }] }));
  filtered.emit(basket, plan, quote);
  assert.equal((await filtered.run(edit)).kind, "error");
  const wrong = { ...milk, currency: "invalid", price_kind: { value: "wallet" } };
  const row = view(prices, { ...offers, offers: [wrong], cheapest_comparable: wrong }).data;
  assert.equal(row.offers[0].price_rub, null);
  assert.equal(ui.winner(row), -1);
  const lookup = harness(offers);
  const policy = { require_fresh: true };
  lookup.emit(basket, { ...plan, options: { ...options, freshness: policy } }, quote);
  assert.equal((await lookup.run({ v: 1, from: "call:initial", action: "alternatives", index: 0 })).kind, "success");
  assert.deepEqual(lookup.calls[0].args.options, { location: options.location, freshness: policy });
  // Unknown failures and ambiguous claims must not appear as confirmed or winner.
  const unsupported = view(prices, { ...offers, offers: [milk, milk], cheapest_comparable: milk });
  assert.equal(ui.winner(unsupported.data), -1);
  assert.equal(view(verify, { source: "wildberries", card: { items: [] }, product_id_or_url: "1",
    price_verification: { matches: true, observed_price_rub: null, expected_price_rub: 111 } }).data.price_verification.matches, null);
}

async function fromMcp(input, requestOnly) {
  const { text, plan, updated } = input;
  const initial = JSON.parse(text);
  const old = view(basket, text, plan);
  assert.equal(old.data.split_basket_total_rub, initial.split_basket_total_rub);
  const host = harness(requestOnly ? () => ({ isError: true, content: [] }) : updated);
  host.emit(basket, plan, initial);
  const lines = plan.items.map(({ query, quantity }, index) => ({ index, query, quantity }));
  lines[0].quantity = 2;
  const answer = await host.run({ v: 1, action: "recalculate", from: "call:initial", lines });
  assert.equal(host.calls.length, 1);
  if (requestOnly) return host.calls[0];
  assert.equal(answer.kind, "success");
  const fresh = readCommand(answer.text).data;
  const product = view(prices, input.prices).data.offers[0];
  return { total: fresh.split_basket_total_rub, purchase: fresh.items[0].best_offer.purchase,
    legacy: view(basket, input.legacy).data.split_basket_total_rub,
    price: product.price_rub, photo: product.image_url, link: product.url };
}
// END_BLOCK_ADAPTER

// START_BLOCK_INSTALLED
function clientBoot(plugin, execute = () => { throw Error("unsolicited command"); }) {
  const entries = new Map();
  const dictionaries = {};
  plugin.apply({
    effect: setup => setup(),
    locale: { register(ns, dictionary) { dictionaries[ns] = dictionary; return () => {}; } },
    slots: {
      inject(name, setup) { return setup(); },
      register(opts, render) {
        assert.equal(opts.name, opts.key === command ? "conversation.chat.commandview" : "tool.call.toolview");
        assert.ok(!entries.has(opts.key));
        entries.set(opts.key, { opts, render });
        return () => entries.delete(opts.key);
      },
    },
    remote: { commands: { execute } },
  });
  assert.deepEqual([...entries.keys()].sort(), [prices, basket, verify, command].sort());
  return (key, props, locale = "en") => {
    const { opts, render } = entries.get(key);
    const dict = dictionaries[opts.locale];
    assert.deepEqual(Object.keys(dict.en).sort(), Object.keys(dict.ru).sort());
    return [render, { ...props, sessionId: "isolated", useAccess: endpoint => endpoint === "commands/execute",
      t: id => dict[locale][id], ...opts.inject?.("isolated") }];
  };
}

// The fake program runtime only decodes the literal arguments. Real DSH supplies the SDK binding,
// guard/policy pipeline and nested dispatch correlation. Do not execute arbitrary code or start a REPL.
const literalRuntime = {
  language: "typescript", retainsState: false, resolve: spec => ({ ...spec, timeoutMs: 60000 }), release() {},
  async run({ program, bindings }) {
    const literal = /^await tools[.](mcp__rumarket__compare_basket)[(](.*)[)];?$/u.exec(program);
    assert.ok(literal);
    await bindings[0].functions[literal[1]](JSON.parse(literal[2]));
    return { output: [] };
  },
};

async function installedRegistry(load, ptc) {
  const { Context } = await load("@deepseek-ai/cordis");
  const root = new Context();
  const { Session } = await load("@deepseek-ai/dsh-session-store");
  const signal = new AbortController().signal;
  let data;
  try {
    // Detached array-backed Session: no persistence backend, profile, live Agent or transport.
    await root.plugin((await load("@deepseek-ai/dsh-session-data-persisted")).default);
    assert.equal(root.get("sessionPersistence"), undefined);
    data = await root.sessionData.create("isolated");
    const agent = { ctx: root, session: Session.fromData(data, { mode: "create" }) };
    root.provide("systemPrompt", { tools() {} }); // no model step
    root.provide("workingDirectory", { ensure: () => process.cwd() });
    await root.plugin((await load("@deepseek-ai/dsh-tools")).default);
    await root.plugin((await load("@deepseek-ai/dsh-commands")).default);
    if (ptc) {
      const { PtcToolRegistry } = await load("@deepseek-ai/dsh-tool-registry-ptc");
      root.tools.setRoot(new PtcToolRegistry(root, { name: "run_code", runtime: literalRuntime }));
    } else await root.plugin(await load("@deepseek-ai/dsh-tool-registry-native"));
    const received = [];
    const { createMcpToolDefinition } = await load("@deepseek-ai/dsh-mcp-client");
    root.tools.register(createMcpToolDefinition(root, {
      name: basket, rawName: "compare_basket", description: "Read a test basket",
      inputSchema: { type: "object", properties: {}, additionalProperties: true },
      async call(args, exec) {
        assert.equal(exec.agent, agent);
        received.push(args);
        return canonical(received.length === 1 ? quote : updated).value;
      },
    }));
    const installed = root.plugin(bundle);
    await installed;
    assert.ok(root.commands.find(agent, command));
    const first = await root.tools.execute({ agent, signal, calls: [{ type: "tool-call", id: "initial",
      name: ptc ? "run_code" : basket, arguments: JSON.stringify(ptc
        ? { code: `await tools.${basket}(${JSON.stringify(plan)})`, description: "Read an isolated grocery test fixture" }
        : plan) }] });
    assert.equal(first.results[0].result.isError, false, JSON.stringify(first.results[0].result.error));
    let log = await agent.session.readEvents();
    const durable = ptc ? log.find(row => row.type === "tool/ptc-dispatch").data : first.results[0].result;
    assert.deepEqual(JSON.parse(durable.content[0].text), quote);
    const initialId = ptc ? log.find(row => row.type === "tool/ptc-dispatch").data.subCallId : "initial";
    const line = `/${command} ${JSON.stringify({ ...edit, from: `call:${initialId}` })}`;
    const run = () => root.commands.execute(agent, line, [], signal);
    const remove = root.tools.guard(exec => exec.name === basket ? "denied by fixture" : undefined);
    assert.equal((await run()).result.kind, "error");
    assert.equal(received.length, 1);
    remove();
    const next = await run();
    assert.equal(next.result.kind, "success", next.result.text);
    assert.equal(readCommand(next.result.text).data.split_basket_total_rub, 423);
    assert.equal(received[1].items[0].quantity, 3);
    log = await agent.session.readEvents();
    assert.ok(log.some(({ type, data }) => type === "command/done" && data.kind === "success"));
    assert.ok(log.every(({ type, data }) => type !== "command/run" || !("args" in data)));
    await installed.dispose();
    assert.equal(root.commands.find(agent, command), undefined);
  } finally {
    await data?.close();
    await root.fiber.dispose();
  }
}

// The parent tree, Session selectors and RPC boundary are fixtures; DSH owns cell validation and disposal.
function exerciseSlots(plugin, SlotCore) {
  const slots = new SlotCore();
  const keyed = { scope: "session", kind: "keyed" };
  const release = slots.register({ name: "root", children: {
    "tool.call.toolview": keyed, "conversation.chat.commandview": keyed,
  } }, () => null);
  const unmount = [];
  plugin.apply({
    locale: { register: () => () => {} }, effect: setup => unmount.push(setup()),
    slots: { register: slots.register.bind(slots), inject: (_, setup) => unmount.push(setup()) },
  });
  assert.deepEqual(slots.entriesOfSlot("tool.call.toolview").map(r => r.options.key).sort(), [prices, basket, verify].sort());
  assert.deepEqual(slots.entriesOfSlot("conversation.chat.commandview").map(r => r.options.key), [command]);
  for (const dispose of unmount.reverse()) dispose();
  assert.equal(slots.entriesOfSlot("tool.call.toolview").length, 0);
  assert.equal(slots.entriesOfSlot("conversation.chat.commandview").length, 0);
  release();
}

async function installed() {
  assert.ok(process.env.DSH_INSTALL_DIR, "--installed requires the installed DSH package directory");
  const local = createRequire(join(process.env.DSH_INSTALL_DIR, "package.json"));
  const load = name => import(pathToFileURL(local.resolve(name)).href);
  await installedRegistry(load, false);
  await installedRegistry(load, true);
  const { JSDOM } = await import("jsdom");
  const dom = new JSDOM("<main></main>"); // no external resources or navigation
  globalThis.window = dom.window;
  globalThis.document = dom.window.document;
  const table = new Map();
  const cache = new Map();
  window.__ModuleLoader__ = { load(row) {
    table.set(row.chunk ? `./${row.chunk}` : row.id, row.factory);
    for (const [name, provide] of Object.entries(row.provides ?? {})) table.set(name, provide);
  } };
  function consume(id) {
    if (!cache.has(id)) cache.set(id, table.get(id)(consume));
    return cache.get(id);
  }
  const entry = pathToFileURL(local.resolve("@deepseek-ai/dsh-client-ui-react/client"));
  for (const chunk of ["rolldown-runtime", "react", "react-dom", "react-dom-client"]) {
    await import(new URL(`client.${chunk}.js`, entry));
  }
  await import(entry);
  await load("@deepseek-ai/dsh-client-ui-slots/client");
  exerciseSlots(ui.factory(consume), consume("@deepseek-ai/dsh-client-ui-slots").SlotCore);
  const { createElement } = consume("react");
  const { flushSync } = consume("react-dom");
  const main = document.querySelector("main");
  const root = consume("react-dom/client").createRoot(main);
  try {
    const host = harness(updated);
    host.emit(basket, plan, quote);
    let submission;
    const mount = clientBoot(ui.factory(consume), (sessionId, line, attachments) => {
      assert.equal(sessionId, "isolated");
      assert.deepEqual(attachments, []);
      assert.ok(line.startsWith(`/${command} `));
      submission = JSON.parse(line.slice(command.length + 2));
      return Promise.resolve({ ok: false });
    });
    function render(key, props, { locale, ...extra } = {}) {
      const [row, args] = mount(key, props, locale);
      flushSync(() => root.render(createElement(row, { ...args, ...extra })));
    }
    const click = label => {
      const button = [...main.querySelectorAll("button")].find(item => (item.getAttribute("aria-label")
        ?? item.textContent).startsWith(label));
      assert.ok(button && !button.disabled, `Expected a usable ${label} button`);
      flushSync(() => button.click());
    };
    render(prices, toolProps(prices, offers));
    assert.equal(main.querySelectorAll("article").length, 4);
    assert.equal(main.querySelectorAll("img[src]").length, 0); // only load external photos on request
    assert.ok(main.querySelector(`a[href="${milk.url}"][rel*="noreferrer"]`));
    assert.match(main.textContent, /89/);
    assert.match(main.textContent, /116[.,]84/);
    assert.match(main.textContent, /Stock unknown/);
    assert.match(main.textContent, /Out of stock/);
    assert.match(main.textContent, /Wallet/);
    assert.equal(main.querySelectorAll("[data-winner]").length, 1);
    render(prices, toolProps(prices, "# Legacy response"));
    assert.match(main.textContent, /Legacy response/);
    render(prices, toolProps(prices, "Authorization: Bearer private"));
    assert.doesNotMatch(main.textContent, /private/);
    render(prices, toolProps(prices, { ...offers, offers: [{ ...milk, title: "<img src=x onerror=bad>" }] }));
    assert.equal(main.querySelectorAll("[onerror], img[src]").length, 0);
    render(basket, toolProps(basket, quote, plan));
    const amount = main.querySelector("input[type=number]");
    assert.equal(amount.value, "2");
    assert.match(main.textContent, /318/);
    click("Increase");
    assert.equal(amount.value, "3");
    click("Remove");
    assert.equal(main.querySelectorAll("input[type=number]").length, 2);
    assert.equal(submission, undefined);
    assert.match(main.textContent, /318/); // amount edit is not a price edit
    click("Recalculate");
    assert.equal(submission.action, "recalculate");
    assert.equal(submission.lines.length, 2);
    assert.equal(submission.from, "call:initial");
    const outcome = await host.run(edit);
    render(command, { node: { commandId: "cmd-1", name: command, outcome } });
    assert.match(main.textContent, /423/);
    assert.doesNotMatch(main.textContent, /318/);
    render(basket, toolProps(basket, quote, plan), { useAccess: () => false });
    assert.ok(!main.querySelector("input:not(:disabled)"));
    checkoutDom(render, main);
    verificationDom(render, main);
  } finally { flushSync(() => root.unmount()); dom.window.close(); }
}
// END_BLOCK_INSTALLED

// START_BLOCK_CHECKOUT_REGRESSION
// Return only projected evidence and the requests produced by the real command handler. Python provides
// the tool text, performs the captured quantity request through FastMCP, then returns that new response.
async function checkoutWire({ plan, text, quantity, changed, verification }) {
  if (verification) {
    const checked = view(verify, verification);
    const replayed = readCommand(JSON.stringify(checked));
    assert.deepEqual(replayed.data.price_verification, checked.data.price_verification);
    return checked.data.price_verification;
  }
  const test = harness(({ name }) => name === basket && changed
    ? canonical(JSON.parse(changed)) : { isError: true, content: [] });
  test.emit(basket, plan, JSON.parse(text));
  async function snapshot(data, from) {
    const started = test.calls.length;
    await test.run({ v: 1, from, action: "verify", index: 0 });
    const target = test.calls[started];
    if (target) assert.equal(target.name, verify);
    const picks = data.items.map(item => item.best_offer);
    return { verify: target?.args ?? null, checkout: data.checkout, skus: picks.map(row => row?.product_id),
      stores: picks.map(row => row?.store_key), quantity: picks[0]?.purchase?.requested_quantity,
      line_total: picks[0]?.purchase?.line_total_rub };
  }
  const before = await snapshot(view(basket, text, plan).data, "call:initial");
  if (quantity != null) {
    const lines = plan.items.map((row, index) => ({ index, query: row.query, quantity: index ? row.quantity : quantity }));
    const response = await test.run({ v: 1, from: "call:initial", action: "recalculate", lines }, test.agent, "rebuilt");
    assert.equal(test.calls.at(-1).name, basket);
    before.edit = test.calls.at(-1).args;
    if (changed) {
      assert.equal(response.kind, "success", response.text);
      before.fresh = await snapshot(readCommand(response.text).data, "command:rebuilt");
    }
  }
  return before;
}

function thresholdFixture() {
  const args = { items: ["молоко", "чай"].map(query => ({ query, quantity: 1, unit: "package" })), sources: ["globus"] };
  const lines = args.items.map(({ query }, index) => {
    const price = index ? 30 : 90;
    return { line: index + 1, title: query, product_id: index ? "tea" : "free", variant_id: index ? "" : "whole",
      price_rub: price, unit: "package", requested_quantity: 1, purchased_quantity: 1, surplus: 0, sale_units: 1,
      in_stock: true, estimated: false, regular_total_rub: price, line_total_rub: price, substitutions: [] };
  });
  const order = { source: "globus", store_key: "A", lines, applications: [], base_goods_rub: 120, goods_rub: 120 };
  const groups = [{ source: "globus", store_key: "A", method: "delivery", lines: [1, 2], provenance: "manual",
    min_order_rub: 100, goods_rub: 120, fee_rub: 0, service_fee_rub: 0, other_fee_rub: 0, small_order_fee_rub: 0, total_rub: 120 }];
  const delivery = { complete: true, plans: [{ groups, goods_rub: 120, extra_rub: 0, total_rub: 120 }] };
  const checkout = { cost_status: "estimate", complete: true, selected: [order], delivery, standard_goods_rub: 105, total_rub: 120 };
  const data = { items: args.items.map(({ query }, i) => ({ query, best_offer: { source: "globus", store_key: "A",
      title: query, product_id: i ? "tea" : "cheaper", price_rub: i ? 30 : 75 } })),
    sources_queried: args.sources, complete: true, split_complete: true, single_store_totals: [],
    split_basket_total_rub: 105, best_single_store: "globus", best_single_store_total_rub: 105, checkout };
  return { args, data, order, lines, groups };
}

async function checkoutCases() {
  const { args, data } = thresholdFixture();
  const valid = view(basket, data, args);
  assert.equal(valid.data.items[0].best_offer.product_id, "free");
  assert.equal(valid.data.items[0].best_offer.price_rub, 90);
  assert.equal(readCommand(JSON.stringify(valid)).data.items[0].best_offer.product_id, "free");
  for (const breakLink of [
    f => { f.lines[1].line = 1; }, f => { f.lines[0].line = 3; }, f => { f.lines[0].requested_quantity = 2; },
    f => { f.order.store_key = "B"; }, f => { f.groups[0].lines = [1]; }, f => { f.groups[0].goods_rub = 105; },
    f => { f.data.checkout.total_rub = 105; }, f => { f.groups[0].fee_rub = null; },
    f => { f.order.omitted_lines = 1; f.lines.pop(); }, f => { f.data.checkout.selected = []; },
    f => { f.lines[0].product_id = ""; }, f => { f.data.checkout.cost_status = "unpriced"; },
  ]) {
    const bad = thresholdFixture();
    breakLink(bad);
    const denied = await checkoutWire({ plan: args, text: JSON.stringify(bad.data) });
    assert.equal(denied.verify, null);
    assert.deepEqual(denied.skus, [undefined, undefined]);
    assert.equal(denied.checkout.total_rub, null);
    assert.equal(denied.checkout.complete, false);
  }
  const partial = thresholdFixture();
  partial.data.checkout.complete = false;
  partial.data.checkout.cost_status = "partial";
  partial.data.checkout.net_savings_rub = 5;
  const shown = view(basket, partial.data, args).data.checkout;
  assert.equal(shown.total_rub, 120);
  assert.equal(shown.complete, false);
  assert.equal(shown.net_savings_rub, null);
}

async function staleSelectionCases() {
  const { args, data, lines } = thresholdFixture();
  const requested = { v: 1, from: "call:initial", action: "verify", index: 0 };
  const otherAmount = harness(cardCase({ expected_price_rub: 89, observed_price_rub: 89 }, { price_rub: 89 }));
  otherAmount.emit(basket, args, data);
  assert.equal((await otherAmount.run(requested)).kind, "error");
  const ordinary = { ...data, checkout: null, items: data.items.map((row, i) => ({ ...row,
    best_offer: { ...row.best_offer, purchase: { ...lines[i], basis: "pack" } } })) };
  const missing = harness(ordinary);
  missing.emit(basket, args, data);
  const newLines = args.items.map(({ query, quantity }, index) => ({ index, query, quantity }));
  assert.equal((await missing.run({ v: 1, action: "recalculate", from: "call:initial", lines: newLines })).kind, "error");
  const previous = { ...ordinary, delivery: data.checkout.delivery }; // v1 replay before selected lines were retained
  const replayed = readCommand(JSON.stringify({ v: 1, tool: basket, data: previous, plan: args.items }));
  assert.equal(replayed.data.items[0].best_offer, null);
  const swapped = { ...args, items: [...args.items].reverse() };
  assert.equal(view(basket, data, swapped).data.items[0].best_offer, null);
  const raw = thresholdFixture();
  raw.groups[0].total_rub = 121;
  assert.equal(view(basket, raw.data, args).data.checkout.total_rub, null);
}

function incompleteEvidenceCases() {
  const { data, args, order, groups } = thresholdFixture();
  data.complete = false;
  data.checkout.net_savings_rub = 9;
  let snapshot = view(basket, data, args).data.checkout;
  assert.equal(snapshot.complete, false);
  assert.equal(snapshot.net_savings_rub, null);
  assert.equal(snapshot.total_rub, 120);
  order.applications = [{ applied: true, eligibility: "eligible", kind: "private", discount_rub: 10, participants: [] }];
  snapshot = view(basket, data, args).data.checkout;
  assert.doesNotMatch(JSON.stringify(snapshot), /private/);
  order.applications = [];
  groups[0].store_key = "B";
  const withdrawn = view(basket, data, args);
  assert.equal(readCommand(JSON.stringify(withdrawn)).data.items[0].best_offer, null);
}

function cardCase(changes = {}, card = { price_rub: 90 }) {
  return { source: "globus", product_id_or_url: "free", card,
    price_verification: { expected_price_rub: 90, observed_price_rub: 90, delta_rub: 0, matches: true, ...changes } };
}

function groceryCard(is_available, price_rub = null) {
  return { source: "pyaterochka", product_id_or_url: "123",
    card: { title: "Молоко", is_available, price_rub, card_price_rub: 95, promo_condition: "от 3 шт" } };
}

function groceryCardCases() {
  for (const stock of [true, false, null, "false"]) {
    const shown = view(verify, groceryCard(stock));
    assert.equal(shown.data.card.in_stock, typeof stock === "boolean" ? stock : null);
    assert.deepEqual(readCommand(JSON.stringify(shown)), shown);
  }
  for (const everyday of [110, null]) {
    const raw = groceryCard(true, everyday);
    raw.price_verification = { expected_price_rub: 95, observed_price_rub: everyday, matches: everyday == null ? null : false };
    const shown = view(verify, raw);
    assert.equal(shown.data.card.card_price_rub, 95);
    assert.equal(shown.data.card.promo_condition, "от 3 шт");
    assert.equal(shown.data.card.price_rub, everyday);
    assert.equal(shown.data.price_verification.observed_price_rub, everyday);
    assert.notEqual(shown.data.price_verification.matches, true);
    assert.deepEqual(readCommand(JSON.stringify(shown)), shown);
  }
  for (const promo_condition of [null, "  ", "<b>offer</b>", "token: hidden", "x".repeat(500)]) {
    const raw = groceryCard(true);
    raw.card.promo_condition = promo_condition;
    const shown = view(verify, raw);
    assert.equal(shown.data.card.card_price_rub, null);
    assert.equal(shown.data.card.promo_condition, "");
  }
}

const wbUrl = "https://www.wildberries.ru/catalog/123/detail.aspx";
const wbItem = { nm_id: 123, title: "Термос", price_rub: 90 };
function wbCard(product_id_or_url, items) {
  return { ...cardCase({}, { items }), source: "wildberries", product_id_or_url };
}

// Native WB false is ambiguous: require a matching count, including an explicit zero.
const wbStockCases = [
  [null, false, null], [undefined, false, null], [null, true, null],
  [0, false, false], [3, true, true], [3, false, null], [0, true, null],
  [-1, false, null], [0.5, true, null], ["0", false, null], [true, true, null],
  [Number.MAX_SAFE_INTEGER + 1, true, null], [3, "true", null],
].map(([total_quantity, in_stock, expected]) => ({
  raw: wbCard(wbUrl, [{ ...wbItem, total_quantity, in_stock }]), expected,
}));

function wbCardCases() {
  for (const { raw, expected } of wbStockCases) {
    const shown = view(verify, raw);
    assert.equal(shown.data.card.in_stock, expected, JSON.stringify(raw.card.items[0]));
    assert.deepEqual(readCommand(JSON.stringify(shown)), shown);
  }
  const unrelated = { nm_id: 45, title: "Other", price_rub: 1 };
  for (const raw of [wbCard(wbUrl, [wbItem]),
    wbCard("https://wildberries.ru/catalog/00123/detail.aspx/?size=45", [unrelated, wbItem])]) {
    const shown = view(verify, raw);
    assert.equal(shown.data.card.title, wbItem.title);
    assert.equal(shown.data.card.price_rub, 90);
    assert.equal(shown.data.price_verification.matches, true);
    assert.doesNotMatch(JSON.stringify(shown), /Other|size=/);
    assert.deepEqual(readCommand(JSON.stringify(shown)), shown);
  }
  for (const raw of [wbCard(wbUrl, [wbItem, { ...wbItem, nm_id: "123" }]), wbCard(wbUrl, [unrelated]),
    wbCard(`${wbUrl}?size=45`, [unrelated]), wbCard("https://123.example/catalog/123/detail.aspx", [wbItem]),
    wbCard("https://www.wildberries.ru/catalog/x/detail.aspx?nm=123", [wbItem]),
    wbCard("item-123", [wbItem]), wbCard("0", [{ ...wbItem, nm_id: 0 }])]) {
    const shown = view(verify, raw);
    assert.equal(shown.data.card.title, "");
    assert.equal(shown.data.card.price_rub, null);
    assert.equal(shown.data.price_verification.matches, null);
    assert.deepEqual(readCommand(JSON.stringify(shown)), shown);
  }
}

function verificationDom(render, main) {
  render(verify, toolProps(verify, groceryCard(true, 110)));
  assert.match(main.textContent, /In stock/);
  assert.match(main.textContent, /110 ₽/);
  assert.match(main.textContent, /Conditional · от 3 шт · 95 ₽/);
  render(verify, toolProps(verify, groceryCard(true)));
  assert.match(main.textContent, /Regular price unknown/);
  assert.match(main.textContent, /Conditional · от 3 шт · 95 ₽/);
  assert.doesNotMatch(main.textContent, /Price matches/);
  render(verify, toolProps(verify, groceryCard(false)));
  assert.match(main.textContent, /Out of stock/);
  assert.doesNotMatch(main.textContent, /95 ₽/);
  render(verify, toolProps(verify, wbCard(wbUrl, [wbItem])));
  assert.match(main.textContent, /Термос/);
  assert.match(main.textContent, /Price matches/);
  const stock = () => main.querySelector("article").textContent.match(/Наличие неизвестно|Нет в наличии|В наличии/gu);
  for (const { raw, expected } of wbStockCases) {
    const label = expected == null ? "Наличие неизвестно" : expected ? "В наличии" : "Нет в наличии";
    const props = toolProps(verify, raw);
    render(verify, props, { locale: "ru" });
    const initial = stock();
    const outcome = { kind: "success", text: JSON.stringify(readTool(props)) };
    render(command, { node: { commandId: "wb", name: command, outcome } }, { locale: "ru" });
    assert.deepEqual([initial, stock()], [[label], [label]], JSON.stringify(raw.card.items[0]));
  }
}

function exactPriceCases() {
  const exact = view(verify, cardCase());
  assert.equal(exact.data.price_verification.matches, true);
  for (const raw of [cardCase({ delta_rub: null }), cardCase({ delta_rub: false }), cardCase({}, {}),
    cardCase({}, { price_rub: 91 }), cardCase({ observed_price_rub: 89.99 }), cardCase({ matches: null }),
    cardCase({ price_kind: "wallet" }), cardCase({}, { price_kind: "wallet", price_rub: 90 })]) {
    const shown = view(verify, raw);
    assert.notEqual(shown.data.price_verification.matches, true);
    assert.notEqual(readCommand(JSON.stringify(shown)).data.price_verification.matches, true);
  }
  const lower = view(verify, cardCase({ delta_rub: -0.5, observed_price_rub: 89.5 }, { price_rub: 89.5 }));
  assert.equal(lower.data.price_verification.matches, false);
  assert.equal(lower.data.price_verification.delta_rub, -0.5);
}

function checkoutDom(render, main) {
  const { args, data, order, groups } = thresholdFixture();
  render(basket, toolProps(basket, data, args, "delivery"));
  const first = main.querySelector("article");
  assert.match(first.textContent, /free/);
  assert.match(first.textContent, /whole/);
  assert.match(first.textContent, /90 ₽/);
  assert.match(main.querySelector(".rm-summary").textContent, /120 ₽/);
  assert.doesNotMatch(main.textContent, /105 ₽|cheaper/);
  assert.match(main.textContent, /100 ₽/);
  data.checkout.complete = false;
  data.checkout.cost_status = "partial";
  order.applications = [{ applied: true, kind: "threshold", eligibility: "eligible", total_rub: 110, discount_rub: 10, participants: [] },
    { applied: false, kind: "coupon", discount_rub: 99, promotion_id: "private" }];
  order.goods_rub = groups[0].goods_rub = groups[0].total_rub = data.checkout.total_rub = 110;
  data.checkout.delivery.plans[0].goods_rub = data.checkout.delivery.plans[0].total_rub = 110;
  render(basket, toolProps(basket, data, args, "discount"));
  assert.match(main.textContent, /Incomplete comparison/);
  assert.match(main.textContent, /110 ₽/);
  assert.match(main.textContent, /[−-]10 ₽/);
  assert.doesNotMatch(main.textContent, /99 ₽|private/);
  data.checkout.selected = [];
  render(basket, toolProps(basket, data, args, "trimmed"));
  assert.doesNotMatch(main.textContent, /Check card|105 ₽|110 ₽/);
  const changed = cardCase({ observed_price_rub: 90.5, delta_rub: 0.5 }, { price_rub: 90.5 });
  render(verify, toolProps(verify, changed));
  assert.match(main.textContent, /Price differs/);
  assert.match(main.textContent, /[+]0[.]5 ₽/);
  assert.doesNotMatch(main.textContent, /Price matches/);
  render(verify, toolProps(verify, cardCase()));
  assert.match(main.textContent, /Price matches/);
}
// END_BLOCK_CHECKOUT_REGRESSION

// START_BLOCK_RECEIPT_EVIDENCE
// Capture text children of the registered views on their first render. No events, DOM or installed DSH.
function articleText(key, props, frames = []) {
  const articles = [];
  const mount = clientBoot(ui.factory(() => ({
    useMemo: read => read(), useRef: current => ({ current }),
    useState: initial => [typeof initial === "function" ? initial() : initial],
    createElement(type, fields, ...children) {
      if (typeof type === "function") return type(fields);
      const text = children.flat().join("");
      if (type === "article") articles.push(text);
      if (fields?.className === "rm-frame") frames.push(text);
      return text;
    },
  })));
  const [render, args] = mount(key, props, "ru");
  render(args);
  return articles;
}

async function recheck({ plan, listing, verification }) {
  const host = harness(verification);
  host.emit(prices, plan, listing);
  const outcome = await host.run({ v: 1, from: "call:initial", action: "verify", index: 0 });
  assert.equal(host.calls.length, 1);
  assert.equal(host.calls[0].name, verify);
  const node = { name: command, commandId: "check", outcome };
  return { request: host.calls[0].args, kind: outcome.kind, rows: articleText(command, { node }) };
}

function receiptEvidence({ tool, raw, saved, selected, shelf, args }) {
  const key = ui.names[tool];
  if (key === basket && raw == null) {
    const fixture = thresholdFixture();
    fixture.lines[0].freshness = selected;
    fixture.data.items[0].best_offer.freshness = shelf;
    raw = fixture.data;
    args = fixture.args;
  }
  const props = toolProps(key, raw, args);
  const text = JSON.stringify(saved ?? readTool(props));
  const node = { name: command, commandId: "receipt", outcome: { kind: "success", text } };
  const frames = [];
  return { initial: saved ? [] : articleText(key, props, frames), replay: articleText(command, { node }, frames), frames,
    data: readCommand(text).data, bytes: new TextEncoder().encode(text).length };
}
// END_BLOCK_RECEIPT_EVIDENCE

const mode = process.argv[2];
if (mode === "--receipt") {
  process.stdout.write(JSON.stringify(receiptEvidence(JSON.parse(readFileSync(0, "utf8")))));
} else if (mode === "--recheck") {
  process.stdout.write(JSON.stringify(await recheck(JSON.parse(readFileSync(0, "utf8")))));
} else if (mode === "--verify") {
  process.stdout.write(JSON.stringify(await catalogChecks(JSON.parse(readFileSync(0, "utf8")))));
} else if (mode === "--selection") {
  process.stdout.write(JSON.stringify(await checkoutWire(JSON.parse(readFileSync(0, "utf8")))));
} else
if (mode === "--edit" || mode === "--fresh") {
  process.stdout.write(JSON.stringify(await fromMcp(JSON.parse(readFileSync(0, "utf8")), mode === "--edit")));
} else {
  assert.equal(ui.id, pkg);
  clientBoot(ui.factory(id => { assert.equal(id, "react"); return {}; })); // registration only, not a renderer
  projectionCases();
  quoteEvidenceCases();
  privateCases();
  await hostCases();
  await followUpCases();
  await scopeAndReplayCases();
  if (mode === "--installed") await installed();
  await checkoutCases();
  await staleSelectionCases();
  incompleteEvidenceCases();
  exactPriceCases();
  groceryCardCases();
  wbCardCases();
  process.stdout.write(JSON.stringify({ registered: names, schema: 1 }));
}
