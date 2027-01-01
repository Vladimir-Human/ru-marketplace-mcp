"""Pure barcode, ISBN, EAN, GTIN and hardware MPN identification engine.

Validates mathematical check digits (EAN-13, EAN-8, UPC-A, ISBN-10, ISBN-13),
converts ISBN-10 to ISBN-13, detects exact product identifiers in user queries
without false positives on Russian words/dates/prices/weights, extracts codes
from marketplace offers without fabrication, and classifies offers as exact,
mismatch or unverified so agents never confuse editions or hardware revisions.

Nothing in this module performs network, disk or browser I/O.
"""
# START_MODULE_CONTRACT
# PURPOSE: R-COMPARE-CODE-LOOKUP: pure mathematical check-digit validation, query code detection,
#          non-fabricating offer code extraction, and exact/mismatch/unverified match classification.
# SCOPE: Pure stdlib text/code helpers; no network, no browser, no disk I/O, no stdout writes.
# DEPENDS: stdlib collections.abc, dataclasses, re, typing.
# LINKS: M-COMPARE; M-COMPARE-CODE-LOOKUP; M-COMPARE-DECIDE; R-COMPARE-CODE-LOOKUP; R-NO-FABRICATION.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# DetectedCode: Frozen normalized product identifier with optional canonical EAN-13 and field provenance.
# OfferCodeMatch: Per-offer classification (exact, mismatch, unverified) against a queried product code.
# CodeMatchReport: Aggregate match counts and concise edition/revision diagnostic warnings.
# validate_ean13/validate_ean8/validate_upca: Strict GS1 check-digit validators rejecting all-zero/bool/float/non-ASCII.
# validate_isbn10/validate_isbn13/isbn10_to_isbn13: Real mod-11/mod-10 ISBN validation and 978 conversion.
# _scan_text_codes: Stream MPN candidates with a single lookahead until the existing distinct-code limit.
# detect_product_code: Classify a query into isbn13/ean13/upca/isbn10/ean8/mpn or None with false-positive guards.
# extract_offer_codes: Extract deduplicated valid codes from identity, variant_id, product_id, title and extra fields.
# classify_code_matches: Compare offers against a queried code and emit concise mismatch/unverified diagnostics.
# END_MODULE_MAP

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

__all__ = [
    "CodeKind", "CodeMatchReport", "DetectedCode", "MatchStatus", "OfferCodeMatch",
    "classify_code_matches", "detect_product_code", "extract_offer_codes", "isbn10_to_isbn13",
    "validate_ean8", "validate_ean13", "validate_isbn10", "validate_isbn13", "validate_upca",
]  # fmt: skip

CodeKind = Literal["isbn13", "ean13", "isbn10", "upca", "ean8", "mpn"]
MatchStatus = Literal["exact", "mismatch", "unverified"]

_BARCODE_KINDS: frozenset[str] = frozenset({"isbn13", "ean13", "isbn10", "upca", "ean8"})
_MAX_SCAN_CHARS = 16_384

