"""Per-tool reference guides for pharmacy, books, DIY, and beauty connectors."""

# START_MODULE_CONTRACT
# PURPOSE: Store behavioral Return/Error guide prose for the 12 pharmacy, books, DIY, and beauty connectors.
# SCOPE: Pure static string mapping merged into mcp_core.guides.GUIDES; zero runtime I/O.
# DEPENDS: stdlib __future__.
# LINKS: M-GUIDES-VERTICALS; M-RESOURCES; R-TOOL-RESOURCES; R-GUIDE-CONTRACTS.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# GUIDES_VERTICALS: Per-tool behavioral reference notes for pharmacy, books, DIY, and beauty tools.
# END_MODULE_MAP

from __future__ import annotations

GUIDES_VERTICALS: dict[str, str] = {
    "uteka_search": """## Return Format

UtekaSearchResponse; serialized fields are generated below.
Read-only pharmacy aggregator catalog facts only (never medical advice).
Search hits summarize multiple pharmacy chains (`от X ₽`), so `price_rub` is
always `None` while `min_price_rub`/`max_price_rub`/`avg_price_rub` report the
observed price range (`None` when absent or out of stock, never 0). Pagination
is 1-based externally and translated to Uteka's 0-based `page` query parameter.

## Error Format

ToolError: BadRequestError on empty queries; RateLimitedError on HTTP 429;
UpstreamTimeoutError on HTTP timeouts; TransportDownError on DDoS-Guard walls,
HTTP 5xx, or network faults; ParserDriftError when `__NUXT_DATA__` drifts.""",
    "uteka_card": """## Return Format

UtekaCardResponse; serialized fields are generated below.
Read-only pharmacy catalog facts and cross-chain partner quotes (never medical
advice). `partner_offers` lists pharmacy-chain quotes sorted by `min_price_rub`.
Concrete `price_rub` is populated ONLY when a chain quote has
`has_other_prices=False` and `pharmacy_count == 1`; multi-pharmacy ranges stay
in `min_price_rub`.

## Error Format

ToolError: BadRequestError on invalid/off-host product_id_or_url; NotFoundError
on HTTP 404; RateLimitedError on HTTP 429; UpstreamTimeoutError on timeouts;
TransportDownError on unvalidated redirects, walls, or HTTP 5xx;
ParserDriftError when card `__NUXT_DATA__` drifts.""",
    "zdravcity_search": """## Return Format

ZdravcitySearchResponse; serialized fields are generated below.
Read-only pharmacy catalog facts only (never medical advice). Separates
warehouse order `price_rub` (`priceTypeID=1`) from in-pharmacy booking
`booking_price_rub` (`priceTypeID=7`); booking-only items set
`booking_only=True` and `price_rub=None`. Out-of-stock or zero prices are
`None`, never 0. Pagination uses `PAGEN_1`.

## Error Format

ToolError: BadRequestError on empty queries; RateLimitedError on HTTP 429;
UpstreamTimeoutError on HTTP timeouts; TransportDownError on DDoS-Guard walls,
HTTP 5xx, or network errors; ParserDriftError when `__NEXT_DATA__` drifts.""",
    "zdravcity_card": """## Return Format

ZdravcityCardResponse; serialized fields are generated below.
Read-only pharmacy catalog facts (`dosage`, `release_form`, `pack_count`,
`active_substances`, `manufacturer`, `prescription_required`, `is_vital`,
`price_rub` vs `booking_price_rub`, anonymized `reviews` without usernames) —
never medical advice. Missing or OOS prices are `None`, never 0.

## Error Format

ToolError: BadRequestError on invalid/off-host alias_or_url; NotFoundError on
HTTP 404; RateLimitedError on HTTP 429; UpstreamTimeoutError on timeouts;
TransportDownError on walls or HTTP 5xx; ParserDriftError on missing `productV2`.""",
    "eapteka_search": """## Return Format

EaptekaSearchResponse; serialized fields are generated below.
Read-only pharmacy catalog facts scoped strictly to `.listing.cc-group`
(nav `.bestsellers--item` decoys are excluded) — never medical advice.
Missing or out-of-stock prices are `None`, never 0. Pagination uses `PAGEN_1`.

## Error Format

ToolError: BadRequestError on empty queries; RateLimitedError on HTTP 429;
UpstreamTimeoutError on HTTP timeouts; TransportDownError on WAF walls, HTTP
5xx, or network errors; ParserDriftError when listing markup drifts.""",
    "eapteka_card": """## Return Format

EaptekaCardResponse; serialized fields are generated below.
Read-only pharmacy catalog facts (`dosage`, `pack_count`, `active_substance`,
`manufacturer`, `prescription_required`, `shelf_life_label`, everyday
`price_rub`, separate conditional `personal_price_rub`, `rating`/`review_count`)
— never medical advice. Unrated cards return `rating=None`; OOS clears all prices.

## Error Format

ToolError: BadRequestError on invalid/off-host goods_id_or_url; NotFoundError
on HTTP 404; RateLimitedError on HTTP 429; UpstreamTimeoutError on timeouts;
TransportDownError on WAF walls or HTTP 5xx; ParserDriftError on drifted HTML.""",
    "apteka_search": """## Return Format

AptekaSearchResponse; serialized fields are generated below.
Read-only pharmacy catalog facts over Chrome CDP (never medical advice).
Multi-variant tiles showing `от X ₽` report `min_price_rub` with
`is_from_price=True` and `price_rub=None`; single-pack tiles populate both.
Empty searches exclude `.SearchNotFound` promo carousels.

## Error Format

ToolError: BadRequestError on empty queries; ChallengeRequiredError on Qrator
`err.apteka.ru/432` or `/xpvnsulc/` walls (never cached); TransportDownError on
CDP/navigation failures; ParserDriftError when tiles are missing without empty banner.""",
    "apteka_card": """## Return Format

AptekaCardResponse; serialized fields are generated below.
Read-only SKU-matched pharmacy catalog facts (`dosage`, `release_form`,
`pack_count`, `active_substance`, `manufacturer`, exact SKU `price_rub`, stock,
anonymized `reviews` without author names) — never medical advice. Sibling
dosage offers in JSON-LD are filtered strictly by requested 24-character hex SKU id.

## Error Format

ToolError: BadRequestError on invalid/off-host product_id_or_url; NotFoundError
on 404; ChallengeRequiredError on Qrator `err.apteka.ru/432` or `/xpvnsulc/`;
TransportDownError on CDP failures; ParserDriftError when card payload drifts.""",
    "chitaigorod_search": """## Return Format

ChitaigorodSearchResponse; serialized fields are generated below.
price_rub is the regular single-unit ruble price for available editions.
Out-of-stock (availability_status='canSubscribe') listings always report
in_stock=false and price_rub=null (never 0 or stale historical JSON prices).
Zero matches returns healthy=true with info:no_results.

## Error Format

ToolError: BadRequestError on short query or invalid sort; RateLimitedError on
HTTP 429; UpstreamTimeoutError on request timeout; TransportDownError on
network/5xx/missing guest cookie/WAF wall; ParserDriftError when the JSON:API
envelope no longer parses.""",
    "chitaigorod_card": """## Return Format

ChitaigorodCardResponse; serialized fields are generated below.
Carries isbn[], authors[], publisher, publisher_brand, series, binding, pages,
and specs alongside regular price_rub. Out-of-stock cards report price_rub=null
(never 0). Cashback bonus_points, conditional bonus_price_rub, and offline store
reserve pricing (offline_min_price_rub / offline_shop_count) stay separate.

## Error Format

ToolError: BadRequestError on foreign hosts, web-agr API host, or invalid slug/id;
NotFoundError on HTTP 404; RateLimitedError on HTTP 429; UpstreamTimeoutError on
timeout; TransportDownError on network/5xx/WAF wall; ParserDriftError on schema
drift or id mismatch.""",
    "petrovich_search": """## Return Format

PetrovichSearchResponse; serialized fields are generated below.
price_rub is ALWAYS the regular single-unit retail price (price.retail) for unit.
Conditional 'Карта Петрович' club pricing stays separate in card_price_rub;
dual-unit materials keep alternate-unit pricing (e.g. m2) in alt_unit_price_rub.
Unavailable items return in_stock=false and price_rub=null (never 0). Zero
matches returns healthy=true with info:no_results.

## Error Format

ToolError: BadRequestError on short query or invalid sort; RateLimitedError on
HTTP 429; ChallengeRequiredError when Qrator does not auto-clear in Chrome;
UpstreamTimeoutError on CDP timeout; TransportDownError on CDP/session-406/5xx
faults; ParserDriftError when v5 JSON no longer parses.""",
    "petrovich_card": """## Return Format

PetrovichCardResponse; serialized fields are generated below.
price_rub is the regular retail price (price.retail); conditional 'Карта
Петрович' club pricing stays separate in card_price_rub; dual-unit pricing stays
in alt_unit / alt_unit_price_rub / alt_unit_card_price_rub. Unavailable items
return price_rub=null (never 0). Includes brand, mpn, weight_kg, and specs.

## Error Format

ToolError: BadRequestError on foreign hosts, api.petrovich.ru, or invalid code;
NotFoundError on HTTP 404; RateLimitedError on HTTP 429; ChallengeRequiredError
on Qrator block; UpstreamTimeoutError on CDP timeout; TransportDownError on
CDP/session-406/5xx faults; ParserDriftError on schema drift or code mismatch.""",
    "vseinstrumenti_search": """## Return Format

VseinstrumentiSearchResponse; serialized fields and aliases are generated below.
price_rub is the regular everyday price in rubles and is None when absent or out
of stock — never 0. Historical 'Последняя цена' on OOS tiles is cleared to None;
recently-viewed carousels are excluded. Explicit empty search returns count=0
with info:no_results.

## Error Format

ToolError: BadRequestError on empty query; ChallengeRequiredError on ServicePipe
walls (/xpvnsulc/, /exhkqyad, challenge loader); RateLimitedError on HTTP 429 or
active host cooldown; TransportDownError on CDP/HTTP refusal; ParserDriftError on
unexplained zero-tile renders.""",
    "vseinstrumenti_card": """## Return Format

VseinstrumentiCardResponse; serialized fields and aliases are generated below.
Pass the numeric URL offer ID (product_id, 3..12 digits) or www.vseinstrumenti.ru
/product/<slug>-<id>/ URL — not display sku_code (Код товара). price_rub excludes
bonuses, savings badges, B2B promo discounts, installments and delivery fees, and
is None when absent or out of stock — never 0.

## Error Format

ToolError: BadRequestError on off-host, non-standard port, or malformed ID/URL;
NotFoundError on HTTP 404 or soft 404; ChallengeRequiredError on ServicePipe wall;
RateLimitedError on HTTP 429; ParserDriftError on card product_id mismatch or drift.""",
    "goldapple_search": """## Return Format

GoldappleSearchResponse; serialized fields and aliases are generated below.
Reads same-origin GET /front/api/search/autocomplete (up to 10 top matching items).
price_rub is the everyday price without a loyalty card and is None when absent,
OOS, or loyalty-only — never 0. Conditional loyalty-card prices stay in
card_price_rub; promocodes stay in promo_note. Zero-match Diginetica fallback
recommendations are filtered to count=0 with info:no_results.

## Error Format

ToolError: BadRequestError on empty query; ChallengeRequiredError when Gold Apple
device check does not clear; RateLimitedError on HTTP 429 or active host cooldown;
TransportDownError on WAF 403 (#c8df34), 5xx, or UTF-8 body cap; ParserDriftError
on malformed JSON or missing data.products.""",
    "goldapple_card": """## Return Format

GoldappleCardResponse; serialized fields and aliases are generated below.
Reads same-origin GET /front/api/catalog/product-card/base with all shade/volume
variants. price_rub is strictly the everyday price without a loyalty card
(neutralizing bestLoyalty's inverted price.old field); conditional loyalty-card
prices stay in card_price_rub. Missing or OOS prices are None — never 0.

## Error Format

ToolError: BadRequestError on off-host, non-standard port, or malformed itemId/URL;
NotFoundError on HTTP 404; ChallengeRequiredError on device check; RateLimitedError
on HTTP 429; TransportDownError on WAF 403/5xx/body cap; ParserDriftError on
itemId mismatch or missing required card keys.""",
    "domlenta_search": """## Return Format

DomlentaSearchResponse; serialized fields are generated below.
price_rub is the everyday ruble price (converted from integer kopecks) with explicit price_unit
('шт.', 'уп.', 'м²', 'м.п.', 'кор.', 'л', 'кг') and optional secondary_price_rub / secondary_price_unit.
Missing or OOS prices are None — never 0; cashback is never quoted as price_rub. Zero matches return healthy=True with info:no_results.

## Error Format

ToolError: BadRequestError on short query or invalid sort; RateLimitedError on HTTP 429 (with host_cooldowns);
ChallengeRequiredError on QRATOR/WAF HTML wall; TransportDownError/UpstreamTimeoutError on network failure; ParserDriftError on API drift.""",
    "domlenta_card": """## Return Format

DomlentaCardResponse; serialized fields are generated below.
Returns single-SKU offer detail verified against the requested product_id, with price_rub/price_unit, stock_qty,
stores_in_stock, and category_path. OOS clears price_rub/old_price_rub/discount_percent to None.

## Error Format

ToolError: BadRequestError on off-host/malformed input or non-standard port; NotFoundError when product_id is absent;
RateLimitedError on HTTP 429; ChallengeRequiredError on QRATOR wall; ParserDriftError on SKU mismatch or schema drift.""",
    "baucenter_search": """## Return Format

BaucenterSearchResponse; serialized fields are generated below.
price_rub is the everyday ruble price with explicit price_unit ('шт.', 'м²', 'упак.', 'л') and separate
secondary_price_rub / secondary_price_unit for dual-unit flooring/paint items. Bonus points are excluded; OOS clears prices to None.

## Error Format

ToolError: BadRequestError on short query; RateLimitedError on HTTP 429; ChallengeRequiredError on DDoS-Guard wall;
TransportDownError/UpstreamTimeoutError on HTTP/network error; ParserDriftError when __NEXT_DATA__ shape drifts.""",
    "baucenter_card": """## Return Format

BaucenterCardResponse; serialized fields are generated below.
Combines live regional dual-unit price/stock/rating from article search with SSR card specifications, dimensions, and breadcrumbs.
Returned article is strictly verified against requested article.

## Error Format

ToolError: BadRequestError on off-host/malformed input; NotFoundError when article is absent; RateLimitedError on HTTP 429;
ChallengeRequiredError on DDoS-Guard wall; ParserDriftError on article mismatch or SSR drift.""",
    "maxidom_search": """## Return Format

MaxidomSearchResponse; serialized fields are generated below.
price_rub is the everyday ruble price with explicit price_unit ('шт.', 'уп.', 'м²', 'м.п.'); HTML-commented template prices and
hidden 0 ₽ placeholders are stripped. Maxidom card discounts stay separate in club_price_rub. OOS clears prices to None.

## Error Format

ToolError: BadRequestError on short query; RateLimitedError on HTTP 429; ChallengeRequiredError on active SmartCaptcha/WAF wall;
TransportDownError/UpstreamTimeoutError on HTTP/network failure; ParserDriftError when catalog tile markup drifts.""",
    "maxidom_card": """## Return Format

MaxidomCardResponse; serialized fields are generated below.
Bare numeric codes resolve their canonical /catalog/<section>/<code>/ URL before reading tgConfig, vueImpression, SSR stock,
and characteristics. Returned product code is strictly verified.

## Error Format

ToolError: BadRequestError on off-host/malformed input; NotFoundError when code is absent; RateLimitedError on HTTP 429;
ChallengeRequiredError on active SmartCaptcha wall; ParserDriftError on code mismatch or markup drift.""",
    "lemanapro_search": """## Return Format

LemanaproSearchResponse; serialized fields are generated below.
Reads window.INITIAL_STATE['plp'] via Chrome CDP. price_rub carries everyday ruble price with price_unit ('шт.', 'м²', 'уп.'),
separate secondary_price_rub / secondary_price_unit (e.g. 'кор.' alongside 'м²'), and separate club_price_rub for Pro/club prices.

## Error Format

ToolError: BadRequestError on short query or invalid sort; RateLimitedError on HTTP 429; ChallengeRequiredError on QRATOR 401/wall;
UpstreamTimeoutError on CDP timeout; TransportDownError on CDP failure; ParserDriftError on state drift.""",
    "lemanapro_card": """## Return Format

LemanaproCardResponse; serialized fields are generated below.
Navigates strictly to /product/p-<id>/ via Chrome CDP and verifies returned PDP product_id matches requested id.
Returns dual-unit pricing, Pro/club separation, rating, description, and characteristics.

## Error Format

ToolError: BadRequestError on off-host/API-host/non-standard-port input; NotFoundError on HTTP 404 or PDP statusCode=404;
RateLimitedError on HTTP 429; ChallengeRequiredError on QRATOR wall; UpstreamTimeoutError on CDP timeout; ParserDriftError on ID mismatch.""",
}
