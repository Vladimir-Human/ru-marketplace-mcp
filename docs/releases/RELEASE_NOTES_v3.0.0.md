# v3.0.0 — 2026-12-04

Крупный мажорный релиз. Покрытие выросло с 12 до **51 площадки РФ и Китая** (+39 новых магазинов), а сам движок сравнения получил пересчёт цен за кг/л/шт против шринкфляции, оптимизацию корзины, сравнение по ссылке, расчёт пошлин РФ 2026/2027 с курсом ЦБ РФ, локальную историю цен и список отслеживания, детерминированный разбор отзывов без LLM, новые команды CLI и 14–23× ускорение холодного старта. Все коннекторы остаются **только для чтения** и **безключевыми по умолчанию**.

## Что нового

### 51 площадка РФ и Китая (+39 новых магазинов)

- **Электроника и ПК-железо (`@hardware`, `@electronics`)**: добавлены М.Видео, Эльдорадо, Регард, KNS, NIX, ОнлайнТрейд, CompDay и 28BIT (в дополнение к DNS и Ситилинк).
- **12 продуктовых сетей и экспресс-доставки (`@grocery`)**: Пятёрочка, Перекрёсток, Магнит, Лента, Ашан, ВкусВилл, Дикси, Яндекс Лавка, Яндекс Еда, METRO, Глобус и Азбука Вкуса.
- **6 DIY и строймагазинов (`@diy`)**: Лемана ПРО, Петрович, ВсеИнструменты, Максидом, Бауцентр и ДомЛента.
- **4 аптечных сети и агрегатора (`@pharmacy`)**: Аптека.ру, Здравсити, ЕАптека и Ютека.
- **5 цифровых и игровых площадок (`@digital`)**: Plati.Market, GGSel, FunPay, Playerok и WMCentre.
- **Книги, косметика, объявления и агрегаторы**: Читай-город (`@books`), Золотое Яблоко (`@beauty`), Юла и Price.ru (в дополнение к Wildberries, Ozon, Яндекс Маркету, Мегамаркету, AliExpress, Taobao, Детскому миру, Lamoda, Авито и Циану).

### Сравнение цен и аналитика покупок

- **Анти-шринкфляция (`₽/кг`, `₽/л`, `₽/шт`)**: автоматическое извлечение веса, объёма и количества в упаковке с пересчётом цены за единицу и сортировкой `sort_by="unit_price"`.
- **15 категорийных пресетов `@category`**: быстрый выбор тематических групп магазинов (`@grocery`, `@diy`, `@pharmacy`, `@digital`, `@hardware`, `@books`, `@beauty` и др.) прямо в запросе `compare_prices`.
- **Корзина (`compare_basket`)**: расчёт итоговой стоимости набора товаров с разбивкой «всё в одном магазине» vs «выгодная разбивка по нескольким магазинам».
- **Сравнение по ссылке (`compare_from_url`)**: передайте URL товара с поддерживаемой площадки — инструмент извлечёт каноническое название, цену и наличие и сравнит с конкурентами.
- **Пошлины РФ 2026/2027 (ФЗ № 363-ФЗ) и безключевой курс ЦБ РФ**: расчёт таможенной пошлины для трансграничных предложений и опциональная подгрузка официального дневного курса ЦБ РФ (`COMPARE_AUTO_CBR_FX=1`).
- **Локальная история цен и отслеживание (`compare_price_history`, `compare_watchlist`)**: полностью opt-in локальная база SQLite для фиксации истории цен, выявления «липовых» скидок и проверки целевых цен.
- **Детерминированный разбор отзывов (`compare_review_signals`)**: статистические сигналы без LLM и без хранения персональных данных — всплески по датам, кластеры дубликатов, перекос оценок и частые дефекты с учётом отрицаний.
- **Точное сопоставление товаров и честные цены**: поиск по штрихкоду / EAN / ISBN / MPN, нормализация русско-латинских запросов и дозировок, а также прозрачная сводка условных скидок (карта магазина, кошелёк, клубная цена, наличные, опт, первый заказ) отдельно от обычной цены.

### CLI, протокол MCP, официальные API и надёжность

