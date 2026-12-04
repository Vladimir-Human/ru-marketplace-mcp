"""Pure invisible-character, bidi-override, and Cyrillic/Latin homoglyph normalization.

Shared across ``mcp_core.resilience`` and ``compare_connector`` so decoy-price
checks, accessory/condition filters, and model-identity guards cannot be
bypassed by zero-width characters, right-to-left overrides, or mixed-script
Cyrillic/Latin lookalike letters.
"""
# START_MODULE_CONTRACT
# PURPOSE: Normalize spoofed untrusted text (zero-width Cf, RLO bidi overrides, mixed Cyrillic/Latin confusables).
# SCOPE: Pure stdlib text transforms; no I/O, network, env, or wall-clock access.
# DEPENDS: stdlib re, unicodedata.
# LINKS: M-TEXT-NORM; M-RESILIENCE; M-COMPARE; M-COMPARE-DECIDE; R-NO-FABRICATION; R-COMPARE-DEEP-TRAPS.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# has_bidi_override: Detect explicit Unicode bidirectional override/isolate controls.
# strip_invisible: Remove Unicode Cf format characters and combining grapheme joiners.
# fold_mixed_script: Fold mixed-script Cyrillic/Latin confusable words to one canonical script.
# normalize_text: Resolve RLO overrides, strip invisible chars, and fold mixed-script confusables.
# END_MODULE_MAP

from __future__ import annotations

import re
import unicodedata

__all__ = [
    "fold_mixed_script",
    "has_bidi_override",
    "normalize_text",
    "strip_invisible",
]

# START_BLOCK_TEXT_NORM

_RLO = "\u202e"
_PDF = "\u202c"
_BIDI_OVERRIDES = frozenset("\u202a\u202b\u202d\u202e\u2066\u2067\u2068")
_EXTRA_INVISIBLE_CODES = frozenset((0x034F, 0x180B, 0x180C, 0x180D))

_LETTER_RUN_RE = re.compile(r"[A-Za-zА-Яа-яЁёІіЈјЅѕ]+")

# Case-aware visual confusable pairs between Cyrillic and Latin scripts.
# Lowercase Cyrillic letters that do not visually mimic Latin (e.g. 'м', 'т', 'в', 'н')
# are intentionally omitted from _CYR_TO_LAT so Russian words like "мec" unambiguously
# resolve to Cyrillic ("мес") rather than Latin.
_CYR_TO_LAT: dict[str, str] = {
    "А": "A",
    "а": "a",
    "В": "B",
    "Е": "E",
    "е": "e",
    "Ё": "E",
    "ё": "e",
    "К": "K",
    "к": "k",
    "М": "M",
    "Н": "H",
    "О": "O",
    "о": "o",
    "Р": "P",
    "р": "p",
    "С": "C",
    "с": "c",
    "Т": "T",
    "У": "Y",
    "у": "y",
    "Х": "X",
    "х": "x",
    "І": "I",
    "і": "i",
    "Ј": "J",
    "ј": "j",
    "Ѕ": "S",
    "ѕ": "s",
}

_LAT_TO_CYR: dict[str, str] = {
    "A": "А",
    "a": "а",
    "B": "В",
    "C": "С",
    "c": "с",
    "E": "Е",
    "e": "е",
    "H": "Н",
    "K": "К",
    "k": "к",
    "M": "М",
    "O": "О",
    "o": "о",
    "P": "Р",
    "p": "р",
    "T": "Т",
    "X": "Х",
    "x": "х",
    "Y": "У",
    "y": "у",
}


def has_bidi_override(text: str) -> bool:
    """True when ``text`` contains a Unicode bidi override or isolate control."""
    return not text.isascii() and any(ch in _BIDI_OVERRIDES for ch in text)


def _is_invisible(ch: str) -> bool:
    code = ord(ch)
    return (
        unicodedata.category(ch) == "Cf"
        or 0xFE00 <= code <= 0xFE0F
        or 0xE0100 <= code <= 0xE01EF
        or code in _EXTRA_INVISIBLE_CODES
    )


def strip_invisible(text: str) -> str:
    """Remove invisible Unicode format (Cf) and variation-selector characters while preserving spaces (Zs)."""
    if text.isascii():
        return text
    return "".join(ch for ch in text if not _is_invisible(ch))


def _resolve_rlo(text: str) -> str:
    """Render right-to-left override (U+202E) spans into their visual character order."""
    out: list[str] = []
    index = 0
    length = len(text)
    while index < length:
        pos = text.find(_RLO, index)
        if pos < 0:
            out.append(text[index:])
            break
        out.append(text[index:pos])
        span_start = pos + 1
        end = span_start
        while end < length and text[end] not in (_PDF, "\r", "\n"):
            end += 1
        out.append(text[span_start:end][::-1].replace(_RLO, ""))
        index = end + 1 if end < length and text[end] == _PDF else end
    return "".join(out)


def _is_ascii_letter(ch: str) -> bool:
    return ("A" <= ch <= "Z") or ("a" <= ch <= "z")


def fold_mixed_script(text: str, *, prefer: str = "majority") -> str:
    """Fold mixed Cyrillic/Latin letter runs into a single script; pure-script words stay untouched."""
    if text.isascii():
        return text

    def _replace(match: re.Match[str]) -> str:
        word = match.group(0)
        lat = sum(1 for ch in word if _is_ascii_letter(ch))
        cyr = len(word) - lat
        if lat == 0 or cyr == 0:
            return word
        can_lat = all(_is_ascii_letter(ch) or ch in _CYR_TO_LAT for ch in word)
        can_cyr = all((not _is_ascii_letter(ch)) or ch in _LAT_TO_CYR for ch in word)
        if can_lat and not can_cyr:
            return "".join(_CYR_TO_LAT.get(ch, ch) for ch in word)
        if can_cyr and not can_lat:
            return "".join(_LAT_TO_CYR.get(ch, ch) for ch in word)
        if can_lat and can_cyr:
            if prefer == "cyrillic":
                return "".join(_LAT_TO_CYR.get(ch, ch) for ch in word)
            if prefer == "latin" or lat >= cyr:
                return "".join(_CYR_TO_LAT.get(ch, ch) for ch in word)
            return "".join(_LAT_TO_CYR.get(ch, ch) for ch in word)
        return word

    return _LETTER_RUN_RE.sub(_replace, text)


def normalize_text(text: str, *, prefer: str = "majority") -> str:
    """Resolve RLO overrides, drop invisible Cf controls, and fold mixed-script confusables."""
    if text.isascii():
        return text
    cleaned = "".join(ch for ch in text if ch in (_RLO, _PDF) or not _is_invisible(ch))
    if _RLO in cleaned:
        cleaned = _resolve_rlo(cleaned)
    cleaned = cleaned.replace(_PDF, "")
    return fold_mixed_script(cleaned, prefer=prefer)


# END_BLOCK_TEXT_NORM
