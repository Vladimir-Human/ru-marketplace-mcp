# Working on ru-marketplace-mcp

This project delegates day-to-day maintenance to the agent handling the work. Decide and execute within the requested scope; do not turn routine engineering decisions into questions for a person.

## Decisions the maintainer can make

- Triage issues, choose the order and design, reproduce failures, edit code and its paired docs, add checks, and prepare local commits without a separate confirmation. Work on an independent task when one dependency is unavailable.
- For a requested project change, manage ordinary topic branches, PRs and issue status. Merge only after independent review and green required CI on the exact head. Close an issue only with evidence for its acceptance criteria, or record why it is a duplicate or out of scope. Never use administrator bypass.
- A compatible extension is pre-authorized when old inputs, defaults and output meanings still work. Name the intended schema delta first, run old and new client examples, and inspect the generated diff. Reject unrelated changes. This is not permission to silence a failing test or raise a budget.
- An unavailable store is not a reason to stop the entire comparison. Continue with the other selected sources, mark the coverage gap once, and preserve the affected source’s diagnostic details. Never represent a partial answer as exhaustive.
- This delegation does not authorize spending, changing accounts or permissions, deleting user data, breaking public contracts, or publishing a release. Keep human-only steps, transport boundaries and external service rules intact. Host and user instructions take precedence.

## Do not break

- Protect the public tool contract and data truth; [REVIEW.md](REVIEW.md) lists the invariants to check.
- The runtime stays read-only and keyless by default, with no model at runtime. Opt-in read-only official/partner APIs ([docs/OFFICIAL_APIS.md](docs/OFFICIAL_APIS.md)) read credentials strictly from runtime `os.environ` (never `.env` files or disk) and scrub every secret from errors and logs. Only the owner enters keys or passwords.
- No CAPTCHA solving: a human clears challenges. The transport options already shipped stay as they are (tier-1 TLS impersonation for Ozon and Avito, the `*_PROXY` settings, opt-in `OZON_CHROME_COMPAT`); a new way around a block needs the owner's yes.
- New sources require explicit owner authorization (the new-source freeze was lifted on 2026-12-03 for the owner-approved expansion to 51 stores across general marketplaces, PC hardware/electronics, groceries, DIY, pharmacies, digital goods, books, beauty, classifieds, and aggregators; any further source still requires explicit owner authorization, [docs/ADDING_A_SOURCE.md](docs/ADDING_A_SOURCE.md), and the 5-question anonymous probe first).
- Read [SECURITY.md](SECURITY.md) before changing input, output or browser trust boundaries.
- No daily or weekly live matrix, public status feed or scheduler: every tool call reports the truth at run time, and `marketplace-mcp doctor` checks each user's own setup.
- No outreach: no invitations, pinned discussions or new directory submissions. Replying to issues and reviewing PRs people open themselves is routine.
- No text names the owner's network address or whereabouts; write "the owner's machine".

These rules win over older guidance in other files; report a conflict instead of reconciling it quietly.

## Repository map

- `packages/<source>-connector/src/<source>_connector/`: one source's code; its `tests/` holds fixtures and tests.
- `packages/mcp-core/src/mcp_core/`: shared runtime; `sources.py` is the source registry.
- `packages/compare-connector/`: cross-source comparison.
- `packages/marketplace-connector/`: the unified server and the `marketplace-mcp` CLI.
- `packages/marketplace-connector/tests/conformance/`: registry-driven tests of rules every source must follow.
- `scripts/`: operational checks and generators; `.github/workflows/ci.yml`: the CI gates.
- `skills/`: usage guides for agents (`dsh/skills/` is a byte-identical copy); `docs/`: architecture, setup, tools.
- `.grace/`: requirements, module graph, verification index and evidence.
- Public history: `CHANGELOG.md`, `docs/releases/`, `docs/archive/` and git. Plans and raw live-run history stay in the owner's private notes.

## Structure

[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) explains the layout; these rules govern new changes.

- A connector imports itself and `mcp_core`, never another connector; `mcp_core` imports no connector. Only compare and marketplace load connectors, and only through the registry.
- A rule that must hold for every source is written once (in `mcp_core` or as a registry field) and tested once, driven by the registry, in the conformance folder. No per-connector copies.
- Parsing and deciding are pure functions tested on fixtures; a tool function keeps only the I/O around them. A test that needs a fake transport tests that shell and nothing else.
- Refactor and behaviour never share a PR. A move-only PR changes no test assertion; a behaviour PR moves no code.
- No new file over 1,200 lines and no new function over 150. Today's larger files and functions sit under caps that only go down.
- `scripts/check_arch.py` (a `lint` step) enforces the import rules and the caps in `scripts/arch_baseline.json`; a cap more than 100 lines (file) or 20 lines (function) above the real size fails too, so a reduction lowers its cap in the same PR. A source fix of 48 hours or less that meets a cap merges under the label `arch-exempt`, and the move is the next PR on that file. `--report` prints the size numbers.

## Work, review and merge