- **Новые команды CLI**: `marketplace-mcp doctor` (включая `--local`), `marketplace-mcp config --client <host>`, `marketplace-mcp compare --format table|markdown|csv|json`, `marketplace-mcp watchlist` и `marketplace-mcp serve`.
- **6 встроенных MCP-промптов и 53 Agent Skills**: единые профили `compare-mcp` (9 инструментов), `decision-mcp` (10 инструментов) и `marketplace-mcp` (122 инструмента) со скиллами для всех площадок.
- **Streamable HTTP `--cors` и Chrome PNA**: встроенная опциональная настройка CORS и заголовков Private Network Access для браузерных MCP-клиентов в `serve`.
- **Автоподбор свободного CDP-порта (`.cdp-port.json`)**: если стандартный порт занят другой программой, scraping-Chrome автоматически выбирает свободный loopback-порт и сохраняет его в `.cdp-port.json`.
- **Необязательные официальные API (100% opt-in, только чтение)**: поддержка ключей Wildberries, Ozon, Яндекс Маркета и Авито строго через runtime-переменные окружения (без чтения `.env`, с очисткой секретов из ошибок и логов). Без ключей всё работает полностью безключевым способом.
- **Ускорение холодного старта в 14–23× и защита парсеров**: ленивая загрузка модулей, прогрев при 429 на Ситилинке, защита регулярных выражений от ReDoS, строгая проверка входных JSON и нулевое число `xfail` в тестах.

## Как обновиться

- В один клик для Claude Desktop: скачайте `ru-marketplace-mcp-compare-3.0.0.mcpb` со страницы релиза и откройте его в Claude Desktop.
- Через `uvx`: `uvx ru-marketplace-mcp@3.0.0 install <client> --write --force` (или `uvx ru-marketplace-mcp@3.0.0 config --client <client>` для генерации конфига; доступны `claude`, `claude-code`, `cursor`, `vscode`, `windsurf`, `antigravity`, `gemini`, `codex`, `dsh`).
- Из исходников: `git pull --ff-only`, затем `uv sync --all-packages --frozen` и перезапуск серверов.

## Состав

54 wheel и 54 sdist рабочих пакетов (108 архивов) и бандл `ru-marketplace-mcp-compare-3.0.0.mcpb` на GitHub Release, единый пакет `ru-marketplace-mcp` на PyPI, образ `ghcr.io/vladimir-human/ru-marketplace-mcp:3.0.0`, запись в MCP Registry (`pypi` и `oci`) и пакет для DSH в npm.

---

## English

Major release. Store coverage jumps from 12 to **51 RU/CN stores** (+39 new stores), while the comparison engine gains anti-shrinkflation unit pricing (`₽/kg`, `₽/L`, `₽/pc`), multi-item basket optimization, universal URL comparison, RF 2026/2027+ customs duty calculation with keyless CBR daily FX, opt-in local SQLite price history & watchlist, deterministic zero-LLM review signals, new CLI DX commands, and a **14–23× faster cold start**. Every connector stays **read-only** and **keyless by default**.

### What's new

#### 51 RU/CN stores (+39 new stores)

- **Electronics & PC hardware (`@hardware`, `@electronics`)**: added M.Video, Eldorado, Regard, KNS, NIX, OnlineTrade, CompDay, and 28BIT (alongside DNS and Citilink).
- **12 grocery & express delivery chains (`@grocery`)**: Pyaterochka, Perekrestok, Magnit, Lenta, Auchan, VkusVill, Dixy, Yandex Lavka, Yandex Eda, METRO, Globus, and Azbuka Vkusa.
- **6 DIY & home-improvement chains (`@diy`)**: Lemana PRO, Petrovich, VseInstrumenti, Maxidom, Baucenter, and DomLenta.
- **4 pharmacy chains & aggregators (`@pharmacy`)**: Apteka.ru, Zdravcity, EApteka, and Uteka.
- **5 digital goods & gaming marketplaces (`@digital`)**: Plati.Market, GGSel, FunPay, Playerok, and WMCentre.
- **Books, beauty, classifieds & aggregators**: Chitai-Gorod (`@books`), Gold Apple (`@beauty`), Youla, and Price.ru (alongside Wildberries, Ozon, Yandex Market, Megamarket, AliExpress, Taobao, Detsky Mir, Lamoda, Avito, and Cian).

