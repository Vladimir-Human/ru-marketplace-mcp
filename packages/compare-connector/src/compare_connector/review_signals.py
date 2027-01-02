"""Pure deterministic review authenticity & recurring defect signal analyzer.

Zero-LLM, zero-network, zero-PII statistical diagnostics over normalized or
connector-native buyer reviews (Wildberries, Ozon, Yandex Market, Eldorado,
Price.ru, 28BIT, or plain dicts).

Never fabricates an arbitrary composite "fake score": exposes transparent
counts, ratios, matched clusters, sample sizes, and negation-guarded defect
topic counts so callers and users can inspect the underlying evidence directly.
"""
# START_MODULE_CONTRACT
# PURPOSE: Compute deterministic statistical authenticity anomalies and negation-guarded recurring defect counts over buyer reviews.
# SCOPE: 100% pure offline analysis over review dicts/models; zero network, zero I/O, zero LLM, zero PII retention, no fabricated composite score.
# DEPENDS: pydantic; stdlib collections,dataclasses,datetime,heapq,math,re,statistics,unicodedata,typing.
# LINKS: M-REVIEW-SIGNALS; M-COMPARE; R-REVIEW-SIGNALS; R-NO-FABRICATION; R-NO-PERSONAL-DATA.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# DateBurstWindow: One detected short-window concentration of reviews against baseline cadence.
# DateBurstSignals: Timeline span, peak day stats and detected anomalous burst windows.
# DuplicateCluster: Connected cluster of near-duplicate or exact-duplicate review indices.
# DuplicateSignals: Pairwise shingle Jaccard summary and connected duplicate clusters.
# ShortFiveStarSignals: Zero-text and ultra-short 5-star share compared against 1-4 star baseline.
# RatingSkewSignals: Star counts, shares, moments and bimodal/saturation/1-star-spike indicators.
# DefectTopicCount: Recurring defect topic mention count, low-rating count and review indices.
# ReviewSignalsReport: Top-level transparent statistical report over a review batch.
# _review_text: Prepare display and matching text once; keep the full Unicode path for noncanonical fields.
# _candidate_group_pairs: Bound possible Jaccard overlap before computing exact scores (R-REVIEW-SIGNALS.exact-filter).
# analyze_review_signals: Pure entry point computing all five signal groups deterministically.
# END_MODULE_MAP

from __future__ import annotations

import datetime as dt
import heapq
import math
import re
import statistics
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, Field

__all__ = [
    "DEFECT_TOPICS",
    "DateBurstSignals",
    "DateBurstWindow",
    "DefectTopicCount",
    "DuplicateCluster",
    "DuplicateSignals",
    "RatingSkewSignals",
    "ReviewSignalsReport",
    "ShortFiveStarSignals",
    "analyze_review_signals",
]

# START_BLOCK_CONSTANTS_AND_MODELS
DEFAULT_BURST_WINDOW_DAYS = 3
DEFAULT_BURST_MIN_COUNT = 5
DEFAULT_BURST_SHARE_THRESHOLD = 0.40
DEFAULT_BURST_RATIO_THRESHOLD = 3.0
DEFAULT_DUPLICATE_MIN_CHARS = 20
DEFAULT_DUPLICATE_THRESHOLD = 0.75
DEFAULT_MAX_COMPARED_REVIEWS = 500
DEFAULT_ULTRA_SHORT_MAX_CHARS = 20
_MAX_INDICES_PER_TOPIC = 25
_MAX_PREVIEW_CHARS = 120

# This subset of word characters is already invariant under NFKC and casefold.
# Only spaces can need collapsing. In particular ё is outside а-я and still folds to е.
_PLAIN_WORDS = re.compile(r"[a-zа-я0-9_ ]*")
_INVISIBLE_UNICODE_RE = re.compile(r"[\u00ad\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]")
_NON_WORD_RE = re.compile(r"[^\w\s]", re.UNICODE)
_NEGATION_BEFORE_RE = re.compile(
    r"(?<!\w)(?:без|не|нет|ни|никак\w*|отсутству\w*|исключен\w*)\s+"
    r"(?:(?:какого\s+либо|какой\s+либо|каких\s+либо|всякого|особого|сильного|лишнего|заметного)\s+)?"
    r"(?:[а-яёa-z0-9]+\s+(?:и|или)\s+)?$",
    re.IGNORECASE,
)
_NEGATION_AFTER_RE = re.compile(
    r"^\s*(?:(?:и|или)\s+[а-яёa-z0-9]+\s+)?"
    r"(?:нет|нету|не\s+обнаружен\w*|не\s+выявлен\w*|не\s+замечен\w*|не\s+наблюда\w*|не\s+было|не\s+бывает|отсутству\w*|исключен\w*)(?!\w)",
    re.IGNORECASE,
)
# Match a whole contact token, including international names and domains, before cutting the preview.
_CONTACT_PII_RE = re.compile(r"(?<!\S)[^@\s]*@\S*")
_URL_PII_RE = re.compile(r"(?:https?://|www\.|t\.me/)\S+", re.IGNORECASE)
# Punctuation includes Unicode dashes and spaces. Count the actual digits in the match before masking.
_PHONE_PII_RE = re.compile(r"(?<!\d)\+?\d[\d\W_]{8,}\d(?!\d)")

