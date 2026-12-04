"""Deterministic Russian/Latin query normalization and recall booster.

Repairs accidental Cyrillic/Latin homoglyphs inside mixed-script tokens,
normalizes unambiguous Cyrillic hardware acronyms (``ддр5``, ``ссд``), detects
Russian comma/dot decimal-unit quirks (``3,2%``, ``1,5л`` vs ``3.2%``,
``1.5 л``), and suggests Latin brand transliterations (``айфон 16 про`` ->
``iPhone 16 Pro``) without corrupting genuine Russian words or calling an LLM.

Every regex is strictly linear-time (zero ReDoS) and invisible/bidi characters
are scrubbed safely. Nothing in this module performs I/O.
"""
# START_MODULE_CONTRACT
# PURPOSE: R-COMPARE-QUERY-NORM: deterministic zero-LLM mixed-script repair, decimal-unit normalization,
#          top-brand transliteration suggestions and structured QueryAnalysis immune to ReDoS and bidi injection.
# SCOPE: Pure stdlib text transformations; no network, no browser, no disk I/O, no LLM, no stdout writes.
# DEPENDS: stdlib dataclasses, re, typing.
# LINKS: M-COMPARE; M-COMPARE-QUERY-NORM; M-COMPARE-DECIDE; R-COMPARE-QUERY-NORM.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# DecimalUnitNormalization: Result of decimal/unit quirk detection with normalized text and alternates.
# QueryAnalysis: Structured output (original, normalized, alternate_queries, notes) for recall boosting.
# strip_invisible: Remove zero-width/bidi format characters and normalize whitespace.
# fix_mixed_script: Repair homoglyphs in mixed-script tokens and unambiguous Cyrillic tech acronyms.
# transliterate_brands: Suggest Latin brand/model query alternates only when a known brand is present.
# normalize_decimal_units: Normalize comma/dot decimal units and emit alternate spellings.
# analyze_query: Run full linear-time normalization pipeline returning QueryAnalysis.
# END_MODULE_MAP

from __future__ import annotations

import re
from dataclasses import dataclass

__all__ = [
    "DecimalUnitNormalization",
    "QueryAnalysis",
    "analyze_query",
    "fix_mixed_script",
    "normalize_decimal_units",
    "strip_invisible",
    "transliterate_brands",
]

# START_BLOCK_TABLES_AND_REGEXES
_INVISIBLE_RE = re.compile(
    r"[\u00ad\u034f\u061c\u180e\u200b-\u200f\u202a-\u202e\u2060\u2066-\u2069\ufe00-\ufe0f\ufeff\U000e0100-\U000e01ef]"
)
_WHITESPACE_RE = re.compile(r"[\s\u00a0\u2000-\u200a\u202f\u205f\u3000]+")
_TOKEN_RE = re.compile(r"[A-Za-zА-Яа-яЁё0-9]+")

_CYR_TO_LAT_TABLE = str.maketrans("АВСЕНКМОРТХУІЈЅасекморхуіјѕ", "ABCEHKMOPTXYIJSacekmopxyijs")
_LAT_TO_CYR_TABLE = str.maketrans("ABCEHKMOPTXYacekmopxy", "АВСЕНКМОРТХУасекморху")
_CYR_ONLY_RE = re.compile(r"[БГДЁЖЗИЙЛПФЦЧШЩЪЫЬЭЮЯбвгдёжзийлнптфцчшщъыьэюя]")
_LAT_ONLY_RE = re.compile(r"[DFGIJLNQRSUVWZbdfghijlnqrstuvwz]")
_HAS_LAT_RE = re.compile(r"[A-Za-z]")
_HAS_CYR_RE = re.compile(r"[А-Яа-яЁёІіЈјЅѕ]")

# Mixed-script phonetic/keyboard slips where Russian Er ('р') stands for 'r' rather than visual 'p'.
_MIXED_TECH_OVERRIDES: dict[str, str] = {
    "рtx": "rtx", "рtх": "rtx", "rтx": "rtx", "rтх": "rtx", "ртx": "rtx",
    "рх": "rx", "рx": "rx",
    "gтx": "gtx", "гtx": "gtx", "гtх": "gtx", "gтх": "gtx",
}  # fmt: skip

