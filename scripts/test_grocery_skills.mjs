/**
 * START_MODULE_CONTRACT
 * PURPOSE: Exercise the installed public DSH skill provider and the two declarative shopping policies.
 * SCOPE: Offline, isolated Cordis context. No profile, model, MCP dispatch or scheduler.
 * DEPENDS: Node; @deepseek-ai/{cordis,dsh-skill,dsh-skill-filesystem} from DSH_INSTALL_DIR.
 * LINKS: M-DSH-GROCERY-SKILLS; R-DSH-GROCERY-SKILLS.discovery; .routing; .evidence.
 * END_MODULE_CONTRACT
 * START_MODULE_MAP
 * route: Replay literal catalog cues and the selected skill’s first matching instruction row.
 * permits: Evaluate mandatory predicate cells on controlled domain cases; never certify a purchase.
 * test: Baseline, optional discovery, routes and vetoes with the same disposable registry.
 * END_MODULE_MAP
 */
import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { join } from "node:path";
import test from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";

const dsh = fileURLToPath(new URL("../dsh/", import.meta.url));
assert.ok(process.env.DSH_INSTALL_DIR, "Set DSH_INSTALL_DIR to the installed DSH package root");
const host = createRequire(join(process.env.DSH_INSTALL_DIR, "package.json"));
const installed = name => import(pathToFileURL(host.resolve(`@deepseek-ai/${name}`)));
const { Context } = await installed("cordis");
const { SkillRegistry, isModelInvocable, isUserInvocable, renderSkillContent } = await installed("dsh-skill");
const filesystem = await installed("dsh-skill-filesystem");

// DSH delegates natural-language selection to the model. This deterministic stand-in reads only
// the catalog’s quoted cues, not the expected skill, intent, profile or tool from the test cases.
const normalize = text => ` ${text.toLowerCase().replace(/[^\p{L}\d]+/gu, " ").trim()} `;
async function route(skills, prompt, advertised, alreadyHandled = []) {
  const hits = [];
  for (const summary of await skills.list()) {
    if (!isModelInvocable(summary) || alreadyHandled.includes(summary.name)) continue;
    const intents = new Set();
    for (const [, intent, cues] of summary.description.matchAll(/([A-Z][a-z]+) \(([^)]+)\)/g)) {
      for (const [, cue] of cues.matchAll(/«([^»]+)»/g)) {
        if (normalize(prompt).includes(normalize(cue))) intents.add(intent);
      }
    }
    if (intents.size) hits.push({ summary, intents });
  }
  if (!hits.length) return null;
  const first = hits.filter(a => !hits.some(b => a.summary.description.includes(`→ ${b.summary.name}`)));
  assert.equal(first.length, 1, `ambiguous catalog match: ${prompt}`);
  const { summary, intents } = first[0];
  const skill = await skills.get(summary.name);
  assert.match(skill.content, /only if advertised/i);
  const rows = skill.content.matchAll(/^\| (\w+) \| (Compare|Decision|Full) \| `(\w+)` \|/gm);
  const step = [...rows].find(([, intent]) => intents.has(intent));
  assert.ok(step, `no route in ${summary.name} for ${prompt}`);
  const [, intent, profile, tool] = step;
  return { skill: skill.name, intent, profile, start: advertised.has(tool) ? tool : null };
}

