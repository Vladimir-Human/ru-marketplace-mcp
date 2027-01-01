"""Operator DX subcommand handlers for ``marketplace-mcp`` (config, local doctor, compare export, watchlist).

Kept stdout-free (returns ``(stdout_text, stderr_text, exit_code)``) so
``scripts/check_no_print.py`` stays strict across all non-``cli.py`` modules and
every handler can be unit-tested cleanly without capturing globals.
"""
# START_MODULE_CONTRACT
# PURPOSE: Implement config generation, offline local doctor, structured compare/basket export and opt-in local watchlist CLI verbs without stdout writes.
# SCOPE: Lazy imports only so marketplace-mcp --help stays fast; returns (stdout_text, stderr_text, exit_code) printed by marketplace_connector.cli.
# DEPENDS: mcp_core.client_config,doctor,watchlist (lazy); compare_connector.export,server (lazy); stdlib argparse,asyncio,dataclasses,io,json,pathlib,sys,typing.
# LINKS: M-MARKETPLACE-CLI-DX; M-MARKETPLACE; M-CLIENT-CONFIG; M-DOCTOR; M-COMPARE; M-COMPARE-EXPORT; M-PRICE-WATCHLIST; R-CLI-CLIENT-CONFIG; R-CLI-DOCTOR; R-COMPARE-BASKET.lines; R-GROCERY-LOCATION.routing; R-COMPARE-EXPORT; R-COMPARE-EXPORT.cli-input; R-PRICE-WATCHLIST.
# KEYWORDS: omitted option, empty path, source selection, dispatch limits, default store, zone allowlist.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _QuietParser: ArgumentParser capturing help/error output instead of printing directly to stdout/stderr.
# _parse_args: Parse argv with _QuietParser and return (Namespace | None, stdout_text, stderr_text, exit_code).
# run_config_cli: One-command client config generator (`marketplace-mcp config --client ...`).
# run_local_doctor_cli: Fast read-only local fleet diagnostics (`marketplace-mcp doctor --local [--json] [--no-cdp]`).
# run_compare_cli: Check paths, selection and 1..20 limit; use compare_basket for location binding on both basket forms.
# run_watchlist_cli: Opt-in local SQLite watchlist list/add/remove CLI (`marketplace-mcp watchlist ...`).
# END_MODULE_MAP

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import importlib
import io
import json
import pathlib
import sys
from typing import Any

from mcp_core.sources import BY_NAME, CATEGORY_PRESETS


# START_BLOCK_ARGPARSE_HELPER
class _ParseExit(Exception):
    def __init__(self, code: int, stdout: str, stderr: str) -> None:
        super().__init__(stderr or stdout)
        self.code = code
        self.stdout = stdout
        self.stderr = stderr