# Unambiguous Cyrillic hardware/display acronyms that never collide with ordinary Russian words.
_CYR_TECH_TOKENS: dict[str, str] = {
    "ссд": "ssd", "хдд": "hdd", "нвме": "nvme", "ртх": "rtx", "гтх": "gtx",
    "юсб": "usb", "хдми": "hdmi", "олед": "oled", "амолед": "amoled", "кьюлед": "qled",
    "пс4": "ps4", "пс5": "ps5",
}  # fmt: skip
_CYR_DDR_RE = re.compile(r"^(ддр|гддр|лпддр)([3-7])([xх])?$", re.IGNORECASE)
_DDR_PREFIX_MAP: dict[str, str] = {"ддр": "ddr", "гддр": "gddr", "лпддр": "lpddr"}

_BRAND_TRANSLIT: dict[str, str] = {
    "айфон": "iPhone", "айпад": "iPad", "макбук": "MacBook", "эйрподс": "AirPods",
    "аирподс": "AirPods", "эпл": "Apple", "эппл": "Apple",
    "самсунг": "Samsung", "гэлакси": "Galaxy", "галакси": "Galaxy",
    "сяоми": "Xiaomi", "ксяоми": "Xiaomi", "ксиоми": "Xiaomi", "шаоми": "Xiaomi",
    "редми": "Redmi", "поко": "Poco", "хуавей": "Huawei", "хуавэй": "Huawei", "хонор": "Honor",
    "сони": "Sony", "плейстейшн": "PlayStation", "плейстейшен": "PlayStation",
    "дайсон": "Dyson", "нинтендо": "Nintendo", "свитч": "Switch", "свич": "Switch",
    "нвидиа": "NVIDIA", "нвидия": "NVIDIA", "джифорс": "GeForce", "гефорс": "GeForce",
    "интел": "Intel", "райзен": "Ryzen", "ризен": "Ryzen", "амд": "AMD", "радеон": "Radeon",
    "асус": "ASUS", "гигабайт": "Gigabyte", "кингстон": "Kingston", "корсар": "Corsair",
    "логитек": "Logitech", "логитеч": "Logitech", "рейзер": "Razer",
    "леново": "Lenovo", "эйсер": "Acer", "асер": "Acer", "делл": "Dell",
    "филипс": "Philips", "бош": "Bosch", "макита": "Makita",
    "делонги": "DeLonghi", "дэлонги": "DeLonghi",
    "найк": "Nike", "адидас": "Adidas", "асикс": "ASICS", "лего": "LEGO",
}  # fmt: skip

_MODEL_QUALIFIER_TRANSLIT: dict[str, str] = {
    "про": "Pro", "макс": "Max", "плюс": "Plus", "ультра": "Ultra",
    "мини": "Mini", "лайт": "Lite", "эйр": "Air", "аир": "Air", "вотч": "Watch",
}  # fmt: skip

_SERIES_LETTER_RE = re.compile(r"^([авгмрсхз])(\d{1,3})$", re.IGNORECASE)
_SERIES_LETTER_MAP: dict[str, str] = {
    "а": "A", "в": "V", "г": "G", "м": "M", "р": "P", "с": "S", "х": "X", "з": "Z",
}  # fmt: skip

_DECIMAL_PCT_RE = re.compile(r"(?<![0-9.,])([0-9]{1,5})([.,])([0-9]{1,3})%(?![0-9A-Za-zА-Яа-яЁё.,])")
_DECIMAL_NON_PCT_RE = re.compile(
    r"(?<![0-9.,])([0-9]{1,5})([.,])([0-9]{1,3})([ \t]*)"
    r"(л|мл|кг|гр|г|мг|мм|см|м|вт|квт|гб|тб|мб|гц|кгц|мгц|ггц|мач|шт|"
    r"l|ml|kg|g|mg|mm|cm|w|kw|gb|tb|mb|hz|mhz|ghz|mah)(?![0-9A-Za-zА-Яа-яЁё.,])",
    re.IGNORECASE,
)
_BRAND_TRIGGER_RE = re.compile(
    r"(?<![0-9A-Za-zА-Яа-яЁё])(?:" + "|".join(re.escape(k) for k in _BRAND_TRANSLIT) + r")(?![0-9A-Za-zА-Яа-яЁё])",
    re.IGNORECASE,
)
# END_BLOCK_TABLES_AND_REGEXES


# START_BLOCK_DATA_MODELS
@dataclass(frozen=True)
class DecimalUnitNormalization:
    """Detected Russian/Latin decimal-unit quirks and alternate spellings."""

    original: str
    normalized: str
    alternates: tuple[str, ...] = ()
    quirks: tuple[str, ...] = ()