_RU_DOT_DATE_RE = re.compile(r"^(\d{1,2})\.(\d{1,2})\.(\d{4})$")
_RU_TEXT_DATE_RE = re.compile(r"^(\d{1,2})\s+([а-яё]+)\s+(\d{4})(?:\s*г\.?)?$", re.IGNORECASE)
_RU_MONTHS: tuple[tuple[str, int], ...] = (
    ("январ", 1),
    ("феврал", 2),
    ("март", 3),
    ("апрел", 4),
    ("ма", 5),
    ("июн", 6),
    ("июл", 7),
    ("август", 8),
    ("сентябр", 9),
    ("октябр", 10),
    ("ноябр", 11),
    ("декабр", 12),
)

# Each defect topic carries: (topic_id, label_ru, necessary_substrings, negation_guarded_pattern, already_negated_pattern | None).
_DEFECT_SPECS: tuple[tuple[str, str, tuple[str, ...], re.Pattern[str], re.Pattern[str] | None], ...] = (
    (
        "defect_brak",
        "Брак / дефект",
        ("брак", "дефект"),
        re.compile(r"\b(?:брак\w*|дефект\w*)\b"),
        None,
    ),
    (
        "noise",
        "Шум / гул / писк",
        ("шум", "гуд", "пищ", "трещ", "свист"),
        re.compile(r"\b(?:шум(?!оподав|оизол|одав)\w*|гуд[ия]\w*|пищ[иа]\w*|трещ[иа]\w*|свист\w*)\b"),
        None,
    ),
    (
        "overheating",
        "Перегрев / сильный нагрев",
        ("перегрев", "греетс", "нагрев", "кипит", "обжигает"),
        re.compile(r"\b(?:перегрев\w*|греетс\w*|сильно\s+нагрев\w*|нагреваетс\w*|кипит|обжигает)\b"),
        None,
    ),
    (
        "broken_dead",
        "Сломался / не работает",
        ("сломал", "сломан", "строя", "перестал", "не работа", "не включа", "не запуска", "не заряжа"),
        re.compile(r"\b(?:сломал\w*|сломан\w*|вышел\s+из\s+строя|вышла\s+из\s+строя|перестал\w*\s+работать)\b"),
        re.compile(r"\b(?:не\s+работа\w*|не\s+включа\w*|не\s+запуска\w*|не\s+заряжа\w*)\b"),
    ),
    (
        "counterfeit",
        "Подделка / неоригинал",
        ("подделк", "оригинал", "фальшив", "реплик", "контрафакт", "пален", "палён"),
        re.compile(r"\b(?:подделк\w*|неоригинал\w*|фальшив\w*|реплик\w*|контрафакт\w*|пал[её]н\w*)\b"),
        re.compile(r"\bне\s+оригинал\w*\b"),
    ),
    (
        "expired",
        "Просрочка / истёк срок годности",
        ("просроч", "срок"),
        re.compile(r"\b(?:просроч\w*|ист[её]к\w*\s+срок|вышел\s+срок|срок\s+годности\s+ист[её]к)\b"),
        None,
    ),
    (
        "opened_damaged",
        "Вскрытая упаковка / повреждения",
        ("вскрыт", "поврежд", "помя", "разбит", "поцарапан", "трещин", "порван"),
        re.compile(r"\b(?:вскрыт\w*|поврежд[её]н\w*|помя[тл]\w*|разбит\w*|поцарапан\w*|трещин\w*|порван\w*)\b"),
        None,
    ),
)

DEFECT_TOPICS: tuple[str, ...] = tuple(spec[0] for spec in _DEFECT_SPECS)


class DateBurstWindow(BaseModel):
    """One anomalous multi-day concentration of reviews relative to baseline cadence."""

    start_date: str = Field(description="Inclusive window start date (YYYY-MM-DD).")
    end_date: str = Field(description="Inclusive window end date (YYYY-MM-DD).")
    review_count: int = Field(description="Dated reviews falling inside this window.")
    share_of_dated: float = Field(description="Fraction of all dated reviews falling inside this window.")
    five_star_count: int = Field(description="Number of 5-star reviews inside this window.")
    baseline_expected: float = Field(description="Uniform baseline expected count for a window of this width.")
    concentration_ratio: float = Field(description="Observed review_count divided by baseline_expected.")


class DateBurstSignals(BaseModel):
    """Timeline concentration statistics and detected burst windows."""

    window_days: int = Field(default=DEFAULT_BURST_WINDOW_DAYS, description="Burst sliding-window width in days.")
    dated_reviews: int = Field(default=0, description="Number of reviews with a valid full calendar date.")
    unique_days: int = Field(default=0, description="Distinct calendar days observed.")
    span_days: int = Field(default=0, description="Inclusive day span between earliest and latest review date.")
    mean_per_active_day: float | None = Field(default=None, description="Mean reviews per active calendar day.")
    mean_per_span_day: float | None = Field(default=None, description="Mean reviews per calendar day across span.")
    max_single_day_date: str | None = Field(default=None, description="Peak single calendar day (YYYY-MM-DD).")
    max_single_day_count: int = Field(default=0, description="Review count on the peak single day.")
    max_single_day_share: float | None = Field(default=None, description="Peak day share of dated reviews.")
    detected: bool = Field(default=False, description="True when at least one anomalous burst window was detected.")
    insufficient_data: bool = Field(
        default=True, description="True when sample size or timeline span is too small for burst detection."
    )
    anomalous_windows: list[DateBurstWindow] = Field(
        default_factory=list, description="Detected non-overlapping burst windows sorted by count."
    )