#### Comparison & shopping intelligence

- **Anti-shrinkflation unit pricing (`₽/kg`, `₽/L`, `₽/pc`)**: automatic weight, volume, and pack-count extraction with `sort_by="unit_price"` ranking.
- **15 `@category` presets**: target store groups directly in `compare_prices` (`@grocery`, `@diy`, `@pharmacy`, `@digital`, `@hardware`, `@books`, `@beauty`, etc.).
- **Multi-item basket optimizer (`compare_basket`)**: compares single-store checkout vs optimal split-store totals across multiple items.
- **Universal URL comparison (`compare_from_url`)**: pass a product URL from any supported store to extract canonical identity, price, and stock and compare across competitors.
- **RF 2026/2027+ customs duty (FZ No. 363-FZ) & keyless CBR daily FX**: cross-border landed duty estimates with optional official Central Bank of Russia daily FX (`COMPARE_AUTO_CBR_FX=1`).
- **Opt-in local SQLite price history & watchlist (`compare_price_history`, `compare_watchlist`)**: record observed prices locally, flag inflated "fake discounts", and evaluate target-price alerts.
- **Deterministic zero-LLM review signals (`compare_review_signals`)**: pure statistical checks with zero PII retention — date bursts, duplicate clusters, rating skew, and negation-guarded recurring defect topics.
- **Exact identity matching & transparent conditional pricing**: barcode/EAN/ISBN/MPN matching, Russian/Latin query & dosage normalization, and clear separation of everyday prices from card/wallet/club/cash/wholesale/first-order conditional offers.

#### CLI, MCP protocol, official APIs & reliability

- **New CLI commands**: `marketplace-mcp doctor` (including `--local`), `marketplace-mcp config --client <host>`, `marketplace-mcp compare --format table|markdown|csv|json`, `marketplace-mcp watchlist`, and `marketplace-mcp serve`.
- **6 built-in MCP prompts & 53 Agent Skills**: three tuned server profiles — `compare-mcp` (9 tools), `decision-mcp` (10 tools), and `marketplace-mcp` (122 tools) — with matching skills across all stores.
- **Streamable HTTP `--cors` & Chrome PNA**: built-in opt-in CORS and Private Network Access headers in `serve` for browser-based MCP clients.
- **Automatic free-port CDP fallback (`.cdp-port.json`)**: when the default CDP port is held by another program, scraping Chrome automatically selects and records a free loopback port.
- **Strictly opt-in read-only Official APIs**: optional API support for Wildberries, Ozon, Yandex Market, and Avito driven strictly by runtime environment variables (ignoring `.env` files on disk, scrubbing secrets from logs and errors). Keyless behavior remains the default.
- **14–23× faster CLI cold start & parser hardening**: lazy PEP 562 imports, automatic Citilink 429 warmup and retry guidance, linear-time ReDoS hardening, strict payload validation, and zero test xfails.

### Upgrading

- One-click for Claude Desktop: download `ru-marketplace-mcp-compare-3.0.0.mcpb` from the GitHub Release page and open it in Claude Desktop.
- `uvx`: `uvx ru-marketplace-mcp@3.0.0 install <client> --write --force` (or `uvx ru-marketplace-mcp@3.0.0 config --client <client>`; supports `claude`, `claude-code`, `cursor`, `vscode`, `windsurf`, `antigravity`, `gemini`, `codex`, `dsh`).
- Checkout: `git pull --ff-only`, `uv sync --all-packages --frozen`, and restart the servers.

### Contents

54 workspace wheels and 54 sdists (108 archives) plus `ru-marketplace-mcp-compare-3.0.0.mcpb` on GitHub Release, the bundled `ru-marketplace-mcp` package on PyPI, `ghcr.io/vladimir-human/ru-marketplace-mcp:3.0.0`, the MCP Registry entry (`pypi` and `oci`), and the DSH bundle on npm.
