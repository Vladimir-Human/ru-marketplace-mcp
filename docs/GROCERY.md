# Продуктовая корзина: один магазин или несколько?

[English guide](#english)

Молоко дешевле в одном филиале, а кофе — в другом. Эти цены нельзя сложить для одного
заказа: у каждой витрины свои остатки, пороги скидок и стоимость доставки.

Список подключённых магазинов: `compare_sources` → `presets["@grocery"]`.
Для `compare_prices` и `compare_basket` не нужен `MARKETPLACE_GROCERY_TOOLS`.
Коды точек, тарифы и акция в примерах условны.

## Один товар: `compare_prices`

```json
{
  "query": "молоко 1 л",
  "sources": ["magnit", "metro"],
  "options": {
    "location": {"stores": {"magnit": "123456", "metro": 42}},
    "freshness": {
      "max_age_s": 300, "require_fresh": true,
      "verify_before_recommendation": true, "verify_top_n": 2
    },
    "checkout": {"profile": {"loyalty_programs": ["magnit_plus"]}}
  }
}
```

- `options.location` заменяет `COMPARE_GROCERY_LOCATION` на один запрос. Передайте
  код региона (`"moscow"`) или объект: `region`, пару чисел `lat` и `lon`, словарь
  `stores` или их сочетание. В примере нужны код магазина «Магнит» и ID точки METRO.
  Не все магазины поддерживают выбор точки. `source_outcomes[].location.selected_id`
  показывает выбранную точку, а не наличие и не `store_key` предложения. Без
  подтверждения `serviceable` остаётся неизвестным. Не передавайте адрес.
- `options.freshness` здесь требует данных не старше 300 секунд и проверки карточек
  максимум двух кандидатов. `source_outcomes[].observed_at` отмечает получение ответа,
  в том числе из кеша. Проверьте `freshness.price_status` и `freshness.stock_status`.
  Если возраст данных неизвестен, `require_fresh: true` исключит предложение из
  рекомендаций. Для подтверждённого наличия добавьте `in_stock_only: true` рядом с `query`.
- `cheapest_comparable` учитывает обычные цены. `options.checkout.profile` даёт
  отдельный расчёт `personalized`. Перепроверьте выбор через `compare_verify_offer`.
  Если указали `options.location`, скопируйте его целиком в `location` при проверке.
  Без него действует настройка `COMPARE_GROCERY_LOCATION`, если она задана.
  Не подставляйте `store_key`: склад может отличаться от кода магазина.
  `compare_from_url` принимает те же `options`.

## Корзина: `compare_basket`

Передайте 2–15 разных запросов: либо строки (по одной позиции), либо объекты
с количеством и единицей (`g`, `kg`, `ml`, `l`, `pcs`, `package`). Упаковки считают
целиком, сумму за весовой товар оценивают. Для количеств и `options.checkout`
оставьте `sort_by: "price"`.

```json
{
  "items": [
    {"query": "молоко", "quantity": 2, "unit": "l"},
    {"query": "кофе в зёрнах", "quantity": 1, "unit": "package"}
  ],
  "sources": ["magnit", "metro"],
  "options": {
    "location": {"stores": {"magnit": "123456", "metro": 42}},
    "checkout": {
      "profile": {"loyalty_programs": ["magnit_plus"]},
      "rules": [{
        "source": "magnit", "store_key": "123456", "promotion_id": "example-50",
        "kind": "threshold", "loyalty_program": "magnit_plus",
        "min_spend_rub": 1000, "discount_rub": 50, "confirmed": true
      }],
      "delivery": {
        "max_stores": 2,
        "rates": [
          {"source": "magnit", "store_key": "123456", "fee_rub": 149, "free_from_rub": 1500},
          {"source": "metro", "store_key": "42", "fee_rub": 99}
        ]
      }
    }
  }
}
```

`options.checkout` необязателен: без него сравниваются обычные цены. Только
корзина принимает `rules` и `delivery`. Для каждой витрины берите пару
`(source, store_key)` из `compare_prices` → `offers`, не из параметров запроса,
названия сети или `location.selected_id`. Пустой `store_key` не подтверждает филиал.

Для правил нужен `profile`, для тарифа он необязателен. Ставьте `confirmed: true`
только при известных условиях. `provenance` тарифа (`manual` по умолчанию,
также `estimate` или `confirmed`) указывает, откуда у вас эти сведения, а не
подтверждает их от имени магазина. `fee_rub: null` означает неизвестную стоимость
доставки; `fee_rub: 0` — явно бесплатную. Порог `free_from_rub` действует после
скидок и отменяет только `fee_rub`, но не другие обязательные сборы. Неизвестный
обязательный сбор тоже укажите как `null`.

В первой точке из примера карта даёт скидку 50 ₽ при покупке от 1 000 ₽. Если
товары стоят 1 500 ₽, после скидки остаётся 1 450 ₽. До бесплатной доставки
уже не хватает. Итого 1 450 + 149 = 1 599 ₽, на 99 ₽ дороже, чем без скидки.

`additional_spend_rub` показывает доплату только за товары при докупке.
Проверьте вариант с новым количеством в `compare_basket`: даже если товары
подорожают с 150 до 210 ₽, бесплатная доставка от 200 ₽ может уменьшить
итог с 250 до 210 ₽. Исходная рекомендация не меняет количество сама.

1. `complete: false` означает неполный поиск. Проверьте `items[].sources_failed`,
   `locations` и `warnings`: сбой магазина не означает отсутствие товара.
2. Для одного заказа ищите `complete_coverage: true` в `single_store_totals`,
   для покупки по частям — `split_complete: true`. Иначе сумма учитывает лишь
   найденные позиции. Обе суммы без доставки.
3. С доставкой смотрите `checkout.total_rub`, `checkout.cost_status` и
   `checkout.gaps`. Это оценка по вашим условиям, не счёт магазина.

### Почему в ответе только 72 ₽?

Нужно 2 л молока и одна упаковка яиц. Молоко продают по 900 мл за 81 ₽,
яйца стоят 72 ₽. Для примера оставьте одну точку и не учитывайте доставку.

- Если доступны три пачки, покупаем 2,7 л. Получается 3 × 81 + 72 = 315 ₽.
- Если осталось две пачки, не хватает 200 мл. При отсутствии подходящей замены
  72 ₽ — цена яиц, а не стоимость заказа. Проверьте `split_missing_items` и
  `items[].warnings`. Магазин мог ответить успешно (`complete: true`), но
  собрать всё не удалось (`split_complete: false`).
- Если остаток неизвестен, из него нельзя вывести «осталось две пачки».

Бывает и наоборот: один магазин не ответил, зато второй нашёл всё. В этом
случае `complete: false` совместимо с `split_complete: true`. Корзину можно
оценить по ответившим магазинам, но нельзя назвать её самой дешёвой среди всех.

Если магазин попросил подождать, продолжайте сравнение остальных. Время
ожидания не означает, что нужно войти в аккаунт. Если требуется действие
человека, укажите его один раз для этого магазина. Не повторяйте тот же
запрос, пока причина остановки сохраняется.

### Текстовый чек

Табличное и Markdown-представления корзины с `checkout` показывают выбранный
сервером расчёт: витрины, точные варианты товаров, скидки, доставку и сборы.
Они не подставляют в него товары из обычного сравнения. Неизвестная доставка
или сборы не превращаются в ноль: полный итог недоступен. Экономия показана
только относительно полной сопоставимой базы; неполное сравнение отмечено явно.
Некорректный расчёт не заменяется сравнением полочных цен.

### Локальные зоны покупки

Без `COMPARE_GROCERY_ZONES` поля `region`, `lat`/`lon` и `stores` работают как
обычно. Чтобы использовать `options.location.zone`, оператор задаёт
`COMPARE_GROCERY_ZONES` как JSON-словарь: метка → правило с
`bounds: [south, west, north, east]`. Метка содержит 1–24 латинские ASCII-буквы
или цифры, начинается с буквы, регистр не важен. Правило может включать `region`,
точку `lat`/`lon` внутри зоны и должно задавать маршрут через `stores`,
`point_sources` или оба поля. Для маршрута по координатам нужна переданная
или явно настроенная точка, а не вычисленный центр зоны.

При настроенной карте координаты должны попадать ровно в одну зону; общая
граница двух зон считается перекрытием. Неизвестная метка, отсутствие зоны
или конфликт метки, координат и селекторов приводят к отказу, а не к подбору
другой витрины. Зона не обрабатывает адреса, не геокодирует их и не гарантирует
обслуживание или доставку.

## Состав, акции и наблюдения

Чтобы добавить три инструмента, задайте `MARKETPLACE_GROCERY_TOOLS=1`
в окружении сервера сравнения и перезапустите его.

- `compare_grocery_advisor` сравнивает данные этикеток. Пример:
  `{"query":"молоко","options":{"exclude_ingredients":["арахис"]}}`.
  `unknown` не подтверждает безопасность. Проверьте упаковку.
  Если рядом с «не содержит следов» есть предупреждение о возможном
  присутствии исключённого ингредиента, товар не попадёт в рекомендации.
  `complete` показывает, удалось ли прочитать данные, а не безопасен ли состав.
- `compare_grocery_deals` показывает выборку, не весь каталог. Запрос
  `{"query":"кофе","options":{"min_discount_pct":10}}` отбирает заявленные магазином
  скидки от 10 %, но не доказывает снижение цены. Для `history_status: "verified"`
  нужна история обычных цен того же товара и фасовки на той же витрине как минимум
  за три разных дня (UTC) до дня сравнения.
  Если METRO одновременно указывает старую цену выше текущей и отрицает
  акцию, это не доказательство скидки или её окончания.
- `compare_watchlist_scan` один раз проверяет записи `compare_watchlist`, например
  `{"watch_id":7}`. Проверка может записать отметки локально, но не создаёт
  расписаний и не отправляет уведомлений. Неполный результат не доказывает,
  что ничего не изменилось.

В поиске акций и наблюдениях «кофе 2×125 г» и «кофе 125 г × 2» задают
одинаковую фасовку. Одной пачки 250 г для совпадения недостаточно.

Из командной строки: `marketplace-mcp watchlist check --json` проверяет одну
порцию записей. Прочитайте `events` из каждого ответа, даже при коде 1. Если
`next_after_watch_id` равен, например, `10`, повторите команду с
`--options '{"after_watch_id":10}'`, сохранив остальные фильтры. Без следующего
номера остановитесь. Проверьте пропуски на каждой странице: код 0 на последней
не отменяет ошибок на предыдущих. При коде 2 исправьте параметры.

Наблюдения цен по умолчанию не пишутся. `MCP_PRICE_HISTORY=1` включает их запись,
но сам по себе не разрешает запись списка наблюдения. Для списка используется
путь из `MARKETPLACE_PRICE_HISTORY_DB`, затем `MCP_PRICE_HISTORY_DB`. Если ни один
не задан, совместное использование стандартного пути истории доступно только
явно настроенному дочернему серверу с `MARKETPLACE_DSH_WATCHLIST_HISTORY=1`
и `MARKETPLACE_GROCERY_TOOLS=1` при включённой истории цен.

## Дополнительные возможности в DSH

Локальный [компаньон DSH](../dsh-native/README.md) не нужен для основного
сравнения. Его сервер, строка интерфейса покупок и чтение публичных карточек
по умолчанию выключены. В `/marketplace setup` явные параметры JSON имеют
приоритет перед существующим несекретным окружением и значениями по умолчанию.

- `enabled: true` включает сервер. `groceryTools: true` запрашивает инструменты
  у совместимого сервера, но не загружает дополнительный каталог навыков.
  Декларативный сервер читает `MARKETPLACE_GROCERY_TOOLS=1` из своего окружения.
- Строка покупок — отдельный плагин `ru-marketplace-shopping`; включите его явно
  в Plugins или задайте `RU_MARKETPLACE_MCP_SHOPPING_UI=1`.
- `/marketplace-card` читает одну публичную карточку `pyaterochka`: нужны
  `publicReader: true`, `browserProvider: "dsh"`, включённый источник `pyaterochka`
  и совместимый установленный модуль чтения. Он не открывает каталог, не
  переключается на другой способ чтения и не обещает поддержку других источников.
- `priceHistory` и `historyMaxDays` управляют `MCP_PRICE_HISTORY`
  и `MCP_PRICE_HISTORY_MAX_DAYS`. Явное `priceHistory: false` убирает оба
  параметра пути базы из окружения сервера, но не удаляет файлы.

## Сообщение об ошибке и контрольные примеры

`compare_feedback` требует `MARKETPLACE_GROCERY_TOOLS=1`, согласия пользователя
и абсолютного пути `MCP_FEEDBACK_DB` к отдельной локальной базе, заданного
оператором. Передайте хотя бы один из `trace_id`, `offer_id`, `product_id`.
Если указываете `variant_id`, передайте `product_id` той же строки. Для фасовки
или варианта берите идентификаторы спорного предложения; не угадывайте вариант.
Если указываете `store_key`, копируйте его из того же предложения. Вместо ID
не передавайте адрес, поисковый запрос, учётные данные, URL или сырую трассу.
Сохраняются типизированные факты и псевдонимные ссылки; комментарий отбрасывается.
Отчёт не отправляется магазину и не меняет порядок рекомендаций.

[Контрольный бенчмарк](../scripts/grocery_benchmark.py) сравнивает и пересчитывает
фиксированные примеры, выдавая сводку без строк сценариев. Отдельная классификация
уже имеющихся контрольных результатов не делает запросов к магазинам. Это
проверки правил сравнения и расчёта, а не измерение текущего покрытия, цен,
наличия или качества доставки.

Профиль покупателя не сохраняется. Не передавайте номера карт и пароли.
Инструменты не меняют корзину магазина, не оформляют и не оплачивают заказы.

## English

Prices from different storefronts do not add up to a single order. Each storefront
has its own stock, discount thresholds and delivery fees. See
`compare_sources` → `presets["@grocery"]` for configured grocery sources.
The basic tools do not need `MARKETPLACE_GROCERY_TOOLS`. Store IDs, rates and
the promotion in the examples are illustrative. [Setup](QUICKSTART.md).

### One product and basket quantities

Use the shared [product example](#один-товар-compare_prices) with `compare_prices`.
`options.location` overrides `COMPARE_GROCERY_LOCATION` for that request. Pass
a region code (`"moscow"`) or an object with `region`, a `lat`/`lon` pair, `stores`,
or a combination. Not every source supports storefront selection.
`source_outcomes[].location.selected_id` is the selected location, not a stock
check or an offer `store_key`. Without confirmation, `serviceable` is unknown.
Do not pass an address.

The example requests data at most 300 seconds old and checks at most two product
cards. `source_outcomes[].observed_at` is when the response arrived, including
from cache; check `freshness.price_status` and `freshness.stock_status` for age
and stock status. `require_fresh: true` excludes unknown-age offers from
recommendations. Pass `in_stock_only: true` alongside `query` to require confirmed
stock. `cheapest_comparable` uses regular prices; `options.checkout.profile`
adds a separate `personalized` calculation. Recheck an offer with
`compare_verify_offer`: copy the original `options.location` unchanged into `location`
if set; otherwise the configured `COMPARE_GROCERY_LOCATION` applies. Do not
substitute `store_key`: a stock node may differ from the catalog selector. `compare_from_url` takes the same `options` as search.

Use the shared [basket example](#корзина-compare_basket) with `compare_basket`:
pass 2–15 distinct queries as strings or as quantity objects. Units are `g`,
`kg`, `ml`, `l`, `pcs`, and `package`. Packs are counted whole; prices for goods
sold by weight are estimates. Keep `sort_by: "price"` for quantities and checkout.

### Checkout estimates and text receipt

`options.checkout` is optional; omit it for regular prices. Only the basket
accepts `rules` and `delivery`. Use `(source, store_key)` from `compare_prices` →
`offers`, not the request, chain name or `location.selected_id`. An empty
`store_key` does not identify a storefront. A promotion rule requires `profile`;
a rate does not. Set `confirmed: true` only for known conditions. Rate `provenance`
(`manual` by default, or `estimate` or `confirmed`) describes where you got the
rate; it does not verify it on the store’s behalf. Use `fee_rub: null` for unknown delivery
and `fee_rub: 0` for explicitly free delivery. `free_from_rub` applies after
discounts and waives only `fee_rub`, not other mandatory fees. Use `null` for
unknown mandatory fees too.

In the example, 1,500 RUB in goods minus 50 RUB is 1,450 RUB, below the free
delivery threshold. Adding the 149 RUB fee makes 1,599 RUB, 99 RUB more than
the 1,500 RUB without the discount.

`additional_spend_rub` compares goods only. Re-run `compare_basket` with the
new quantity before choosing: raising the goods cost from 150 to 210 RUB can
reduce the delivered total from 250 to 210 RUB when delivery is free from
200 RUB. The original recommendation never adds packs on its own.

1. `complete: false` means incomplete search. Check `items[].sources_failed`,
   `locations` and `warnings`; a failed source does not mean an item is out of stock.
2. For one order, look for `complete_coverage: true` in `single_store_totals`;
   for a split, look for `split_complete: true`. Otherwise the sums cover only
   the items found. Both are goods-only totals, without delivery.
3. For delivery, check `checkout.total_rub`, `checkout.cost_status` and
   `checkout.gaps`. This is an estimate based on your inputs, not a store bill.

With `checkout`, the table and Markdown basket views show the calculation chosen
by the server: storefronts, exact variants, discounts, delivery and fees. They
do not substitute regular picks. Unknown delivery or fees never become zero:
the full total is unavailable. Savings require a complete, comparable baseline;
incomplete comparisons are marked. Invalid checkout data does not fall back to
shelf prices.

### Why does the result show only 72 RUB?

Suppose one store sells milk in 900 ml packs at 81 RUB and eggs at 72 RUB a box.
You need 2 l of milk and one box of eggs, before delivery. With three packs in
stock, you buy 2.7 l and pay 3 × 81 + 72 = 315 RUB. Two packs fall 200 ml short.
Without a substitute, 72 RUB covers only the eggs. Check `split_missing_items`
and `items[].warnings`: `complete: true` can coexist with `split_complete: false`.
An unknown stock count is not evidence of a shortage.

Conversely, a second shop can cover every item while one fails to respond.
Then `split_complete: true` does not imply `complete: true` or a market-wide best
price. Keep the usable results. A timed wait does not imply a sign-in step;
report any required human action once per affected store. Do not repeat the
interrupted request while its pause applies.

### Local shopping zones

Without `COMPARE_GROCERY_ZONES`, `region`, `lat`/`lon` and `stores` work as usual.
To use `options.location.zone`, the operator sets `COMPARE_GROCERY_ZONES` to a
JSON map from labels to rules with `bounds: [south, west, north, east]`. Labels
are 1–24 ASCII letters or digits, start with a letter, and are case-insensitive.
A rule can include `region` and an explicit point (`lat`/`lon`) inside the zone;
it must route through `stores`, `point_sources`, or both. A coordinate route
requires a supplied or explicitly configured point, not a calculated centre.

With a map configured, coordinates must match exactly one zone; a shared
boundary counts as an overlap. Unknown labels, no matching zone and conflicts
between the label, coordinates and selectors are rejected rather than routed
to a different storefront. Zones do not accept or geocode addresses and do not
guarantee service or delivery.

### Labels, promotions and watches

Set `MARKETPLACE_GROCERY_TOOLS=1` in the comparison server environment and restart
it to add three tools:

- `compare_grocery_advisor` compares label data. Example:
  `{"query":"молоко","options":{"exclude_ingredients":["арахис"]}}`.
  `unknown` does not mean safe; check the package.
  A warning about a possible excluded ingredient overrides a trace-free claim.
  `complete` indicates whether the data was read, not whether the product is safe.
- `compare_grocery_deals` samples offers; it does not cover the full catalogue.
  `{"query":"кофе","options":{"min_discount_pct":10}}` filters advertised
  discounts of at least 10%, not proven price drops. `history_status: "verified"`
  requires comparable regular prices for the same item, pack and storefront on
  at least three distinct UTC days before the comparison day.
  If METRO both denies a sale and lists a higher previous price, that conflict
  proves neither a discount nor the end of a promotion.
- `compare_watchlist_scan` checks `compare_watchlist` entries on demand, for
  example `{"watch_id":7}`. It can write local scan marks but does not create
  schedules or send notifications. A partial result does not prove no change.

Deal searches and watches for “кофе 2×125 г” accept “кофе 125 г × 2” but not
a single 250 g pack. Equal weight alone does not establish the requested pack.

From the CLI, `marketplace-mcp watchlist check --json` scans one batch. Read
`events` from every response, even on exit 1. If `next_after_watch_id` is, for
example, `10`, run again with `--options '{"after_watch_id":10}'`, keeping any
other filters. Stop when there is no next ID. Check each page for gaps: exit 0
on the last page does not clear earlier errors. On exit 2, correct the arguments.

Price observations are not written by default. `MCP_PRICE_HISTORY=1` enables
observation writes but does not by itself authorize watchlist writes. The
watchlist path is taken from `MARKETPLACE_PRICE_HISTORY_DB`, then
`MCP_PRICE_HISTORY_DB`. If neither is set, sharing the default history path
requires an explicitly configured child server with
`MARKETPLACE_DSH_WATCHLIST_HISTORY=1` and `MARKETPLACE_GROCERY_TOOLS=1`,
and price history enabled.

### Optional DSH features

The [local DSH companion](../dsh-native/README.md) is not required for basic
comparison. Its server, shopping UI row and public card reader are off by default.
In `/marketplace setup`, explicit JSON settings take precedence over existing
non-secret environment settings, then defaults.

- `enabled: true` enables the server. `groceryTools: true` requests tools from
  a compatible server; it does not load the optional skill catalogue. The
  declarative server reads `MARKETPLACE_GROCERY_TOOLS=1` from its own environment.
- Enable the separate `ru-marketplace-shopping` UI row in Plugins or set
  `RU_MARKETPLACE_MCP_SHOPPING_UI=1`.
- `/marketplace-card` reads one public `pyaterochka` card. It requires
  `publicReader: true`, `browserProvider: "dsh"`, the `pyaterochka` source enabled
  and a compatible installed reader. It does not open a catalogue, fall back
  to another reader or promise support for other sources.
- `priceHistory` and `historyMaxDays` set `MCP_PRICE_HISTORY` and
  `MCP_PRICE_HISTORY_MAX_DAYS`. Explicit `priceHistory: false` removes both
  database path settings from the server environment without deleting files.

### Feedback and controlled benchmarks

`compare_feedback` requires `MARKETPLACE_GROCERY_TOOLS=1`, user consent and an
operator-configured absolute `MCP_FEEDBACK_DB` path to a separate local database.
Pass at least one of `trace_id`, `offer_id` and `product_id`. When passing
`variant_id`, include the `product_id` of the same line. Use the exact offer IDs
for the affected variant or pack; do not guess a variant. If included, take
`store_key` from that same offer. Do not use addresses, queries, credentials, URLs
or raw traces as IDs. Only typed facts and pseudonymous references are stored;
comments are discarded. Feedback goes neither to the store nor into ranking.

The [controlled benchmark](../scripts/grocery_benchmark.py) compares and reprices
fixed cases, reporting summaries without scenario rows. Separate classification
of existing canary results does not make store requests. These checks test
comparison and pricing rules, not live coverage, prices, stock or delivery quality.

The shopper profile is not saved. Do not pass card numbers or passwords. The tools
do not change store baskets, place orders or make payments.
