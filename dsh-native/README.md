# Native marketplace controls for DeepSeek Harness

English · [Русский](#настройка-в-dsh)

From the repository root, install the optional companion in a **trusted** DSH profile:

```console
dsh plugin --profile web add ./dsh-native
```

In **Plugins → Add plugin** you can also select this directory. The separate
[declarative bundle](../dsh/README.md) (`ru-marketplace-mcp-dsh`) is not required.
The native package contains the setup command, locale resources, Web shopping
controls, an optional browser reader and a Cordis patch. It does not contain the
Python MCP server or the declarative skills. Setup is a human command, not a
model tool. The native MCP connection, shopping UI and public reader start **off**.

## Start without editing a profile file

1. Run `/marketplace setup` in DSH. Select a runner and profile, then approve the
   proposed change. A skipped answer, missing confirmation service or rejected
   edit is not permission. The DSH config editor saves only the setup row. If a
   home-level override already owns that row, editing it can affect other profiles.
2. Pick **checkout** for a trusted, already synced working copy. Supply its absolute
   root, not a script path. To prepare one, use Python 3.12+ and run
   `uv sync --frozen --all-packages` there yourself. The companion checks for
   the project, interpreter and selected launcher and runs that fixed `.venv`
   executable directly. File presence does not establish the Python version or
   the integrity of the checkout. Use **docker** instead for a cached release
   image on a trusted local engine: `ghcr.io/vladimir-human/ru-marketplace-mcp`
   tagged with the companion version. No implicit pull, mounted data, exposed port
   or partner credentials. Native Docker setup does not support enabling price
   history; use checkout for persistent local storage.
3. Check `/marketplace status`. Run `/marketplace setup options` to select
   sources, browser provider, price history or optional grocery tools. Edits
   require a separate confirmation; DSH manages connection replacement.

`/marketplace profile compare` selects comparison tools; `decision` adds
`decision_inspect`; `full` mounts individual stores instead of that inspector.
A profile change alone does not enable a disabled server. Only one **rumarket**
entry is registered. Existing manager entries, even disabled ones, are not
replaced. If the original bundle already owns the environment mount, choose one
mount rather than starting the companion alongside it.

## Inspect or recover

```text
/marketplace status --json
/marketplace sources
/marketplace doctor compare_grocery_deals --json
/marketplace probe
/marketplace restart
```

`status`, `sources` and `doctor [tool]` accept `--json`. They read local facts,
not marketplace pages. A source is **registered** only when a representative
per-store tool is visible to this agent on a connected full mount. **Unverified**
is not evidence of failure. Comparison profiles expose no individual store tools;
use `compare_sources` or `marketplace_sources` for server-reported inventory.
Deselected sources are outside the configured filter. Unsupported sources do not
participate in that profile. A registration does not prove live availability.

`browserProvider` and `browserStrategy` describe the requested policy, not the
route selected by the server, a retry rule, or a successful store response.
The local status of a non-DSH provider is `unverified`. For the DSH reader,
`disabled`, `unavailable`, `incompatible` and `ready` describe the local reader
only. Use the result of the actual tool call for source coverage and outcome.

`probe` explicitly requests a temporary connection, tool discovery and cleanup;
`restart` requests a new live connection. Both require approval and use only the
native registration through DSH’s MCP manager. The server version is from the
last successful probe when reported; it is not guessed from the bundle version.
The last check is held in memory until a reload. Command output may appear in
session history. Do not paste credentials, cookies or private addresses.

## Additional settings

Use `/marketplace setup` followed by one JSON object to adjust selected fields:

```text
/marketplace setup {"sources":["compare","@grocery","ozon"],"groceryTools":true}
/marketplace setup {"toolCallTimeoutMs":90000,"sourceTimeoutSeconds":35,"reconnectAttempts":3}
/marketplace setup {"priceHistory":true,"historyMaxDays":90,"diagnostics":"detailed"}
```

- The Cordis row is the configuration source. Explicit fields win, then the
  existing non-secret server environment, then defaults. `enabled` defaults to
  false. When no profile is saved the existing full flag wins over decision, then
  compare. An inherited `MARKETPLACE_SOURCES` is an upper bound: never widen it.
  `sources` can include names, aliases and `@category` presets. A filtered full
  mount needs `compare` in this list for comparison tools. `shopperProfile` is
  an alternative category preference, e.g. `grocery`, not a user identity.
- `region` is a Detsky Mir region code; `location` is a pair of numeric `lat`
  and `lon` for public Lavka and Yandex Eda delivery zones. These optional fields
  are stored in DSH configuration. They do not change other stores’ regions.
- `browserProvider`: `chrome_cdp`, `playwright`, `dsh` or `agent`.
  `browserStrategy`: `http_first`, `browser_first`, `browser_only` or `auto`.
  Availability depends on the server and provider. `publicReader: true` requires
  `browserProvider: "dsh"`, explicit `pyaterochka` membership and a compatible
  installed public reader. Selecting a provider alone grants no browser access.
  The local reader runs only for an approved `/marketplace-card` command. It
  is not attached to the ordinary MCP server. To use a different browser for
  MCP, disable `publicReader` and choose the supported provider explicitly.
- `reconnectAttempts` controls MCP reconnection only (0 disables it), not retries
  against stores. `diagnostics` is `brief` or `detailed`. Null overrides in
  status mean the companion did not set that value.
- `officialApis` accepts only the provider names `wildberries`, `ozon`,
  `yandex_market`, `avito`. For example, `{"officialApis":["ozon"]}` passes
  DSH references for `OZON_CLIENT_ID` and `OZON_API_KEY`, never literal keys.
  Missing references put the connection into `waiting-credentials`. Set values
  in the DSH credentials provider, not in the command. `[]` clears this opt-in.
- `groceryTools` requests optional tools from a compatible server. This is not
  the optional skill catalog: the declarative bundle reads `MARKETPLACE_GROCERY_TOOLS=1`
  from its own host environment. The optional shopping row is `ru-marketplace-shopping`;
  enable it explicitly in Plugins or with `RU_MARKETPLACE_MCP_SHOPPING_UI=1`.

### Local price history

For checkout, save `priceHistory: true` to enable collection (`MCP_PRICE_HISTORY=1`).
`historyMaxDays` sets `MCP_PRICE_HISTORY_MAX_DAYS`. If `priceHistory` is not set,
the checkout process inherits its setting. `priceHistory: false` sends `0` and
clears both DB path overrides for the child process without deleting files.

The history DB override is `MCP_PRICE_HISTORY_DB`; watchlist prefers
`MARKETPLACE_PRICE_HISTORY_DB`, then `MCP_PRICE_HISTORY_DB`. With no explicit
DB path, the companion shares the default history DB with watchlist only for
checkout with `priceHistory: true` and grocery tools enabled. Local settings
do not verify that the storage is writable or populated.

### Grocery location and checkout

On a server that supports it, `COMPARE_GROCERY_ZONES` configures a local map
for grocery requests by `location.zone` or coordinates. An unknown, ambiguous
or conflicting zone is not replaced with a guessed region. A resolved zone
does not confirm store coverage or delivery. This is a server setting, not an
extension of the native setup `location` field.

The optional Web shopping UI keeps draft prices until you request a new
read-only estimate. When the result identifies a selected checkout
unambiguously, the UI checks its items and quantities. Line amounts are before
basket-wide discounts; delivery, total and savings are shown only when
supported by the result, and an incomplete estimate is marked. If the UI
cannot identify the basket, request a new estimate instead of combining an old
fee with shelf picks. An item-only estimate does not replace an existing
checkout. Recalculation does not order or pay.

When checking an offer, the UI shows Pyaterochka availability and labels a
conditional price separately. It does not use that price to confirm the regular
price. A Wildberries link must identify a single matching article in the card.
If the stock flag conflicts with the quantity, or the quantity is missing,
the UI shows availability as unknown rather than out of stock.

A compatible server can export the selected checkout as Markdown or plain
text. CSV lists selected items, not a receipt. If an explicitly requested
checkout cannot be exported, the text export reports it as unavailable instead
of substituting shelf prices. This is server export, not an export control in
the shopping UI.

### Read one public Pyaterochka card

On a compatible checkout and DSH host that implement this command, use
`/marketplace-card <PLU>` manually. It requires enabled native setup, its own
connected `rumarket`, a ready, explicitly saved checkout path,
`publicReader: true`, `browserProvider: "dsh"`, and explicit `pyaterochka`
selection. An inherited checkout path alone is not enough. Docker does not
support this command.

Enter 2–12 digits without a leading zero or attachments. Each read requires
separate **Read once** confirmation. The command input is not recorded, but
the result, including the PLU and prices, appears in session history. An
isolated worker reads one public card and can report its PLU, stock, unit, and
ordinary, previous or conditional prices when present. A conditional price
does not prove eligibility. There is no login, fallback, challenge bypass,
search, cart action or model tool.

The reader does not follow redirects. If the canonical PLU URL redirects or
the site requires a human check, no card is returned.
## Compatibility and removal

The native manifest declares `engines.dsh: ^0.4.0-rc.2`. That is a package
requirement, not proof that a particular profile or checkout is ready.

| DSH | Native controls |
| --- | --- |
| 0.4.0-rc.2 | Reference release for the public command, config editor and MCP manager APIs |
| Later versions admitted by `^0.4.0-rc.2` | Declared range; version admission alone does not verify a running profile |
| Earlier versions, including 0.1.0-rc.6, and 0.5.0+ | Outside the native range; use the declarative bundle or check the target release |

`/marketplace setup off` disables the native server while preserving settings.
`/marketplace setup reset` resets the setup row before removal if desired. Remove
with `dsh plugin --profile web remove ru-marketplace-mcp-dsh-native`. The
manager owns cleanup. The companion never deletes checkout files, browser data,
local history, credentials or other MCP entries.

## Настройка в DSH

Нативный пакет устанавливается из корня доверенного репозитория командой
выше или через **Plugins → Add plugin**. Он содержит команды настройки,
локализацию, Web-интерфейс корзины и необязательный браузерный модуль, но не
Python-сервер и не навыки. Декларативный пакет необязателен. Подключение MCP,
интерфейс корзины и чтение публичной карточки по умолчанию выключены.

- `/marketplace setup`: выберите режим запуска и профиль, затем подтвердите
  изменение. Для `checkout` укажите абсолютный корень доверенной рабочей
  копии. Подготовьте её сами через `uv sync --frozen --all-packages` с
  Python 3.12+; нативный запуск использует фиксированный файл в `.venv`.
  `docker` берёт только локально сохранённый образ с тегом версии пакета
  (`--pull=never`), без томов, портов, истории цен и партнёрских ключей.
  Установка не включает сервер и не даёт согласия на будущие вызовы.
- `/marketplace setup options` меняет настройки после отдельного подтверждения.
  `/marketplace profile compare|decision|full` выбирает сравнение, сравнение
  с `decision_inspect` или отдельные инструменты магазинов. Смена профиля не
  включает выключенный сервер. В одном профиле DSH допускается один владелец
  `rumarket`, включая декларативное или вручную добавленное подключение.
- `/marketplace status`, `/marketplace sources` и `/marketplace doctor [tool]`
  с `--json` или без него читают локальное состояние, не сайты магазинов.
  `registered` означает, что агент видит инструмент магазина в подключённом
  `full`, а не что магазин ответил. `unverified` не означает отказ, а `ready`
  относится только к локальному модулю DSH. Политика браузера, выбранный
  сервером маршрут и результат магазина — разные факты. `/marketplace probe`
  временно подключается для проверки списка инструментов, `/marketplace restart`
  переподключает сервер; обе команды требуют подтверждения.
- В `checkout` параметр `priceHistory: true` включает `MCP_PRICE_HISTORY`,
  `historyMaxDays` задаёт `MCP_PRICE_HISTORY_MAX_DAYS`. Без явного значения
  настройка наследуется. `priceHistory: false` передаёт `0` и убирает у
  дочернего процесса оба переопределения пути, но не удаляет файлы. Для
  истории путь задаёт `MCP_PRICE_HISTORY_DB`, для watchlist приоритет у
  `MARKETPLACE_PRICE_HISTORY_DB`, затем у `MCP_PRICE_HISTORY_DB`. Без явного
  пути нативный модуль делит базу по умолчанию с watchlist только в checkout
  с явным включением истории и продуктовыми инструментами. Готовность
  хранилища не проверяется этими настройками.
- `groceryTools` запрашивает инструменты у сервера. Два дополнительных
  навыка декларативного пакета включаются отдельно через
  `MARKETPLACE_GROCERY_TOOLS=1` в окружении DSH. Поле `location` нативной
  настройки принимает `lat`/`lon` для Лавки и Яндекс Еды, `region` относится
  к Детскому миру. На совместимом сервере `COMPARE_GROCERY_ZONES` сопоставляет
  `location.zone` или координаты продуктового запроса с локальной зоной.
  Неизвестная, неоднозначная или конфликтующая зона не подменяется регионом
  наугад. Найденная зона не подтверждает доступ к магазину или доставку.
- Web-интерфейс корзины включается отдельно через Plugins или
  `RU_MARKETPLACE_MCP_SHOPPING_UI=1`. В черновике остаются прежние цены.
  При однозначно выбранной корзине интерфейс проверяет позиции и количества.
  Суммы строк показаны до скидки на всю корзину; доставка, итог и экономия
  берутся из подтверждённых данных, неполный расчёт помечается. Если корзину
  нельзя определить, запросите новый расчёт: не прибавляйте старую доставку
  к ценам с полки. Смета только по товарам не заменяет расчёт корзины.
  Пересчёт не оформляет заказ и не списывает деньги. На совместимом сервере
  экспорт выбранного расчёта доступен в Markdown и обычном тексте. CSV —
  список позиций, не чек. Если явно указанный расчёт недоступен, текстовый
  экспорт сообщает об этом и не подставляет цены с полки. Это экспорт сервера,
  не кнопка в Web-интерфейсе.
  При сверке карточки «Пятёрочки» видны наличие и отдельная цена с условием.
  Эта цена не подтверждает обычную. Для ссылки Wildberries нужен один
  совпадающий артикул в ответе магазина.
  Если количество не указано или противоречит признаку наличия, в карточке
  будет «Наличие неизвестно», а не «Нет в наличии».
- `/marketplace-card <PLU>` — ручное чтение одной публичной карточки
  «Пятёрочки» на совместимом checkout и хосте с этой командой. Нужны
  включённый setup, собственное подключение `rumarket`, готовая рабочая
  копия с явно сохранённым путём, `publicReader: true`, `browserProvider: "dsh"`
  и явный выбор `pyaterochka`. В Docker команды нет. Введите 2–12 цифр без
  начального нуля и без вложений, затем подтвердите **Read once**. Ввод не
  записывается, но ответ с PLU и ценами появляется в истории сессии.
  Изолированное чтение возвращает PLU, остаток, единицу и доступные обычную,
  прежнюю или условную цену. Условная цена не гарантирует её применение.
  Локальный модуль читает карточку только по этой команде. Обычный сервер
  MCP его не получает. Для работы MCP с другим браузером отключите
  `publicReader` и явно выберите поддерживаемый вариант `browserProvider`.
  Команда не входит в аккаунт, не переключает маршрут, не обходит проверки,
  не ищет товары, не меняет корзину и не доступна модели как инструмент.
  Если исходная ссылка по PLU перенаправляет на другую страницу, карточка
  не возвращается: изолированный читатель не следует перенаправлениям.
- Для нативного пакета заявлен диапазон DSH `^0.4.0-rc.2`; это не проверка
  рабочего профиля. `/marketplace setup off` отключает сервер и сохраняет
  настройки, `setup reset` сбрасывает строку setup. Удаление пакета не
  удаляет файлы, историю, данные браузера, ключи или другие подключения.
