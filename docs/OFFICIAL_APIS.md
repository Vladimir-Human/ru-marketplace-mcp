# Optional Official / Partner APIs (Opt-In, Read-Only)

Every connector in `ru-marketplace-mcp` stays keyless by default. When no API
environment variables are set, Wildberries, Ozon, Yandex Market, and Avito behave
identically to the standard anonymous HTTP / operator-Chrome CDP setup, with zero
extra network calls and zero key requirements.

Operators who own seller or partner accounts can opt in to read-only official
APIs by supplying credentials via runtime environment variables.

## Routing Modes (`<SOURCE>_API_MODE`)

Each supported connector exposes an `<SOURCE>_API_MODE` setting (`auto` by default):

| Mode | Behavior |
|---|---|
| `auto` *(default)* | Keyless when credential env vars are unset (zero changes). When credentials are set, uses the official API for supported own-account reads and falls back to the public web/CDP path for third-party items or public marketplace search (adding an `info:official_api_fallback` or `info:official_api_unsupported` note in `meta.warnings`). |
| `official` | Official API only — never falls back to web/CDP. Raises `auth_missing` if credentials are absent. Search tools search only the authenticated seller/business/account catalog and tag `meta.warnings` with `info:official_api_seller_catalog_only`. |
| `web` | Forces the keyless web/CDP path even when API credentials exist in the environment. On Ozon, `OZON_API_MODE=web` is also required when opting into open-card reading with `OZON_OPEN_CARD_SKU`. |

Responses served by an official API carry `meta.source_tier = "official_api"` (and
`tier_used = "official_api"` on Ozon/Avito, `transport = "official_api"` on WB
items, `meta.extraction = "official_api"` on Yandex).

## Environment Variables & Official Portals

