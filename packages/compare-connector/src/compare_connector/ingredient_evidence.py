"""Conservative, literal label evidence. No clinical inference or automatic translation."""

# START_MODULE_CONTRACT
# PURPOSE: Separate a composition from non-disclosure notices; never infer trace clearance from silence.
# SCOPE: Pure Russian/English text checks on bounded labelled fields, not titles, reviews or profiles.
# DEPENDS: compare_connector.advisor_models; stdlib re.
# LINKS: M-INGREDIENT-EVIDENCE; M-GROCERY-ADVISOR; R-GROCERY-ADVISOR.exclusions; R-NO-FABRICATION.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# has_composition: Reject placeholders, references elsewhere, partial lists and warning-only statements.
# _forms / _mentions: Match complete words and common inflections for vetoes only.
# _trace_terms / screen_ingredients: Require explicit, unambiguous negative trace evidence per component.
# END_MODULE_MAP

from __future__ import annotations

import re

from compare_connector.advisor_models import Fact, Restriction, fold

__all__ = ["has_composition", "screen_ingredients", "warning_only"]


# START_BLOCK_DECLARATIONS
_HEADING = re.compile(r"^(?:(?:полный )?состав|ингредиенты|ingredients?(?: list)?|composition)\b[ :.—–-]*")
# Look for a notice anywhere, including after a plausible start to a list. A link to a label is
# not the label itself, and a general claim like “allergen free” does not describe ingredients.
_NOTICE = re.compile(
    r"\b(?:нет|данн\w*|сведени\w*|информаци\w*|неизвест\w*|недоступ\w*|отсутств\w*|уточн\w*|"
    r"см|смотр\w*|читайте|упаковк\w*|этикетк\w*|сайте|фото|по запросу|у производителя|"
    r"(?:не )?(?:указан|предоставлен|заявлен|представлен|опубликован|раскрыт|определен)\w*|"
    r"(?:может |могут )?(?:измен\w*|меня\w*|варьир\w*|отлича\w*)|зависит от|и т\. ?д|"
    r"unknown|unspecified|unavailable|undisclosed|missing|none|null|pending|n/?a|tbd|no (?:data|info\w*|ingredients?)|"
    r"not (?:available|applicable|disclosed|provided|known|listed|specified|supplied|stated|reported|shown)|"
    r"information|details|see|refer|check|label|packaging|package|website|upon request|vary|change|etc)\b"
)
_WARNING = re.compile(
    r"\b(?:возможн\w*|может содержать|могут (?:присутствовать|содержаться)|следы|аллерген\w*|"
    r"(?:may|might|can) (?:also )?contain|traces?|allergens?)\b"
)
_NEGATED = re.compile(r"\b(?:без|не|нет|отсутств\w*|no|not|without|free|absent|neither)\b")
_WORDS = re.compile(r"[^\W_]+")
_CLAUSES = re.compile(r"[.,;:!?]|\b(?:но|однако|при этом|but|however)\b|(?=\b(?:возможн\w*|может|могут|may|might)\b)")


def _body(text: str) -> str:
    return _HEADING.sub("", fold(text)).strip(" .")


def warning_only(text: str) -> bool:
    return bool(_WARNING.match(_body(text)))


def has_composition(text: str) -> bool:
    """A warning or a non-disclosure is not a composition, even when stored under that key."""
    body = _body(text)
    if not body or _NOTICE.search(body) or re.search(r"[?…<>]|\.\.\.|://", body):
        return False
    first = _WARNING.split(body, maxsplit=1)[0].strip(" .,:;-")
    if not any(c.isalpha() for c in first) or _NEGATED.match(first):
        return False
    return not re.fullmatch(r"(?:(?:только|натуральные|natural|only) )*(?:компоненты|ингредиенты|ingredients)", first)


def _vocabulary(*groups: str) -> frozenset[str]:
    return frozenset(word for group in groups for word in group.split())


# Only plain, named components can support a negative result. Unfamiliar recipes remain visible
# for label scoring, but do not certify an exclusion. Modifiers alone are not a composition.
_COMPONENTS = _vocabulary(
    "оливки маслины масло оливы кофе арабика робуста зерна молоко сливки сыр творог кефир йогурт сметана",
    "закваска фермент соль вода сахар соя яйца арахис орехи рыба мука пшеница глютен лактоза кунжут",
    "olives olive oil coffee arabica robusta beans milk cream cheese yogurt yoghurt kefir starter cultures",
    "rennet salt water sugar soy eggs peanuts nuts fish flour wheat gluten lactose sesame",
)
_QUALIFIERS = _vocabulary(
    "оливковое рафинированное нерафинированное натуральное натуральный высшего качества первого холодного отжима",
    "жареный молотый в зернах коровье козье цельное обезжиренное нормализованное пастеризованное",
    "ультрапастеризованное сухое бактериальная сычужный поваренная питьевая extra virgin refined pure natural",
    "ground roasted whole skimmed pasteurized organic cow goat sea drinking",
)


def _script(text: str) -> str:
    if re.fullmatch(r"[а-я -]+", text):
        return "cyrillic"
    return "latin" if re.fullmatch(r"[a-z -]+", text) else ""


