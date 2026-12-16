"""Extract explicitly labelled seller disclosures from the public Ozon modal."""

# START_MODULE_CONTRACT
# PURPOSE: Parse the public Ozon seller disclosure and strictly typed seller IDs.
# SCOPE: Labelled legal names and registration codes only; no inferred jurisdiction or raw text.
# DEPENDS: Python standard library.
# LINKS: M-OZON-SELLER; R-OZON-SELLER.open-card; R-OZON-SELLER.disclosure; R-NO-FABRICATION; R-NO-PERSONAL-DATA.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# seller_id/card_seller_id: Only explicit, unambiguous positive IDs are accepted.
# card_seller: Reconcile current-seller identities independently of widget order.
# parse_about: Normalize the first legal-name line of the public About Store tooltip.
# parse_disclosure: Reject malformed, conflicting and mixed-contact seller fields.
# END_MODULE_MAP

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
    r"^(?:ООО|АО|ПАО|ОАО|ЗАО|ИП|Общество с ограниченной ответственностью|Индивидуальный предприниматель)\s+(?=\S)",
    re.IGNORECASE,
)
_QUOTED_NAME = re.compile(r'«([^«»"]+)»|"([^«»"]+)"')
_NAME_NUMBER = re.compile(r"[0-9]+")
# A name is one line, not a free-text excerpt. Do not salvage a prefix from
# mixed contact lines; a shorter legal name would be a different assertion.
_CONTACT = re.compile(
    r"\b(?:тел|телефон|факс|моб|контакты?|адрес|почта|ул|улица|проспект|пер|пр-?т|переулок|дом|д|корпус|"
    r"строение|кв|квартира|индекс|офис|город|область|обл|район|р-н|шоссе|набережная|"
    r"tel|phone|fax|e-?mail|mobile|contact|address|street|road|avenue|postcode|website|www)\b"
    r"|(?:[78][3489][0-9]{9}|9[0-9]{9})\b"
    r"|(?:[0-9]+[ \-()]+){2,}[0-9]+"
    r"|(?:地址|电话|邮箱)",
    re.IGNORECASE,
)


def _name_only(value: str) -> bool:
    """Accept only whole name-shaped values; never extract a plausible prefix."""
    if not (
        0 < len(value) <= 240 and all(ch.isalnum() or ch in " &«»'’\"-–" for ch in value) and not _CONTACT.search(value)
    ):
        return False
    name = _LEGAL_FORM.sub("", value, count=1)
    if quoted := _QUOTED_NAME.fullmatch(name):
        name = quoted[1] or quoted[2]
    elif any(ch in name for ch in '«»"'):
        return False  # Unbalanced quote or unexplained material outside the quotation.
    if not any(ch.isalpha() for ch in name):
        return False
    if any(ch.isnumeric() and not ch.isalpha() and not ("0" <= ch <= "9") for ch in name):
        return False

    # Contact and address text may not contain a separator or an address label.
    # Accept a single short brand number, not postal-code-sized numbers or
    # multi-word text followed by a building number. Keep a standalone seven-
    # digit suffix on a single brand word, which is not evidence of contact by itself.
    numbers = _NAME_NUMBER.findall(name)
    if not numbers:
        return True
    if len(numbers) != 1:
        return False
    number = numbers[0]
    words = name.split()
    return (len(words) == 1 and len(number) <= 4) or (
        len(words) == 2 and words[-1] == number and (len(number) <= 4 or len(number) == 7)
    )


def seller_id(value: object) -> int | None:
    if type(value) is int and 0 < value <= MAX_SELLER_ID:
        return value
    if isinstance(value, str) and _SELLER_ID.fullmatch(value):
        number = int(value)
        return number if number <= MAX_SELLER_ID else None
    return None


def card_seller_id(*sellers: dict[str, Any]) -> int | None:
    ids = {seller_id(s[key]) for s in sellers for key in ("sellerId", "id") if key in s}
    return next(iter(ids)) if len(ids) == 1 else None


def card_seller(sellers: list[dict[str, Any]]) -> dict[str, Any]:
    """Never attach one store's numeric ID to another's display name or link."""
    out: dict[str, Any] = {"seller_id": card_seller_id(*sellers)}
    for key in ("name", "link"):
        values = [s[key] for s in sellers if s.get(key) not in (None, "")]
        if values and (not isinstance(values[0], str) or any(v != values[0] for v in values)):
            out["seller_id"] = None
            out[key] = None
        else:
            out[key] = values[0] if values else None
    return out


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
    return _parse_lines(_disclosure_lines(widgets))


def parse_about(lines: object) -> tuple[dict[str, str], list[str]]:
    """Only a standalone company name in the first position may use the FZCO suffix."""
    if not isinstance(lines, list) or not lines or not all(isinstance(s, str) for s in lines):
        return {}, []
    first, *rest = lines
    if any(line.upper().endswith(" FZCO") for line in rest):
        return {}, ["invalid_seller_field: full_name is malformed or conflicting"]
    if re.fullmatch(r"[A-Z][A-Z &'-]{0,230} FZCO", first) and not _LABEL.search(first):
        first = "Full legal name: " + first
    return _parse_lines([first, *rest])


def _parse_lines(lines: list[str]) -> tuple[dict[str, str], list[str]]:
    fields: dict[str, str] = {}
    invalid: set[str] = set()
    seen_names: dict[str, str] = {}
    ambiguous_store = False
    for line in lines:
        matches = list(_LABEL.finditer(line))
        legal_prefix = line[: matches[0].start()].strip(" ,;:") if matches else line
        values = [("full_name", "", legal_prefix)] if _LEGAL_FORM.match(legal_prefix) else []
        for index, match in enumerate(matches):
            field, pattern = _LABELS[match[1].lower()]
            end = matches[index + 1].start() if index + 1 < len(matches) else len(line)
            value = line[match.end() : end].strip(" ,;")
            values.append((field, pattern, value))
        for field, pattern, value in values:
            # Validate the whole segment. A second, unlabelled number is
            # ambiguous, not permission to silently select the first one.
            valid = bool(re.fullmatch(pattern, value)) if pattern else _name_only(value)
            conflict = field in fields and fields[field] != value
            if not pattern:
                # A rejected name is not permission to assign potentially
                # unrelated codes to a different name in the same modal.
                conflict = seen_names.setdefault(field, value) != value
                ambiguous_store |= conflict
            if not valid or conflict:
                invalid.add(field)
            elif field not in invalid:
                fields[field] = value
    if ambiguous_store:
        fields.clear()  # No basis for attributing any of the codes to one of two sellers.
    for field in invalid:
        fields.pop(field, None)
    return fields, [f"invalid_seller_field: {field} is malformed or conflicting" for field in sorted(invalid)]