# START_BLOCK_REGEXES
# Every regex uses disjoint character classes and non-nested quantifiers for O(N) runtime.
_INVISIBLE_RE = re.compile(
    r"[\u00ad\u034f\u061c\u180e\u200b-\u200f\u202a-\u202e\u2060\u2066-\u2069\ufe00-\ufe0f\ufeff\U000e0100-\U000e01ef]"
)
_ASCII_DIGITS_SEP_RE = re.compile(r"^[0-9]+(?:(?:[ \t\u00a0]+|-)[0-9]+)*$", re.ASCII)
_ISBN10_SHAPE_RE = re.compile(r"^[0-9]+(?:(?:[ \t\u00a0]+|-)[0-9]+)*(?:(?:[ \t\u00a0]+|-)?[Xx])?$", re.ASCII)
_URL_RE = re.compile(r"(?:https?|ftp)://\S+", re.IGNORECASE)
_PHONE_RE = re.compile(
    r"(?<![0-9A-Za-z])(?:\+7|8)[ \t-]*(?:\([0-9]{3}\)|[0-9]{3})[ \t-]*[0-9]{3}[ \t-]*[0-9]{2}[ \t-]*[0-9]{2}(?![0-9])"
)
_BARCODE_TIGHT_RE = re.compile(r"(?<![0-9A-Za-zА-Яа-яЁё./+-])[0-9]+(?:-[0-9]+)*(?:-?[Xx])?(?![0-9A-Za-zА-Яа-яЁё.])")
_BARCODE_SPACED_RE = re.compile(
    r"(?<![0-9A-Za-zА-Яа-яЁё./+-])[0-9]{1,7}(?:[ \t\u00a0]+[0-9]{1,7}){1,4}(?:[ \t\u00a0]+[Xx])?(?![0-9A-Za-zА-Яа-яЁё.])"
)
_CURRENCY_OR_UNIT_AFTER_RE = re.compile(
    r"[ \t\u00a0]*(?:₽|руб\.?|р\.|rub|usd|eur|cny|\$|€|%|шт\.?|кг|г|гр|мг|мл|л|мм|см|м|"
    r"гб|тб|мб|вт|квт|мач|гц|gb|tb|mb|kg|ml|mm|cm|hz|mhz|ghz|mah|w|kw)(?![0-9A-Za-zА-Яа-яЁё])",
    re.IGNORECASE,
)
_DATE_SHAPE_RE = re.compile(
    r"^(?:(?:19|20)\d{2}[-/.](?:0[1-9]|1[0-2])[-/.](?:0[1-9]|[12]\d|3[01])|"
    r"(?:0[1-9]|[12]\d|3[01])[-/.](?:0[1-9]|1[0-2])[-/.](?:19|20)\d{2})$",
    re.ASCII,
)
_MPN_TOKEN_RE = re.compile(r"(?<![0-9A-Za-zА-Яа-яЁё])[A-Za-z0-9]+(?:[-/.][A-Za-z0-9]+)*(?![0-9A-Za-zА-Яа-яЁё])")
_MPN_COMPOUND_SUFFIX_RE = re.compile(r"^[A-Za-z0-9]{1,5}-[A-Za-z0-9]{1,5}$", re.ASCII)
_MIXED_LOWER_RUN_RE = re.compile(r"[a-z]{2,}", re.ASCII)
_SPEC_UNITS = r"(?:gb|tb|mb|kb|hz|khz|mhz|ghz|w|kw|mah|wh|v|a|mm|cm|m|g|kg|ml|l|db|rpm|dpi|fps|bit|px)"
_SPEC_SLASH_RE = re.compile(rf"^\d+(?:\.\d+)?{_SPEC_UNITS}?/\d+(?:\.\d+)?{_SPEC_UNITS}?$", re.IGNORECASE | re.ASCII)
_UNIT_OR_CURRENCY_TOKEN_RE = re.compile(
    r"^\d+(?:\.\d+)?(?:gb|tb|mb|kb|kg|gr|mg|ml|mm|cm|hz|khz|mhz|ghz|mah|wh|kw|"
    r"rub|usd|eur|cny|fps|dpi|rpm|db|inch|px)$",
    re.IGNORECASE | re.ASCII,
)
_CONSUMER_MODEL_RE = re.compile(
    r"^(?:(?:rtx|gtx|rx|arc|core|i[3579]|r[3579]|ryzen|intel|amd|nvidia|geforce|radeon|"
    r"iphone|ipad|galaxy|pixel|redmi|poco|xiaomi|lga|am|sata|nvme|atx|sfx|gen|rev|mk|ver|v)"
    r"[-.]?\d{1,5}(?:ti|tisuper|super|xt|xtx|gre|x3d|kf|ks|pro|max|plus|ultra|mini|se|fe|[a-z]{0,2})?|"
    r"(?:ddr|gddr|lpddr)[3-7]x?(?:-\d{3,5}(?:mhz|mt)?)?|"
    r"(?:amd|arm|x86|win|windows|mac|ios)[-_]?\d{1,3}[-_]?(?:bit|pro|home|lts)|"
    r"(?:galaxy|macbook|iphone|ipad|redmi|poco|xiaomi|s\d{2})[a-z0-9]{0,4}(?:ultra|pro|max|plus|mini|air|lite)|"
    r"(?:type[-_]?[abc]|usb[-_]?[abc]?|pcie|hdmi|dp|wifi|wi-fi|bt)[-.]?\d(?:\.\d+)?[a-z]?|"
    r"\d{4,5}(?:x3d|xtx|xt|ti|kf|ks|super|gre|k|f|t|h|hx|hs|u))$",
    re.IGNORECASE | re.ASCII,
)
# END_BLOCK_REGEXES