@dataclass(frozen=True)
class QueryAnalysis:
    """Structured deterministic query normalization result."""

    original: str
    normalized: str
    alternate_queries: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()


# END_BLOCK_DATA_MODELS


# START_BLOCK_NORMALIZATION
def strip_invisible(text: str) -> tuple[str, bool]:
    """Remove zero-width/bidi format characters and normalize whitespace."""
    if not isinstance(text, str):
        return "", False
    cleaned, count = _INVISIBLE_RE.subn("", text)
    collapsed = _WHITESPACE_RE.sub(" ", cleaned).strip()
    return collapsed, count > 0


def _apply_case(source: str, target_lower: str) -> str:
    if source.isupper():
        return target_lower.upper()
    if source[0:1].isupper() and source[1:].islower():
        return target_lower.capitalize()
    return target_lower


def _repair_token(token: str) -> tuple[str, str | None]:
    """Repair one word token; returns ``(repaired_token, category_or_None)``."""
    # Fast path: pure ASCII tokens have no Cyrillic homoglyphs or Cyrillic acronyms.
    if token.isascii():
        return token, None

    lower = token.lower()

    # 1. Unambiguous Cyrillic tech acronyms ("ддр5" -> "ddr5", "ссд" -> "ssd").
    if lower in _CYR_TECH_TOKENS:
        return _apply_case(token, _CYR_TECH_TOKENS[lower]), "tech_translit"
    if lower.startswith(("ддр", "гддр", "лпддр")):
        ddr_match = _CYR_DDR_RE.fullmatch(lower)
        if ddr_match is not None:
            prefix = _DDR_PREFIX_MAP[ddr_match.group(1)]
            suffix = "x" if ddr_match.group(3) else ""
            return _apply_case(token, f"{prefix}{ddr_match.group(2)}{suffix}"), "tech_translit"

    if not (_HAS_LAT_RE.search(token) and _HAS_CYR_RE.search(token)):
        return token, None

    # 2. Explicit mixed-script phonetic tech typos ("рtx" -> "rtx").
    if lower in _MIXED_TECH_OVERRIDES:
        return _apply_case(token, _MIXED_TECH_OVERRIDES[lower]), "mixed_script"

    # 3. Directional homoglyph repair: only convert when every char of the minority script
    #    is a known lookalike and the target script has uniquely identifying letters.
    has_cyr_only = _CYR_ONLY_RE.search(token) is not None
    has_lat_only = _LAT_ONLY_RE.search(token) is not None

    if not has_cyr_only and has_lat_only:
        repaired = token.translate(_CYR_TO_LAT_TABLE)
        return (repaired, "mixed_script") if repaired != token else (token, None)
    if has_cyr_only and not has_lat_only:
        repaired = token.translate(_LAT_TO_CYR_TABLE)
        return (repaired, "mixed_script") if repaired != token else (token, None)
    if not has_cyr_only and not has_lat_only:
        lat_count = len(_HAS_LAT_RE.findall(token))
        cyr_count = len(_HAS_CYR_RE.findall(token))
        if lat_count > cyr_count or (lat_count == cyr_count and any(ch.isdigit() for ch in token)):
            repaired = token.translate(_CYR_TO_LAT_TABLE)
            return (repaired, "mixed_script") if repaired != token else (token, None)
        if cyr_count > lat_count:
            repaired = token.translate(_LAT_TO_CYR_TABLE)
            return (repaired, "mixed_script") if repaired != token else (token, None)
    return token, None


def _fix_mixed_script_with_changes(text: str) -> tuple[str, list[tuple[str, str]], list[tuple[str, str]]]:
    if text.isascii():
        return text, [], []
    mixed_changes: list[tuple[str, str]] = []
    tech_changes: list[tuple[str, str]] = []

    def replace(match: re.Match[str]) -> str:
        raw = match.group(0)
        fixed, kind = _repair_token(raw)
        if kind == "mixed_script":
            if len(mixed_changes) < 8:
                mixed_changes.append((raw, fixed))
        elif kind == "tech_translit" and len(tech_changes) < 8:
            tech_changes.append((raw, fixed))
        return fixed

    return _TOKEN_RE.sub(replace, text), mixed_changes, tech_changes


