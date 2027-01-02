"""Pure structured exporters for compare_prices and compare_basket results.

Formats either Pydantic response models or plain dictionaries into Markdown,
RFC-4180 CSV, or aligned plain-text CLI tables while enforcing security and
data-truth invariants:
- CSV formula injection neutralization (prefixing cells starting with ``=``,
  ``+``, ``-``, ``@``, ``\\t``, ``\\r`` after optional whitespace with ``'``).
- Markdown table/HTML/control/bidi escaping and safe HTTP(S)-only link rendering.
- Missing/invalid prices always render as ``—`` (never ``0``).
- Unit prices (``₽/кг``, ``₽/л``, ``₽/шт``, ``₽/м²``) and customs landed prices
  render cleanly when present.
"""

# START_MODULE_CONTRACT
# PURPOSE: Format compare_prices and compare_basket models/dicts into safe Markdown, CSV and CLI table strings.
# SCOPE: Pure formatting, CSV formula-injection neutralization, Markdown escaping, safe price/unit/customs display.
# DEPENDS: compare_connector.checkout_export, conditional_summary; stdlib collections.abc, csv, io, math, re, typing, urllib.parse.
# LINKS: M-COMPARE-EXPORT; M-COMPARE; M-CHECKOUT-EXPORT; R-COMPARE-EXPORT.compare-formats; R-COMPARE-EXPORT.basket-formats; R-COMPARE-EXPORT.security-escaping; R-NO-FABRICATION.
#        M-COMPARE-CONDITIONAL-SUMMARY; R-YANDEX-PAY-WORDING.text.
# KEYWORDS: Yandex Pay, grocery discounts, first order, conditional price.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _fmt_conditional: Use the same source-aware labels for a separate amount and a conditional-only native price.
# sanitize_csv_cell: Neutralize CSV formula injection (=, +, -, @, tab, CR after optional whitespace) and flatten newlines.
# escape_markdown_cell: Escape Markdown table/link/HTML delimiters and strip control/bidi characters.
# format_compare_markdown: Render compare_prices response as a safe Markdown report with offers table.
# format_compare_csv: Render compare_prices offers as formula-safe RFC-4180 CSV.
# format_compare_table: Render compare_prices response as an aligned monospace CLI table.
# format_basket_markdown: Show checkout ids, actual purchase costs, partial coverage and estimates.
# format_basket_csv: Render compare_basket items as formula-safe RFC-4180 CSV.
# format_basket_table: Render compare_basket response as an aligned monospace CLI table.
# END_MODULE_MAP

from __future__ import annotations

import csv
import io
import math
import re
from collections.abc import Mapping, Sequence
from typing import Any
from urllib.parse import urlsplit

from compare_connector.checkout_export import checkout_text, shelf_text
from compare_connector.conditional_summary import format_condition_label

EM_DASH = "—"

_CSV_FORMULA_PREFIXES = frozenset({"=", "+", "-", "@", "\t", "\r"})
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_CONTROL_AND_BIDI_RE = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u00ad\u034f\u061c\u180b-\u180e\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff\ufe00-\ufe0f\U000e0100-\U000e01ef]"
)
_LINEBREAK_RE = re.compile(r"[\r\n]+")
_MULTI_SPACE_RE = re.compile(r" {2,}")

_UNIT_LABELS: dict[str, str] = {"kg": "₽/кг", "l": "₽/л", "pcs": "₽/шт", "m2": "₽/м²", "m": "₽/м", "pack": "₽/уп"}

__all__ = [
    "EM_DASH",
    "escape_markdown_cell",
    "format_basket_csv",
    "format_basket_markdown",
    "format_basket_table",
    "format_compare_csv",
    "format_compare_markdown",
    "format_compare_table",
    "sanitize_csv_cell",
]


# START_BLOCK_SANITIZATION_AND_VALUE_FORMATTING


def _as_dict(obj: Any) -> dict[str, Any]:
    if obj is None:
        return {}
    if hasattr(obj, "model_dump"):
        dumped = obj.model_dump(mode="python")
        if isinstance(dumped, dict):
            return dumped
    if isinstance(obj, Mapping):
        return dict(obj)
    raise TypeError(f"expected Pydantic model or mapping, got {type(obj).__name__}")


