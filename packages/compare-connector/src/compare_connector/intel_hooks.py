"""Non-mutating intelligence hooks and opt-in local watchlist MCP adapter for compare-connector.

Bridges ``query_norm``, ``code_lookup``, ``conditional_summary``, and
``mcp_core.watchlist`` into ``compare_connector.server`` while keeping
``server.py`` compact (<= 1200 lines) and leaving everyday RUB ranking untouched.
"""
# START_MODULE_CONTRACT
# PURPOSE: Enrich CompareResponse with non-ranking code/query/conditional diagnostics and expose typed opt-in local watchlist operations.
# SCOPE: Pure response enrichment (never mutates cheapest/offers order or violates ANSWER_CHAR_LIMIT) and thin typed adapter over mcp_core.watchlist.
# DEPENDS: pydantic; mcp_core.errors,watchlist; compare_connector.code_lookup,conditional_summary,decide,models_output,query_norm; stdlib typing.
# LINKS: M-COMPARE; M-COMPARE-CODE-LOOKUP; M-COMPARE-QUERY-NORM; M-COMPARE-CONDITIONAL-SUMMARY; M-PRICE-WATCHLIST; R-COMPARE-CODE-LOOKUP; R-COMPARE-QUERY-NORM; R-COMPARE-CONDITIONAL-SUMMARY; R-PRICE-WATCHLIST.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# WatchItemOut: Pydantic projection of mcp_core.watchlist.WatchItem.
# WatchAlertOut: Pydantic projection of mcp_core.watchlist.WatchAlert.
# WatchlistResponse: Structured response returned by compare_watchlist.
# enrich_compare_response: Append non-ranking code_lookup, query_norm and conditional_summary diagnostics within ANSWER_CHAR_LIMIT.
# run_watchlist_action: Execute list/add/remove/evaluate against opt-in local mcp_core.watchlist.
# END_MODULE_MAP

from __future__ import annotations

import json
from typing import Literal

from mcp_core.errors import BadRequestError
from mcp_core.watchlist import (
    WatchAlert,
    WatchItem,
    add_watch,
    evaluate_watch,
    list_watches,
    remove_watch,
)
from pydantic import BaseModel, Field

from compare_connector.code_lookup import DetectedCode, classify_code_matches
from compare_connector.conditional_summary import summarize_conditional_savings
from compare_connector.decide import ANSWER_CHAR_LIMIT, _select_comparable
from compare_connector.models_output import CompareResponse
from compare_connector.query_norm import QueryAnalysis

__all__ = [
    "WatchAlertOut",
    "WatchItemOut",
    "WatchlistResponse",
    "enrich_compare_response",
    "render_compare_export",
    "run_watchlist_action",
]


# START_BLOCK_MODELS
class WatchItemOut(BaseModel):
    """One saved local price-drop watch entry (zero PII)."""

    watch_id: int = Field(description="Local SQLite watch identifier.")
    query: str = Field(description="Watched product query.")
    target_price_rub: float = Field(description="Alert threshold in everyday RUB.")
    sources: list[str] | None = Field(default=None, description="Optional marketplace source allowlist.")
    sort_by: str = Field(default="price", description="Ranking mode ('price' or 'unit_price').")
    url: str | None = Field(default=None, description="Optional public HTTPS reference link.")
    note: str = Field(default="", description="Optional operator note.")
    created_at_utc: str = Field(description="UTC ISO-8601 creation timestamp.")
    updated_at_utc: str = Field(description="UTC ISO-8601 last-update timestamp.")


class WatchAlertOut(BaseModel):
    """Pure alert evaluation comparing a current best offer against a watch threshold and history."""

    watch_id: int = Field(description="Watch identifier evaluated (0 for inline evaluation).")
    query: str = Field(description="Product query evaluated.")
    target_price_rub: float = Field(description="Target threshold in RUB.")
    triggered: bool = Field(description="True when below_target or new_all_time_low triggered.")
    reasons: list[str] = Field(
        default_factory=list, description="Triggered reasons ('below_target', 'new_all_time_low')."
    )
    current_best_rub: float | None = Field(default=None, description="Evaluated current everyday RUB price.")
    current_source: str = Field(default="", description="Canonical source of the current offer.")
    current_title: str = Field(default="", description="Title of the current offer.")
    current_url: str = Field(default="", description="Sanitized public HTTPS link of the current offer.")
    delta_to_target_rub: float | None = Field(default=None, description="current_best_rub minus target_price_rub.")
    historical_min_rub: float | None = Field(default=None, description="Historical minimum RUB price, if provided.")
    drop_from_history_pct: float | None = Field(default=None, description="Percentage drop below historical_min_rub.")
    evaluated_at_utc: str = Field(description="UTC ISO-8601 evaluation timestamp.")


