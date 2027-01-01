"""Deciding what a comparison says: pure ranking over gathered results.

The comparison itself is I/O: every selected marketplace is queried at once and
each one may fail on its own. What comes after the gather is not. The offers
are deduplicated, ranked on everyday roubles, checked for accessories, used
condition, price outliers and size conflicts, and turned into one ranked answer
with warnings. That part lives here, as pure functions over the results the
tool gathered, so it can be read and tested without a marketplace in the room.

Nothing in this module fetches, waits, sleeps or writes to stdout: it is on the
architecture gate's pure list.
"""
# START_MODULE_CONTRACT
# PURPOSE: R-COMPARE-RELEVANCE-BOUNDARIES; R-COMPARE-BUNDLE-NOUN-PHRASES; R-COMPARE-OWN-CHARGING-CASE; R-COMPARE-CONDITIONAL-PRICE; R-COMPARE-VARIANT-IDENTITY; R-COMPARE-HARDWARE-VARIANTS; R-COMPARE-LANDED-DUTY; R-COMPARE-UNIT-PRICE; R-COMPARE-MODEL-TOKENS; R-COMPARE-COMPARABLE-OUTLIER; R-NO-FABRICATION: rank everyday/landed-ruble and unit-price offers, warn about accessories, conditions, outliers, other models and variant/quantity conflicts, and build the comparison answer.
# SCOPE: Pure decisions over the results a comparison gathered; no source access, no browser, no model, no stdout.
# REQUIREMENTS: R-COMPARE-RELEVANCE-BOUNDARIES; R-COMPARE-BUNDLE-NOUN-PHRASES; R-COMPARE-OWN-CHARGING-CASE; R-COMPARE-CONDITIONAL-PRICE; R-COMPARE-VARIANT-IDENTITY; R-COMPARE-HARDWARE-VARIANTS; R-COMPARE-LANDED-DUTY; R-COMPARE-UNIT-PRICE; R-OZON-CUSTOMS-DUTY; R-COMPARE-MODEL-TOKENS; R-COMPARE-COMPARABLE-OUTLIER; R-COMPARE-DEEP-TRAPS; R-NO-FABRICATION; R-COMPARE-PRICE-CONTEXT; R-INTERFACE-GUARDS.output-size.
# DEPENDS: compare_connector.customs; compare_connector.identity; compare_connector.models_output (CompareResponse, MarketOffer, SourceOutcome); compare_connector.unit_price; mcp_core.logging (stderr events); mcp_core.text_norm; stdlib datetime, json, math, re, collections.abc, dataclasses, typing.
#          compare_connector.conditional_summary for presentation labels only.
# SCHEMA: CompareResponse keeps its fields, types and meanings; this module only fills them.
# LINKS: M-COMPARE; M-COMPARE-CUSTOMS; M-COMPARE-UNIT-PRICE; M-COMPARE-DECIDE; M-LOGGING; R-STDOUT; R-NO-MCP-LOGGING; R-COMPARE-DEEP-TRAPS; R-COMPARE-HARDWARE-VARIANTS; R-COMPARE-LANDED-DUTY; R-COMPARE-UNIT-PRICE.
#        M-COMPARE-CONDITIONAL-SUMMARY; R-YANDEX-PAY-WORDING.text.
# KEYWORDS: Yandex Pay, grocery discounts, first order, ambiguous subscription.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# ResponseOptions: Carry what the tool knew before the gather into the decision.
# _dedupe: Merge duplicate offers while preserving source identity.
# _has_bundle_phrase_prefix: Recognize up to three local modifiers between an explicit bundle cue and this accessory.
# _has_bundle_phrase_suffix: Recognize bounded lexical noun/modifier tails without crossing accessory clauses.
# _has_unrequested_marker: Match Unicode words/phrases after occurrence-local bundle/negation checks.
# _mask_own_charging_case: Blank a charging case the title names as part of the device, keep one it sells.
# _looks_like_an_accessory/_looks_like_another_condition: Share relevance rules for warnings and comparability.
# _fixed_pack_quantities: Retain explicit mass and volume separately from the title and order step.
# _is_comparable_offer: Share like-for-like comparability between build_response and pick_card_candidate.
# _size_mismatch_warning: Name the excluded offers and the asked sizes once per call.
# _relevance_warnings: Flag a cheapest offer that probably answers a different question; name skipped outliers.
# basket_candidates/comparable_price_floor: Price eligible purchase amounts before checking for outliers.
# _split_comparable_outliers/_comparable_winner: Skip like-for-like offers under a quarter of their median.
# _comparable_outlier_warning: Name the skipped offers and the chosen one's price.
# _valid_price/_ranks_in_rubles: Enforce positive finite everyday RUB ranking.
# ConditionalPriceDecision: What one offer's everyday and conditional prices say about its rank.
# decide_conditional_price: Preserve everyday ranking and distinguish known payment terms from mixed grocery prices.
# _conditional_price_note: Name the excluded amount, not the offer whose everyday price may still rank.
# pick_card_candidate: The cheapest comparable tile worth one card read (numeric id, positive finite amount).
# _mixed_regions_notes: Name the regions when answered sources priced in different ones.
# _omitted_note: Name how many offers the size budget left out and how to get them.
# _fit_answer: Leave whole offers out from the end until the answer fits ANSWER_CHAR_LIMIT characters.
# build_response: Rank eligible RUB offers with per-source completeness and warnings.
# END_MODULE_MAP

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date

from mcp_core.logging import log_event
from mcp_core.sources import BY_NAME
from mcp_core.text_norm import normalize_text

from compare_connector.conditional_summary import format_condition_label
from compare_connector.customs import apply_aliexpress_customs
from compare_connector.identity import (
    colors_conflict,
    extract_color_tokens,
    extract_packaging_tokens,
    extract_size_tokens,
    format_size_tokens,
    format_variant_tokens,
    lists_models,
    lists_sizes,
    model_mismatch,
    packaging_conflict,
    sizes_conflict,
)
from compare_connector.models_output import CompareResponse, MarketOffer, SourceOutcome
from compare_connector.unit_price import (
    SortBy,
    UnitName,
    enrich_offers_unit_price,
    extract_quantities,
    format_quantities,
    quantities_conflict,
    rank_offers_by_unit_price,
)