def _clean_plain_text(value: object) -> str:
    if value is None:
        return ""
    text = _CONTROL_AND_BIDI_RE.sub("", _ANSI_ESCAPE_RE.sub("", str(value)))
    return _MULTI_SPACE_RE.sub(" ", _LINEBREAK_RE.sub(" ", text).replace("\t", " ")).strip()


# START_CONTRACT: sanitize_csv_cell
# PURPOSE: Neutralize spreadsheet formula injection and flatten unsafe CR/LF/NUL bytes in one CSV cell.
# INPUTS: Arbitrary cell value converted to string.
# OUTPUTS: Safe single-line CSV cell string; dangerous prefixes (=, +, -, @, tab, CR after optional whitespace) are prefixed with "'".
# SIDE_EFFECTS: None.
# END_CONTRACT: sanitize_csv_cell
def sanitize_csv_cell(value: object) -> str:
    """Prefix spreadsheet-formula triggers with ``'`` and remove CR/LF/NUL hazards."""
    if value is None:
        return EM_DASH
    raw = str(value)
    cleaned = _LINEBREAK_RE.sub(" ", _CONTROL_AND_BIDI_RE.sub("", _ANSI_ESCAPE_RE.sub("", raw)))
    probes = (raw, raw.lstrip(), cleaned, cleaned.lstrip())
    if any(p and p[0] in _CSV_FORMULA_PREFIXES for p in probes):
        return "'" + cleaned
    return cleaned


