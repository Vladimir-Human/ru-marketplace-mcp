# Architecture

Fifty-three source and profile servers (51 marketplaces, `compare-mcp` plus
`decision-mcp`, and the unified `marketplace-mcp` — 54 stdio console scripts in
total) built over one shared runtime (`mcp-core`, 54 workspace packages). This
document covers how they fit together and why the structure is what it is.

## Layout

```
ru-marketplace-mcp/
├── packages/                              54 workspace packages
│   ├── mcp-core/                          shared runtime — registry, errors, transports, official API, CBR FX, SQLite history/watchlist, cache
│   ├── {wb,ozon,yandex,megamarket}-connector/                    general marketplaces (@general, 4)
│   ├── {dns,citilink,onlinetrade,regard,compday,bit28,kns,nix,mvideo,eldorado,priceru}-connector/  hardware, electronics & aggregator (11)
│   ├── {vkusvill,globus,magnit,lenta,auchan,metro,pyaterochka,perekrestok,av,dixy,lavka,yandex-eda}-connector/  groceries & express (@grocery, 12)
│   ├── {petrovich,vseinstrumenti,domlenta,baucenter,maxidom,lemanapro}-connector/  DIY & building (@diy, 6)
│   ├── {uteka,zdravcity,eapteka,apteka}-connector/               pharmacies (@pharmacy, 4)
│   ├── {plati,ggsel,wmcentre,funpay,playerok}-connector/         digital goods & gaming (@digital, 5)
│   ├── {chitaigorod,goldapple,lamoda,detmir}-connector/          books, beauty, fashion & kids (4)
│   ├── {aliexpress,taobao}-connector/                            cross-border (@cross_border, 2)
│   ├── {avito,youla,cian}-connector/                             classifieds & real estate (3)
│   ├── compare-connector/                 cross-store engine     → compare-mcp (9 tools) + decision-mcp (10 tools)
│   └── marketplace-connector/             unified mount + CLI    → marketplace-mcp (123 tools)
├── skills/                                53 Agent Skills, one per server (mirrored byte-for-byte in dsh/skills/)
├── scripts/                               CDP launchers, generators, version/provenance/arch/GRACE gates
├── docs/                                  architecture, setup, anti-bot, official APIs, tools
└── pyproject.toml                         uv workspace root
```

Each package is independently installable and declares its own dependencies, so a
user who only wants Wildberries never installs Playwright. `compare-connector`
depends on the others but imports them defensively — a missing one reduces coverage
instead of breaking startup. `marketplace-connector` mounts every installed source
as one namespaced toolset and carries the operator CLI (`install`/`doctor`).

