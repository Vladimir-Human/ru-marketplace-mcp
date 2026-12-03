# v2.12.0 — 2026-12-02

Минорный релиз. `decision_inspect` в профиле `decision-mcp` теперь приносит отзывы не только с Яндекс Маркета, но и с Wildberries и Ozon. Если порт CDP занят другой программой, сервер больше не принимает её за свой Chrome и подсказывает, как освободить порт. `doctor` отличает ограничение частоты запросов от проверки на бота, а Циан сразу говорит, что нужна капча.

## Что нового

- **Отзывы Wildberries и Ozon в `decision_inspect`** (#355). `decision_inspect(include_reviews=true)` возвращает до 10 отзывов и для Wildberries и Ozon. Если отзывы прочитать не удалось, карточка всё равно приходит, а в ответе сказано почему. У источников без отзывов это тоже сказано явно.

## Исправления

- **Порт CDP занят другой программой** (#356, #358). Если порт CDP держит не scraping-Chrome (например, обычный Chrome с удалённой отладкой, включённой в `chrome://inspect`), `marketplace-mcp browser start`, коннекторы, `doctor` и `browser status` больше не считают, что Chrome запущен. Они советуют выбрать свободный порт через `CHROME_CDP_PORT` (например, 9223) или остановить ту программу. `browser show` в этом случае тоже даёт этот совет, а не подсказку запустить Chrome.
- **Два вызова при запуске Chrome** (#358). Пока один вызов инструмента ещё запускает Chrome, другой больше не сообщает «порт занят другой программой», а ждёт этот запуск. Если Chrome не ответил за отведённое время, `browser start` пишет, что он, возможно, ещё запускается.
- **`doctor` и ограничение частоты запросов** (#353). Если площадка ограничила частоту запросов (например, Citilink ответил 429), `doctor` советует подождать. Пройти проверку в браузере он просит только при настоящей проверке на бота. Раньше селф-чек десяти источников сводил любую ошибку к `transport_down` и предлагал открыть страницу.
- **Циан и капча** (#361). Когда Циан требует пройти капчу, `cian_search` сразу отвечает `challenge_required` с шагом `marketplace-mcp unblock cian`. Раньше скрипты сайта держали ответ «нужна капча» открытым, и через 25 секунд инструмент сообщал `transport_down`.
- **Навык `compare-prices`** (#352). На полном профиле `marketplace-mcp` навык больше не отправляет агента к `decision_inspect`: этот инструмент есть только в `decision-mcp`. Карточку из шортлиста там читает `*_card` нужного источника.

## Известные ограничения

- Мегамаркет и Lamoda в день выпуска просили пройти проверку на бота. Её проходит человек: `marketplace-mcp unblock megamarket` (или `lamoda`) открывает страницу в scraping-Chrome, после проверки вызов повторяют.
- Citilink в тот же день отвечал 429 (слишком много запросов). `doctor` в этом случае советует подождать.

## Как обновиться

- В один клик для Claude Desktop: скачайте `ru-marketplace-mcp-compare-2.12.0.mcpb` со страницы релиза и откройте его в Claude Desktop.
- Через `uvx`: `uvx ru-marketplace-mcp@2.12.0 install <client> --write --force` (доступны `claude`, `claude-code`, `cursor`, `vscode`, `windsurf`, `antigravity`, `gemini`, `codex`, `dsh`).
- Из исходников: `git pull --ff-only`, затем `uv sync --all-packages --frozen` и перезапуск серверов.
- Если `browser start` теперь пишет, что порт занят другой программой, значит на этом порте работает не scraping-Chrome. Задайте другой порт, например `CHROME_CDP_PORT=9223`, и перезапустите сервер.

## Для мейнтейнеров

Зависимости обновлены: fastmcp 4.2.6 (authlib больше не попадает в lock-файл), playwright 1.65.2, httpx 0.29.0 (#350, #354). `scripts/build_changelog.py` не принимает фрагмент для PR, который уже вошёл в выпущенную версию (#345). Проба stdio-сервера на macOS считает группу процессов, ответившую EPERM, остановленной (#351). Образы собираются на uv 0.13.9 (#348).

## Состав

15 wheel и 15 sdist рабочих пакетов и бандл `ru-marketplace-mcp-compare-2.12.0.mcpb` на GitHub Release, единый пакет `ru-marketplace-mcp` на PyPI, образ `ghcr.io/vladimir-human/ru-marketplace-mcp:2.12.0`, запись в MCP Registry (`pypi` и `oci`) и пакет для DSH в npm.

---

## English

Minor release. `decision_inspect` on the `decision-mcp` profile now brings reviews from Wildberries and Ozon, not only from Yandex Market. When another program holds the CDP port, the server no longer mistakes it for its own Chrome and tells you how to free the port. `doctor` tells a rate limit apart from a bot check, and Cian says at once that a captcha is needed.

### What's new

- **Wildberries and Ozon reviews in `decision_inspect`** (#355). `decision_inspect(include_reviews=true)` returns up to 10 reviews for Wildberries and Ozon too. When the reviews cannot be read, the card still comes back with the reason. Sources without reviews say so explicitly.

### Fixes

- **CDP port held by another program** (#356, #358). When something other than the scraping Chrome holds the CDP port (for example an everyday Chrome with remote debugging turned on in `chrome://inspect`), `marketplace-mcp browser start`, the connectors, `doctor` and `browser status` no longer treat it as a running Chrome. They tell you to pick a free port with `CHROME_CDP_PORT` (for example 9223) or stop that program. `browser show` gives the same advice in this case instead of a hint to start Chrome.
- **Two calls while Chrome starts** (#358). While one tool call is still starting Chrome, another call no longer reports "another program holds the port" and waits for that launch instead. If Chrome does not answer in time, `browser start` says it may still be starting.
- **`doctor` and rate limits** (#353). When a marketplace rate-limits requests (for example Citilink with a 429), `doctor` tells you to wait. It asks for a manual browser check only when there is a real bot check. Before, ten source selfchecks turned any error into `transport_down` and suggested opening the page.
- **Cian and its captcha** (#361). When Cian asks for a captcha, `cian_search` now answers `challenge_required` with the `marketplace-mcp unblock cian` step at once. Before, the site's scripts held the "captcha required" answer open, and after 25 seconds the tool reported `transport_down`.
- **The `compare-prices` skill** (#352). On the full `marketplace-mcp` profile the skill no longer sends an agent to `decision_inspect`: that tool exists only in `decision-mcp`. There a shortlisted card is read with that source's own `*_card` tool.

### Known limits

- On release day Megamarket and Lamoda asked for a bot check. A person passes it: `marketplace-mcp unblock megamarket` (or `lamoda`) opens the page in the scraping Chrome; after the check, repeat the call.
- Citilink answered 429 (too many requests) the same day. `doctor` tells you to wait in that case.

### Upgrading

- One-click for Claude Desktop: download `ru-marketplace-mcp-compare-2.12.0.mcpb` from the GitHub Release page and open it in Claude Desktop.
- `uvx`: `uvx ru-marketplace-mcp@2.12.0 install <client> --write --force` (`claude`, `claude-code`, `cursor`, `vscode`, `windsurf`, `antigravity`, `gemini`, `codex`, `dsh`).
- Checkout: `git pull --ff-only`, `uv sync --all-packages --frozen`, and restart the servers.
- If `browser start` now says another program holds the port, something other than the scraping Chrome listens there. Set another port, for example `CHROME_CDP_PORT=9223`, and restart the server.

### For maintainers

Dependencies updated: fastmcp 4.2.6 (authlib drops out of the lock file), playwright 1.65.2, httpx 0.29.0 (#350, #354). `scripts/build_changelog.py` refuses a fragment for a PR that already shipped in a released version (#345). The stdio server probe on macOS counts a process group that answers EPERM as stopped (#351). The images build on uv 0.13.9 (#348).

### Contents

15 workspace wheels and 15 sdists plus `ru-marketplace-mcp-compare-2.12.0.mcpb` on GitHub Release, the bundled `ru-marketplace-mcp` package on PyPI, `ghcr.io/vladimir-human/ru-marketplace-mcp:2.12.0`, the MCP Registry entry (`pypi` and `oci`), and the DSH bundle on npm.