class DuplicateCluster(BaseModel):
    """One connected group of near-duplicate or exact-duplicate reviews."""

    review_indices: list[int] = Field(description="0-based indices into the input review sequence.")
    size: int = Field(description="Number of reviews in this cluster.")
    min_similarity: float = Field(description="Lowest pairwise Jaccard similarity among matched edges in cluster.")
    max_similarity: float = Field(description="Highest pairwise Jaccard similarity among matched edges in cluster.")
    exact_match_pairs: int = Field(description="Number of exact normalized-text duplicate pairs in cluster.")
    sample_preview: str = Field(default="", description="Truncated sanitized text preview from the first cluster item.")


class DuplicateSignals(BaseModel):
    """Near-duplicate text shingling summary (Jaccard over normalized word 3-grams and char 5-grams)."""

    compared_reviews: int = Field(default=0, description="Reviews meeting minimum length and cap for comparison.")
    min_text_chars: int = Field(default=DEFAULT_DUPLICATE_MIN_CHARS, description="Minimum normalized length compared.")
    threshold: float = Field(default=DEFAULT_DUPLICATE_THRESHOLD, description="Jaccard threshold for matching pairs.")
    pair_count: int = Field(default=0, description="Number of matched near-duplicate review pairs.")
    exact_duplicate_pair_count: int = Field(default=0, description="Number of exact normalized-text duplicate pairs.")
    reviews_in_clusters: int = Field(default=0, description="Total distinct reviews participating in >=1 cluster.")
    duplicate_review_share: float | None = Field(
        default=None, description="reviews_in_clusters / compared_reviews, or None when compared_reviews == 0."
    )
    truncated: bool = Field(default=False, description="True when eligible reviews exceeded max_compared_reviews.")
    clusters: list[DuplicateCluster] = Field(default_factory=list, description="Connected near-duplicate clusters.")


class ShortFiveStarSignals(BaseModel):
    """Zero-text and ultra-short 5-star inflation metrics alongside 1-4 star baseline."""

    ultra_short_max_chars: int = Field(
        default=DEFAULT_ULTRA_SHORT_MAX_CHARS, description="Maximum stripped character length counted as ultra-short."
    )
    five_star_count: int = Field(default=0, description="Total 5-star reviews in the sample.")
    five_star_zero_text_count: int = Field(default=0, description="5-star reviews with empty text/pros/cons.")
    five_star_zero_text_share: float | None = Field(default=None, description="Share of 5-star reviews with zero text.")
    five_star_ultra_short_count: int = Field(
        default=0, description="5-star reviews with 1..ultra_short_max_chars characters."
    )
    five_star_ultra_short_share: float | None = Field(
        default=None, description="Share of 5-star reviews that are ultra-short."
    )
    five_star_low_content_count: int = Field(default=0, description="Zero-text + ultra-short 5-star review count.")
    five_star_low_content_share: float | None = Field(
        default=None, description="Share of 5-star reviews with zero-text or ultra-short body."
    )
    low_content_five_star_share_of_total: float | None = Field(
        default=None, description="Low-content 5-star reviews divided by total rated reviews."
    )
    non_five_star_low_content_share: float | None = Field(
        default=None, description="Baseline low-content share among 1-4 star reviews."
    )
    elevated: bool = Field(
        default=False, description="True when five_star_count >= 5 and five_star_low_content_share >= 0.60."
    )


class RatingSkewSignals(BaseModel):
    """Star-rating distribution counts, shares, moments and skew flags."""

    star_counts: dict[int, int] = Field(
        default_factory=lambda: {1: 0, 2: 0, 3: 0, 4: 0, 5: 0},
        description="Exact counts per integer star bucket 1..5.",
    )
    star_shares: dict[int, float] = Field(default_factory=dict, description="Exact share per star bucket 1..5.")
    mean_rating: float | None = Field(default=None, description="Arithmetic mean rating across rated reviews.")
    median_rating: float | None = Field(default=None, description="Median rating across rated reviews.")
    std_dev: float | None = Field(default=None, description="Population standard deviation of ratings.")
    five_star_share: float | None = Field(default=None, description="Share of rated reviews equal to 5 stars.")
    one_star_share: float | None = Field(default=None, description="Share of rated reviews equal to 1 star.")
    middle_star_share: float | None = Field(default=None, description="Combined 2+3+4 star share.")
    five_star_saturation: bool = Field(default=False, description="True when rated >= 10 and 5-star share >= 0.85.")
    one_star_spike: bool = Field(default=False, description="True when rated >= 10 and 1-star share >= 0.25.")
    bimodal: bool = Field(
        default=False,
        description="True when rated >= 10, 5-star >= 0.30, 1-star >= 0.20 and middle (2-4) <= 0.25.",
    )


class DefectTopicCount(BaseModel):
    """Negation-guarded recurring defect topic tally."""

    topic: str = Field(description="Canonical defect topic identifier.")
    label_ru: str = Field(description="Human-readable Russian defect topic label.")
    mention_count: int = Field(description="Number of distinct reviews mentioning this defect positively.")
    share_of_text_reviews: float | None = Field(default=None, description="mention_count divided by reviews_with_text.")
    low_rating_count: int = Field(description="Mentions occurring in 1-3 star reviews.")
    review_indices: list[int] = Field(
        default_factory=list, description="Up to 25 0-based indices of reviews mentioning this defect."
    )


