# v3.0.1 — 2026-12-04

Патч-релиз. Обновляет оформление и тексты репозитория и исправляет рендер карточки проекта на PyPI: при сборке пакета относительные ссылки и адаптивный блок `<picture>` преобразуются в абсолютные URL на тег `v3.0.1` и светлый `<img>`.

## Что изменилось

- Переписаны `README.md`, `README.en.md`, заметки к `v3.0.0`, `SECURITY.md`, справочники по площадкам (`docs/TOOLS.ru.md`, `docs/TOOLS.en.md`, `docs/OFFICIAL_APIS.md`) и описания в манифестах плагинов без рекламных штампов, лишних бейджей и эмодзи-меток.
- Добавлены светлые версии демо-карточек `demo-compare.light.svg` и `demo-compare.en.light.svg` с переключением через `<picture>` по системной теме и обновлена превью-карточка `docs/assets/social-preview.png`.
- В `docs/TOOLS.ru.md` выровнена разбивка по вертикалям, а в таблицу железа добавлены DNS и Ситилинк.
- При сборке дистрибутива в `scripts/build_pypi_bundle.py` блок `<picture>` сворачивается в `<img>` со светлой карточкой, а относительные ссылки на документы и изображения переписываются на `github.com/.../blob/v3.0.1/...` и `raw.githubusercontent.com/.../v3.0.1/...`, чтобы ссылки и картинки открывались на странице проекта PyPI; сам `README.md` в репозитории остаётся с относительными ссылками.

## Как обновиться

- В один клик для Claude Desktop: скачайте `ru-marketplace-mcp-compare-3.0.1.mcpb` со страницы релиза и откройте его в Claude Desktop.
- Через `uvx`: `uvx ru-marketplace-mcp@3.0.1 install <client> --write --force` (или `uvx ru-marketplace-mcp@3.0.1 config --client <client>`; доступны `claude`, `claude-code`, `cursor`, `vscode`, `windsurf`, `antigravity`, `gemini`, `codex`, `dsh`).
- Из исходников: `git pull --ff-only`, затем `uv sync --all-packages --frozen` и перезапуск серверов.

## Состав

54 wheel и 54 sdist рабочих пакетов (108 архивов) и бандл `ru-marketplace-mcp-compare-3.0.1.mcpb` на GitHub Release, единый пакет `ru-marketplace-mcp` на PyPI, образ `ghcr.io/vladimir-human/ru-marketplace-mcp:3.0.1`, запись в MCP Registry (`pypi` и `oci`) и пакет для DSH в npm.

---

## English

Patch release. Refreshes repository copy and visuals across the docs and fixes how `README.md` renders on PyPI by collapsing `<picture>` blocks into a light `<img>` and rewriting relative doc and asset links to tag `v3.0.1` URLs during packaging.

### Changed & fixed

- Rewrote `README.md`, `README.en.md`, `v3.0.0` release notes, `SECURITY.md`, per-store guides (`docs/TOOLS.ru.md`, `docs/TOOLS.en.md`, `docs/OFFICIAL_APIS.md`), and package/plugin metadata descriptions in plain technical prose without promo badges or emoji markers.
- Added light-theme demo SVGs (`demo-compare.light.svg`, `demo-compare.en.light.svg`) with `<picture>` theme switching on GitHub and redesigned `docs/assets/social-preview.png`.
- Realigned `docs/TOOLS.ru.md` sections by store vertical and added DNS and Citilink to the hardware table.
- During PyPI packaging (`scripts/build_pypi_bundle.py`), `<picture>` collapses to the light `<img>` and relative doc/image links rewrite to `github.com/.../blob/v3.0.1/...` and `raw.githubusercontent.com/.../v3.0.1/...` so links and graphics work on `pypi.org`, while the repository `README.md` keeps relative links.

### Upgrading

- One-click for Claude Desktop: download `ru-marketplace-mcp-compare-3.0.1.mcpb` from the GitHub Release page and open it in Claude Desktop.
- `uvx`: `uvx ru-marketplace-mcp@3.0.1 install <client> --write --force` (or `uvx ru-marketplace-mcp@3.0.1 config --client <client>`; supports `claude`, `claude-code`, `cursor`, `vscode`, `windsurf`, `antigravity`, `gemini`, `codex`, `dsh`).
- Checkout: `git pull --ff-only`, `uv sync --all-packages --frozen`, and restart the servers.

### Contents

54 workspace wheels and 54 sdists (108 archives) plus `ru-marketplace-mcp-compare-3.0.1.mcpb` on GitHub Release, the bundled `ru-marketplace-mcp` package on PyPI, `ghcr.io/vladimir-human/ru-marketplace-mcp:3.0.1`, the MCP Registry entry (`pypi` and `oci`), and the DSH bundle on npm.
