/**
 * START_MODULE_CONTRACT
 * PURPOSE: Show bounded snapshots of public shopping results and submit explicit user edits to the agent.
 * SCOPE: DSH’s own tool-call and command ConversationNodeDefinition instances pair and order the events.
 *        Register their keyed views only. No raw HTML, model prompts, ambient image loads or client pricing.
 *        Keep article-bound stock and selected-line checks on replay; name Pay only for Market.
 *        Preserve reported currency and distinguish a replaced quantity quote from the discount basis.
 * DEPENDS: DSH Web module table (React), locale, slots, remote.commands; no runtime npm dependencies.
 * LINKS: M-DSH-SHOPPING; R-DSH-SHOPPING; R-COMPARE-BASKET; R-NO-FABRICATION; R-INPUT-TRUST.
 *        R-COMPARE-CHECKOUT.basket; R-COMPARE-CHECKOUT.delivery; R-YANDEX-PAY-WORDING.text; R-YANDEX-PRICE-ROLE.
 * KEYWORDS: Wildberries, legacy receipts, Yandex Pay, RUR, tier replacement, kopecks.
 * END_MODULE_CONTRACT
 * START_MODULE_MAP
 * project / readTool / readCommand: One allowlisted v1 contract shared by the Host and the Web bundle.
 * quoteCurrency: Separate ruble quote eligibility from price conditions on the listing and card.
 * verification: Retain only consistent, article-bound Wildberries quantity evidence across v1 reads.
 * selectedOrder: Reconcile the server’s selected lines, tier alternative and applied reductions.
 * checkoutSelection: Bind the selected checkout, discounts, displayed rows and verification targets to the same SKUs.
 * winner: Locate the server’s comparable pick, never re-rank or equate variants.
 * Offers / Basket / Verification: Saved data only; form fields are a separate unpriced draft.
 * Shopping / factory: Permission-aware actions and disposable keyed slot registrations.
 * END_MODULE_MAP
 */
"use strict";