class ReviewSignalsReport(BaseModel):
    """Transparent statistical authenticity and defect report over buyer reviews (no fabricated score)."""

    sample_size: int = Field(default=0, description="Total input review records analyzed.")
    rated_reviews: int = Field(default=0, description="Reviews with a valid 1..5 rating.")
    dated_reviews: int = Field(default=0, description="Reviews with a valid full calendar date.")
    unparsed_date_reviews: int = Field(
        default=0, description="Reviews carrying a date value without a parseable full date."
    )
    reviews_with_text: int = Field(default=0, description="Reviews containing non-empty text/pros/cons/comment.")
    date_bursts: DateBurstSignals = Field(default_factory=DateBurstSignals)
    duplicates: DuplicateSignals = Field(default_factory=DuplicateSignals)
    short_five_star: ShortFiveStarSignals = Field(default_factory=ShortFiveStarSignals)
    rating_skew: RatingSkewSignals = Field(default_factory=RatingSkewSignals)
    defect_topics: list[DefectTopicCount] = Field(
        default_factory=list, description="Defect topics with mention_count > 0, sorted descending by mention_count."
    )
    defect_topic_counts: dict[str, int] = Field(
        default_factory=lambda: dict.fromkeys(DEFECT_TOPICS, 0),
        description="Exact mention count for every tracked defect topic.",
    )
    notes: list[str] = Field(default_factory=list, description="Honest factual summary notes on sample coverage.")


@dataclass(frozen=True, slots=True)
class _NormalizedReview:
    index: int
    star: int | None
    raw_rating: float | None
    parsed_date: dt.date | None
    had_date_input: bool
    raw_text: str
    norm_text: str


# END_BLOCK_CONSTANTS_AND_MODELS


# START_BLOCK_NORMALIZATION
def _to_mapping(item: Any) -> Mapping[str, Any]:
    if isinstance(item, Mapping):
        return item
    dumped = getattr(item, "model_dump", None)
    if callable(dumped):
        res = dumped()
        if isinstance(res, Mapping):
            return res
    return {}


def _coerce_rating_value(raw: Any) -> tuple[float | None, int | None]:
    if raw is None or isinstance(raw, bool):
        return None, None
    val: float | None = None
    if isinstance(raw, (int, float)):
        try:
            num = float(raw)
        except OverflowError:
            return None, None
        if math.isfinite(num):
            val = num
    elif isinstance(raw, str):
        text = raw.strip().replace(",", ".")
        if text and len(text) <= 32:
            try:
                num = float(text)
            except (ValueError, OverflowError):
                num = math.nan
            if math.isfinite(num):
                val = num
    if val is None or not (1.0 <= val <= 5.0):
        return None, None
    star = max(1, min(5, round(val)))
    return round(val, 2), star


def _parse_review_date(raw: Any) -> tuple[dt.date | None, bool]:
    if raw is None or isinstance(raw, bool):
        return None, False
    if isinstance(raw, dt.datetime):
        return raw.date(), True
    if isinstance(raw, dt.date):
        return raw, True
    if isinstance(raw, (int, float)):
        try:
            ts = float(raw)
        except OverflowError:
            return None, True
        if not math.isfinite(ts):
            return None, True
        if ts > 1e11:
            ts /= 1000.0
        if 946684800.0 <= ts <= 4102444800.0:  # 2000-01-01 .. 2100-01-01
            return dt.datetime.fromtimestamp(ts, tz=dt.UTC).date(), True
        return None, True
    if not isinstance(raw, str):
        return None, False
    text = raw.strip()
    if not text:
        return None, False

    iso_candidate = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        return dt.datetime.fromisoformat(iso_candidate).date(), True
    except ValueError:
        pass

    dot_match = _RU_DOT_DATE_RE.fullmatch(text)
    if dot_match:
        day_s, month_s, year_s = dot_match.groups()
        try:
            return dt.date(int(year_s), int(month_s), int(day_s)), True
        except ValueError:
            return None, True

    ru_match = _RU_TEXT_DATE_RE.fullmatch(text.lower())
    if ru_match:
        day_s, month_word, year_s = ru_match.groups()
        month_num = next((num for prefix, num in _RU_MONTHS if month_word.startswith(prefix)), None)
        if month_num is not None:
            try:
                return dt.date(int(year_s), month_num, int(day_s)), True
            except ValueError:
                return None, True
    return None, True


def _review_text(data: Mapping[str, Any]) -> tuple[str, str]:
    # Read ONLY review content fields — NEVER author/nickname/name/phone/email (R-NO-PERSONAL-DATA).
    parts: list[str] = []
    plain = True
    for key in ("text", "comment", "pros", "positive", "cons", "negative"):
        value = data.get(key)
        if not isinstance(value, str):
            continue
        if type(value) is str and _PLAIN_WORDS.fullmatch(value):
            cleaned = value.strip()
        else:
            plain = False
            cleaned = _INVISIBLE_UNICODE_RE.sub("", unicodedata.normalize("NFKC", value)).strip()
        if cleaned:
            parts.append(cleaned)
    raw = " ".join(parts)
    if not plain or "  " in raw:
        raw = " ".join(raw.split())
    if plain:
        return raw, raw
    normalized = _normalize_for_matching(raw)
    return raw, raw if normalized == raw else normalized


