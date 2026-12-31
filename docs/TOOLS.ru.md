# Инструменты по площадкам (51 магазин + сравнение цен)

Описание инструментов по каждой площадке: что умеют, какие искажения цены
отсекают и где границы источника. Автосгенерированные схемы параметров,
MCP-ресурсы (`guide://...`, `marketplace://errors`) и цена контекста в токенах —
в [TOOLS.md](TOOLS.md); общий обзор — в [README.md](../README.md).

Канарейки `*_selfcheck` намеренно не публикуются по MCP, чтобы не тратить тысячи
токенов контекста в каждом запросе. Их запускает `marketplace-mcp doctor [source...]`.

## Сравнение цен — `compare_*` и `decision_*`

| Инструмент | Профиль | Что делает |
| --- | --- | --- |
| `compare_prices`<br><sub>`query, per_source_limit, sources, in_stock_only, sort_by, eur_rub_rate`</sub> | `compare` / `decision` / `full` | Параллельное сравнение цен по 49 поисковым площадкам (или `@category`-пресетам); обычные цены в ₽ или `₽/кг`/`₽/л`/`₽/шт` (`sort_by="unit_price"`), выделение `cheapest_comparable`, расчёт таможенной пошлины РФ (`landed_price_rub`) |
| `compare_basket`<br><sub>`items, sources, per_source_limit, in_stock_only, sort_by, eur_rub_rate`</sub> | `compare` / `decision` / `full` | Сравнение списка из 2–15 покупок: итог в одном магазине (`single_store_totals`) против оптимальной разбивки (`split_basket_total_rub` и `split_savings_rub`) |
| `compare_from_url`<br><sub>`url, sources, per_source_limit, in_stock_only, eur_rub_rate`</sub> | `compare` / `decision` / `full` | Проверка URL по allowlist `page_hosts`, чтение карточки, очистка промо-шума и поиск более дешёвых сопоставимых аналогов в других магазинах |
| `compare_verify_offer`<br><sub>`source, product_id_or_url, expected_price_rub, expected_identity, expected_variant_id, location`</sub> | `compare` / `decision` / `full` | Перепроверка карточки лидера без монтирования полного сервера на 123 инструмента; сверка живой цены и GTIN/MPN/варианта |
| `compare_price_history`<br><sub>`source, product_id, variant_id, current_price_rub, claimed_old_price_rub`</sub> | `compare` / `decision` / `full` | Чтение опциональной локальной SQLite-истории цен (`MCP_PRICE_HISTORY=1` или `MCP_PRICE_HISTORY_DB`; ноль записей на диск по умолчанию) и проверка «липовых» зачёркнутых скидок |
| `compare_review_signals`<br><sub>`reviews`</sub> | `compare` / `decision` / `full` | Детерминированная статистика по до 1 000 отзывов: всплески по датам, почти-дубликаты, доля коротких 5-звёздочных, перекос оценок и частые дефекты (без ПДн) |
| `compare_watchlist`<br><sub>`action, query, target_price_rub, sources, sort_by, ...`</sub> | `compare` / `decision` / `full` | Локальный SQLite-список отслеживания падения цен (`list`, `add`, `remove`, `evaluate`; 100% opt-in, запросы к площадкам — только на чтение) |
| `compare_sources()` | `compare` / `decision` / `full` | Какие площадки и `@category`-пресеты доступны в вашей установке |
| `compare_browser_snapshot`<br><sub>`handoff_id, include_image`</sub> | `compare` / `decision` / `full` | Снимок удержанной вкладки с проверкой в формате MCP-изображения для клиентов с нативным зрением |
| `decision_inspect`<br><sub>`source, product_id_or_url, include_reviews`</sub> | `decision` | Осмотр карточки из шортлиста (опционально с отзывами) без полного набора на 123 инструмента |

Встроенные MCP-промпты (6, доступны во всех профилях): `best_price_hunt`,
`weekly_grocery_basket`, `fake_discount_audit`, `pc_build_compare`,
`pharmacy_price_check`, `diy_materials_estimate`.