class WatchlistResponse(BaseModel):
    """Structured response for the opt-in local SQLite price-drop watchlist tool."""

    action: Literal["list", "add", "remove", "evaluate"] = Field(description="Watchlist action performed.")
    ok: bool = Field(default=True, description="True when the operation completed without DB errors.")
    enabled: bool = Field(
        default=False,
        description="True when MCP_PRICE_HISTORY_DB or MARKETPLACE_PRICE_HISTORY_DB is configured.",
    )
    watches: list[WatchItemOut] = Field(default_factory=list, description="Saved watches (for list action).")
    watch: WatchItemOut | None = Field(default=None, description="Created watch (for add action).")
    removed: bool | None = Field(default=None, description="Whether watch_id existed and was deleted (for remove).")
    alert: WatchAlertOut | None = Field(default=None, description="Evaluation alert result (for evaluate action).")
    warning: str | None = Field(default=None, description="Redacted status or error note, if any.")


def _watch_to_out(item: WatchItem) -> WatchItemOut:
    return WatchItemOut(
        watch_id=item.watch_id,
        query=item.query,
        target_price_rub=item.target_price_rub,
        sources=list(item.sources) if item.sources is not None else None,
        sort_by=item.sort_by,
        url=item.url,
        note=item.note,
        created_at_utc=item.created_at_utc,
        updated_at_utc=item.updated_at_utc,
    )


def _alert_to_out(alert: WatchAlert) -> WatchAlertOut:
    return WatchAlertOut(
        watch_id=alert.watch_id,
        query=alert.query,
        target_price_rub=alert.target_price_rub,
        triggered=alert.triggered,
        reasons=list(alert.reasons),
        current_best_rub=alert.current_best_rub,
        current_source=alert.current_source,
        current_title=alert.current_title,
        current_url=alert.current_url,
        delta_to_target_rub=alert.delta_to_target_rub,
        historical_min_rub=alert.historical_min_rub,
        drop_from_history_pct=alert.drop_from_history_pct,
        evaluated_at_utc=alert.evaluated_at_utc,
    )


# END_BLOCK_MODELS


# START_BLOCK_ENRICHMENT
def enrich_compare_response(
    response: CompareResponse,
    query_analysis: QueryAnalysis,
    detected_code: DetectedCode | None,
    *,
    in_stock_only: bool,
    fit_answer: bool,
) -> CompareResponse:
    """Append non-ranking code/query/conditional diagnostics without altering everyday ranking."""
    code_report = classify_code_matches(detected_code, response.offers)
    cond_offers = (
        _select_comparable(response.query, list(response.offers))[0]
        if response.cheapest_comparable is not None and response.query
        else response.offers
    )
    cond_summary = summarize_conditional_savings(
        cond_offers,
        everyday_cheapest=response.cheapest_comparable or response.cheapest,
        in_stock_only=in_stock_only,
    )
    extra: list[str] = list(code_report.warnings)
    if query_analysis.alternate_queries:
        extra.append("info:query_alternates: " + ", ".join(query_analysis.alternate_queries[:3]))
    if cond_summary.conditional_cheapest is not None and cond_summary.caveat:
        extra.append(f"info:conditional_savings: {cond_summary.caveat}")
    if not extra:
        return response

    existing = set(response.warnings)
    additions = [w for w in extra if w not in existing]
    if not additions:
        return response

    if fit_answer:
        current_len = len(response.model_dump_json())
        accepted: list[str] = []
        for note in additions:
            note_cost = len(json.dumps(note, ensure_ascii=False)) + 2
            if current_len + note_cost <= ANSWER_CHAR_LIMIT:
                accepted.append(note)
                current_len += note_cost
        additions = accepted

    if not additions:
        return response
    return response.model_copy(update={"warnings": [*response.warnings, *additions]})