@dataclass(frozen=True)
class ResponseOptions:
    """What the tool knew before the gather, handed to the decision.

    `active` names the marketplaces that were queried, `missing` the ones that
    were asked for but are not installed, `in_stock_only` says whether only
    offers with confirmed stock may rank, `sort_by` chooses total everyday RUB
    ('price') or unit price ('unit_price'), and `server_version` is the version
    the answer reports.
    """

    active: list[str]
    missing: list[str]
    in_stock_only: bool = False
    server_version: str = ""
    eur_rub_rate: float | None = None
    as_of: date | None = None
    eur_rub_rate_warning: str | None = None
    sort_by: SortBy = "price"
    fit_answer: bool = True


def _dedupe(offers: Iterable[MarketOffer]) -> list[MarketOffer]:
    """Drop repeats of the same listing, retaining explicitly distinct variants.

    A marketplace can return the same product twice — colour variants sharing
    an id, a pagination overlap — and every copy would otherwise rank
    separately. That inflates total_offers and, worse, lets one listing occupy
    both the cheapest slot and the runner-up, making a single offer look like
    two independent confirmations of a price.

    Order is preserved so the per-source ordering the marketplaces chose
    survives. Offers with no product_id cannot be compared this way and are all
    kept: dropping them on a blank key would silently merge distinct listings.
    """
    seen: set[tuple[str, str, str, str]] = set()
    out: list[MarketOffer] = []
    for offer in offers:
        if not offer.product_id:
            out.append(offer)
            continue
        key = (offer.source, offer.store_key, offer.product_id, offer.variant_id)
        if key in seen:
            continue
        seen.add(key)
        out.append(offer)
    return out


# START_BLOCK_RELEVANCE_POLICY
# Words that mark a listing as something you buy *for* a product rather than
# the product itself. A search for "iphone 15" matches a case, a screen
# protector and a cable, all of them cheaper than the phone, and whichever is
# cheapest becomes the headline answer. Observed live in July 2026: a query for
# iPhone 15 ranked a 34 224 ₽ listing above genuine 52 049 ₽ ones.
_ACCESSORY_MARKERS = (
    "чехол",
    "чехол-книжка",
    "бампер",
    "накладка",
    "защитное стекло",
    "стекло",
    "плёнка",
    "пленка",
    "кабель",
    "адаптер",
    "зарядка",
    "зарядное",
    "держатель",
    "ремешок",
    "подставка",
    "наклейка",
    "коробка от",
    "пустая коробка",
    "муляж",
    "макет",
    "на запчасти",
    "в разбор",
    "на разбор",
    "скупка",
    "выкуп",
    "обмен",
    "трейд-ин",
    "trade-in",
    "аренда",
    "прокат",
    "в сутки",
    "посуточно",
    "ремонт",
    "замена дисплея",
    "замена экрана",
    "замена стекла",
    "замена аккумулятора",
    "услуга",
    "аккаунт",
    "оффлайн активация",
    "офлайн активация",
    "оффлайн-активация",
    "офлайн-активация",
    "оффлайн активации",
    "офлайн активации",
    "предзаказ",
    "депозит",
    "платёж в месяц",
    "платеж в месяц",
    "ежемесячный платёж",
    "ежемесячный платеж",
    "без акб",
    "детский игрушечный",
    "детская игрушечная",
    "детское игрушечное",
    "игрушечный",
    "игрушечная",
    "игрушечное",
    "игрушечные",
    "case",
    "cover",
    "screen protector",
    "cable",
    "charger",
    "strap",
)


# Words that mark a listing as a different *condition* of the product, not a
# different product. This is the case the accessory list above misses entirely
# and the one that actually bit: checked live in July 2026, the cheap iPhone 15
# rows on Wildberries were "Восстановленный" and "Витринный образец" — a
# refurbished phone and a display unit, ranked against new ones from other
# marketplaces. Nothing in the title looks like an accessory, and the price is
# not low enough to trip a median check. Only the wording gives it away.
_CONDITION_MARKERS = (
    "восстановленный",
    "восстановленная",
    "восстановленное",
    "восстановленные",
    "под восстановление",
    "витринный образец",
    "витринный",
    "витринная",
    "витринное",
    "витринные",
    "с витрины",
    "уценка",
    "уценённый",
    "уцененный",
    "уценённая",
    "уцененная",
    "уценённое",
    "уцененное",
    "уценённые",
    "уцененные",
    "б/у",
    "б.у",
    "бывший в употреблении",
    "как новый",
    "как новая",
    "как новое",
    "как новые",
    "ресейл",
    "resale",
    "после ремонта",
    "не включается",
    "донор",
    "неисправный",
    "неисправная",
    "неисправное",
    "неисправные",
    "неисправен",
    "неисправна",
    "разбитый",
    "разбитая",
    "разбитое",
    "разбитые",
    "разбит",
    "разбита",
    "только активирован",
    "активирован",
    "активирована",
    "активировано",
    "активированы",
    "активированный",
    "активированная",
    "активированное",
    "активированные",
    "refurbished",
    "renewed",
    "pre-owned",
    "used",
    "open box",
    "open-box",
)


def _marker_pattern(markers: tuple[str, ...]) -> re.Pattern[str]:
    """Unicode word boundaries and flexible whitespace inside marker phrases."""
    phrases = [
        r"\s+".join(re.escape(word) for word in marker.split()) for marker in sorted(markers, key=len, reverse=True)
    ]
    return re.compile(r"(?<!\w)(?:" + "|".join(phrases) + r")(?!\w)", re.IGNORECASE)


_NEGATION_PREFIX = re.compile(r"(?<!\w)(?:не|not)(?:\s+|-)$", re.IGNORECASE)
_BUNDLE_PREFIX = re.compile(r"(?<!\w)(?:в\s+комплекте|with(?:\s+(?:a|an))?)\s*[:—-]?\s*$", re.IGNORECASE)
_BUNDLE_SUFFIX = re.compile(r"\s*(?:[:—-]\s*)?в\s+комплекте(?!\w)", re.IGNORECASE)