# START_BLOCK_DATA_MODELS
@dataclass(frozen=True)
class DetectedCode:
    """Normalized product identifier with optional canonical EAN-13 and source field."""

    kind: CodeKind
    raw: str
    normalized: str
    canonical_ean13: str | None = None
    field: str = ""


@dataclass(frozen=True)
class OfferCodeMatch:
    """Classification of one marketplace offer against a queried product code."""

    index: int
    source: str
    product_id: str
    status: MatchStatus
    matched_code: DetectedCode | None
    offer_codes: tuple[DetectedCode, ...]
    reason: str


@dataclass(frozen=True)
class CodeMatchReport:
    """Aggregate exact/mismatch/unverified report and concise diagnostic warnings."""

    query_code: DetectedCode | None
    matches: tuple[OfferCodeMatch, ...]
    exact_count: int
    mismatch_count: int
    unverified_count: int
    warnings: tuple[str, ...]


# END_BLOCK_DATA_MODELS


# START_BLOCK_CHECK_DIGITS
def _clean_code_text(value: Any) -> str:
    if isinstance(value, bool):
        return ""
    if isinstance(value, int):
        # Guard against >4300-digit int->str ValueError; valid numeric codes are at most 13 digits.
        return str(value) if 0 < value <= 9_999_999_999_999 else ""
    if not isinstance(value, str):
        return ""
    return _INVISIBLE_RE.sub("", value).strip()


def _extract_ascii_digits(value: Any, expected_len: int) -> str | None:
    text = _clean_code_text(value)
    if not text or len(text) > expected_len * 2 + 4:
        return None
    if not _ASCII_DIGITS_SEP_RE.fullmatch(text):
        return None
    digits = re.sub(r"[ \t\u00a0-]+", "", text)
    if len(digits) != expected_len or set(digits) == {"0"}:
        return None
    return digits


def _gs1_check_digit(body: str) -> int:
    total = sum(int(ch) * (3 if idx % 2 == 0 else 1) for idx, ch in enumerate(reversed(body)))
    return (10 - (total % 10)) % 10


def validate_ean13(code: Any) -> bool:
    """Verify a 13-digit EAN/GTIN-13 code using its GS1 mod-10 check digit."""
    digits = _extract_ascii_digits(code, 13)
    return digits is not None and _gs1_check_digit(digits[:-1]) == int(digits[-1])


def validate_ean8(code: Any) -> bool:
    """Verify an 8-digit EAN-8/GTIN-8 code using its GS1 mod-10 check digit."""
    digits = _extract_ascii_digits(code, 8)
    return digits is not None and _gs1_check_digit(digits[:-1]) == int(digits[-1])


def validate_upca(code: Any) -> bool:
    """Verify a 12-digit UPC-A/GTIN-12 code using its GS1 mod-10 check digit."""
    digits = _extract_ascii_digits(code, 12)
    return digits is not None and _gs1_check_digit(digits[:-1]) == int(digits[-1])


def _clean_isbn10(code: Any) -> str | None:
    text = _clean_code_text(code)
    if not text or len(text) > 24 or not _ISBN10_SHAPE_RE.fullmatch(text):
        return None
    cleaned = re.sub(r"[ \t\u00a0-]+", "", text).upper()
    if len(cleaned) != 10 or set(cleaned) == {"0"}:
        return None
    if not cleaned[:9].isdigit() or (not cleaned[9].isdigit() and cleaned[9] != "X"):
        return None
    return cleaned


def validate_isbn10(code: Any) -> bool:
    """Verify a 10-character ISBN-10 code using its mod-11 weighted check digit."""
    cleaned = _clean_isbn10(code)
    if cleaned is None:
        return False
    total = sum((10 - idx) * (10 if ch == "X" else int(ch)) for idx, ch in enumerate(cleaned))
    return total % 11 == 0


def validate_isbn13(code: Any) -> bool:
    """Verify a 13-digit Bookland (978/979) ISBN-13 code using its GS1 check digit."""
    digits = _extract_ascii_digits(code, 13)
    if digits is None or not digits.startswith(("978", "979")):
        return False
    return _gs1_check_digit(digits[:-1]) == int(digits[-1])