def escape_markdown_cell(value: object) -> str:
    """Escape Markdown table pipes, HTML tags, links, backticks, newlines and bidi/control chars."""
    cleaned = _clean_plain_text(value)
    if not cleaned:
        return EM_DASH
    return (
        cleaned.replace("\\", "\\\\")
        .replace("|", "\\|")
        .replace("[", "\\[")
        .replace("]", "\\]")
        .replace("`", "\\`")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def _safe_http_url(raw: object) -> str | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text or any(ord(ch) < 0x21 or ord(ch) == 0x7F for ch in text) or _CONTROL_AND_BIDI_RE.search(text):
        return None
    try:
        parts = urlsplit(text)
    except ValueError:
        return None
    if parts.scheme.lower() not in {"http", "https"} or not parts.hostname:
        return None
    if parts.username is not None or parts.password is not None:
        return None
    return text


def _markdown_link(raw_url: object, label: str = "link") -> str:
    safe = _safe_http_url(raw_url)
    if safe is None:
        return EM_DASH
    encoded = safe.replace("(", "%28").replace(")", "%29").replace("|", "%7C").replace(" ", "%20")
    return f"[{label}]({encoded})"


def _finite_float(value: object, *, allow_zero: bool = False) -> float | None:
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        num = float(value)
    except OverflowError:
        return None
    if not math.isfinite(num):
        return None
    return num if (num >= 0 if allow_zero else num > 0) else None


def _fmt_num(num: float, *, spaced: bool) -> str:
    rounded = round(num, 2)
    if rounded == int(rounded):
        return f"{int(rounded):,}".replace(",", " ") if spaced else str(int(rounded))
    return f"{rounded:,.2f}".replace(",", " ") if spaced else f"{rounded:.2f}"


def _fmt_rub(value: object, *, spaced: bool = True, allow_zero: bool = False) -> str:
    num = _finite_float(value, allow_zero=allow_zero)
    if num is None:
        return EM_DASH
    return f"{_fmt_num(num, spaced=True)} ₽" if spaced else _fmt_num(num, spaced=False)


def _fmt_duty_csv(value: object) -> str:
    num = _finite_float(value, allow_zero=True)
    return _fmt_num(num, spaced=False) if num is not None else EM_DASH


def _fmt_unit_price(offer: Mapping[str, Any], *, spaced: bool) -> str:
    price = _finite_float(offer.get("unit_price_rub"))
    if price is None:
        return EM_DASH
    raw_unit, raw_label = offer.get("unit_price_unit"), offer.get("unit_price_label")
    if isinstance(raw_unit, str) and raw_unit.strip():
        unit_key = raw_unit.strip().lower()
        label = _UNIT_LABELS.get(unit_key, f"₽/{_clean_plain_text(unit_key)}")
    elif isinstance(raw_label, str) and raw_label.strip():
        label = _clean_plain_text(raw_label)
    else:
        label = "₽/ед."
    return f"{_fmt_num(price, spaced=spaced)} {label}"


def _fmt_landed(offer: Mapping[str, Any]) -> str:
    landed = _finite_float(offer.get("landed_price_rub"))
    if landed is None:
        return EM_DASH
    base = f"{_fmt_num(landed, spaced=True)} ₽"
    duty = _finite_float(offer.get("customs_duty_rub"), allow_zero=True)
    if duty is None:
        return base
    return f"{base} (0 ₽ duty)" if duty == 0 else f"{base} (+{_fmt_num(duty, spaced=True)} ₽)"


def _fmt_conditional(offer: Mapping[str, Any], *, spaced: bool) -> str:
    source = str(offer.get("source") or "").strip().lower()
    subscription = "subscription"
    if source in {"yandex_market", "yandex_eda", "lavka"}:
        subscription = format_condition_label(source, "subscription")
    sub = _finite_float(offer.get("price_with_subscription_rub"))
    if sub is not None:
        return f"{_fmt_num(sub, spaced=spaced)} ₽ ({subscription})"
    currency = str(offer.get("currency") or "rub").strip().lower()
    native = _finite_float(offer.get("price_native"))
    price_rub = _finite_float(offer.get("price_rub"))
    price_kind = str(offer.get("price_kind") or "").strip().lower()
    if currency != "rub" and native is not None:
        return f"{_fmt_num(native, spaced=spaced)} {currency.upper()}"
    if price_kind == "subscription":
        price_kind = subscription
    if native is not None and price_kind and price_kind != "regular":
        return f"{_fmt_num(native, spaced=spaced)} ₽ ({_clean_plain_text(price_kind)})"
    if native is not None and price_rub is None:
        return f"{_fmt_num(native, spaced=spaced)} ₽ (conditional)"
    return EM_DASH


def _fmt_stock(value: object) -> str:
    return "yes" if value is True else ("no" if value is False else EM_DASH)


def _fmt_rating(offer: Mapping[str, Any]) -> str:
    rating = _finite_float(offer.get("rating"))
    if rating is None or rating > 5.0:
        return EM_DASH
    count = offer.get("rating_count")
    if isinstance(count, int) and not isinstance(count, bool) and count >= 0:
        return f"{rating:.1f} ({count})"
    return f"{rating:.1f}"


def _truncate(text: str, max_len: int) -> str:
    return text if (max_len < 4 or len(text) <= max_len) else text[: max_len - 1].rstrip() + "…"


def _render_aligned_table(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    widths = [len(h) for h in headers]
    for row in rows:
        for idx, cell in enumerate(row):
            widths[idx] = max(widths[idx], len(cell))
    sep = "-+-".join("-" * w for w in widths)
    lines = [" | ".join(h.ljust(widths[i]) for i, h in enumerate(headers)), sep]
    lines.extend(" | ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)) for row in rows)
    return "\n".join(lines)


def _write_csv(headers: Sequence[str], rows: Sequence[Sequence[object]]) -> str:
    buf = io.StringIO(newline="")
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(headers)
    for row in rows:
        writer.writerow([sanitize_csv_cell(cell) for cell in row])
    return buf.getvalue()


# END_BLOCK_SANITIZATION_AND_VALUE_FORMATTING

# START_BLOCK_COMPARE_EXPORTERS


def format_compare_markdown(response: Any) -> str:
    """Format a ``compare_prices`` Pydantic model or dict as Markdown."""
    data = _as_dict(response)
    offers = [_as_dict(o) for o in (data.get("offers") or ())]
    status = "complete" if data.get("complete") else "partial"
    lines = [
        f"## Price Comparison: {escape_markdown_cell(data.get('query') or '')}",
        f"- Coverage: {status} | Offers: {len(offers)} | Spread: {_fmt_rub(data.get('price_spread_rub'), allow_zero=True)}",
    ]
    if data.get("cheapest_comparable"):
        best = _as_dict(data["cheapest_comparable"])
        lines.append(
            f"- Cheapest comparable: {escape_markdown_cell(best.get('source'))} — {_fmt_rub(best.get('price_rub'))}"
        )
    lines.extend(f"- {line}" for line in shelf_text(data))
    lines.extend(
        [
            "",
            "| # | Source | Title | Price | Unit Price | Landed / Customs | Conditional / Native | Stock | Link |",
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
    )
    for idx, offer in enumerate(offers, start=1):
        row = (
            str(idx),
            escape_markdown_cell(offer.get("source")),
            escape_markdown_cell(offer.get("title")),
            _fmt_rub(offer.get("price_rub")),
            escape_markdown_cell(_fmt_unit_price(offer, spaced=True)),
            escape_markdown_cell(_fmt_landed(offer)),
            escape_markdown_cell(_fmt_conditional(offer, spaced=True)),
            _fmt_stock(offer.get("in_stock")),
            _markdown_link(offer.get("url")),
        )
        lines.append("| " + " | ".join(row) + " |")
    return "\n".join(lines)


def format_compare_csv(response: Any) -> str:
    """Format a ``compare_prices`` Pydantic model or dict as formula-safe CSV."""
    data = _as_dict(response)
    headers = (
        "rank",
        "source",
        "title",
        "price_rub",
        "unit_price",
        "landed_price_rub",
        "customs_duty_rub",
        "conditional_price",
        "in_stock",
        "rating",
        "url",
    )
    rows: list[list[object]] = []
    for idx, raw_offer in enumerate(data.get("offers") or (), start=1):
        offer = _as_dict(raw_offer)
        rows.append(
            [
                str(idx),
                str(offer.get("source") or EM_DASH),
                str(offer.get("title") or EM_DASH),
                _fmt_rub(offer.get("price_rub"), spaced=False),
                _fmt_unit_price(offer, spaced=False),
                _fmt_rub(offer.get("landed_price_rub"), spaced=False),
                _fmt_duty_csv(offer.get("customs_duty_rub")),
                _fmt_conditional(offer, spaced=False),
                _fmt_stock(offer.get("in_stock")),
                _fmt_rating(offer),
                _safe_http_url(offer.get("url")) or EM_DASH,
            ]
        )
    return _write_csv(headers, rows)


def format_compare_table(response: Any, *, max_title_len: int = 48) -> str:
    """Format a ``compare_prices`` Pydantic model or dict as an aligned CLI table."""
    data = _as_dict(response)
    offers = [_as_dict(o) for o in (data.get("offers") or ())]
    rows = [
        [
            str(idx),
            _clean_plain_text(o.get("source")) or EM_DASH,
            _truncate(_clean_plain_text(o.get("title")) or EM_DASH, max_title_len),
            _fmt_rub(o.get("price_rub")),
            _fmt_unit_price(o, spaced=True),
            _fmt_landed(o),
            _fmt_stock(o.get("in_stock")),
        ]
        for idx, o in enumerate(offers, start=1)
    ]
    query = _clean_plain_text(data.get("query")) or EM_DASH
    status = "complete" if data.get("complete") else "partial"
    head = f"Compare: {query} [{status}, {len(offers)} offers, spread {_fmt_rub(data.get('price_spread_rub'), allow_zero=True)}]"
    head = "\n".join([head, *shelf_text(data)])
    return head + "\n" + _render_aligned_table(("#", "Source", "Title", "Price", "Unit Price", "Landed", "Stock"), rows)


# END_BLOCK_COMPARE_EXPORTERS

# START_BLOCK_BASKET_EXPORTERS


def _store_label(row: Mapping[str, Any]) -> str:
    source = _clean_plain_text(row.get("source")) or EM_DASH
    key = _clean_plain_text(row.get("store_key"))
    return f"{source}:{key}" if key else source


def _single_store_label(data: Mapping[str, Any]) -> str:
    source = data.get("best_single_store")
    totals = data.get("single_store_totals")
    if source and totals:
        first = _as_dict(totals[0])
        if first.get("source") == source and first.get("complete_coverage"):
            return _store_label(first)
    return _clean_plain_text(source) or EM_DASH


def _basket_price(best: Mapping[str, Any]) -> str:
    quote = _as_dict(best.get("purchase"))
    if not quote:
        return _fmt_rub(best.get("price_rub"))
    amount = _fmt_rub(quote.get("line_total_rub"))
    unit = quote.get("unit")
    sale = "steps" if quote.get("basis") == "weight_step" else "packs"
    details = [f"{quote.get('sale_units')} {sale}", f"{quote.get('purchased_quantity')} {unit}"]
    if quote.get("surplus"):
        details.append(f"+{quote['surplus']} {unit}")
    if quote.get("applied_min_qty"):
        details.append(f"online {quote['applied_min_qty']}+")
    if quote.get("substitutions"):
        details.append("substitution")
    if best.get("in_stock") is None:
        details.append("stock unknown")
    prefix = "≈" if quote.get("estimated") else ""
    return _clean_plain_text(f"{prefix}{amount} ({'; '.join(details)})")


def _split_label(data: Mapping[str, Any]) -> str:
    amount = _fmt_rub(data.get("split_basket_total_rub"))
    if data.get("split_complete") is not False:
        return amount
    rows = data.get("items") or []
    if any(str(w).startswith("info:basket_trimmed:") for w in data.get("warnings") or ()):
        return f"partial: {amount}"
    matched = sum(1 for row in rows if _as_dict(row).get("best_offer"))
    return f"partial {matched}/{len(rows)}: {amount}"


def _basket_scope(data: Mapping[str, Any]) -> str:
    # A split basket can cover every item even when some stores did not respond.
    incomplete_item = any(_as_dict(item).get("complete") is False for item in data.get("items") or ())
    if (
        data.get("complete") is False
        or incomplete_item
        or any(
            isinstance(note, str) and note.startswith(("partial:", "source_paused:"))
            for note in data.get("warnings") or ()
        )
    ):
        return "Incomplete comparison (responding sources only). "
    return ""


def _basket_caveats(data: Mapping[str, Any]) -> list[str]:
    return [
        _clean_plain_text(warning)
        for warning in data.get("warnings") or ()
        if isinstance(warning, str)
        and warning.startswith(
            (
                "estimated_weight:",
                "source_paused:",
                "store_unconfirmed:",
                "store_unknown:",
                "substitution:",
                "stock_conflict:",
                "stock_unknown:",
                "unmatched_items:",
                "info:basket_trimmed:",
            )
        )
    ]


def format_basket_markdown(response: Any) -> str:
    """Format a ``compare_basket`` Pydantic model or dict as Markdown."""
    data = _as_dict(response)
    if data.get("checkout") is not None:
        return checkout_text(data, markdown=True)
    lines = [
        "## Basket Comparison",
        (
            f"- {_basket_scope(data)}Mode: `{escape_markdown_cell(data.get('sort_by') or 'price')}`"
            f" | Best single store: {escape_markdown_cell(_single_store_label(data))}"
            f" ({_fmt_rub(data.get('best_single_store_total_rub'))})"
            f" | Split total: {_split_label(data)}"
            f" | Savings: {_fmt_rub(data.get('split_savings_rub'), allow_zero=True)}"
        ),
        "",
        "### Items",
        "| Item | Best Store | Best Offer | Price | Unit Price | Sources OK | Link |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for raw_item in data.get("items") or ():
        item = _as_dict(raw_item)
        best = _as_dict(item.get("best_offer")) if item.get("best_offer") else {}
        row = (
            escape_markdown_cell(item.get("query")),
            escape_markdown_cell(_store_label(best)),
            escape_markdown_cell(best.get("title")),
            escape_markdown_cell(_basket_price(best)),
            escape_markdown_cell(_fmt_unit_price(best, spaced=True)),
            "yes" if item.get("complete") else "no",
            _markdown_link(best.get("url")),
        )
        lines.append("| " + " | ".join(row) + " |")

    totals = [_as_dict(t) for t in (data.get("single_store_totals") or ())]
    if totals:
        lines.extend(
            ["", "### Single-Store Totals", "| Store | Coverage | Total | Missing Items |", "| --- | --- | --- | --- |"]
        )
        for store in totals:
            missing = store.get("missing_items") or ()
            missing_text = ", ".join(escape_markdown_cell(m) for m in missing) if missing else EM_DASH
            store_row = (
                escape_markdown_cell(_store_label(store)),
                "complete" if store.get("complete_coverage") else "partial",
                _fmt_rub(store.get("total_rub")),
                missing_text,
            )
            lines.append("| " + " | ".join(store_row) + " |")
    lines.extend(f"- {escape_markdown_cell(note)}" for note in _basket_caveats(data))
    return "\n".join(lines)


def format_basket_csv(response: Any) -> str:
    """Format ``compare_basket`` item picks as formula-safe RFC-4180 CSV."""
    data = _as_dict(response)
    headers: tuple[str, ...] = (
        "item",
        "best_source",
        "best_title",
        "best_price_rub",
        "unit_price",
        "complete",
        "store_prices_rub",
        "url",
    )
    rows: list[list[object]] = []
    choices = [_as_dict(_as_dict(item).get("best_offer")) for item in data.get("items") or ()]
    show_store_key = any(best.get("store_key") for best in choices)
    show_quote = any(best.get("purchase") for best in choices)
    purchase_fields = (
        "sale_units",
        "basis",
        "requested_quantity",
        "purchased_quantity",
        "unit",
        "surplus",
        "line_total_rub",
        "regular_total_rub",
        "applied_min_qty",
        "estimated",
    )
    if show_store_key:
        headers += ("best_store_key",)
    if show_quote:
        headers += purchase_fields
    for raw_item in data.get("items") or ():
        item = _as_dict(raw_item)
        best = _as_dict(item.get("best_offer")) if item.get("best_offer") else {}
        sp = item.get("store_prices_rub")
        if isinstance(sp, Mapping) and sp:
            store_prices_str = "; ".join(
                f"{_clean_plain_text(s)}={_fmt_rub(a, spaced=False)}"
                for s, a in sorted(sp.items(), key=lambda kv: str(kv[0]))
            )
        else:
            store_prices_str = EM_DASH
        rows.append(
            [
                str(item.get("query") or EM_DASH),
                str(best.get("source") or EM_DASH),
                str(best.get("title") or EM_DASH),
                _fmt_rub(best.get("price_rub"), spaced=False),
                _fmt_unit_price(best, spaced=False),
                "yes" if item.get("complete") else "no",
                store_prices_str,
                _safe_http_url(best.get("url")) or EM_DASH,
            ]
        )
        if show_store_key:
            rows[-1].append(best.get("store_key") or EM_DASH)
        if show_quote:
            quote = _as_dict(best.get("purchase"))
            rows[-1].extend(quote.get(name) for name in purchase_fields)
    return _write_csv(headers, rows)


def format_basket_table(response: Any, *, max_title_len: int = 44) -> str:
    """Format a ``compare_basket`` Pydantic model or dict as aligned CLI tables."""
    data = _as_dict(response)
    if data.get("checkout") is not None:
        return checkout_text(data, markdown=False)
    item_rows: list[list[str]] = []
    for raw_item in data.get("items") or ():
        item = _as_dict(raw_item)
        best = _as_dict(item.get("best_offer")) if item.get("best_offer") else {}
        item_rows.append(
            [
                _truncate(_clean_plain_text(item.get("query")) or EM_DASH, 28),
                _store_label(best),
                _truncate(_clean_plain_text(best.get("title")) or EM_DASH, max_title_len),
                _basket_price(best),
                _fmt_unit_price(best, spaced=True),
                "yes" if item.get("complete") else "no",
            ]
        )
    head = (
        f"{_basket_scope(data)}"
        f"Basket ({_clean_plain_text(data.get('sort_by')) or 'price'}): "
        f"single={_single_store_label(data)} "
        f"({_fmt_rub(data.get('best_single_store_total_rub'))}) | "
        f"split={_split_label(data)} | "
        f"savings={_fmt_rub(data.get('split_savings_rub'), allow_zero=True)}"
    )
    parts = [head, _render_aligned_table(("Item", "Store", "Offer", "Price", "Unit Price", "Sources OK"), item_rows)]
    totals = [_as_dict(t) for t in (data.get("single_store_totals") or ())]
    if totals:
        store_rows = [
            [
                _store_label(s),
                "complete" if s.get("complete_coverage") else "partial",
                _fmt_rub(s.get("total_rub")),
                str(len(s.get("missing_items") or ())),
            ]
            for s in totals
        ]
        parts.extend(["", _render_aligned_table(("Store", "Coverage", "Total", "Missing"), store_rows)])
    parts.extend(_basket_caveats(data))
    return "\n".join(parts)


# END_BLOCK_BASKET_EXPORTERS