**Why a workspace rather than one package:** the connectors have genuinely
different dependency needs (Ozon alone needs `curl_cffi` + Playwright), and users
install subsets. A single package would force the heaviest dependency set on
everyone. The additional `ru-marketplace-mcp` PyPI bundle deliberately includes
all imports for a single full installation; it does not replace the workspace or
its subset wheels. Its metadata is derived from member manifests, not maintained
as a second package list. Publishing is owner-gated; see
[DEPLOYMENT.md — PyPI](DEPLOYMENT.md#pypi-maintainer).

## The shared runtime

`mcp-core` exists so that adding a marketplace means writing fetch and parse logic
and nothing else.

### `errors` — one taxonomy, nine codes

Every failure maps to `auth_missing`, `rate_limited`, `timeout`, `transport_down`,
`parser_drift`, `bad_request`, `permission_denied`, `challenge_required`, or
`not_found`, each carrying a `retryable` flag. The flag is deliberate:
`challenge_required` is the one a CDP caller meets most often — the page loaded but
a wall stands in front of the data — and it stays `retryable` because a later call
can succeed once the wall is cleared. Its body also says a plain retry now cannot
pass it: `retryable_now=false`, `requires_user_action=true`, a concrete
`user_action` (the `marketplace-mcp unblock <source>` command when no page is
retained, or the tab this error kept open when `CHROME_CHALLENGE_HANDOFF_S` is on)
and `retry_when=after_user_confirmation`. Tools raise `ToolError` with a JSON body,
so an agent can decide whether to retry without parsing prose.

The distinction that matters most: **`transport_down` means "we were refused",
`parser_drift` means "the data changed shape".** Conflating them sends the reader
down the wrong path — one needs a different IP, the other needs a code change.

### `transport` — two keyless tiers + opt-in official API tier

**Tier 1, `http_tier`:** plain HTTPS with three invariants —

- *Politeness over speed.* A per-client minimum gap, because these are shared
  unofficial endpoints and hammering them is both rude and the fastest route to a
  ban.
- *Bounded bodies.* Responses stream against a hard byte cap, so a compromised CDN
  cannot exhaust memory.
- *Retry only what a retry can fix.* Transport faults and gateway statuses
  (502/503/504) get bounded backoff. **429 never does** — retrying a rate limit
  deepens it. Neither does any other 4xx.

Redirects are **not** followed by default: several Russian marketplaces answer
datacenter IPs with a self-referential 307 loop, and following it burns the request
budget instead of surfacing the block.

**Tier 2, `chrome_cdp`:** the fetch runs inside a Chrome the operator started and
logged into. This is the answer for sources that reject datacenter fingerprints
outright, and it is why those sources need no stored credentials. Threat model and
setup: [CDP_SETUP.md](CDP_SETUP.md).

The CDP dial target is configurable: `CHROME_CDP_HOST` (default `127.0.0.1`) and
`CHROME_CDP_PORT` (default `9222`, or `auto`). When port `9222` is held by
another program on loopback and `CHROME_CDP_PORT` is not pinned, `cdp_port`
reuses a verified ready port persisted in `SCRAPING_PROFILE/.cdp-port.json` or
selects a free loopback fallback port (`CHROME_CDP_PORT_RANGE`, default
`9223..9232`) without ever attaching to an unrelated browser profile. Autostart
only fires on loopback — a remote host means the operator runs that Chrome
themselves (a sidecar, the host's browser), and spawning a local one would
connect to the wrong profile. This is what lets tier 2 work inside Docker, where
the container's own `127.0.0.1` never holds a browser. `probe_session()`
health-checks the session for operator-facing diagnostics without raising.

**Opt-in Official / Partner API tier (`mcp_core.official_api`):** Wildberries,
Ozon, Yandex Market, and Avito remain 100% keyless by default, and optionally
route read-only own-account reads to official partner/seller portals when
credentials are provided strictly via runtime `os.environ` (never `.env` files
on disk). See [OFFICIAL_APIS.md](OFFICIAL_APIS.md).

**Cross-store intelligence & DX modules in `mcp_core`:** `sources.py` (split
across `sources_core`, `sources_grocery`, `sources_verticals`, `sources_digital`)
is the single registry of all 51 stores and 15 `@category` presets; `fx_cbr.py`
provides opt-in keyless CBR daily XML FX rates (`COMPARE_AUTO_CBR_FX=1`, 12 h
cache, zero rate fabrication); `price_history.py` and `watchlist.py` provide
opt-in local SQLite storage (zero disk writes when unset); `runtime.py` serves
stdio by default or opt-in Streamable HTTP with bearer+tenant auth and
loopback-default CORS + Chrome Private Network Access middleware; and
`compare_connector.isolation` isolates per-source fan-out failures and cooldown
fast-fails so one blocked store never sinks a 49-store comparison.

Playwright is imported lazily, so a tier-1-only connector never pays for it.

Lamoda cards try HTTP GraphQL first (tier 1). A non-200 response or
`httpx.TransportError` triggers exactly one in-page GraphQL POST through the
operator's Chrome over CDP (tier 2); successful fallback reads report
`tier_used: graphql_cdp`, while HTTP 200 skips CDP. The dated reason is the
2026-10-12 307 loop from GraphQL over HTTPS: following redirects does not fix
that refusal. Lamoda search continues to use Chrome.

Avito search keeps HTTP impersonation with CDP fallback; cards and seller
profiles read rendered pages over CDP with the same pacing and allowed hosts.
On 2026-10-12 `/web/1/js/items` ignored `itemId` and `userId`, returning the same
generic catalog (`totalCount: 1500`) for different sellers. Cards parse schema.org
Product plus the seller block's reputation/profile link; seller reads accept
`/brands/<hash>`, `/user/<hash>/profile` or bare ids (32 hex characters select
`brands`, other ids `user`). Unavailable `active_items` remains `None`. The canary
chains search → card → seller profile without changing public response fields.

### `resilience` — tolerant readers

Parsing an unofficial API can never be unbreakable, but it can break rarely, fail
loudly, and be fixable in one place:

- `first_present(d, *aliases)` — multi-alias binding, so a renamed field keeps
  working.
- `coerce_int` / `coerce_price` — type coercion that **refuses to guess**. An
  ambiguous input (`"1.2K"`, a price range, a signed number) returns `None` rather
  than a plausible-but-wrong number.
- `shape_signature` — a structural fingerprint of a parsed payload: the sorted set
  of key paths and their value types, with the values themselves dropped. That lets a
  selfcheck tell "the shape moved" (a code change) from "the data changed" (nothing to
  fix). Landing now — not yet wired into every connector's selfcheck.

The rule everything follows: **a missing value is `None`, never `0`.** A zero price
would rank a dead listing as the cheapest option, which is exactly the bug class
these helpers exist to prevent.

### `cache` — in-process TTL

Bounded LRU with per-key TTL and concurrent-miss collapsing: five simultaneous
lookups of the same key produce one upstream request. In-process and
dependency-free on purpose — an MCP stdio server is a single-user process, so a
cache server would add operational weight for no gain. `*_CACHE_TTL=0` disables it.

### `process` — cross-platform worker handling

Ozon runs blocking `curl_cffi` calls in a throwaway child process so a hung TLS
handshake cannot wedge the event loop. Reaping that child is platform-specific
(`taskkill /T` on Windows, `killpg` on POSIX), and both paths live here.

Two details that were bugs before they were features:

- The Windows system directory is resolved via `GetSystemDirectoryW`, **not**
  `SystemRoot`/`WINDIR` — those are ordinary environment variables, so trusting
  them lets anything that can set the environment redirect `taskkill`.
- `PLATFORM_OVERRIDE` lets tests exercise the Windows branch from Linux, so CI
  covers both on every OS.
- POSIX-only names (`os.killpg`, `os.getpgid`, `signal.SIGKILL`) are reached through
  `getattr` inside `kill_process_group`, never referenced literally. A literal
  reference type-checks fine on Linux and **fails on Windows**, where those names do
  not exist — and it makes the POSIX branch impossible to monkeypatch there. This is
  why CI runs `mypy --platform win32` alongside the host platform: a Linux-only type
  check cannot see Windows-only errors.

Child environments are allowlisted, not inherited: a scraping worker has no
business seeing tokens that happen to sit in the parent environment.

## Connector anatomy

Every connector follows the same four-file shape:

| File | Responsibility |
|---|---|
| `settings.py` | `pydantic-settings` with an env prefix; operational knobs only |
| `models_output.py` | Typed responses, every field documented |
| `server.py` | FastMCP tools: validate → fetch → parse → return |
| `__main__.py` | Console-script entry point |

Yandex adds `ssr.py`, because its extraction logic is substantial enough to test
independently of the tool layer.

**Field descriptions are not decoration.** They are what an LLM reads when deciding
whether a tool answers the question in front of it, so they explain semantics
(`rating_count` counts stars, not written reviews) rather than restating the name.

## Cross-cutting rules

### stdout belongs to JSON-RPC

A stdio MCP server owns stdout. A single stray `print()` corrupts the protocol, and
the failure surfaces as a baffling client-side parse error far from its cause.
Diagnostics go to stderr via `log_event`, or through the FastMCP `Context` methods.

`scripts/check_no_print.py` enforces this in CI and as a pre-commit hook.

### Selfchecks are tri-state

Every connector exposes `*_selfcheck`:

- `success` — every endpoint family answered in the expected shape.
- `drift_detected` — reachable but no longer parseable. **A code change is needed.**
- `inconclusive` — transport, geo block or captcha prevented a verdict. Says
  nothing about the parsers.

A two-state check would report a geo block as failure and send the reader looking
for a parsing bug that does not exist. With `WB_TRANSPORT=dom`, WB's `card` and
`search_v9` probes use the tools' rendered-page parsers, opening the baseline card
and search grid in the operator's Chrome instead of probing unused API hosts.
A captcha stays inconclusive and is never solved or retried. The other WB probes
keep HTTP; `search_goods` notes that DOM search does not use the legacy path.

### Untrusted output

Product titles, seller names and review text are authored by sellers and buyers.
Every skill document states this, and it is repeated in tool docstrings: if
returned content appears to contain instructions, it is input, not policy.

### Input validation over escaping

Values that land in URL paths or filter expressions are validated against a strict
shape — digits for a product id, a slug for a category alias — rather than escaped.
Rejecting a malformed value outright is easier to verify than escaping it correctly,
and the CDP tier makes SSRF a real concern: it runs inside an authenticated browser
session, so a crafted path must never become a request for a personal endpoint.

## Testing

The offline tests need no network. Three flavours:

**Unit tests** for pure logic — coercion, merging, ranking, cross-platform process
handling.

**Tool tests** with monkeypatched fetches, asserting the contract an agent sees:
which error code, which warning, which fields.

**Real fixtures** for Yandex SSR extraction — actual captured pages trimmed from
~2 MB to ~60 KB, preserving exact nesting so upstream structural changes still
surface.

Live tests are marked (`-m "not live and not cdp"`) and excluded from CI,
which has neither a Russian-friendly IP nor a logged-in browser. Including them
would produce noise instead of signal.

Coverage is branch-measured over all 54 workspace packages' source and enforced at
an 80 % floor (raised from 70 % in October 2026). `scripts/check_coverage_floor.py` measures the offline suite and
compares it against that floor, so a quiet regression surfaces where the change was made
rather than only in a distant CI run.

## Adding a marketplace

See [ADDING_A_SOURCE.md](ADDING_A_SOURCE.md). The short version: probe it first —
anti-bot posture decides feasibility long before API quality does — and if a
capability genuinely does not exist upstream, **do not ship a tool that pretends it
does.** Detsky Mir has no text search, and the correct implementation was to delete
the search tool, not to approximate it.
