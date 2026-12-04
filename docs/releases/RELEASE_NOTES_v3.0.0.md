# v3.0.0 — 2026-12-04

Мажорный релиз. Покрытие выросло с 12 до 51 площадки РФ и Китая (+39 магазинов), а движок сравнения научился пересчитывать цены за кг/л/шт против шринкфляции, собирать корзину по нескольким магазинам, искать аналоги по ссылке, считать пошлины РФ 2026/2027 с курсом ЦБ РФ, вести локальную историю цен и список отслеживания и проверять отзывы без LLM. Холодный старт CLI стал быстрее в 14–23 раза. Все коннекторы по-прежнему работают только на чтение и не требуют ключей по умолчанию.

## Что нового

### 51 площадка РФ и Китая (+39 магазинов)

- Электроника и ПК-железо (`@hardware`, `@electronics`): М.Видео, Эльдорадо, Регард, KNS, NIX, ОнлайнТрейд, CompDay и 28BIT в дополнение к DNS и Ситилинк.
- 12 продуктовых сетей и экспресс-доставка (`@grocery`): Пятёрочка, Перекрёсток, Магнит, Лента, Ашан, ВкусВилл, Дикси, Яндекс Лавка, Яндекс Еда, METRO, Глобус и Азбука Вкуса.
- 6 строительных сетей (`@diy`): Лемана ПРО, Петрович, ВсеИнструменты, Максидом, Бауцентр и ДомЛента.
- 4 аптечные сети и агрегатора (`@pharmacy`): Аптека.ру, Здравсити, ЕАптека и Ютека.
- 5 цифровых и игровых площадок (`@digital`): Plati.Market, GGSel, FunPay, Playerok и WMCentre.
- Книги, косметика, объявления и агрегаторы: Читай-город (`@books`), Золотое Яблоко (`@beauty`), Юла и Price.ru в дополнение к Wildberries, Ozon, Яндекс Маркету, Мегамаркету, AliExpress, Taobao, Детскому миру, Lamoda, Авито и Циану.

### Сравнение цен

- Движок достаёт вес, объём и число штук из названия, переводит цену в `₽/кг`, `₽/л` или `₽/шт` и ранжирует выдачу при `sort_by="unit_price"`.
- В `compare_prices` работают 15 категорийных пресетов `@category` (`@grocery`, `@diy`, `@pharmacy`, `@digital`, `@hardware`, `@books`, `@beauty` и др.).
- Инструмент `compare_basket` сравнивает покупку всего списка в одном магазине (`single_store_totals`) с разбивкой по нескольким магазинам (`split_basket_total_rub`, `split_savings_rub`).
- Инструмент `compare_from_url` принимает ссылку на товар с поддерживаемой площадки, вытаскивает название, цену и наличие и ищет те же позиции у конкурентов.
- Для трансграничных товаров считается пошлина РФ 2026/2027 (ФЗ № 363-ФЗ); дневной курс можно брать по явному параметру или через опциональный официальный курс ЦБ РФ (`COMPARE_AUTO_CBR_FX=1`).
- Локальная база SQLite для `compare_price_history` и `compare_watchlist` включается только явно: пишет историю цен, проверяет завышенные зачёркнутые скидки и следит за целевой ценой.
- Инструмент `compare_review_signals` разбирает отзывы статистически, без LLM и без хранения персональных данных: отмечает всплески по датам, дубликаты, перекос оценок и частые жалобы с учётом отрицаний.
- Поиск учитывает штрихкоды, EAN, ISBN и MPN, выравнивает русско-латинские названия и дозировки, а условные цены по карте магазина, кошельку, клубу, наличным, опту или первому заказу держит отдельно от обычного рейтинга.

### CLI, MCP и надёжность

- Добавлены команды `marketplace-mcp doctor` (включая `--local`), `marketplace-mcp config --client <host>`, `marketplace-mcp compare --format table|markdown|csv|json`, `marketplace-mcp watchlist` и `marketplace-mcp serve`.
- Профили `compare-mcp` (9 инструментов), `decision-mcp` (10) и `marketplace-mcp` (122) поддерживают 6 встроенных MCP-промптов, а в репозитории и плагинах лежат 53 Agent Skills.
- Команда `serve` поддерживает опциональный Streamable HTTP CORS (`--cors`) и заголовки Chrome Private Network Access для браузерных MCP-клиентов.
- Если стандартный порт CDP занят другой программой, scraping-Chrome сам подбирает свободный loopback-порт и сохраняет его в `.cdp-port.json`.
- Для Wildberries, Ozon, Яндекс Маркета и Авито поддерживаются необязательные (100% opt-in, только чтение) официальные API через runtime-переменные окружения: файлы `.env` на диске не читаются, секреты вырезаются из ошибок и логов, а без ключей всё остаётся безключевым.
- Холодный старт CLI стал быстрее в 14–23× за счёт ленивых импортов PEP 562; добавлены прогрев при 429 на Ситилинке, защита регулярок от ReDoS, строгая проверка входного JSON и нулевое число `xfail` в тестах.

## Как обновиться

- В один клик для Claude Desktop: скачайте `ru-marketplace-mcp-compare-3.0.0.mcpb` со страницы релиза и откройте его в Claude Desktop.
- Через `uvx`: `uvx ru-marketplace-mcp@3.0.0 install <client> --write --force` (или `uvx ru-marketplace-mcp@3.0.0 config --client <client>`; доступны `claude`, `claude-code`, `cursor`, `vscode`, `windsurf`, `antigravity`, `gemini`, `codex`, `dsh`).
- Из исходников: `git pull --ff-only`, затем `uv sync --all-packages --frozen` и перезапуск серверов.

