# ru-marketplace-mcp for DeepSeek Harness

English · [Русский](#декларативный-пакет-dsh)

This is the declarative bundle (`ru-marketplace-mcp-dsh`). The
[optional native companion](../dsh-native/README.md) is a separate installation
for setup and Web shopping controls. Its one-card reader requires a compatible
checkout and separate consent; basket recalculation uses the connected read-only
server, not an order or payment API. The two packages can share a profile, but
only one connection may own `rumarket` in it.

Read-only MCP servers and price comparison across
51 Russian and Chinese stores: general marketplaces, PC hardware &
electronics, 12 grocery & express chains, 6 DIY chains, 4 pharmacies, 5 digital
goods/gaming stores, books, beauty, fashion, kids, classifieds, and Cian real
estate — 123 unified tools and 6 built-in MCP prompts. This bundle ships **53
Agent Skills** plus three mutually exclusive MCP server rows that are **off by
default**. (Using Claude, Cursor, VS Code, Windsurf, Antigravity, Gemini CLI,
or Codex instead? Run `uvx ru-marketplace-mcp setup` or
`marketplace-mcp install <client>` — see
[docs/QUICKSTART.md](../docs/QUICKSTART.md) and
[llms-install.md](../llms-install.md).)

Set `MARKETPLACE_GROCERY_TOOLS=1` in the DSH host environment before starting
the profile to add the two optional grocery skills. This is separate from
requesting grocery tools on the native server connection.

## Why off by default

The table estimates the context used when a client sends the complete set of
tool schemas with a request. It does not measure billed usage.
`scripts/gen_tools_doc.py` measures the default `tools/list` for each mode,
using the same token estimate as `scripts/mcp_wire.py`. CI checks this table
against [the generated reference](../docs/TOOLS.md).

<!-- tools-cost-dsh:start -->
| Mode | Cost while mounted | Model-facing tools |
|---|---|---|
| Skills only (default) | 53 skill catalog entries; no MCP schemas | 0 |
| `compare-mcp` (recommended) | ~4.0k tokens per request | 9 |
| `decision-mcp` (shortlist inspection) | ~4.3k tokens per request | 10 |
| `marketplace-mcp` (full) | ~44.9k tokens per request | 123 |
<!-- tools-cost-dsh:end -->

These are schema estimates, not a check of the server or store availability.

The per-source `*_selfcheck` probes are CLI-only (`marketplace-mcp doctor`);
only model-facing tools are published over MCP. You can also print the raw
`cordis.patch.yml` snippet directly with `uv run marketplace-mcp install dsh`.

## Requirements

- DeepSeek Harness (`dsh`)
- Python **≥ 3.12**
- [`uv`](https://docs.astral.sh/uv/)
- A local clone of this repository (the MCP rows launch it with
  `uv run --frozen --directory <clone>`)

## Install (three steps)

1. Add the bundle to a profile (`web` is the profile dsh ships with a UI; use
   whichever profile you actually run — a bare profile that dsh auto-creates on
   first use carries no app and cannot be launched):

   ```console
   dsh plugin --profile web add ru-marketplace-mcp-dsh
   # or from GitHub:
   dsh plugin --profile web add github:Vladimir-Human/ru-marketplace-mcp#path:/dsh
   ```

   With no server environment gate set, only the skill catalog is loaded.

2. Clone the server and install its locked environment once:

   ```console
   git clone https://github.com/Vladimir-Human/ru-marketplace-mcp.git
   cd ru-marketplace-mcp
   uv sync --frozen
   ```

3. Set the gate/path variable so the profile can find the clone and restart the
   profile. On Windows PowerShell:

   ```powershell
   $env:RU_MARKETPLACE_MCP_DIR = "C:\path\to\ru-marketplace-mcp"
   ```

   On POSIX shells:

   ```console
   export RU_MARKETPLACE_MCP_DIR=/path/to/ru-marketplace-mcp
   ```

   With only `RU_MARKETPLACE_MCP_DIR` set, the recommended compare mode
   activates: 9 tools (`compare_prices`, `compare_basket`, `compare_from_url`,
   `compare_price_history`, `compare_review_signals`, `compare_watchlist`,
   `compare_sources`, `compare_verify_offer`, and `compare_browser_snapshot`)
   plus 6 prompts under the client's `rumarket` namespace.

## Middle profile and native vision

Set `RU_MARKETPLACE_MCP_DECISION=1` to add `decision_inspect` without mounting
every source tool. If both decision and full flags are set, full wins. Only one
MCP row is active: full, otherwise decision, otherwise compare.

With `CHROME_CHALLENGE_HANDOFF_S=120`, supported DOM challenges can retain their
owned browser tab. A client/model that accepts MCP images can call
`compare_browser_snapshot(handoff_id)` using the handle in the error or comparison
outcome. It receives a bounded JPEG viewport and capture metadata directly;
no separate OCR model or service is invoked. The handle only works in the same
MCP session and does not extend expiry. Text-only clients should skip this tool.

## Enabling the full server

Set one more variable before starting dsh:

```powershell
$env:RU_MARKETPLACE_MCP_FULL = "1"   # PowerShell
```

```console
export RU_MARKETPLACE_MCP_FULL=1     # POSIX shell
```

The enabled row then changes from `compare-mcp` (9 tools) to `marketplace-mcp`
(123 tools; narrow via `MARKETPLACE_SOURCES` and `@category` presets). All
three rows share `serverName: rumarket`, and their `disabled` conditions are
mutually exclusive, so exactly one server instance runs at a time.

## Uninstall

Remove the bundle from the profile and restart it:

```console
dsh plugin --profile web remove ru-marketplace-mcp-dsh
```

No MCP process survives profile restart without `RU_MARKETPLACE_MCP_DIR`.

## Docker alternative (published and CI-verified)

Since v1.8.0 every release tag builds a stdio image and proves it with a real
MCP session over `docker run --rm -i` before publishing to the MCP Registry:
initialize, `tools/list` and a `marketplace_sources` call. Use the
published GHCR image instead of a local clone:

```yaml
- id: ru-marketplace-docker
  name: '@deepseek-ai/dsh-mcp-client'
  disabled: false
  config:
    serverName: rumarket
    transport: stdio
    command: docker
    args:
      - run
      - --rm
      - -i
      - ghcr.io/vladimir-human/ru-marketplace-mcp:3.1.2
      - compare-mcp
    failOnStartupError: false
```

Omit `compare-mcp` to run the default 123-tool unified server (`marketplace-mcp`),
or pass `decision-mcp` (10 tools). Its tool set matches that release tag;
unreleased tools in this source checkout are not present in older images.
Do not enable this manual Docker row alongside the declarative environment
mount or the native setup connection: all three use `rumarket`.

## Health check & browser unblock

Before debugging empty or blocked results, run
`uv run --directory "$RU_MARKETPLACE_MCP_DIR" marketplace-mcp doctor` (and
`browser start` / `unblock <source>` for Chrome-backed marketplaces). See
[docs/QUICKSTART.md](../docs/QUICKSTART.md).

## Source

Main repository: <https://github.com/Vladimir-Human/ru-marketplace-mcp>

## Декларативный пакет DSH

`ru-marketplace-mcp-dsh` добавляет 53 базовых навыка. Ещё два продуктовых
навыка появляются, если до запуска профиля задать `MARKETPLACE_GROCERY_TOOLS=1`
в окружении DSH. Это не то же самое, что включить инструменты на нативном
подключении. Три строки MCP по умолчанию выключены; таблица выше оценивает
размер схем инструментов, а не доступность сервера или магазинов.

Для установки через npm или GitHub используйте команды выше. Подготовьте
локальную копию с Python 3.12+ и `uv sync --frozen`, задайте
`RU_MARKETPLACE_MCP_DIR` и перезапустите нужный профиль. При одном этом
параметре включается `compare`, `RU_MARKETPLACE_MCP_DECISION=1` выбирает
`decision`, а `RU_MARKETPLACE_MCP_FULL=1` имеет приоритет и выбирает `full`.
Сервер запускается через `uv run --frozen --directory <clone>`. Ручное
подключение Docker — альтернатива, а не второй экземпляр `rumarket`.
Инструменты в образе соответствуют его тегу.

[Нативный пакет](../dsh-native/README.md#настройка-в-dsh) устанавливается
отдельно. Он даёт команды настройки и Web-интерфейс корзины. Публичная
карточка требует совместимой рабочей копии и отдельного согласия; пересчёт
корзины идёт через подключённый сервер, не оформляет заказ и не выполняет
оплату. Оба пакета могут быть установлены в одном профиле, но у `rumarket`
может быть только один владелец.
