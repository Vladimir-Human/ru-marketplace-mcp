# Участие в проекте

Спасибо за интерес. Проект читает неофициальные эндпоинты маркетплейсов, и это
определяет, что здесь считается хорошим кодом. Заметки ниже в основном про это.

[English version below](#contributing)

## Подготовка

```bash
git clone https://github.com/Vladimir-Human/ru-marketplace-mcp.git
cd ru-marketplace-mcp
uv sync --all-packages
uv run pytest -q -m "not live and not cdp"
```

Можно поставить хуки, чтобы коммит падал сразу, а не в CI:

```bash
uv run pre-commit install
```

## Перед открытием pull request

```bash
uv lock --check
uv run ruff check . && uv run ruff format --check .
uv run mypy
uv run mypy --platform win32
uv run pytest -q -m "not live and not cdp"
uv run python scripts/check_no_print.py
uv run python scripts/gen_tools_doc.py --check
uv run python scripts/check_provenance.py
uv run python scripts/check_versions.py
uv run python scripts/check_lock_revision.py
uv run python scripts/check_arch.py
uv run python scripts/grace_index.py --check
uv run python scripts/mcp_wire.py compare-mcp decision-mcp marketplace-mcp \
  --baseline work/performance/wire-baseline.json --max-token-regression-percent 10
```

Гейт следит за двумя величинами: `wire_tokens` — весь `tools/list`, как его
несёт провод, — и `model_tokens`, то есть то, что запрос к провайдеру реально
отдаёт модели (`name`, `description`, `input_schema`); `outputSchema` и
аннотации остаются в клиенте, поэтому рост описания за счёт сжатия схемы
вывода гейт больше не пропускает.

Перелокить `uv.lock` нужно uv не старше 0.13.6:
`uvx --from uv==0.13.6 uv lock`. Старый uv (0.11.x) пишет в лок-файл
`revision = 3`, а образы собираются на uv 0.13.6 — такой лок-файл не тот, из
которого собираются образы. `scripts/check_lock_revision.py` ловит это в CI.

Версию релиза поднимает `uv run python scripts/bump_version.py NEW`: он меняет
все объявления из общей таблицы `scripts/version_sites.py` — ровно те, которые
потом проверяет `check_versions.py`, — и сразу запускает эту проверку.
`--dry-run` печатает `файл:строка старое -> новое` и ничего не пишет.

### CHANGELOG fragment

Если PR меняет `packages/`, добавь `changes/<номер PR>.md`: готовый Markdown для
CHANGELOG под заголовками `### Added/Changed/Deprecated/Removed/Fixed/Security`,
русский пункт, затем английский. Можно несколько разделов; в каждом нужен хотя бы
один пункт. PR от Dependabot освобождены; для изменений без заметки (в том числе
только переноса файлов) используй метку `no-changelog`. Пример `changes/230.md`:

```markdown
### Fixed
- Исправлено чтение карточки (#230).
- Fixed product card reading (#230).
```

CI прогоняет то же самое на Ubuntu, Windows и macOS против Python 3.12 и 3.13; 3.14 (все три ОС) и 3.15 (Ubuntu, Windows) идут без блокировки слияния.

**Кросс-платформенный прогон mypy обязателен, если трогаешь платформозависимый
код.** На Linux mypy считает `os.killpg`, `os.getpgid` и `signal.SIGKILL`
существующими, поэтому ссылка, ломающая Windows, проходит ревью незаметно. Доставай
POSIX-функции через `getattr` и держи ветку платформы за подменяемой прослойкой,
чтобы тесты могли её проверить с любой ОС.

## Что важно в этой кодовой базе

**Никогда не выдумывать значение.** Отсутствующая цена — это `None`, не `0`. Ноль
вывел бы снятый с продажи товар в самые дешёвые: это худший класс баги в
ценовом инструменте. Используй `coerce_price` и `coerce_int` из
`mcp_core.resilience`, они возвращают `None` на неоднозначном вводе вместо догадки.

**Падать громко, а не правдоподобно.** Когда формат перестаёт совпадать, бросай
`parser_drift`. Уверенно неверный ответ хуже ошибки, потому что ошибку видно.

**Различать «отказали» и «поменяли».** `transport_down` значит, что нас
заблокировали. `parser_drift` — что данные изменили форму. Лечится это совершенно
по-разному, поэтому путать их нельзя.

**Никогда не писать в stdout.** Stdio-сервер MCP владеет stdout: случайный `print()`
ломает поток JSON-RPC, и на стороне клиента это выглядит загадочной ошибкой разбора.
Диагностика идёт через `log_event` (stderr) или методы `Context` из FastMCP.
Проверяется скриптом `scripts/check_no_print.py`.

**Проверять форму входных данных.** Значения, попадающие в путь URL или в выражение
фильтра, проверяются строгим шаблоном (только цифры, только слаг), а не
экранируются. Особенно это важно для CDP-уровня, который работает внутри
авторизованной сессии браузера.

**Писать описания полей для того, кто API не видел.** Их читает языковая модель,
решая, подходит ли инструмент под вопрос. Объясняй смысл, а не пересказывай имя.

**Если возможности нет в источнике, не делать инструмент, который её изображает.**
Разбор случая с поиском Детского мира — в [docs/ANTI_BOT.md](docs/ANTI_BOT.md).

## Тесты

Каждый тест должен работать без сети. Подменяй слой запросов и проверяй тот
контракт, который видит агент: код ошибки, предупреждение, значения полей.

Для источников с HTML и SSR сохраняй настоящую страницу и обрезай её, а не выдумывай
разметку: тогда изменение структуры на стороне маркетплейса всё равно всплывёт.
Тесты, которым нужна сеть, помечай `@pytest.mark.live`, а браузерные —
`@pytest.mark.cdp`. CI исключает и те, и другие.

## GRACE

GRACE (Graph-RAG Anchored Code Engineering) связывает требования
(`.grace/context/requirements.xml`), граф модулей и потоков
(`.grace/graph/index.xml`) и карту проверок (`.grace/verification/index.xml`).
Контракты и карты функций находятся в комментариях рядом с кодом.
Меняешь поведение → обнови контракт, граф и карту проверок в том же изменении.

## Сообщения о сломанном эндпоинте

Эндпоинты ломаются, это ожидаемо и не значит, что отчёт плохой. Пожалуйста, приложи:

1. Коннектор и инструмент.
2. Вывод соответствующего `*_selfcheck`. Он отличает дрейф формата от блокировки.
3. Откуда идёшь: обычное подключение, датацентр или VPN. Обычно это решающий
   фактор.
4. JSON ошибки, вычистив личные данные, если они там есть.

Вердикт `inconclusive` от selfcheck обычно означает гео-блокировку, а не баг в коде.
Что делает каждый источник и откуда — в [docs/ANTI_BOT.md](docs/ANTI_BOT.md).

## Добавление маркетплейса

Читай [docs/ADDING_A_SOURCE.md](docs/ADDING_A_SOURCE.md). Сначала прощупай источник и
принеси результаты в issue до написания кода: примерно треть кандидатов оказывается
нереализуемой, и лучше узнать это заранее.

## Что в область проекта входит, а что нет

Входит: чтение публичных данных каталога, опциональный read-only слой официальных
API строго из runtime `os.environ` ([docs/OFFICIAL_APIS.md](docs/OFFICIAL_APIS.md)),
работа над надёжностью, новые маркетплейсы после одобрения владельца и 5-шаговой
пробы, улучшение документации и навыков агентов.

Не входит: хранение учётных данных или чтение секретов из `.env`/диска; операции
записи (оформление заказов, смена цен, публикация отзывов); сервисы обхода капчи;
массовый парсинг быстрее встроенных ограничений вежливости.

---

# Contributing

Thanks for considering a contribution. This project reads unofficial marketplace
endpoints, which shapes what "good" looks like here. The notes below are mostly about
that.

## Setup

```bash
git clone https://github.com/Vladimir-Human/ru-marketplace-mcp.git
cd ru-marketplace-mcp
uv sync --all-packages
uv run pytest -q -m "not live and not cdp"
```

Optionally install the hooks so a commit fails fast rather than in CI:

```bash
uv run pre-commit install
```

## Before you open a PR

```bash
uv lock --check
uv run ruff check . && uv run ruff format --check .
uv run mypy
uv run mypy --platform win32
uv run pytest -q -m "not live and not cdp"
uv run python scripts/check_no_print.py
uv run python scripts/gen_tools_doc.py --check
uv run python scripts/check_provenance.py
uv run python scripts/check_versions.py
uv run python scripts/check_lock_revision.py
uv run python scripts/check_arch.py
uv run python scripts/grace_index.py --check
uv run python scripts/mcp_wire.py compare-mcp decision-mcp marketplace-mcp \
  --baseline work/performance/wire-baseline.json --max-token-regression-percent 10
```

The gate watches two measures: `wire_tokens`, the whole `tools/list` as the wire
carries it, and `model_tokens`, what a provider request actually sends the model
(`name`, `description`, `input_schema`); `outputSchema` and annotations stay in
the client, so a description growing behind a shrinking output schema no longer
passes.

Relocking `uv.lock` needs uv 0.13.6 or newer:
`uvx --from uv==0.13.6 uv lock`. An older uv (0.11.x) writes `revision = 3`
into the lockfile, while the images build with uv 0.13.6 — so the committed
lockfile would not be the one the images are built from.
`scripts/check_lock_revision.py` catches that in CI.

Bump a release version with `uv run python scripts/bump_version.py NEW`. It
rewrites every declaration from the one table in `scripts/version_sites.py` —
exactly the set `check_versions.py` checks — and then runs that check.
`--dry-run` prints `file:line old -> new` and writes nothing.

### CHANGELOG fragment

If a PR changes `packages/`, add `changes/<PR number>.md`: release-ready Markdown
under `### Added/Changed/Deprecated/Removed/Fixed/Security` headings, with a Russian
bullet followed by its English bullet. Multiple sections are allowed; each needs
at least one bullet. Dependabot PRs are exempt; use the `no-changelog` label for
changes without an entry (including move-only PRs). Example `changes/230.md`:

```markdown
### Fixed
- Исправлено чтение карточки (#230).
- Fixed product card reading (#230).
```

CI runs the tests on Ubuntu, Windows and macOS against Python 3.12 and 3.13 (plus 3.14 on all three and 3.15 on
Ubuntu and Windows, non-blocking); lint,
types and the no-print and version checks run once, on Ubuntu — mypy covers the other
platforms through `--platform`, not by running there.

**Run the cross-platform mypy pass if you touch anything platform-specific.** On
Linux, mypy resolves `os.killpg`, `os.getpgid` and `signal.SIGKILL` as present, so a
Windows-breaking reference passes review invisibly. Reach POSIX-only names through
`getattr`, and keep the platform branch behind a patchable seam so tests can exercise
it from any host.

## What this codebase cares about

**Never fabricate a value.** A missing price is `None`, never `0`. A zero would rank
a delisted item as the cheapest option, the single most damaging bug class in a price
tool. Use `coerce_price`/`coerce_int` from `mcp_core.resilience`; they return `None`
on ambiguous input rather than guessing.

**Fail loudly, not plausibly.** When a payload stops matching, raise `parser_drift`.
A confident wrong answer is worse than an error, because an error is diagnosable.

**Distinguish "refused" from "changed".** `transport_down` means we were blocked;
`parser_drift` means the data changed shape. They need completely different fixes, so
conflating them sends the reader down the wrong path.

**Never write to stdout.** A stdio MCP server owns stdout: a stray `print()` corrupts
the JSON-RPC stream and surfaces as a baffling client-side parse error. Use
`log_event` (stderr) or the FastMCP `Context` methods. Enforced by
`scripts/check_no_print.py`.

**Validate inputs by shape.** Values reaching URL paths or filter expressions are
checked against a strict pattern (digits, slug) rather than escaped. This matters
especially for the CDP tier, which runs inside an authenticated browser session.

**Write field descriptions for someone who cannot see the API.** They are what an LLM
reads when deciding whether a tool fits the question. Explain semantics, not names.

**If a capability does not exist upstream, do not ship a tool that pretends it
does.** See the Detsky Mir search case in [docs/ANTI_BOT.md](docs/ANTI_BOT.md).

## Tests

Every test must run offline. Monkeypatch the fetch layer; assert the contract an
agent sees, meaning error codes, warnings and field values.

For HTML/SSR sources, capture a real page and trim it rather than inventing markup,
so upstream structural changes still surface. Mark network tests
`@pytest.mark.live` and browser tests `@pytest.mark.cdp`; CI excludes both.

## GRACE

GRACE (Graph-RAG Anchored Code Engineering) connects requirements
(`.grace/context/requirements.xml`), the module and data-flow graph
(`.grace/graph/index.xml`), and the verification map (`.grace/verification/index.xml`).
Contracts and function maps live in comments next to the code.
Changing behaviour → update the contract, graph and verification in the same change.

## Reporting a broken endpoint

Upstream endpoints break; that is expected, not a defect in your report. Please
include:

1. The connector and tool.
2. Output of the relevant `*_selfcheck` (it distinguishes drift from a block).
3. Whether you are on a standard connection, a datacenter IP, or a VPN. This is
   usually the deciding factor.
4. The error JSON, redacted if it contains anything personal.

`inconclusive` from a selfcheck usually means geo blocking rather than a code bug.
[docs/ANTI_BOT.md](docs/ANTI_BOT.md) covers what each source does from where.

## Adding a marketplace

See [docs/ADDING_A_SOURCE.md](docs/ADDING_A_SOURCE.md). Probe the source first and
share the findings in the issue before writing code; roughly a third of candidates
turn out to be infeasible, and that is worth knowing early.

## Scope

In scope: read-only public catalog data, opt-in read-only official APIs reading
credentials strictly from runtime `os.environ` ([docs/OFFICIAL_APIS.md](docs/OFFICIAL_APIS.md)),
reliability work, owner-approved new stores that pass the 5-question feasibility
probe, and better agent-facing documentation and skills.

Out of scope: storing credentials or loading secrets from `.env`/disk; write
operations (placing orders, changing prices, posting reviews); captcha-solving
services; bulk scraping faster than the built-in politeness pacing.
