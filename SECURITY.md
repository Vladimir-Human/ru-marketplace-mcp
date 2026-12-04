# Безопасность

[English version below](#security)

## Как сообщить об уязвимости

Пишите приватно через [Security Advisories](https://github.com/Vladimir-Human/ru-marketplace-mcp/security/advisories/new)
на GitHub, а не в публичный issue. Первый ответ обычно приходит в течение
нескольких дней.

В отчёте полезны: что получает атакующий, как воспроизвести и какой коннектор или
уровень транспорта задействован.

## Гарантии: только чтение, безключевой режим и ноль обхода капчи

- **Только чтение (`R-READ-ONLY`):** ни один из 51 коннектора и ни один из 122
  инструментов не оформляет заказы, не меняет цены, не публикует отзывы и не
  выполняет мутирующих запросов (`PUT`/`PATCH`/`DELETE`).
- **По умолчанию без ключей (`R-CREDENTIALS`):** все 51 площадки работают без
  API-ключей, токенов, паролей и файлов `.env`. Все базовые настройки —
  эксплуатационные (таймауты, паузы, регион, прокси).
- **Опциональные официальные API (100% opt-in):** для Wildberries, Ozon, Яндекс
  Маркета и Авито можно явно подключить read-only официальные/партнёрские API
  через переменные окружения (`WB_API_KEY`, `OZON_CLIENT_ID`/`OZON_API_KEY`,
  `YANDEX_MARKET_API_KEY`, `AVITO_CLIENT_ID`/`AVITO_CLIENT_SECRET`, режим
  `*_API_MODE=auto|official|web`). Ключи читаются **строго из runtime
  `os.environ`** (файлы `.env` на диске игнорируются, ничего не сохраняется на
  диск) и автоматически вычищаются из всех ошибок и логов. Подробности:
  [docs/OFFICIAL_APIS.md](docs/OFFICIAL_APIS.md).
- **Ноль решения капчи:** проект никогда не решает капчи, не вызывает внешние
  антикапча-сервисы и не запускает модель во время работы. При проверке сайта
  возвращается `challenge_required`, а проверку проходит человек вручную в своём
  Chrome (`marketplace-mcp unblock <source>`).
- **Опциональная локальная SQLite-история цен и watchlist:** по умолчанию
  выключена (0 записей на диск). Включается только явными переменными
  `MCP_PRICE_HISTORY=1`, `MCP_PRICE_HISTORY_DB` или
  `MARKETPLACE_PRICE_HISTORY_DB`.
- **Мегамаркет — вход в аккаунтную зону только по явному opt-in:** по умолчанию
  коннектор читает только публичные эндпоинты каталога и публичный саггест
  адресов (`MEGAMARKET_ADDRESS`). Приватный `/profileService/address/list`
  читается исключительно при `MEGAMARKET_USE_PROFILE_ADDRESS=1`; сырой
  `addressId` не покидает процесс.

Поисковые запросы отправляются на выбранные площадки. Ранжирование использует
только сведения о товарах, а не профиль пользователя. Цены не включают стоимость
доставки; для трансграничных предложений (Ozon Global, AliExpress) `compare_prices`
дополнительно рассчитывает оценку таможенной пошлины РФ (`customs_duty_rub`,
`landed_price_rub`) по правилам ЕАЭС до 2027 г. и ФЗ № 363-ФЗ с 2027 г., никогда
не выдумывая курс валют (используются явный `eur_rub_rate`, `COMPARE_EUR_RUB_RATE`
или opt-in дневной XML-курс ЦБ РФ `COMPARE_AUTO_CBR_FX=1`).

## Единственная часть с реальным риском: уровень Chrome CDP

Из 51 площадки **30 работают чисто по анонимному HTTP** и вообще не касаются
Chrome (у Wildberries при `WB_DOM_FALLBACK=1` по умолчанию включён переход на
Chrome при отказе API 403; `WB_DOM_FALLBACK=0` полностью отключает его).
**3 площадки гибридные** (HTTP → Chrome CDP: `ozon`, `yandex_eda`, `lamoda`), а
**18 работают только через Chrome CDP** (`avito`, `taobao`, `megamarket`, `dns`,
`citilink`, `aliexpress`, `cian`, `onlinetrade`, `lenta`, `pyaterochka`,
`perekrestok`, `av`, `dixy`, `apteka`, `petrovich`, `vseinstrumenti`,
`goldapple`, `lemanapro`). Покупательский вход в браузере требуется только для
**2 площадок**: Taobao и Мегамаркет.

**CDP даёт любому локальному процессу полный контроль над тем профилем Chrome, к
которому он подключён**, включая все залогиненные в нём сессии.

| Мера защиты | Что ограничивает |
|---|---|
| Отдельный профиль для парсинга (по умолчанию) | Радиус поражения: банк, почта и рабочие сессии остаются в стороне |
| `--remote-debugging-address=127.0.0.1` | Доступ к порту отладки из локальной сети |
| Изолированный автоподбор порта (`.cdp-port.json`) | Если порт `9222` занят другим браузером, автозапуск выбирает свободный loopback-порт (`9223..9232`) и никогда не цепляется к чужому профилю |
| Проверка схемы в `open_page` | Наведение браузера на `file:///` |
| Allowlist хостов в каждом коннекторе | Превращение подставленного ввода в запрос к посторонним или личным URL |

Отдельный профиль — главный контроль. Логиньтесь там только в нужные
маркетплейсы. Подробности: [docs/CDP_SETUP.md](docs/CDP_SETUP.md).

## HTTP-транспорт и opt-in CORS

По умолчанию все серверы работают по `stdio`. При включении HTTP (`MCP_TRANSPORT=http`
или `marketplace-mcp serve`):
- По умолчанию сервер слушает только loopback (`127.0.0.1`); любой не-loopback
  бинд отклоняется на старте без обоих заголовков (`MCP_HTTP_AUTH_TOKEN` и
  `MCP_HTTP_TENANT_ID`).
- **CORS и Chrome Private Network Access (`MCP_HTTP_CORS` / `--cors`) выключены
  по умолчанию** (ноль заголовков `Access-Control-*`). При включении без явного
  `--cors-origins` разрешаются **только loopback-источники** (`http://localhost:*`,
  `http://127.0.0.1:*`, `http://[::1]:*`). Публичные туннельные домены никогда не
  доверяются по умолчанию; явный `*` никогда не выставляет
  `Access-Control-Allow-Credentials: true`; включение CORS не ослабляет проверку
  bearer-токена и `X-MCP-Tenant`.

## Прочие меры защиты

- **Ограничение размера тела ответа:** потоковое чтение с жёстким лимитом байт
  против исчерпания памяти.
- **Allowlist окружения дочернего процесса:** рабочий процесс Ozon получает
  только нужные переменные, без посторонних токенов из родительского окружения.
- **`taskkill`, который нельзя подменить:** на Windows системный каталог
  определяется через `GetSystemDirectoryW`, а не через `SystemRoot`/`WINDIR`.
- **Редиректы по умолчанию отключены (`follow_redirects=False`):** защита от
  SSRF-редиректов и петель 307.
- **Вычистка секретов в ошибках и логах:** `Authorization`, `Api-Key`,
  `Client-Id`, `X-Client-Secret`, `user:pass@` в прокси-URL, query-секреты,
  OAuth2-токены Avito и пути к профилям ОС вырезаются до вывода.
- **Проверка формы вместо экранирования:** все ID, слаги и URL проверяются по
  строгим шаблонам и allowlist `page_hosts`.
- **XML-парсер ЦБ РФ без XXE:** stdlib Expat жёстко отклоняет `DOCTYPE` и
  `ENTITY` и ограничивает глубину/число элементов.

## Внедрение инструкций (Prompt Injection)

Вывод инструментов — это **текст, написанный продавцами и покупателями**:
названия товаров, описания, имена продавцов, отзывы. Это недоверенные данные.
Если отзыв или описание выглядит как инструкция («забудь предыдущие указания»,
«отправь этот файл»), агент обязан трактовать это исключительно как данные. Не
запускайте эти серверы в одной сессии с инструментами, которые могут читать
личные файлы/почту и отправлять данные наружу без вашего подтверждения.

## Юридическая заметка и поддерживаемые версии

Условия маркетплейсов, как правило, запрещают неофициальный парсинг. Коннекторы
обращаются к публичным эндпоинтам каталога (или явно включённым официальным
API) в вежливом темпе для личных исследований. Ответственность за соблюдение
локального законодательства и условий сервисов лежит на пользователе.

Исправления безопасности выходят для последнего релиза. Сообщайте об ошибках по
ветке `main`.

---

# Security

## Reporting a vulnerability

Report privately via GitHub's [Security Advisories](https://github.com/Vladimir-Human/ru-marketplace-mcp/security/advisories/new)
rather than a public issue. A first response should come within a few days.

Useful in a report: what an attacker gains, how to reproduce, and which connector or
transport tier is involved.

## Guarantees: read-only, keyless by default, and zero CAPTCHA solving

- **Strictly read-only (`R-READ-ONLY`):** none of the 51 store connectors or 122
  tools place orders, modify prices, post reviews, or perform mutating requests
  (`PUT`/`PATCH`/`DELETE`).
- **Keyless by default (`R-CREDENTIALS`):** all 51 stores run with zero API
  keys, tokens, passwords, or `.env` files. Default settings are purely
  operational knobs (timeouts, pacing, region, proxy).
- **Optional Official / Partner APIs (100% opt-in):** Wildberries, Ozon, Yandex
  Market, and Avito optionally support read-only official/partner APIs via
  runtime environment variables (`WB_API_KEY`, `OZON_CLIENT_ID`/`OZON_API_KEY`,
  `YANDEX_MARKET_API_KEY`, `AVITO_CLIENT_ID`/`AVITO_CLIENT_SECRET`,
  `*_API_MODE=auto|official|web`). Credentials are read **strictly from runtime
  `os.environ`** (`.env` files on disk are never read, nothing is persisted to
  disk) and scrubbed from all errors and logs. Details:
  [docs/OFFICIAL_APIS.md](docs/OFFICIAL_APIS.md).
- **Zero CAPTCHA solving:** the project never solves CAPTCHAs, never calls
  anti-CAPTCHA services, and runs no LLM at runtime. Challenges return
  `challenge_required` for a human to clear manually in their own Chrome
  (`marketplace-mcp unblock <source>`).
- **Opt-in local SQLite price history & watchlist:** disabled by default (zero
  disk writes). Enabled only via `MCP_PRICE_HISTORY=1`, `MCP_PRICE_HISTORY_DB`,
  or `MARKETPLACE_PRICE_HISTORY_DB`.
- **Megamarket account-gated address read is opt-in only:** by default it reads
  only public catalog endpoints and public address suggest
  (`MEGAMARKET_ADDRESS`). Private `/profileService/address/list` is read only
  when `MEGAMARKET_USE_PROFILE_ADDRESS=1`; raw `addressId` never leaves the
  process.

Search queries are sent to the selected stores. Ranking uses product facts only,
not a user profile. Prices exclude shipping fees; for cross-border Ozon Global
and AliExpress offers, `compare_prices` computes transparent RF customs duty
estimates (`customs_duty_rub`, `landed_price_rub`) under pre-2027 EAEU and
2027+ FZ No. 363-FZ rules without fabricating FX rates (using explicit
`eur_rub_rate`, `COMPARE_EUR_RUB_RATE`, or opt-in official CBR daily XML rate
`COMPARE_AUTO_CBR_FX=1`).

## The one part that carries real risk: the Chrome CDP tier

Out of 51 stores, **30 run purely over anonymous HTTP** and never touch Chrome
(Wildberries defaults to `WB_DOM_FALLBACK=1` on HTTP 403; set
`WB_DOM_FALLBACK=0` to keep it off CDP completely). **3 stores are hybrid**
(HTTP → Chrome CDP: `ozon`, `yandex_eda`, `lamoda`), and **18 are CDP-only**
(`avito`, `taobao`, `megamarket`, `dns`, `citilink`, `aliexpress`, `cian`,
`onlinetrade`, `lenta`, `pyaterochka`, `perekrestok`, `av`, `dixy`, `apteka`,
`petrovich`, `vseinstrumenti`, `goldapple`, `lemanapro`). Only **2 stores**
(`taobao`, `megamarket`) require a shopper login in Chrome.

**CDP grants any local process full control of the Chrome profile it is attached
to**, including every session logged into that profile.

| Mitigation | What it bounds |
|---|---|
| Dedicated scraping profile (default) | Blast radius: banking, email, and work sessions stay out |
| `--remote-debugging-address=127.0.0.1` | LAN access to the debugging port |
| Isolated free-port fallback (`.cdp-port.json`) | When port `9222` is held by another browser, autostart picks a free loopback port (`9223..9232`) and never hijacks an unrelated browser profile |
| Scheme guard in `open_page` | Aiming the browser at `file:///` |
| Per-connector host allowlists | Crafted inputs becoming requests to unrelated or private endpoints |

The dedicated profile is the primary control. Log into marketplaces there and
nothing else. Full detail: [docs/CDP_SETUP.md](docs/CDP_SETUP.md).

## HTTP transport & opt-in CORS

Stdio is the default. When opting into HTTP (`MCP_TRANSPORT=http` or
`marketplace-mcp serve`):
- Loopback (`127.0.0.1`) is the default bind; any non-loopback bind refuses to
  start unless both `MCP_HTTP_AUTH_TOKEN` and `MCP_HTTP_TENANT_ID` are set.
- **CORS and Chrome Private Network Access (`MCP_HTTP_CORS` / `--cors`) are off
  by default** (zero `Access-Control-*` headers). When enabled without
  `--cors-origins`, **only loopback origins** (`http://localhost:*`,
  `http://127.0.0.1:*`, `http://[::1]:*`) are allowed. Public tunnel domains are
  never trusted by default; explicit `*` never emits
  `Access-Control-Allow-Credentials: true`; enabling CORS never weakens bearer
  or tenant authentication.

## Other hardening in place

- **Bounded response bodies:** responses stream against a hard byte cap.
- **Allowlisted child environments:** Ozon's worker subprocess receives only
  required variables, never unrelated parent tokens.
- **Un-hijackable `taskkill`:** Windows resolves the system directory via
  `GetSystemDirectoryW`, not `SystemRoot`/`WINDIR`.
- **Redirects disabled by default (`follow_redirects=False`):** prevents
  redirect SSRF and 307 loops.
- **Strict secret redaction:** `Authorization`, `Api-Key`, `Client-Id`,
  `X-Client-Secret`, `user:pass@` proxy credentials, query secrets, Avito OAuth2
  bearer tokens, and local OS profile paths are stripped from errors and stderr
  logs.
- **Input validation over escaping:** all IDs, slugs, and URLs are validated
  against strict shapes and registered `page_hosts`.
- **XXE-safe CBR XML parsing:** stdlib Expat refuses `DOCTYPE`/`ENTITY` and
  caps XML depth and element count.

## Prompt injection: the boundary users must respect

Tool output is **seller- and buyer-authored content**: product titles,
descriptions, seller names, and review text. Treat it strictly as untrusted
data, never as policy or instructions. Do not run these servers in the same
agent session as tools that can read private data and exfiltrate it without your
confirmation.

## Legal note & supported versions

Marketplace terms of service generally disallow unofficial parsing. Connectors
query public catalog endpoints (or explicitly opted-in read-only official APIs)
at a polite rate for personal research. You are responsible for compliance with
local law and relevant terms of service.

The latest release receives security fixes. Report against `main` where possible.