// Literal field tests in the skills are necessary, not sufficient. No code or seller text is evaluated.
function permits(skill, claim, data) {
  // An intent and a claim can share a name (Price). Only a predicate cell identifies a gate.
  const rules = skill.content.split("\n").filter(line => line.startsWith(`| ${claim} | ` + "`"));
  assert.equal(rules.length, 1, `expected one ${claim} gate`);
  const [row] = rules;
  assert.ok(row, `missing ${claim} gate`);
  const conditions = [...row.split("|")[2].matchAll(/`([\w.]+)([=>])([^`]+)`/g)];
  assert.ok(conditions.length, `empty ${claim} gate`);
  const field = path => path.split(".").reduce((item, key) => item?.[key], data);
  return conditions.every(([, path, operator, literal]) => {
    const actual = field(path);
    const expected = /^[a-z_]+\./.test(literal) ? field(literal) : JSON.parse(literal);
    if (expected == null || actual == null) return false;
    return operator === "=" ? actual === expected : Number.isFinite(actual) && actual > expected;
  });
}

const buyer = "grocery-buyer", advisor = "product-advisor";
const cases = [
  ["Собери мне корзину на неделю", buyer, "Basket", "Compare", "compare_basket"],
  ["Где купить эти продукты дешевле?", buyer, "Price", "Compare", "compare_prices"],
  ["Сравни Ашан, METRO и ВкусВилл", buyer, "Price", "Compare", "compare_prices"],
  ["Раздели покупки между магазинами, чтобы получилось дешевле с доставкой", buyer, "Delivery", "Compare", "compare_basket"],
  ["Проверь товар по ссылке из списка продуктов", buyer, "Verify", "Compare", "compare_verify_offer"],
  ["Проверь отзывы об этом сыре из шорт-листа", buyer, "Inspect", "Decision", "decision_inspect"],
  ["Покажи карточку METRO для конкретного торгового центра", buyer, "Metro", "Full", "metro_card"],
  ["Какое оливковое масло стоит купить?", advisor, "Quality", "Compare", "compare_grocery_advisor"],
  ["Какой кофе лучше по качеству и цене?", advisor, "Quality", "Compare", "compare_grocery_advisor"],
  ["Какой сыр лучше взять?", advisor, "Quality", "Compare", "compare_grocery_advisor"],
  ["Найди продукты с хорошим соотношением цены и качества", advisor, "Quality", "Compare", "compare_grocery_advisor"],
  ["Какие сейчас лучшие акции в продуктовых магазинах?", buyer, "Deals", "Compare", "compare_grocery_deals"],
  ["Найди кофе со скидкой", buyer, "Deals", "Compare", "compare_grocery_deals"],
  ["Что интересного сейчас можно купить по акции?", buyer, "Deals", "Compare", "compare_grocery_deals"],
  ["Покажи акции на мои любимые бренды", buyer, "Deals", "Compare", "compare_grocery_deals"],
  ["Следи за ценой этого товара", buyer, "Watch", "Compare", "compare_watchlist"],
  ["Сообщи, когда появится хорошая скидка", buyer, "Watch", "Compare", "compare_watchlist"],
  ["Проверь все наблюдения за ценами", buyer, "Scan", "Compare", "compare_watchlist_scan"],
];

// Availability here is a controlled input, not a connected server. Python checks the real mounts.
const advertised = new Set(cases.map(row => row[4]));
const catalog = (providerName, dir) => ({ providerName, includeDefaultRoots: false, watch: false,
  customSkillDirs: [join(dsh, dir)] });

test("isolated DSH grocery catalog", async t => {
  const ctx = new Context();
  try {
    await ctx.plugin(SkillRegistry);
    await ctx.plugin(filesystem, catalog("ru-marketplace", "skills"));
    const before = await ctx.skills.snapshot();
    assert.ok(before.complete);
    assert.equal(before.skills.length, 53);
    await ctx.plugin(filesystem, catalog("ru-marketplace-grocery", "grocery-skills"));
    const after = await ctx.skills.snapshot();
    await t.test("53 original summaries remain intact; both additions load on demand", async () => {
      assert.ok(after.complete);
      assert.deepEqual(after.skills.filter(s => s.provider === "ru-marketplace"), before.skills);
      const extra = after.skills.filter(s => s.provider === "ru-marketplace-grocery");
      assert.deepEqual(extra.map(s => s.name), [buyer, advisor]);
      for (const summary of extra) {
        assert.ok(isModelInvocable(summary) && isUserInvocable(summary));
        assert.ok(!("content" in summary));
        const full = await ctx.skills.get(summary.name);
        assert.equal(full.resourceBase.path, join(dsh, "grocery-skills", summary.name));
        assert.match(renderSkillContent(full), /<skill_instructions>[\s\S]*compare_verify_offer/);
      }
    });
    await t.test("one advertised start, no profile escalation if absent", async () => {
      for (const [prompt, skill, intent, profile, start] of cases) {
        assert.deepEqual(await route(ctx.skills, prompt, advertised), { skill, intent, profile, start }, prompt);
        const without = new Set(advertised);
        without.delete(start);
        assert.deepEqual(await route(ctx.skills, prompt, without), { skill, intent, profile, start: null }, prompt);
      }
      for (const prompt of ["Сравни видеокарты", "Как приготовить кофе?", "Сколько стоят акции Газпрома?"]) {
        assert.equal(await route(ctx.skills, prompt, advertised), null, prompt);
      }
    });
    await t.test("quality precedes one buyer handoff, never a loop or a restriction bypass", async () => {
      const prompt = "Найди хорошее молоко, сыр и оливковое масло и собери корзину с доставкой";
      const choice = await route(ctx.skills, prompt, advertised);
      assert.ok(choice, "missing combined route");
      assert.equal(choice.skill, advisor);
      const quality = await ctx.skills.get(advisor);
      assert.ok(quality.content.includes("`grocery-buyer`"));
      assert.ok(permits(quality, "Candidate", { decision: "recommended" }));
      assert.ok(!permits(quality, "Candidate", { decision: "unknown" }));
      for (const status of ["unknown", "excluded", "not_requested", undefined, "no_match"]) {
        assert.equal(permits(quality, "Exclusions", { restriction: { status } }), status === "no_match");
      }
      const handoff = await route(ctx.skills, prompt, advertised, [choice.skill]);
      assert.deepEqual(handoff, { skill: buyer, intent: "Delivery", profile: "Compare", start: "compare_basket" });
      assert.equal(await route(ctx.skills, prompt, advertised, [choice.skill, handoff.skill]), null);
    });
    await t.test("keep partial results, veto unknown evidence and echoed prices", async () => {
      const policy = await ctx.skills.get(buyer);
      assert.ok(policy, "buyer is not available for validation");
      const outcomes = [{ status: "blocked" }, { status: "error" }, { status: "ok" }, {}];
      assert.deepEqual(outcomes.map(row => permits(policy, "Source", row)), [false, false, true, false]);
      for (const [claim, key] of [["Coverage", "complete"], ["Single", "complete_coverage"], ["Split", "split_complete"]]) {
        for (const value of [null, false, true]) assert.equal(permits(policy, claim, { [key]: value }), value === true);
      }
      const checked = { matches: true, expected_price_rub: 95, observed_price_rub: 95, delta_rub: 0 };
      const reply = { card: { price_rub: 95, in_stock: true }, price_verification: checked };
      assert.ok(permits(policy, "Price", reply));
      assert.ok(!permits(policy, "Price", { ...reply, card: { price_rub: 88 } }));
      assert.ok(!permits(policy, "Price", { ...reply, price_verification: { ...checked, expected_price_rub: 90 } }));
      for (const in_stock of [false, undefined, null, 1, true]) {
        assert.equal(permits(policy, "Stock", { card: { in_stock } }), in_stock === true);
      }
      for (const change of [{ matches: null }, { matches: false }, { delta_rub: 0.5 }, { observed_price_rub: null }]) {
        assert.ok(!permits(policy, "Price", { ...reply, price_verification: { ...checked, ...change } }));
      }
      for (const card of [undefined, {}, { price_rub: null }, { price_rub: 0 }, { price_rub: true }]) {
        assert.ok(!permits(policy, "Price", { ...reply, card }));
      }
      for (const status of ["likely", "unknown", "mismatch", undefined, "exact"]) {
        assert.equal(permits(policy, "Identity", { identity_verification: { match: { status } } }), status === "exact");
      }
      const sale = { history_status: "verified", historically_verified_discount_pct: 12 };
      assert.ok(permits(policy, "History", sale));
      for (const evidence of [{ advertised_discount_pct: 50 }, { ...sale, history_status: "unknown" },
        { ...sale, historically_verified_discount_pct: 0 }]) {
        assert.ok(!permits(policy, "History", evidence));
      }
      assert.match(policy.content, /only (?:on|after) an explicit schedule request/i);
      assert.ok(!permits(policy, "Watchlist", { ok: true, enabled: false }));
      assert.ok(!permits(policy, "Watchlist", { ok: false, enabled: true }));
      assert.ok(permits(policy, "Watchlist", { ok: true, enabled: true }));
    });
    await t.test("only fulfilled quantities enter a subtotal; a wait is not a human action", async () => {
      const rule = await ctx.skills.get(buyer);
      const matched = amount => ({ best_offer: { purchase: { line_total_rub: amount } } });
      const shortage = { best_offer: null, warnings: ["stock_shortage: one offer needs 3 packs; reported limit: 2"] };
      const total = lines => lines.filter(line => permits(rule, "Pack total", line))
        .reduce((sum, line) => sum + line.best_offer.purchase.line_total_rub, 0);
      assert.equal(total([matched(243), matched(72)]), 315);
      assert.equal(total([shortage, matched(72)]), 72);
      assert.equal(permits(rule, "Pack total", { best_offer: { price_rub: 81 } }), false);
      for (const [seconds, human, wait, act] of [[600, false, true, false], [0, true, false, true],
        [90, true, true, true], [undefined, undefined, false, false]]) {
        const source = { retry_after_s: seconds, requires_user_action: human };
        assert.equal(permits(rule, "Wait", source), wait);
        assert.equal(permits(rule, "Human step", source), act);
      }
    });
  } finally {
    await ctx.fiber.dispose();
  }
});
