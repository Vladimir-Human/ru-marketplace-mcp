"""Additional per-tool reference guides split out of :mod:`mcp_core.guides`.

Kept separate solely to stay under the module line budget; imported and merged
into :data:`mcp_core.guides.GUIDES` so callers see one mapping.
"""
# START_MODULE_CONTRACT
# PURPOSE: Hold Wave S2 and compare_basket per-tool behavioral guide text merged into mcp_core.guides.GUIDES.
# SCOPE: Static markdown guidance text for M.Video, Eldorado, Price.ru, Youla, KNS, NIX, OnlineTrade and comparison tools.
# DEPENDS: none (pure string table).
# LINKS: M-RESOURCES; M-COMPARE-BASKET; R-TOOL-RESOURCES; R-GUIDE-CONTRACTS; R-COMPARE-BASKET; R-PRICE-WATCHLIST.opt-in.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# WATCHLIST_STORAGE: Shared consent rules for listing and scanning saved watches.
# GUIDES_EXTRA: Additional per-tool reference text keyed by tool name.
# END_MODULE_MAP

from __future__ import annotations

# START_BLOCK_GUIDES_EXTRA
WATCHLIST_STORAGE = """The watchlist uses `MARKETPLACE_PRICE_HISTORY_DB` first, then `MCP_PRICE_HISTORY_DB`.
When neither is set, DSH can share a valid local history path only with `MARKETPLACE_DSH_WATCHLIST_HISTORY=1`,
`MARKETPLACE_GROCERY_TOOLS=1` and `MCP_PRICE_HISTORY=1`. History alone does not grant watchlist access.
Without an opted-in path, list and scan return `enabled=false` and create no files."""

