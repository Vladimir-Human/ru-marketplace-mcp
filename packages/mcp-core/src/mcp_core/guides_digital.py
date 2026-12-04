"""Per-tool reference guides for digital goods and C2C gaming connectors."""

# START_MODULE_CONTRACT
# PURPOSE: Store behavioral Return/Error guide prose for the 5 digital-goods and C2C gaming connectors.
# SCOPE: Pure static string mapping merged into mcp_core.guides.GUIDES; zero runtime I/O.
# DEPENDS: stdlib __future__.
# LINKS: M-GUIDES-DIGITAL; M-RESOURCES; R-TOOL-RESOURCES; R-GUIDE-CONTRACTS.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# GUIDES_DIGITAL: Per-tool behavioral reference notes for digital goods and gaming tools.
# END_MODULE_MAP

from __future__ import annotations

GUIDES_DIGITAL: dict[str, str] = {
    "plati_search": """## Return Format

PlatiSearchResponse; serialized fields are generated below.
Reads Digiseller's public Plati.market catalog JSON API. price_rub holds genuine
RUB quotes only (non-RUB quotes set price_native + currency with price_rub=None;
OOS/zero/missing prices are None, never 0). Inspect delivery_type and region to
distinguish full keys/gifts from shared accounts, rentals, or offline activations.

## Error Format

ToolError: BadRequestError on empty query or invalid currency/sort;
RateLimitedError on HTTP 429 or active host cooldown; UpstreamTimeoutError on
timeout; TransportDownError on HTTP 4xx/5xx or WAF wall; ParserDriftError on
changed Digiseller JSON envelope.""",
    "plati_card": """## Return Format

PlatiCardResponse; serialized fields are generated below.
Verifies returned Digiseller product_id strictly matches the requested id.
price_rub holds genuine RUB quotes only (non-RUB sets price_native + currency
with price_rub=None; OOS/missing is None, never 0). Exposes delivery_type,
region, edition_options, and merchant storefront alias without buyer PII.

## Error Format

ToolError: BadRequestError on malformed id, off-host URL, or api.digiseller.com
input; NotFoundError on HTTP 404 or missing product; RateLimitedError on HTTP
429 or cooldown; UpstreamTimeoutError on timeout; TransportDownError on HTTP
4xx/5xx or wall; ParserDriftError on id mismatch or schema drift.""",
    "ggsel_search": """## Return Format

GgselSearchResponse; serialized fields are generated below.
Searches POST https://api.ggsel.com/elastic/goods/query with cursor pagination
(next_cursor). price_rub holds genuine RUB (price_wmr) only; non-RUB quotes set
price_native + currency with price_rub=None; inactive/missing prices are None,
never 0. Inspect delivery_type to distinguish keys/gifts from shared accounts
or offline activations.

## Error Format

ToolError: BadRequestError on empty query, bad cursor, or invalid sort;
RateLimitedError on HTTP 429 or active host cooldown; UpstreamTimeoutError on
timeout; TransportDownError on HTTP 4xx/5xx or WAF wall; ParserDriftError on
changed Elastic JSON shape.""",
    "ggsel_card": """## Return Format

GgselCardResponse; serialized fields are generated below.
Reads GET https://api.ggsel.com/goods/{id}?lang=ru and verifies id_goods
matches the requested id. Ignores upstream dummy data.price=0; price_rub holds
genuine RUB (price_wmr) only while USD/EUR stay in price_native + currency with
price_rub=None. Inactive/OOS clears prices and promos to None.

## Error Format

ToolError: BadRequestError on malformed id, off-host URL, or api.ggsel.com
input; NotFoundError on HTTP 404 or missing product; RateLimitedError on HTTP
429 or cooldown; UpstreamTimeoutError on timeout; TransportDownError on HTTP
4xx/5xx or wall; ParserDriftError on id_goods mismatch or schema drift.""",
    "wmcentre_search": """## Return Format

WmcentreSearchResponse; serialized fields are generated below.
Parses visible RUB listings strictly inside .content_views on wmcentre.su
(wmcentre.net redirects to wmcentre.su; .recommend decoys are excluded).
Non-RUB prices set price_native + currency with price_rub=None; OOS/missing is
None, never 0. Qualitative 'менее 10' sales leave sales_count=None while
preserving sales_label.

## Error Format

ToolError: BadRequestError on empty query or invalid page/sort;
RateLimitedError on HTTP 429 or active host cooldown; UpstreamTimeoutError on
timeout; TransportDownError on DDoS-Guard wall, off-host redirect, or HTTP
4xx/5xx; ParserDriftError when catalog markup changes.""",
    "wmcentre_card": """## Return Format

WmcentreCardResponse; serialized fields are generated below.
Parses visible product details inside <article class="node"> and verifies
returned SKU matches the requested id. OOS clears prices/promos and ignores
stale schema.org microdata prices. Exposes aggregate .good_st/.bad_st counts
without buyer review PII.

## Error Format

ToolError: BadRequestError on malformed id or off-host/non-standard-port URL;
NotFoundError on HTTP 404 or missing item; RateLimitedError on HTTP 429 or
cooldown; UpstreamTimeoutError on timeout; TransportDownError on DDoS-Guard
wall, off-host redirect, or HTTP 4xx/5xx; ParserDriftError on SKU mismatch or
markup drift.""",
    "funpay_search": """## Return Format

FunpaySearchResponse; the serialized fields and aliases are generated below.
FunPay organizes listings by game and section (/lots/<id>/ and /chips/<id>/).
When section_id is omitted, promoFilter discovers matched_games first and reads the top
matching section. price_rub carries genuine RUB quotes only (non-RUB quotes set
price_native + currency with price_rub=None; missing/zero is None, never 0).
Chips sections set section_type="chips", delivery_type="Игровая валюта" and unit_label.
Personal seller handles, avatars and profile URLs are never exposed (R-NO-PERSONAL-DATA).

## Error Format

ToolError: BadRequestError on empty query without section_id, invalid section_id/section_type/sort;
NotFoundError on HTTP 404 section; RateLimitedError on HTTP 429 or active host cooldown;
TransportDownError on HTTP 4xx/5xx, HTML wall or body cap; UpstreamTimeoutError on timeout;
ParserDriftError when promoFilter JSON or section table markup changes shape.""",
    "funpay_card": """## Return Format

FunpayCardResponse; the serialized fields and aliases are generated below.
Verifies returned data-offer/alternate offer id strictly matches the requested offer.
price_rub holds genuine RUB quotes only (non-RUB sets price_native + currency with
price_rub=None; missing/zero is None, never 0). Exposes delivery_type, region, server,
unit_label (for chips), availability and aggregate seller_rating (None when '?'/unrated)
without personal seller handles or buyer reviews (R-NO-PERSONAL-DATA).

## Error Format

ToolError: BadRequestError on malformed offer id or off-host/non-standard-port URL;
NotFoundError on HTTP 404 or offer-not-found page; RateLimitedError on HTTP 429 or cooldown;
TransportDownError on HTTP 4xx/5xx or HTML wall; UpstreamTimeoutError on timeout;
ParserDriftError on missing/mismatched offer id or unparseable card markup.""",
    "playerok_search": """## Return Format

PlayerokSearchResponse; the serialized fields and aliases are generated below.
Searches POST https://api.playerok.com/v1/catalog/items with cursor pagination (next_cursor).
price_rub holds genuine RUB quotes only (non-RUB sets price_native + currency with
price_rub=None; missing/zero is None, never 0); old_price_rub comes from rawPrice when
strictly above price_rub. Inspect category and delivery_type to distinguish rentals/accounts
from keys. Personal seller usernames, user ids and avatars are never exposed (R-NO-PERSONAL-DATA).

## Error Format

ToolError: BadRequestError on empty query or unsupported sort; RateLimitedError on HTTP 429
or active host cooldown; TransportDownError on HTTP 4xx/5xx or HTML wall;
UpstreamTimeoutError on timeout; ParserDriftError when catalog JSON shape changes.""",
    "playerok_card": """## Return Format

PlayerokCardResponse; the serialized fields and aliases are generated below.
Reads POST https://playerok.com/graphql and verifies returned id/slug matches the request.
availability derives strictly from ItemStatus (APPROVED -> active, SOLD -> sold,
EXPIRED/CLOSED/REMOVED/BLOCKED/etc. -> inactive); sold/inactive clears stale old_price_rub
and discount_percent. Exposes obtainingType delivery_type/delivery_note, attributes and
aggregate seller_rating (None when unrated) without personal seller data (R-NO-PERSONAL-DATA).

## Error Format

ToolError: BadRequestError on invalid UUID/slug or off-host/api.playerok.com/non-standard-port URL;
NotFoundError on HTTP 404 or GraphQL NOT_FOUND; RateLimitedError on HTTP 429 or cooldown;
TransportDownError on HTTP 4xx/5xx or HTML wall; UpstreamTimeoutError on timeout;
ParserDriftError on GraphQL error or returned id/slug mismatch.""",
}