def _normalize_for_matching(text: str) -> str:
    lowered = text.casefold().replace("ё", "е")
    stripped = _NON_WORD_RE.sub(" ", lowered)
    return " ".join(stripped.split())


def _normalize_reviews(reviews: Sequence[Any]) -> list[_NormalizedReview]:
    normalized: list[_NormalizedReview] = []
    for idx, item in enumerate(reviews):
        data = _to_mapping(item)
        raw_rating_field = data.get("rating") if data.get("rating") is not None else data.get("score")
        raw_rating, star = _coerce_rating_value(raw_rating_field)
        raw_date_field = data.get("date") if data.get("date") is not None else data.get("created_at")
        parsed_date, had_date = _parse_review_date(raw_date_field)
        raw_text, norm_text = _review_text(data)
        normalized.append(
            _NormalizedReview(
                index=idx,
                star=star,
                raw_rating=raw_rating,
                parsed_date=parsed_date,
                had_date_input=had_date,
                raw_text=raw_text,
                norm_text=norm_text,
            )
        )
    return normalized


# END_BLOCK_NORMALIZATION


# START_BLOCK_SIGNAL_ANALYZERS
def _analyze_date_bursts(
    items: list[_NormalizedReview],
    *,
    window_days: int,
    min_burst_count: int,
    share_threshold: float,
    ratio_threshold: float,
) -> DateBurstSignals:
    win = max(1, int(window_days))
    dated = [item for item in items if item.parsed_date is not None]
    if not dated:
        return DateBurstSignals(window_days=win, insufficient_data=True)

    by_day: Counter[dt.date] = Counter()
    five_by_day: Counter[dt.date] = Counter()
    for item in dated:
        assert item.parsed_date is not None
        by_day[item.parsed_date] += 1
        if item.star == 5:
            five_by_day[item.parsed_date] += 1

    sorted_days = sorted(by_day)
    min_day, max_day = sorted_days[0], sorted_days[-1]
    span_days = (max_day - min_day).days + 1
    dated_count = len(dated)
    peak_day, peak_count = max(by_day.items(), key=lambda kv: (kv[1], kv[0]))

    insufficient = dated_count < min_burst_count or span_days < max(7, win * 2)
    anomalous: list[DateBurstWindow] = []
    if not insufficient:
        expected = dated_count * (win / span_days)
        candidates: list[DateBurstWindow] = []
        for start_day in sorted_days:
            end_day = start_day + dt.timedelta(days=win - 1)
            win_count = sum(cnt for day, cnt in by_day.items() if start_day <= day <= end_day)
            if win_count < min_burst_count:
                continue
            share = win_count / dated_count
            ratio = win_count / expected if expected > 0 else 0.0
            if share >= share_threshold or ratio >= ratio_threshold:
                five_cnt = sum(cnt for day, cnt in five_by_day.items() if start_day <= day <= end_day)
                actual_end = max(day for day in sorted_days if start_day <= day <= end_day)
                candidates.append(
                    DateBurstWindow(
                        start_date=start_day.isoformat(),
                        end_date=actual_end.isoformat(),
                        review_count=win_count,
                        share_of_dated=round(share, 4),
                        five_star_count=five_cnt,
                        baseline_expected=round(expected, 2),
                        concentration_ratio=round(ratio, 2),
                    )
                )
        candidates.sort(key=lambda w: (-w.review_count, -w.concentration_ratio, w.start_date))
        selected_ranges: list[tuple[str, str]] = []
        for cand in candidates:
            if any(not (cand.end_date < s or cand.start_date > e) for s, e in selected_ranges):
                continue
            selected_ranges.append((cand.start_date, cand.end_date))
            anomalous.append(cand)

    return DateBurstSignals(
        window_days=win,
        dated_reviews=dated_count,
        unique_days=len(sorted_days),
        span_days=span_days,
        mean_per_active_day=round(dated_count / len(sorted_days), 2),
        mean_per_span_day=round(dated_count / span_days, 3),
        max_single_day_date=peak_day.isoformat(),
        max_single_day_count=peak_count,
        max_single_day_share=round(peak_count / dated_count, 4),
        detected=bool(anomalous),
        insufficient_data=insufficient,
        anomalous_windows=anomalous,
    )


def _shingles(norm_text: str) -> tuple[frozenset[str], frozenset[str]]:
    bounded = norm_text[:500]
    words = bounded.split()
    word_shingles = (
        frozenset(" ".join(words[i : i + 3]) for i in range(len(words) - 2)) if len(words) >= 4 else frozenset()
    )
    compact = bounded.replace(" ", "")
    char_shingles = frozenset(compact[i : i + 5] for i in range(len(compact) - 4)) if len(compact) >= 5 else frozenset()
    return word_shingles, char_shingles


