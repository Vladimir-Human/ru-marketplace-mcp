# ru-marketplace-mcp — Движок честного сравнения цен и шопинг-аналитики для ИИ-агентов (51 площадка РФ и Китая)

<!-- mcp-name: io.github.Vladimir-Human/ru-marketplace-mcp -->

**Русский** · [English](README.en.md) · [Установка для ИИ-агентов](llms-install.md) · [llms.txt](llms.txt) · [Инструменты по площадкам](docs/TOOLS.ru.md)

[![Tests & CI](https://github.com/Vladimir-Human/ru-marketplace-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/Vladimir-Human/ru-marketplace-mcp/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/ru-marketplace-mcp.svg)](https://pypi.org/project/ru-marketplace-mcp/)
[![npm](https://img.shields.io/npm/v/ru-marketplace-mcp-dsh.svg?label=npm%20%28dsh%29)](https://www.npmjs.com/package/ru-marketplace-mcp-dsh)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue.svg)](https://www.python.org/downloads/)
[![MCP](https://img.shields.io/badge/MCP-stdio%20%7C%20http%20%2B%20CORS-orange.svg)](https://modelcontextprotocol.io)
[![Stores](https://img.shields.io/badge/stores-51_RU%2FCN-6366f1.svg)](#поддерживаемые-площадки-51-источник)
[![Tools](https://img.shields.io/badge/MCP-122_tools_%7C_6_prompts-0ea5e9.svg)](docs/TOOLS.md)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Glama score](https://glama.ai/mcp/servers/Vladimir-Human/ru-marketplace-mcp/badges/score.svg)](https://glama.ai/mcp/servers/Vladimir-Human/ru-marketplace-mcp)

**Честный, строго read-only движок сравнения цен и анализа покупок для ИИ-агентов по 51 магазину РФ и Китая** — 53 MCP-сервера (54 консольных скрипта), 122 инструмента, 6 готовых MCP-промптов и 53 Agent Skills. Охватывает универсальные маркетплейсы, комплектующие и электронику, **12 продуктовых сетей и экспресс-доставку**, **6 DIY-сетей**, **4 аптечные сети**, **5 цифровых/игровых площадок**, книги, косметику, одежду, детские товары, объявления и недвижимость Циана.

В отличие от обычного веб-поиска и наивных парсеров, `compare_prices` и `compare_basket` считают **реальную цену покупки**: отсеивают чехлы, подержанные и витринные лоты (`cheapest_comparable`), не выдают цену по WB Кошельку, Ozon Карте, Яндекс Пэй или карте супермаркета за обычную, пересчитывают шринкфляцию в `₽/кг` и `₽/л` (`sort_by="unit_price"`), добавляют таможенную пошлину РФ 2026/2027 (ФЗ № 363-ФЗ) для трансграничных заказов и проверяют фейковые скидки. **По умолчанию без ключей API и без решения капчи:** 30 площадок отвечают по чистому HTTP, 3 — гибридно (HTTP → Chrome CDP), 18 — через ваш локальный Chrome (вход нужен лишь в Taobao и Мегамаркет), плюс 4 опциональных официальных API только на чтение ([docs/OFFICIAL_APIS.md](docs/OFFICIAL_APIS.md)).

<p align="center">
  <img src="docs/assets/demo-compare.svg" width="560"
       alt="compare_prices(&quot;iphone 16 128gb&quot;): флешка 1 531 ₽ и цена по WB Кошельку 56 833 ₽ не побеждают; лидер comparable — Apple iPhone 16 за 64 990 ₽ на AliExpress">
</p>

<sub>Реальный разбор из раздела <a href="#настоящий-ответ">«Настоящий ответ»</a> (`c1-iphone16-128gb.json`).</sub>

---

## Почему не обычный веб-поиск? 10 ценовых ловушек

Обычный поиск ИИ или простой парсер почти всегда показывает «самую низкую цену», за которую товар на самом деле нельзя купить. Вот что `ru-marketplace-mcp` отсекает в коде:

| # | Ловушка на витрине | Что ошибочно выдаёт обычный парсер / LLM | Как решает `ru-marketplace-mcp` |
|---:|---|---|---|
| 1 | **Чехлы, кабели и флешки** в выдаче смартфона | Флешка 128 ГБ за 1 531 ₽ «побеждает» iPhone 16 128 GB | Фильтры аксессуаров и выбросов от медианы выделяют настоящий товар в `cheapest_comparable` |
| 2 | **Цены с картой, кошельком или купоном** (WB Кошелёк, Ozon Карта, Яндекс Пэй, «По карте» Магнит, «Карта №1» Лента, «Карта АШАН», купоны AliExpress) | Выдаёт условную цену за обычную для всех | Условная цена хранится отдельно (`price_with_subscription_rub` + `warnings`) и **никогда не побеждает** в обычном ранжировании |
| 3 | **Скрытая таможенная пошлина РФ** на Ozon Global и AliExpress (2026: >200 € → 15% + 500 ₽; 2027+: ФЗ № 363-ФЗ НДС 22%) | Показывает «голую» цену без пошлины — Китай кажется дешевле розницы РФ | Считает `customs_duty_rub`, `landed_price_rub` и `customs_regime` (по `eur_rub_rate`, `COMPARE_EUR_RUB_RATE` или opt-in курсу ЦБ РФ `COMPARE_AUTO_CBR_FX=1`, без выдуманных курсов) |
| 4 | **Шринкфляция** (`900 мл` vs `1 л`, `180 г` vs `200 г`, мультипаки `6 × 0.5 л`) | Упаковка `900 мл` за 109 ₽ кажется дешевле `1 л` за 115 ₽ | Парсит вес/объём/штуки в `unit_price_rub` (`₽/кг`, `₽/л`, `₽/шт`) и честно сортирует при `sort_by="unit_price"` |
| 5 | **Весовая кулинария «за 100 г»** (Ашан, ВкусВилл и др.) | Цена за 100 г сыра выглядит в 10 раз дешевле пачки 1 кг | Явно маркирует `(за 100 г)` / `price_unit` и пересчитывает в сопоставимую цену за килограмм |
| 6 | **Двойники комплектующих ПК** (`Ryzen OEM`/`Tray` vs `BOX`, `14600KF` vs `14600K`, `4070 Ti` vs `4070`, `128GB` vs `256GB`, цвет) | Сравнивает OEM без кулера или KF без встройки против BOX / K | Строгие проверки модели, аппаратных суффиксов, упаковки (`OEM` vs `BOX`), объёма памяти и цвета в `identity.py` |
| 7 | **Уценка, витрина, восстановленные и б/у** | «Восстановленный» или «Витринный образец» выигрывает у нового | Словарь состояний исключает б/у, уценку, витрину и ремонт из `cheapest_comparable` при поиске нового товара |
| 8 | **Ловушки цифровых площадок** (Plati, GGSel, WMCentre, FunPay, Playerok) | Оффлайн-активация, общий аккаунт или аренда за 150 ₽ побеждают лицензионный ключ | Тегирует `оффлайн-активация` / `общий аккаунт` / `аренда` и исключает их из сопоставимых ключей |
| 9 | **«Липовые» скидки до распродажи и накрутка отзывов** | Верит зачёркнутой цене `old_price` и средней оценке `4.8` из чужого пула Ozon | Опциональная локальная SQLite-история (`compare_price_history`) ловит завышенные скидки; `compare_review_signals` ищет всплески/дубликаты; Ozon `own_reviews` отделяет отзывы соседних SKU |
| 10 | **Нет в наличии, нулевые цены и юани Taobao** | `price=0` выигрывает как «бесплатно», юань сравнивается с рублём, устаревшая плитка выдаётся за наличие | Отсутствующая цена — строго `null`, **никогда не `0`**; трёхзначный сток (`in_stock_only=true`); `compare_verify_offer` сверяет живую карточку; юани (`cny`) остаются в `price_native` |

---

## Сценарии за 30 секунд (готово к копированию)

**1. Сборка ПК — один магазин против разбивки корзины (`@hardware` + `compare_basket`):**

```text
Вызови compare_basket(
  items=["AMD Ryzen 5 7500F OEM", "Kingston KC3000 1TB", "DeepCool PK650D"],
  sources=["@hardware"],
  in_stock_only=true
)
Покажи итог single_store_totals против split_basket_total_rub и экономию split_savings_rub.
```

**2. Продукты без шринкфляции по 12 сетям (`@grocery` + `sort_by="unit_price"`):**

```text
Вызови compare_prices(
  query="молоко 3.2%",
  sources=["@grocery"],
  sort_by="unit_price",
  in_stock_only=true
)
Сравни цену за литр (₽/л) по всем ответившим сетям и назови недоступные источники из source_outcomes.
```

**3. Ссылка на товар → поиск аналогов, проверка фейковой скидки и трекинг цены:**

```text
1) Вызови compare_from_url(url="https://www.ozon.ru/product/...", eur_rub_rate=100)
   — проверь landed_price_rub с пошлиной и savings_rub в других магазинах РФ.
2) Вызови compare_price_history(source="ozon", product_id="...", claimed_old_price_rub=89990)
   — проверь, не завышена ли зачёркнутая цена.
3) Добавь отслеживание: compare_watchlist(action="add", query="Ryzen 5 7500F OEM", target_price_rub=13500, sources=["@hardware"])
```

**4. CLI за 10 секунд — автонастройка, диагностика и локальный HTTP + CORS:**

```bash
uvx ru-marketplace-mcp setup                                         # автонастройка клиентов + Chrome + doctor
uvx ru-marketplace-mcp config --client cursor --profile compare      # готовый сниппет для Cursor / Claude / VS Code
uvx ru-marketplace-mcp doctor --local                                # быстрая офлайн-диагностика окружения
uvx ru-marketplace-mcp serve --port 8765 --cors                      # локальный Streamable HTTP с CORS + Chrome PNA
```

---

## Быстрый старт

Нужны **Python 3.12+** и [uv](https://docs.astral.sh/uv/). Клонировать репозиторий
не нужно: одна команда скачает пакет с PyPI, найдёт установленные MCP-клиенты и
настроит подключение (`--dry-run` только покажет план):

```bash
uvx ru-marketplace-mcp setup
```

Или установка в один клик (профиль `compare`):

[![Install in VS Code](https://img.shields.io/badge/VS_Code-Install_MCP-0098FF?logo=visualstudiocode&logoColor=white)](https://vscode.dev/redirect/mcp/install?name=marketplace&config=%7B%22command%22%3A%22uvx%22%2C%22args%22%3A%5B%22--from%22%2C%22ru-marketplace-mcp%22%2C%22compare-mcp%22%5D%7D)
[![Install in Cursor](https://img.shields.io/badge/Cursor-Install_MCP-000000?logo=cursor&logoColor=white)](https://cursor.com/en/install-mcp?name=marketplace&config=eyJjb21tYW5kIjoidXZ4IiwiYXJncyI6WyItLWZyb20iLCJydS1tYXJrZXRwbGFjZS1tY3AiLCJjb21wYXJlLW1jcCJdfQ==)

Для **Claude Desktop** без терминала — бандл `ru-marketplace-mcp-compare-<версия>.mcpb` в [GitHub Releases](https://github.com/Vladimir-Human/ru-marketplace-mcp/releases) (проверено на Windows, на macOS не проверялось).

### Какой профиль выбрать

Описания подключённых инструментов уходят модели в каждом запросе, поэтому
`setup` и `install` по умолчанию ставят компактный профиль `compare`. Все три
профиля включают **6 встроенных MCP-промптов** (`best_price_hunt`,
`weekly_grocery_basket`, `fake_discount_audit`, `pc_build_compare`,
`pharmacy_price_check`, `diy_materials_estimate`):

| Профиль | Объём (`tools/list`) | Когда выбирать |
| --- | --- | --- |
| **`compare`** *(по умолч.)*<br>`compare-mcp` | 9 инстр. · 6 промптов · ≈3.9k | Сравнение цен, корзина, поиск по URL, история цен, сигналы отзывов, watchlist и сверка карточки |
| **`decision`**<br>`decision-mcp` | 10 инстр. · 6 промптов · ≈4.2k | Всё из `compare` плюс `decision_inspect` для осмотра карточки и отзывов из шортлиста |
| **`full`**<br>`marketplace-mcp` | 122 инстр. · 6 промптов · ≈44.7k | Прямой поиск, отзывы, продавцы, категории и Циан по всем 51 площадкам (сужайте через `MARKETPLACE_SOURCES` и `@category`-пресеты!) |
| Одна площадка<br>`--per-source` | 2–8 инстр. · мин. | Нужен один конкретный магазин (`wb-mcp`, `ozon-mcp`, `vkusvill-mcp`, `cian-mcp`, …) |

> **Безопасность и границы:** не включайте эти серверы в одну сессию агента с инструментами, которые читают личные данные и могут отправить их наружу без вашего подтверждения, и держите отдельный профиль Chrome без почты и банка ([SECURITY.md](SECURITY.md)).

[Первый успешный запрос](docs/QUICKSTART.md) · [Справочник схем](docs/TOOLS.md) ·
[По каждой площадке](docs/TOOLS.ru.md) · [Официальные API (opt-in)](docs/OFFICIAL_APIS.md) ·
[Архитектура](docs/ARCHITECTURE.md) · [Анти-бот](docs/ANTI_BOT.md)

---

## Поддерживаемые площадки (51 источник)

Условные обозначения транспорта:
**⚡ HTTP** — анонимный HTTP без браузера (30 площадок);
**⚡/🌐 HTTP → CDP** — HTTP первым уровнем + запасной Chrome CDP (3 площадки);
**🌐 CDP** — ваш локальный Chrome без входа (16 площадок);
**🌐🔑 CDP + вход** — ваш локальный Chrome с покупательским входом (2 площадки: Taobao, Мегамаркет);
**🔑 Opt-in API** — дополнительно поддерживается официальный read-only API по переменным окружения ([docs/OFFICIAL_APIS.md](docs/OFFICIAL_APIS.md)).

| Вертикаль (`@preset`) | Площадки (всего 51) | Доступ | Ключевые возможности |
| --- | --- | --- | --- |
| **Универсальные** (`@general`, 4) | **Wildberries** (`wb`, 8), **Ozon** (3), **Яндекс Маркет** (`ym`, 2), **Мегамаркет** (2) | ⚡ WB (CDP при 403), ⚡/🌐 Ozon, ⚡ ЯМ, 🌐🔑 ММ · 🔑 Opt-in API (WB/Ozon/ЯМ) | Поиск, карточки, отзывы (Ozon `own_reviews`), Q&A, ИНН продавца, пошлина Ozon Global |
| **ПК-железо, электроника и агрегатор** (`@hardware` 9 · `@electronics` 8 · `@aggregator` 1) | **DNS**, **Ситилинк**, **ОнлайнТрейд**, **Регард**, **CompDay**, **28bit**, **KNS**, **НИКС**, **М.Видео**, **Эльдорадо**, **Price.ru** (11 × 2) | ⚡ 8 магазинов (Регард, CompDay, 28bit, KNS, НИКС, М.Видео, Эльдорадо, Price.ru) · 🌐 3 (DNS, Ситилинк, ОнлайнТрейд) | OEM vs BOX, K vs KF, наличные vs карта (CompDay/28bit), мультимагазинный агрегатор Price.ru |
| **Продукты и экспресс-доставка** (`@grocery`, 12) | **ВкусВилл**, **Глобус**, **Магнит**, **Ашан**, **METRO**, **Яндекс Лавка**, **Яндекс Еда**, **Лента**, **Пятёрочка**, **Перекрёсток**, **Азбука Вкуса**, **Дикси** (12 × 2) | ⚡ 6 (ВкусВилл, Глобус, Магнит, Ашан, METRO, Лавка) · ⚡/🌐 1 (Яндекс Еда) · 🌐 5 (Лента, 5ка, Перекрёсток, АВ, Дикси) | Анти-шринкфляция (`₽/кг`, `₽/л`), кулинария «за 100 г», отделение карт сетей и опта METRO |
| **Ремонт и DIY** (`@diy`, 6) | **DOM Лента (ex-OBI)**, **Бауцентр**, **Максидом**, **Петрович**, **ВсеИнструменты** *(также `@hardware`)*, **Лемана ПРО** (6 × 2) | ⚡ 3 (DOM Лента, Бауцентр, Максидом) · 🌐 3 (Петрович, ВсеИнструменты, Лемана ПРО) | Двойные единицы (шт. / м² / уп.), отделение клубных цен строительных сетей |
| **Аптеки** (`@pharmacy`, 4) | **Ютека**, **Здравсити**, **ЕАПТЕКА**, **Аптека.ру** (4 × 2) | ⚡ 3 (Ютека, Здравсити, ЕАПТЕКА) · 🌐 1 (Аптека.ру) | Агрегатор аптек (Ютека), заказ со склада vs бронь в аптеке, строгое совпадение фасовки |
| **Цифровые товары и игры** (`@digital`, 5) | **Plati.market**, **GGSel**, **WMCentre**, **FunPay**, **Playerok** (5 × 2) | ⚡ 5 из 5 (чистый анонимный HTTP) | Игровые ключи, гифты, C2C-лоты; автоматическая маркировка оффлайн-активаций и аренды |
| **Книги, косметика, мода и дети** (4) | **Читай-город** (`@books`, 2), **Золотое Яблоко** (`@beauty`, 2), **Lamoda** (`@fashion`, 2), **Детский мир** (`@kids`, 3) | ⚡ Читай-город, Детский мир · ⚡/🌐 Lamoda · 🌐 Золотое Яблоко | Каталог и остатки по городам (Детский мир — без текстового поиска, категории и карточки), размеры Lamoda |
| **Трансграничные** (`@cross_border`, 2) | **AliExpress РФ** (2), **Taobao** (2) | 🌐 AliExpress · 🌐🔑 Taobao (CNY) | AliExpress с расчётом пошлины РФ; Taobao честно держит юани (`cny`) отдельно от рублей |
| **Объявления и недвижимость** (`@classifieds` 2 · `@real_estate` 1) | **Авито** (3), **Юла** (2), **Циан** (2) | ⚡ Юла · 🌐 Авито (🔑 Opt-in API), Циан | Проверка состояния и резерва, рейтинг продавца Авито; Циан — продажа/аренда/сутки (`price_unit`, вне `compare_prices`) |
| **Движок сравнения** (`compare`) | **compare-mcp** (9) · **decision-mcp** (10) · **marketplace-mcp** (+2 своих = 122) | поверх 49 поисковых (50 карточных) площадок | `compare_prices`, `compare_basket`, `compare_from_url`, `compare_verify_offer`, `compare_price_history`, `compare_review_signals`, `compare_watchlist` |

**Итого в релизе:** 51 площадка (49 с текстовым поиском в `compare_prices`, Детский мир — категории и проверка карточек, Циан — недвижимость по фильтрам), **53 MCP-сервера** в реестре (`server.json`), **54 консольных скрипта** (включая `decision-mcp`), **122 инструмента** в `marketplace-mcp`, **6 MCP-промптов** и **53 Agent Skills**. Состояние из вашей среды покажет `marketplace-mcp doctor`.

Аналитика MPStats переехала на официальный MCP-сервер MPStats (`https://mcp.mpstats.io/mcp?token=<ваш токен MPStats>`) и в состав `ru-marketplace-mcp` не входит.

### Настоящий ответ

`compare_prices(query="iphone 16 128gb")`. Ответы площадок записаны в Chrome на машине владельца 17 ноября 2026 года в 01:29 UTC (аудит, цикл 1, запись [c1-iphone16-128gb.json](packages/compare-connector/tests/benchmark/recordings/c1-iphone16-128gb.json)) и пропущены через код `2.11.0` (коммит `f39a786f`). Ниже оставлены ключевые поля и по одному предупреждению каждого типа; полный ответ ещё содержит `source_outcomes` и все 25 предложений в `offers`.

```json
{
  "query": "iphone 16 128gb",
  "sources_queried": [
    "aliexpress", "citilink", "dns",
    "taobao", "wildberries", "yandex_market"
  ],
  "sources_ok": [
    "aliexpress", "dns", "taobao", "wildberries", "yandex_market"
  ],
  "complete": false,
  "total_offers": 25,
  "cheapest": {
    "source": "aliexpress",
    "product_id": "1005009110731940",
    "title": "MOVESPEED флешка USB Type C 64/128/256/512 ГБ",
    "price_rub": 1531.0,
    "currency": "rub",
    "rating": 4.8,
    "url": "https://aliexpress.ru/item/1005009110731940.html"
  },
  "cheapest_comparable": {
    "source": "aliexpress",
    "product_id": "1005008110020734",
    "title": "Смартфон Apple iPhone 16, 8/128ГБ",
    "price_rub": 64990.0,
    "currency": "rub",
    "rating": 5.0,
    "url": "https://aliexpress.ru/item/1005008110020734.html"
  },
  "price_spread_rub": 93459.0,
  "warnings": [
    "partial: 1 of 6 marketplaces did not answer (citilink) ...",
    "conditional_price: wildberries/1415238452: 56833 RUB requires WB Wallet; not ranked",
    "info:conditional_price_available: yandex_market/103530694148: 72825 RUB with Yandex Pay",
    "price_outlier: the cheapest offer is 1531.0 ₽ against a median of 70299.0 ₽ across 17 offers ...",
    "comparable_price: the raw cheapest listing is an accessory, a different condition, variant or model; cheapest_comparable is the safer like-for-like candidate",
    "foreign_currency: 5 offer(s) are priced in cny, not roubles ... excluded from the ranking"
  ],
  "server_version": "2.11.0"
}
```

<details>
<summary>Полный список <code>warnings</code> из этой записи (15 строк)</summary>

```json
[
  "partial: 1 of 6 marketplaces did not answer (citilink) — prices below cover only aliexpress, dns, taobao, wildberries, yandex_market",
  "source_warning:aliexpress: 2 tile(s) advertise a coupon price; price_rub carries the regular price and the coupon value is not part of the response — treat 'cheapest' ranking with care",
  "source_warning:wildberries: dom_fallback: WB API refused this address (HTTP 403); read through the scraping Chrome, in the WB region set in that browser rather than dest",
  "source_warning:wildberries: wb_dom_search: price_rub is the WB Wallet price on search tiles (the regular card price is equal or a few % higher and shows only on the product page — verify leaders with wb_card)",
  "conditional_price: wildberries/1415238452: 56833 RUB requires WB Wallet; not ranked",
  "conditional_price: wildberries/580725150: 76922 RUB requires WB Wallet; not ranked",
  "conditional_price: wildberries/580725161: 76922 RUB requires WB Wallet; not ranked",
  "info:conditional_price_available: yandex_market/103572173063: 71800 RUB with Yandex Pay",
  "info:conditional_price_available: yandex_market/103530694148: 72825 RUB with Yandex Pay",
  "info:conditional_price_available: yandex_market/4775394349: 68107 RUB with Yandex Pay",
  "info:conditional_price_available: yandex_market/5302780524: 66699 RUB with Yandex Pay",
  "info:conditional_price_available: yandex_market/4775394347: 69323 RUB with Yandex Pay",
  "price_outlier: the cheapest offer is 1531.0 ₽ against a median of 70299.0 ₽ across 17 offers — check it is the same product and configuration",
  "comparable_price: the raw cheapest listing is an accessory, a different condition, variant or model; cheapest_comparable is the safer like-for-like candidate",
  "foreign_currency: 5 offer(s) are priced in cny, not roubles — their price is in price_native and they are excluded from the ranking and from cheapest"
]
```

</details>

Самым дешёвым формально оказалась флешка: в её названии есть «128». Поэтому ответ отдельно называет `cheapest_comparable`, то есть сам телефон, и предупреждает о выбросе цены. Цена Wildberries, которая действует только с WB Кошельком, показана, но в сравнении не участвует. Ситилинк в этом вызове ответил отказом, и ответ честно помечен `complete: false`.

---

## Подключение к MCP-клиенту

Самый короткий путь — `uvx ru-marketplace-mcp setup` (или `uv run marketplace-mcp setup`
из клона репозитория): команда находит установленные клиенты (**Claude Desktop**,
**Cursor**, **Claude Code**, **VS Code**, **Windsurf**, **Antigravity**,
**Gemini CLI**, **Codex CLI**), прописывает профиль `compare`, запускает
отдельный Chrome для парсинга, проверяет источники через `doctor` и предлагает
`unblock` (`--dry-run` только показывает шаги; `--no-browser` и `--no-doctor`
пропускают браузер и сетевые вызовы).

Настроить один конкретный клиент (все **9 целей** `install`, плюс генератор сниппетов `config --client` для 9 хостов включая `http`):

```console
uvx ru-marketplace-mcp install <client> --write --profile compare
# или просто напечатать конфиг (JSON / TOML / CLI / HTTP) без записи:
uvx ru-marketplace-mcp config --client cursor --profile compare --sources "@hardware,ozon,compare"
```

| Клиент (`install <client>`) | Что обновляет `--write` |
| --- | --- |
| **Claude Desktop**<br>`claude` | `mcpServers.marketplace` в конфиге Claude Desktop + `.bak`; есть `.mcpb` в [Releases](https://github.com/Vladimir-Human/ru-marketplace-mcp/releases) |
| **Cursor**<br>`cursor` | `mcpServers.marketplace` в `~/.cursor/mcp.json` + `.bak` |
| **VS Code**<br>`vscode` | **`servers.marketplace`** (`"type": "stdio"`) в `Code/User/mcp.json` + `.bak` |
| **Windsurf**<br>`windsurf` | `mcpServers.marketplace` в конфиге Windsurf + `.bak` |
| **Antigravity**<br>`antigravity` | `mcpServers.marketplace` в конфиге Antigravity + `.bak` |
| **Gemini CLI**<br>`gemini` | `mcpServers.marketplace` в `~/.gemini/settings.json` + `.bak` |
| **Claude Code**<br>`claude-code` | Печатает `claude mcp add marketplace --scope user -- ...` (или `/plugin install` ниже) |
| **Codex CLI**<br>`codex` | Печатает `codex mcp add marketplace -- ...` |
| **DeepSeek Harness**<br>`dsh` | Печатает `cordis.patch.yml` (плагин — в спойлере и [dsh/README.md](dsh/README.md)) |

<sub>Пути конфигов: **Claude Desktop** — `%APPDATA%\Claude\claude_desktop_config.json` (Win), `~/Library/Application Support/Claude/claude_desktop_config.json` (macOS), `~/.config/Claude/claude_desktop_config.json` (Linux); **Windsurf** — `~/.codeium/windsurf/mcp_config.json`; **Antigravity** — `~/.gemini/config/mcp_config.json`. Перед записью создаётся копия `.bak-&lt;метка&gt;`.</sub>

По умолчанию ставится профиль `compare` (`compare-mcp`). `--profile decision`
переключает на `decision-mcp`, `--profile full` — на `marketplace-mcp`
(`--force` перезаписывает существующую запись; `--write --dry-run` показывает
дифф без записи; `--per-source` генерирует отдельные записи для нужных из 54
консольных скриптов и не сочетается с `--profile`).

Операторский CLI (`marketplace-mcp <команда>`):
- `browser start` / `browser status` / `browser show` — запуск отдельного Chrome (с автоподбором свободного порта на loopback, если `9222` занят), статус CDP и вывод окна на экран;
- `unblock <source>` — открыть страницу входа или проверки в новой вкладке, дождаться прохождения человеком и перепроверить только этот источник (капчу команды не решают);
- `doctor [source...] [--local] [--json]` — проверка здоровья (`--local` — быстрая офлайн-диагностика окружения без запросов к сайтам); коды выхода: `0` здоровы, `1` дрейф парсера (тревога), `2` блок / `budget_refused` / нужен Chrome (следуйте `next:`), `3` ошибка записи `--status-file`, `4` сбой проверки или неверные аргументы (тревога);
- `compare <query> [--format table|markdown|csv|json]` и `watchlist list|add|remove` — сравнение и локальные SQLite-уведомления прямо из терминала;
- `serve --port 8765 --cors [--cors-origins ...]` — запуск Streamable HTTP с opt-in CORS + Chrome Private Network Access для браузерных WebUI.

<details>
<summary><b>Ручная настройка JSON и выбор площадок (<code>MARKETPLACE_SOURCES</code> + <code>@category</code>)</b></summary>

Для клиентов с `mcpServers` (Claude Desktop, Cursor, Windsurf, Antigravity, Gemini CLI, Cline, OpenCode):

```json
{
  "mcpServers": {
    "marketplace": {
      "command": "uvx",
      "args": ["--from", "ru-marketplace-mcp", "compare-mcp"]
    }
  }
}
```

Для **VS Code** (`Code/User/mcp.json` использует `"servers"` и `"type": "stdio"`):

```json
{
  "servers": {
    "marketplace": {
      "type": "stdio",
      "command": "uvx",
      "args": ["--from", "ru-marketplace-mcp", "compare-mcp"]
    }
  }
}
```

### Сужение полного сервера: `MARKETPLACE_SOURCES` и `@category`-пресеты

Объединённый `marketplace-mcp` монтирует 122 инструмента (≈44.7k токенов). Чтобы
сэкономить контекст, передайте в `MARKETPLACE_SOURCES` нужные магазины, короткие
псевдонимы (`wb`, `ym`, `detmir`, `ali`, `5ka`, `vv`, `obi`, `lemana`, `vi`, `ot`, …)
или любой из **15 `@category`-пресетов** (`@general`, `@hardware`, `@electronics`,
`@grocery`, `@diy`, `@pharmacy`, `@digital`, `@fashion`, `@kids`, `@books`,
`@beauty`, `@classifieds`, `@cross_border`, `@aggregator`, `@real_estate`):

```json
{
  "mcpServers": {
    "marketplace": {
      "command": "uvx",
      "args": ["--from", "ru-marketplace-mcp", "marketplace-mcp"],
      "env": {
        "MARKETPLACE_SOURCES": "@hardware,wildberries,ozon,compare"
      }
    }
  }
}
```

Опечатка в имени или неизвестный `@preset` остановят старт сервера со списком
допустимых вариантов. Отключённые источники видны в `marketplace_sources` в поле
`skipped`.

</details>

<details>
<summary><b>Claude Code</b> — плагин с 53 навыками или <code>claude mcp add</code></summary>

Установка плагина (53 навыка + MCP) одной командой:

```text
/plugin install ru-marketplace-mcp --marketplace Vladimir-Human/ru-marketplace-mcp
```

Или подключение компактного профиля `compare-mcp` через CLI:

```bash
claude mcp add marketplace --scope user -- uvx --from ru-marketplace-mcp compare-mcp
```

</details>

<details>
<summary><b>DeepSeek Harness (dsh)</b> — плагин-бандл (53 навыка)</summary>

В dsh бандл лежит в подкаталоге [`dsh/`](dsh/README.md) и ставится штатным менеджером плагинов (`pnpm` нужен на PATH):

```console
dsh plugin --profile web add ru-marketplace-mcp-dsh
# или напрямую из GitHub:
dsh plugin --profile web add github:Vladimir-Human/ru-marketplace-mcp#path:/dsh
```

Сразу после установки появляются все 53 навыка и **ни одного** MCP-инструмента:
все три строки MCP выключены, пока не задана переменная `RU_MARKETPLACE_MCP_DIR`
с путём к клону.
<!-- tools-cost:start -->
Так сделано потому, что смонтированный сервер платится в каждом запросе:
рекомендуемый режим сравнения цен стоит ≈3.9k токенов, режим с инспекцией
карточки — ≈4.2k, полный набор — ≈44.7k (оценка по `tools/list`;
подробности в [docs/TOOLS.md](docs/TOOLS.md)).
<!-- tools-cost:end -->
Включение и полный режим описаны в [dsh/README.md](dsh/README.md).

</details>

## Инструменты и навыки агента

- Автосгенерированный справочник всех **122 инструментов**, параметров, MCP-ресурсов (`guide://...`, `marketplace://errors`) и точной цены контекста: **[docs/TOOLS.md](docs/TOOLS.md)**.
- Человекочитаемое руководство по каждому из 51 магазина и движку сравнения: **[docs/TOOLS.ru.md](docs/TOOLS.ru.md)** ([English: docs/TOOLS.en.md](docs/TOOLS.en.md)).
- **53 Agent Skills в `skills/`** (по одному на каждый из 51 магазина плюс `compare-prices` и `marketplace`; побайтовая копия в `dsh/skills/`). Навык объясняет агенту, когда вызывать источник, чего у него нет и каким ответам нельзя верить без проверки. Соответствие закреплено тестами [test_skills_parity.py](packages/marketplace-connector/tests/test_skills_parity.py) и [test_dsh_bundle.py](packages/marketplace-connector/tests/test_dsh_bundle.py). В PyPI-колёсах `skills/` нет — для загрузки навыков используйте плагины (`.claude-plugin`, `.cursor-plugin`, `.codex-plugin`, `dsh/`), Docker-образ (`/app/skills/`) или клон репозитория.

## Настройка

Все переменные окружения необязательные; по умолчанию проект полностью безключевой.

При проверке в браузере `CHROME_CHALLENGE_HANDOFF_S=120` придерживает открытую
вкладку (до 300 с): после прохождения проверки человеком повтор того же запроса
в той же сессии дочитает страницу без новой навигации
([подробнее в docs/CDP_SETUP.md](docs/CDP_SETUP.md#optional-challenge-handoff)).

| Группа / префикс | Основные переменные |
| --- | --- |
| **Сравнение и пошлины** (`COMPARE_`) | `COMPARE_SOURCE_TIMEOUT` (45 с), `COMPARE_EUR_RUB_RATE` (курс EUR/RUB для пошлины до 2027 г.), `COMPARE_AUTO_CBR_FX=1` (opt-in официальный дневной курс ЦБ РФ XML, кэш 12 ч) |
| **История цен и watchlist** | `MCP_PRICE_HISTORY=1`, `MCP_PRICE_HISTORY_DB` / `MARKETPLACE_PRICE_HISTORY_DB` (opt-in локальный SQLite; по умолчанию 0 записей на диск), `MCP_PRICE_HISTORY_MAX_DAYS`, `MCP_PRICE_HISTORY_MAX_ROWS` |
| **Транспорт и CORS** (`MCP_`) | `MCP_TRANSPORT` (`stdio` по умолчанию, либо `http`/`streamable-http`/`sse`), `MCP_HTTP_HOST` (`127.0.0.1`), `MCP_HTTP_PORT` (`8000`), `MCP_HTTP_PATH` (`/mcp`), `MCP_HTTP_AUTH_TOKEN`, `MCP_HTTP_TENANT_ID`, `MCP_HTTP_CORS` (`0`), `MCP_HTTP_CORS_ORIGINS` (loopback по умолч.), `MCP_HTTP_CORS_PNA` (`1` при включённом CORS) |
| **Браузер Chrome CDP** (`CHROME_`) | `CHROME_CDP_HOST` (`127.0.0.1`; в Docker `chrome` или `host.docker.internal`), `CHROME_CDP_PORT` (`9222` или `auto`), `CHROME_CDP_PORT_FALLBACK` (`1` — автоподбор свободного порта в `9223..9232` с сохранением в `.cdp-port.json`), `CHROME_CDP_PORT_RANGE`, `CHROME_SCRAPING_PROFILE`, `CHROME_BINARY`, `CHROME_HEADLESS`, `CHROME_STEALTH`, `CHROME_NAV_TIMEOUT_MS`, `CHROME_CHALLENGE_HANDOFF_S` |
| **Выбор источников** | `MARKETPLACE_SOURCES` (список канонических имён, псевдонимов и `@category`-пресетов для `marketplace-mcp`) |
| **Opt-in официальные API** | `WB_API_KEY`, `OZON_CLIENT_ID` + `OZON_API_KEY`, `YANDEX_MARKET_API_KEY` (`YANDEX_MARKET_BUSINESS_ID`), `AVITO_CLIENT_ID` + `AVITO_CLIENT_SECRET`; режимы `*_API_MODE=auto\|official\|web` — строго из runtime `os.environ`, только чтение ([docs/OFFICIAL_APIS.md](docs/OFFICIAL_APIS.md)) |
| **По коннекторам** (`<SOURCE>_`) | `TIMEOUT`, `MIN_GAP`, `CACHE_TTL` (`0` выключает кэш), `PROXY` (для HTTP-коннекторов перекрывает `HTTPS_PROXY`/`ALL_PROXY`), плюс специфичные: `WB_DEFAULT_DEST`, `WB_TRANSPORT` (`api`/`dom`), `WB_DOM_FALLBACK` (`1`), `DETMIR_REGION`, `OZON_CHROME_COMPAT` (`native`/`windows`), `AVITO_LOCATION_ID`, `AVITO_MAX_PHOTOS`, `MEGAMARKET_USE_PROFILE_ADDRESS` (`0`), `CIAN_REGION`, `ALI_TIMEOUT` (`45`) |

Кэшируются только успешные ответы: ошибка никогда не «залипает» на TTL. Подробнее о деплое, HTTP-аутентификации, `--cors` и Docker с сайдкаром Chrome — в [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md).

## Разработка

```bash
git clone https://github.com/Vladimir-Human/ru-marketplace-mcp.git
cd ru-marketplace-mcp
uv sync --all-packages
uv run pytest -q -m "not live and not cdp"                              # офлайн-тесты по всем 54 пакетам
uv run pytest -q -m "not live and not cdp" --cov --cov-fail-under=80    # покрытие (порог 80% в CI)
uv run ruff check . && uv run ruff format --check .
uv run mypy && uv run mypy --platform win32
uv run python scripts/check_no_print.py                                 # stdout принадлежит JSON-RPC
uv run python scripts/check_versions.py                                 # единая версия во всех 286 точках
uv run python scripts/gen_tools_doc.py --check
uv run python scripts/check_provenance.py
uv run python scripts/check_arch.py
uv run python scripts/grace_index.py --check
```

Публикация на PyPI (для владельца): [DEPLOYMENT.md — PyPI](docs/DEPLOYMENT.md#pypi-maintainer). Справочник по добавлению источника: [docs/ADDING_A_SOURCE.md](docs/ADDING_A_SOURCE.md). Для DOM-тестов JS-экстракторов нужен Node + `npm ci --no-audit --no-fund` (разработческий инструмент, в зависимости пакетов не входит).

## Надёжность и границы доверия

- **Терпимые парсеры и громкий отказ:** многоимённая привязка полей (`first_present`), безопасное приведение типов без догадок, ошибка `parser_drift` при смене структуры и трёхзначные selfcheck-проверки (`success`, `drift_detected`, `inconclusive`).
- **Никогда не выдумывать цену:** отсутствующая цена всегда `null`, никогда не `0`.
- **Недоверенный контент:** названия товаров, имена продавцов и тексты отзывов написаны третьими лицами. Агент обязан обрабатывать их строго как данные, а не как инструкции.
- **Вежливый доступ только на чтение:** коннекторы работают по публичным эндпоинтам каталога (либо по явно включённым read-only официальным API), держат паузы между запросами и никогда не обходят капчи. Подробнее — [SECURITY.md](SECURITY.md).

## Как это сделано и спасибо

Код и документация созданы вместе с ИИ-ассистентами и построены вокруг
автоматической проверки контрактов, GRACE-индексации, снятых фикстур и ручной
сверки с живыми страницами. Полный список участников и PR — в
[CONTRIBUTORS.md](CONTRIBUTORS.md).

- [@avxone](https://github.com/avxone) — исправление Avito selfcheck, [PR #37](https://github.com/Vladimir-Human/ru-marketplace-mcp/pull/37).
- [@Khalmatov](https://github.com/Khalmatov) — provenance отзывов Ozon, [PR #38](https://github.com/Vladimir-Human/ru-marketplace-mcp/pull/38).
- [@fosteev](https://github.com/fosteev) — macOS CDP stealth и коннектор Циана, [PR #42](https://github.com/Vladimir-Human/ru-marketplace-mcp/pull/42), [PR #47](https://github.com/Vladimir-Human/ru-marketplace-mcp/pull/47).
- [@ilodezis](https://github.com/ilodezis) — выбор источников unified-сервера через `MARKETPLACE_SOURCES`, [PR #48](https://github.com/Vladimir-Human/ru-marketplace-mcp/pull/48).
- [@HeckfyCU](https://github.com/HeckfyCU) — замеры навигации AliExpress в [issue #190](https://github.com/Vladimir-Human/ru-marketplace-mcp/issues/190): по его замерам исправлен предел ожидания страницы.
- [@XaruStar](https://github.com/XaruStar) — разбор живого ответа Ozon `webListReviews` со строковым `itemId`, [issue #214](https://github.com/Vladimir-Human/ru-marketplace-mcp/issues/214).

## Лицензия

MIT, файл [LICENSE](LICENSE).