Маркетплейсы опрашиваются параллельно, и сбой одного источника не ломает
сравнение (`complete: false` + `source_outcomes`). Условные цены (WB Кошелёк,
Ozon Карта, Яндекс Пэй, карты лояльности супермаркетов, купоны AliExpress) в
обычном ранжировании не побеждают. Юани Taobao (`cny`) остаются в
`price_native`, а `price_rub` остаётся `null` — в рублёвое ранжирование они не
попадают. Для трансграничных офферов (Ozon Global, AliExpress) считаются
`customs_duty_rub`, `landed_price_rub` и `customs_regime` (до 2027 года — порог
200 € / 15% + 500 ₽ по `eur_rub_rate`, `COMPARE_EUR_RUB_RATE` или opt-in курсу
ЦБ РФ `COMPARE_AUTO_CBR_FX=1`; с 2027 — НДС 22% по ФЗ № 363-ФЗ).

## Интроспекция единого сервера — `marketplace_*`

| Инструмент | Что делает |
| --- | --- |
| `marketplace_sources()` | Смонтированные и пропущенные коннекторы, уровни доступа, потребность в CDP и фильтр `MARKETPLACE_SOURCES` |
| `marketplace_health()` | Состояние транспорта без сетевых запросов к площадкам: доступность Chrome CDP, бюджет навигаций, остывающие хосты, активные handoff-вкладки и URL для `unblock` |

## Универсальные маркетплейсы (`@general`)

### Wildberries — `wb_*` (8 инструментов, HTTP / CDP при отказе API / opt-in API)

| Инструмент | Что делает |
| --- | --- |
| `wb_search(query, page)` | Поиск по тексту, до 100 товаров на страницу с ценами и остатками |
| `wb_card(nm_ids)` | Пакетный запрос до 100 известных SKU |
| `wb_root_info(nm_id)` | Находит `imt_id` (нужен для отзывов и Q&A) и цветовые варианты |
| `wb_reviews(imt_id, limit, sort)` | Пул отзывов по `imt_id` |
| `wb_questions(imt_id, limit, skip, answered_only)` | Вопросы покупателей и ответы продавца по `imt_id` |
| `wb_seller(supplier_id)` | Юрлицо, ИНН, КПП, ОГРН, юридический адрес |
| `wb_categories(root, max_depth)` | Дерево каталога с шардами и запросами WB |
| `wb_category_products(shard, query, page, sort, dest)` | Товары категории по `shard` и `query` (разделы `blackhole` честно отмечаются как не имеющие выдачи) |

