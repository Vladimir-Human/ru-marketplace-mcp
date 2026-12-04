# Optional Official / Partner APIs (Opt-In, Read-Only)

Every connector in `ru-marketplace-mcp` stays **keyless by default**. When no API
environment variables are set, Wildberries, Ozon, Yandex Market, and Avito behave
identically to the standard anonymous HTTP / operator-Chrome CDP setup, with zero
extra network calls and zero key requirements.

Operators who own seller or partner accounts can **opt in** to read-only official
APIs by supplying credentials via runtime environment variables.

## Routing Modes (`<SOURCE>_API_MODE`)

Each supported connector exposes an `<SOURCE>_API_MODE` setting (`auto` by default):

| Mode | Behavior |
|---|---|
| `auto` *(default)* | Keyless when credential env vars are unset (zero changes). When credentials are set, uses the official API for supported own-account reads and falls back to the public web/CDP path for third-party items or public marketplace search (adding an `info:official_api_fallback` or `info:official_api_unsupported` note in `meta.warnings`). |
| `official` | Official API only — never falls back to web/CDP. Raises `auth_missing` if credentials are absent. Search tools search only the authenticated seller/business/account catalog and tag `meta.warnings` with `info:official_api_seller_catalog_only`. |
| `web` | Forces the keyless web/CDP path even when API credentials exist in the environment. |

Responses served by an official API carry `meta.source_tier = "official_api"` (and
`tier_used = "official_api"` on Ozon/Avito, `transport = "official_api"` on WB
items, `meta.extraction = "official_api"` on Yandex).

## Environment Variables & Official Portals