# Complete an adjective-only accessory head or a known functional noun phrase.
# These are lexical categories, not product-title or query exceptions.
_BUNDLE_NOUN_COMPLEMENTS = {
    "зарядное": ("устройство", "приспособление"),
    "кабель": ("питания",),
    "адаптер": ("питания",),
}
_BUNDLE_PHRASE_WORD = re.compile(r"[^\S\r\n]+(?P<word>\w+(?:-\w+)*)(?![\w-])")
_BUNDLE_PHRASE_PREFIX_WORD = re.compile(r"(?<![\w-])(?P<word>\w+(?:-\w+)*)[^\S\r\n]+\Z")
_BUNDLE_MODIFIER = re.compile(
    r"(?:(?:силиконов|кожан|пластиков|резинов|металлическ|нейлонов|тканев|"
    r"прозрачн|защитн|сетев|беспроводн|оригинальн|универсальн|компактн|"
    r"магнитн|черн|чёрн|бел|красн|син|зелён|зелен|сер)"
    r"(?:ый|ий|ой|ая|яя|ое|ее|ые|ие)|"
    r"usb(?:-[abc])?|type-[abc]|micro-usb|hdmi|lightning|displayport|thunderbolt|"
    r"silicone|leather|plastic|rubber|metal|nylon|transparent|protective|"
    r"wireless|original|universal|compact|magnetic|black|white|red|blue|green|grey)",
    re.IGNORECASE,
)


def _has_bundle_phrase_prefix(text: str, match: re.Match[str], pattern: re.Pattern[str]) -> bool:
    """R-COMPARE-BUNDLE-NOUN-PHRASES: admit at most three preceding modifiers.

    Walk backwards from this accessory only through adjacent recognized words,
    then require the original explicit bundle cue. Unknown words, punctuation,
    relation words and another accessory cannot connect it to an earlier cue.
    """
    position = match.start()
    for _ in range(3):
        word_match = _BUNDLE_PHRASE_PREFIX_WORD.search(text, 0, position)
        if word_match is None or pattern.match(text, word_match.start("word")):
            return False
        if not _BUNDLE_MODIFIER.fullmatch(word_match.group("word")):
            return False
        position = word_match.start("word")
        if _BUNDLE_PREFIX.search(text, 0, position):
            return True
    return False


def _has_bundle_phrase_suffix(text: str, match: re.Match[str], pattern: re.Pattern[str]) -> bool:
    """R-COMPARE-BUNDLE-NOUN-PHRASES: admit at most three known phrase words.

    A noun complement belongs to its accessory head and can occur only once.
    Unknown words, punctuation, relation words and another accessory stop the
    extension; they must not borrow a later clause's 'в комплекте'.
    """
    position = match.end()
    noun_complements = _BUNDLE_NOUN_COMPLEMENTS.get(match.group().casefold(), ())
    for _ in range(3):
        word_match = _BUNDLE_PHRASE_WORD.match(text, position)
        if word_match is None or pattern.match(text, word_match.start("word")):
            return False
        word = word_match.group("word").casefold()
        if word in noun_complements:
            noun_complements = ()
        elif not _BUNDLE_MODIFIER.fullmatch(word):
            return False
        position = word_match.end()
        if _BUNDLE_SUFFIX.match(text, position):
            return True
    return False


# R-COMPARE-OWN-CHARGING-CASE: earbuds ship in a charging case, and their product name says so ("AirPods Pro 2 with
# MagSafe Charging Case (USB-C)" is Apple's own). A charging case after other title words is the device's own case;
# a title that starts with it, or a relation word (for, для, replacement, сменный, запасной) next to it or up to four
# words before it, sells the case. Audit cycle 2 (2026-11-17): the cheapest genuine AirPods Pro 2 (20 452 ₽) was read
# as an accessory.
_CHARGING_CASE = re.compile(r"(?<!\w)charging\s+case(?!\w)", re.IGNORECASE)
_CHARGING_CASE_SOLD_AFTER = re.compile(r"\s*(?:for|для|replacement|сменн\w*|запасн\w*)(?!\w)", re.IGNORECASE)
_CHARGING_CASE_SOLD_BEFORE = re.compile(
    r"(?<!\w)(?:for|для|replacement|сменн\w*|запасн\w*)(?:\s+\S+){0,4}\s+\Z", re.IGNORECASE
)


def _mask_own_charging_case(title: str) -> str:
    """Blank a charging case the title names as part of the device; keep one the listing sells."""

    def replace(match: re.Match[str]) -> str:
        before = title[: match.start()]
        sold = (
            not before.strip()
            or _CHARGING_CASE_SOLD_AFTER.match(title, match.end())
            or _CHARGING_CASE_SOLD_BEFORE.search(before)
        )
        return match.group() if sold else " " * len(match.group())

    return _CHARGING_CASE.sub(replace, title)


def _positive_marker_text(text: str, pattern: re.Pattern[str], *, bundles: bool) -> str:
    """Mask only explicitly negated or locally bundled marker occurrences.

    Longer phrases match first, so a bundled 'защитное стекло' also masks its
    nested 'стекло'. Another positive marker in the same title stays evidence.
    """

    def replace(match: re.Match[str]) -> str:
        negated = _NEGATION_PREFIX.search(text, 0, match.start())
        bundled = bundles and (
            _BUNDLE_PREFIX.search(text, 0, match.start())
            or _has_bundle_phrase_prefix(text, match, pattern)
            or _BUNDLE_SUFFIX.match(text, match.end())
            or _has_bundle_phrase_suffix(text, match, pattern)
        )
        return " " * len(match.group()) if negated or bundled else match.group()

    return pattern.sub(replace, text)


# START_CONTRACT: _has_unrequested_marker
# PURPOSE: R-COMPARE-RELEVANCE-BOUNDARIES; R-COMPARE-BUNDLE-NOUN-PHRASES: detect positive unrequested markers.
# INPUTS: Untrusted title/query, fixed markers; accessory bundles admit up to three known prefix modifiers or suffix noun/modifier words.
# OUTPUTS: True only when an unmasked title marker is absent from the equally checked query.
# SIDE_EFFECTS: None; no source I/O, title exceptions or ranking mutations.
def _has_unrequested_marker(title: str, query: str, markers: tuple[str, ...], *, bundles: bool = False) -> bool:
    pattern = _marker_pattern(markers)
    title = _positive_marker_text(normalize_text(title, prefer="cyrillic"), pattern, bundles=bundles)
    query = _positive_marker_text(normalize_text(query, prefer="cyrillic"), pattern, bundles=bundles)
    for marker in markers:
        word_pattern = _marker_pattern((marker,))
        if word_pattern.search(title) and not word_pattern.search(query):
            return True
    return False


# END_CONTRACT: _has_unrequested_marker


def _looks_like_another_condition(title: str, query: str) -> bool:
    """Detect an unrequested used/refurbished/display condition on word boundaries.

    Direct 'не'/'not' negation is not condition evidence, including in a query:
    asking for 'не б/у' must not make a genuinely used listing comparable.
    """
    return _has_unrequested_marker(title, query, _CONDITION_MARKERS)


