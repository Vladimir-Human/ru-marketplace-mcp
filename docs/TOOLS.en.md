# Per-Store Tool Guide (51 Stores + Cross-Store Compare)

Human-readable overview of what every connector does, where its real upstream boundaries sit, and which pricing or catalog traps it handles. Exact auto-generated parameter schemas, MCP resources (`guide://...`, `marketplace://errors`), and measured `tools/list` token costs live in [TOOLS.md](TOOLS.md); the main English overview is in [README.en.md](../README.en.md).

The `*_selfcheck` canaries are deliberately excluded from MCP `tools/list` (they would cost the model thousands of extra tokens on every turn). Run them via `marketplace-mcp doctor [source...]`.

## Price Comparison — `compare_*` & `decision_*`

| Tool | Profile | What it does |
| --- | --- | --- |
| `compare_prices`<br><sub>`query, per_source_limit, sources, in_stock_only, sort_by, eur_rub_rate`</sub> | `compare` / `decision` / `full` | Concurrent price comparison across all 49 searchable stores (or `@category` presets); ranks everyday RUB prices or canonical `unit_price`, separates `cheapest_comparable`, estimates RF cross-border customs duty (`landed_price_rub`) |
| `compare_basket`<br><sub>`items, sources, per_source_limit, in_stock_only, sort_by, eur_rub_rate`</sub> | `compare` / `decision` / `full` | Compare a 2–15 item shopping list: full-coverage `single_store_totals` vs optimal `split_basket_total_rub` and `split_savings_rub` |
| `compare_from_url`<br><sub>`url, sources, per_source_limit, in_stock_only, eur_rub_rate`</sub> | `compare` / `decision` / `full` | Validate a direct product URL against registered `page_hosts`, read its card, strip seller promo noise, and find cheaper comparable offers across other stores |
| `compare_verify_offer`<br><sub>`source, product_id_or_url, expected_price_rub, expected_identity, expected_variant_id, location`</sub> | `compare` / `decision` / `full` | Re-read the winning offer's live product card without mounting the full 123-tool server; checks live price delta and conservative GTIN/MPN/variant identity |
| `compare_price_history`<br><sub>`source, product_id, variant_id, current_price_rub, claimed_old_price_rub`</sub> | `compare` / `decision` / `full` | Read opt-in local SQLite price history (`MCP_PRICE_HISTORY=1` or `MCP_PRICE_HISTORY_DB`; zero writes when unset) and flag factual fake-discount anomalies |
| `compare_review_signals`<br><sub>`reviews`</sub> | `compare` / `decision` / `full` | Deterministic statistical diagnostics on up to 1,000 review records (date bursts, near-duplicate clusters, short 5-star share, skew, negation-guarded defect counts; zero PII) |
| `compare_watchlist`<br><sub>`action, query, target_price_rub, sources, sort_by, ...`</sub> | `compare` / `decision` / `full` | Opt-in local SQLite price-drop watches (`list`, `add`, `remove`, `evaluate`; zero disk writes when unset, 100% read-only toward marketplaces) |
| `compare_sources()` | `compare` / `decision` / `full` | List active searchable stores, their `categories`, and active `@category` `presets` |
| `compare_browser_snapshot`<br><sub>`handoff_id, include_image`</sub> | `compare` / `decision` / `full` | Return a retained challenge tab's viewport as a bounded MCP JPEG image for clients with native vision |
| `decision_inspect`<br><sub>`source, product_id_or_url, include_reviews`</sub> | `decision` | Inspect one shortlisted native card (optionally with reviews) without mounting all 123 tools |

Built-in MCP Prompts (6, available on every profile): `best_price_hunt`, `weekly_grocery_basket`, `fake_discount_audit`, `pc_build_compare`, `pharmacy_price_check`, `diy_materials_estimate`.