def _candidate_group_pairs(
    shingle_table: list[tuple[frozenset[str], frozenset[str]]],
    threshold: float,
) -> list[tuple[int, int]]:
    """Exact IDF-ordered prefix-filtering index over distinct-text groups for Jaccard >= threshold."""
    n = len(shingle_table)
    if n < 2:
        return []
    if threshold <= 0.0:
        return [(i, j) for i in range(n) for j in range(i + 1, n)]
    candidates: set[tuple[int, int]] = set()
    for axis in (0, 1):
        # Exact scoring still uses both axes, even if the first indexed every pair.
        if len(candidates) == n * (n - 1) // 2:
            break
        doc_freq: Counter[str] = Counter()
        for pair in shingle_table:
            doc_freq.update(pair[axis])
        shared_order = {token: (count, token) for token, count in doc_freq.items() if count > 1}
        index: dict[str, list[int]] = defaultdict(list)
        suffixes = [0] * n
        for idx, pair in enumerate(shingle_table):
            shingles = pair[axis]
            size = len(shingles)
            if not size:
                continue
            # The suffix alone must score strictly below the cutoff. Use the same division
            # as _jaccard: ceil(0.56 * 100) would silently discard 56/100.
            suffix = int(threshold * size)
            if suffix / size >= threshold:
                suffix -= 1
            # Globally unique tokens come first and cannot match another group.
            shared = [shared_order[token] for token in shingles if token in shared_order]
            if len(shared) <= suffix:
                continue
            suffixes[idx] = suffix
            shared.sort()
            hits: Counter[int] = Counter()
            for _, token in shared[: len(shared) - suffix]:
                postings = index[token]
                if postings:
                    hits.update(postings)
                postings.append(idx)
            for other, overlap in hits.items():
                # Both prefixes use one global order. Every shared token not counted
                # above must be in the suffix of the prefix that ended first.
                other_size = len(shingle_table[other][axis])
                bound = min(size, other_size, overlap + max(suffix, suffixes[other]))
                if bound / (size + other_size - bound) >= threshold:
                    candidates.add((other, idx))
    return sorted(candidates)


def _jaccard(left: frozenset[str], right: frozenset[str], *, min_threshold: float = 0.0) -> float:
    if not left or not right:
        return 0.0
    len_l, len_r = len(left), len(right)
    lo, hi = (len_l, len_r) if len_l <= len_r else (len_r, len_l)
    if min_threshold > 0.0 and (lo / hi) < min_threshold:
        return 0.0
    inter = len(left & right)
    union_size = len_l + len_r - inter
    return inter / union_size if union_size else 0.0


def _scrub_preview_pii(text: str) -> str:
    """Find every sensitive span in the original text; never redact the input to a later detector."""
    urls = ((m.start(), m.end(), "[url]") for m in _URL_PII_RE.finditer(text))
    contacts = (
        (m.start(), m.end(), "[handle]" if m.group().startswith("@") else "[email]")
        for m in _CONTACT_PII_RE.finditer(text)
    )
    phones = (
        (m.start(), m.end(), "[phone]")
        for m in _PHONE_PII_RE.finditer(text)
        if sum(ch.isdigit() for ch in m.group()) >= 10
    )
    # Each stream is ordered. A contact sharing the last digits of a number simply extends its mask.
    pieces: list[str] = []
    cursor = 0
    for start, end, label in heapq.merge(urls, contacts, phones, key=lambda span: span[0]):
        if start >= cursor:
            pieces.extend((text[cursor:start], label))
        cursor = max(cursor, end)
    pieces.append(text[cursor:])
    return "".join(pieces)


def _analyze_duplicates(
    items: list[_NormalizedReview],
    *,
    min_text_chars: int,
    threshold: float,
    max_compared: int,
) -> DuplicateSignals:
    eligible = [item for item in items if len(item.norm_text) >= min_text_chars]
    truncated = len(eligible) > max_compared
    compared = eligible[:max_compared]
    if len(compared) < 2:
        return DuplicateSignals(
            compared_reviews=len(compared),
            min_text_chars=min_text_chars,
            threshold=threshold,
            duplicate_review_share=0.0 if compared else None,
            truncated=truncated,
        )

    exact_groups_map: dict[str, list[_NormalizedReview]] = defaultdict(list)
    for item in compared:
        exact_groups_map[item.norm_text].append(item)
    groups = list(exact_groups_map.values())
    shingle_table = [_shingles(group[0].norm_text) for group in groups]
    parent = {item.index: item.index for item in compared}
    by_idx = {item.index: item for item in compared}

    def _find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def _union(a: int, b: int) -> None:
        ra, rb = _find(a), _find(b)
        if ra != rb:
            if ra < rb:
                parent[rb] = ra
            else:
                parent[ra] = rb

    # Weighted edges: (rep_idx, sim, pair_weight, exact_weight, member_indices)
    weighted_edges: list[tuple[int, float, int, int, list[int]]] = []
    for group in groups:
        k = len(group)
        if k >= 2:
            lead = group[0].index
            for member in group[1:]:
                _union(lead, member.index)
            exact_cnt = k * (k - 1) // 2
            weighted_edges.append((lead, 1.0, exact_cnt, exact_cnt, [m.index for m in group]))

    for gi, gj in _candidate_group_pairs(shingle_table, threshold):
        w_a, c_a = shingle_table[gi]
        w_b, c_b = shingle_table[gj]
        c_sim = _jaccard(c_a, c_b, min_threshold=threshold)
        w_sim = _jaccard(w_a, w_b, min_threshold=threshold) if (w_a and w_b) else 0.0
        sim = max(w_sim, c_sim)
        if sim >= threshold:
            ga, gb = groups[gi], groups[gj]
            lead_a, lead_b = ga[0].index, gb[0].index
            for member in ga[1:]:
                _union(lead_a, member.index)
            for member in gb[1:]:
                _union(lead_b, member.index)
            _union(lead_a, lead_b)
            pair_w = len(ga) * len(gb)
            weighted_edges.append((lead_a, sim, pair_w, 0, [m.index for m in ga] + [m.index for m in gb]))

    grouped_sims: dict[int, list[float]] = defaultdict(list)
    grouped_exact: dict[int, int] = defaultdict(int)
    grouped_nodes: dict[int, set[int]] = defaultdict(set)
    total_pairs = 0
    total_exact_pairs = 0
    for rep_idx, sim, pair_w, exact_w, members in weighted_edges:
        root = _find(rep_idx)
        grouped_sims[root].append(sim)
        grouped_exact[root] += exact_w
        grouped_nodes[root].update(members)
        total_pairs += pair_w
        total_exact_pairs += exact_w

    clusters: list[DuplicateCluster] = []
    for root, nodes in grouped_nodes.items():
        sorted_nodes = sorted(nodes)
        sims = grouped_sims[root]
        preview = _scrub_preview_pii(by_idx[sorted_nodes[0]].raw_text)[:_MAX_PREVIEW_CHARS]
        clusters.append(
            DuplicateCluster(
                review_indices=sorted_nodes,
                size=len(sorted_nodes),
                min_similarity=round(min(sims), 4),
                max_similarity=round(max(sims), 4),
                exact_match_pairs=grouped_exact[root],
                sample_preview=preview,
            )
        )
    clusters.sort(key=lambda c: (-c.size, c.review_indices[0]))

    clustered_reviews = sum(c.size for c in clusters)
    return DuplicateSignals(
        compared_reviews=len(compared),
        min_text_chars=min_text_chars,
        threshold=threshold,
        pair_count=total_pairs,
        exact_duplicate_pair_count=total_exact_pairs,
        reviews_in_clusters=clustered_reviews,
        duplicate_review_share=round(clustered_reviews / len(compared), 4),
        truncated=truncated,
        clusters=clusters,
    )


