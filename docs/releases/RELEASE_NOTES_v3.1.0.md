# v3.1.0 — 2026-12-15

Минорный релиз. Появился инструмент `ozon_seller` для чтения публичных реквизитов продавца и режим чтения выбранной открытой вкладки Ozon в локальном Chrome (всего 123 инструмента в полном профиле `marketplace-mcp`). `nix_card` теперь подгружает актуальные цены из живого блока предложений вместо кэшированного HTML, `dns_card` не берёт данные из блоков рекомендаций, а инструменты сравнения и списка отслеживания отклоняют булевы значения и переполненные `watch_id` до обращения к площадкам или базе.

## Что нового

- **Ozon: публичные сведения о продавце (`ozon_seller`)** (#377). Новый инструмент `ozon_seller` читает публичное юридическое наименование продавца и явно подписанные регистрационные номера, а `ozon_card` передаёт `seller_id`, когда площадка его указала.
- **Ozon: опциональное чтение открытой карточки в локальном Chrome** (#377). Задав `OZON_API_MODE=web` и `OZON_OPEN_CARD_SKU`, можно прочитать выбранную открытую карточку Ozon и публичный блок «О магазине» напрямую из открытой вкладки локального Chrome. Инструменты не переходят по ссылкам, не нажимают кнопки и не меняют вкладку.

## Исправления

- **Открытая карточка Ozon** (#377). Скрытая или зачёркнутая сумма больше не считается текущей ценой, а скрытая или отключённая кнопка покупки не подтверждает наличие товара.
- **NIX: актуальные цены из блока предложений** (#377). `nix_card` догружает текущие цены и наличие из живого блока предложений товара вместо устаревшего статического HTML. Если блок временно недоступен, инструмент оставляет статические данные с предупреждением и не кэширует карточку, чтобы следующий вызов повторил попытку.
- **NIX: разделение цен, паузы 429 и проверка ID** (#377). Условная «Суперцена» в карточках читается отдельно от ежемесячных платежей, дат доставки и обычной цены. При первом HTTP 429 коннектор сообщает оставшееся время паузы, если сервер прислал действительный `Retry-After`. Если NIX перенаправляет на другой товар или карточка относится к другому ID, `nix_card` не возвращает чужую цену и не кэширует ответ.
- **DNS: изоляция основной карточки** (#377). `dns_card` больше не берёт название, текущую или зачёркнутую цену и наличие из блоков рекомендаций и аксессуаров: если у самого товара этих данных нет, соответствующие поля остаются `null`. Карточка без цены и сведений о наличии больше не попадает в кэш, поэтому следующий вызов читает её заново.
- **Сравнение цен и список отслеживания** (#377). `compare_prices`, `compare_basket`, `compare_from_url`, `compare_verify_offer`, `compare_watchlist` и `compare_price_history` отклоняют `true` и `false` в полях цены, `eur_rub_rate` и `watch_id` до обращения к площадкам или локальной базе (`watch_id: true` больше не удаляет запись № 1). Если `watch_id` больше `9223372036854775807`, `compare_watchlist` возвращает `bad_request`, а команда CLI `marketplace-mcp watchlist remove` завершается с кодом 2 до открытия базы.

## Как обновиться

- В один клик для Claude Desktop: скачайте `ru-marketplace-mcp-compare-3.1.0.mcpb` со страницы релиза и откройте его в Claude Desktop.
- Через `uvx`: `uvx ru-marketplace-mcp@3.1.0 install <client> --write --force` (или `uvx ru-marketplace-mcp@3.1.0 config --client <client>`; доступны `claude`, `claude-code`, `cursor`, `vscode`, `windsurf`, `antigravity`, `gemini`, `codex`, `dsh`).
- Из исходников: `git pull --ff-only`, затем `uv sync --all-packages --frozen` и перезапуск серверов.

## Состав

54 wheel и 54 sdist рабочих пакетов (108 архивов; 51 площадка и 123 инструмента в полном профиле `marketplace-mcp`) и бандл `ru-marketplace-mcp-compare-3.1.0.mcpb` на GitHub Release, единый пакет `ru-marketplace-mcp` на PyPI, образ `ghcr.io/vladimir-human/ru-marketplace-mcp:3.1.0`, запись в MCP Registry (`pypi` и `oci`) и пакет для DSH в npm.

---

## English

Minor release. Adds `ozon_seller` for reading public seller registration details and opt-in reading of a selected open Ozon product tab in local Chrome (123 tools in the full `marketplace-mcp` profile). `nix_card` now hydrates live pricing from the offers block instead of stale cached HTML, `dns_card` excludes recommendations and accessories from main product fields, and comparison/watchlist tools reject booleans and oversized `watch_id` values before network or database access.

### What's new

- **Ozon: public seller disclosure (`ozon_seller`)** (#377). The new `ozon_seller` tool reads the seller's public legal name and explicitly labelled registration numbers, and `ozon_card` exposes `seller_id` when Ozon supplies it.
- **Ozon: opt-in open product tab reading in local Chrome** (#377). Setting `OZON_API_MODE=web` and `OZON_OPEN_CARD_SKU` lets you read a selected open Ozon product card and its public About Store details from an already-open local Chrome tab without navigating, clicking, or modifying the tab.

### Fixes

- **Open Ozon card verification** (#377). Hidden or struck-through amounts can no longer confirm the current price, and hidden or disabled purchase buttons can no longer confirm availability.
- **NIX: live offers hydration** (#377). `nix_card` hydrates current offers, prices, and availability from the product's live offers block instead of stale cached static HTML. If the live offers block is temporarily unavailable, it keeps the static card with a warning and skips caching so the next call retries.
- **NIX: price separation, 429 cooldowns, and product ID checks** (#377). Conditional superprice stays separate from monthly credit payments, delivery dates, and everyday retail prices. On the first HTTP 429, NIX reports the remaining cooldown when the server sends a valid `Retry-After`. When NIX redirects to another product or the card identifies a different ID, `nix_card` neither reports its price nor caches the response.
- **DNS: main product card isolation** (#377). `dns_card` no longer pulls title, current or crossed-out price, or stock from recommendation and accessory blocks; missing fields for the product itself stay `null`. Offers with neither price nor stock information are no longer cached, so the next call reads the card again.
- **Comparison and watchlist input validation** (#377). `compare_prices`, `compare_basket`, `compare_from_url`, `compare_verify_offer`, `compare_watchlist`, and `compare_price_history` reject `true` and `false` in price, `eur_rub_rate`, and `watch_id` inputs before contacting marketplaces or accessing the local database (`watch_id: true` no longer deletes watch 1). For a `watch_id` above `9223372036854775807`, `compare_watchlist` returns `bad_request` and CLI `marketplace-mcp watchlist remove` exits with code 2 before accessing the database.

### Upgrading

- One-click for Claude Desktop: download `ru-marketplace-mcp-compare-3.1.0.mcpb` from the GitHub Release page and open it in Claude Desktop.
- `uvx`: `uvx ru-marketplace-mcp@3.1.0 install <client> --write --force` (or `uvx ru-marketplace-mcp@3.1.0 config --client <client>`; supports `claude`, `claude-code`, `cursor`, `vscode`, `windsurf`, `antigravity`, `gemini`, `codex`, `dsh`).
- Checkout: `git pull --ff-only`, `uv sync --all-packages --frozen`, and restart the servers.

### Contents

54 workspace wheels and 54 sdists (108 archives; 51 stores and 123 tools in the full `marketplace-mcp` profile) plus `ru-marketplace-mcp-compare-3.1.0.mcpb` on GitHub Release, the bundled `ru-marketplace-mcp` package on PyPI, `ghcr.io/vladimir-human/ru-marketplace-mcp:3.1.0`, the MCP Registry entry (`pypi` and `oci`), and the DSH bundle on npm.