class _QuietParser(argparse.ArgumentParser):
    """ArgumentParser that captures help and error text instead of writing to stdout."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._out = io.StringIO()
        self._err = io.StringIO()

    def _print_message(self, message: str, file: Any = None) -> None:
        if not message:
            return
        if file is sys.stderr:
            self._err.write(message)
        else:
            self._out.write(message)

    def exit(self, status: int = 0, message: str | None = None) -> Any:
        if message:
            self._err.write(message)
        raise _ParseExit(status, self._out.getvalue(), self._err.getvalue())


def _parse_args(parser: _QuietParser, argv: list[str]) -> tuple[argparse.Namespace | None, str, str, int]:
    try:
        return parser.parse_args(argv), "", "", 0
    except _ParseExit as exc:
        return None, exc.stdout, exc.stderr, exc.code


# END_BLOCK_ARGPARSE_HELPER


# START_BLOCK_CONFIG_CLI
def run_config_cli(argv: list[str]) -> tuple[str, str, int]:
    """Render an MCP client configuration snippet via ``mcp_core.client_config``."""
    from mcp_core.client_config import SUPPORTED_CLIENTS, SUPPORTED_RUNNERS, render_client_config

    parser = _QuietParser(prog="marketplace-mcp config", description="Render an MCP client config snippet.")
    parser.add_argument("--client", required=True, choices=SUPPORTED_CLIENTS)
    parser.add_argument("--runner", default="uvx", choices=SUPPORTED_RUNNERS)
    parser.add_argument("--profile", default="full", choices=("full", "compare", "decision"))
    parser.add_argument("--sources", default=None, help="Comma-separated sources or @category presets.")
    parser.add_argument("--http-port", type=int, default=None)
    parser.add_argument("--cors", action="store_true")
    parser.add_argument("--cdp-port", type=int, default=None)
    parser.add_argument("--official-api-placeholders", action="store_true")
    parser.add_argument("--price-history-placeholder", action="store_true")
    parser.add_argument("--json", dest="as_json", action="store_true")
    opts, out, err, code = _parse_args(parser, argv)
    if opts is None:
        return out, err, code

    try:
        rendered = render_client_config(
            opts.client,
            runner=opts.runner,
            profile=opts.profile,
            sources=opts.sources,
            http_port=opts.http_port,
            cors=opts.cors,
            cdp_port=opts.cdp_port,
            include_official_api_placeholders=opts.official_api_placeholders,
            include_price_history_placeholder=opts.price_history_placeholder,
        )
    except ValueError as exc:
        return "", f"config error: {exc}\n", 2

    if opts.as_json:
        return json.dumps(rendered.to_dict(), indent=2, ensure_ascii=False) + "\n", "", 0
    body = f"# Target: {rendered.target_path_hint}\n{rendered.content}\n"
    notes = "".join(f"# {note}\n" for note in rendered.notes)
    return body, notes, 0


# END_BLOCK_CONFIG_CLI


def run_read_cli(command: str, args: list[str]) -> tuple[str, str, int]:
    """Lazy CLI dispatch without importing any store or making a network call at startup."""
    if command == "feedback":
        from marketplace_connector.cli_feedback import run_feedback_cli

        return run_feedback_cli(args)
    if command == "watchlist" and args[:1] == ["check"]:
        from marketplace_connector.cli_watch_scan import run_watch_scan_cli

        return run_watch_scan_cli(args[1:])
    if command == "baseline":
        from marketplace_connector.cli_baseline import run_baseline_cli

        return run_baseline_cli(args)
    if command == "trace":
        from mcp_core.trace_export import get_trace

        if len(args) != 1:
            return "", "usage: marketplace-mcp trace <trace_id>\n", 2
        document = get_trace(args[0])
        if document is None:
            return "", "No such local trace; check the id and MCP_TRACE_DIR.\n", 1
        return json.dumps(document, ensure_ascii=False, indent=2) + "\n", "", 0
    return {"config": run_config_cli, "compare": run_compare_cli, "watchlist": run_watchlist_cli}[command](args)


# START_BLOCK_LOCAL_DOCTOR_CLI
def run_local_doctor_cli(argv: list[str]) -> tuple[str, str, int]:
    """Run local zero-network fleet diagnostics via ``mcp_core.doctor``."""
    from mcp_core.doctor import format_doctor_text, run_doctor

    parser = _QuietParser(prog="marketplace-mcp doctor --local", description="Fast local fleet diagnostics.")
    parser.add_argument("--local", action="store_true", help="Run local diagnostics without live marketplace traffic.")
    parser.add_argument("--json", dest="as_json", action="store_true")
    parser.add_argument("--no-cdp", action="store_true")
    opts, out, err, code = _parse_args(parser, argv)
    if opts is None:
        return out, err, code

    report = run_doctor(check_cdp=not opts.no_cdp, probe_live=False)
    text = report.model_dump_json(indent=2) if opts.as_json else format_doctor_text(report)
    return text + "\n", "", 0


# END_BLOCK_LOCAL_DOCTOR_CLI


# START_BLOCK_COMPARE_EXPORT_CLI
def _load_compare_module() -> Any:
    """Load the registered compare profile module strictly via ``mcp_core.sources``."""
    return importlib.import_module(BY_NAME["compare"].module)


def _read_basket_plan(path: str, compare_mod: Any) -> Any:
    with pathlib.Path(path).open("rb") as stream:
        raw = stream.read(65537)
    if len(raw) > 65536:
        raise ValueError("basket exceeds 64 KiB")
    plan = compare_mod.BasketPlan.model_validate_json(raw)
    compare_mod.validate_basket_items([line.query for line in plan.items])
    return plan


def run_compare_cli(argv: list[str]) -> tuple[str, str, int]:
    """Run ``compare_prices``/``compare_basket`` (or read JSON) and format as table/markdown/csv/json."""
    parser = _QuietParser(prog="marketplace-mcp compare", description="Compare prices or export comparison JSON.")
    parser.add_argument("queries", nargs="*", help="Product query (or 2..15 queries with --basket).")
    parser.add_argument("--basket", action="store_true", help="Compare a multi-item shopping basket (2..15 queries).")
    parser.add_argument(
        "--basket-lines",
        metavar="PATH",
        help="Price a JSON grocery plan in whole sale units (default sources: @grocery).",
    )
    parser.add_argument("--format", dest="fmt", default="table", choices=("table", "markdown", "csv", "json"))
    parser.add_argument("--sources", default=None, help="Comma-separated sources or @category presets.")
    parser.add_argument("--limit", type=int, default=5, help="Offers per marketplace (1..20).")
    parser.add_argument("--in-stock-only", action="store_true")
    parser.add_argument("--sort-by", default="price", choices=("price", "unit_price"))
    parser.add_argument("--eur-rub-rate", type=float, default=None)
    parser.add_argument(
        "--from-json", default=None, help="Format an existing CompareResponse/BasketResponse JSON file."
    )
    opts, out, err, code = _parse_args(parser, argv)
    if opts is None:
        return out, err, code

    for flag, path in (("--from-json", opts.from_json), ("--basket-lines", opts.basket_lines)):
        if path is not None and not path.strip():
            return "", f"compare: {flag} requires a non-empty path\n", 2
    if not 1 <= opts.limit <= 20:
        return "", "compare: --limit must be in 1..20\n", 2
    source_list = None
    if opts.sources is not None:
        source_list = [s.strip() for s in opts.sources.split(",") if s.strip()]
        if not source_list:
            return "", "compare: --sources requires at least one source or preset\n", 2

    compare_mod = _load_compare_module()
    payload: Any
    is_basket = opts.basket or opts.basket_lines is not None
    if opts.basket_lines is not None:
        if opts.queries or opts.basket or opts.from_json is not None or opts.sort_by != "price":
            return "", "invalid basket: use --basket-lines alone with --sort-by price and --limit 1..20\n", 2
        try:
            plan = _read_basket_plan(opts.basket_lines, compare_mod)
        except (OSError, ValueError):
            return (
                "",
                "invalid basket: expected a JSON plan with 2..15 distinct queries, positive quantities and valid units\n",
                2,
            )
        sources = ["@grocery"] if source_list is None else source_list
        if any(s not in (*CATEGORY_PRESETS["grocery"], "@grocery") for s in sources):
            return "", "invalid basket: choose grocery sources or @grocery\n", 2
        try:
            payload = asyncio.run(
                compare_mod.compare_basket(
                    items=plan.items,
                    sources=sources,
                    per_source_limit=opts.limit,
                    in_stock_only=opts.in_stock_only,
                    sort_by=opts.sort_by,
                    eur_rub_rate=opts.eur_rub_rate,
                    use_online_tiers=plan.use_online_tiers,
                )
            )
        except Exception as exc:
            from mcp_core.redact import redact_error_text

            return "", f"compare failed: {redact_error_text(str(exc))}\n", 1
    elif opts.from_json is not None:
        try:
            raw = pathlib.Path(opts.from_json).read_text(encoding="utf-8")
            payload = json.loads(raw)
        except (OSError, ValueError) as exc:
            return "", f"compare export error: {exc}\n", 2
        if isinstance(payload, dict) and "single_store_totals" in payload:
            is_basket = True
    else:
        if is_basket and len(opts.queries) < 2:
            return "", "compare --basket requires at least 2 item queries\n", 2
        if not is_basket and not opts.queries:
            return "", "compare requires a product query (or --from-json PATH)\n", 2
        try:
            if is_basket:
                payload = asyncio.run(
                    compare_mod.compare_basket(
                        items=list(opts.queries),
                        sources=source_list,
                        per_source_limit=opts.limit,
                        in_stock_only=opts.in_stock_only,
                        sort_by=opts.sort_by,
                        eur_rub_rate=opts.eur_rub_rate,
                    )
                )
            else:
                payload = asyncio.run(
                    compare_mod.compare_prices(
                        query=" ".join(opts.queries),
                        per_source_limit=opts.limit,
                        sources=source_list,
                        in_stock_only=opts.in_stock_only,
                        sort_by=opts.sort_by,
                        eur_rub_rate=opts.eur_rub_rate,
                    )
                )
        except Exception as exc:
            from mcp_core.redact import redact_error_text

            return "", f"compare failed: {redact_error_text(str(exc))}\n", 1

    rendered = compare_mod.render_compare_export(payload, fmt=opts.fmt, is_basket=is_basket)
    return rendered + ("" if rendered.endswith("\n") else "\n"), "", 0


# END_BLOCK_COMPARE_EXPORT_CLI


# START_BLOCK_WATCHLIST_CLI
def run_watchlist_cli(argv: list[str]) -> tuple[str, str, int]:
    """Manage opt-in local SQLite price watches (``list`` / ``add`` / ``remove``)."""
    from mcp_core.watchlist import add_watch, list_watches, remove_watch

    # The one-shot scan has its own parser in run_read_cli, separate from local list management.
    parser = _QuietParser(
        prog="marketplace-mcp watchlist",
        description="Opt-in local SQLite price-drop watchlist.",
        epilog="Scan one batch with marketplace-mcp watchlist check. For filters and paging, see watchlist check --help.",
    )
    sub = parser.add_subparsers(dest="verb", required=True)

    p_list = sub.add_parser("list", help="List saved price watches (zero disk writes when unset).")
    p_list.add_argument("--db", default=None)
    p_list.add_argument("--json", dest="as_json", action="store_true")

    p_add = sub.add_parser("add", help="Add a price watch (requires --db or MCP_PRICE_HISTORY_DB).")
    p_add.add_argument("query")
    p_add.add_argument("--target", type=float, required=True, help="Target price in RUB.")
    p_add.add_argument("--sources", default=None)
    p_add.add_argument("--sort-by", default="price", choices=("price", "unit_price"))
    p_add.add_argument("--url", default=None)
    p_add.add_argument("--note", default="")
    p_add.add_argument("--db", default=None)
    p_add.add_argument("--json", dest="as_json", action="store_true")

    p_rm = sub.add_parser("remove", help="Remove one watch by id.")
    p_rm.add_argument("watch_id", type=int)
    p_rm.add_argument("--db", default=None)
    p_rm.add_argument("--json", dest="as_json", action="store_true")

    opts, out, err, code = _parse_args(parser, argv)
    if opts is None:
        return out, err, code

    try:
        if opts.verb == "list":
            res: Any = list_watches(db_path=opts.db)
        elif opts.verb == "add":
            srcs = [s.strip() for s in opts.sources.split(",") if s.strip()] if opts.sources else None
            res = add_watch(
                opts.db,
                query=opts.query,
                target_price_rub=opts.target,
                sources=srcs,
                sort_by=opts.sort_by,
                url=opts.url,
                note=opts.note,
            )
        else:
            res = remove_watch(opts.db, opts.watch_id)
    except ValueError as exc:
        return "", f"watchlist error: {exc}\n", 2

    if opts.as_json:
        return json.dumps(dataclasses.asdict(res), indent=2, ensure_ascii=False) + "\n", "", 0 if res.ok else 1
    if opts.verb == "list":
        if not res.watches:
            note = f"{res.warning}\n" if res.warning else "No watches stored.\n"
            return note, "", 0 if res.ok else 1
        lines = [
            f"#{w.watch_id}  {w.query}  <= {w.target_price_rub:g} ₽"
            + (f"  [{','.join(w.sources)}]" if w.sources else "")
            for w in res.watches
        ]
        err_text = f"{res.warning}\n" if res.warning else ""
        return "\n".join(lines) + "\n", err_text, 0 if res.ok else 1
    if opts.verb == "add":
        if res.watch is not None:
            return f"Added watch #{res.watch.watch_id}: {res.watch.query} <= {res.watch.target_price_rub:g} ₽\n", "", 0
        return "", f"{res.warning or 'watchlist write failed'}\n", 1
    return (
        f"Removed watch #{res.watch_id}: {res.removed}\n",
        (f"{res.warning}\n" if res.warning else ""),
        0 if res.ok else 1,
    )


# END_BLOCK_WATCHLIST_CLI