def isbn10_to_isbn13(code: Any) -> str | None:
    """Convert a valid ISBN-10 to its canonical 13-digit ISBN-13, or None if invalid."""
    cleaned = _clean_isbn10(code)
    if cleaned is None or not validate_isbn10(cleaned):
        return None
    body = "978" + cleaned[:9]
    return body + str(_gs1_check_digit(body))


# END_BLOCK_CHECK_DIGITS


# START_BLOCK_DETECTION
def _classify_barcode_span(raw: str, *, field: str = "") -> DetectedCode | None:
    if _DATE_SHAPE_RE.fullmatch(raw):
        return None
    if validate_isbn13(raw):
        norm = re.sub(r"[ \t\u00a0-]+", "", raw)
        return DetectedCode(kind="isbn13", raw=raw, normalized=norm, canonical_ean13=norm, field=field)
    if validate_ean13(raw):
        norm = re.sub(r"[ \t\u00a0-]+", "", raw)
        return DetectedCode(kind="ean13", raw=raw, normalized=norm, canonical_ean13=norm, field=field)
    if validate_upca(raw):
        norm = re.sub(r"[ \t\u00a0-]+", "", raw)
        return DetectedCode(kind="upca", raw=raw, normalized=norm, canonical_ean13="0" + norm, field=field)
    if validate_isbn10(raw):
        norm = re.sub(r"[ \t\u00a0-]+", "", raw).upper()
        return DetectedCode(
            kind="isbn10", raw=raw, normalized=norm, canonical_ean13=isbn10_to_isbn13(norm), field=field
        )
    if validate_ean8(raw):
        norm = re.sub(r"[ \t\u00a0-]+", "", raw)
        return DetectedCode(kind="ean8", raw=raw, normalized=norm, canonical_ean13=None, field=field)
    return None


def _alnum_transitions(text: str) -> int:
    prev_digit: bool | None = None
    transitions = 0
    for ch in text:
        if not ch.isalnum():
            continue
        is_digit = ch.isdigit()
        if prev_digit is not None and is_digit != prev_digit:
            transitions += 1
        prev_digit = is_digit
    return transitions


def _is_valid_mpn(token: str) -> bool:
    if not token or not token.isascii() or not (7 <= len(token) <= 40):
        return False
    if _DATE_SHAPE_RE.fullmatch(token):
        return False
    alnum = "".join(ch for ch in token.upper() if ch.isalnum())
    if not (7 <= len(alnum) <= 32):
        return False
    n_alpha = sum(ch.isalpha() for ch in alnum)
    n_digit = sum(ch.isdigit() for ch in alnum)
    if n_alpha < 2 or n_digit < 2:
        return False
    if (
        _SPEC_SLASH_RE.fullmatch(token)
        or _UNIT_OR_CURRENCY_TOKEN_RE.fullmatch(token)
        or _CONSUMER_MODEL_RE.fullmatch(token)
    ):
        return False
    # Reject CamelCase consumer names (GalaxyS24Ultra, MacBook14Pro, Win11Pro, Type-C2.0, AMD64-bit).
    if any(ch.isupper() for ch in token) and _MIXED_LOWER_RUN_RE.search(token):
        return False
    if any(sep in token for sep in ("-", "/", ".", " ")):
        parts = [p for p in re.split(r"[-/. ]+", token) if p]
        return len(parts) >= 2
    if _alnum_transitions(alnum) >= 2:
        return True
    # Long vendor OEM codes such as Intel Tray CM8071504820805 (2-4 letters + 6+ digits).
    return bool(re.fullmatch(r"[A-Z]{2,4}\d{6,}", alnum))


_MAX_CODES_PER_SCAN = 32


def _span_overlaps(span: tuple[int, int], spans: list[tuple[int, int]]) -> bool:
    start, end = span
    return any(not (end <= s or start >= e) for s, e in spans)