GUIDES_EXTRA: dict[str, str] = {
    "mvideo_search": """## Return Format

MvideoSearchResponse; the serialized fields and aliases are generated below.
price_rub is the regular ruble price (salePrice, or basePrice if salePrice is absent)
and is None when absent — never 0. M.Club bonus rubles stay in bonus_rubles and are
never subtracted from price_rub. Zero matches return items=[] with info:no_results.

## Error Format

ToolError: BadRequestError on empty/whitespace query; RateLimitedError on HTTP 429;
TransportDownError on HTTP 4xx/5xx, transport errors or body cap; ParserDriftError
when the BFF search or details-list shape cannot be parsed.""",
    "mvideo_card": """## Return Format

MvideoCardResponse; the serialized fields and aliases are generated below.
price_rub is the regular ruble price and is None when absent — never 0; M.Club
bonus rubles stay in bonus_rubles. Watch is_showcase, available_only_in_store,
and used_product_type warnings before treating a listing as new retail stock.

## Error Format

ToolError: BadRequestError when no numeric SKU can be extracted or host is not mvideo.ru;
NotFoundError on HTTP 404; RateLimitedError on HTTP 429; TransportDownError on HTTP 4xx/5xx
or network failures; ParserDriftError on unreadable BFF card JSON.""",
    "eldorado_search": """## Return Format

EldoradoSearchResponse; the serialized fields and aliases are generated below.
Returns up to 60 matches from the initial /search.data chunk (no multi-page cursor).
price_rub is the regular customer price in rubles and is None when absent — never 0;
M.Club bonus rubles stay in bonus_rubles. Unrated items have rating=None (never 0).

## Error Format

ToolError: BadRequestError on empty/whitespace query; RateLimitedError on HTTP 429;
TransportDownError on HTTP 4xx/5xx, empty body or network failure; ParserDriftError
when the turbo-stream payload lacks initialListingChunk.""",
    "eldorado_card": """## Return Format

EldoradoCardResponse; the serialized fields and aliases are generated below.
price_rub is the regular customer price in rubles and is None when absent — never 0;
M.Club bonus rubles (mpoints) stay in bonus_rubles. Embedded buyer reviews strip all
reviewer names and author ids (R-NO-PERSONAL-DATA).

## Error Format

ToolError: BadRequestError on off-host, legacy /cat/detail/ or malformed input;
NotFoundError on HTTP 404 / ErrorResponse(404); RateLimitedError on HTTP 429;
TransportDownError on HTTP 4xx/5xx or network failure; ParserDriftError on unreadable data.""",
    "priceru_search": """## Return Format

PriceRuSearchResponse; the serialized fields and aliases are generated below.
Multi-shop aggregated models (`item_type="model"`) populate `min_price_rub`/`max_price_rub`/`avg_price_rub`
and `shop_count`/`offer_count`, leaving `price_rub=None` so an unverified "от X ₽" range is never mistaken
for a concrete single-retailer SKU price. Standalone offers (`item_type="offer"`, handle `offer:<id>`)
populate concrete `price_rub`, `shop_name` and `availability`. Missing prices are None, never 0.

## Error Format

ToolError: BadRequestError on empty query, unsupported sort or non-positive region_id;
RateLimitedError on HTTP 429; TransportDownError on HTTP 403/418/5xx, HTML DDoS-Guard wall or network failure;
UpstreamTimeoutError on timeout; ParserDriftError when /v4/search JSON changes shape.""",
    "priceru_card": """## Return Format

PriceRuCardResponse; the serialized fields and aliases are generated below.
For catalog models, `offers` carries concrete retail store offers from `/v4/models/{id}/offers`;
`price_rub` and `min_price_shop` come strictly from the cheapest concrete priced offer in `offers`
(never copied from an unverified range when `offers` is empty). Ratings normalize 0..100 to 0..5.
Reviewer personal author names are omitted (`R-NO-PERSONAL-DATA`). Missing prices are None, never 0.

## Error Format

ToolError: BadRequestError on foreign/malformed item_id_or_url or invalid region_id;
NotFoundError when the model, offer or URL slug does not exist; RateLimitedError on HTTP 429;
TransportDownError on HTTP 403/418/5xx or HTML wall; ParserDriftError when payload shape changes.""",
    "youla_search": """## Return Format

YoulaSearchResponse; the serialized fields and aliases are generated below.
Prices convert upstream integer kopecks to RUB; free ("Бесплатно") and negotiable listings return
`price_rub=None`, never 0. Search rows do not carry item condition (`condition_on_card=True`);
call `youla_card` to verify new vs used. Pass `next_cursor` for pagination while `has_next_page=True`.

## Error Format

ToolError: BadRequestError on empty query, invalid 24-hex city_id or unsupported sort;
RateLimitedError on HTTP 429; TransportDownError on HTTP 403/5xx, HTML wall or network failure;
UpstreamTimeoutError on timeout; ParserDriftError on GraphQL errors or missing data.feed.items.""",
    "youla_card": """## Return Format

YoulaCardResponse; the serialized fields and aliases are generated below.
`price_rub` is the buyer-payable price in RUB (after seller discount); `old_price_rub` and `discount_percent`
appear only during a verified seller discount (conflicting discounts return `price_rub=None` with a warning).
`availability` derives strictly from Youla boolean flags (`is_published`/`is_sold`/`is_archived`/`is_deleted`/`is_blocked`).
`seller.shop_name` is populated only for commercial shops (`is_shop=true` / commercial type), never private persons.

## Error Format

ToolError: BadRequestError on foreign/malformed item_id_or_url; NotFoundError on HTTP 404;
RateLimitedError on HTTP 429; TransportDownError on HTTP 403/5xx or HTML wall;
ParserDriftError when v1 product JSON changes shape.""",
    "kns_search": """## Return Format

KnsSearchResponse; serialized fields are generated below.
Prices are rubles: `price_rub` is the everyday retail price (including VAT as
shown on KNS) and the only price to quote/rank; `club_price_rub` («Клубная цена»)
is conditional and stays separate; `old_price_rub` is the struck-through reference.
Missing prices are null, never 0. Exact-SKU queries may redirect once on kns.ru
to a product card (`extraction="card_html"`, `info:redirected_to_product`). Zero
results returns healthy empty items with `info:no_results` (promo `spec_offers` dropped).

## Error Format

ToolError: BadRequestError for queries shorter than 2 characters;
RateLimitedError on HTTP 429 or bot challenge; UpstreamTimeoutError on HTTP
timeouts; TransportDownError on HTTP 5xx, off-host redirect, or network errors;
ParserDriftError when product markup disappears.""",
    "kns_card": """## Return Format

KnsCardResponse; serialized fields are generated below.
`price_rub` is the everyday retail price (null when absent, never 0);
`club_price_rub` and `old_price_rub` stay separate. Includes `vat_note`,
`in_stock`, `availability`, `pickup_info`, `delivery_info`, `rating`, `review_count`.
Written review texts live on separate `/otzyvy/` pages and are not fetched.

## Error Format

ToolError: BadRequestError when `slug_or_url` is not a valid KNS slug or
`https://www.kns.ru/product/<slug>/` URL; NotFoundError on HTTP 404;
RateLimitedError on HTTP 429 or bot challenge; UpstreamTimeoutError on HTTP
timeouts; TransportDownError on HTTP 5xx or network errors; ParserDriftError
when product card markup is absent.""",
    "nix_search": """## Return Format

NixSearchResponse; serialized fields are generated below.
`price_rub` is the everyday Moscow retail price («ЦЕНА», right column in two-price
rows, left column in single-price rows) — quote and rank this one. `superprice_rub`
is the conditional prepayment/branch «СУПЕРЦЕНА» and stays separate.
`in_stock_now=True` marks immediate shelf availability (`ЕСТЬ`) vs dated supply
(`08.12`, `in_stock_now=False`). Missing prices are null, never 0.

## Error Format

ToolError: BadRequestError for queries shorter than 2 characters or invalid
`NIX_STORE`; RateLimitedError on HTTP 429 or bot challenge; UpstreamTimeoutError
on HTTP timeouts; TransportDownError on HTTP 5xx, session failure, or network
errors; ParserDriftError when FastSearch JSON/table markup drifts.""",
    "nix_card": """## Return Format

NixCardResponse; serialized fields are generated below.
Decodes NIX's `windows-1251` product page. Separates `price_rub` (everyday retail
«ЦЕНА»), `superprice_rub` (prepayment/branch «СУПЕРЦЕНА»), and `corporate_price_rub`
(«за б/н юрлицам»). Monthly credit figures (`#online_credit`) are excluded.
`specs` contains up to 30 `#PriceTable` hardware rows.

## Error Format

ToolError: BadRequestError when `good_id_or_url` is not a positive numeric
`good_id` or `https://www.nix.ru/autocatalog/..._<id>.html` URL; NotFoundError
on HTTP 404 or `/goods.php` redirect to `/price/index.html`; RateLimitedError
on HTTP 429 or bot challenge; UpstreamTimeoutError on HTTP timeouts;
TransportDownError on HTTP 5xx or network errors; ParserDriftError when card
markup is absent.""",
    "onlinetrade_card": """## Return Format

OnlinetradeCardResponse; serialized fields and aliases are generated below.
price_rub is the regular everyday price in rubles and is None when absent or
when only a conditional ON-club price is shown — never 0. old_price_rub is the
displayed strikethrough price; club_price_rub holds any separately shown ON-club
member price. ON-bonus cashback and accessory recommendation tiles are excluded.
mpn carries Код производителя / schema.org sku; rating and review_count come
from schema.org AggregateRating.

## Error Format

ToolError: BadRequestError when no positive 4..12-digit product code can be
extracted or the URL host/path is outside onlinetrade.ru/catalogue;
NotFoundError on HTTP 404 or explicit missing-product pages;
ChallengeRequiredError (challenge_required) on ServicePipe /xpvnsulc/ or loader
walls (never cached); RateLimitedError on HTTP 429; TransportDownError on CDP
or blocked navigation failures; ParserDriftError when a rendered card has
neither title nor price without challenge evidence.""",
    "onlinetrade_search": """## Return Format

OnlinetradeSearchResponse; serialized fields and aliases are generated below.
Queries are encoded in windows-1251 as /sitesearch.html requires. price_rub is
the regular everyday price in rubles and is None when absent or club-only —
never 0. Separate ON-club prices appear in club_price_rub; ON-bonus cashback is
excluded. An explicit empty-search page returns count=0 with an info:no_results
note and healthy=true rather than parser_drift.

## Error Format

ToolError: BadRequestError on whitespace-only queries; ChallengeRequiredError
(challenge_required) on ServicePipe /xpvnsulc/ or loader walls (never cached);
RateLimitedError on HTTP 429; TransportDownError on CDP or blocked navigation
failures; ParserDriftError when a rendered page yields zero product tiles
without an empty-search notice or challenge evidence.""",
    "compare_basket": """## Return Format

BasketResponse; serialized fields and aliases are generated below.
Choose 2..15 distinct strings (one listing each), or 2..15 grocery lines
with `query`, positive `quantity` and `unit` (g, kg, ml, l, pcs or package).
Keep formats separate. A plan uses `sort_by=price` and grocery sources only
(default `@grocery`); the minimum is the cost of fulfilling the line, not a
single pack. Weighed purchases are estimates. Never guess stock.
Use `required_attributes` for explicit fat, egg category, type or brand.
`preferred_brands`, `preferred_attributes` and `preferred_package_size` break
cost ties unless `allow_substitutes=false` makes them required. Missing brand
evidence cannot clear `excluded_brands`. `use_online_tiers=true` prices only
eligible online pack tiers with known stock; never assume card discounts.

Each entry in `items` reports `best_offer` and
per-source prices in `store_prices_rub`; non-comparable accessories, wrong
conditions/variants/quantities and unpriced rows are excluded. Never add those
per-item minima to quote a single order. On Yandex Eda one source can list
many storefronts, including different branches of the same chain. Use
`(source, store_key)` on the chosen offer and each single-store row, not the
seller name. An offer without a known Yandex Eda storefront can only count
towards the split basket. `best_single_store` is still the source name; its
first full-coverage row identifies the winning storefront. An empty `store_key`
means source-level totals only, not verification of a specific branch. Base totals
exclude delivery. For quantity plans `best_offer.purchase` shows count, bought
quantity, surplus, line cost and estimates. `item_offers` shows each shop’s
picks when space permits. Shared stock is allocated in input order separately
for single and split plans; combine overlapping needs on `stock_conflict`.
`single_store_totals` lists stores with `matched_items`,
`missing_items`, `complete_coverage` and `total_rub` (sum of matched items only;
`null` when zero items matched — never `0`). Full-coverage stores rank first by
lowest `total_rub`, followed by partial stores (most matched items, then lowest
`total_rub`). `best_single_store` and `best_single_store_total_rub` name the
cheapest full-coverage store, or `null` when no store covers all items.
`split_basket_total_rub` sums `best_offer.price_rub` for strings and
`best_offer.purchase.line_total_rub` for explicit plans across all
queried stores (`split_complete=false` and `split_missing_items` when any item
has no comparable match); `split_savings_rub` is `best_single_store_total_rub`
minus `split_basket_total_rub`, or `null` if no store covers all items or if
`sort_by='unit_price'` selects differing package sizes across stores
(`unit_price_pack_mismatch:` warning — never clamped from a negative delta to `0`).
Oversized answers drop whole non-essential fields/rows (never slicing URLs or
titles) to stay under 40,000 characters while keeping all numeric totals intact
(`info:basket_trimmed:`).

Use `options.location` and `options.freshness` as in `guide://compare/compare_prices`.
The card limit applies per item. Check `locations`: a requested store or region is
not proof of stock or delivery to an address. Branches cannot share spend or fees.

With `sort_by="price"`, `options.checkout` estimates a separate scenario. Example
with illustrative terms and a store code; replace them with the actual branch facts:
```json
{"items":["молоко 1 л","кофе в зёрнах"],"sources":["magnit"],"options":{
  "location":{"stores":{"magnit":"123456"}},"freshness":{"max_age_s":300},
  "checkout":{
    "profile":{"loyalty_programs":["magnit_plus"]},
    "rules":[{"source":"magnit","store_key":"123456","promotion_id":"example-50",
              "kind":"threshold","loyalty_program":"magnit_plus","confirmed":true,
              "min_spend_rub":1000,"discount_rub":50}],
    "delivery":{"rates":[{"source":"magnit","store_key":"123456","fee_rub":149,"free_from_rub":1500}]}
  }
}}
```
`rules` require a request-only `profile`; `delivery` can stand alone. Only set
`confirmed` for documented terms. Match each rule and rate to the exact `(source, store_key)`.
`min_order_rub` and `free_from_rub` use that order’s goods after discounts. Only
`fee_rub` is waived; set unknown mandatory charges to null, not zero. Check
`checkout.cost_status`, `complete` and `gaps` before using `checkout.total_rub`
or `net_savings_rub`. Without priced delivery the total is null. No order is placed.

## Error Format

ToolError: BadRequestError before any marketplace I/O when `items` has fewer
than 2 or more than 15 queries, contains blank/short (<2 chars) or duplicate
queries, names an unknown source or unknown `@category` preset, requests a
source deselected by `MARKETPLACE_SOURCES`, or passes invalid `sort_by` or
`eur_rub_rate`. Per-source runtime failures do not raise — they appear in
per-item `sources_failed` and top-level `complete=false` / `partial:` warnings.
A shop that requires verification is paused for this basket only (`source_paused:`).
Continue with the other shops. Do not present a partial comparison as exhaustive.""",
    "compare_from_url": """## Return Format

UrlCompareResponse; serialized fields are generated below.
Validates `url` against `mcp_core.sources` `page_hosts` before any network call, reads the source card,
strips seller promo spam without inventing MPN/GTIN, and compares comparable everyday RUB offers across other stores.
`savings_rub` and `savings_pct` appear only when the source card carries an everyday RUB price and another store is strictly cheaper.
Use `options.location`, `options.freshness` and `options.checkout.profile` as in
`guide://compare/compare_prices`. A freshness policy requires fresh price evidence
on both sides for savings. `comparison.personalized` never sets those savings.
Use `compare_basket` for delivery rates and branch rules.

## Error Format

ToolError: BadRequestError on off-host, SSRF, userinfo, non-standard port, homepage, API-only or unsupported source URLs,
unknown `@category` presets, or cards lacking identifying fields; upstream card/search ConnectorErrors propagate with their structured error codes.""",
    "compare_price_history": """## Return Format

PriceHistoryResponse; serialized fields are generated below.
Strictly opt-in via `MCP_PRICE_HISTORY=1` or `MCP_PRICE_HISTORY_DB` (zero disk writes or directory creation when unset).
Reports min/max/median/trend and factual fake-discount flags (`claimed_old_price_above_historical_max`,
`discounted_price_above_window_median`, `pre_discount_price_spike`, `claimed_old_price_not_above_current`) with exact numeric evidence.

## Error Format

ToolError: BadRequestError on empty `source`/`product_id` or non-positive/non-finite price inputs.""",
    "compare_review_signals": """## Return Format

ReviewSignalsReport; serialized fields are generated below.
100% pure offline statistical diagnostics: date-burst windows, near-duplicate shingle clusters,
zero-text/ultra-short 5-star share, star-distribution skew (bimodal / 5-star saturation / 1-star spike),
and negation-guarded recurring defect counts (7 topics). Exposes raw counts/ratios only — never a fabricated fake score or reviewer PII.

## Error Format

Validation error if `reviews` exceeds 1000 items or has invalid schema.""",
    "compare_watchlist": f"""## Return Format

WatchlistResponse; serialized fields are generated below.
Opt-in local SQLite price-drop watchlist (`price_watchlist` table, coexisting with
`price_observations` in WAL mode). This tool never writes to marketplaces.
{WATCHLIST_STORAGE}
`action='evaluate'` returns `alert` (`triggered`, `reasons`, `delta_to_target_rub`,
`drop_from_history_pct`) without mutating everyday `compare_prices` ranking.

## Error Format

ToolError: BadRequestError on missing required arguments, non-positive/NaN/inf/bool target prices,
control characters in queries, unknown sources, invalid `sort_by`, unknown `watch_id`, or non-public/credentialed/IP links.
Corrupt or unreadable SQLite files never crash and return a redacted `warning` with OS paths stripped.""",
}
# END_BLOCK_GUIDES_EXTRA