Если с вашего адреса API WB отказывает (HTTP 401, 403, 498 или HTML-заглушка),
`wb_search` и `wb_card` сами перечитывают запрос через отрисованную страницу в
вашем Chrome (`WB_DOM_FALLBACK=1` по умолчанию; при `WB_DOM_FALLBACK=0` отказ на
`search.wb.ru` v9 сразу возвращает `transport_down` без повторного HTTP-запроса,
устаревшего запасного пути и запуска Chrome; `WB_TRANSPORT=dom` читает
только DOM). В DOM-поиске `price_rub` — цена по WB Кошельку (`price_kind: wallet`),
а карточка отдаёт обычную, Кошелёк и зачёркнутую цены раздельно. Подробности:
[ANTI_BOT.md](ANTI_BOT.md#when-the-api-refuses-rendered-pages-wb_transportdom) и
[OFFICIAL_APIS.md](OFFICIAL_APIS.md) (opt-in `WB_API_KEY`).

### Ozon — `ozon_*` (4 инструмента, HTTP → Chrome / opt-in API)

| Инструмент | Что делает |
| --- | --- |
| `ozon_search(query)` | Поиск по тексту с разделением обычной цены и Ozon Карты |
| `ozon_card(sku_or_path)` | Карточка товара, остатки, продавец, оценка таможенной пошлины Ozon Global |
| `ozon_reviews(sku_or_path, limit, sort)` | Отзывы с привязкой `item_id`, счётчиком `own_reviews` и картой `pool_variants` |
| `ozon_seller(seller_id)` | Юридическое наименование и регистрационные номера с явными подписями. Передайте `ozon_card.seller.seller_id`. Если ID нет или он неоднозначен, пропустите запрос. Названия с контактными данными скрыты. Проверяется только формат, без сверки с госреестрами. |

Двухуровневый доступ: TLS-имперсонация, затем fetch внутри вашего Chrome по CDP
при челлендже ([CDP_SETUP.md](CDP_SETUP.md)). Поскольку Ozon объединяет отзывы
соседних SKU и даже других брендов в общий пул, каждый отзыв несёт `item_id`, а
ответ возвращает `requested_item_id`, `own_reviews` и `pool_variants`. Чтобы
прочитать один уже открытый в локальном Chrome товар без навигации, кликов и
перехода на HTTP, задайте `OZON_API_MODE=web` и числовой `OZON_OPEN_CARD_SKU`:
в этом режиме `ozon_card` и `ozon_seller` читают только выбранную вкладку и её
публичную подсказку «О магазине» (`tier_used: cdp_open_card`), не меняя вкладку.
Opt-in Seller API (`OZON_CLIENT_ID` + `OZON_API_KEY`) описан в
[OFFICIAL_APIS.md](OFFICIAL_APIS.md).

### Яндекс Маркет — `yandex_*` (2 инструмента, HTTP / opt-in API)

| Инструмент | Что делает |
| --- | --- |
| `yandex_search(query, page, limit)` | Поиск с обеими ценами, рейтингами, продавцами и `sku_id` |
| `yandex_card(product_id, include_reviews)` | Карточка целиком: разбивка оценок по звёздам (`rating_stars`) и отзывы |

На карточке всегда две цены: `price_rub` платит любой покупатель, а
`price_with_plus` — цена при оплате через Яндекс Пэй (на странице «с Пэй»;
раньше — цена с Плюсом). Сверяйте строки выдачи с карточками по `sku_id`
(`expected_variant_id` в `compare_verify_offer`), а не только по URL. Опциональный
Partner API (`YANDEX_MARKET_API_KEY`) описан в [OFFICIAL_APIS.md](OFFICIAL_APIS.md).

### Мегамаркет — `megamarket_*` (2 инструмента, Chrome + вход)

| Инструмент | Что делает |
| --- | --- |
| `megamarket_search(query, limit)` | Поиск через мобильный JSON API внутри залогиненного Chrome |
| `megamarket_card(product_id_or_url)` | Карточка товара и предложения |

Требуется активный покупательский вход в отдельном браузере Chrome для парсинга
(анонимные сессии за ServicePipe получают пустой каталог). По умолчанию
используется публичный саггест `MEGAMARKET_ADDRESS` (Москва); чтение адреса по
умолчанию из профиля включается только явно через `MEGAMARKET_USE_PROFILE_ADDRESS=1`
([SECURITY.md](../SECURITY.md)).

## Железо, электроника и агрегаторы (`@hardware`, `@electronics`, `@aggregator`)

| Площадка | Инструменты | Доступ | Особенности |
| --- | --- | --- | --- |
| DNS (`dns`) | `dns_search`, `dns_card` | Chrome | Отрисованный DOM через Chrome CDP (Qrator PoW очищается сам за ~10 с без входа; 16-hex) |
| Ситилинк (`citilink`) | `citilink_search`, `citilink_card` | Chrome | Chrome CDP с поддержкой iframe-плиток и авто-прогревом при 429 (слаг с цифрами в конце) |
| ОнлайнТрейд (`onlinetrade`) | `onlinetrade_search`, `onlinetrade_card` | Chrome | ServicePipe через Chrome CDP; обычная и клубная цены разделены |
| Регард (`regard`) | `regard_search`, `regard_card` | HTTP | Комплектующие и электроника по анонимному HTTP |
| CompDay (`compday`) | `compday_search`, `compday_card` | HTTP | ПК-железо (Москва): в поиске цена за наличные, на карточке наличные и карта разделены |
| 28bit (`bit28`) | `bit28_search`, `bit28_card` | HTTP | ПК-железо (Москва): розничная оплата наличными помечается явно |
| KNS (`kns`) | `kns_search`, `kns_card` | HTTP | Дискаунтер комплектующих по анонимному HTML |
| НИКС (`nix`) | `nix_search`, `nix_card` | HTTP | Супермаркет комплектующих (FastSearch JSON + cp1251 HTML) |
| М.Видео (`mvideo`) | `mvideo_search`, `mvideo_card` | HTTP | Анонимный HTTP BFF (регион по умолчанию — Москва) |
| Эльдорадо (`eldorado`) | `eldorado_search`, `eldorado_card` | HTTP | Анонимный HTTP single-fetch `.data` |
| Price.ru (`priceru`) | `priceru_search`, `priceru_card` | HTTP | Российский ценовой агрегатор (`/v4/` JSON API; `@aggregator`) |

## Продукты и экспресс-доставка (`@grocery`, 12 сетей)

Все 12 продуктовых коннекторов сохраняют вес/объём/единицу цены, чтобы
`compare_prices(..., sources=["@grocery"], sort_by="unit_price")` и
`compare_basket` сравнивали честные `₽/кг`, `₽/л` и `₽/шт`.

| Площадка | Инструменты | Доступ | Особенности |
| --- | --- | --- | --- |
| ВкусВилл (`vkusvill`) | `vkusvill_search`, `vkusvill_card` | HTTP | Анонимный SSR HTML; Qrator может вернуть `challenge_required` при поиске или открытии карточки. Такой ответ не содержит цен. При успешном запросе доступны вес и цена за кг. |
| Глобус (`globus`) | `globus_search`, `globus_card` | HTTP | Next.js SSR; разделение обычной, карточной, оптовой и удельной цены |
| Магнит (`magnit`) | `magnit_search`, `magnit_card` | HTTP | `webgate/v2` JSON; обычная цена и «По карте» разделены |
| Ашан (`auchan`) | `auchan_search`, `auchan_card` | HTTP | `/v1/` JSON API; «Карта АШАН» и кулинария «за 100 г» помечены явно |
| METRO (`metro`) | `metro_search`, `metro_card` | HTTP | Supergraph GraphQL; розница за 1 шт. и оптовые пороги разделены |
| Яндекс Лавка (`lavka`) | `lavka_search`, `lavka_card` | HTTP | Экспресс-доставка по анонимному HTTP + гостевой CSRF |
| Яндекс Еда Ритейл (`yandex_eda`) | `yandex_eda_search`, `yandex_eda_card` | HTTP → Chrome | Поиск по сетям через HTTP; карточки через Chrome CDP |
| Лента (`lenta`) | `lenta_search`, `lenta_card` | Chrome | Qrator PoW (без входа); обычная цена и «Карта №1» разделены |
| Пятёрочка (`pyaterochka`) | `pyaterochka_search`, `pyaterochka_card` | Chrome | ServicePipe через Chrome CDP (`5ka.ru`) |
| Перекрёсток (`perekrestok`) | `perekrestok_search`, `perekrestok_card` | Chrome | ServicePipe через Chrome CDP (same-origin JSON) |
| Азбука Вкуса (`av`) | `av_search`, `av_card` | Chrome | ServicePipe через Chrome CDP (SSR + OCC JSON) |
| Дикси (`dixy`) | `dixy_search`, `dixy_card` | Chrome | Qrator через Chrome CDP |

## Ремонт и стройматериалы (`@diy`, 6 сетей)

| Площадка | Инструменты | Доступ | Особенности |
| --- | --- | --- | --- |
| DOM Лента / ex-OBI (`domlenta`) | `domlenta_search`, `domlenta_card` | HTTP | JSON API `new.domlenta.ru` (псевдонимы `obi`, `obi_ru`) |
| Бауцентр (`baucenter`) | `baucenter_search`, `baucenter_card` | HTTP | Next.js SSR; честные двойные цены (за шт. и за м²/уп.) |
| Максидом (`maxidom`) | `maxidom_search`, `maxidom_card` | HTTP | Анонимный Bitrix SSR |
| Петрович (`petrovich`) | `petrovich_search`, `petrovich_card` | Chrome | Qrator без входа; разделение обычной и клубной цены |
| ВсеИнструменты (`vseinstrumenti`) | `vseinstrumenti_search`, `vseinstrumenti_card` | Chrome | ServicePipe через Chrome CDP; входит в `@diy` и `@hardware` |
| Лемана ПРО (`lemanapro`) | `lemanapro_search`, `lemanapro_card` | Chrome | Qrator через Chrome CDP (псевдонимы `lemana`, `leroymerlin`) |

## Аптеки (`@pharmacy`, 4 сети)

| Площадка | Инструменты | Доступ | Особенности |
| --- | --- | --- | --- |
| Ютека (`uteka`) | `uteka_search`, `uteka_card` | HTTP | Аптечный агрегатор (Nuxt 3 SSR): разброс цен и предложения сетей |
| Здравсити (`zdravcity`) | `zdravcity_search`, `zdravcity_card` | HTTP | Next.js SSR; разделение заказа со склада и брони в аптеке |
| ЕАПТЕКА (`eapteka`) | `eapteka_search`, `eapteka_card` | HTTP | Сбер ЕАПТЕКА (Bitrix SSR) |
| Аптека.ру (`apteka`) | `apteka_search`, `apteka_card` | Chrome | Qrator 432 на HTTP; строгий подбор запрошенного SKU упаковки |

## Цифровые товары и игры (`@digital`, 5 площадок)

Все 5 площадок работают по чистому анонимному HTTP и прокидывают метки
ловушек доставки (`offline_activation` / `оффлайн-активация`, `shared_account` /
`общий аккаунт`, `rental`), чтобы в `compare_prices` оффлайн-активация за 150 ₽
не обходила полноценный ключ.

| Площадка | Инструменты | Доступ | Особенности |
| --- | --- | --- | --- |
| Plati.market (`plati`) | `plati_search`, `plati_card` | HTTP | Digiseller JSON API (`api.digiseller.com`) |
| GGSel (`ggsel`) | `ggsel_search`, `ggsel_card` | HTTP | Публичный JSON API (`api.ggsel.com`) |
| WMCentre (`wmcentre`) | `wmcentre_search`, `wmcentre_card` | HTTP | SSR HTML (`wmcentre.net` → `wmcentre.su`) |
| FunPay (`funpay`) | `funpay_search`, `funpay_card` | HTTP | Игровая C2C-биржа (игры, разделы, лоты) |
| Playerok (`playerok`) | `playerok_search`, `playerok_card` | HTTP | Игровой C2C-маркетплейс (`/v1/catalog` + GraphQL) |

## Книги, косметика, мода и дети

### Читай-город — `chitaigorod_*` (2 инструмента, `@books`, HTTP)
`chitaigorod_search(query, limit)` и `chitaigorod_card(slug_or_url)` читают книги и канцелярию по анонимному JSON:API с гостевым cookie.

### Золотое Яблоко — `goldapple_*` (2 инструмента, `@beauty`, Chrome)
`goldapple_search(query, limit)` и `goldapple_card(item_id_or_url)` читают косметику и парфюмерию через in-page `/front/api` GET JSON в Chrome CDP.

### Lamoda — `lamoda_*` (2 инструмента, `@fashion`, HTTP → Chrome)
`lamoda_search(query, page)` работает через Chrome CDP; `lamoda_card(sku_or_url)` сначала обращается к анонимному HTTP GraphQL, а при отказе делает один fallback в Chrome (`tier_used: graphql_cdp`).

### Детский мир — `detmir_*` (3 инструмента, `@kids`, HTTP, только категории/карточки)

| Инструмент | Что делает |
| --- | --- |
| `detmir_categories(parent, limit, region)` | Дерево каталога — начинать отсюда |
| `detmir_category(alias, limit, offset, region)` | Товары категории с настоящим счётчиком |
| `detmir_card(product_id, region)` | Цена, рейтинг, наличие онлайн и в офлайн-магазинах города |

Регион задаётся на каждый вызов (`RU-MOW`, `RU-SPE` и др., перекрывает
`DETMIR_REGION`). Текстового поиска намеренно нет: API Детского мира игнорирует
текстовый фильтр и отдаёт весь каталог, поэтому в поиске `compare_prices`
источник не участвует, но доступен для `compare_verify_offer` и обхода
категорий ([ANTI_BOT.md](ANTI_BOT.md)).

## Трансграничные (`@cross_border`)

### AliExpress — `aliexpress_*` (2 инструмента, Chrome)

| Инструмент | Что делает |
| --- | --- |
| `aliexpress_search(query)` | Поиск через Chrome CDP: до 48 карточек с ценами в рублях |
| `aliexpress_card(item_id_or_url)` | Карточка: цена, рейтинг, число заказов |

Цена «с купоном» не попадает в `price_rub` (там обычная цена + предупреждение).
Если x5sec скрывает ценовой модуль, возвращается `price_missing`, а не выдуманная
цифра. В `compare_prices` добавляется расчёт таможенной пошлины РФ.

### Taobao — `taobao_*` (2 инструмента, Chrome + вход)

| Инструмент | Что делает |
| --- | --- |
| `taobao_search(query, page)` | Поиск по каталогу Taobao в залогиненном Chrome |
| `taobao_card(item_id_or_url)` | Карточка товара |

Поиск идёт по подписанному mtop API внутри вашего Chrome (нужен обычный
покупательский вход). Цены в юанях (`cny`) остаются в `price_native`, а
`price_rub` остаётся `null` — без скрытой конвертации.

## Объявления и недвижимость (`@classifieds`, `@real_estate`)

### Авито — `avito_*` (3 инструмента, Chrome / opt-in API)

| Инструмент | Что делает |
| --- | --- |
| `avito_search(query, page, location_id, category_id, include_inactive)` | Поиск объявлений через `js/items` (TLS + Chrome fallback); сохраняет `availability` (`active`/`reserved`/`unknown`), убирает зарезервированные при `include_inactive=false` |
| `avito_card(item_id_or_url, photos)` | Страница объявления через CDP: цена, описание, продавец, флаги резерва, условия доставки, опционально до 3 фото (`photos`) |
| `avito_seller(seller_id_or_url)` | Рейтинг и число отзывов продавца через CDP-профиль (`/brands/<hash>`, `/user/<hash>/profile` или голый ID; `active_items` остаётся `null`) |

Бесплатные и обменные объявления приходят с `price_rub: null` — никогда не `0`.
Опциональный Official API для собственных объявлений (`AVITO_CLIENT_ID` +
`AVITO_CLIENT_SECRET`) — в [OFFICIAL_APIS.md](OFFICIAL_APIS.md).

### Юла — `youla_*` (2 инструмента, `@classifieds`, HTTP)
`youla_search(query, limit)` и `youla_card(product_id_or_url)` читают объявления по анонимному HTTP (GraphQL + v1 JSON, `condition_on_card=True`).

### Циан — `cian_*` (2 инструмента, `@real_estate`, Chrome)

| Инструмент | Что делает |
| --- | --- |
| `cian_search(deal, offer_type, region, rooms, price_min, price_max, area_min, area_max, page)` | Поиск жилья по фильтрам (продажа, аренда, посуточно; коммерция посуточно отклоняется) |
| `cian_card(offer_id_or_url)` | Карточка объекта: цена, история цены, планировка, дом, метро, публикатор |

Каждая строка несёт `price_unit` (`total`, `month`, `day`), чтобы не смешивать
рынки. Работает через JSON API внутри Chrome CDP; в товарном `compare_prices` не
участвует.