def _scan_text_codes(text: str, *, field: str = "") -> list[DetectedCode]:
    cleaned = _INVISIBLE_RE.sub("", text)[:_MAX_SCAN_CHARS]
    scrubbed = _PHONE_RE.sub(" ", _URL_RE.sub(" ", cleaned))
    found: list[DetectedCode] = []
    barcode_spans: list[tuple[int, int]] = []
    seen_keys: set[tuple[str, str]] = set()

    for pattern in (_BARCODE_TIGHT_RE, _BARCODE_SPACED_RE):
        for match in pattern.finditer(scrubbed):
            if len(found) >= _MAX_CODES_PER_SCAN:
                return found
            span = (match.start(), match.end())
            if _span_overlaps(span, barcode_spans):
                continue
            raw = match.group(0)
            if len(raw) > 24 or _CURRENCY_OR_UNIT_AFTER_RE.match(scrubbed, match.end()):
                continue
            code = _classify_barcode_span(raw, field=field)
            if code is not None:
                key = (code.kind, code.normalized)
                if key not in seen_keys:
                    seen_keys.add(key)
                    found.append(code)
                barcode_spans.append(span)

    tokens = _MPN_TOKEN_RE.finditer(scrubbed)
    mpn_norm_cache: dict[str, str] = {}

    def _cached_mpn_norm(candidate: str) -> str:
        hit = mpn_norm_cache.get(candidate)
        if hit is None:
            hit = "".join(ch for ch in candidate.upper() if ch.isalnum()) if _is_valid_mpn(candidate) else ""
            mpn_norm_cache[candidate] = hit
        return hit

    pending = None
    while len(found) < _MAX_CODES_PER_SCAN:
        token = pending if pending is not None else next(tokens, None)
        if token is None:
            break
        pending = None
        raw = token.group(0)
        if barcode_spans and _span_overlaps((token.start(), token.end()), barcode_spans):
            continue
        norm = _cached_mpn_norm(raw)
        if not norm:
            continue
        if raw.upper().startswith("GV-"):
            # Keep an unconsumed suffix: it may start an independent part number.
            pending = next(tokens, None)
            if pending is not None and scrubbed[token.end() : pending.start()] == " ":
                nxt_raw = pending.group(0)
                if (
                    len(nxt_raw) <= 8
                    and _MPN_COMPOUND_SUFFIX_RE.fullmatch(nxt_raw)
                    and not _cached_mpn_norm(nxt_raw)
                    and not (any(c.isupper() for c in nxt_raw) and _MIXED_LOWER_RUN_RE.search(nxt_raw))
                    and not _CONSUMER_MODEL_RE.fullmatch(nxt_raw)
                    and any(c.isdigit() for c in nxt_raw)
                    and any(c.isalpha() for c in nxt_raw)
                ):
                    compound = f"{raw} {nxt_raw}"
                    compound_norm = _cached_mpn_norm(compound)
                    if compound_norm:
                        raw, norm = compound, compound_norm
                        pending = None
        key = ("mpn", norm)
        if key not in seen_keys:
            seen_keys.add(key)
            found.append(DetectedCode(kind="mpn", raw=raw, normalized=norm, canonical_ean13=None, field=field))

    return found


_KIND_PRIORITY: dict[CodeKind, int] = {"isbn13": 0, "ean13": 1, "upca": 2, "isbn10": 3, "ean8": 4, "mpn": 5}


# START_CONTRACT: detect_product_code
# PURPOSE: R-COMPARE-CODE-LOOKUP.detect: identify the primary barcode or hardware MPN in a search query.
# INPUTS: Free-form query string (untrusted user/caller input).
# OUTPUTS: Highest-priority DetectedCode (isbn13 > ean13 > upca > isbn10 > ean8 > mpn), or None.
# SIDE_EFFECTS: None.
def detect_product_code(query: Any) -> DetectedCode | None:
    """Detect a valid EAN/ISBN/UPC barcode or hardware MPN in ``query``, or return None."""
    if not isinstance(query, str):
        return None
    stripped = _INVISIBLE_RE.sub("", query).strip()
    if not stripped:
        return None
    codes = _scan_text_codes(stripped)
    if not codes:
        return None
    return min(codes, key=lambda item: _KIND_PRIORITY[item.kind])


# END_CONTRACT: detect_product_code
# END_BLOCK_DETECTION


# START_BLOCK_EXTRACTION_AND_CLASSIFICATION
def _get_field(obj: Any, name: str) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(name)
    return getattr(obj, name, None)