Key comparison guarantees:
- Missing prices are always `null`, never `0`. Tri-state stock (`true` confirmed, `false` out of stock, `null` unknown) lets `in_stock_only=true` rank only confirmed stock while keeping excluded rows visible for audit.
- Conditional prices such as WB Wallet, Ozon Card, Yandex Pay (the page's «Пэй» price; earlier Yandex Plus), grocery loyalty cards («По карте» Магнит, «Карта №1» Лента, «Карта АШАН»), and AliExpress coupons never win regular-price rankings.
- Ozon Global and AliExpress offers calculate `customs_duty_rub`, `landed_price_rub`, and `customs_regime` (pre-2027 EAEU 200 EUR / 15% + 500 RUB broker fee using `eur_rub_rate`, `COMPARE_EUR_RUB_RATE`, or opt-in official CBR daily XML rate `COMPARE_AUTO_CBR_FX=1`; 2027+ RF FZ No. 363-FZ 22% VAT). Foreign-currency Taobao quotes (`cny`) stay in `price_native` and never enter RUB rankings.
- `cheapest_comparable` separates accessories, cases, cables, refurbished/display/used items, digital offline activations/shared accounts/rentals, and hardware/packaging/color/size mismatches (`14600KF` vs `14600K`, `OEM`/`Tray` vs `BOX`, `128GB` vs `256GB`).

## Unified Server Introspection — `marketplace_*`

| Tool | What it does |
| --- | --- |
| `marketplace_sources()` | Mounted vs skipped connectors, per-source capabilities, CDP requirements, and `MARKETPLACE_SOURCES` deselections |
| `marketplace_health()` | Read-only transport health: Chrome CDP reachability, shared navigation budget, per-host cooldowns, active handoffs, and unblock URLs (never opens tabs or hits stores) |

## Universal Marketplaces (`@general`)

### Wildberries — `wb_*` (8 tools, HTTP / auto CDP on API refusal / opt-in API)

| Tool | What it does |
| --- | --- |
| `wb_search(query, page)` | Text search, up to 100 products/page with prices and stock |
| `wb_card(nm_ids)` | Batch lookup for up to 100 known SKUs |
| `wb_root_info(nm_id)` | Resolves `imt_id` (needed for reviews/Q&A) plus colour variants |
| `wb_reviews(imt_id, limit, sort)` | Review pool, keyed by `imt_id`, not `nm_id` |
| `wb_questions(imt_id, limit, skip, answered_only)` | Buyer questions with seller answers, keyed by `imt_id` |
| `wb_seller(supplier_id)` | Registered legal entity, INN, KPP, OGRN, legal address |
| `wb_categories(root, max_depth)` | Catalog tree with WB's own shard/query selectors |
| `wb_category_products(shard, query, page, sort, dest)` | Products in a category using those selectors (`blackhole` sections are reported honestly) |

If WB's API refuses your network (HTTP 401, 403, 498, or an edge HTML wall), `wb_search` and `wb_card` automatically re-read through WB's rendered page in your local Chrome (`WB_DOM_FALLBACK=1` by default; with `WB_DOM_FALLBACK=0`, a v9 search refusal stops immediately with `transport_down` without secondary HTTP attempts, legacy fallback, or Chrome; `WB_TRANSPORT=dom` forces rendered pages). On DOM search tiles `price_rub` is the WB Wallet price (`price_kind: wallet`); the card reports regular, Wallet, and struck-through prices separately. See [ANTI_BOT.md](ANTI_BOT.md#when-the-api-refuses-rendered-pages-wb_transportdom) and [OFFICIAL_APIS.md](OFFICIAL_APIS.md) for opt-in `WB_API_KEY`.

### Ozon — `ozon_*` (4 tools, HTTP → Chrome / opt-in API)

| Tool | What it does |
| --- | --- |
| `ozon_search(query)` | Text search with everyday vs Ozon Card price separation |
| `ozon_card(sku_or_path)` | Product detail, stock, seller, cross-border customs estimate |
| `ozon_reviews(sku_or_path, limit, sort)` | Review pool with per-review `item_id`, `own_reviews`, and `pool_variants` |
| `ozon_seller(seller_id)` | Public legal name and labelled tax IDs. Use the explicit `ozon_card.seller.seller_id`; skip if missing or ambiguous. Names mixed with contact details are withheld. Format checks only; no registry verification. |

Ozon rejects datacenter traffic, so the connector is two-tier: TLS impersonation first, then an in-page fetch inside your own local Chrome over CDP when challenged ([CDP_SETUP.md](CDP_SETUP.md)). Because Ozon pools reviews across sibling products and brands on one card family, every review carries `item_id` and the response reports `requested_item_id`, `own_reviews`, and `pool_variants` — filter by `item_id` before summarizing. To read one product already open in local Chrome without navigation, clicks, or HTTP fallback, set `OZON_API_MODE=web` and numeric `OZON_OPEN_CARD_SKU`: `ozon_card` and `ozon_seller` then read only that matching tab and its public «О магазине» (About Store) tooltip (`tier_used: cdp_open_card`), leaving the tab unchanged. Opt-in Seller API (`OZON_CLIENT_ID` + `OZON_API_KEY`) is documented in [OFFICIAL_APIS.md](OFFICIAL_APIS.md).

### Yandex Market — `yandex_*` (2 tools, HTTP / opt-in API)

| Tool | What it does |
| --- | --- |
| `yandex_search(query, page, limit)` | Search with both everyday `price_rub` and conditional `price_with_plus`, ratings, sellers, and `sku_id` |
| `yandex_card(product_id, include_reviews)` | Full detail plus star breakdown (`rating_stars`) and reviews |

There are always two prices: `price_rub` is what anyone pays, and `price_with_plus` is the conditional price for paying with Yandex Pay (the page's «Пэй» price; earlier Yandex Plus). Search rows represent a SERP offer inside a multi-SKU product family — reconcile rows with cards by `sku_id` (`expected_variant_id` in `compare_verify_offer`), not just by URL. Opt-in Partner API (`YANDEX_MARKET_API_KEY`) is documented in [OFFICIAL_APIS.md](OFFICIAL_APIS.md).

### Megamarket — `megamarket_*` (2 tools, Chrome + login)

| Tool | What it does |
| --- | --- |
| `megamarket_search(query, limit)` | Search via mobile JSON API inside your logged-in Chrome |
| `megamarket_card(product_id_or_url)` | Product detail and offers |

Requires an active shopper login in the dedicated scraping Chrome (anonymous sessions return an empty catalog behind ServicePipe). By default uses public `MEGAMARKET_ADDRESS` suggest (Moscow); `MEGAMARKET_USE_PROFILE_ADDRESS=1` explicitly opts into reading your profile's default address ([SECURITY.md](../SECURITY.md#security)).

## PC Hardware, Electronics & Aggregator (`@hardware`, `@electronics`, `@aggregator`)

| Store | Tools | Access | Notes & price traps handled |
| --- | --- | --- | --- |
| DNS (`dns`) | `dns_search`, `dns_card` | Chrome | Qrator JS proof-of-work (auto-clears in ~10s, no login); 16-hex product URLs |
| Citilink (`citilink`) | `citilink_search`, `citilink_card` | Chrome | Qrator + iframe tile support; automatic single home-page warmup on 429; slug-ending-in-digits product URLs |
| OnlineTrade (`onlinetrade`) | `onlinetrade_search`, `onlinetrade_card` | Chrome | ServicePipe behind warm Chrome CDP; regular vs club/bonus prices separated |
| Regard (`regard`) | `regard_search`, `regard_card` | HTTP | PC hardware & electronics over anonymous HTTP |
| CompDay (`compday`) | `compday_search`, `compday_card` | HTTP | Moscow PC hardware; search shows cash price while card separates cash vs card payment price |
| 28bit (`bit28`) | `bit28_search`, `bit28_card` | HTTP | Moscow PC hardware; cash-only retail pricing clearly noted |
| KNS (`kns`) | `kns_search`, `kns_card` | HTTP | Moscow PC hardware discounter over anonymous HTML |
| NIX (`nix`) | `nix_search`, `nix_card` | HTTP | Moscow PC hardware supermarket (FastSearch JSON + cp1251 card HTML) |
| M.Video (`mvideo`) | `mvideo_search`, `mvideo_card` | HTTP | Anonymous HTTP BFF (Moscow default region) |
| Eldorado (`eldorado`) | `eldorado_search`, `eldorado_card` | HTTP | Anonymous HTTP single-fetch `.data` |
| Price.ru (`priceru`) | `priceru_search`, `priceru_card` | HTTP | Russian multi-shop price aggregator (`/v4/` JSON API; `@aggregator`) |

## Groceries & Express Delivery (`@grocery`, 12 chains)

All 12 grocery connectors preserve package weight/volume/unit metadata so `compare_prices(..., sources=["@grocery"], sort_by="unit_price")` and `compare_basket` rank by true `₽/кг`, `₽/л`, or `₽/шт` instead of shrinkflated pack prices.

| Store | Tools | Access | Notes & price traps handled |
| --- | --- | --- | --- |
| VkusVill (`vkusvill`) | `vkusvill_search`, `vkusvill_card` | HTTP | Anonymous SSR HTML; search or card may return `challenge_required` (Qrator), with no prices from that response. On success, unit weight/per-kg metadata is preserved. |
| Globus (`globus`) | `globus_search`, `globus_card` | HTTP | Anonymous Next.js SSR; separates regular vs card, bulk tiers, and unit prices |
| Magnit (`magnit`) | `magnit_search`, `magnit_card` | HTTP | Anonymous `webgate/v2` JSON; separates regular price vs «По карте» loyalty price |
| Auchan (`auchan`) | `auchan_search`, `auchan_card` | HTTP | Anonymous `/v1/` JSON API (Moscow default `merchantId=3`); tags «Карта АШАН» and per-100g deli quotes (`(за 100 г)`) |
| Metro Cash & Carry (`metro`) | `metro_search`, `metro_card` | HTTP | Anonymous Supergraph GraphQL; separates single-unit retail vs wholesale bulk tiers |
| Yandex Lavka (`lavka`) | `lavka_search`, `lavka_card` | HTTP | Express grocery delivery via anonymous guest CSRF bootstrap (public central Moscow default coordinates) |
| Yandex Eda Retail (`yandex_eda`) | `yandex_eda_search`, `yandex_eda_card` | HTTP → Chrome | Multi-store retail search over anonymous HTTP; product cards over warm Chrome CDP |
| Lenta (`lenta`) | `lenta_search`, `lenta_card` | Chrome | Qrator PoW (auto-clears in ~4s, no login); separates regular vs «Карта №1» loyalty price |
| Pyaterochka (`pyaterochka`) | `pyaterochka_search`, `pyaterochka_card` | Chrome | ServicePipe on `5ka.ru` via warm Chrome CDP |
| Perekrestok (`perekrestok`) | `perekrestok_search`, `perekrestok_card` | Chrome | ServicePipe via warm Chrome CDP same-origin catalog JSON |
| Azbuka Vkusa (`av`) | `av_search`, `av_card` | Chrome | ServicePipe via warm Chrome CDP SSR + OCC JSON |
| Dixy (`dixy`) | `dixy_search`, `dixy_card` | Chrome | Qrator on listing API via warm Chrome CDP |

## DIY & Building Materials (`@diy`, 6 chains)

| Store | Tools | Access | Notes & price traps handled |
| --- | --- | --- | --- |
| DOM Lenta / ex-OBI (`domlenta`) | `domlenta_search`, `domlenta_card` | HTTP | Anonymous JSON API on `new.domlenta.ru` (aliases `obi`, `obi_ru`, `dom_lenta`) |
| Baucenter (`baucenter`) | `baucenter_search`, `baucenter_card` | HTTP | Anonymous Next.js SSR; merges dual-unit pricing (per-piece vs per-m²/pack) cleanly |
| Maxidom (`maxidom`) | `maxidom_search`, `maxidom_card` | HTTP | Anonymous Bitrix SSR |
| Petrovich (`petrovich`) | `petrovich_search`, `petrovich_card` | Chrome | Qrator JS check (auto-clears, no login); Moscow/SPb subdomains; separates regular vs club card pricing |
| VseInstrumenti (`vseinstrumenti`) | `vseinstrumenti_search`, `vseinstrumenti_card` | Chrome | ServicePipe via warm Chrome CDP; tagged both `@diy` and `@hardware` |
| Lemana PRO (`lemanapro`) | `lemanapro_search`, `lemanapro_card` | Chrome | Qrator 401 on HTTP via warm Chrome CDP (aliases `lemana`, `leroymerlin`) |

## Pharmacies (`@pharmacy`, 4 chains)

| Store | Tools | Access | Notes & price traps handled |
| --- | --- | --- | --- |
| Uteka (`uteka`) | `uteka_search`, `uteka_card` | HTTP | Cross-chain pharmacy aggregator (Nuxt 3 SSR); returns min/max and partner chain quotes |
| Zdravcity (`zdravcity`) | `zdravcity_search`, `zdravcity_card` | HTTP | Anonymous Next.js SSR; separates warehouse-order vs in-pharmacy booking prices |
| EApteka (`eapteka`) | `eapteka_search`, `eapteka_card` | HTTP | Sber EApteka anonymous Bitrix SSR |
| Apteka.ru (`apteka`) | `apteka_search`, `apteka_card` | Chrome | Qrator HTTP 432 on plain HTTP; clean read-only CDP without login; matches requested pack SKU strictly |

## Digital Goods & C2C Gaming (`@digital`, 5 stores)

All five digital connectors run over pure anonymous HTTP and preserve `delivery_type` trap labels (`offline_activation`, `shared_account`, `rental`) so `compare_prices` never confuses a cheap offline activation or rented account with a real game key or gift.

| Store | Tools | Access | Notes |
| --- | --- | --- | --- |
| Plati.market (`plati`) | `plati_search`, `plati_card` | HTTP | Digiseller JSON API (`api.digiseller.com`); RUB-normalized |
| GGSel (`ggsel`) | `ggsel_search`, `ggsel_card` | HTTP | GGSel public JSON API (`api.ggsel.com`) |
| WMCentre (`wmcentre`) | `wmcentre_search`, `wmcentre_card` | HTTP | SSR HTML (`wmcentre.net` → `wmcentre.su`) |
| FunPay (`funpay`) | `funpay_search`, `funpay_card` | HTTP | C2C gaming exchange (game/section discovery + lots/chips) |
| Playerok (`playerok`) | `playerok_search`, `playerok_card` | HTTP | C2C digital & gaming marketplace (`/v1/catalog` REST + GraphQL cards) |

## Books, Beauty, Fashion & Kids

### Chitai-Gorod — `chitaigorod_*` (2 tools, `@books`, HTTP)
`chitaigorod_search(query, limit)` and `chitaigorod_card(slug_or_url)` read Russian books and stationery via anonymous JSON:API with guest cookie bootstrap.

### Gold Apple — `goldapple_*` (2 tools, `@beauty`, Chrome)
`goldapple_search(query, limit)` and `goldapple_card(item_id_or_url)` read cosmetics and perfumery over warm Chrome CDP using paced in-page `/front/api` GET JSON.

### Lamoda — `lamoda_*` (2 tools, `@fashion`, HTTP → Chrome)
`lamoda_search(query, page)` runs through Chrome CDP; `lamoda_card(sku_or_url)` tries anonymous HTTP GraphQL first (tier 1) and falls back once to in-page GraphQL POST over CDP (`tier_used: graphql_cdp`) if challenged.

### Detsky Mir — `detmir_*` (3 tools, `@kids`, HTTP, category/card only)

| Tool | What it does |
| --- | --- |
| `detmir_categories(parent, limit, region)` | Catalog tree — start here |
| `detmir_category(alias, limit, offset, region)` | Products in a category with real totals |
| `detmir_card(product_id, region)` | Price, rating, online and per-city offline store stock |

Region is set per call (`RU-MOW`, `RU-SPE`, etc., overriding `DETMIR_REGION`). There is intentionally no text search: Detsky Mir's API ignores every text filter and returns its entire catalog, so `detsky_mir` is excluded from `compare_prices` text fan-out and remains available for card verification (`compare_verify_offer`) and category browsing. See [ANTI_BOT.md](ANTI_BOT.md).

## Cross-Border (`@cross_border`)

### AliExpress Russia — `aliexpress_*` (2 tools, Chrome)
`aliexpress_search(query)` (up to 48 RUB tiles) and `aliexpress_card(item_id_or_url)` run through Chrome CDP to avoid x5sec anonymous blocks. Coupon-only prices never land in `price_rub` (the regular price does, with a warning). A card whose price module is suppressed under load reports `price_missing` instead of fabricating a number. Cross-border offers are enriched with RF customs duty in `compare_prices`.

### Taobao — `taobao_*` (2 tools, Chrome + login)
`taobao_search(query, page)` and `taobao_card(item_id_or_url)` run inside your logged-in Chrome so the site signs its own mtop requests. Prices stay in yuan (`cny`) inside `price_native` while `price_rub` remains `null` — never ranked directly against RUB offers.

## Classifieds & Real Estate (`@classifieds`, `@real_estate`)

### Avito — `avito_*` (3 tools, Chrome / opt-in API)

| Tool | What it does |
| --- | --- |
| `avito_search(query, page, location_id, category_id, include_inactive)` | Classifieds search via internal `js/items` API (TLS impersonation + Chrome fallback); preserves `availability` (`active`/`reserved`/`unknown`), drops reserved items when `include_inactive=false` |
| `avito_card(item_id_or_url, photos)` | CDP item page: title, price, description, seller rating/profile, reservation flags, delivery terms, optional up to 3 active photos (`photos`, costly) |
| `avito_seller(seller_id_or_url)` | Seller rating and review count via rendered CDP profile (`/brands/<hash>`, `/user/<hash>/profile`, or bare id; `active_items` stays `null`) |

Free/swap listings arrive with `price_rub: null`, never `0`. Opt-in own-account Official API (`AVITO_CLIENT_ID` + `AVITO_CLIENT_SECRET`) is documented in [OFFICIAL_APIS.md](OFFICIAL_APIS.md).

### Youla — `youla_*` (2 tools, `@classifieds`, HTTP)
`youla_search(query, limit)` and `youla_card(product_id_or_url)` read Russian classifieds over anonymous HTTP (GraphQL + v1 JSON) with `condition_on_card=True`.

### Cian — `cian_*` (2 tools, `@real_estate`, Chrome)

| Tool | What it does |
| --- | --- |
| `cian_search(deal, offer_type, region, rooms, price_min, price_max, area_min, area_max, page)` | Filter-only search for sale, long-term rent, or daily rent (28 offers/page; daily commercial refused) |
| `cian_card(offer_id_or_url)` | Single offer: price & price history, layout, building, address, metro, publisher |

Every listing carries `price_unit` (`total`, `month`, or `day`) so long-term and daily markets are never mixed. Region uses Cian IDs (`1` Moscow, `2` St. Petersburg, `4593` Moscow oblast, `4588` Leningrad oblast, etc.). Read via in-browser JSON API over CDP; excluded from product `compare_prices`.