| Platform | Runtime Env Vars | Mode Var | Official Portal | Allowlisted Hosts |
|---|---|---|---|---|
| Wildberries | `WB_API_KEY` | `WB_API_MODE` | [dev.wildberries.ru](https://dev.wildberries.ru/) | `content-api.wildberries.ru`, `discounts-prices-api.wildberries.ru`, `feedbacks-api.wildberries.ru` |
| Ozon | `OZON_CLIENT_ID`, `OZON_API_KEY` | `OZON_API_MODE` | [docs.ozon.ru/api/seller](https://docs.ozon.ru/api/seller/) | `api-seller.ozon.ru` |
| Yandex Market | `YANDEX_MARKET_API_KEY` *(alias: `YANDEX_API_KEY`)*, optional `YANDEX_MARKET_BUSINESS_ID` | `YANDEX_MARKET_API_MODE` *(alias: `YANDEX_API_MODE`)* | [yandex.ru/dev/market/partner-api](https://yandex.ru/dev/market/partner-api/doc/ru/) | `api.partner.market.yandex.ru` |
| Avito | `AVITO_CLIENT_ID`, `AVITO_CLIENT_SECRET` | `AVITO_API_MODE` | [developers.avito.ru](https://developers.avito.ru/) | `api.avito.ru` |

For Yandex Market, omitting `YANDEX_MARKET_BUSINESS_ID` triggers a once-per-process discovery call (`GET /v2/campaigns`).
For Avito, the connector exchanges `AVITO_CLIENT_ID` and `AVITO_CLIENT_SECRET` via OAuth2 `client_credentials` (`POST https://api.avito.ru/token`) and caches the bearer token strictly in memory until expiry.

## Official API vs Public Web/CDP Scope

Official marketplace APIs are seller and partner cabinet APIs, not public
cross-marketplace search engines. The table below distinguishes what each
official API genuinely reads from what requires the public web/CDP path:

| Platform | Tool | Official API Endpoint (Read-Only) | Scope & Limitations |
|---|---|---|---|
| Wildberries | `wb_card` | `POST /content/v2/get/cards/list` + `GET /api/v2/list/goods/filter` | Authenticated seller's own cards & prices only (`wallet_price_rub=null` — WB Club `clubDiscountedPrice` is never placed in WB Wallet; warehouse stock omitted -> `total_quantity=null`). Third-party SKUs fall back to public web in `auto` mode. |
| Wildberries | `wb_reviews` | `GET /api/v1/feedbacks` (`take=5000`) | Authenticated seller's own product feedbacks; buyer `userName` is stripped; `feedback_count=null` (bounded store-wide scan filtered by `imtId`). |
| Wildberries | `wb_questions` | `GET /api/v1/questions` (`take=5000`) | Authenticated seller's own product questions & answers. |
| Wildberries | `wb_search` | `POST /content/v2/get/cards/list` (`textSearch`) | Seller's own cards only. In `auto` mode stays on public search; in `official` mode searches own cards with `info:official_api_seller_catalog_only`. |
| Wildberries | `wb_root_info`, `wb_seller`, `wb_categories`, `wb_category_products` | Public CDN / web | No public third-party equivalent in Seller API. |
| Ozon | `ozon_card` | `POST /v3/product/info/list` + `POST /v5/product/info/prices` | Authenticated seller's own SKUs only (parses Ozon 4-decimal string prices like `"1000.0000"`; no Ozon-Card buyer price, no public rating, no customs duty). |
| Ozon | `ozon_reviews` | `POST /v1/review/list` (`sort_dir=DESC`) | Authenticated seller's own reviews only (requires Ozon Premium Plus; 403 falls back in `auto` mode, surfaces `permission_denied` in `official` mode; scans up to 100 newest store-wide reviews filtered by SKU, so `reviews_count=null`, `useful=null`, omitted `photos_amount` -> `null`). |
| Ozon | `ozon_search` | `POST /v3/product/list` + `POST /v3/product/info/list` | Seller's own store only. In `auto` mode stays on public web/CDP search; in `official` mode filters own store with `info:official_api_seller_catalog_only`. |
| Ozon | `ozon_seller` | Public storefront / open card (no Seller API) | Reads public seller legal disclosures only (`OZON_API_MODE=auto` or `web`); refused with `bad_request` in `official` mode. |
| Yandex Market | `yandex_card` | `POST /v2/businesses/{id}/offer-mappings?limit=200` (paginated via `page_token`, up to 5 pages) + optional `POST /v2/businesses/{id}/goods-feedback` | Authenticated business's own offers & feedbacks only (`price_rub` from `basicPrice.value`, `price_with_plus=null`, `review_count=null`, reviewer authors omitted). *Note: `goods-feedback` `modelIds` filter is unverified against newer Yandex Partner API model-filter deprecations; offers without a numeric `marketModelId` skip feedback calls with an `info:` warning.* |
| Yandex Market | `yandex_search` | `POST /v2/businesses/{id}/offer-mappings?limit=200` | Authenticated business catalog only. In `auto` mode stays on public SSR search; in `official` mode filters own offers with `info:official_api_seller_catalog_only`. |
| Avito | `avito_card` | `GET /core/v1/accounts/self` + `GET /core/v1/items` + `GET /core/v1/accounts/{uid}/items/{id}/` | Authenticated account's own listings only (no gallery photo URLs; `photos_status=null` with an `info:official_api_no_photos` note when `photos > 0`). |
| Avito | `avito_seller` | `GET /core/v1/accounts/self` + `GET /ratings/v1/info` | Authenticated account's own profile & rating only. Email, phone, and private-person names are never returned. |
| Avito | `avito_search` | `GET /core/v1/items` | Authenticated account's own ads only. In `auto` mode stays on public web/CDP search; in `official` mode filters one page (up to 100 own listings) with `total_count=null`, accurate `excluded_inactive`, and `info:official_api_seller_catalog_only`. |

## Security & Data Truth Guarantees

The shared transport (`mcp_core.official_api`) permits only `GET` and read-only query or token `POST` requests; mutating methods (`PUT`, `PATCH`, `DELETE`) and all order, repricing, or reply endpoints are refused.

Official API keys are read solely from runtime process `os.environ` — `.env` files on disk are ignored and credentials are never written to disk, fixtures, or `.grace/`. Pass them through your MCP client's process environment and never commit them. All credential env vars (`WB_API_KEY`, `OZON_API_KEY`, `OZON_CLIENT_ID`, `YANDEX_MARKET_API_KEY`, `YANDEX_API_KEY`, `AVITO_CLIENT_ID`, `AVITO_CLIENT_SECRET`), auth headers (`Authorization`, `Api-Key`, `Client-Id`, `X-Client-Secret`), form/JSON secrets (`client_secret`, `access_token`), and runtime Avito OAuth2 bearer tokens (with or without `Bearer` prefix) are scrubbed from errors, `ToolError` JSON, and stderr logs.

Official API calls enforce HTTPS-only host allowlists, keep redirects disabled (`follow_redirects=False`), stream bounded response bodies, and never retry `4xx` or `429` responses. Selfcheck canaries (`yandex_selfcheck`, `avito_selfcheck`) bypass official mode so they always verify public web/SSR/CDP parsers. Missing or zero prices always map to `None` (never `0.0`), while `401` maps to `auth_missing`, `403` to `permission_denied`, `429` to `rate_limited`, and unexpected payload shapes to `parser_drift`. For the full 51-store transport and CDP model, see [README.md](../README.md) and [SECURITY.md](../SECURITY.md#security).