# START_CONTRACT: fix_mixed_script
# PURPOSE: R-COMPARE-QUERY-NORM.mixed-script: repair accidental homoglyphs and Cyrillic tech acronyms without harming Russian.
# INPUTS: Raw query string.
# OUTPUTS: Cleaned query string with mixed-script homoglyphs and unambiguous tech acronyms normalized.
# SIDE_EFFECTS: None.
def fix_mixed_script(query: str) -> str:
    """Fix accidental Cyrillic/Latin homoglyphs and tech acronyms while preserving genuine Russian words."""
    if not isinstance(query, str):
        return ""
    cleaned, _ = strip_invisible(query)
    if not cleaned:
        return ""
    repaired, _, _ = _fix_mixed_script_with_changes(cleaned)
    return repaired


# END_CONTRACT: fix_mixed_script


def _transliterate_brands_clean(cleaned: str) -> str | None:
    if not cleaned or cleaned.isascii() or _BRAND_TRIGGER_RE.search(cleaned) is None:
        return None
    changed = False
    brand_seen = False
    parts: list[str] = []
    cursor = 0
    for match in _TOKEN_RE.finditer(cleaned):
        parts.append(cleaned[cursor : match.start()])
        raw = match.group(0)
        lower = raw.lower()
        if lower in _BRAND_TRANSLIT:
            parts.append(_BRAND_TRANSLIT[lower])
            brand_seen = True
            changed = True
        elif brand_seen and lower in _MODEL_QUALIFIER_TRANSLIT:
            parts.append(_MODEL_QUALIFIER_TRANSLIT[lower])
            changed = True
        elif brand_seen and (series := _SERIES_LETTER_RE.fullmatch(lower)) is not None:
            parts.append(f"{_SERIES_LETTER_MAP[series.group(1)]}{series.group(2)}")
            changed = True
        else:
            parts.append(raw)
        cursor = match.end()
    parts.append(cleaned[cursor:])
    result = "".join(parts)
    return result if changed and result != cleaned else None


# START_CONTRACT: transliterate_brands
# PURPOSE: R-COMPARE-QUERY-NORM.analyze: produce a Latin brand/model recall alternate only when a known brand appears.
# INPUTS: Cleaned query string.
# OUTPUTS: Transliterated alternate string, or None when no known brand matched (protecting Russian prepositions like 'про').
# SIDE_EFFECTS: None.
def transliterate_brands(query: str) -> str | None:
    """Suggest a Latin transliteration when a top consumer brand is spelled in Cyrillic."""
    if not isinstance(query, str):
        return None
    cleaned, _ = strip_invisible(query)
    return _transliterate_brands_clean(cleaned)


# END_CONTRACT: transliterate_brands


def _normalize_decimal_units_clean(original: str, cleaned: str) -> DecimalUnitNormalization:
    if not cleaned or ("," not in cleaned and "." not in cleaned):
        return DecimalUnitNormalization(original=original, normalized=cleaned)

    quirks: list[str] = []
    pct_match = _DECIMAL_PCT_RE.search(cleaned)
    unit_match = _DECIMAL_NON_PCT_RE.search(cleaned)
    if pct_match is None and unit_match is None:
        return DecimalUnitNormalization(original=original, normalized=cleaned)

    for m in (pct_match, unit_match):
        if m is None:
            continue
        sep = m.group(2)
        if sep == "," and "comma_decimal" not in quirks:
            quirks.append("comma_decimal")
        elif sep == "." and "dot_decimal" not in quirks:
            quirks.append("dot_decimal")
    if unit_match is not None and not unit_match.group(4):
        quirks.append("attached_unit")
    # Also scan briefly if both comma and dot or attached units exist later without quadratic cost.
    if "comma_decimal" not in quirks and ("," in cleaned):
        for pat in (_DECIMAL_PCT_RE, _DECIMAL_NON_PCT_RE):
            if any(m.group(2) == "," for m in pat.finditer(cleaned)):
                quirks.append("comma_decimal")
                break
    if "dot_decimal" not in quirks and ("." in cleaned):
        for pat in (_DECIMAL_PCT_RE, _DECIMAL_NON_PCT_RE):
            if any(m.group(2) == "." for m in pat.finditer(cleaned)):
                quirks.append("dot_decimal")
                break
    if (
        unit_match is not None
        and "attached_unit" not in quirks
        and any(not m.group(4) for m in _DECIMAL_NON_PCT_RE.finditer(cleaned))
    ):
        quirks.append("attached_unit")

    normalized = _DECIMAL_PCT_RE.sub(r"\1.\3%", cleaned)
    normalized = _DECIMAL_NON_PCT_RE.sub(r"\1.\3 \5", normalized)

    alternates: list[str] = []

    def _add_alt(candidate: str) -> None:
        if candidate and candidate != normalized and candidate not in alternates:
            alternates.append(candidate)

    comma_spaced = _DECIMAL_PCT_RE.sub(r"\1,\3%", cleaned)
    comma_spaced = _DECIMAL_NON_PCT_RE.sub(r"\1,\3 \5", comma_spaced)
    _add_alt(comma_spaced)

    if unit_match is not None:
        comma_compact = _DECIMAL_PCT_RE.sub(r"\1,\3%", cleaned)
        comma_compact = _DECIMAL_NON_PCT_RE.sub(r"\1,\3\5", comma_compact)
        dot_compact = _DECIMAL_PCT_RE.sub(r"\1.\3%", cleaned)
        dot_compact = _DECIMAL_NON_PCT_RE.sub(r"\1.\3\5", dot_compact)
        _add_alt(comma_compact)
        _add_alt(dot_compact)

    return DecimalUnitNormalization(
        original=original,
        normalized=normalized,
        alternates=tuple(alternates),
        quirks=tuple(quirks),
    )