## Состав

54 wheel и 54 sdist рабочих пакетов (108 архивов) и бандл `ru-marketplace-mcp-compare-3.0.0.mcpb` на GitHub Release, единый пакет `ru-marketplace-mcp` на PyPI, образ `ghcr.io/vladimir-human/ru-marketplace-mcp:3.0.0`, запись в MCP Registry (`pypi` и `oci`) и пакет для DSH в npm.

---

## English

Major release. Store coverage grows from 12 to 51 RU/CN stores (+39 new stores), while the comparison engine adds unit pricing (`₽/kg`, `₽/L`, `₽/pc`) against shrinkflation, multi-item basket optimization, URL comparison, RF 2026/2027+ customs duty calculation with keyless CBR daily FX, opt-in local SQLite price history and watchlist, zero-LLM review signals, new CLI DX commands, and a 14–23× faster cold start. Every connector remains read-only and keyless by default.

### What's new

#### 51 RU/CN stores (+39 new stores)

- Electronics and PC hardware (`@hardware`, `@electronics`): M.Video, Eldorado, Regard, KNS, NIX, OnlineTrade, CompDay, and 28BIT alongside DNS and Citilink.
- 12 grocery and express delivery chains (`@grocery`): Pyaterochka, Perekrestok, Magnit, Lenta, Auchan, VkusVill, Dixy, Yandex Lavka, Yandex Eda, METRO, Globus, and Azbuka Vkusa.
- 6 DIY chains (`@diy`): Lemana PRO, Petrovich, VseInstrumenti, Maxidom, Baucenter, and DomLenta.
- 4 pharmacy chains and aggregators (`@pharmacy`): Apteka.ru, Zdravcity, EApteka, and Uteka.
- 5 digital goods and gaming stores (`@digital`): Plati.Market, GGSel, FunPay, Playerok, and WMCentre.
- Books, beauty, classifieds, and aggregators: Chitai-Gorod (`@books`), Gold Apple (`@beauty`), Youla, and Price.ru alongside Wildberries, Ozon, Yandex Market, Megamarket, AliExpress, Taobao, Detsky Mir, Lamoda, Avito, and Cian.

#### Comparison & search

- Parses pack weights, volumes, and piece counts into `₽/kg`, `₽/L`, and `₽/pc` and ranks by unit price with `sort_by="unit_price"`.
- Supports 15 `@category` presets (`@grocery`, `@diy`, `@pharmacy`, `@digital`, `@hardware`, `@books`, `@beauty`, etc.) directly inside `compare_prices`.
- Adds `compare_basket` to compare single-store checkout against an optimal split across stores.
- Adds `compare_from_url` to read a product URL from any supported store and search competitors for matching offers.
- Calculates RF 2026/2027+ cross-border customs duty (FZ No. 363-FZ) with optional official Central Bank of Russia daily FX (`COMPARE_AUTO_CBR_FX=1`).
- Adds opt-in local SQLite storage for `compare_price_history` and `compare_watchlist` to track observed prices, flag inflated struck-through discounts, and check target prices.
- Adds `compare_review_signals` for statistical, zero-LLM review checks with zero PII retention: date bursts, near-duplicate clusters, rating skew, and negation-guarded recurring defect topics.
- Matches barcodes, EAN, ISBN, and MPN, normalizes Russian/Latin queries and dosages, and keeps card/wallet/club/cash/wholesale/first-order prices separate from everyday rankings.

#### CLI, MCP & reliability

- Adds `marketplace-mcp doctor` (including `--local`), `marketplace-mcp config --client <host>`, `marketplace-mcp compare --format table|markdown|csv|json`, `marketplace-mcp watchlist`, and `marketplace-mcp serve`.
- Exposes 6 built-in MCP prompts across all three profiles (`compare-mcp` with 9 tools, `decision-mcp` with 10, `marketplace-mcp` with 122) plus 53 Agent Skills.
- Adds opt-in `--cors` and Chrome Private Network Access headers to `serve` for browser-based MCP clients.
- Automatically picks and records a free loopback CDP port in `.cdp-port.json` when the default port is busy.
- Adds strictly opt-in read-only Official API support for Wildberries, Ozon, Yandex Market, and Avito driven solely by runtime environment variables (ignores `.env` files on disk, scrubs secrets from logs and errors, stays keyless when unset).
- Speeds up CLI cold start 14–23× via lazy PEP 562 imports, warms up Citilink on 429, hardens regexes against ReDoS, validates inputs strictly, and leaves zero test xfails.

### Upgrading

- One-click for Claude Desktop: download `ru-marketplace-mcp-compare-3.0.0.mcpb` from the GitHub Release page and open it in Claude Desktop.
- `uvx`: `uvx ru-marketplace-mcp@3.0.0 install <client> --write --force` (or `uvx ru-marketplace-mcp@3.0.0 config --client <client>`; supports `claude`, `claude-code`, `cursor`, `vscode`, `windsurf`, `antigravity`, `gemini`, `codex`, `dsh`).
- Checkout: `git pull --ff-only`, `uv sync --all-packages --frozen`, and restart the servers.

### Contents

54 workspace wheels and 54 sdists (108 archives) plus `ru-marketplace-mcp-compare-3.0.0.mcpb` on GitHub Release, the bundled `ru-marketplace-mcp` package on PyPI, `ghcr.io/vladimir-human/ru-marketplace-mcp:3.0.0`, the MCP Registry entry (`pypi` and `oci`), and the DSH bundle on npm.
