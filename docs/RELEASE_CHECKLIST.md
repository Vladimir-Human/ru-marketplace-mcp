# Чек-лист выпуска релиза

Порядок, по которому выходит новая версия. Он существует потому, что коннекторы
читают неофициальные эндпоинты: тест проверяет, что парсер что-то вернул, и не
проверяет, что вернулось верное. Разница между этими двумя вещами и есть
содержание релизной проверки.

Английская версия — ниже.

---

## Критерии go / no-go

Не выпускать по ощущению «вроде работает». Только по списку.

**Go** — всё сразу:

- офлайн-гейт зелёный, покрытие выше порога 80;
- `e2e_stdio_check.py` даёт 108/108 (54 консольных сервера в обоих протоколах), у всех
  серверов версия релиза;
- `python scripts/live_check.py doctor` вернул `0` либо `2` с объяснением по
  каждому непроверенному источнику. Отказ по бюджету ничего не говорит
  о доступности сайта. Код `2` не заменяет [условия выпуска](../AGENTS.md#releases);
- по каждому источнику, который ответил, сверка глазами сошлась по цене и
  наличию;
- юани Taobao не выиграли рублёвое ранжирование;
- на точном коммите для тега выполнены [проверки раздела 7](#7-ветка-pr-тег).

Отказ по бюджету doctor показывает как `inconclusive` с причиной
`budget_refused`, а не как здоровую проверку; за предел лимита запрос не уходит.
Коды doctor: `0` — здоровы все выбранные проверки, `1` — дрейф, `2` — признанный
блок или непроверенный источник, `3` — не записан status-файл, `4` — авария
самопроверки, запуска или аргументов doctor (включая неизвестный источник).
`live_check.py doctor` сохраняет эти коды; вне doctor отказ бюджета даёт `3`.
Коды `1`, `3` и `4` блокируют выпуск.

**Conditional go** — только по [правилам выпуска](../AGENTS.md#releases).
На коммите для тега сверьте матрицу с предыдущим релизом. Переход
`healthy → drift` блокирует выпуск. Пропуск по бюджету или из-за паузы
не подтверждает ни успех, ни отказ площадки.

При `refused`, `needs_human` или `inconclusive` повторите проверку один раз
после указанной площадкой паузы. При проверке доступа сначала дождитесь,
пока её пройдёт владелец: окончания паузы недостаточно.
Если изменённый источник всё ещё не отвечает штатно, выполните тот же вызов
на предыдущем теге. Если он там успешен, выпуск заблокирован. Если на обеих
версиях вызов неуспешен, при выполнении остальных условий релиз допустим.
Не упоминайте такой источник в заметках релиза. Сообщите владельцу в чате,
что не удалось проверить.

**No-go** — достаточно одного пункта:

- цена, валюта, наличие или продавец не совпали с сайтом;
- `python scripts/live_check.py doctor` вернул `1` (дрейф), `3` (не записан
  status-файл) или `4` (авария самопроверки, запуска или аргументов);
- сравнение назвало полным результат, из которого источник молча выпал;
- юаневая цена попала в рублёвое ранжирование;
- чистая установка, сборка образа или CI красные.

---

## 1. Офлайн-гейт

После установки зависимостей тесты не требуют доступа к маркетплейсам.

```powershell
uv lock --check
uv sync --frozen --all-packages
npm ci --no-audit --no-fund
uv run pytest -q -m "not live and not cdp"
uv run pytest -q scripts
uv run ruff check . ; uv run ruff format --check .
uv run mypy
uv run mypy --platform win32
uv run mypy --platform darwin
uv run python scripts/check_no_print.py
uv run python scripts/check_versions.py
uv run python scripts/gen_tools_doc.py --check
uv run python scripts/check_lock_revision.py
uv run pytest -q -m "not live and not cdp" --cov --cov-report= --cov-fail-under=80
uv run python scripts/e2e_stdio_check.py
uv run python scripts/grace_index.py --check-evidence
```

Последняя строка проверяет, что `.grace/evidence/latest.json` записан командой
`uv run python scripts/grace_index.py --evidence` на этом же дереве и все гейты в нём прошли.

Порог покрытия — 80: ровно это значение требует гейт (`--cov-fail-under=80`),
и `scripts/check_coverage_floor.py` читает его оттуда, а не из текста.

Перелокить `uv.lock` нужно uv не ниже 0.13.6 (`uvx --from uv==0.13.6 uv lock`):
старый uv пишет в лок-файл `revision = 3`, и образы собираются из другого
лок-файла. Проверка `scripts/check_lock_revision.py` стоит в CI.

При замедлении используйте `--durations=10`: время зависит от машины и запуска
DOM-процессов. Случайные обращения к живому пейсеру или Chrome нужно исключить
по результатам измерения, а не по общей длительности прогона.

Часть тестов исполняет настоящий JS-экстрактор по снятой разметке и требует Node
с jsdom. Без него эта половина скипается, и покрытие экстракторов теряется:

```powershell
npm ci --no-audit --no-fund
```

## 2. Консистентность версий

Одна версия живёт в 287 местах: 55 `pyproject.toml`,
54 `__version__`, 53 `SERVER_VERSION`, 53 пина
`mcp-core==` в `pyproject.toml` коннекторов, `server.json`, версия PyPI в `server.json`, OCI identifier, `dsh/package.json`, `dsh-native/package.json`,
5 манифестов плагинов, 59 тегов образа в `docker-compose.yml`, `docs/DEPLOYMENT.md`, `dsh/README.md` и `llms-install.md` и 3 пина
релиза в `docs/DEPLOYMENT.md`. Вручную такое не
сверяется — при подготовке 1.2.1 тринадцать `__version__` остались на прошлой
версии и никто этого не заметил. Поэтому сверяет скрипт, он входит в гейт:

```powershell
uv run python scripts/check_versions.py v1.2.1
```

Корневой `pyproject.toml` — эталон, аргумент необязателен и нужен, только чтобы
поймать случай «подняли везде, но не туда, куда собирались». Сверх того
`e2e_stdio_check.py` показывает версию каждого сервера уже по живому
JSON-RPC — это единственное место, где число приходит из запущенного кода, а не
из текста файла.

## 3. Живая проверка с машины оператора

21 источник (18 CDP-only и 3 гибридных HTTP → CDP, плюс WB DOM fallback) зависит
от домашнего адреса и/или Chrome CDP, поэтому CI их не проверяет.
Это единственное место, где они проверяются вообще.

Живые проверки проводите только на машине владельца с его Chrome через
`scripts/live_check.py`. Задайте `CHROME_CHALLENGE_HANDOFF_S=0`. Перед каждым
вызовом проверьте общий журнал `.live-budget.json` командой
`python scripts/live_check.py ledger`. Если ожидаемый расход превысит
36 запросов за прогон или 7 на одну площадку, перенесите вызов на следующий
прогон. Жёсткие пределы — 40 и 8 соответственно, пауза между запросами
к одной площадке — не меньше 3 секунд.
Для карточки Яндекс Еды планируйте не меньше двух запросов: переход на
страницу и загрузку данных. Снимок требует отдельного перехода. Ответ из
кэша не уменьшает оценку следующей карточки.

Не сбрасывайте бюджет ради повторной попытки. Перед отдельным прогоном
убедитесь, что все проверки завершились: отсутствие блокировки этого не
гарантирует. После последней операции выждите не меньше 3 секунд или дольше,
если этого требует `LIVE_BUDGET_GAP_S`. Команда `python scripts/live_check.py reset`
отсчитывает интервал от самого позднего времени запроса в журнале и сохраняет
его копию в `.live-budget-<время>.json`, не перезаписывая существующий архив.
Если площадка ответила ошибкой
с `retry_after_s`, запросы к ней не уходят до конца этой паузы, и `reset` её не
снимает: пауза хранится в `.live-budget-pauses.json`, а `matrix` записывает
такой источник как `retry_after_skipped`.

`python scripts/live_check.py matrix` проверяет список по фиксированному
запросу и первую карточку из него. Сверьте фактический охват по всем
прогонам: успешный код выхода не гарантирует, что все карточки проверены.
Сводку передайте владельцу в чате, не публикуйте таблицу проверок.

Перед новой волной `matrix` убедитесь, что рабочая копия чиста. До выбора
источников и после проверок скрипт сверяет полный идентификатор коммита,
состояние Git и признаки изменения отслеживаемых файлов. Если они менялись
или сверка недоступна, текущая и последующие строки сохраняют наблюдения
и расход запросов, но получают `commit: null` и не подтверждают выпуск.
Восстановление файлов после прогона не меняет эти строки. Чистоту старых
запусков по короткому идентификатору установить нельзя: при сомнениях
проведите новую проверку с соблюдением пауз.

Для релизной сверки используйте отдельную офлайн-команду после всех волн
`matrix`. Запускайте её из рабочей копии точного коммита-кандидата с локальной
историей обеих версий и проверенным тегом предыдущего выпуска. Если ещё не
подготовили окружение на первом шаге, выполните `uv sync --frozen --all-packages`.
Само сравнение не устанавливает зависимости и не выходит в сеть:

```powershell
uv run --offline --frozen --no-sync python scripts/release_matrix_diff.py --previous-tag v3.0.2
```

Для патча укажите изменённые источники через `--only`. Сравнение привязано к
полным SHA тега и `HEAD`; более новые записи другого коммита не подменяют
эталон. Код `0` означает измеренный результат матрицы, не разрешение на
публикацию и не равенство цен: если у здорового рублёвого кандидата записано
расхождение цены выдачи и карточки (`listing_card_delta`), скрипт печатает
`note; recorded RUB prices differ for the same item; reconcile displayed prices
before release` и всё равно возвращает `0` — сверьте цены глазами до выпуска.
Код `1` означает подтверждённый переход `healthy → drift`, `2` —
недостаточные либо неоднозначные данные, `4` — ошибка ввода, привязки или окружения.
При `needs_human`, `refused` или `inconclusive` следуйте порядку повторной
проверки из [AGENTS.md](../AGENTS.md#releases); скрипт не повторяет запросы и
не решает за оператора, допустимы ли две неудачи.

```powershell
pwsh scripts\start_chrome_cdp.ps1     # Chrome с CDP на 127.0.0.1:9222
python scripts\live_check.py selfcheck dns
```

Маркер `cdp` сам по себе не отделяет имитацию от реального магазина.
Локальные сценарии `cdp_sim` работают без обращения к витрине. Ручная
проверка выдачи и карточки AliExpress помечена и `cdp`, и `live`. Она
проходит через `scripts/live_check.py` с общим журналом, проверкой Chrome
и `CHROME_CHALLENGE_HANDOFF_S=0`. До выдачи в плане должно оставаться
место для четырёх запросов (включая возможный повтор пустой выдачи),
перед карточкой повторно проверяются пауза и запас на два перехода.
Это не заменяет `*_selfcheck` и ручную сверку цены.

По каждому источнику — его `*_selfcheck`. Трактовка ответа:

| Ответ | Что означает | Что делать |
|---|---|---|
| `success` | транспорт ответил, конверт разобран | идти дальше, но это ещё не правда данных |
| `drift_detected` | страница пришла, парсер не понял | чинить селекторы, это единственный случай для правки кода |
| `inconclusive` | не дали проверить: IP, капча, сессия | пометить источник непроверенным, в PASS не превращать |

Для разбора `drift_detected` есть `scripts/diagnose_drift.py`: он отвечает, в
каком из трёх состояний страница, и не даёт чинить селекторы вслепую.

## 4. Сверка глазами — то, что отличает данные от правды

Успешный `selfcheck` доказывает, что транспорт ответил, а не что цифра верна. У
DNS был ровно такой случай: после правки регулярки id `selfcheck` позеленел, а
название и цена у каждого товара остались пустыми.

По каждому источнику, который ответил, взять **два-три товара** и открыть их на
сайте в обычном браузере рядом. Сравнить:

- **цену** — ту, что видит незалогиненный покупатель, без карты площадки и без
  подписки. Если инструмент отдаёт цену по карте как обычную, это блокер: в
  `compare_prices` она обойдёт честные цены конкурентов;
- **наличие** — товар в наличии на сайте должен приходить с `in_stock: true`, а
  не с `false` из-за неразобранного количества;
- **продавца** — для Авито и Wildberries это отдельный сигнал доверия, и
  подставленное не то имя хуже пустого;
- **валюту Taobao** — юани в `price_native`, а `price_rub` обязан остаться
  `null`.

Расхождение по цене или наличию блокирует выпуск. Пометка
«не проверено» не заменяет исправление и повторную сверку.

Для сверки валют выберите запрос с рублёвыми предложениями и товарами
Taobao. Проверьте доступ и бюджет обеих площадок. Флаг `--offline` относится
только к uv: сама команда обращается к площадкам. Пример:

```powershell
uv run --offline --frozen --no-sync python scripts/live_check.py call compare_connector.server compare_prices '{"query":"iphone 15","sources":["wildberries","taobao"],"per_source_limit":5}'
```

Если одна из площадок не ответила или в выдаче нет обеих валют, сверка
не состоялась. Юаневая строка не должна попасть в `cheapest`, а в
`warnings` должна быть строка `foreign_currency`. Если юани выиграли —
это P0, релиз останавливается.

## 5. Что не должно попасть в коммит

```powershell
git status --short
```

В индексе не должно быть: `.venv`, `__pycache__`, `.ruff_cache`, `.mypy_cache`,
`.coverage`, `doctor-status.json`, `.python-version`, архивов `*.zip` и профиля
Chrome. `doctor-status.json` — снимок одного прогона с одной машины: приложенный
к релизу, он однажды уже вступил в противоречие с текстом отчёта.

## 6. Заметки релиза

Запустить `python scripts/build_changelog.py --version <new>`: скрипт собирает
фрагменты `changes/<PR>.md` и ручной текст `[Unreleased]` под версией релиза и
удаляет собранные фрагменты. `--dry-run` печатает раздел и ничего не меняет.

Написать `docs/releases/RELEASE_NOTES_<тег>.md` — например `RELEASE_NOTES_v1.3.0.md`. Workflow
релиза берёт файл с этим именем; если его нет, релиз выйдет с короткой
заглушкой.

В заметках только изменения, заметные пользователю. Какие источники сверены с
живыми страницами и какие не прошли, в заметки не пишется: это уходит владельцу
в отчёте (решение владельца 2026-12-03). Каждое утверждение заметок всё равно
подтверждается вызовом публичного инструмента на этом источнике.

## 7. Ветка, PR, тег

Прямой пуш в `main` не используется. До записи GRACE добавьте в индекс
только выпускные изменения, включая новые заметки. Сверьте состав индекса
и остановитесь при ошибке любого шага.

```powershell
git checkout -b release/vX.Y.Z
git add -u
git add docs/releases/RELEASE_NOTES_vX.Y.Z.md
git diff --cached --stat
uv run python scripts/grace_index.py --evidence
git add .grace/evidence/latest.json
uv run python scripts/grace_index.py --check-evidence
git commit
git push -u origin release/vX.Y.Z
gh pr create --base main --head release/vX.Y.Z --body-file docs/releases/RELEASE_NOTES_vX.Y.Z.md
gh pr edit --add-label no-changelog
```

Метка `no-changelog` нужна релизному PR: он меняет `packages/` и удаляет
фрагменты, которые только что собрал в `CHANGELOG.md`, поэтому проверка
фрагмента без метки падает.

Мерж только после ревью и полностью зелёного CI релизного PR. После
squash сверьте SHA `main` с коммитом слияния релизного PR. Запустите
`Image check`: он собирает оба образа и проверяет stdio-образ в MCP-сессии.

```powershell
gh pr merge --squash --delete-branch
git checkout main
git pull --ff-only origin main
$releaseSha = git rev-parse HEAD
gh workflow run image-check.yml --ref main
uv run python scripts/grace_index.py --check-evidence
```

До тега убедитесь, что дерево совпало с проверенным деревом PR, а CI
на `main` и `Image check` успешно завершились именно на `$releaseSha`.
На том же SHA проведите полную матрицу (для патча — только по изменённым
источникам) и сверку по разделам 3–4. Проверьте версию после
`scripts/bump_version.py`, отсутствие этой версии на PyPI и остальные
[условия выпуска](../AGENTS.md#releases). Если коммит изменился,
проверки прежнего SHA не засчитываются. Только затем поставьте тег:

```powershell
git tag -a vX.Y.Z $releaseSha -m "vX.Y.Z"
git push origin vX.Y.Z
```

Пуш тега запускает release workflow: он собирает 108 артефактов (54 wheel и 54
sdist) плюс бандл MCPB и прикладывает их к релизу.
Отдельное дополнение DSH соберите из той же чистой копии тега в пустой каталог:
`uv run --frozen python scripts/pack_dsh_native.py --out dist/native`. Скрипт проверяет
версию, состав и точки входа архива. Когда GitHub Release готов, добавьте в него только
проверенный `ru-marketplace-mcp-dsh-native-X.Y.Z.tgz` без замены других файлов.
Сверьте имя и контрольную сумму загруженного архива с локальным.

## PyPI (maintainer)

Одноразовая настройка pending publisher, окружения и переключателя описана в
[DEPLOYMENT.md — PyPI (maintainer)](DEPLOYMENT.md#pypi-maintainer): это единственный
список точных полей для владельца. Владелец выполнил её 2026-10-31, и теперь каждый
тег `v*` публикует бандл; без настройки (например, в форке) job пропускается.
Токен API не нужен. Публикуется только дополнительный бандл, а не 54 workspace-пакета.

Перед выпуском проверьте:

- `scripts/build_pypi_bundle.py --print-pyproject` показывает метаданные из
  манифестов; обычный запуск собирает один wheel и один sdist в `dist/pypi/`;
- новый CI job **PyPI bundle installs** зелёный: чистый pip-venv запускает оба
  CLI help и stdio-проверку установленных консольных команд;
- wheel `METADATA` содержит версию выбранного `v*` тега; ручной
  `workflow_dispatch` тоже запускайте на теге, не на ветке;
- конфиг из uv tool использует пин релиза, обновляемый через `install --write --force`.

108 артефактов существующего GitHub Release workflow (54 wheel и 54 sdist) остаются как прежде.

## 8. Проверка после публикации

Установить релиз с нуля, как это сделает посторонний человек:

```powershell
git clone --depth 1 --branch vX.Y.Z https://github.com/Vladimir-Human/ru-marketplace-mcp fresh
cd fresh
uv sync --all-packages
uv run python scripts/e2e_stdio_check.py
```

Проверить страницу релиза глазами: на месте заметки о пользовательских
изменениях без отчёта о живых проверках, приложены 108 пакетных файлов
(54 wheel и 54 sdist) плюс `.mcpb`.

Проверить PyPI: на https://pypi.org/project/ru-marketplace-mcp/ видна версия X.Y.Z
с одним wheel и одним sdist, а пакет запускается без checkout:

```console
uvx ru-marketplace-mcp@X.Y.Z setup --dry-run
```

Команда печатает запись с `ru-marketplace-mcp==X.Y.Z` и ничего не пишет.

---

# Release checklist (English)

The order a new version goes out in. It exists because the connectors read
unofficial endpoints: a test proves the parser returned something, not that what
it returned is true. The gap between those two is what release verification is
for.

## Go / no-go

**Go** — all at once: the offline gate is green and above the 80% coverage
floor; `e2e_stdio_check.py` reports 108/108 (54 stdio scripts in both protocols) at
the release version; `python scripts/live_check.py doctor` returns `0`, or `2`
with a clear account of every unverified source; every source that answered
was compared by eye on price and availability; Taobao's yuan did not win a
rouble ranking; all checks in step 7 passed on the commit to be tagged.

A budget refusal is `inconclusive` with reason `budget_refused`, not evidence
about the site. Doctor exit `2` does not replace the [release rules](../AGENTS.md#releases).

**Conditional go** — follow the [release rules](../AGENTS.md#releases).
Compare the matrix on the commit to be tagged with the previous release.
A `healthy → drift` transition blocks the release. A budget or cooldown skip
is neither a pass nor a marketplace refusal.

For `refused`, `needs_human` or `inconclusive`, rerun once after the site's
cooldown expires. A challenge also requires the owner to clear it before
any retry. If a changed source is still not healthy, make the same call on
the previous tag. If it succeeds there, block the release. If it fails on
both versions and all other gates pass, the release may proceed. Omit that
source from the release notes and tell the owner in chat what could not
be verified.

**No-go** — any one of: price, currency, availability or seller disagreed with
the site; `python scripts/live_check.py doctor` returned `1` (drift), `3`
(status file not written) or `4` (selfcheck, startup or argument failure);
a comparison called a result complete while a source had silently dropped
out; a yuan price entered a rouble ranking; a clean install, image build
or CI is red.

## The steps

1. **Offline gate** — lock check, frozen sync, tests, ruff, mypy on the host
   plus win32 and darwin, the no-print, version-consistency and
   lock-revision checks, the 80% coverage floor, `uv run pytest -q scripts` for
   operational gate regressions, and a real stdio MCP session for all 54
   console scripts, and `scripts/grace_index.py --check-evidence` (the evidence file was
   written by `--evidence` on this exact tree, every gate passing). Install the locked DOM test dependencies with
   `npm ci --no-audit --no-fund`. Relocking `uv.lock` needs uv 0.13.6 or newer
   (`uvx --from uv==0.13.6 uv lock`): an older uv downgrades the lockfile
   revision the images build from. Use `--durations=10` to investigate slow
   tests; total runtime alone does not prove network access.
2. **Version consistency** — `scripts/check_versions.py` compares all
   287 declarations (55 `pyproject.toml`, 54 `__version__`,
   53 `SERVER_VERSION`, 53 `mcp-core==` pins, 5 plugin manifests, 59 image tags,
   3 deployment-guide release pins, `server.json`, its PyPI package version, its OCI image identifier,
   `dsh/package.json` and `dsh-native/package.json`) against the root `pyproject.toml`;
   `e2e_stdio_check.py` then reports what the running servers
   actually say.
3. **Live checks from the operator's machine** — 21 sources (18 CDP-only plus 3 hybrid HTTP → CDP, and WB DOM fallback) refuse datacenter
   addresses or need local Chrome. Run live checks only on the owner's machine,
   with the owner's Chrome, through `scripts/live_check.py`. Set
   `CHROME_CHALLENGE_HANDOFF_S=0`. Before each call check the shared
   `.live-budget.json` with `python scripts/live_check.py ledger`. If the expected
   request count would exceed 36 per run or 7 per marketplace, carry the call
   to the next run. Hard limits are 40 and 8 respectively, with at least 3 s
   between requests to one marketplace. Never reset to get a retry.
   Plan for at least two requests per Yandex Eda card: a page navigation and
   a data request. A screenshot needs its own navigation. A cache hit does
   not reduce the estimate for the next card.
   Before a separate run, confirm that all probes have finished. An unlocked
   ledger does not prove this. Wait at least 3 s after the last operation,
   or longer if `LIVE_BUDGET_GAP_S` requires it. `python scripts/live_check.py reset`
   checks the gap from the latest reservation and saves a copy of the ledger
   as `.live-budget-<time>.json` without overwriting an existing archive. A marketplace
   that answered with `retry_after_s` gets no request until that pause ends,
   across `reset` (`.live-budget-pauses.json`); `matrix` records it as
   `retry_after_skipped`. `python scripts/live_check.py matrix` checks a
   fixed-query listing and its first card. Check coverage across all runs:
   a successful exit does not prove that every card was checked. Report
   a summary to the owner in chat, not in a public status table.
   Run each `*_selfcheck`: `success` means the transport
   answered, `drift_detected` means the page arrived and the parser did not
   understand it (the only case that calls for a selector fix), `inconclusive`
   means IP, captcha or session got in the way and the source stays unverified.
   For release comparison, after recording all `matrix` waves, prepare the workspace with
   `uv sync --frozen --all-packages` if not already done at the offline gate. On the exact candidate
   checkout with both sets of local history and the verified previous release tag, run
   `uv run --offline --frozen --no-sync python scripts/release_matrix_diff.py --previous-tag v3.0.2`.
   The comparison neither installs dependencies nor uses the network. For a patch,
   use `--only` with its changed sources. This pins complete tag and candidate `HEAD` SHAs;
   newer runs on other commits cannot replace evidence. Exit `0` means a measured matrix result,
   not clearance to publish or proof of price equality: if a healthy RUB candidate carries a
   recorded `listing_card_delta`, the script prints `note; recorded RUB prices differ for the same item; reconcile displayed prices before release`
   while still exiting `0` — reconcile displayed prices by eye before release. Exit `1` is confirmed
   `healthy → drift`, `2` is pending evidence, and `4` is invalid input, provenance or environment setup. For `needs_human`, `refused` or `inconclusive`,
   follow [AGENTS.md](../AGENTS.md#releases). The script never retries or approves a both-failed exception.
4. **Compare by eye** — a passing selfcheck is not proof the number is right.
   DNS once went green while every title and price came back empty. Take two or
   three products per source and read the site next to the tool: the price an
   anonymous buyer sees, availability, seller, and Taobao's currency
   (`price_native` in yuan, `price_rub` null). For the comparison in the
   Russian example above, both marketplaces must answer and both currencies
   must be present. Otherwise the currency check is incomplete. The
   `--offline` flag applies to uv, not the live marketplace calls.
5. **Keep the commit clean** — no `.venv`, caches, `.coverage`,
   `doctor-status.json`, `.python-version`, `*.zip` or Chrome profile.
6. Run `python scripts/build_changelog.py --version <new>` to fold `changes/<PR>.md`
   and hand-written `[Unreleased]` text into the release section and delete the
   folded fragments (`--dry-run` only prints the section).
   **Write `docs/releases/RELEASE_NOTES_<tag>.md`** with user-visible changes only.
   Which sources were checked live and which failed goes to the owner's report,
   not into the notes (owner, 2026-12-03); every claim in the notes is still
   backed by a public-tool call on that source.
7. **Branch, PR, green CI, squash merge, tag.** Label the release PR
   `no-changelog`: it changes `packages/` and deletes the fragments it has just
   folded into `CHANGELOG.md`, so the fragment check fails without the label.
   Stage the new release notes with the other release changes before running
   `uv run python scripts/grace_index.py --evidence`. Include the resulting
   evidence in the PR. After the reviewed PR passes the full CI and is
   squash-merged, verify that the tree matches and rerun
   `uv run python scripts/grace_index.py --check-evidence`. Require successful
   `main` CI and `Image check` runs on the exact commit to be tagged.
   Run the full matrix on that commit (changed sources only for a patch)
   and complete steps 3–4. Verify the version after `scripts/bump_version.py`,
   confirm it is not on PyPI yet and check the other
   [release rules](../AGENTS.md#releases). Tag only the verified SHA.
   The tag push builds and attaches 108 package artifacts (54 wheels and 54
   sdists) plus the `.mcpb` bundle.
   In a clean checkout of the same tag, run `uv run --frozen python scripts/pack_dsh_native.py --out dist/native`
   with an empty output directory. This verifies the version, contents and exports. After the release workflow succeeds,
   upload only that verified `ru-marketplace-mcp-dsh-native-X.Y.Z.tgz` to the same release without replacing any assets.
   Compare the uploaded name and digest to the local file.
8. **Verify after publishing** — clone the tag fresh, sync, and run
   `e2e_stdio_check.py`, then read the release page. Check that
   https://pypi.org/project/ru-marketplace-mcp/ lists X.Y.Z with one wheel and one
   sdist, and that `uvx ru-marketplace-mcp@X.Y.Z setup --dry-run` prints an entry
   pinned to `ru-marketplace-mcp==X.Y.Z` and writes nothing.

## PyPI (maintainer, English)

Follow the single owner-registration checklist in
[DEPLOYMENT.md — PyPI (maintainer)](DEPLOYMENT.md#pypi-maintainer). The owner
completed it on 2026-10-31, so every `v*` tag now publishes the bundle; without it
(in a fork, say) the publish job is skipped. No API token is used. Only the additional
bundle goes to PyPI, not the 54 workspace distribution names. Check the generated
metadata and both local artifacts, the **PyPI bundle installs** CI job, and the
wheel `METADATA` version against the selected `v*` tag (also for manual dispatch).
The existing 108 GitHub Release artifacts and Docker builds stay unchanged;
uv-tool client entries pin a release and refresh it with `install --write --force`.
