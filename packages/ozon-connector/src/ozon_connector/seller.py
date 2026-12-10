"""Extract explicitly labelled seller disclosures from the public Ozon modal."""

# START_MODULE_CONTRACT
# PURPOSE: Parse the public Ozon seller disclosure and strictly typed seller IDs.
# SCOPE: Labelled legal names and registration codes only; no inferred jurisdiction or raw text.
# DEPENDS: Python standard library.
# LINKS: R-OZON-SELLER.
# END_MODULE_CONTRACT

from __future__ import annotations

import html
import json
import re
from typing import Any

_SELLER_ID = re.compile(r"[1-9][0-9]{0,18}")
MAX_SELLER_ID = 2**63 - 1
_LABELS = {
    "инн": ("inn", r"[0-9]{10}(?:[0-9]{2})?"),
    "кпп": ("kpp", r"[0-9]{4}[0-9A-Z]{2}[0-9]{3}"),
    "огрн": ("ogrn", r"[0-9]{13}"),
    "огрнип": ("ogrn", r"[0-9]{15}"),
    "усс код": ("uscc", r"[0-9A-HJ-NP-RTUWXY]{18}"),
    "uscc": ("uscc", r"[0-9A-HJ-NP-RTUWXY]{18}"),
    "unified social credit code": ("uscc", r"[0-9A-HJ-NP-RTUWXY]{18}"),
    "единый код социального кредита": ("uscc", r"[0-9A-HJ-NP-RTUWXY]{18}"),
    "统一社会信用代码": ("uscc", r"[0-9A-HJ-NP-RTUWXY]{18}"),
    "унп": ("unp", r"[0-9]{9}"),
    "бин": ("bin", r"[0-9]{12}"),
    "full legal name": ("full_name", ""),
    "наименование юридического лица": ("full_name", ""),
    "полное наименование": ("full_name", ""),
    "название магазина": ("name", ""),
}
_LABEL = re.compile(
    r"(?<!\w)(" + "|".join(map(re.escape, sorted(_LABELS, key=len, reverse=True))) + r")(?!\w)\s*[:：№]?\s*",
    re.IGNORECASE,
)
# Unlabelled names are recognized only on standalone lines with a legal-form prefix.
_LEGAL_FORM = re.compile(
    r"^(?:ООО|АО|ПАО|ОАО|ЗАО|ИП|Общество с ограниченной ответственностью|Индивидуальный предприниматель)\s+\S",
    re.IGNORECASE,
)
_CONTACT = re.compile(r"@|https?://|\+\d|\b[0-9]{7,}\b|\b(?:телефон|адрес|email)\b", re.IGNORECASE)


def seller_id(value: object) -> int | None:
    if type(value) is int and 0 < value <= MAX_SELLER_ID:
        return value
    if isinstance(value, str) and _SELLER_ID.fullmatch(value):
        number = int(value)
        return number if number <= MAX_SELLER_ID else None
    return None


def card_seller_id(seller: dict[str, Any]) -> int | None:
    ids = {seller_id(seller[key]) for key in ("sellerId", "id") if key in seller}
    return next(iter(ids)) if len(ids) == 1 else None


def _disclosure_lines(widgets: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    for key, widget in widgets.items():
        if not key.startswith("textBlock-"):
            continue
        if isinstance(widget, str):
            try:
                widget = json.loads(widget)
            except ValueError:
                continue
        if not isinstance(widget, dict) or not isinstance(widget.get("body"), list):
            continue
        for row in widget["body"]:
            if not isinstance(row, dict):
                continue
            items = row.get("items")
            for node in [row, *(items if isinstance(items, list) else [])]:
                atom = node.get("textAtom") if isinstance(node, dict) else None
                text = atom.get("text") if isinstance(atom, dict) else None
                if isinstance(text, str):
                    text = re.sub(r"<br\s*/?>", "\n", html.unescape(text), flags=re.IGNORECASE)
                    for line in text.splitlines():
                        normalized = " ".join(re.sub(r"</?(?:b|strong|span)(?:\s[^>]*)?>", "", line).split())
                        if normalized:
                            lines.append(normalized)
    return lines


def parse_disclosure(widgets: dict[str, Any]) -> tuple[dict[str, str], list[str]]:
    """Return validated values and warnings. Empty fields with no warnings signal unknown shape."""
    fields: dict[str, str] = {}
    invalid: set[str] = set()
    for line in _disclosure_lines(widgets):
        matches = list(_LABEL.finditer(line))
        legal_prefix = line[: matches[0].start()].strip(" ,;:") if matches else line
        values = [("full_name", "", legal_prefix)] if _LEGAL_FORM.match(legal_prefix) else []
        for index, match in enumerate(matches):
            field, pattern = _LABELS[match[1].lower()]
            end = matches[index + 1].start() if index + 1 < len(matches) else len(line)
            value = line[match.end() : end].strip(" ,;")
            values.append((field, pattern, value))
        for field, pattern, value in values:
            if pattern:
                value = value.split(maxsplit=1)[0].rstrip(",;") if value else ""
                valid = bool(re.fullmatch(pattern, value))
            else:
                valid = bool(value and len(value) <= 240 and "<" not in value and not _CONTACT.search(value))
            if not valid or (field in fields and fields[field] != value):
                invalid.add(field)
            elif field not in invalid:
                fields[field] = value
    for field in invalid:
        fields.pop(field, None)
    return fields, [f"invalid_seller_field: {field} is malformed or conflicting" for field in sorted(invalid)]