# START_CONTRACT: normalize_decimal_units
# PURPOSE: R-COMPARE-QUERY-NORM.decimal-units: detect comma/dot decimal and attached-unit quirks and build recall alternates.
# INPUTS: Query string.
# OUTPUTS: DecimalUnitNormalization with canonical dot/spaced form, distinct alternate spellings and detected quirk tags.
# SIDE_EFFECTS: None.
def normalize_decimal_units(query: str) -> DecimalUnitNormalization:
    """Detect and normalize decimal-unit quirks such as ``3,2%`` or ``1,5л`` vs ``3.2%`` / ``1.5 л``."""
    if not isinstance(query, str):
        return DecimalUnitNormalization(original="", normalized="")
    cleaned, _ = strip_invisible(query)
    return _normalize_decimal_units_clean(query, cleaned)


# END_CONTRACT: normalize_decimal_units


# START_CONTRACT: analyze_query
# PURPOSE: R-COMPARE-QUERY-NORM: combine invisible-char scrubbing, mixed-script repair, decimal-unit normalization and brand translit.
# INPUTS: Untrusted query string (up to multi-kilobyte adversarial payloads).
# OUTPUTS: Structured QueryAnalysis(original, normalized, alternate_queries, notes).
# SIDE_EFFECTS: None.
def analyze_query(query: str) -> QueryAnalysis:
    """Run deterministic normalization and recall-boosting suggestions on ``query``."""
    if not isinstance(query, str):
        return QueryAnalysis(original="", normalized="")

    cleaned, had_invisible = strip_invisible(query)
    if not cleaned:
        notes = ("invisible_chars: stripped zero-width/bidi formatting characters",) if had_invisible else ()
        return QueryAnalysis(original=query, normalized="", alternate_queries=(), notes=notes)

    notes_list: list[str] = []
    if had_invisible:
        notes_list.append("invisible_chars: stripped zero-width/bidi formatting characters")

    script_fixed, mixed_changes, tech_changes = _fix_mixed_script_with_changes(cleaned)
    if mixed_changes:
        preview = ", ".join(f"{src!r} -> {dst!r}" for src, dst in mixed_changes[:3])
        notes_list.append(f"mixed_script: repaired homoglyph token(s) ({preview})")
    if tech_changes:
        preview = ", ".join(f"{src!r} -> {dst!r}" for src, dst in tech_changes[:3])
        notes_list.append(f"tech_translit: normalized Cyrillic tech term(s) ({preview})")

    decimal_res = _normalize_decimal_units_clean(query, script_fixed)
    normalized = decimal_res.normalized
    alternates: list[str] = []

    if decimal_res.quirks:
        notes_list.append(f"decimal_units: detected {', '.join(decimal_res.quirks)}")
        for alt in decimal_res.alternates:
            if alt != normalized and alt not in alternates:
                alternates.append(alt)

    brand_alt = _transliterate_brands_clean(normalized)
    if brand_alt is not None:
        if brand_alt != normalized and brand_alt not in alternates:
            alternates.append(brand_alt)
        notes_list.append(f"brand_translit: suggested Latin alternate {brand_alt!r}")

    return QueryAnalysis(
        original=query,
        normalized=normalized,
        alternate_queries=tuple(alternates[:5]),
        notes=tuple(notes_list),
    )


# END_CONTRACT: analyze_query
# END_BLOCK_NORMALIZATION