def _condition_unstated(source: str, query: str) -> bool:
    """R-COMPARE-CONDITION-ON-CARD: a classifieds row may be used and its search row cannot say.

    Live, 2026-11-17: an Avito "iPhone 16, 128 ГБ" row was cheapest_comparable for
    "iphone 16 128gb"; its card said «Б/у». Such a row is a candidate only when the
    query itself positively names a used or refurbished condition.
    """
    spec = BY_NAME.get(source)
    if not (spec and spec.condition_on_card):
        return False
    pattern = _marker_pattern(_CONDITION_MARKERS)
    return not pattern.search(_positive_marker_text(normalize_text(query, prefer="cyrillic"), pattern, bundles=False))


def _looks_like_an_accessory(title: str, query: str) -> bool:
    """Detect an unrequested accessory, not a substring or an explicit bundle.

    'with [a/an] <accessory>', 'в комплекте: <accessory>' and '<accessory> в
    комплекте' describe a bundled accessory, not the listing itself. Up to three
    known modifiers may follow a bundle prefix; up to three known noun complements
    and modifiers may precede the bundle suffix. The extensions stop at punctuation,
    unknown words and other accessories; direct cue separators remain allowed.
    These rules also apply to queries, without exempting whole titles or treating
    a bundled accessory as a standalone-accessory request.
    """
    return _has_unrequested_marker(
        _mask_own_charging_case(normalize_text(title, prefer="cyrillic")), query, _ACCESSORY_MARKERS, bundles=True
    )


def _size_mismatch_warning(count: int, stated: Iterable[frozenset[str]], asked: frozenset[str]) -> str:
    """One warning per call, not per offer: every warning costs the agent tokens."""
    verb = "offer states" if count == 1 else "offers state"
    sizes = format_size_tokens({size for group in stated for size in group})
    return f"identity_mismatch: {count} {verb} {sizes}, query asks {format_size_tokens(asked)}; not comparable"


def _variant_mismatch_warning(count: int, stated: Iterable[frozenset[str]], asked: frozenset[str]) -> str:
    """One compact warning per call for packaging or color contradictions."""
    verb = "offer states" if count == 1 else "offers state"
    values = format_variant_tokens(token for group in stated for token in group)
    return f"identity_mismatch: {count} {verb} {values}, query asks {format_variant_tokens(asked)}; not comparable"


def _quantity_mismatch_warning(
    count: int,
    stated: Iterable[Mapping[UnitName, float]],
    asked: Mapping[UnitName, float],
) -> str:
    """One compact warning per call for explicit weight/volume/pack-count contradictions."""
    verb = "offer states" if count == 1 else "offers state"
    values = format_quantities(stated)
    return f"identity_mismatch: {count} {verb} {values}, query asks {format_quantities(asked)}; not comparable"