// A block keeps names local even when DSH serves several classic-script entries in a single response.
{
  // START_BLOCK_WIRE
  const id = "ru-marketplace-mcp-dsh-native";
  const command = "rumarket-shopping";
  const names = Object.freeze({
    prices: "mcp__rumarket__compare_prices",
    basket: "mcp__rumarket__compare_basket",
    verify: "mcp__rumarket__compare_verify_offer",
  });
  const maxBytes = 128 * 1024;
  const maxInput = 16 * 1024;
  const record = value => value != null && typeof value === "object" && !Array.isArray(value);
  const list = value => Array.isArray(value) ? value : [];
  const flag = value => typeof value === "boolean" ? value : null;
  const cost = value => Number.isFinite(value) && value >= 0 ? value : null;
  const price = value => cost(value) > 0 ? value : null;
  const units = ["package", "pcs", "kg", "g", "l", "ml"];
  const positive = (n, unit) => price(n) >= 0.000001 && n <= 1000000 && units.includes(unit)
    && (unit !== "pcs" && unit !== "package" || Number.isInteger(n));
  const sourceId = name => typeof name === "string" && /^[a-z][a-z0-9_]{0,35}$/u.test(name) ? name : "";
  const sources = items => list(items).slice(0, 64).map(sourceId).filter(Boolean);
  // Checkout tariffs address a storefront, not a product slug (DeliveryRate.store_key).
  const storefront = key => typeof key === "string" && /^[A-Za-z0-9][A-Za-z0-9_.:-]{0,95}$/u.test(key) ? key : "";
  const token = s => typeof s === "string" && /^[a-z0-9_-]{1,180}(?:\/[a-z0-9_-]{1,100})?$/iu.test(s) ? s : "";
  const timestamp = s => typeof s === "string" && /^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:[.]\d{1,9})?(?:Z|[+-]\d\d:\d\d)$/u.test(s)
    && Number.isFinite(Date.parse(s)) ? s : "";

  function bounded(text, limit = maxBytes) {
    return typeof text === "string" && text.length <= limit && new TextEncoder().encode(text).length <= limit;
  }

  function parse(text, limit) {
    if (!bounded(text, limit)) return null;
    try {
      const value = JSON.parse(text);
      return record(value) ? value : null;
    } catch { return null; }
  }

  // Never project source diagnostics, seller/reviewer records, user locations, cookies or raw call arguments.
  const privateText = /[\p{Cc}\p{Cf}<>@\\]|:\/\/|(?:authorization|bearer|password|cookie|secret|token|api[-_ ]?key|client[-_ ]?id|session[-_ ]?id)\b|(?:\+?[78][ ()-]*)?\d{3}[ (\u00a0)-]*\d{3}[ -]*\d{2}[ -]*\d{2}/iu;
  function label(s, max = 200) {
    return typeof s === "string" && s.length <= max && !privateText.test(s) ? s.trim() : "";
  }
  function query(s) {
    const value = label(s);
    return value.length >= 2 && /^[\p{L}\p{N} ,.%()+№×/\u2010-\u2015_-]+$/u.test(value) ? value : "";
  }

  // Deliberately narrower than navigation in a connector: exact HTTPS product routes and unsigned CDN paths.
  // Unknown sources retain text. Never use the product-link policy for image loads (or vice versa).
  const pages = {
    metro: /^online[.]metro-cc[.]ru[/]products[/][a-z0-9][a-z0-9_-]*[/]?$/iu,
    vkusvill: /^vkusvill[.]ru[/]goods[/][a-z0-9_-]+(?:[.]html)?[/]?$/iu,
    globus: /^www[.]globus[.]ru[/]products[/][a-z0-9_-]+[/]?$/iu,
    magnit: /^magnit[.]ru[/]product[/][0-9]+(?:-[a-z0-9_-]+)?[/]?$/iu,
    lenta: /^lenta[.]com[/]product[/][a-z0-9_-]+-[0-9]+[/]?$/iu,
    auchan: /^www[.]auchan[.]ru[/]product[/][a-z0-9_-]+[/]?$/iu,
    pyaterochka: /^5ka[.]ru[/]product[/][a-z0-9_-]*--[0-9]+[/]?$/iu,
    perekrestok: /^www[.]perekrestok[.]ru[/]product[/][a-z0-9_-]+--[0-9]+[/]?$/iu,
    av: /^av[.]ru[/]i[/][a-z0-9_-]+[/]?$/iu,
    dixy: /^dixy[.]ru[/]product[/][a-z0-9_-]+[/]?$/iu,
    lavka: /^lavka[.]yandex[.]ru[/]good[/][a-z0-9_-]+[/]?$/iu,
    yandex_eda: /^eda[.]yandex[.]ru[/]retail[/][a-z0-9_-]+[/]product[/][a-z0-9_-]+[/]?(?:[?]placeSlug=[a-z0-9_-]+)?$/iu,
    wildberries: /^www[.]wildberries[.]ru[/]catalog[/][0-9]+[/]detail[.]aspx$/u,
    ozon: /^www[.]ozon[.]ru[/]product[/][a-z0-9_-]+[/]?$/iu,
    yandex_market: /^market[.]yandex[.]ru[/]product(?:--[a-z0-9_-]+)?[/][0-9]+[/]?(?:[?]hid=[0-9]+)?$/iu,
    dns: /^www[.]dns-shop[.]ru[/]product[/][a-z0-9_-]+[/][a-z0-9_-]+[/]?$/iu,
  };
  const pictures = {
    metro: "cdn.metro-cc.ru", vkusvill: "img.vkusvill.ru", globus: "image.globus.ru",
    magnit: "images-foodtech.magnit.ru", lenta: "cdn.api.lenta.com", av: "images.av.ru",
    pyaterochka: "catalog-images.x5static.net", perekrestok: "tsx.x5static.net",
    lavka: "avatars.mds.yandex.net", yandex_eda: "avatars.mds.yandex.net", yandex_market: "avatars.mds.yandex.net",
    ozon: "ir.ozone.ru", megamarket: "main-cdn.sbermegamarket.ru", dns: "c.dns-shop.ru",
    aliexpress: "ae-pic-a1.aliexpress-media.com",
  };
  function safeUrl(source, raw, photo = false) {
    if (typeof raw !== "string" || raw.length > 640 || !raw.startsWith("https://")
        || /[\s\\%#@]|[.][.]|(?:token|signature|secret|credential|authorization)[-_/=]/iu.test(raw)) return "";
    if (!photo) return Object.hasOwn(pages, source) && pages[source].test(raw.slice(8)) ? raw : "";
    if (!Object.hasOwn(pictures, source) || !raw.startsWith(`https://${pictures[source]}/`)) return "";
    const path = raw.slice(8 + pictures[source].length);
    if (pictures[source] === "avatars.mds.yandex.net") {
      return /^\/get-[a-z0-9-]+\/[a-z0-9_/-]+\/(?:orig|\d+x\d+|[a-z0-9_-]+[.](?:jpg|png|webp))$/iu.test(path) ? raw : "";
    }
    return /^\/[a-z0-9_/-]+(?:[.][a-z0-9_-]+)*[.](?:jpe?g|png|webp|avif)$/iu.test(path) ? raw : "";
  }

  function identity(value) {
    const result = {};
    for (const key of ["brand", "model", "mpn", "gtin"]) {
      const field = label(value?.[key], 80);
      if (field) result[key] = field;
    }
    const variant_attributes = {};
    for (const key of ["color", "size", "storage", "memory", "capacity"]) {
      const field = label(value?.variant_attributes?.[key], 80);
      if (field) variant_attributes[key] = field;
    }
    return Object.keys(variant_attributes).length ? { ...result, variant_attributes } : result;
  }

  function purchase(p, selected = false) {
    if (!record(p) || !positive(p.requested_quantity, p.unit)
        || (!selected && !["pack", "weight_step", "weighed_pack"].includes(p.basis))) return null;
    return { unit: p.unit, basis: selected ? null : p.basis, requested_quantity: p.requested_quantity,
      purchased_quantity: price(p.purchased_quantity), sale_units: Number.isSafeInteger(p.sale_units) ? price(p.sale_units) : null,
      surplus: cost(p.surplus), regular_total_rub: price(p.regular_total_rub), line_total_rub: price(p.line_total_rub),
      estimated: flag(p.estimated), applied_min_qty: price(selected ? p.quoted_min_qty : p.applied_min_qty),
      available_sale_units: cost(p.available_sale_units),
      substitutions: list(p.substitutions).filter(s => ["brand", "type", "category", "fat", "package_size"].includes(s)).slice(0, 5) };
  }

  // Match adapt._quote_currency: RUR is a Yandex Market alias, not a universal currency code.
  // Legacy RUB fields may have no currency, but never infer the currency of a bare price_native.
  function quoteCurrency(source, value) {
    const code = typeof value === "string" ? value.trim().toLowerCase() : "";
    const currency = source === "yandex_market" && code === "rur" ? "rub" : /^[a-z]{3}$/u.test(code) ? code : "";
    const rubles = currency === "rub" || (source !== "taobao" && (value == null || value === ""));
    return { currency, rubles };
  }

  function offer(row, observed = "") {
    if (!record(row) || !sourceId(row.source)) return null;
    const { currency, rubles } = quoteCurrency(row.source, row.currency);
    const unit = ["kg", "l", "pcs"].includes(row.unit_price_unit) ? row.unit_price_unit : null;
    const condition = label(row.price_kind, 40);
    const everyday = rubles && (row.price_kind == null || row.price_kind === "" || row.price_kind === "regular");
    return { source: row.source, store_key: token(row.store_key), product_id: token(row.product_id),
      title: label(row.title, 320), brand: label(row.brand, 100), variant_id: token(row.variant_id),
      url: safeUrl(row.source, row.url), image_url: safeUrl(row.source, row.image_url, true),
      price_rub: everyday ? price(row.price_rub) : null, price_native: price(row.price_native), currency,
      landed_price_rub: rubles ? price(row.landed_price_rub) : null, price_kind: condition,
      price_with_subscription_rub: rubles ? price(row.price_with_subscription_rub) : null,
      unit_price_rub: everyday && unit ? price(row.unit_price_rub) : null, unit_price_unit: unit,
      package_quantity: unit ? price(row.package_quantity) : null, in_stock: flag(row.in_stock),
      identity: identity(row.identity), purchase: rubles ? purchase(row.purchase) : null, freshness: freshness(row.freshness),
      observed_at: timestamp(row.observed_at) || timestamp(row.evidence?.observed_at) || timestamp(observed),
    };
  }

  function winner(data) {
    const best = data.cheapest_comparable;
    if (!best?.product_id || best.price_rub == null || best.in_stock === false || limited(best.freshness)) return -1;
    const same = row => row.price_rub === best.price_rub && row.in_stock !== false
      && row.product_id === best.product_id && row.source === best.source && row.variant_id === best.variant_id
      && row.store_key === best.store_key && row.title === best.title && !limited(row.freshness);
    const index = data.offers.findIndex(same);
    // Losing a seller or another private discriminator must never turn an ambiguous row into a pick.
    return index >= 0 && data.offers.findLastIndex(same) === index ? index : -1;
  }

  function catalog(raw) {
    if (!Array.isArray(raw.offers) || raw.offers.length > 100 || typeof raw.complete !== "boolean") return null;
    const outcomes = list(raw.source_outcomes).slice(0, 64).filter(s => sourceId(s?.source)).map(s => ({
      source: s.source, status: sourceId(s.status), observed_at: timestamp(s.observed_at),
      requires_user_action: s.requires_user_action === true || s.retryable_now === false || s.error_code === "rate_limited",
    }));
    const offers = raw.offers.map(row => offer(row, outcomes.find(s => row?.source === s.source)?.observed_at));
    if (offers.includes(null)) return null;
    return { query: label(raw.query), complete: raw.complete, sources_queried: sources(raw.sources_queried),
      total_offers: Number.isSafeInteger(raw.total_offers) ? cost(raw.total_offers) : null,
      cheapest_comparable: offer(raw.cheapest_comparable), source_outcomes: outcomes, offers };
  }

  function freshness(value) {
    if (!record(value)) return null;
    const status = v => ["fresh", "stale", "expired"].includes(v) ? v : "unknown";
    const verified = ["card_verified", "verification_failed", "verification_mismatch", "search_only"];
    return { status: status(value.status), price_status: status(value.price_status), stock_status: status(value.stock_status),
      verification_status: verified.includes(value.verification_status) ? value.verification_status : "unknown",
      fetched_at: timestamp(value.fetched_at), verified_at: timestamp(value.verified_at), cache_hit: flag(value.cache_hit),
      price_verified: value.price_verified === true, stock_verified: value.stock_verified === true,
      identity_verified: value.identity_verified === true, card_in_stock: flag(value.card_in_stock) };
  }

  function limited(info) {
    return info && (info.card_in_stock === false || [info.status, info.price_status, info.stock_status]
      .some(status => status === "expired" || status === "stale")
      || ["verification_failed", "verification_mismatch"].includes(info.verification_status));
  }

  function deliveryPlan(plan, unpriced = false) {
    if (!record(plan) || !Array.isArray(plan.groups) || !plan.groups.length || plan.groups.length > 3) return null;
    const groups = [];
    for (const row of plan.groups) {
      if (!sourceId(row?.source)) return null;
      const lines = list(row.lines).filter(i => Number.isInteger(i) && i >= 1 && i <= 15).slice(0, 15);
      if (!lines.length || lines.length !== row.lines.length) return null;
      const group = { source: row.source, store_key: storefront(row.store_key), lines,
        method: ["delivery", "pickup"].includes(row.method) ? row.method : null,
        provenance: ["manual", "estimate", "confirmed"].includes(row.provenance) ? row.provenance : "unknown",
        goods_rub: price(row.goods_rub), min_order_rub: cost(row.min_order_rub), fee_rub: cost(row.fee_rub),
        service_fee_rub: cost(row.service_fee_rub), small_order_fee_rub: cost(row.small_order_fee_rub),
        other_fee_rub: cost(row.other_fee_rub), total_rub: price(row.total_rub) };
      if ([group.fee_rub, group.service_fee_rub, group.small_order_fee_rub, group.other_fee_rub].includes(null)
          || group.provenance === "unknown") group.total_rub = null;
      groups.push(group);
    }
    const complete = !unpriced && groups.every(group => group.total_rub != null);
    return { groups, goods_rub: price(plan.goods_rub), extra_rub: complete ? cost(plan.extra_rub) : null,
      total_rub: complete ? price(plan.total_rub) : null,
      net_savings_rub: complete && Number.isFinite(plan.net_savings_rub) ? plan.net_savings_rub : null };
  }

  function deliveryReport(raw) {
    if (!record(raw) || !Array.isArray(raw.plans) || raw.plans.length > 4) return null;
    const plans = raw.plans.map(row => deliveryPlan(row));
    if (plans.includes(null)) return null;
    return { complete: raw.complete === true, plans, unpriced: deliveryPlan(raw.unpriced, true) };
  }

  // Reconcile existing amounts only, in exact kopecks. Never round a malformed quote into agreement,
  // price the basket locally, or derive a missing amount from a discount or saving.
  function kopecks(value) {
    const n = Number.isFinite(value) ? Math.round(value * 100) : NaN;
    return Number.isSafeInteger(n) && n / 100 === value ? n : NaN;
  }

  function sumKopecks(rows, field) {
    const sum = rows.reduce((total, row) => total + kopecks(row[field]), 0);
    return Number.isSafeInteger(sum) ? sum : NaN;
  }

  // A CheckoutLine is intentionally flat. It quotes sale units *before* order reductions and does not
  // assert a purchase basis. Do not borrow a title, stock, unit price or badge from the shelf winner.
  function selectedLine(raw, order, expected) {
    if (!record(raw) || !Number.isInteger(raw.line) || !price(raw.price_rub) || !price(raw.line_total_rub)
        || !price(raw.regular_total_rub) || !Number.isSafeInteger(raw.sale_units) || raw.sale_units < 1
        || !token(raw.product_id) || (raw.variant_id && !token(raw.variant_id)) || raw.in_stock === false) return null;
    const minimum = raw.quoted_min_qty;
    if (raw.estimated !== true && kopecks(raw.price_rub) * raw.sale_units !== kopecks(raw.regular_total_rub)) return null;
    if (minimum == null ? raw.line_total_rub !== raw.regular_total_rub
      : raw.estimated !== false || !Number.isSafeInteger(minimum) || minimum < 2 || minimum > raw.sale_units
        || raw.line_total_rub > raw.regular_total_rub) return null;
    const quoted = raw.unit == null ? null : purchase(raw, true);
    if (raw.unit != null && (!quoted || !quoted.purchased_quantity)) return null;
    if (!quoted && (raw.requested_quantity != null || raw.purchased_quantity != null || raw.sale_units !== 1)) return null;
    if (record(expected) && (!quoted || expected.quantity !== quoted.requested_quantity || expected.unit !== quoted.unit)) return null;
    const { product_id, variant_id, title, brand, url, in_stock, price_rub, package_quantity, unit_price_unit, freshness } =
      offer({ ...raw, source: order.source, store_key: order.store_key });
    if (!price_rub) return null;
    return { line: raw.line, product_id, variant_id, title, brand, url, in_stock, price_rub, package_quantity, unit_price_unit,
      freshness,
      sale_units: raw.sale_units, requested_quantity: quoted?.requested_quantity ?? null, unit: quoted?.unit ?? null,
      purchased_quantity: quoted?.purchased_quantity ?? null, surplus: quoted?.surplus ?? null,
      regular_total_rub: raw.regular_total_rub, line_total_rub: raw.line_total_rub, quoted_min_qty: price(raw.quoted_min_qty),
      estimated: flag(raw.estimated), available_sale_units: cost(raw.available_sale_units), substitutions: quoted?.substitutions ?? [] };
  }

  function reductions(order, lines) {
    const applied = [];
    for (const entry of list(order.applications)) {
      if (entry?.applied !== true) continue;
      if (typeof entry.kind !== "string" || !Object.hasOwn(dictionaries.en, `promo_${entry.kind}`)) return null;
      if (entry.eligibility !== "eligible" || !price(entry.discount_rub) || !Array.isArray(entry.participants)) return null;
      const participants = [];
      for (const p of entry.participants) {
        if (!record(p) || !Number.isSafeInteger(p.sale_units) || p.sale_units < 1 || !lines.some(line =>
          line.product_id === p.product_id && line.variant_id === (p.variant_id ?? ""))) return null;
        participants.push({ product_id: p.product_id, variant_id: p.variant_id || "", sale_units: p.sale_units });
      }
      // No codes, profile or free-form eligibility notes; these amounts apply to this participant set only.
      applied.push({ applied: true, eligibility: "eligible", participants, kind: entry.kind,
        discount_rub: entry.discount_rub, total_rub: cost(entry.total_rub),
        conditional_price_rub: price(entry.conditional_price_rub) });
    }
    return applied;
  }

  function selectedOrder(order, input, count) {
    if (!sourceId(order?.source) || !storefront(order.store_key) || !price(order.goods_rub) || !price(order.base_goods_rub)
        || order.omitted_lines || !Array.isArray(order.lines) || !order.lines.length || order.lines.length > count) return null;
    const lines = order.lines.map(row => selectedLine(row, order, Number.isInteger(row?.line) ? input[row.line - 1] : null));
    if (lines.includes(null)) return null;
    const applications = reductions(order, lines);
    if (!applications) return null;
    // As in checkout_export._line_basis, applied rules replace the entire quantity-tier quote.
    // Require their scope before showing a different basis, and retain the original lines for replay.
    const quote = sumKopecks(lines, "line_total_rub");
    const basis = applications.length ? sumKopecks(lines, "regular_total_rub") : quote;
    const paid = kopecks(order.goods_rub);
    if (quote !== kopecks(order.base_goods_rub) || basis - sumKopecks(applications, "discount_rub") !== paid
        || (applications.length && paid >= quote) || (basis !== quote && (order.omitted_applications
          || applications.some(entry => !entry.participants.length)))) return null;
    return { source: order.source, store_key: order.store_key, lines, applications, before_discounts_rub: basis / 100,
      base_goods_rub: order.base_goods_rub, goods_rub: order.goods_rub, omitted_applications: cost(order.omitted_applications) };
  }

  function sameAssignment(group, order) {
    if (!group || group.source !== order.source || group.store_key !== order.store_key
        || group.goods_rub !== order.goods_rub || group.lines.length !== order.lines.length) return false;
    return order.lines.every(line => group.lines.includes(line.line));
  }

  // CheckoutReport.selected, not stores[].standard or a line’s ordinary minimum, owns the first charged
  // plan. Join by source, storefront and one-based line; array order is not request order in a split.
  function checkoutSelection(raw, delivery, items, queried, input, basketComplete) {
    const withdrawn = { selected: [], complete: false, cost_status: "unpriced", total_rub: null, net_savings_rub: null };
    if (!record(raw) || !["goods_only", "partial", "estimate"].includes(raw.cost_status) || raw.omitted_orders
        || !Array.isArray(raw.selected) || !raw.selected.length || raw.selected.length > items.length
        || (input.length && input.length !== items.length)) return withdrawn;
    if (input.some((row, i) => !items[i].query || label(record(row) ? row.query : row) !== items[i].query)) return withdrawn;
    const plan = delivery?.plans[0];
    const charged = raw.delivery != null || delivery != null || raw.total_rub != null || raw.cost_status === "estimate";
    if (charged && (!plan?.total_rub || raw.total_rub !== plan.total_rub || !plan.goods_rub
        || raw.cost_status === "goods_only" || plan.groups.length !== raw.selected.length
        || (plan.groups.length === 1 && plan.groups[0].total_rub !== plan.total_rub))) return withdrawn;
    const selected = [];
    const positions = new Set();
    for (const candidate of raw.selected) {
      const order = selectedOrder(candidate, input, items.length);
      if (!order || !queried.includes(order.source) || selected.some(previous =>
        previous.source === order.source && previous.store_key === order.store_key)) return withdrawn;
      if (plan && !plan.groups.some(group => sameAssignment(group, order))) return withdrawn;
      for (const { line } of order.lines) {
        if (line < 1 || line > items.length || positions.has(line)) return withdrawn;
        positions.add(line);
      }
      selected.push(order);
    }
    if (positions.size !== items.length) return withdrawn;
    const goods = plan ? plan.goods_rub : price(raw.personalized_goods_rub);
    if (!goods || sumKopecks(selected, "goods_rub") !== kopecks(goods)) return withdrawn;
    const complete = basketComplete && items.every(item => !item.sources_failed.length)
      && raw.complete === true && raw.cost_status !== "partial" && !list(raw.gaps).length
      && (!charged || delivery.complete) && !selected.some(order => order.omitted_applications);
    // A delivery winner need not be the cheapest merchandise basket. Compare like totals only.
    const standard = price(charged ? raw.standard_total_rub : raw.standard_goods_rub);
    const saving = charged ? raw.net_savings_rub : raw.goods_savings_rub;
    const confirmed = complete && standard && kopecks(standard) - kopecks(plan?.total_rub ?? goods) === kopecks(saving);
    return { complete, cost_status: complete ? raw.cost_status : "partial", selected,
      personalized_goods_rub: charged ? null : goods, total_rub: plan?.total_rub ?? null,
      standard_goods_rub: confirmed && !charged ? standard : null, goods_savings_rub: confirmed && !charged ? saving : null,
      standard_total_rub: confirmed && charged ? standard : null, net_savings_rub: confirmed && charged ? saving : null };
  }

  function basketResult(raw, input) {
    if (!Array.isArray(raw.items) || raw.items.length > 15 || typeof raw.complete !== "boolean"
        || typeof raw.split_complete !== "boolean" || !Array.isArray(raw.single_store_totals)) return null;
    if (!raw.items.every(record)) return null;
    // Older v1 command receipts retained delivery but no selected SKUs. Never pair those fees with ordinary picks.
    const hasCheckout = raw.checkout != null || raw.delivery != null;
    const items = raw.items.map(line => ({ query: label(line.query), best_offer: hasCheckout ? null : offer(line.best_offer),
      sources_failed: sources(line.sources_failed) }));
    const queried = sources(raw.sources_queried);
    const delivery = deliveryReport(raw.checkout?.delivery ?? raw.delivery);
    const checkout = hasCheckout ? checkoutSelection(raw.checkout, delivery, items, queried, input, raw.complete) : null;
    for (const order of checkout?.selected ?? []) {
      for (const line of order.lines) {
        const product = offer({ ...line, source: order.source, store_key: order.store_key });
        product.store_key = order.store_key;
        const basis = order.applications.length
          ? { ...line, line_total_rub: line.regular_total_rub, quoted_min_qty: null } : line;
        product.purchase = purchase(basis, true);
        product.sale_units = line.sale_units;
        product.line_total_rub = basis.line_total_rub;
        items[line.line - 1].best_offer = product;
      }
    }
    const stores = raw.single_store_totals.slice(0, 64).filter(row => sourceId(row?.source)).map(row => {
      const item_offers = Object.create(null);
      for (const item of items) {
        if (!item.query || !Object.hasOwn(row.item_offers ?? {}, item.query)) continue;
        const candidate = offer(row.item_offers[item.query]);
        if (candidate && candidate.source === row.source && candidate.store_key === token(row.store_key)) {
          item_offers[item.query] = candidate;
        }
      }
      return { source: row.source, store_key: token(row.store_key), complete_coverage: row.complete_coverage === true,
        total_rub: price(row.total_rub), item_offers };
    });
    const paused = list(raw.warnings).some(w => typeof w === "string" && w.startsWith("source_paused:"));
    return { items, sources_queried: queried, complete: raw.complete,
      paused: raw.paused === true || paused, warnings_present: raw.warnings_present === true || list(raw.warnings).length > 0,
      single_store_totals: stores, best_single_store: sourceId(raw.best_single_store),
      best_single_store_total_rub: price(raw.best_single_store_total_rub),
      split_complete: raw.split_complete, split_basket_total_rub: price(raw.split_basket_total_rub),
      split_savings_rub: raw.split_complete ? cost(raw.split_savings_rub) : null,
      checkout, delivery };
  }

  // Match the server’s positive article or exact product path. Query digits never identify a row;
  // extracting an ID does not authorize the original URL as a link (safeUrl still governs that).
  function wildberriesId(value) {
    if (typeof value !== "string" || value.length > 640 || /[\p{Cc}\s\\]/u.test(value)) return "";
    const route = /^https?:\/\/(?:www[.])?wildberries[.]ru\/catalog\/([0-9]{1,64})\/detail[.]aspx\/?(?:[?#].*)?$/u;
    const digits = /^[0-9]{1,64}$/u.test(value) ? value : route.exec(value)?.[1];
    return digits?.replace(/^0+/u, "") || "";
  }

  function verification(raw) {
    const source = sourceId(raw.source);
    if (!source || !record(raw.card)) return null;
    const article = source === "wildberries" ? wildberriesId(raw.product_id_or_url) : "";
    const product = token(raw.product_id_or_url) || safeUrl(source, raw.product_id_or_url) || article;
    const requested = (value, id) => id !== "" && (typeof value === "string" || Number.isSafeInteger(value))
      && String(value) === id;
    let card = raw.card;
    if (source === "wildberries" && Array.isArray(card.items)) {
      const matches = card.items.filter(row => record(row) && requested(row.nm_id, article));
      card = matches.length === 1 ? matches[0] : {};
    } else if (source === "detsky_mir" && record(card.product)) {
      card = requested(card.product.product_id, product) ? card.product : {};
    }
    const check = raw.price_verification;
    const condition = label(check?.price_kind || card.price_kind, 40);
    const { currency, rubles } = quoteCurrency(source, card.currency);
    const regular = rubles && [check?.price_kind, card.price_kind].every(kind => kind == null || kind === "" || kind === "regular");
    const sticker = price(source === "ozon" ? card.price ?? card.price_rub : card.price_rub);
    const observed = regular ? price(check?.observed_price_rub) : null;
    const expected = price(check?.expected_price_rub);
    const delta = expected && observed && Number.isFinite(check.delta_rub) ? check.delta_rub : null;
    // compare_verify_offer keeps a sub-rouble tolerance on the wire. A positive exact claim also needs
    // the original card amount, not an observed value copied into the card on replay.
    let matches = null;
    if (expected && observed) {
      if (check.matches === false || expected !== observed || (delta != null && delta !== 0)) matches = false;
      else if (check.matches === true && delta === 0 && sticker === expected) matches = true;
    }
    // A conditional card amount is evidence of that condition, not confirmation of the ordinary offer.
    const conditionalRub = rubles && !regular ? price(card.price_rub) : null;
    const foreignSticker = source === "yandex_market" && currency && !rubles ? sticker : null;
    const status = raw.identity_verification?.match?.status;
    const offerCard = offer({ source, title: card.title || card.name, brand: card.brand,
      product_id: article || token(product), variant_id: card.variant_id || card.sku_id,
      price_rub: regular ? sticker : null,
      price_kind: condition, price_native: conditionalRub ?? card.price_native ?? foreignSticker,
      currency: conditionalRub ? "rub" : card.currency,
      price_with_subscription_rub: card.price_with_subscription_rub ?? card.price_with_plus,
      image_url: card.image_url || card.image, url: card.url || product,
      in_stock: source === "pyaterochka" ? card.is_available ?? card.in_stock : card.in_stock,
      observed_at: card.observed_at || card.meta?.observed_at, identity: raw.identity_verification?.observed || card.identity,
      unit_price_unit: card.unit_price_unit, unit_price_rub: card.unit_price_rub, package_quantity: card.package_quantity });
    if (source === "wildberries") {
      // Legacy flat v1 cards lost the count: false could mean either zero or unknown.
      const qty = card.total_quantity;
      if (requested(card.nm_id, article) && (card.product_id == null || requested(card.product_id, article))
          && Number.isSafeInteger(qty) && qty >= 0 && card.in_stock === (qty > 0)) {
        offerCard.nm_id = card.nm_id;
        offerCard.total_quantity = qty;
      } else {
        offerCard.in_stock = null;
      }
    }
    if (source === "pyaterochka") {
      // A multi-buy or loyalty quote is display-only, never the sticker used for exact verification.
      const promo = label(card.promo_condition);
      offerCard.card_price_rub = rubles && promo && offerCard.in_stock !== false ? price(card.card_price_rub) : null;
      offerCard.promo_condition = offerCard.card_price_rub == null ? "" : promo;
    }
    return { source, product_id_or_url: product, card: offerCard,
      price_verification: { expected_price_rub: expected, observed_price_rub: observed, price_kind: condition,
        matches, delta_rub: delta },
      identity_verification: { match: { status: ["exact", "likely", "mismatch"].includes(status) ? status : "unknown" } } };
  }

  /** @typedef {{query: string, quantity: number, unit: string}} PlanLine */
  /** @typedef {{v: 1, tool: string, data: NonNullable<ReturnType<typeof catalog>
   *   | ReturnType<typeof verification> | ReturnType<typeof basketResult>>, plan: PlanLine[]}} ShoppingV1 */
  /** @returns {ShoppingV1 | null} Unknown envelopes and over-budget replies remain inspectable outside this view. */
  function project(tool, raw, args = {}) {
    if (!record(raw) || (raw.schema_version != null && raw.schema_version !== 1)) return null;
    const input = list(args?.items);
    const data = tool === names.prices ? catalog(raw) : tool === names.basket ? basketResult(raw, input)
      : tool === names.verify ? verification(raw) : null;
    if (!data) return null;
    const typed = tool === names.basket && input.length === data.items.length && input.length >= 2
      && input.every((row, i) => record(row) && positive(row.quantity, row.unit)
        && query(row.query) && query(row.query) === data.items[i].query);
    const plan = typed ? input.map(({ query, quantity, unit }) => ({ query: query.trim(), quantity, unit })) : [];
    const view = { v: 1, tool, data, plan };
    return bounded(JSON.stringify(view)) ? view : null;
  }

  function readTool({ phase, toolName, block }) {
    if (phase !== "result" || block?.kind !== "tool-result" || block.name !== toolName || block.isError !== false) return null;
    const content = list(block.content);
    if (content.length !== 1 || content[0]?.type !== "text") return null;
    // Both native tool/result and nested tool/ptc-dispatch save MCP’s JSON text, not execution-local values.
    return project(toolName, parse(content[0].text), parse(block.call?.argsRaw, maxInput));
  }

  function readCommand(text) {
    const view = parse(text);
    return view?.v === 1 ? project(view.tool, view.data, { items: view.plan }) : null;
  }

  function legacyText(block) {
    const parts = list(block?.content);
    const text = parts.length === 1 && parts[0]?.type === "text" ? parts[0].text : null;
    if (!bounded(text, 4096) || block.isError !== false) return "";
    const trimmed = text.trim();
    if (trimmed.startsWith("{") || trimmed.startsWith("[")) return "";
    return privateText.test(trimmed.replace(/[\r\n]/gu, " ")) ? "" : trimmed;
  }

  // END_BLOCK_WIRE

  // START_BLOCK_PRESENTATION
  // Register dictionaries as one owned locale effect; labels re-render with the host’s language.
  const translations = [
    ["locale","en-US","ru-RU","zh-CN"],
    ["products","Compare offers","Сравнение предложений","比较报价"],
    ["basket","Shopping basket","Корзина","购物篮"],
    ["verification","Product check","Проверка карточки","核对商品"],
    ["shopping","Shopping","Покупки","购物"],
    ["unknown","Unknown","Нет данных","未知"],
    ["partial","Partial results","Не все магазины ответили","结果不完整"],
    ["missing","No matching offer","Нет сопоставимого предложения","暂无匹配报价"],
    ["limited","Some results omitted","Часть результатов не показана","部分结果已省略"],
    ["details","Offer details","Подробнее","报价详情"],
    ["inspect","Inspect tool result","Исходный ответ","检查工具结果"],
    ["fallback","No supported card for this result. See the original reply.","Карточка недоступна. См. исходный ответ.","此结果没有兼容的卡片。请查看原始回复。"],
    ["pending","Checking prices…","Запрашиваем цены…","正在查询价格…"],
    ["done","See the new result in chat. This quote is unchanged.","Новый ответ в чате. Этот расчёт не изменён.","请在对话中查看新结果。原报价保持不变。"],
    ["failed","No update. Check access or ask for a fresh comparison.","Нет обновления. Проверьте доступ или запросите новое сравнение.","未更新。请检查权限或重新比较。"],
    ["paused","Source paused. Follow the instructions in the original answer before retrying.","Источник приостановлен. Перед повтором см. инструкции в исходном ответе.","来源已暂停。重试前请查看原始结果中的说明。"],
    ["winner","Best comparable","Лучшее из сопоставимых","最优可比报价"],
    ["more","More offers","Другие предложения","更多报价"],
    ["view","Open product","Открыть товар","查看商品"],
    ["photo","Photo","Фото","图片"],
    ["external","Load an external product photo","Загрузить фото с сайта магазина","加载外部商品图片"],
    ["noPhoto","Photo unavailable","Нет фото","无图片"],
    ["price","Regular","Обычная цена","常规价"],
    ["priceUnknown","Regular price unknown","Обычная цена неизвестна","常规价未知"],
    ["conditional","Conditional","С условием","有条件价格"],
    ["wallet","Wallet","Кошелёк","钱包价"],
    ["card","Card","По карте","卡价"],
    ["cash","Cash","Наличные","现金价"],
    ["subscription","Yandex Pay","Яндекс Пэй","Yandex Pay"],
    ["landed","With estimated duty","С оценкой пошлины","含预计关税"],
    ["pack","Pack","Фасовка","包装"],
    ["unit","Per unit","За единицу","单位价"],
    ["pcs","pcs","шт.","件"],
    ["package","packs","уп.","包"],
    ["kg","kg","кг","千克"],
    ["g","g","г","克"],
    ["ml","ml","мл","毫升"],
    ["l","L","л","升"],
    ["stockUnknown","Stock unknown","Наличие неизвестно","库存未知"],
    ["inStock","In stock","В наличии","有货"],
    ["sold","Out of stock","Нет в наличии","缺货"],
    ["unchecked","Not verified","Не проверено","未核实"],
    ["verify","Check card","Проверить","核对详情"],
    ["variant","Variant","Вариант","规格"],
    ["reported","As listed, unverified","По данным магазина, без проверки","商家标注，未核实"],
    ["model","Model","Модель","型号"],
    ["storage","Storage","Накопитель","存储"],
    ["memory","Memory","Память","内存"],
    ["capacity","Capacity","Объём","容量"],
    ["color","Color","Цвет","颜色"],
    ["size","Size","Размер","尺寸"],
    ["checked","Price matches","Цена совпадает","价格一致"],
    ["changed","Price differs","Цена отличается","价格不同"],
    ["delta","Price change","Изменение цены","价格变动"],
    ["notChecked","Price not confirmed","Цена не подтверждена","价格未核实"],
    ["expected","Compared with","Цена из поиска","搜索价格"],
    ["match","Attributes","Характеристики","属性"],
    ["exact","Exact match","Совпадают","完全一致"],
    ["likely","Likely match","Вероятно совпадают","可能一致"],
    ["mismatch","Different","Различаются","不匹配"],
    ["compare","Compare again","Сравнить снова","重新比较"],
    ["store","Store","Магазин","商店"],
    ["all","Original stores","Исходные магазины","原选商店"],
    ["alternatives","Find alternatives","Альтернативы","查找替代品"],
    ["split","Across stores","По магазинам","各商店合计"],
    ["partialTotal","Matched items only","Только найденные позиции","仅匹配商品"],
    ["savings","Split savings","Экономия при разделении","分单节省"],
    ["single","One store","Один магазин","单一商店"],
    ["before","Items only · delivery not included","Только товары · без доставки","仅商品，不含配送费"],
    ["delivery","Delivery","Доставка","配送"],
    ["minimum","Minimum order","Минимум заказа","最低订单"],
    ["fees","Service fees","Сборы","服务费"],
    ["total","Total","Итого","合计"],
    ["selected","Selected quote","Выбранный расчёт","所选报价"],
    ["notSelected","No unambiguous checkout. Request a new quote.","Состав заказа не подтверждён. Запросите новый расчёт.","无法确认所选订单，请重新询价。"],
    ["baseGoods","Before basket discounts","До скидок на корзину","购物篮折扣前"],
    ["replacedTier","Replaced tier quote","Цена за количество не применена","未采用的阶梯价"],
    ["standardGoods","Standard goods","Стандартная стоимость товаров","标准商品金额"],
    ["vsStandardGoods","Saving vs standard goods","Экономия на товарах","比标准商品金额节省"],
    ["discount","Applied discount","Применённая скидка","已用折扣"],
    ["promo_loyalty","Loyalty","Карта лояльности","会员"],
    ["promo_subscription","Subscription","Подписка","订阅"],
    ["promo_payment","Payment method","Способ оплаты","支付方式"],
    ["promo_first_order","First order","Первый заказ","首单"],
    ["promo_multi_buy","Multi-buy","За количество","多件折扣"],
    ["promo_wholesale","Bulk price","Оптовая цена","批量价格"],
    ["promo_conditional","Conditional","По условию","条件折扣"],
    ["promo_mix_match","Mix and match","Набор разных товаров","混合搭配"],
    ["promo_bundle","Bundle","Набор","套装"],
    ["promo_threshold","Order threshold","За сумму заказа","满额优惠"],
    ["promo_free_item","Free item","Товар в подарок","赠品"],
    ["promo_coupon","Coupon","Купон","优惠券"],
    ["participantTotal","Eligible subtotal after discount","Сумма по акции после скидки","折后参与商品小计"],
    ["qualifyingPrice","Eligible pack or set","Цена за упаковку или набор по акции","优惠包装或套装价"],
    ["lineQuotes","Line quotes precede basket discounts","Цены позиций указаны до скидок на корзину","行金额未扣除购物篮折扣"],
    ["withFees","Estimate including fees","Оценка со сборами","含费用估算"],
    ["vsStandard","Saving vs standard checkout","Экономия к обычному расчёту","相对常规订单节省"],
    ["sku","SKU","Артикул","货号"],
    ["stores","Single-store quotes","Расчёт по магазинам","各店报价"],
    ["full","All items","Все позиции","全部商品"],
    ["supply","Available units","Доступно к покупке","可购数量"],
    ["sale","Sale units","Единиц продажи","销售单位"],
    ["purchased","Quoted quantity","К покупке","报价数量"],
    ["surplus","Extra","Сверх запроса","多余"],
    ["tier","Online tier from","Онлайн-цена от","在线阶梯价起购量"],
    ["estimate","Estimate","Оценка","预估"],
    ["substitution","Substitution","Замена","替代品"],
    ["caveat","See the original answer for limitations.","См. ограничения в исходном ответе.","请查看原始回复中的限制。"],
    ["quantity","Quantity","Количество","数量"],
    ["increase","Increase","Увеличить","增加"],
    ["decrease","Decrease","Уменьшить","减少"],
    ["remove","Remove","Убрать","移除"],
    ["minimumLines","At least two lines","Минимум две позиции","至少两项"],
    ["choose","Change product","Изменить товар","更换商品"],
    ["removed","Removed from draft","Исключено из черновика","已从草稿移除"],
    ["restore","Restore","Вернуть","恢复"],
    ["search","Search text","Что искать","搜索词"],
    ["hint","Search hint only, not a guaranteed SKU.","Уточнение поиска не гарантирует конкретный артикул.","仅用于搜索，不保证匹配特定商品。"],
    ["draft","Draft changes · displayed prices are still the previous quote","Черновик · цены пока из предыдущего расчёта","草稿更改，仍显示上次报价"],
    ["invalid","Check the product names and quantities.","Проверьте названия и количество.","请检查商品名和数量。"],
    ["legacy","For quantity controls, ask for a basket with explicit quantities and units.","Чтобы изменить количество, запросите корзину с количеством и единицами измерения.","如需修改数量，请指定每项数量和单位。"],
    ["recalc","Recalculate","Пересчитать","重新计算"],
    ["reset","Reset draft","Сбросить","重置草稿"],
    ["newQuote","New quote","Новый расчёт","新报价"],
    ["readOnly","Read-only · no order will be placed","Только расчёт · без заказа","只读，不会下单"],
    ["pickup","Pickup","Самовывоз","自提"],
    ["other","Other fees","Прочие сборы","其他费用"],
    ["smallFee","Small-order fee","Доплата за малый заказ","小额订单附加费"],
    ["savingsNet","Net savings","Экономия с доставкой","净节省"],
    ["lines","Items","Позиции","商品"],
    ["beforeFees","Goods","Товары","商品额"],
    ["plans","Including fees · estimates","С учётом сборов · оценка","含费用估算"],
    ["partialPlan","Incomplete comparison","Неполное сравнение","比较不完整"],
    ["manual","Manual rate","Ручной тариф","手动费率"],
    ["confirmed","Reported rate","Указанный тариф","所报费率"],
    ["fetched","Fetched","Получено","获取于"],
    ["answered","Source replied","Ответ магазина","来源回复于"],
    ["stale","Stale","Устарело","已过时"],
    ["expired","Expired","Срок истёк","已过期"],
    ["cache","Cached","Из кэша","缓存"],
    ["checkFailed","Card check failed","Проверка не удалась","核验失败"],
    ["checkMismatch","Card differs","Данные не совпали","商品信息不同"],
    ["identityOk","Attributes confirmed","Характеристики подтверждены","属性已核实"],
    ["availableCard","Listed on card","На карточке в наличии","详情页显示有货"],
    ["availableNo","Card: out of stock","На карточке нет в наличии","详情页显示缺货"],
  ];
  const dictionaries = Object.fromEntries(["en", "ru", "zh"].map((locale, i) => [
    locale, Object.fromEntries(translations.map(row => [row[0], row[i + 1]])),
  ]));

  const styles = [
    ".rm-shop{container-type:inline-size;min-width:0;max-width:100%;margin:6px 0;color:var(--dsw-alias-label-primary);font:inherit;font-size:14px;line-height:1.45;overflow-wrap:anywhere;white-space:normal}",
    ".rm-shop *{box-sizing:border-box}",
    ".rm-shop .rm-frame{border:1px solid var(--dsw-alias-border-l2);border-radius:14px;background:var(--dsw-alias-bg-base);overflow:hidden}",
    ".rm-shop .rm-head,.rm-shop .rm-pair,.rm-shop .rm-actions,.rm-shop .rm-wrap{display:flex;align-items:center;gap:6px;flex-wrap:wrap;min-width:0}",
    ".rm-shop .rm-head,.rm-shop .rm-pair,.rm-shop .rm-actions{justify-content:space-between}",
    ".rm-shop .rm-head,.rm-shop .rm-foot,.rm-shop .rm-note,.rm-shop .rm-disclosure{padding:8px 12px}",
    ".rm-shop .rm-head{font-weight:600;line-height:1.4}",
    ".rm-shop .rm-title{display:flex;align-items:center;gap:7px;min-width:0}",
    ".rm-shop .rm-title svg{flex:none}",
    ".rm-shop .rm-foot{border-top:1px solid var(--dsw-alias-border-l1);display:grid;gap:8px}",
    ".rm-shop .rm-frame>article,.rm-shop .rm-item,.rm-shop .rm-extra>article,.rm-shop .rm-block{padding:10px 12px;border-top:1px solid var(--dsw-alias-border-l1)}",
    ".rm-shop .rm-block,.rm-shop .rm-rich,.rm-shop .rm-info,.rm-shop .rm-item{display:grid;gap:8px;min-width:0}",
    ".rm-shop .rm-row{display:grid;grid-template-columns:minmax(0,1fr) minmax(110px,36%);gap:8px;align-items:start}",
    ".rm-shop .rm-info{gap:3px}.rm-shop .rm-money{text-align:right;min-width:0;font-variant-numeric:tabular-nums}",
    ".rm-shop .rm-value{font-size:17px;line-height:1.35;letter-spacing:-.02em;font-weight:650;font-variant-numeric:tabular-nums}",
    ".rm-shop .rm-name{font-weight:550;color:inherit}.rm-shop a.rm-name{text-decoration:underline;text-underline-offset:3px;text-decoration-thickness:1px;text-decoration-color:var(--dsw-alias-border-l3)}",
    ".rm-shop .rm-meta,.rm-shop .rm-tag,.rm-shop .rm-chip,.rm-shop summary{font-size:12px;line-height:1.5;font-variant-numeric:tabular-nums}",
    ".rm-shop .rm-meta{color:var(--dsw-alias-label-secondary)}",
    ".rm-shop .rm-tag,.rm-shop .rm-chip{padding:2px 7px;border-radius:7px;font-weight:550;background:var(--dsw-alias-interactive-bg-hover)}",
    ".rm-shop .rm-ok{color:var(--dsw-alias-label-primary);background:var(--dsw-alias-state-success-tertiary)}",
    ".rm-shop .rm-warn{color:var(--dsw-alias-label-primary);background:var(--dsw-alias-state-warn-tertiary)}",
    ".rm-shop [data-winner]{box-shadow:inset 3px 0 var(--dsw-alias-state-success-primary)}",
    ".rm-shop .rm-summary{background:var(--dsw-alias-interactive-bg-hover);display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,128px),1fr));gap:10px;padding:10px 12px}",
    ".rm-shop .rm-summary .rm-value{font-size:20px}",
    ".rm-shop .rm-breakdown{display:grid;gap:5px;padding:10px 12px;background:var(--dsw-alias-bg-layer-1);border-radius:10px}",
    ".rm-shop .rm-line{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:6px;align-items:center}",
    ".rm-shop .rm-counter{display:flex;align-items:center;gap:4px;flex-wrap:wrap}",
    ".rm-shop :is(button,input,select){font:inherit;font-size:13px;color:inherit;background:var(--dsw-alias-bg-base);border:1px solid var(--dsw-alias-border-l2);border-radius:8px;min-height:32px;min-width:0;max-width:100%;padding:4px 9px}",
    ".rm-shop :is(button,select,summary){cursor:pointer}.rm-shop :is(button,input,select):disabled{opacity:.55;cursor:not-allowed}",
    ".rm-shop .rm-counter input{width:64px;text-align:center;font-variant-numeric:tabular-nums;padding:4px}",
    ".rm-shop .rm-counter button{width:32px;font-weight:600;font-size:16px;line-height:1}",
    ".rm-shop .rm-counter .rm-meta{margin-inline:3px}.rm-shop .rm-edit{display:grid;gap:6px;padding-block-start:7px}",
    ".rm-shop .rm-edit input{width:100%}.rm-shop [aria-invalid=true]{border-color:var(--dsw-alias-state-error-primary)}",
    ".rm-shop .rm-primary{font-weight:550;padding-inline:14px;color:var(--dsw-alias-label-primary-foreground);background:var(--dsw-alias-button-primary-fill);border-color:transparent}",
    ".rm-shop .rm-quiet{background:transparent;border-color:transparent;color:var(--dsw-alias-label-secondary);font-size:12px;padding-inline:4px}",
    ".rm-shop .rm-alert{color:var(--dsw-alias-state-error-primary)}",
    ".rm-shop :focus-visible{outline:2px solid var(--dsw-alias-button-primary-fill);outline-offset:2px}",
    ".rm-shop :is(button:not(:disabled),a,summary):hover{background:var(--dsw-alias-interactive-bg-hover)}",
    ".rm-shop button.rm-primary:not(:disabled):hover{background:var(--dsw-alias-button-primary-hover)}",
    ".rm-shop details>summary{color:var(--dsw-alias-label-secondary);padding:4px 0;min-height:26px}",
    ".rm-shop .rm-extra>summary{padding:8px 12px;border-top:1px solid var(--dsw-alias-border-l1)}",
    ".rm-shop .rm-photo{display:flex;gap:5px;align-items:center}.rm-shop img{display:block;width:84px;height:84px;object-fit:contain;border-radius:10px}",
    ".rm-shop progress{display:block;width:100%;height:4px;accent-color:var(--dsw-alias-button-primary-fill)}",
    ".rm-shop .rm-aside{display:grid;justify-items:end;gap:7px;align-content:start}.rm-shop .rm-aside .rm-wrap{justify-content:flex-end}",
    ".rm-shop .rm-meta:empty,.rm-shop .rm-wrap:empty{display:none}.rm-shop .rm-detail[open]{flex:1 0 100%}.rm-shop details[open] summary{font-weight:550}",
    ".rm-shop .rm-summary>div{display:flex;flex-direction:column;justify-content:space-between;gap:3px}.rm-shop .rm-removed{display:flex;align-items:center;justify-content:space-between}",
    ".rm-shop .rm-quiet{min-height:30px;padding:2px 6px}.rm-shop .rm-title span{min-width:0}.rm-shop .rm-info>.rm-name{justify-self:start}",
    "@media(pointer:coarse){.rm-shop input,.rm-shop select{font-size:16px}.rm-shop :is(button,input,select){min-height:36px}}",
    "@container (max-width:385px){.rm-shop .rm-row{grid-template-columns:1fr;gap:5px}.rm-shop .rm-aside{display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap}.rm-shop .rm-money{text-align:left;display:flex;align-items:baseline;gap:6px;flex-wrap:wrap}.rm-shop .rm-actions{justify-content:flex-start}.rm-shop .rm-primary{flex:1}.rm-shop .rm-summary{grid-template-columns:1fr 1fr}.rm-shop .rm-value{font-size:16px}}",
    "@container (max-width:245px){.rm-shop .rm-line,.rm-shop .rm-summary{grid-template-columns:1fr}.rm-shop .rm-head,.rm-shop .rm-foot,.rm-shop .rm-item,.rm-shop .rm-frame>article{padding:9px}}",
  ].join("");

  // Keep the Host branch free of React. DSH materializes the classic entry once per browser module table.
  let React, h;
  const box = (cls, ...children) => h("div", { className: `rm-${cls}` }, ...children);
  const meta = (...children) => h("span", { className: "rm-meta" }, ...children);
  const badge = (text, mood = "") => h("span", { className: `rm-tag ${mood ? `rm-${mood}` : ""}` }, text);
  const button = (text, onClick, props = {}) => h("button", { type: "button", onClick, ...props }, text);
  const stores = { metro: "METRO", wildberries: "Wildberries", ozon: "Ozon", yandex_market: "Яндекс Маркет",
    vkusvill: "ВкусВилл", globus: "Глобус", magnit: "Магнит", lenta: "Лента", auchan: "Ашан",
    pyaterochka: "Пятёрочка", perekrestok: "Перекрёсток", av: "Азбука вкуса", dixy: "Дикси",
    lavka: "Яндекс Лавка", yandex_eda: "Яндекс Еда", dns: "DNS" };
  const storeName = name => Object.hasOwn(stores, name) ? stores[name] : name;
  const store = item => [storeName(item.source), item.store_key && `#${item.store_key}`].filter(Boolean).join(" · ");
  const numbers = new Map();
  function amount(t, value) {
    if (value == null) return t("unknown");
    const locale = t("locale");
    if (!numbers.has(locale)) numbers.set(locale, new Intl.NumberFormat(locale, { maximumFractionDigits: 20 }));
    return value !== 0 && Math.abs(value) < 1e-20 ? String(value) : numbers.get(locale).format(value);
  }
  const rub = (t, value) => value == null ? t("unknown") : `${amount(t, value)} ₽`;
  const stat = (title, value) => box("pair", meta(title), h("span", null, value));
  const unit = (t, value, kind) => `${amount(t, value)} ${t(kind)}`;
  const small = text => h("span", { className: "rm-chip" }, text);
  const gap = values => values.filter(Boolean).join(" · ");
  function glyph(kind) {
    const d = kind === "photo" ? "M2 5h16v12H2zM2 14l5-5 5 5 2-2 4 4M13 8h1"
      : kind === "basket" ? "M2 8h16l-2 9H4L2 8Zm4 0 3-5m5 5-3-5M8 11v3m4-3v3"
        : "M4 15V9m6 6V4m6 11V7M2 18h16";
    return h("svg", { width: 17, height: 17, viewBox: "0 0 20 20", "aria-hidden": true, fill: "none",
      stroke: "currentColor", strokeWidth: 1.6, strokeLinecap: "round", strokeLinejoin: "round" }, h("path", { d }));
  }

  function Photo({ row, t }) {
    const [state, setState] = React.useState("off");
    if (state === "error") return meta(t("noPhoto"));
    if (state === "off") return button([h("span", { key: "mark" }, glyph("photo")), t("photo")], () => setState("on"),
      { className: "rm-photo", title: t("external"), "aria-label": `${t("external")}: ${row.title}` });
    return h("img", { src: row.image_url, alt: row.title, width: 84, height: 84, loading: "lazy",
      crossOrigin: "anonymous", referrerPolicy: "no-referrer", onError: () => setState("error") });
  }

  function detailTime(t, row) {
    const fetched = row.freshness?.fetched_at;
    const time = fetched || row.observed_at;
    return time ? meta(`${t(fetched ? "fetched" : "answered")} `,
      h("time", { dateTime: time, title: time }, time.replace(/[.][0-9]+/u, "").replace("T", " ").replace("Z", " UTC"))) : null;
  }

  function availability(t, row) {
    const info = row.freshness;
    if (info?.card_in_stock === false) return t("availableNo");
    if (info?.card_in_stock === true) return t("availableCard");
    return t(row.in_stock == null ? "stockUnknown" : row.in_stock ? "inStock" : "sold");
  }

  function badges(t, row) {
    const info = row.freshness;
    const signal = [info?.status, info?.price_status, info?.stock_status];
    const check = info?.verification_status;
    const text = check === "verification_failed" ? "checkFailed" : check === "verification_mismatch" ? "checkMismatch"
      : check === "card_verified" && info.price_verified && row.price_rub != null ? "checked" : "unchecked";
    return box("wrap", text === "unchecked" ? meta(t(text), " ·") : badge(t(text), text === "checked" && !limited(info) ? "ok" : "warn"),
      signal.includes("expired") ? badge(t("expired"), "warn") : signal.includes("stale") ? badge(t("stale"), "warn") : null,
      info?.cache_hit ? badge(t("cache")) : null, meta(availability(t, row)));
  }

  function identityNotes(t, row) {
    const id = row.identity;
    const details = [id.model && `${t("model")}: ${id.model}`, row.variant_id && `${t("variant")}: ${row.variant_id}`,
      ...Object.entries(id.variant_attributes ?? {}).map(([key, value]) => `${t(key)}: ${value}`)];
    if (!gap(details)) return null;
    return meta(`${t(row.freshness?.identity_verified ? "identityOk" : "reported")}: ${gap(details)}`);
  }

  function prices(t, row) {
    const condition = row.price_kind;
    // Eda and Lavka combine different conditions in the same legacy field. Only Market identifies Pay.
    const subscription = t(row.source === "yandex_market" ? "subscription" : "conditional");
    const note = condition === "subscription" ? subscription
      : ["wallet", "card", "cash"].includes(condition) ? t(condition) : condition || t("conditional");
    const regular = row.price_rub;
    const native = row.price_native;
    const currency = row.currency;
    const displayNative = native != null && currency && (currency !== "rub" || (condition && condition !== "regular"));
    const quoted = currency === "rub" ? rub(t, native) : `${amount(t, native)} ${currency.toUpperCase()}`;
    return box("money",
      regular == null ? meta(t("priceUnknown")) : box("value", rub(t, regular)),
      row.card_price_rub == null ? null : box("meta", gap([t("conditional"), row.promo_condition, rub(t, row.card_price_rub)])),
      row.unit_price_rub == null ? null : box("meta", `${rub(t, row.unit_price_rub)} / ${t(row.unit_price_unit)}`),
      row.price_with_subscription_rub == null ? null : box("meta", `${subscription} · ${rub(t, row.price_with_subscription_rub)}`),
      displayNative ? box("meta", gap([condition && condition !== "regular" ? note : "", quoted])) : null,
      row.landed_price_rub == null ? null : box("meta", `${t("landed")} · ${rub(t, row.landed_price_rub)}`));
  }

  function productLink(row, t) {
    const name = row.title || row.product_id || t("unknown");
    return row.url ? h("a", { className: "rm-name", href: row.url, target: "_blank",
      rel: "noopener noreferrer", referrerPolicy: "no-referrer", title: t("view") }, name, "\u00a0↗")
      : h("span", { className: "rm-name" }, name);
  }

  function packageInfo(t, row) {
    const pack = row.package_quantity == null ? "" : unit(t, row.package_quantity, row.unit_price_unit);
    return gap([row.brand || row.identity.brand, pack]);
  }

  function offerSummary(row, t, best, checked, actions) {
    const details = identityNotes(t, row);
    const info = packageInfo(t, row);
    return box("row", box("info",
      box("wrap", small(store(row)), info && meta(info), best ? badge(t("winner"), "ok") : null),
      productLink(row, t), checked ? meta(availability(t, row)) : badges(t, row),
      box("wrap", details ? h("details", null, h("summary", null, t("details")), details) : null, detailTime(t, row))),
      box("aside", prices(t, row), actions));
  }

  function offerActions(row, index, t, send, busy) {
    return box("wrap", row.image_url ? h(Photo, { key: row.image_url, row, t }) : null,
      send && (row.product_id || row.url) ? button(t("verify"), () => send({ action: "verify", index }),
        { disabled: busy, "aria-label": `${t("verify")}: ${row.title || row.product_id}` }) : null);
  }

  function sourcePicker(t, entries, value, choose, busy) {
    if (entries.length < 2) return null;
    return h("label", { className: "rm-wrap" }, meta(t("store")),
      h("select", { value, onChange: e => choose(e.currentTarget.value), disabled: busy },
        h("option", { value: "" }, t("all")), [...new Set(entries)].map(name => h("option", { key: name, value: name }, storeName(name)))));
  }

  function Offers({ view: { data }, send, busy, t }) {
    const [source, choose] = React.useState("");
    const picked = winner(data);
    const missing = data.source_outcomes.filter(row => row.status && row.status !== "ok").map(row => row.source);
    const cards = data.offers.map((row, index) =>
      h("article", { key: index, className: "rm-rich", "data-winner": picked === index ? "comparable" : undefined },
        offerSummary(row, t, picked === index, false, offerActions(row, index, t, send, busy))));
    // If the like-for-like choice is not in the first screen, make it visible without reordering the quote.
    const shown = picked >= 4 ? [...cards.slice(0, 3), cards[picked]] : cards.slice(0, 4);
    const rest = cards.filter(card => !shown.includes(card));
    return h(React.Fragment, null,
      missing.length ? box("note", meta(`${t("partial")}: ${missing.map(storeName).join(", ")}`)) : null,
      shown.length ? shown : box("note", t("missing")),
      rest.length ? h("details", { className: "rm-extra" }, h("summary", null, `${t("more")} · ${rest.length}`), rest) : null,
      data.total_offers > cards.length ? box("note", meta(t("limited"))) : null,
      send && data.query ? box("foot", box("actions", sourcePicker(t, data.sources_queried, source, choose, busy),
        button(t("compare"), () => send({ action: "compare", ...(source ? { source } : {}) }), { disabled: busy }))) : null);
  }

  function Verification({ view: { data }, t }) {
    const price = data.price_verification;
    const status = data.identity_verification.match.status;
    const label = price.matches == null ? "notChecked" : price.matches ? "checked" : "changed";
    return h("article", { className: "rm-rich" }, offerSummary(data.card, t, false, true, offerActions(data.card, 0, t)),
      box("wrap", badge(t(label), price.matches ? "ok" : "warn"), meta(`${t("match")}: ${t(status)}`)),
      price.delta_rub ? stat(t("delta"), `${price.delta_rub > 0 ? "+" : ""}${rub(t, price.delta_rub)}`) : null,
      price.expected_price_rub == null ? null : stat(t("expected"), rub(t, price.expected_price_rub)));
  }

  function checkoutSummary(t, checkout, delivery, figure) {
    if (!checkout.selected.length) return box("note", badge(t("notSelected"), "warn"));
    const plan = delivery?.plans[0];
    const goods = plan ? plan.goods_rub : checkout.personalized_goods_rub;
    return h(React.Fragment, null,
      box("summary", figure(t("beforeFees"), goods),
        plan ? figure(t("withFees"), checkout.total_rub) : null,
        checkout.standard_goods_rub == null ? null : figure(t("standardGoods"), checkout.standard_goods_rub),
        checkout.goods_savings_rub == null ? null : figure(t("vsStandardGoods"), checkout.goods_savings_rub),
        checkout.net_savings_rub == null ? null : figure(t("vsStandard"), checkout.net_savings_rub)),
      box("note", box("wrap", badge(t("selected")), checkout.complete ? null : badge(t("partialPlan"), "warn"),
        meta(plan ? t("lineQuotes") : gap([t("lineQuotes"), t("before")])))));
  }

  function discounts(t, order) {
    if (!order.applications.length && order.base_goods_rub === order.goods_rub && !order.omitted_applications) return null;
    return box("rich",
      order.before_discounts_rub === order.base_goods_rub ? null : stat(t("replacedTier"), rub(t, order.base_goods_rub)),
      stat(t("baseGoods"), rub(t, order.before_discounts_rub)),
      ...order.applications.map(entry => {
        const participants = entry.participants.map(p => `${gap([p.product_id, p.variant_id])} × ${p.sale_units}`);
        return box("info", stat(gap([t("discount"), t(`promo_${entry.kind}`)]), `−${rub(t, entry.discount_rub)}`),
          participants.length ? meta(participants.join(", ")) : null,
          entry.conditional_price_rub == null ? null : stat(t("qualifyingPrice"), rub(t, entry.conditional_price_rub)),
          entry.total_rub == null ? null : stat(t("participantTotal"), rub(t, entry.total_rub)));
      }), order.omitted_applications ? meta(t("limited")) : null);
  }

  function orderSummary(t, group, selected) {
    const order = selected?.find(row => sameAssignment(group, row));
    return box("breakdown", box("pair", h("strong", null, store(group)),
      meta(`${t("lines")} · ${group.lines.join(", ")}`)),
      order ? discounts(t, order) : null,
      stat(t("beforeFees"), rub(t, group.goods_rub)), stat(t("minimum"), rub(t, group.min_order_rub)),
      stat(gap([t(group.method || "delivery"), t(group.provenance)]), rub(t, group.fee_rub)),
      stat(t("fees"), rub(t, group.service_fee_rub)),
      group.small_order_fee_rub === 0 ? null : stat(t("smallFee"), rub(t, group.small_order_fee_rub)),
      group.other_fee_rub === 0 ? null : stat(t("other"), rub(t, group.other_fee_rub)),
      stat(t("total"), rub(t, group.total_rub)));
  }

  function delivery(t, report, checkout) {
    if (checkout && !checkout.selected.length) return null;
    if (checkout && !report) return box("block", ...checkout.selected.map(order => box("breakdown",
      box("pair", h("strong", null, store(order)), meta(`${t("lines")} · ${order.lines.map(row => row.line).join(", ")}`)),
      discounts(t, order), stat(t("beforeFees"), rub(t, order.goods_rub)))), meta(t("before")));
    if (!report) return box("note", meta(`${t("delivery")} / ${t("minimum")} / ${t("fees")} · ${t("unknown")}`));
    const plans = [...report.plans, report.unpriced].filter(Boolean);
    return box("block", box("pair", h("strong", null, t("plans")),
      report.complete ? null : badge(t("partialPlan"), "warn")), plans.length ? plans.map((plan, i) =>
      h("details", { key: i, open: i === 0 }, h("summary", null,
        gap([checkout && i === 0 && t("selected"), plan.groups.map(store).join(" + "), `${t("total")}: ${rub(t, plan.total_rub)}`])),
      box("rich", ...plan.groups.map(group => orderSummary(t, group, i === 0 ? checkout?.selected : null)),
        !report.complete || checkout?.complete === false || plan.net_savings_rub == null
          ? null : stat(t("savingsNet"), rub(t, plan.net_savings_rub))))) : meta(t("unknown")));
  }

  function quoteSummary(t, data) {
    const { best_single_store: single, split_basket_total_rub: split } = data;
    const savings = data.split_savings_rub;
    const figure = (title, value) => h("div", null, meta(title), box("value", rub(t, value)));
    if (data.checkout) return checkoutSummary(t, data.checkout, data.delivery, figure);
    return h(React.Fragment, null,
      box("summary", figure(t(data.split_complete ? "split" : "partialTotal"), split),
        figure(gap([t("single"), storeName(single)]), data.best_single_store_total_rub),
        savings == null ? null : figure(t("savings"), savings)),
      box("note", meta(t("before"))));
  }

  function storeTotals(t, data) {
    if (data.checkout || !data.single_store_totals.length) return null;
    return h("details", { className: "rm-extra" }, h("summary", null, t("stores")),
      box("block", ...data.single_store_totals.map(row => stat(
        gap([store(row), t(row.complete_coverage ? "full" : "partialTotal")]), rub(t, row.total_rub)))));
  }

  function purchaseNotes(t, item) {
    const p = item.best_offer?.purchase;
    if (!p) return null;
    return box("breakdown", box("pair",
      h("strong", null, `${t("purchased")} · ${unit(t, p.purchased_quantity, p.unit)}`),
      h("strong", null, gap([p.estimated ? t("estimate") : "", rub(t, p.line_total_rub)]))),
      meta(gap([p.sale_units == null ? null : `${t("sale")} ${amount(t, p.sale_units)}`,
        p.available_sale_units == null ? null : `${t("supply")} ${amount(t, p.available_sale_units)}`,
        p.surplus ? `${t("surplus")} ${unit(t, p.surplus, p.unit)}` : null,
        p.substitutions.length ? t("substitution") : null])),
      p.applied_min_qty == null ? null : meta(gap([`${t("tier")} ${amount(t, p.applied_min_qty)}`,
        `${t("price")} ${rub(t, p.regular_total_rub)}`])));
  }
  // END_BLOCK_PRESENTATION

  // START_BLOCK_DRAFT
  function quantities(t, row, state) {
    const { unit, index, quantity, query } = row;
    const { change, busy, count } = state;
    const increment = unit === "l" || unit === "kg" ? 0.1 : 1;
    const n = Number(quantity);
    const step = direction => Number((n + direction * increment).toFixed(6));
    const label = `${query} (${t(unit)})`;
    const stepper = (key, sign, direction) => button(sign, () => change(index, { quantity: step(direction) }),
      { "aria-label": `${t(key)}: ${label}`, disabled: busy || !positive(step(direction), unit) });
    return box("line", box("counter", stepper("decrease", "−", -1),
      h("input", { type: "number", min: ["pcs", "package"].includes(unit) ? 1 : 0.000001, max: 1000000,
        step: ["pcs", "package"].includes(unit) ? 1 : "any", value: quantity, disabled: busy,
        "aria-label": `${t("quantity")}: ${label}`, "aria-invalid": !positive(n, unit),
        onChange: e => change(index, { quantity: e.currentTarget.value }) }),
      stepper("increase", "+", 1), meta(t(unit))),
      button(t("remove"), () => change(index, null), { className: "rm-quiet", disabled: busy || count <= 2,
        "aria-label": `${t("remove")}: ${query}`, title: count <= 2 ? t("minimumLines") : t("remove") }));
  }

  function productChoice(t, row, { view, change, busy }) {
    const base = view.data.items[row.index].query;
    const titles = new Set();
    for (const store of view.data.single_store_totals) {
      const title = query(store.item_offers[base]?.title);
      if (title && title !== base) titles.add(title);
    }
    const update = e => change(row.index, { query: e.currentTarget.value });
    return box("edit",
      titles.size ? h("select", { value: titles.has(row.query) ? row.query : base, disabled: busy,
        "aria-label": `${t("choose")}: ${base}`, onChange: update },
        [base, ...titles].map(text => h("option", { key: text, value: text }, text))) : null,
      h("input", { value: row.query, type: "text", maxLength: 200, disabled: busy, onChange: update,
        "aria-label": `${t("search")}: ${base}`, "aria-invalid": !query(row.query) }), meta(t("hint")));
  }

  function lineOffer(t, row, n) {
    const p = row.purchase;
    const shelf = p && row.price_rub != null ? rub(t, row.price_rub) : "";
    const ratio = row.unit_price_rub == null ? "" : `${rub(t, row.unit_price_rub)} / ${t(row.unit_price_unit)}`;
    const sku = row.sale_units ? gap([`${t("sku")}: ${row.product_id}`, row.variant_id]) : "";
    const info = gap([sku, packageInfo(t, row), shelf, ratio]);
    return box("row", box("info",
      box("wrap", small(`${n} · ${store(row)}`), productLink(row, t)),
      info ? meta(info) : null, badges(t, row)),
      box("money", box("value", rub(t, p ? p.line_total_rub : row.line_total_rub ?? row.price_rub)),
        p ? meta(gap([p.estimated ? t("estimate") : "", unit(t, p.purchased_quantity, p.unit)])) : null,
        row.sale_units && p?.unit !== "package" ? box("meta", `${t("sale")} · ${row.sale_units}`) : null,
        p?.applied_min_qty ? box("meta", `${t("tier")} ${amount(t, p.applied_min_qty)}`) : null));
  }

  function lineItem(t, item, index, row, state) {
    const { send, busy } = state;
    const match = item.best_offer;
    const detail = row && send ? gap([t("choose"), row.query !== item.query && row.query]) : t("details");
    return h("article", { className: "rm-item", key: index, "aria-label": item.query || t("unknown") },
      match ? lineOffer(t, match, index + 1) : box("pair", h("strong", null, `${index + 1}. ${item.query || t("unknown")}`),
        meta(t(state.view.data.checkout ? "unknown" : "missing"))),
      item.sources_failed.length ? box("wrap", badge(`${t("partial")}: ${item.sources_failed.map(storeName).join(", ")}`, "warn")) : null,
      box("actions", row && send ? quantities(t, row, state) : null,
        h("details", { className: "rm-detail" }, h("summary", null, detail), box("rich",
          match ? meta(`${t("search")}: ${item.query}`) : null,
          row && send ? productChoice(t, row, state) : null,
          match ? identityNotes(t, match) : null, match ? detailTime(t, match) : null, purchaseNotes(t, item),
          box("actions", match ? offerActions(match, index, t, send, busy) : null,
            send && query(item.query) ? button(t("alternatives"), () => send({ action: "alternatives", index }),
              { disabled: busy, "aria-label": `${t("alternatives")}: ${item.query}` }) : null)))));
  }

  function Basket({ view, send, busy, t }) {
    const { data, plan } = view;
    const initial = () => plan.map((row, index) => ({ ...row, index }));
    const [lines, setLines] = React.useState(initial);
    const [source, choose] = React.useState("");
    const edited = source || lines.length !== plan.length || lines.some(row =>
      Number(row.quantity) !== plan[row.index].quantity || row.query !== plan[row.index].query);
    const invalid = lines.some(row => !query(row.query) || !positive(Number(row.quantity), row.unit))
      || new Set(lines.map(row => row.query.trim().toLowerCase())).size !== lines.length;
    function change(index, patch) {
      setLines(old => patch == null ? old.filter(row => row.index !== index)
        : old.map(row => row.index === index ? { ...row, ...patch } : row));
    }
    function recalculate() {
      if (invalid || busy || !send) return;
      send({ action: "recalculate", ...(source ? { source } : {}),
        lines: lines.map(row => ({ index: row.index, query: query(row.query), quantity: Number(row.quantity) })) });
    }
    const state = { view, change, send, busy, count: lines.length };
    return h(React.Fragment, null, quoteSummary(t, data),
      edited ? box("note", badge(t("draft"), "warn")) : null,
      data.items.map((item, i) => {
        const row = lines.find(line => line.index === i);
        if (!plan.length || row) return lineItem(t, item, i, row, state);
        const restore = () => setLines(previous => [...previous, initial()[i]].sort((a, b) => a.index - b.index));
        return h("article", { key: i, className: "rm-removed" }, meta(`${i + 1}. ${item.query} · ${t("removed")}`),
          button(t("restore"), restore, { disabled: busy }));
      }), storeTotals(t, data), delivery(t, data.delivery, data.checkout),
      data.warnings_present ? box("note", meta(t("caveat"))) : null,
      !plan.length ? box("note", meta(t("legacy"))) : !send ? null : box("foot",
        sourcePicker(t, data.sources_queried, source, choose, busy),
        invalid ? h("span", { className: "rm-alert", role: "alert" }, t("invalid")) : null,
        box("actions", meta(t("readOnly")), box("wrap",
          edited ? button(t("reset"), () => { setLines(initial()); choose(""); }, { disabled: busy }) : null,
          button(t("recalc"), recalculate, { className: "rm-primary", disabled: busy || invalid })))));
  }
  // END_BLOCK_DRAFT

  // START_BLOCK_SLOTS
  function Shopping({ view, from, t, submit, access, inspect }) {
    const [feedback, setFeedback] = React.useState("");
    const inFlight = React.useRef(false);
    const { data, tool } = view;
    const paused = data.paused || data.source_outcomes?.some(row => row.requires_user_action);
    const busy = feedback === "pending";
    async function send(edit) {
      if (!access || paused || inFlight.current) return;
      inFlight.current = true;
      setFeedback("pending");
      try {
        const reply = await submit({ v: 1, from, ...edit });
        const outcome = reply?.ok && reply.value?.result;
        // The durable command row renders the new snapshot. Never overwrite the original tool call.
        setFeedback(outcome?.kind === "success" && readCommand(outcome.text) ? "done" : "failed");
      } catch { setFeedback("failed"); }
      finally { inFlight.current = false; }
    }
    const isBasket = tool === names.basket;
    const title = isBasket ? "basket" : tool === names.prices ? "products" : "verification";
    const Body = isBasket ? Basket : tool === names.prices ? Offers : Verification;
    return h("section", { className: "rm-shop", "aria-label": t(title), "aria-busy": busy },
      h("style", null, styles), box("frame",
        box("head", box("title", glyph(title), h("span", null, gap([t(title), data.query]))),
          box("wrap", data.complete === false ? badge(t("partial"), "warn") : null,
            from.startsWith("command:") ? badge(t("newQuote")) : null)),
        paused ? box("note", badge(t("paused"), "warn")) : null,
        h(Body, { view, t, busy, send: access && !paused ? send : null }),
        h("div", { role: "status", "aria-live": "polite" }, feedback ? box("note",
          busy ? h("progress", { "aria-label": t("pending") }) : null,
          feedback === "failed" ? badge(t(feedback), "warn") : meta(t(feedback))) : null),
        inspect ? box("note", button(t("inspect"), inspect, { className: "rm-quiet" })) : null));
  }

  function Row(props) {
    const { t, useAccess, sessionId, node, inspect } = props;
    const access = useAccess("commands/execute") === true;
    const outcome = node?.outcome;
    const from = node ? `command:${node.commandId}` : `call:${props.callId}`;
    const view = React.useMemo(() => {
      if (!node) return readTool(props);
      return node.name === command && outcome?.kind === "success" ? readCommand(outcome.text) : null;
    }, [node, props.block, props.phase, props.toolName]);
    if (view) return h(Shopping, { key: `${sessionId}:${from}`, view, from, t, submit: props.submit, access, inspect });
    const loading = node ? !outcome : props.phase !== "result";
    const failed = outcome?.kind === "error" || props.block?.isError;
    const fallback = !loading && !node && legacyText(props.block);
    if (fallback) return h("div", { style: { whiteSpace: "pre-wrap", overflowWrap: "anywhere" } }, fallback,
      inspect ? button(t("inspect"), inspect) : null);
    return h("div", { role: "status" },
      loading ? h("progress", { "aria-label": t("pending") }) : null,
      ` ${t(loading ? "pending" : failed ? "failed" : "fallback")} `, inspect ? button(t("inspect"), inspect) : null);
  }

  function factory(require) {
    React = require("react");
    h = React.createElement;
    return {
      inject: ["slots", "locale", "remote"],
      apply(ctx) {
        ctx.effect(() => ctx.locale.register(id, dictionaries), "rumarket shopping translations");
        const inject = sessionId => ({
          submit: value => ctx.remote.commands.execute(sessionId, `/${command} ${JSON.stringify(value)}`, []),
        });
        function install(name, key) {
          ctx.slots.inject(name, () => ctx.slots.register({ name, key, inject, locale: id }, Row));
        }
        for (const name of Object.values(names)) install("tool.call.toolview", name);
        install("conversation.chat.commandview", command);
      },
    };
  }

  if (typeof window !== "undefined" && window.__ModuleLoader__) {
    window.__ModuleLoader__.load({ id, factory });
  } else if (typeof module !== "undefined") {
    // The Host and tests consume only this inert branch; no DOM, React dependency or second build.
    module.exports = { id, factory, names, command, project, readTool, readCommand, winner,
      bounded, maxInput, parse, query, positive };
  }
  // END_BLOCK_SLOTS
}