def _extract_from_value(
    value: Any, *, field: str, strict_mpn: bool = False, scanned: set[str] | None = None
) -> list[DetectedCode]:
    text = _clean_code_text(value)
    if not text:
        return []
    direct = _classify_barcode_span(text, field=field)
    if direct is not None:
        return [direct]
    if strict_mpn and _is_valid_mpn(text):
        norm = "".join(ch for ch in text.upper() if ch.isalnum())
        return [DetectedCode(kind="mpn", raw=text, normalized=norm, canonical_ean13=None, field=field)]
    # Only share free-text work within an offer. A direct barcode suppressed as a
    # store SKU must still be considered in the title, and strict MPN rules differ.
    if scanned is not None:
        if text in scanned:
            return []
        scanned.add(text)
    return _scan_text_codes(text, field=field)


_STRUCTURED_CODE_KEYS = (
    "gtin", "ean", "ean13", "ean8", "barcode", "isbn", "isbn13", "isbn10", "upc", "upca",
    "mpn", "manufacturer_part_number",
)  # fmt: skip


# START_CONTRACT: extract_offer_codes
# PURPOSE: R-COMPARE-CODE-LOOKUP.extract: collect deduplicated valid codes from an offer without fabrication.
# INPUTS: MarketOffer, Mapping or attribute object, plus optional extra_fields mapping.
# OUTPUTS: Tuple of DetectedCode ordered by field provenance (identity > extra_fields > variant_id > product_id > title).
# SIDE_EFFECTS: None; input offer is never mutated.
def extract_offer_codes(
    offer: Any,
    *,
    extra_fields: Mapping[str, Any] | None = None,
) -> tuple[DetectedCode, ...]:
    """Extract normalized EAN/ISBN/UPC/MPN codes from an offer without fabricating invalid values."""
    if offer is None:
        return ()
    candidates: list[DetectedCode] = []

    identity = _get_field(offer, "identity")
    if identity is not None:
        gtin_val = _get_field(identity, "gtin")
        if gtin_val:
            candidates.extend(_extract_from_value(gtin_val, field="identity.gtin"))
        mpn_val = _get_field(identity, "mpn")
        if mpn_val:
            candidates.extend(_extract_from_value(mpn_val, field="identity.mpn", strict_mpn=True))

    for key in _STRUCTURED_CODE_KEYS:
        val = _get_field(offer, key)
        if val:
            candidates.extend(
                _extract_from_value(val, field=key, strict_mpn=(key in {"mpn", "manufacturer_part_number"}))
            )

    if extra_fields:
        for key, val in extra_fields.items():
            if val:
                candidates.extend(
                    _extract_from_value(
                        val, field=f"extra.{key}", strict_mpn=(key in {"mpn", "manufacturer_part_number"})
                    )
                )

    scanned: set[str] = set()
    for attr in ("variant_id", "product_id", "title"):
        val = _get_field(offer, attr)
        if not val:
            continue
        extracted = _extract_from_value(val, field=attr, strict_mpn=attr != "title", scanned=scanned)
        if attr in {"product_id", "variant_id"}:
            raw_id = _clean_code_text(val)
            # Bare 8/10/12-digit numeric store SKUs (WB nm_id, Ozon SKU, Yandex variant) collide with
            # EAN-8 / ISBN-10 / UPC-A check digits ~9-10% of the time; keep explicit GTINs, 13-digit EANs or MPNs.
            if raw_id.isascii() and raw_id.isdigit() and len(raw_id) in (8, 10, 12):
                extracted = [c for c in extracted if c.kind not in {"ean8", "isbn10", "upca"}]
        candidates.extend(extracted)

    deduped: list[DetectedCode] = []
    seen: set[tuple[str, str]] = set()
    for code in candidates:
        key_pair = (code.kind, code.normalized)
        if key_pair not in seen:
            seen.add(key_pair)
            deduped.append(code)
    return tuple(deduped)


# END_CONTRACT: extract_offer_codes


def _codes_match_exact(query_code: DetectedCode, offer_code: DetectedCode) -> bool:
    if query_code.kind == offer_code.kind and query_code.normalized == offer_code.normalized:
        return True
    return (
        query_code.canonical_ean13 is not None
        and offer_code.canonical_ean13 is not None
        and query_code.canonical_ean13 == offer_code.canonical_ean13
    )