| Platform | Runtime Env Vars | Mode Var | Official Portal | Allowlisted Hosts |
|---|---|---|---|---|
| **Wildberries** | `WB_API_KEY` | `WB_API_MODE` | [dev.wildberries.ru](https://dev.wildberries.ru/) | `content-api.wildberries.ru`, `discounts-prices-api.wildberries.ru`, `feedbacks-api.wildberries.ru` |
| **Ozon** | `OZON_CLIENT_ID`, `OZON_API_KEY` | `OZON_API_MODE` | [docs.ozon.ru/api/seller](https://docs.ozon.ru/api/seller/) | `api-seller.ozon.ru` |
| **Yandex Market** | `YANDEX_MARKET_API_KEY` *(alias: `YANDEX_API_KEY`)*, optional `YANDEX_MARKET_BUSINESS_ID` | `YANDEX_MARKET_API_MODE` *(alias: `YANDEX_API_MODE`)* | [yandex.ru/dev/market/partner-api](https://yandex.ru/dev/market/partner-api/doc/ru/) | `api.partner.market.yandex.ru` |
| **Avito** | `AVITO_CLIENT_ID`, `AVITO_CLIENT_SECRET` | `AVITO_API_MODE` | [developers.avito.ru](https://developers.avito.ru/) | `api.avito.ru` |

Notes:
- **Yandex Market:** If `YANDEX_MARKET_BUSINESS_ID` is omitted, the connector discovers `businessId` once per process via read-only `GET /v2/campaigns`.
- **Avito:** Exchanges `AVITO_CLIENT_ID` + `AVITO_CLIENT_SECRET` via OAuth2 `client_credentials` (`POST https://api.avito.ru/token`) and caches the bearer token **strictly in memory** until expiry.

## Honest Capability Matrix (Official API vs Public Web/CDP)

Official marketplace APIs are **seller/partner cabinet APIs**, not public
cross-marketplace search engines. The table below distinguishes what each
official API genuinely reads from what requires the public web/CDP path:

| Platform | Tool | Official API Endpoint (Read-Only) | Scope & Limitations |
|---|---|---|---|
| **Wildberries** | `wb_card` | `POST /content/v2/get/cards/list` + `GET /api/v2/list/goods/filter` | Authenticated seller's own cards & prices only (`clubDiscountedPrice` kept in `wallet_price_rub`; warehouse stock omitted -> `total_quantity=null`). Third-party SKUs fall back to public web in `auto` mode. |
| **Wildberries** | `wb_reviews` | `GET /api/v1/feedbacks` | Authenticated seller's own product feedbacks; buyer `userName` is stripped. |
| **Wildberries** | `wb_questions` | `GET /api/v1/questions` | Authenticated seller's own product questions & answers. |
| **Wildberries** | `wb_search` | `POST /content/v2/get/cards/list` (`textSearch`) | **Seller's own cards only.** In `auto` mode stays on public search; in `official` mode searches own cards with `info:official_api_seller_catalog_only`. |
| **Wildberries** | `wb_root_info`, `wb_seller`, `wb_categories`, `wb_category_products` | Public CDN / web | No public third-party equivalent in Seller API. |
| **Ozon** | `ozon_card` | `POST /v3/product/info/list` + `POST /v5/product/info/prices` | Authenticated seller's own SKUs only (no Ozon-Card buyer price, no public rating, no customs duty). |
| **Ozon** | `ozon_reviews` | `POST /v1/review/list` | Authenticated seller's own reviews only (requires Ozon Premium Plus; 403 falls back in `auto` mode, surfaces `permission_denied` in `official` mode). |
| **Ozon** | `ozon_search` | `POST /v3/product/list` + `POST /v3/product/info/list` | **Seller's own store only.** In `auto` mode stays on public web/CDP search; in `official` mode filters own store with `info:official_api_seller_catalog_only`. |
| **Yandex Market** | `yandex_card` | `POST /v2/businesses/{id}/offer-mappings` + optional `POST /v2/businesses/{id}/goods-feedback` | Authenticated business's own offers & feedbacks only (`price_rub` from `basicPrice.value`, `price_with_plus=null`, reviewer authors omitted). |
| **Yandex Market** | `yandex_search` | `POST /v2/businesses/{id}/offer-mappings` | **Authenticated business catalog only.** In `auto` mode stays on public SSR search; in `official` mode filters own offers with `info:official_api_seller_catalog_only`. |
| **Avito** | `avito_card` | `GET /core/v1/accounts/self` + `GET /core/v1/items` + `GET /core/v1/accounts/{uid}/items/{id}/` | Authenticated account's own listings only (no gallery photo URLs). |
| **Avito** | `avito_seller` | `GET /core/v1/accounts/self` + `GET /ratings/v1/info` | Authenticated account's own profile & rating only. Email, phone, and private-person names are never returned. |
| **Avito** | `avito_search` | `GET /core/v1/items` | **Authenticated account's own ads only.** In `auto` mode stays on public web/CDP search; in `official` mode filters own ads with `info:official_api_seller_catalog_only`. |

## Security & Data Truth Guarantees

- **Strictly read-only (`R-READ-ONLY`):** The shared transport (`mcp_core.official_api`) permits only `GET` and read-only query/token `POST` requests. Mutating methods (`PUT`, `PATCH`, `DELETE`) and all write/order/repricing/reply endpoints are excluded and refused.
- **Zero stored credentials (`R-CREDENTIALS`):** Credentials are supplied strictly via runtime environment variables (never persisted to disk, fixtures, or `.grace/`). Pass them in your MCP client process environment — never commit them.
- **Strict redaction (`R-SECRET-REDACTION`):** All credential env vars (`WB_API_KEY`, `OZON_API_KEY`, `OZON_CLIENT_ID`, `YANDEX_MARKET_API_KEY`, `YANDEX_API_KEY`, `AVITO_CLIENT_ID`, `AVITO_CLIENT_SECRET`), auth headers (`Authorization`, `Api-Key`, `Client-Id`, `X-Client-Secret`), form secrets (`client_secret`, `access_token`), and runtime Avito OAuth2 bearer tokens are scrubbed from errors, `ToolError` JSON, and stderr logs. Settings models store credentials in `SecretStr`.
- **Host isolation & politeness:** Official API requests enforce exact HTTPS-only host allowlists, disable redirects (`follow_redirects=False`), stream bounded response bodies, and never retry `4xx` or `429`.
- **Honest prices & errors (`R-NO-FABRICATION`):** Missing or zero prices always map to `None` (never `0.0`). `401` maps to `auth_missing`, `403` to `permission_denied`, `429` to `rate_limited`, and unexpected payload shapes to `parser_drift`.
