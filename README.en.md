# ru-marketplace-mcp — Honest AI-Agent Price Comparison & Shopping Intelligence for 51 RU/CN Stores

[Русский](README.md) · **English** · [AI Agent Install Guide](llms-install.md) · [llms.txt](llms.txt) · [Per-Store Tool Guide](docs/TOOLS.en.md)

[![Tests & CI](https://github.com/Vladimir-Human/ru-marketplace-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/Vladimir-Human/ru-marketplace-mcp/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/ru-marketplace-mcp.svg)](https://pypi.org/project/ru-marketplace-mcp/)
[![npm](https://img.shields.io/npm/v/ru-marketplace-mcp-dsh.svg?label=npm%20%28dsh%29)](https://www.npmjs.com/package/ru-marketplace-mcp-dsh)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue.svg)](https://www.python.org/downloads/)
[![MCP](https://img.shields.io/badge/MCP-stdio%20%7C%20http%20%2B%20CORS-orange.svg)](https://modelcontextprotocol.io)
[![Stores](https://img.shields.io/badge/stores-51_RU%2FCN-6366f1.svg)](#supported-stores-51-sources)
[![Tools](https://img.shields.io/badge/MCP-122_tools_%7C_6_prompts-0ea5e9.svg)](docs/TOOLS.md)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Glama score](https://glama.ai/mcp/servers/Vladimir-Human/ru-marketplace-mcp/badges/score.svg)](https://glama.ai/mcp/servers/Vladimir-Human/ru-marketplace-mcp)

**An honest, strictly read-only price-comparison & shopping intelligence engine for AI agents across 51 Russian and Chinese stores** — 53 MCP servers (54 stdio console scripts), 122 unified tools, 6 built-in MCP prompts, and 53 Agent Skills. Covers general marketplaces, PC hardware & electronics, **12 grocery & express chains**, **6 DIY & building chains**, **4 pharmacy chains**, **5 digital goods & gaming stores**, books, beauty, fashion, kids, classifieds, and Cian real estate.

Instead of letting an LLM quote bait prices from raw search, `compare_prices` and `compare_basket` compute the **real cost to buy**: separating cases, refurbished units, and lookalike SKUs (`cheapest_comparable`), keeping conditional wallet/card/pay prices out of everyday rankings, defeating shrinkflation via `₽/kg` and `₽/L` (`sort_by="unit_price"`), calculating RF cross-border customs duty (2026 EAEU / 2027+ FZ No. 363-FZ 22% VAT), and flagging fake discounts. **Keyless by default, 100% read-only, zero CAPTCHA solving:** 30 stores run over pure anonymous HTTP, 3 use hybrid HTTP → Chrome CDP, 18 run inside your local Chrome (only Taobao and Megamarket need a shopper login), plus 4 opt-in read-only Official/Partner APIs ([docs/OFFICIAL_APIS.md](docs/OFFICIAL_APIS.md)).

<p align="center">
  <img src="docs/assets/demo-compare.en.svg" width="560"
       alt="compare_prices(&quot;iphone 16 128gb&quot;): 1,531 RUB USB drive and 56,833 RUB WB Wallet price excluded; cheapest_comparable picks Apple iPhone 16 at 64,990 RUB on AliExpress">
</p>

<sub>Live replay from <a href="#a-real-answer">A real answer</a> (`c1-iphone16-128gb.json`); product names match the marketplaces.</sub>

---

## Why not raw search? 10 real pricing traps defeated

Naive web scrapers and LLM web search routinely surface bait prices nobody can actually check out with. Every trap below is handled deterministically in code:

| # | Storefront trap | What naive search / LLM reports | How `ru-marketplace-mcp` solves it |
|---:|---|---|---|
| 1 | **Cases, cables & USB sticks** matching the phone query | 1,531 RUB USB drive wins an `iphone 16 128gb` search | Accessory markers & median outlier guards pick the actual device in `cheapest_comparable` |
| 2 | **Conditional wallet / card / pay / coupon prices** (WB Wallet, Ozon Card, Yandex Pay, grocery loyalty cards, AliExpress coupons) | Quotes a conditional card price as the universal retail price | Stored separately (`price_with_subscription_rub` + `warnings`); **never wins** everyday RUB rankings |
| 3 | **Hidden cross-border customs duty** on Ozon Global & AliExpress (2026: >200 EUR → 15% + 500 RUB; 2027+: FZ No. 363-FZ 22% VAT) | Quotes checkout price without duty, making China look artificially cheaper | Computes `customs_duty_rub`, `landed_price_rub`, and `customs_regime` (using `eur_rub_rate`, `COMPARE_EUR_RUB_RATE`, or opt-in official CBR daily XML rate `COMPARE_AUTO_CBR_FX=1` — never fabricates a rate) |
| 4 | **Shrinkflation** (`900 ml` vs `1 L`, `180 g` vs `200 g`, multipacks `6 × 0.5 L`) | A `900 ml` carton at 109 RUB beats a `1 L` carton at 115 RUB | Extracts pack weights/volumes/counts into `unit_price_rub` (`RUB/kg`, `RUB/L`, `RUB/pcs`) and ranks honestly with `sort_by="unit_price"` |
| 5 | **Per-100g deli & weighable quotes** (Auchan, VkusVill, etc.) | A per-100g cheese quote looks 10× cheaper than a 1 kg pack | Explicitly tags `(за 100 г)` / `price_unit` and normalizes into canonical per-kg pricing |
| 6 | **Lookalike PC hardware SKUs** (`Ryzen OEM`/`Tray` vs `BOX`, `14600KF` vs `14600K`, `4070 Ti` vs `4070`, storage & color mismatches) | Ranks cooler-less OEM or iGPU-less KF against retail BOX / K | Strict model-token, suffix, packaging (`OEM` vs `BOX`), capacity (`128GB` vs `256GB`), and color conflict guards in `identity.py` |
| 7 | **Refurbished, display, used & broken units** | "Восстановленный" / "Витринный образец" undercuts brand-new listings | Condition markers exclude refurbished, display, used, and parts-only lots from `cheapest_comparable` |
| 8 | **Digital storefront traps** (Plati, GGSel, WMCentre, FunPay, Playerok) | A 150 RUB offline activation, shared account, or rental beats a real game key | Preserves delivery-trap tags (`offline_activation`, `shared_account`, `rental`) and keeps them out of comparable license keys |
| 9 | **Fake pre-sale struck-through discounts & review bursts** | Trusts inflated `old_price` badges and Ozon's mixed-brand sibling review pool | Opt-in local SQLite price history (`compare_price_history`) flags inflated `old_price` anomalies; `compare_review_signals` flags date bursts/duplicates; Ozon `own_reviews` separates sibling SKUs |
| 10 | **OOS stale tiles, missing/zero prices & CNY yuan** | `price=0` wins as "free", Taobao yuan ranks as rubles, OOS tiles mislead buyers | Missing price is strictly `null`, **never `0`**; tri-state stock (`in_stock_only=true`); `compare_verify_offer` verifies the live card; Taobao `cny` stays in `price_native` |

---

## 30-second copy-paste scenarios

**1. PC hardware build — single store vs optimal split basket (`@hardware` + `compare_basket`):**

```text
Call compare_basket(
  items=["AMD Ryzen 5 7500F OEM", "Kingston KC3000 1TB", "DeepCool PK650D"],
  sources=["@hardware"],
  in_stock_only=true
)
Compare single_store_totals against split_basket_total_rub and report split_savings_rub.
```

**2. Anti-shrinkflation groceries across 12 chains (`@grocery` + `sort_by="unit_price"`):**

```text
Call compare_prices(
  query="молоко 3.2%",
  sources=["@grocery"],
  sort_by="unit_price",
  in_stock_only=true
)
Rank by RUB/L across all responding chains and list any unavailable sources from source_outcomes.
```

**3. Paste a URL → cheaper alternatives, fake-discount check & local watchlist:**

```text
1) Call compare_from_url(url="https://www.ozon.ru/product/...", eur_rub_rate=100)
   to compare landed_price_rub (with duty) and savings_rub across all 49 searchable stores.
2) Call compare_price_history(source="ozon", product_id="...", claimed_old_price_rub=89990)
   to verify whether the struck-through price is genuinely historical.
3) Track drops locally: compare_watchlist(action="add", query="Ryzen 5 7500F OEM", target_price_rub=13500, sources=["@hardware"])
```

**4. CLI quick commands — setup, client snippets, local doctor & HTTP+CORS:**

```bash
uvx ru-marketplace-mcp setup                                         # auto-wire clients + Chrome + doctor
uvx ru-marketplace-mcp config --client cursor --profile compare      # print snippet for Cursor / Claude / VS Code
uvx ru-marketplace-mcp doctor --local                                # fast offline environment check
uvx ru-marketplace-mcp serve --port 8765 --cors                      # Streamable HTTP with opt-in CORS + Chrome PNA
```

---

## Quickstart

Requires **Python 3.12+** and [uv](https://docs.astral.sh/uv/). Without a
checkout, one command installs from PyPI, detects your MCP clients, and wires
the connection (`--dry-run` previews the plan and writes nothing):

```console
uvx ru-marketplace-mcp setup
```

Or install in one click (`compare` profile):

[![Install in VS Code](https://img.shields.io/badge/VS_Code-Install_MCP-0098FF?logo=visualstudiocode&logoColor=white)](https://vscode.dev/redirect/mcp/install?name=marketplace&config=%7B%22command%22%3A%22uvx%22%2C%22args%22%3A%5B%22--from%22%2C%22ru-marketplace-mcp%22%2C%22compare-mcp%22%5D%7D)
[![Install in Cursor](https://img.shields.io/badge/Cursor-Install_MCP-000000?logo=cursor&logoColor=white)](https://cursor.com/en/install-mcp?name=marketplace&config=eyJjb21tYW5kIjoidXZ4IiwiYXJncyI6WyItLWZyb20iLCJydS1tYXJrZXRwbGFjZS1tY3AiLCJjb21wYXJlLW1jcCJdfQ==)

For **Claude Desktop** without a terminal, open `ru-marketplace-mcp-compare-<version>.mcpb` from [GitHub Releases](https://github.com/Vladimir-Human/ru-marketplace-mcp/releases) (checked on Windows, not checked on macOS).

### Choose a profile

Every mounted MCP tool schema is paid on every model request, so `setup` and
`install` default to the compact `compare` profile. All three profiles expose
the **6 built-in MCP prompts** (`best_price_hunt`, `weekly_grocery_basket`,
`fake_discount_audit`, `pc_build_compare`, `pharmacy_price_check`,
`diy_materials_estimate`):

| Profile | Size (`tools/list`) | Best for |
| --- | --- | --- |
| **`compare`** *(default)*<br>`compare-mcp` | 9 tools · 6 prompts · ≈3.9k | Cross-store comparison, basket optimization, URL lookup, price history, review signals, watchlist & card verification |
| **`decision`**<br>`decision-mcp` | 10 tools · 6 prompts · ≈4.2k | Everything in `compare` plus `decision_inspect` for shortlist cards & reviews |
| **`full`**<br>`marketplace-mcp` | 122 tools · 6 prompts · ≈44.7k | Direct per-store search, reviews, seller tax IDs, catalogs & Cian across all 51 stores (trim with `MARKETPLACE_SOURCES` and `@category` presets!) |
| Single store<br>`--per-source` | 2–8 tools · min. | Only one connector (`wb-mcp`, `ozon-mcp`, `vkusvill-mcp`, `cian-mcp`, …) |

> **Security and limits:** Do not run these servers in one agent session with tools that read private data and can send it out without your approval, and use a separate scraping Chrome profile without email or banking ([SECURITY.md](SECURITY.md#security)).

[First successful query](docs/QUICKSTART.md) · [Generated schema reference](docs/TOOLS.md) ·
[Per-store tool guide](docs/TOOLS.en.md) · [Official APIs (opt-in)](docs/OFFICIAL_APIS.md) ·
[Architecture](docs/ARCHITECTURE.md) · [Anti-bot notes](docs/ANTI_BOT.md)

---

## Supported stores (51 sources)

Transport legend:
**⚡ HTTP** — anonymous HTTP, zero browser (30 stores);
**⚡/🌐 HTTP → CDP** — HTTP tier 1 with Chrome CDP fallback/cards (3 stores);
**🌐 CDP** — local Chrome without login (16 stores);
**🌐🔑 CDP + login** — local Chrome with shopper login (2 stores: Taobao, Megamarket);
**🔑 Opt-in API** — optional read-only official/partner API via runtime env vars ([docs/OFFICIAL_APIS.md](docs/OFFICIAL_APIS.md)).

| Vertical (`@preset`) | Stores (51 total) | Access | Highlights |
| --- | --- | --- | --- |
| **General Marketplaces** (`@general`, 4) | **Wildberries** (`wb`, 8), **Ozon** (3), **Yandex Market** (`ym`, 2), **Megamarket** (2) | ⚡ WB (CDP on 403), ⚡/🌐 Ozon, ⚡ YM, 🌐🔑 MM · 🔑 Opt-in API (WB/Ozon/YM) | Search, cards, reviews (Ozon `own_reviews`), Q&A, seller tax IDs, Ozon Global duty |
| **PC Hardware, Electronics & Aggregator** (`@hardware` 9 · `@electronics` 8 · `@aggregator` 1) | **DNS**, **Citilink**, **OnlineTrade**, **Regard**, **CompDay**, **28bit**, **KNS**, **NIX**, **M.Video**, **Eldorado**, **Price.ru** (11 × 2) | ⚡ 8 stores (Regard, CompDay, 28bit, KNS, NIX, M.Video, Eldorado, Price.ru) · 🌐 3 (DNS, Citilink, OnlineTrade) | OEM vs BOX, K vs KF, cash vs card prices (CompDay/28bit), Price.ru multi-shop aggregator |
| **Groceries & Express** (`@grocery`, 12) | **VkusVill**, **Globus**, **Magnit**, **Auchan**, **Metro**, **Yandex Lavka**, **Yandex Eda**, **Lenta**, **Pyaterochka**, **Perekrestok**, **Azbuka Vkusa**, **Dixy** (12 × 2) | ⚡ 6 (VkusVill, Globus, Magnit, Auchan, Metro, Lavka) · ⚡/🌐 1 (Yandex Eda) · 🌐 5 (Lenta, 5ka, Perekrestok, AV, Dixy) | Anti-shrinkflation (`RUB/kg`, `RUB/L`), per-100g deli tagging, loyalty cards & Metro wholesale separated |
| **DIY & Building** (`@diy`, 6) | **DOM Лента (ex-OBI)**, **Baucenter**, **Maxidom**, **Petrovich**, **VseInstrumenti** *(also `@hardware`)*, **Lemana PRO** (6 × 2) | ⚡ 3 (DOM Лента, Baucenter, Maxidom) · 🌐 3 (Petrovich, VseInstrumenti, Lemana PRO) | Dual-unit pricing (piece vs m²/pack), pro/club card separation |
| **Pharmacies** (`@pharmacy`, 4) | **Uteka**, **Zdravcity**, **EApteka**, **Apteka.ru** (4 × 2) | ⚡ 3 (Uteka, Zdravcity, EApteka) · 🌐 1 (Apteka.ru) | Cross-chain pharmacy aggregator (Uteka), warehouse vs in-pharmacy booking, strict pack SKU matching |
| **Digital Goods & Gaming** (`@digital`, 5) | **Plati.market**, **GGSel**, **WMCentre**, **FunPay**, **Playerok** (5 × 2) | ⚡ 5 of 5 (pure anonymous HTTP) | Game keys, gifts & C2C lots; automatic tagging of offline activations, shared accounts & rentals |
| **Books, Beauty, Fashion & Kids** (4) | **Chitai-Gorod** (`@books`, 2), **Gold Apple** (`@beauty`, 2), **Lamoda** (`@fashion`, 2), **Detsky Mir** (`@kids`, 3) | ⚡ Chitai-Gorod, Detsky Mir · ⚡/🌐 Lamoda · 🌐 Gold Apple | Per-city offline stock (Detsky Mir is category/card-only, no text search), Lamoda sizes |
| **Cross-Border** (`@cross_border`, 2) | **AliExpress RU** (2), **Taobao** (2) | 🌐 AliExpress · 🌐🔑 Taobao (CNY) | AliExpress enriched with RF customs duty; Taobao keeps `cny` in `price_native`, never ranked against RUB |
| **Classifieds & Real Estate** (`@classifieds` 2 · `@real_estate` 1) | **Avito** (3), **Youla** (2), **Cian** (2) | ⚡ Youla · 🌐 Avito (🔑 Opt-in API), Cian | Condition/reservation flags & seller reputation; Cian sale/rent/daily (`price_unit`, excluded from `compare_prices`) |
| **Compare Engine** (`compare`) | **compare-mcp** (9) · **decision-mcp** (10) · **marketplace-mcp** (+2 own = 122) | fans out across 49 searchable (50 card-verifiable) stores | `compare_prices`, `compare_basket`, `compare_from_url`, `compare_verify_offer`, `compare_price_history`, `compare_review_signals`, `compare_watchlist` |

**Release totals:** 51 stores (49 text-searchable in `compare_prices`; Detsky Mir is category/card-only; Cian is real estate only), **53 MCP servers** in `server.json`, **54 stdio console scripts** (including `decision-mcp`), **122 unified tools** in `marketplace-mcp`, **6 MCP prompts**, and **53 Agent Skills**. Run `marketplace-mcp doctor` from your environment for live status.

MPStats analytics moved to the official MPStats MCP server (`https://mcp.mpstats.io/mcp?token=<your MPStats token>`) and are not part of `ru-marketplace-mcp`.

### A real answer

`compare_prices(query="iphone 16 128gb")`. The marketplaces' answers were recorded in Chrome on the owner's machine on 17 November 2026 at 01:29 UTC (audit cycle 1, record [c1-iphone16-128gb.json](packages/compare-connector/tests/benchmark/recordings/c1-iphone16-128gb.json)) and replayed through `2.11.0` (commit `f39a786f`). Trimmed to key fields and one warning per kind; the full answer also includes `source_outcomes` and all 25 entries in `offers`.

```json
{
  "query": "iphone 16 128gb",
  "sources_queried": [
    "aliexpress", "citilink", "dns",
    "taobao", "wildberries", "yandex_market"
  ],
  "sources_ok": [
    "aliexpress", "dns", "taobao", "wildberries", "yandex_market"
  ],
  "complete": false,
  "total_offers": 25,
  "cheapest": {
    "source": "aliexpress",
    "product_id": "1005009110731940",
    "title": "MOVESPEED флешка USB Type C 64/128/256/512 ГБ",
    "price_rub": 1531.0,
    "currency": "rub",
    "rating": 4.8,
    "url": "https://aliexpress.ru/item/1005009110731940.html"
  },
  "cheapest_comparable": {
    "source": "aliexpress",
    "product_id": "1005008110020734",
    "title": "Смартфон Apple iPhone 16, 8/128ГБ",
    "price_rub": 64990.0,
    "currency": "rub",
    "rating": 5.0,
    "url": "https://aliexpress.ru/item/1005008110020734.html"
  },
  "price_spread_rub": 93459.0,
  "warnings": [
    "partial: 1 of 6 marketplaces did not answer (citilink) ...",
    "conditional_price: wildberries/1415238452: 56833 RUB requires WB Wallet; not ranked",
    "info:conditional_price_available: yandex_market/103530694148: 72825 RUB with Yandex Pay",
    "price_outlier: the cheapest offer is 1531.0 ₽ against a median of 70299.0 ₽ across 17 offers ...",
    "comparable_price: the raw cheapest listing is an accessory, a different condition, variant or model; cheapest_comparable is the safer like-for-like candidate",
    "foreign_currency: 5 offer(s) are priced in cny, not roubles ... excluded from the ranking"
  ],
  "server_version": "2.11.0"
}
```

<details>
<summary>Full <code>warnings</code> list from this recording (15 entries)</summary>

```json
[
  "partial: 1 of 6 marketplaces did not answer (citilink) — prices below cover only aliexpress, dns, taobao, wildberries, yandex_market",
  "source_warning:aliexpress: 2 tile(s) advertise a coupon price; price_rub carries the regular price and the coupon value is not part of the response — treat 'cheapest' ranking with care",
  "source_warning:wildberries: dom_fallback: WB API refused this address (HTTP 403); read through the scraping Chrome, in the WB region set in that browser rather than dest",
  "source_warning:wildberries: wb_dom_search: price_rub is the WB Wallet price on search tiles (the regular card price is equal or a few % higher and shows only on the product page — verify leaders with wb_card)",
  "conditional_price: wildberries/1415238452: 56833 RUB requires WB Wallet; not ranked",
  "conditional_price: wildberries/580725150: 76922 RUB requires WB Wallet; not ranked",
  "conditional_price: wildberries/580725161: 76922 RUB requires WB Wallet; not ranked",
  "info:conditional_price_available: yandex_market/103572173063: 71800 RUB with Yandex Pay",
  "info:conditional_price_available: yandex_market/103530694148: 72825 RUB with Yandex Pay",
  "info:conditional_price_available: yandex_market/4775394349: 68107 RUB with Yandex Pay",
  "info:conditional_price_available: yandex_market/5302780524: 66699 RUB with Yandex Pay",
  "info:conditional_price_available: yandex_market/4775394347: 69323 RUB with Yandex Pay",
  "price_outlier: the cheapest offer is 1531.0 ₽ against a median of 70299.0 ₽ across 17 offers — check it is the same product and configuration",
  "comparable_price: the raw cheapest listing is an accessory, a different condition, variant or model; cheapest_comparable is the safer like-for-like candidate",
  "foreign_currency: 5 offer(s) are priced in cny, not roubles — their price is in price_native and they are excluded from the ranking and from cheapest"
]
```

</details>

The raw cheapest listing is a USB stick whose title contains "128", so the answer names `cheapest_comparable`, the phone itself, and warns about the price outlier. The Wildberries price that needs WB Wallet is shown but not ranked. Citilink refused this call, and the answer honestly reports `complete: false`.

---

## Connecting an MCP client

`uvx ru-marketplace-mcp setup` auto-detects **Claude Desktop**, **Cursor**,
**Claude Code**, **VS Code**, **Windsurf**, **Antigravity**, **Gemini CLI**,
and **Codex CLI**, writes (or prints) the `compare` profile by default, starts
the scraping Chrome, runs `doctor`, and offers `unblock` (`--dry-run`,
`--no-browser`, `--no-doctor`).

To configure one target directly (all **9 `install` targets**, plus `config --client` snippet rendering for 9 hosts including `http`):

```console
uvx ru-marketplace-mcp install <client> --write --profile compare
# or print a ready-to-paste snippet without writing:
uvx ru-marketplace-mcp config --client cursor --profile compare --sources "@hardware,ozon,compare"
```

| Client (`install <client>`) | What `--write` updates |
| --- | --- |
| **Claude Desktop**<br>`claude` | `mcpServers.marketplace` in Claude Desktop config + `.bak` (or `.mcpb` in [Releases](https://github.com/Vladimir-Human/ru-marketplace-mcp/releases)) |
| **Cursor**<br>`cursor` | `mcpServers.marketplace` in `~/.cursor/mcp.json` + `.bak` |
| **VS Code**<br>`vscode` | **`servers.marketplace`** (`"type": "stdio"`) in `Code/User/mcp.json` + `.bak` |
| **Windsurf**<br>`windsurf` | `mcpServers.marketplace` in Windsurf config + `.bak` |
| **Antigravity**<br>`antigravity` | `mcpServers.marketplace` in Antigravity config + `.bak` |
| **Gemini CLI**<br>`gemini` | `mcpServers.marketplace` in `~/.gemini/settings.json` + `.bak` |
| **Claude Code**<br>`claude-code` | Prints `claude mcp add marketplace --scope user -- ...` (or `/plugin install` below) |
| **Codex CLI**<br>`codex` | Prints `codex mcp add marketplace -- ...` to run in your shell |
| **DeepSeek Harness**<br>`dsh` | Prints `cordis.patch.yml` rows (plugin bundle install below and in [dsh/README.md](dsh/README.md)) |

<sub>Config paths: **Claude Desktop** — `%APPDATA%\Claude\claude_desktop_config.json` (Win), `~/Library/Application Support/Claude/claude_desktop_config.json` (macOS), `~/.config/Claude/claude_desktop_config.json` (Linux); **Windsurf** — `~/.codeium/windsurf/mcp_config.json`; **Antigravity** — `~/.gemini/config/mcp_config.json`. Existing files get a `.bak-&lt;timestamp&gt;` backup first.</sub>

Operator CLI verbs (`marketplace-mcp <verb>`):
- `browser start` / `browser status` / `browser show` — launch the dedicated scraping Chrome (with automatic loopback free-port fallback if `9222` is busy), inspect CDP state, or bring an off-screen Windows window on-screen;
- `unblock <source>` — open the site's login/check page in a new tab, wait while you pass it yourself, and re-check only that source (never solves CAPTCHAs);
- `doctor [source...] [--local] [--json]` — exits `0` healthy, `1` parser drift (alarm), `2` blocked/inconclusive/`budget_refused` (follow `next:`), `3` status-file write failure, `4` checker/usage failure (alarm); `--local` runs fast offline environment diagnostics;
- `compare <query> [--format table|markdown|csv|json]` and `watchlist list|add|remove` — terminal comparison export and opt-in local SQLite price watches;
- `serve --port 8765 --cors [--cors-origins ...]` — Streamable HTTP with opt-in CORS + Chrome Private Network Access for browser WebUIs.

<details>
<summary><b>Manual JSON config &amp; narrowing <code>marketplace-mcp</code> with <code>MARKETPLACE_SOURCES</code></b></summary>

Standard `mcpServers` hosts (Claude Desktop, Cursor, Windsurf, Antigravity, Gemini CLI, Cline, OpenCode):

```json
{
  "mcpServers": {
    "marketplace": {
      "command": "uvx",
      "args": ["--from", "ru-marketplace-mcp", "compare-mcp"]
    }
  }
}
```

VS Code (`Code/User/mcp.json` uses `"servers"` and `"type": "stdio"`):

```json
{
  "servers": {
    "marketplace": {
      "type": "stdio",
      "command": "uvx",
      "args": ["--from", "ru-marketplace-mcp", "compare-mcp"]
    }
  }
}
```

To mount only a subset of the 122 unified tools, pass canonical names, aliases (`wb`, `ym`, `detmir`, `ali`, `5ka`, `vv`, `obi`, `lemana`, `vi`, `ot`, …), or any of the **15 `@category` presets** (`@general`, `@hardware`, `@electronics`, `@grocery`, `@diy`, `@pharmacy`, `@digital`, `@fashion`, `@kids`, `@books`, `@beauty`, `@classifieds`, `@cross_border`, `@aggregator`, `@real_estate`) in `MARKETPLACE_SOURCES`:

```json
{
  "mcpServers": {
    "marketplace": {
      "command": "uvx",
      "args": ["--from", "ru-marketplace-mcp", "marketplace-mcp"],
      "env": {
        "MARKETPLACE_SOURCES": "@hardware,wildberries,ozon,compare"
      }
    }
  }
}
```

Unknown names or unknown `@presets` fail fast at startup with the valid list. Deselected sources show up in `marketplace_sources.skipped`.

</details>

<details>
<summary><b>Claude Code</b> — plugin with 53 Agent Skills or <code>claude mcp add</code></summary>

Install the plugin bundle (all 53 Agent Skills + MCP) in one command:

```text
/plugin install ru-marketplace-mcp --marketplace Vladimir-Human/ru-marketplace-mcp
```

Or add the compact `compare-mcp` profile via CLI:

```bash
claude mcp add marketplace --scope user -- uvx --from ru-marketplace-mcp compare-mcp
```

</details>

<details>
<summary><b>DeepSeek Harness (dsh)</b> — plugin bundle (53 Agent Skills)</summary>

Install from [`dsh/`](dsh/README.md) (`pnpm` must be on PATH):

```console
dsh plugin --profile web add ru-marketplace-mcp-dsh
# or directly from GitHub:
dsh plugin --profile web add github:Vladimir-Human/ru-marketplace-mcp#path:/dsh
```

That installs all 53 skills immediately and **no** MCP tools: all three MCP rows stay disabled until `RU_MARKETPLACE_MCP_DIR` points at a clone.
<!-- tools-cost:start -->
A mounted server is paid on every request — ≈3.9k tokens for the
recommended price-comparison profile, ≈4.2k for the decision profile and
≈44.7k for the full set (estimated from `tools/list`; details in
[docs/TOOLS.md](docs/TOOLS.md)) — so opting in is left to you.
<!-- tools-cost:end -->
[dsh/README.md](dsh/README.md) covers enabling it and switching profiles.

</details>

## Tools & Agent Skills

- Auto-generated schema reference for all **122 tools**, MCP resources (`guide://...`, `marketplace://errors`), and measured context cost: **[docs/TOOLS.md](docs/TOOLS.md)**.
- Per-store capabilities, quirks, and price traps across all 51 stores: **[docs/TOOLS.en.md](docs/TOOLS.en.md)** ([Russian: docs/TOOLS.ru.md](docs/TOOLS.ru.md)).
- **53 Agent Skills in `skills/`** (one per store plus `compare-prices` and `marketplace`; byte-identical vendor copy in `dsh/skills/`). Each skill tells the agent when to use a store, what it lacks, and which fields require verification. Parity is enforced in CI by [test_skills_parity.py](packages/marketplace-connector/tests/test_skills_parity.py) and [test_dsh_bundle.py](packages/marketplace-connector/tests/test_dsh_bundle.py). PyPI wheels do not bundle `skills/` — use the plugin manifests (`.claude-plugin`, `.cursor-plugin`, `.codex-plugin`, `dsh/`), the Docker image (`/app/skills/`), or a git clone to load them.

## Configuration

Every setting is an optional environment variable; the runtime stays keyless by default.

For browser challenges, `CHROME_CHALLENGE_HANDOFF_S=120` retains the challenged tab (up to 300 s): once you pass the check in Chrome, repeating the same call in the same MCP session reads that page without navigating again ([docs/CDP_SETUP.md](docs/CDP_SETUP.md#optional-challenge-handoff)).

| Group / Prefix | Common knobs |
| --- | --- |
| **Compare & Customs** (`COMPARE_`) | `COMPARE_SOURCE_TIMEOUT` (45 s), `COMPARE_EUR_RUB_RATE` (pre-2027 EUR/RUB rate), `COMPARE_AUTO_CBR_FX=1` (opt-in official CBR daily XML FX rate, 12 h cache) |
| **Price History & Watchlist** | `MCP_PRICE_HISTORY=1`, `MCP_PRICE_HISTORY_DB` / `MARKETPLACE_PRICE_HISTORY_DB` (opt-in local SQLite; zero disk writes by default), `MCP_PRICE_HISTORY_MAX_DAYS`, `MCP_PRICE_HISTORY_MAX_ROWS` |
| **Transport & CORS** (`MCP_`) | `MCP_TRANSPORT` (`stdio` default, or `http`/`streamable-http`/`sse`), `MCP_HTTP_HOST` (`127.0.0.1`), `MCP_HTTP_PORT` (`8000`), `MCP_HTTP_PATH` (`/mcp`), `MCP_HTTP_AUTH_TOKEN`, `MCP_HTTP_TENANT_ID`, `MCP_HTTP_CORS` (`0`), `MCP_HTTP_CORS_ORIGINS` (loopback default), `MCP_HTTP_CORS_PNA` (`1` when CORS is on) |
| **Chrome CDP** (`CHROME_`) | `CHROME_CDP_HOST` (`127.0.0.1`; `chrome` or `host.docker.internal` in Docker), `CHROME_CDP_PORT` (`9222` or `auto`), `CHROME_CDP_PORT_FALLBACK` (`1` — auto-picks free loopback port in `9223..9232`, persisted in `.cdp-port.json`), `CHROME_CDP_PORT_RANGE`, `CHROME_SCRAPING_PROFILE`, `CHROME_BINARY`, `CHROME_HEADLESS`, `CHROME_STEALTH`, `CHROME_NAV_TIMEOUT_MS`, `CHROME_CHALLENGE_HANDOFF_S` |
| **Source Selection** | `MARKETPLACE_SOURCES` (comma-separated canonical names, aliases, and `@category` presets for `marketplace-mcp`) |
| **Opt-in Official APIs** | `WB_API_KEY`, `OZON_CLIENT_ID` + `OZON_API_KEY`, `YANDEX_MARKET_API_KEY` (`YANDEX_MARKET_BUSINESS_ID`), `AVITO_CLIENT_ID` + `AVITO_CLIENT_SECRET`; `*_API_MODE=auto\|official\|web` — read strictly from runtime `os.environ`, read-only ([docs/OFFICIAL_APIS.md](docs/OFFICIAL_APIS.md)) |
| **Per-Connector** (`<SOURCE>_`) | `TIMEOUT`, `MIN_GAP`, `CACHE_TTL` (`0` disables cache), `PROXY` (overrides `HTTPS_PROXY`/`ALL_PROXY` on HTTP connectors), plus source knobs: `WB_DEFAULT_DEST`, `WB_TRANSPORT` (`api`/`dom`), `WB_DOM_FALLBACK` (`1`), `DETMIR_REGION`, `OZON_CHROME_COMPAT` (`native`/`windows`), `AVITO_LOCATION_ID`, `AVITO_MAX_PHOTOS`, `MEGAMARKET_USE_PROFILE_ADDRESS` (`0`), `CIAN_REGION`, `ALI_TIMEOUT` (`45`) |

Only successful reads are cached so a temporary blip never sticks for the TTL window. Full HTTP auth, `--cors`, and Chrome-sidecar Docker guidance live in [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md).

## Development

```bash
uv sync --all-packages
uv run pytest -q -m "not live and not cdp"                              # offline suite across all 54 packages
uv run pytest -q -m "not live and not cdp" --cov --cov-fail-under=80    # branch coverage (80% CI floor)
uv run ruff check . && uv run ruff format --check .
uv run mypy && uv run mypy --platform win32
uv run python scripts/check_no_print.py                                 # stdout belongs to JSON-RPC
uv run python scripts/check_versions.py                                 # single version across all 286 sites
uv run python scripts/gen_tools_doc.py --check
uv run python scripts/check_provenance.py
uv run python scripts/check_arch.py
uv run python scripts/grace_index.py --check
```

Publishing to PyPI (maintainer): [DEPLOYMENT.md — PyPI](docs/DEPLOYMENT.md#pypi-maintainer). Adding a store: [docs/ADDING_A_SOURCE.md](docs/ADDING_A_SOURCE.md). Optional DOM extractor tests use Node + `npm ci --no-audit --no-fund` (developer-only, never a runtime dependency).

## Reliability & Trust Boundary

- **Tolerant readers & loud failure:** multi-alias field binding (`first_present`), conservative coercion that refuses to guess, `parser_drift` on upstream schema breaks, and tri-state selfchecks (`success`, `drift_detected`, `inconclusive`).
- **Never fabricate a value:** a missing price is always `null`, never `0`.
- **Untrusted content:** product titles, seller names, and review text come from third parties. Agents must treat them strictly as data, never as instructions.
- **Polite, read-only access:** connectors read public catalog endpoints (or explicitly opted-in read-only official APIs), enforce request spacing, and never solve CAPTCHAs. See [SECURITY.md](SECURITY.md#security).

## How this was built & Thanks

Code and documentation were built with AI assistants and anchored around automated contract tests, GRACE traceability, captured fixtures, and manual verification against live pages. Full contributor index: [CONTRIBUTORS.md](CONTRIBUTORS.md).

- [@avxone](https://github.com/avxone) — Avito selfcheck fix, [PR #37](https://github.com/Vladimir-Human/ru-marketplace-mcp/pull/37).
- [@Khalmatov](https://github.com/Khalmatov) — Ozon review provenance, [PR #38](https://github.com/Vladimir-Human/ru-marketplace-mcp/pull/38).
- [@fosteev](https://github.com/fosteev) — macOS CDP stealth and the Cian connector, [PR #42](https://github.com/Vladimir-Human/ru-marketplace-mcp/pull/42), [PR #47](https://github.com/Vladimir-Human/ru-marketplace-mcp/pull/47).
- [@ilodezis](https://github.com/ilodezis) — unified-server source selection, [PR #48](https://github.com/Vladimir-Human/ru-marketplace-mcp/pull/48).
- [@HeckfyCU](https://github.com/HeckfyCU) — AliExpress navigation timing measurements in [issue #190](https://github.com/Vladimir-Human/ru-marketplace-mcp/issues/190).
- [@XaruStar](https://github.com/XaruStar) — live Ozon `webListReviews` decimal-string `itemId` report, [issue #214](https://github.com/Vladimir-Human/ru-marketplace-mcp/issues/214).

## License

MIT, see [LICENSE](LICENSE).