def _label_components(ingredients: str, allergens: str, possible_traces: str) -> set[str]:
    """Return named ingredients only if the entire declaration and all warnings are understood."""
    if not has_composition(ingredients):
        return set()
    components: set[str] = set()
    for part in re.split(r"[,;]", _body(ingredients)):
        words = set(part.strip().removeprefix("100%").split())
        if not words.intersection(_COMPONENTS) or words - _COMPONENTS - _QUALIFIERS:
            return set()
        components.update(words.intersection(_COMPONENTS))
    for warning in (allergens, possible_traces):
        if warning:
            terms = {fold(term) for term in re.split(r"[,;]", warning)}
            if not terms <= _COMPONENTS:
                return set()
            components.update(terms)
    return components


# END_BLOCK_DECLARATIONS


# START_BLOCK_VETO_FORMS
# Only vetoes use inflections. Never expand the terms in an explicit negative declaration.
_IRREGULAR = (
    "яйцо яйца яиц яйцу яйцом яйце яйцам яйцами яйцах",
    "белок белка белку белком белке белки белков белкам белками белках",
    "семя семени семенем семена семян семенам семенами семенах",
    "овес овса овсу овсом овсе",
    "рожь ржи рожью",
)
_NOUN_FORMS = {word: group for group in map(_vocabulary, _IRREGULAR) for word in group}
_ADJECTIVES = _vocabulary("ый ий ой ая яя ое ее ые ие ого его ей ых их ым им ыми ими ую юю")
_NOUN_ENDINGS = _vocabulary("а я у ю е о ом ем ов ев ой ей ы и ам ям ами ями ах ях")


def _forms(word: str) -> frozenset[str]:
    if word in _NOUN_FORMS:
        return _NOUN_FORMS[word]
    if len(word) < 3:
        return frozenset({word})
    if word.isascii():
        return frozenset({word, word.removesuffix("s"), word + "s", word + "es"})
    if len(word) >= 5 and word.endswith(("ый", "ий", "ой", "ая", "яя", "ое", "ее", "ые", "ие")):
        return frozenset(word[:-2] + ending for ending in _ADJECTIVES)
    stem = word[:-1] if word[-1] in "оаяиыьй" else word
    forms = {word, *(stem + ending for ending in _NOUN_ENDINGS)}
    if len(stem) >= 3 and word.endswith(("ы", "и")):
        forms.add(stem)
    return frozenset(forms)


def _mentions(phrase: list[frozenset[str]], words: list[str]) -> bool:
    return bool(phrase) and any(
        all(words[i + j] in forms for j, forms in enumerate(phrase)) for i in range(len(words) - len(phrase) + 1)
    )


# END_BLOCK_VETO_FORMS


# START_BLOCK_HARD_EXCLUSIONS
def _trace_terms(text: str) -> set[str]:
    """One entire, unqualified list from a negative trace field, never a fragment of prose."""
    terms = {fold(term) for term in re.split(r"[,;]", text)}
    if any(
        not re.fullmatch(r"[а-яa-z0-9]+(?:[ -][а-яa-z0-9]+)*", term)
        or _NOTICE.search(term)
        or _WARNING.search(term)
        or _NEGATED.search(term)
        or re.search(
            r"\b(?:кроме|исключая|но|может|могут|иногда|если|except|but|may|might|can|contains?|if|possibly)\b", term
        )
        for term in terms
    ):
        return set()
    return terms


def screen_ingredients(exclusions: list[str], facts: dict[Fact, str], *, intact: bool) -> Restriction:
    """Fail closed when any requested term lacks usable composition or explicit trace evidence."""
    if not exclusions:
        return Restriction(status="not_requested")
    ingredients = facts.get("ingredients", "")
    risks = (ingredients, facts.get("allergens", ""), facts.get("possible_traces", ""))
    clauses = [part for text in risks for part in _CLAUSES.split(fold(text)) if part.strip()]
    evidence = [(_WORDS.findall(part), bool(_NEGATED.search(part) or _NOTICE.search(part))) for part in clauses]
    trace_free = _trace_terms(facts.get("trace_free", ""))
    components = _label_components(*risks) if intact and trace_free else set()
    scripts = {_script(word) for word in components}
    # A partially overlapping phrase or inflected request is not proof of a match, but it cannot
    # prove absence either. Do not translate the words or treat different alphabets as disjoint foods.
    possible = {form for word in components for form in _forms(word)}
    matched, unknown = [], []
    for ingredient in exclusions:
        term = fold(ingredient)
        tokens = _WORDS.findall(term)
        phrase = [_forms(word) for word in tokens]
        hits = [uncertain for words, uncertain in evidence if _mentions(phrase, words)]
        if any(not uncertain for uncertain in hits):
            matched.append(ingredient)
        elif hits or scripts != {_script(term)} or not possible.isdisjoint(tokens) or term not in trace_free:
            unknown.append(ingredient)
    return Restriction(
        status="excluded" if matched else "unknown" if unknown else "no_match", matched=matched, unknown=unknown
    )


# END_BLOCK_HARD_EXCLUSIONS