def _analyze_short_five_star(
    items: list[_NormalizedReview],
    *,
    ultra_short_max_chars: int,
) -> ShortFiveStarSignals:
    rated = [item for item in items if item.star is not None]
    five_star = [item for item in rated if item.star == 5]
    non_five = [item for item in rated if item.star != 5]

    zero_cnt = sum(1 for item in five_star if len(item.raw_text) == 0)
    short_cnt = sum(1 for item in five_star if 0 < len(item.raw_text) <= ultra_short_max_chars)
    low_cnt = zero_cnt + short_cnt

    five_n = len(five_star)
    zero_share = round(zero_cnt / five_n, 4) if five_n else None
    short_share = round(short_cnt / five_n, 4) if five_n else None
    low_share = round(low_cnt / five_n, 4) if five_n else None
    total_share = round(low_cnt / len(rated), 4) if rated else None

    non_five_low = sum(1 for item in non_five if len(item.raw_text) <= ultra_short_max_chars)
    non_five_share = round(non_five_low / len(non_five), 4) if non_five else None

    return ShortFiveStarSignals(
        ultra_short_max_chars=ultra_short_max_chars,
        five_star_count=five_n,
        five_star_zero_text_count=zero_cnt,
        five_star_zero_text_share=zero_share,
        five_star_ultra_short_count=short_cnt,
        five_star_ultra_short_share=short_share,
        five_star_low_content_count=low_cnt,
        five_star_low_content_share=low_share,
        low_content_five_star_share_of_total=total_share,
        non_five_star_low_content_share=non_five_share,
        elevated=bool(five_n >= 5 and low_share is not None and low_share >= 0.60),
    )


def _analyze_rating_skew(items: list[_NormalizedReview]) -> RatingSkewSignals:
    star_counts = {1: 0, 2: 0, 3: 0, 4: 0, 5: 0}
    raw_ratings: list[float] = []
    for item in items:
        if item.star is not None and item.raw_rating is not None:
            star_counts[item.star] += 1
            raw_ratings.append(item.raw_rating)

    n = len(raw_ratings)
    if n == 0:
        return RatingSkewSignals(star_counts=star_counts)

    star_shares = {star: round(cnt / n, 4) for star, cnt in star_counts.items()}
    five_share = star_shares[5]
    one_share = star_shares[1]
    mid_share = round((star_counts[2] + star_counts[3] + star_counts[4]) / n, 4)

    return RatingSkewSignals(
        star_counts=star_counts,
        star_shares=star_shares,
        mean_rating=round(statistics.fmean(raw_ratings), 3),
        median_rating=round(float(statistics.median(raw_ratings)), 2),
        std_dev=round(statistics.pstdev(raw_ratings), 3),
        five_star_share=five_share,
        one_star_share=one_share,
        middle_star_share=mid_share,
        five_star_saturation=bool(n >= 10 and five_share >= 0.85),
        one_star_spike=bool(n >= 10 and one_share >= 0.25),
        bimodal=bool(n >= 10 and five_share >= 0.30 and one_share >= 0.20 and mid_share <= 0.25),
    )


