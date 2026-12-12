# v3.0.2 — 2026-12-12

Патч-релиз. Исправляет распознавание защитных проверок Ozon на HTTP 403 и JSON-ответах с CAPTCHA/antibot URL, очищает детали ошибок от сырых тел и query-параметров и обновляет зависимости.

## Что изменилось

- Ozon: ответы HTTP 403 и HTTP 200 JSON с CAPTCHA или challenge URL теперь возвращаются как `challenge_required` (с действием `marketplace-mcp unblock ozon`) вместо `transport_down` или `parser_drift`. Сохраняется автоматический переход Tier-1 HTTP → Tier-2 Chrome CDP и статус `transport_down` для пустых или обычных 403; `ozon_selfcheck` при сохраняющейся проверке возвращает `inconclusive` (`reason="challenge_required"`).
- Ozon: детали в ошибках и ответах `challenge_required` очищаются от сырого HTML/JSON-содержимого и query-параметров URL перед передачей клиенту.
- Обновлены зависимости (`playwright` 1.65.3, `pydantic-settings` 2.16.4, `hypothesis` 6.170.28) и базовые компоненты образов контейнеров (`uv` 0.13.13 и базовый образ `python:3.12-slim-trixie`).

## Как обновиться

- В один клик для Claude Desktop: скачайте `ru-marketplace-mcp-compare-3.0.2.mcpb` со страницы релиза и откройте его в Claude Desktop.
- Через `uvx`: `uvx ru-marketplace-mcp@3.0.2 install <client> --write --force` (или `uvx ru-marketplace-mcp@3.0.2 config --client <client>`; доступны `claude`, `claude-code`, `cursor`, `vscode`, `windsurf`, `antigravity`, `gemini`, `codex`, `dsh`).
- Из исходников: `git pull --ff-only`, затем `uv sync --all-packages --frozen` и перезапуск серверов.

## Состав

54 wheel и 54 sdist рабочих пакетов (108 архивов) и бандл `ru-marketplace-mcp-compare-3.0.2.mcpb` на GitHub Release, единый пакет `ru-marketplace-mcp` на PyPI, образ `ghcr.io/vladimir-human/ru-marketplace-mcp:3.0.2`, запись в MCP Registry (`pypi` и `oci`) и пакет для DSH в npm.

---

## English

Patch release. Fixes Ozon challenge detection for HTTP 403 and JSON CAPTCHA/antibot responses, strips raw response bodies and URL query parameters from error details, and updates dependencies.

### Changed & fixed

- Ozon: HTTP 403 and HTTP 200 JSON responses carrying CAPTCHA or challenge URLs now surface as `challenge_required` (with recovery action `marketplace-mcp unblock ozon`) instead of `transport_down` or `parser_drift`. Tier-1 HTTP → Tier-2 Chrome CDP fallback and `transport_down` for bare 403 responses are preserved, and `ozon_selfcheck` reports `inconclusive` (`reason="challenge_required"`) when a challenge persists.
- Ozon: error and challenge details now strip raw HTML/JSON bodies and URL query strings before reaching callers.
- Updated dependencies (`playwright` 1.65.3, `pydantic-settings` 2.16.4, `hypothesis` 6.170.28) and container image bases (`uv` 0.13.13 and `python:3.12-slim-trixie`).

### Upgrading

- One-click for Claude Desktop: download `ru-marketplace-mcp-compare-3.0.2.mcpb` from the GitHub Release page and open it in Claude Desktop.
- `uvx`: `uvx ru-marketplace-mcp@3.0.2 install <client> --write --force` (or `uvx ru-marketplace-mcp@3.0.2 config --client <client>`; supports `claude`, `claude-code`, `cursor`, `vscode`, `windsurf`, `antigravity`, `gemini`, `codex`, `dsh`).
- Checkout: `git pull --ff-only`, `uv sync --all-packages --frozen`, and restart the servers.

### Contents

54 workspace wheels and 54 sdists (108 archives) plus `ru-marketplace-mcp-compare-3.0.2.mcpb` on GitHub Release, the bundled `ru-marketplace-mcp` package on PyPI, `ghcr.io/vladimir-human/ru-marketplace-mcp:3.0.2`, the MCP Registry entry (`pypi` and `oci`), and the DSH bundle on npm.