def _relevance_warnings(
    query: str,
    priced: list[MarketOffer],
    outliers: list[MarketOffer] | None = None,
    chosen: MarketOffer | None = None,
) -> list[str]:
    """Flag a cheapest offer that probably answers a different question, and name skipped comparable outliers.

    Warnings never remove an offer or change raw cheapest. The same bounded
    accessory/condition checks steer cheapest_comparable; an explicit bundle or
    negation is not positive evidence. The median check only warns, because an
    uncalibrated price threshold must never hide a real bargain.
    """
    if not priced:
        return []
    warnings: list[str] = []
    cheapest = priced[0]

    if _looks_like_an_accessory(cheapest.title, query):
        warnings.append(
            f"relevance: the cheapest offer ({cheapest.source}, {cheapest.price_rub} ₽) is titled "
            f"{cheapest.title[:60]!r}, which reads as an accessory rather than {query!r} itself — verify before quoting it"
        )

    if _looks_like_another_condition(cheapest.title, query):
        warnings.append(
            f"condition: the cheapest offer ({cheapest.source}, {cheapest.price_rub} ₽) is titled "
            f"{cheapest.title[:60]!r} — that is a used, refurbished or display unit, so it is not "
            f"comparable with new goods from the other marketplaces"
        )

    # A price far under the middle of the pack is usually a different product,
    # a different configuration or a grey import. Half the median is
    # conservative on purpose: normal cross-marketplace spread does not reach it.
    if len(priced) >= 3:
        prices = sorted(offer.price_rub or 0.0 for offer in priced)
        median = prices[len(prices) // 2]
        low = cheapest.price_rub or 0.0
        if median > 0 and low < median * 0.5:
            warnings.append(
                f"price_outlier: the cheapest offer is {low} ₽ against a median of {median} ₽ across "
                f"{len(priced)} offers — check it is the same product and configuration"
            )
    if outliers:
        warnings.append(_comparable_outlier_warning(outliers, chosen))
    return warnings


# R-COMPARE-COMPARABLE-OUTLIER: a like-for-like title far under the like-for-like median is likelier a replica than a
# bargain (audit cycle 2: "Apple AirPods Pro 2" at 4 227 ₽, 18% of 23 185 ₽, no seller, no rating). Calibrated on the
# 16 recorded A7 queries: true cheapest matches sit at 0.35 of that median and above, the replica at 0.18; the cut sits
# between. It only steers cheapest_comparable: the offer keeps its rank, may stay plain cheapest, and the answer names it.
_COMPARABLE_OUTLIER_SHARE = 0.25
_COMPARABLE_OUTLIER_MIN_OFFERS = 4


def comparable_price_floor(values: list[float]) -> float:
    """Apply the same outlier rule to comparable prices, not to unrelated price bases."""
    if len(values) < _COMPARABLE_OUTLIER_MIN_OFFERS:
        return 0.0
    return sorted(values)[len(values) // 2] * _COMPARABLE_OUTLIER_SHARE


def _split_comparable_outliers(
    comparable: list[MarketOffer],
    *,
    sort_by: SortBy = "price",
) -> tuple[list[MarketOffer], list[MarketOffer]]:
    """The leading like-for-like offers under a quarter of their median, and the rest (both in rank order)."""
    if len(comparable) < _COMPARABLE_OUTLIER_MIN_OFFERS:
        return [], comparable
    use_unit = sort_by == "unit_price" and all(offer.unit_price_rub is not None for offer in comparable)
    cut = comparable_price_floor(
        [(offer.unit_price_rub if use_unit else offer.price_rub) or 0.0 for offer in comparable]
    )
    count = 0
    while (
        count < len(comparable)
        and ((comparable[count].unit_price_rub if use_unit else comparable[count].price_rub) or 0.0) < cut
    ):
        count += 1
    return comparable[:count], comparable[count:]


def _comparable_winner(
    comparable: list[MarketOffer],
    *,
    sort_by: SortBy = "price",
) -> tuple[list[MarketOffer], MarketOffer | None]:
    """The skipped outliers and cheapest_comparable: the first like-for-like offer that is not one."""
    outliers, rest = _split_comparable_outliers(comparable, sort_by=sort_by)
    return outliers, (rest[0] if rest else None)


def _comparable_outlier_warning(outliers: list[MarketOffer], chosen: MarketOffer | None) -> str:
    named = ", ".join(f"{offer.source}/{offer.product_id} at {offer.price_rub:g} ₽" for offer in outliers[:3])
    more = f" and {len(outliers) - 3} more" if len(outliers) > 3 else ""
    after = f"; cheapest_comparable is the next one, {chosen.price_rub:g} ₽" if chosen and chosen.price_rub else ""
    return (
        f"price_outlier: skipped {named}{more} for cheapest_comparable: under a quarter of the median like-for-like "
        f"price, so a replica or another configuration is likelier than a bargain{after}; verify before quoting it"
    )


# END_BLOCK_RELEVANCE_POLICY


# START_BLOCK_PRICE_POLICY
def _valid_price(value: float | None) -> bool:
    return value is not None and not isinstance(value, bool) and math.isfinite(value) and value > 0


def _ranks_in_rubles(offer: MarketOffer) -> bool:
    """Whether an offer may enter the cheapest-in-rubles ranking.

    R-COMPARE-CONDITIONAL-PRICE: an explicitly conditional price never ranks,
    even if an adapter fills price_rub with it. Unmarked source prices retain
    their existing treatment; no missing, non-positive, non-finite price or
    foreign currency may rank.
    """
    if offer.in_stock is False and (spec := BY_NAME.get(offer.source)) and spec.condition_on_card:
        return False  # A reserved or closed classified remains visible, not purchasable.
    return _valid_price(offer.price_rub) and offer.currency == "rub" and offer.price_kind in (None, "", "regular")


def _conditional_price_note(source: str, product_id: str, price: float, kind: str, currency: str = "rub") -> str:
    """Name the excluded amount, not the offer whose everyday price may still rank."""
    condition = kind
    if kind == "wallet":
        condition = "WB Wallet"
    elif kind == "card":
        condition = "Ozon card" if source == "ozon" else "card"
    elif kind == "subscription":
        condition = "paying with Yandex Pay" if source == "yandex_market" else format_condition_label(source, kind)
    return (
        f"conditional_price: {source}/{product_id or '?'}: {price:g} {currency.upper()} "
        f"requires {condition}; not ranked"
    )


@dataclass(frozen=True)
class ConditionalPriceDecision:
    """What one offer's everyday and conditional prices say about its rank.

    `rank_price_rub` is the price the offer may rank by — None when the offer has
    no everyday price — and `note` is the one sentence the agent needs about the
    conditional amount, None when there is nothing to say about it.
    """

    rank_price_rub: float | None
    note: str | None


# START_CONTRACT: decide_conditional_price
# PURPOSE: R-COMPARE-CONDITIONAL-PRICE: one rule for an everyday price beside a conditional one.
# INPUTS: Untrusted source and id, the everyday and the conditional amount, the condition's kind.
# OUTPUTS: The price the offer may rank by and at most one note about the conditional amount.
# SIDE_EFFECTS: None; no source I/O, no ranking mutation, no invented price.
def decide_conditional_price(
    source: str,
    product_id: str,
    everyday_price_rub: float | None,
    conditional_price_rub: float | None,
    kind: str,
    currency: str = "rub",
) -> ConditionalPriceDecision:
    """Decide what an everyday price beside a conditional one means.

    An everyday price plus a *lower* conditional one ranks by the everyday price
    and says that the cheaper amount exists (`info:conditional_price_available`):
    the buyer without the card, the wallet or the subscription still pays the
    everyday price, and the amount is context, not a doubt about the data.

    A conditional price *alone* is not an everyday price: the offer does not rank
    and the amount is named in a real warning (`conditional_price`), because a
    buyer who cannot use that condition must not be quoted it.

    A conditional amount that is not lower than the everyday price is no bargain,
    so it stays unmentioned; the everyday price is the whole answer then.
    """
    everyday = everyday_price_rub if _valid_price(everyday_price_rub) else None
    conditional = conditional_price_rub if _valid_price(conditional_price_rub) else None
    if conditional is None:
        return ConditionalPriceDecision(everyday, None)
    if everyday is None:
        note = _conditional_price_note(source, product_id, conditional, kind, currency)
        return ConditionalPriceDecision(None, note)
    if conditional >= everyday:
        return ConditionalPriceDecision(everyday, None)
    label = kind
    if kind == "subscription" and source in {"yandex_market", "yandex_eda", "lavka"}:
        label = format_condition_label(source, kind)
    note = f"info:conditional_price_available: {source}/{product_id or '?'}: {conditional:g} {currency.upper()} with {label}"
    return ConditionalPriceDecision(everyday, note)


# END_CONTRACT: decide_conditional_price


def customs_duty_note(product_id: str, everyday_price_rub: float, duty_rub: float | None) -> str:
    """R-OZON-CUSTOMS-DUTY: why an offer whose price leaves out a customs payment is not ranked, with its total."""

    def rub(amount: float) -> str:
        return f"{amount:,.0f}".replace(",", " ")

    head = f"customs_duty: ozon/{product_id or '?'} also needs a customs payment on delivery"
    if duty_rub is None:
        return f"{head} (amount not stated) that its {rub(everyday_price_rub)} ₽ price leaves out, so it is not ranked"
    return (
        f"{head} of about {rub(duty_rub)} ₽ that its {rub(everyday_price_rub)} ₽ price leaves out, so it is not "
        f"ranked; with the payment it comes to about {rub(everyday_price_rub + duty_rub)} ₽"
    )


_RENTAL = _marker_pattern(("аренда", "аренду", "аренды", "прокат", "rent", "rental"))
_NO_RENTAL = re.compile(
    rf"(?<!\w)(?:не|без|кроме|not|no|without)[\s-]+(?:(?:a|for)[\s-]+)?{_RENTAL.pattern}", re.IGNORECASE
)


def _fixed_pack_quantities(offer: MarketOffer) -> dict[UnitName, float]:
    """Compare an explicit retail pack, never a weighing step or a price denominator."""
    terms = offer.sale_terms
    if terms.basis != "pack" or terms.ambiguous_pack:
        return {}
    stated: dict[UnitName, float] = {}
    fields: tuple[tuple[UnitName, float | None], ...] = (("kg", terms.weight_g), ("l", terms.volume_ml))
    for unit, amount in fields:
        if amount is not None and type(amount) in (int, float) and 0 < amount <= 1e12:
            stated[unit] = amount / 1000
    return stated


def _is_comparable_offer(
    offer: MarketOffer,
    query: str,
    query_sizes: frozenset[str],
    *,
    query_lists_models: bool = False,
    query_packaging: frozenset[str] = frozenset(),
    query_colors: frozenset[str] = frozenset(),
    query_quantities: Mapping[UnitName, float] | None = None,
    size_excluded: list[frozenset[str]] | None = None,
    packaging_excluded: list[frozenset[str]] | None = None,
    color_excluded: list[frozenset[str]] | None = None,
    quantity_excluded: list[dict[UnitName, float]] | None = None,
) -> bool:
    """Whether an offer passes every like-for-like check for cheapest_comparable and card selection."""
    # An access condition (including a negation) is not a required word in the product model.
    model_query = _NO_RENTAL.sub(" ", query)
    marker_query = query
    if offer.is_rental:
        if not _RENTAL.search(model_query):
            return False
        model_query = _RENTAL.sub(" ", model_query)
        marker_query = f"{query} аренда прокат"
    if _looks_like_an_accessory(offer.title, marker_query) or _looks_like_another_condition(offer.title, query):
        return False
    if model_mismatch(model_query, offer.title, offer.brand) or _condition_unstated(offer.source, query):
        return False
    if lists_sizes(offer.title) or (lists_models(offer.title) and not query_lists_models):
        return False
    title_sizes = extract_size_tokens(offer.title)
    if sizes_conflict(query_sizes, title_sizes):
        if size_excluded is not None:
            size_excluded.append(title_sizes)
        return False
    title_packaging = extract_packaging_tokens(offer.title)
    if packaging_conflict(query_packaging, title_packaging):
        if packaging_excluded is not None:
            packaging_excluded.append(title_packaging)
        return False
    title_colors = extract_color_tokens(offer.title)
    if colors_conflict(query_colors, title_colors):
        if color_excluded is not None:
            color_excluded.append(title_colors)
        return False
    if query_quantities:
        # Neither a matching title nor a matching native field cancels a contradiction in the other.
        for stated in (extract_quantities(offer.title), _fixed_pack_quantities(offer)):
            if quantities_conflict(query_quantities, stated):
                if quantity_excluded is not None:
                    quantity_excluded.append(stated)
                return False
    return True


def _select_comparable(query: str, priced: list[MarketOffer]) -> tuple[list[MarketOffer], list[str]]:
    """Filter like-for-like offers and emit at most one compact identity_mismatch warning per variant axis."""
    query_sizes = extract_size_tokens(query)
    query_lists_models = lists_models(query)
    query_packaging = extract_packaging_tokens(query)
    query_colors = extract_color_tokens(query)
    query_quantities = extract_quantities(query)
    size_excluded: list[frozenset[str]] = []
    packaging_excluded: list[frozenset[str]] = []
    color_excluded: list[frozenset[str]] = []
    quantity_excluded: list[dict[UnitName, float]] = []
    comparable = [
        offer
        for offer in priced
        if _is_comparable_offer(
            offer,
            query,
            query_sizes,
            query_lists_models=query_lists_models,
            query_packaging=query_packaging,
            query_colors=query_colors,
            query_quantities=query_quantities,
            size_excluded=size_excluded,
            packaging_excluded=packaging_excluded,
            color_excluded=color_excluded,
            quantity_excluded=quantity_excluded,
        )
    ]
    mismatch_warnings: list[str] = []
    if size_excluded:
        mismatch_warnings.append(_size_mismatch_warning(len(size_excluded), size_excluded, query_sizes))
    if packaging_excluded:
        mismatch_warnings.append(
            _variant_mismatch_warning(len(packaging_excluded), packaging_excluded, query_packaging)
        )
    if color_excluded:
        mismatch_warnings.append(_variant_mismatch_warning(len(color_excluded), color_excluded, query_colors))
    if quantity_excluded:
        mismatch_warnings.append(
            _quantity_mismatch_warning(len(quantity_excluded), quantity_excluded, query_quantities)
        )
    return comparable, mismatch_warnings


def _eligible_prices(offers: list[MarketOffer], in_stock_only: bool) -> list[MarketOffer]:
    return [o for o in offers if _ranks_in_rubles(o) and (not in_stock_only or o.in_stock is True)]


def basket_candidates(query: str, offers: list[MarketOffer], *, in_stock_only: bool) -> list[MarketOffer]:
    """Apply identity filters before quoting; the quantity planner applies the price floor to whole lines."""
    return _select_comparable(query, _eligible_prices(offers, in_stock_only))[0]


def comparable_offers(
    query: str,
    offers: list[MarketOffer],
    *,
    in_stock_only: bool = False,
    sort_by: SortBy = "price",
) -> list[MarketOffer]:
    """Return outlier-filtered comparable everyday-RUB offers in rank order (shared by compare_basket)."""
    priced = _eligible_prices(offers, in_stock_only)
    if sort_by == "unit_price":
        preferred_unit = next(iter(extract_quantities(query)), None)
        _ranked, primary, target_unit, _warnings = rank_offers_by_unit_price(priced, preferred_unit=preferred_unit)
        comparable, _ = _select_comparable(query, primary)
        _outliers, rest = _split_comparable_outliers(
            comparable,
            sort_by="unit_price" if target_unit is not None else "price",
        )
        return rest
    priced_sorted = sorted(priced, key=lambda offer: offer.price_rub or 0.0)
    comparable, _ = _select_comparable(query, priced_sorted)
    _outliers, rest = _split_comparable_outliers(comparable, sort_by="price")
    return rest


def pick_card_candidate(
    query: str,
    tiles: Iterable[tuple[str, str, float | None, bool | None]],
    *,
    in_stock_only: bool = False,
) -> str | None:
    """The product id of the cheapest tile worth one card read, or None.

    R-COMPARE-CONDITIONAL-PRICE.ozon-card: ``tiles`` are (product id, title,
    conditional amount, in stock). Comparable tiles win first so a cheaper wrong
    model, wrong capacity or variant-list tile never steals Ozon's single card
    read; when ``in_stock_only`` is set, confirmed ``in_stock is True`` tiles win
    ahead of unlabeled ``in_stock is None`` tiles before falling back to reading
    an unlabeled tile's card availability.
    """
    query_sizes = extract_size_tokens(query)
    query_lists_models = lists_models(query)
    query_packaging = extract_packaging_tokens(query)
    query_colors = extract_color_tokens(query)
    query_quantities = extract_quantities(query)
    best_comparable: tuple[int, float, str] | None = None
    best_fallback: tuple[int, float, str] | None = None
    for product_id, title, amount, in_stock in tiles:
        if not _valid_price(amount) or amount is None or not product_id.isdigit() or in_stock is False:
            continue
        if _looks_like_an_accessory(title, query) or _looks_like_another_condition(title, query):
            continue
        stock_rank = 0 if (not in_stock_only or in_stock is True) else 1
        key = (stock_rank, amount)
        candidate = MarketOffer.model_construct(source="ozon", product_id=product_id, title=title, brand="")
        if _is_comparable_offer(
            candidate,
            query,
            query_sizes,
            query_lists_models=query_lists_models,
            query_packaging=query_packaging,
            query_colors=query_colors,
            query_quantities=query_quantities,
        ):
            if best_comparable is None or key < best_comparable[:2]:
                best_comparable = (*key, product_id)
            continue
        mismatch = model_mismatch(query, title)
        if mismatch and (mismatch.startswith("for ") or mismatch == "copy"):
            continue
        if best_fallback is None or key < best_fallback[:2]:
            best_fallback = (*key, product_id)
    chosen = best_comparable or best_fallback
    return chosen[2] if chosen else None


# END_BLOCK_PRICE_POLICY


# Source warnings that keep their own prefix in the comparison's warnings: an info: note
# stays a note, and conditional_price: keeps the documented top-level shape (v2.9.4)
# whether the adapter or build_response's safety net named the conditional price.
_UNWRAPPED_PREFIXES = ("info:", "conditional_price:")


def _mixed_regions_notes(outcomes: list[SourceOutcome]) -> list[str]:
    """R-COMPARE-PRICE-CONTEXT: one info note when answered sources name different regions.

    Context, not a doubt about the data: prices from two regions are still
    ranked together, so the agent is told which source priced where. A region
    that is only digits is one source's own id (Avito's location_id): two
    sources' ids live in different namespaces, so it is shown but never compared.
    """
    known = [
        outcome
        for outcome in outcomes
        if outcome.status in {"ok", "unhealthy"} and outcome.region and not outcome.region.lstrip("-").isdigit()
    ]
    if len({outcome.region for outcome in known}) < 2:
        return []
    return ["info:mixed_regions: " + ", ".join(f"{outcome.source}={outcome.region}" for outcome in known)]


# R-INTERFACE-GUARDS.output-size: the answer an agent reads stays within this many
# characters of JSON (Claude Code warns at about 10k tokens and cuts at 25k).
ANSWER_CHAR_LIMIT = 40_000


def _json_size(value: CompareResponse | MarketOffer) -> int:
    return len(json.dumps(value.model_dump(mode="json"), ensure_ascii=False))


def _omitted_note(omitted: int, total: int, limit: int) -> str:
    return (
        f"info:offers_omitted: {omitted} of {total} offers left out from the end of the ranked list "
        f"to keep the answer under {limit} characters; for more, ask fewer sources or a lower per_source_limit"
    )


def _fit_answer(response: CompareResponse, limit: int = ANSWER_CHAR_LIMIT) -> CompareResponse:
    """Leave whole offers out from the end of the ranked list until the answer fits.

    The end of the list holds the unpriced offers, then the dearest ones; nothing is
    cut inside an offer. total_offers keeps the full count, cheapest and
    cheapest_comparable keep their own copies, and one info note names how many offers
    were left out and how to get them.
    """
    size = _json_size(response)
    if size <= limit:
        return response
    # Do not evict a previously affordable offer just to repeat missing clocks on every row.
    response = response.compact_receipts()
    wire = response.model_dump(mode="json")
    size = len(json.dumps(wire, ensure_ascii=False))
    if size <= limit:
        return response
    offers = list(response.offers)
    # json.dumps joins list items with ", ": each offer costs its JSON plus 2, and so
    # does the note (sized at its longest count) in the warnings list.
    costs = [len(json.dumps(row, ensure_ascii=False)) + 2 for row in wire["offers"]]
    size += len(json.dumps(_omitted_note(response.total_offers, response.total_offers, limit), ensure_ascii=False)) + 2
    while offers and size > limit:
        offers.pop()
        size -= costs.pop()
    while True:
        note = _omitted_note(response.total_offers - len(offers), response.total_offers, limit)
        fitted = response.model_copy(update={"offers": offers, "warnings": [*response.warnings, note]})
        if not offers or _json_size(fitted) <= limit:
            return fitted
        offers = offers[:-1]


def _rank_priced_offers(
    offers: list[MarketOffer],
    *,
    in_stock_only: bool,
    sort_by: SortBy,
    preferred_unit: UnitName | None,
) -> tuple[list[MarketOffer], list[MarketOffer], list[MarketOffer], list[MarketOffer], SortBy, list[str]]:
    """Split ruble-priced offers from unpriced ones and rank according to ``sort_by``."""
    # Rank on everyday ruble prices only. The currency check is explicit rather
    # than implied by price_rub being None: an adapter that starts populating
    # price_rub from a foreign-currency field should fail this filter, not
    # quietly win the comparison.
    priced_all = [offer for offer in offers if _ranks_in_rubles(offer)]
    priced_eligible = [offer for offer in priced_all if not in_stock_only or offer.in_stock is True]
    unit_warnings: list[str] = []
    if sort_by == "unit_price":
        priced, rank_pool, target_unit, unit_warnings = rank_offers_by_unit_price(
            priced_eligible,
            preferred_unit=preferred_unit,
        )
        outlier_sort: SortBy = "unit_price" if target_unit is not None else "price"
    else:
        priced = sorted(priced_eligible, key=lambda offer: offer.price_rub or 0.0)
        rank_pool = priced
        outlier_sort = "price"
    # Unpriced offers keep their place at the end rather than being dropped:
    # "found, but not priced in rubles" is information, and for Taobao the yuan
    # price still rides along in price_native.
    unpriced = [
        offer for offer in offers if not _ranks_in_rubles(offer) or (in_stock_only and offer.in_stock is not True)
    ]
    return priced_all, priced, rank_pool, unpriced, outlier_sort, unit_warnings


def build_response(
    query: str,
    results: list[tuple[SourceOutcome, list[MarketOffer]]],
    options: ResponseOptions,
) -> CompareResponse:
    """Rank the gathered offers and build the comparison answer within its size budget.

    Pure: it reads what the sources answered and returns the ranked list, the winners
    and the warnings; no marketplace is contacted, nothing goes to stdout. `query` is
    the stripped query the tool validated, `results` the (outcome, offers) pairs the
    gather returned, `options` what the tool knew before the gather.
    """
    outcomes = [outcome for outcome, _ in results]
    offers: list[MarketOffer] = _dedupe(offer for _, source_offers in results for offer in source_offers)
    offers, customs_warnings = apply_aliexpress_customs(offers, as_of=options.as_of, eur_rub_rate=options.eur_rub_rate)
    preferred_unit = next(iter(extract_quantities(query)), None)
    offers = enrich_offers_unit_price(offers, preferred_unit=preferred_unit)

    for name in options.missing:
        outcomes.append(
            SourceOutcome(
                source=name,
                status="not_installed",
                detail="connector package is not installed in this environment",
            )
        )

    priced_all, priced, rank_pool, unpriced, outlier_sort, unit_warnings = _rank_priced_offers(
        offers,
        in_stock_only=options.in_stock_only,
        sort_by=options.sort_by,
        preferred_unit=preferred_unit,
    )
    ranked = priced + unpriced
    foreign = [offer for offer in offers if offer.currency != "rub"]

    ok_sources = [outcome.source for outcome in outcomes if outcome.status == "ok"]
    failed_sources = [outcome.source for outcome in outcomes if outcome.status != "ok"]

    cheapest = rank_pool[0] if rank_pool else None
    # Explicit text keeps an offer out of the like-for-like candidate rather than merely warning about it: a size the
    # query states and the title contradicts, a title missing a model word or number the query names
    # (R-COMPARE-MODEL-TOKENS), a title listing several sizes or, unless the query does, several models
    # (R-COMPARE-SIZE-LIST, R-COMPARE-MODEL-LIST). The offer keeps its rank and may remain plain cheapest.
    comparable, mismatch_warnings = _select_comparable(query, rank_pool)
    outliers, cheapest_comparable = _comparable_winner(comparable, sort_by=outlier_sort)
    price_spread = None
    if len(priced) >= 2:
        valid_prices = [
            offer.price_rub for offer in priced if offer.price_rub is not None and _valid_price(offer.price_rub)
        ]
        if len(valid_prices) >= 2:
            price_spread = round(max(valid_prices) - min(valid_prices), 2)

    warnings = _mixed_regions_notes(outcomes)
    if options.eur_rub_rate_warning:
        warnings.append(options.eur_rub_rate_warning)
    warnings.extend(customs_warnings)
    warnings.extend(unit_warnings)
    if failed_sources:
        warnings.append(
            f"partial: {len(failed_sources)} of {len(outcomes)} marketplaces did not answer "
            f"({', '.join(failed_sources)}) — prices below cover only {', '.join(ok_sources) or 'none'}"
        )
    if not priced:
        warnings.append("no_prices: no marketplace returned a usable price for this query")
    if options.in_stock_only:
        excluded = len(priced_all) - len(priced)
        if excluded:
            warnings.append(f"stock_filter: excluded {excluded} priced offer(s) without confirmed stock")
        if not priced_all:
            warnings.append("stock_filter: no priced offers were returned")
    # A source's info: note stays a note: the prefix is what tells context from a
    # doubt about the data (mcp_core.health_warnings), and source_outcomes still
    # attributes it. _UNWRAPPED_PREFIXES says which source warnings keep their prefix.
    for outcome in outcomes:
        warnings.extend(
            warning if warning.startswith(_UNWRAPPED_PREFIXES) else f"source_warning:{outcome.source}: {warning}"
            for warning in outcome.warnings
        )
    # An adapter that knows a conditional price names it with the shared helper
    # (an everyday price beside a lower conditional one gets the info note, a
    # conditional price alone the warning). This loop is the safety net for an
    # offer that arrives marked conditional without a note: the same sentence
    # twice costs the agent twice.
    already_named = {warning for outcome in outcomes for warning in outcome.warnings}
    for offer in offers:
        kind, native = offer.price_kind, offer.price_native
        if kind and kind != "regular" and native is not None:
            decision = decide_conditional_price(offer.source, offer.product_id, None, native, kind, offer.currency)
            if decision.note and decision.note not in already_named:
                warnings.append(decision.note)
    warnings.extend(_relevance_warnings(query, priced, outliers, cheapest_comparable))
    warnings.extend(mismatch_warnings)
    if cheapest is not None and cheapest_comparable is not None and cheapest is not cheapest_comparable:
        warnings.append(
            "comparable_price: the raw cheapest listing is an accessory, a different condition, variant or model; "
            "cheapest_comparable is the safer like-for-like candidate"
        )
    elif cheapest is not None and cheapest_comparable is None:
        warnings.append(
            "comparable_price: every priced listing looks like an accessory, a different condition, variant or model"
        )
    if foreign:
        currencies = ", ".join(sorted({offer.currency for offer in foreign}))
        warnings.append(
            f"foreign_currency: {len(foreign)} offer(s) are priced in {currencies}, not roubles — "
            f"their price is in price_native and they are excluded from the ranking and from cheapest"
        )

    log_event(
        "compare_prices.done",
        query=query,
        offers=len(ranked),
        ok_sources=len(ok_sources),
        failed=len(failed_sources),
    )
    response = CompareResponse(
        query=query,
        sources_queried=options.active,
        sources_ok=ok_sources,
        complete=not failed_sources,
        total_offers=len(ranked),
        cheapest=cheapest,
        cheapest_comparable=cheapest_comparable,
        price_spread_rub=price_spread,
        offers=ranked,
        source_outcomes=outcomes,
        warnings=warnings,
        server_version=options.server_version,
    )
    return _fit_answer(response) if options.fit_answer else response