- Run the gates in [CONTRIBUTING.md](CONTRIBUTING.md#before-you-open-a-pr) and every `lint` and `test` step of `ci.yml` that runs locally.
- A new behaviour test must fail on the old code (copy the old module to a temp file and run the test against it). A change in live behaviour also needs one public-tool call per affected source through `scripts/live_check.py`.
- A move-only PR is checked differently: read every line `git diff --color-moved=zebra` does not mark as moved, confirm no assertion changed, run the gates. No new test, no old-code run.
- GRACE: done means requirement → code → evidence from that exact code version; green tests alone prove nothing. Requirements and graph change in the same PR as the behaviour ([CONTRIBUTING.md](CONTRIBUTING.md#grace-1)).
- Tests declare what they prove with `@pytest.mark.req("R-X")`; `python scripts/grace_index.py --write` regenerates `.grace/verification/index.xml` and `--check` fails on an untraced requirement or a stale index. CI runs every one of those local gates on a PR's head commit, so that run is the PR's evidence and a feature PR leaves `.grace/evidence/latest.json` alone. Before a release, `--evidence` runs the local gates and writes `.grace/evidence/latest.json`, bound to the working tree by one digest; `--check-evidence` checks it (not in CI).
- A PR that changes `packages/` adds `changes/<PR>.md` ([fragment rule](CONTRIBUTING.md#changelog-fragment-1)); `scripts/build_changelog.py` folds the fragments into `CHANGELOG.md` at release.
- Scope each worker by outcome, relevant constraints and file ownership, not by a required prompt formula. Workers may update paired tests and docs in scope. Report what failed before the change, what passed after and which inputs were simulated. The integrator reads the diff, reviews every fake and runs the required gates independently.
- Parallelize disjoint work in isolated worktrees within available machine and host capacity. Serialize shared-file edits. Merge one PR at a time; rebase the others and rerun their gates before review. Remove a worktree after its merge.
- Never auto-resolve a conflict: read the diff against `MERGE_HEAD`. No `git stash` (worktrees share it).
- `ci.yml` is the one shared file: a new check is a step at the end of `lint` or a new non-required job, and that rebase is done by hand. The branch ruleset does not change.
- Resolve review findings against a reproducer. Split or redesign work when the same problem recurs; do not waive a check or wait for permission to try a better approach.
- Reviewed PRs are squash-merged on green CI.

## Private material

- Captures, raw recordings, run logs, the budget ledgers and `doctor` output from the owner's machine are private: gitignored, never in a brief, issue or PR. Captures are read on the owner's machine only and go to no other model or service.
- What may leave a live run: whitelisted matrix rows, recordings after the scrub (regions replaced by `R1`, `R2` in order of appearance; no machine path, user name or profile directory) and an audit's summary numbers.

## Live runs

- Only on the owner's machine with the owner's Chrome. There is no limit on runs a day: the budget below and each source's own answer protect the sites and the owner's browser. After `rate_limited` or a refusal page, call that source again only after its `retry_after_s`; `live_check.py` keeps that pause across commands and refuses an earlier request.
- Always through `scripts/live_check.py`. Its preflight checks writable temp space, the Playwright driver and a bare CDP connect, and on Windows moves TEMP into the repo or switches to system Node by itself; no manual workarounds.
- `live_check.py preflight` runs those setup checks alone (no request). `live_check.py matrix [--only a,b] [--skip c]` measures each source once (a fixed-query listing and its first card) and appends whitelisted rows to the gitignored `.live-history.jsonl`; it runs on demand only, never on a schedule.
- `scripts/live_budget.py` counts outgoing marketplace requests, not tool calls: 40 per run, 8 per source, at least 3 s between requests to one source. Screenshot navigations are booked in the same ledger.
- Before every call read the ledger. A call that would take the run past 36 requests or a source past 7 is skipped, recorded as `skipped: budget` and carried to the next run. Count each call at its measured cost (1 until measured; an Ozon search costs 3; plan at least 2 for a Yandex Eda card, including its data request).
- Set `CHROME_CHALLENGE_HANDOFF_S=0`. On a challenge record `needs_human` and move on: no retry of that source until the owner has passed the check, no window brought on-screen unless the owner asks.

## Releases

[docs/RELEASE_CHECKLIST.md](docs/RELEASE_CHECKLIST.md) has the commands; where it differs, these rules win.

1. `main` is green.
2. A matrix run on the commit to be tagged (a patch: only the sources it changes). `healthy` in the previous release's run and `drift` now blocks.
3. `refused`, `needs_human` or `inconclusive` now → one rerun after the source's `retry_after_s` or after the owner has passed the check. Still not healthy and the release changes that source → the same call on the previous tag: old passes and new fails blocks; both fail → release; the notes do not list it (owner, 2026-12-03), the owner hears it in the chat report.
4. `scripts/bump_version.py` and the version gate pass; the version is not on PyPI yet.
5. Every release-note claim is backed by a public-tool call on that source.

- The release commit is made and tagged when 1-5 pass.
- A release that removes or renames a public tool or changes a default waits for the owner's yes.
- Release notes list user-visible changes only, never checks, tests, CI or reviews.