def _same_code_family(query_code: DetectedCode, offer_code: DetectedCode) -> bool:
    if query_code.kind == offer_code.kind:
        return True
    if query_code.kind in _BARCODE_KINDS and offer_code.kind in _BARCODE_KINDS:
        return query_code.canonical_ean13 is not None and offer_code.canonical_ean13 is not None
    return False


# START_CONTRACT: classify_code_matches
# PURPOSE: R-COMPARE-CODE-LOOKUP.classify: tag offers as exact, mismatch or unverified and emit concise warnings.
# INPUTS: DetectedCode (or raw query string / None) and a sequence of marketplace offers.
# OUTPUTS: CodeMatchReport with per-offer tags, counts and diagnostic warnings (code_mismatch/code_unverified/info:code_lookup).
# SIDE_EFFECTS: None; input offers are never mutated.
def classify_code_matches(
    query_code: DetectedCode | str | None,
    offers: Sequence[Any],
) -> CodeMatchReport:
    """Classify each offer as ``exact``, ``mismatch`` or ``unverified`` against ``query_code``."""
    resolved = detect_product_code(query_code) if isinstance(query_code, str) else query_code
    if resolved is None:
        return CodeMatchReport(None, (), 0, 0, 0, ())

    matches: list[OfferCodeMatch] = []
    mismatched_refs: list[str] = []
    exact_count = mismatch_count = unverified_count = 0

    for idx, offer in enumerate(offers):
        source = str(_get_field(offer, "source") or "")
        product_id = str(_get_field(offer, "product_id") or "")
        offer_codes = extract_offer_codes(offer)
        same_family = [code for code in offer_codes if _same_code_family(resolved, code)]
        exact_hits = [code for code in same_family if _codes_match_exact(resolved, code)]
        conflicts = [code for code in same_family if not _codes_match_exact(resolved, code)]

        if exact_hits and not conflicts:
            status: MatchStatus = "exact"
            matched = exact_hits[0]
            reason = f"exact {resolved.kind} match ({matched.field or 'offer'})"
            exact_count += 1
        elif conflicts:
            status = "mismatch"
            matched = conflicts[0]
            if exact_hits:
                reason = f"offer lists conflicting {resolved.kind} codes ({exact_hits[0].normalized} vs {matched.normalized})"
            else:
                reason = f"offer carries different {matched.kind} ({matched.normalized} != {resolved.normalized})"
            mismatch_count += 1
            ref = f"{source or '?'}/{product_id or idx} ({matched.normalized})"
            mismatched_refs.append(ref)
        else:
            status = "unverified"
            matched = None
            reason = f"no {resolved.kind} exposed on offer; title-only fuzzy match"
            unverified_count += 1

        matches.append(
            OfferCodeMatch(
                index=idx,
                source=source,
                product_id=product_id,
                status=status,
                matched_code=matched,
                offer_codes=offer_codes,
                reason=reason,
            )
        )

    warnings: list[str] = []
    if mismatch_count:
        sample = ", ".join(mismatched_refs[:3])
        extra = f" and {mismatch_count - 3} more" if mismatch_count > 3 else ""
        warnings.append(
            f"code_mismatch: {mismatch_count} offer(s) carry a different {resolved.kind} than "
            f"{resolved.normalized} ({sample}{extra}) — verify edition/revision before quoting"
        )
    if offers and exact_count == 0 and unverified_count > 0:
        warnings.append(
            f"code_unverified: none of {len(offers)} offer(s) exposed {resolved.kind} {resolved.normalized} — "
            f"results are title-only fuzzy matches; verify before quoting"
        )
    elif exact_count > 0 and unverified_count > 0:
        warnings.append(
            f"info:code_lookup: {resolved.kind}={resolved.normalized}: "
            f"exact={exact_count}, mismatch={mismatch_count}, unverified={unverified_count}"
        )

    return CodeMatchReport(
        query_code=resolved,
        matches=tuple(matches),
        exact_count=exact_count,
        mismatch_count=mismatch_count,
        unverified_count=unverified_count,
        warnings=tuple(warnings),
    )


# END_CONTRACT: classify_code_matches
# END_BLOCK_EXTRACTION_AND_CLASSIFICATION