def _matches_defect_positively(
    text: str,
    positive_pattern: re.Pattern[str],
    negated_phrase_pattern: re.Pattern[str] | None,
) -> bool:
    if negated_phrase_pattern is not None and negated_phrase_pattern.search(text):
        return True
    for match in positive_pattern.finditer(text):
        before = text[max(0, match.start() - 64) : match.start()]
        after = text[match.end() : match.end() + 48]
        if not _NEGATION_BEFORE_RE.search(before) and not _NEGATION_AFTER_RE.search(after):
            return True
    return False


def _analyze_defect_topics(
    items: list[_NormalizedReview],
    *,
    reviews_with_text: int,
) -> tuple[list[DefectTopicCount], dict[str, int]]:
    counts: dict[str, int] = dict.fromkeys(DEFECT_TOPICS, 0)
    topics: list[DefectTopicCount] = []
    for topic_id, label_ru, stems, pos_re, neg_phrase_re in _DEFECT_SPECS:
        matched_indices: list[int] = []
        low_rating_cnt = 0
        for item in items:
            if not item.norm_text:
                continue
            snippet = item.norm_text[:4000]
            if not any(stem in snippet for stem in stems):
                continue
            if _matches_defect_positively(snippet, pos_re, neg_phrase_re):
                matched_indices.append(item.index)
                if item.star is not None and item.star <= 3:
                    low_rating_cnt += 1
        cnt = len(matched_indices)
        counts[topic_id] = cnt
        if cnt > 0:
            topics.append(
                DefectTopicCount(
                    topic=topic_id,
                    label_ru=label_ru,
                    mention_count=cnt,
                    share_of_text_reviews=round(cnt / reviews_with_text, 4) if reviews_with_text else None,
                    low_rating_count=low_rating_cnt,
                    review_indices=matched_indices[:_MAX_INDICES_PER_TOPIC],
                )
            )
    topics.sort(key=lambda t: (-t.mention_count, t.topic))
    return topics, counts


# START_CONTRACT: analyze_review_signals
# PURPOSE: Pure deterministic authenticity and defect signal analysis over normalized or connector review records.
# INPUTS: Sequence of review dicts/models plus optional thresholds (burst window, duplicate threshold, short-text cap).
# OUTPUTS: ReviewSignalsReport with explicit counts, ratios, clusters and defect tallies (zero PII, no fake score).
# SIDE_EFFECTS: None (100% pure function).
def analyze_review_signals(
    reviews: Sequence[Any],
    *,
    burst_window_days: int = DEFAULT_BURST_WINDOW_DAYS,
    burst_min_count: int = DEFAULT_BURST_MIN_COUNT,
    burst_share_threshold: float = DEFAULT_BURST_SHARE_THRESHOLD,
    burst_ratio_threshold: float = DEFAULT_BURST_RATIO_THRESHOLD,
    duplicate_min_chars: int = DEFAULT_DUPLICATE_MIN_CHARS,
    duplicate_threshold: float = DEFAULT_DUPLICATE_THRESHOLD,
    max_compared_reviews: int = DEFAULT_MAX_COMPARED_REVIEWS,
    ultra_short_max_chars: int = DEFAULT_ULTRA_SHORT_MAX_CHARS,
) -> ReviewSignalsReport:
    """Compute transparent statistical review authenticity and defect signals."""
    items = _normalize_reviews(reviews)
    sample_size = len(items)
    rated_reviews = sum(1 for item in items if item.star is not None)
    dated_reviews = sum(1 for item in items if item.parsed_date is not None)
    unparsed_date_reviews = sum(1 for item in items if item.had_date_input and item.parsed_date is None)
    reviews_with_text = sum(1 for item in items if bool(item.raw_text))

    date_bursts = _analyze_date_bursts(
        items,
        window_days=burst_window_days,
        min_burst_count=burst_min_count,
        share_threshold=burst_share_threshold,
        ratio_threshold=burst_ratio_threshold,
    )
    duplicates = _analyze_duplicates(
        items,
        min_text_chars=duplicate_min_chars,
        threshold=duplicate_threshold,
        max_compared=max_compared_reviews,
    )
    short_five = _analyze_short_five_star(items, ultra_short_max_chars=ultra_short_max_chars)
    rating_skew = _analyze_rating_skew(items)
    defect_topics, defect_counts = _analyze_defect_topics(items, reviews_with_text=reviews_with_text)

    notes: list[str] = []
    if sample_size == 0:
        notes.append("empty_sample: no reviews supplied")
    elif sample_size < 5:
        notes.append(
            f"small_sample: only {sample_size} review(s); burst and distribution signals require larger samples"
        )
    if unparsed_date_reviews > 0:
        notes.append(
            f"unparsed_dates: {unparsed_date_reviews} review(s) had year-less or unparseable dates and were excluded from date-burst math"
        )
    if duplicates.truncated:
        notes.append(
            f"duplicate_cap: pairwise shingle comparison capped at first {max_compared_reviews} eligible reviews"
        )

    return ReviewSignalsReport(
        sample_size=sample_size,
        rated_reviews=rated_reviews,
        dated_reviews=dated_reviews,
        unparsed_date_reviews=unparsed_date_reviews,
        reviews_with_text=reviews_with_text,
        date_bursts=date_bursts,
        duplicates=duplicates,
        short_five_star=short_five,
        rating_skew=rating_skew,
        defect_topics=defect_topics,
        defect_topic_counts=defect_counts,
        notes=notes,
    )


# END_CONTRACT: analyze_review_signals
# END_BLOCK_SIGNAL_ANALYZERS