# END_BLOCK_ENRICHMENT


# START_BLOCK_WATCHLIST_ADAPTER
def run_watchlist_action(
    action: Literal["list", "add", "remove", "evaluate"],
    *,
    query: str | None = None,
    target_price_rub: float | None = None,
    sources: list[str] | None = None,
    sort_by: Literal["price", "unit_price"] = "price",
    product_link: str | None = None,
    note: str = "",
    watch_id: int | None = None,
    current_best_rub: float | None = None,
    current_source: str = "",
    current_title: str = "",
    current_link: str = "",
    historical_min_rub: float | None = None,
) -> WatchlistResponse:
    """Dispatch one local opt-in watchlist action and translate validation errors to BadRequestError."""
    try:
        if action == "list":
            listed = list_watches()
            return WatchlistResponse(
                action="list",
                ok=listed.ok,
                enabled=listed.enabled,
                watches=[_watch_to_out(w) for w in listed.watches],
                warning=listed.warning,
            )
        if action == "add":
            if not query or target_price_rub is None:
                raise BadRequestError("action='add' requires both query and target_price_rub")
            written = add_watch(
                None,
                query=query,
                target_price_rub=target_price_rub,
                sources=sources,
                sort_by=sort_by,
                url=product_link,
                note=note,
            )
            return WatchlistResponse(
                action="add",
                ok=written.ok,
                enabled=written.watch is not None or not (written.warning or "").startswith("watchlist_disabled:"),
                watch=_watch_to_out(written.watch) if written.watch is not None else None,
                warning=written.warning,
            )
        if action == "remove":
            if watch_id is None:
                raise BadRequestError("action='remove' requires watch_id")
            removed = remove_watch(None, watch_id)
            return WatchlistResponse(
                action="remove",
                ok=removed.ok,
                enabled=not (removed.warning or "").startswith("watchlist_disabled:"),
                removed=removed.removed,
                warning=removed.warning,
            )
        if action == "evaluate":
            target_watch: WatchItem | dict[str, object]
            enabled = False
            if watch_id is not None and (query is None or target_price_rub is None):
                listed = list_watches()
                enabled = listed.enabled
                matched = next((w for w in listed.watches if w.watch_id == watch_id), None)
                if matched is None:
                    raise BadRequestError(f"watch_id {watch_id} not found in local watchlist")
                target_watch = matched
            else:
                if not query or target_price_rub is None:
                    raise BadRequestError("action='evaluate' requires watch_id or both query and target_price_rub")
                target_watch = {
                    "watch_id": watch_id if watch_id is not None else 1,
                    "query": query,
                    "target_price_rub": target_price_rub,
                    "sources": sources,
                }
            alert = evaluate_watch(
                target_watch,
                current_best_rub=current_best_rub,
                current_source=current_source,
                current_title=current_title,
                current_url=current_link,
                historical_min_rub=historical_min_rub,
            )
            return WatchlistResponse(
                action="evaluate",
                ok=True,
                enabled=enabled,
                alert=_alert_to_out(alert),
            )
    except ValueError as exc:
        raise BadRequestError(str(exc)) from exc
    raise BadRequestError(f"unsupported watchlist action: {action!r}")


# END_BLOCK_WATCHLIST_ADAPTER


# START_BLOCK_EXPORT_DISPATCH
def render_compare_export(payload: object, *, fmt: str, is_basket: bool = False) -> str:
    """Format a CompareResponse/BasketResponse model or dict as table/markdown/csv/json."""
    from compare_connector.export import (
        format_basket_csv,
        format_basket_markdown,
        format_basket_table,
        format_compare_csv,
        format_compare_markdown,
        format_compare_table,
    )

    if fmt == "json":
        dump = getattr(payload, "model_dump_json", None)
        return dump(indent=2) if callable(dump) else json.dumps(payload, indent=2, ensure_ascii=False)
    table = (
        {"markdown": format_basket_markdown, "csv": format_basket_csv, "table": format_basket_table}
        if is_basket
        else {"markdown": format_compare_markdown, "csv": format_compare_csv, "table": format_compare_table}
    )
    return table[fmt](payload)  # type: ignore[arg-type]


# END_BLOCK_EXPORT_DISPATCH
