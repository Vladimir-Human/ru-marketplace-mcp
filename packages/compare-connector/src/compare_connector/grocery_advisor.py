"""Compare the documented merits of grocery labels without running a price comparison."""

# START_MODULE_CONTRACT
# PURPOSE: Explain category-specific grocery choices and veto exclusions before making any pick.
# KEYWORDS: store selector, unconfirmed stock, routing slug, warning aliases, positive veto
# SCOPE: Pure card projection and evaluation, plus a bounded shell over injected public catalog callbacks.
#        No connector imports, raw requests, user profiles, price comparison, medical or nutritional inference.
# REQUIREMENTS: R-GROCERY-ADVISOR; R-NO-FABRICATION; R-INPUT-TRUST; R-INTERFACE-GUARDS.output-size.
# DEPENDS: advisor_models, grocery_location, ingredient_evidence, models_output, source_error, decide; mcp_core errors/location/resilience.
# LINKS: M-GROCERY-ADVISOR; M-INGREDIENT-EVIDENCE; M-ADVISOR-MODELS; M-COMPARE; M-ADAPTERS-GROCERY; M-COMPARE-SOURCE-ERROR; M-COMPARE-GROCERY-LOCATION; R-GROCERY-LOCATION.evidence.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _same_store / card_evidence: Keep label facts but withhold branch price and stock for routing-only handles.
# _facts: Unresolved fields invalidate negative trace evidence, not named risks or unrelated rubric facts.
# screen_ingredients: Independent veto, even when a warning is not itself usable as a composition.
# _assess / evaluate_products: Apply one rubric, explain its coverage and derive eligible picks and alternatives.
# _fit: Bound the answer without cutting evidence strings or returning dangling references.
# _read_store / recommend_products: Isolate stores and read cards serially per source, stopping on a block.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
import json
import math
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any

from mcp_core.errors import BadRequestError, ParserDriftError, UpstreamTimeoutError
from mcp_core.grocery_location import store_token
from mcp_core.resilience import bound_warnings, coerce_price
from pydantic import ValidationError

from compare_connector.advisor_models import (
    GROCERS,
    AdvisorRequest,
    AdvisorResponse,
    Category,
    Decision,
    Fact,
    ProductAdvice,
    ProductEvidence,
    categories,
    fold,
    valid_handle,
)
from compare_connector.decide import ANSWER_CHAR_LIMIT
from compare_connector.grocery_location import quoted_eda_place
from compare_connector.ingredient_evidence import has_composition, screen_ingredients, warning_only
from compare_connector.models_output import MarketOffer, SourceOutcome
from compare_connector.source_error import _source_error

__all__ = ["card_evidence", "evaluate_products", "recommend_products"]


# START_BLOCK_CARD_EVIDENCE
# These are fields on the public card models, not a search through arbitrary nested seller content.
_DIRECT: dict[str, Fact] = {
    "composition": "ingredients",
    "ingredients": "ingredients",
    "country": "origin",
    "producer": "manufacturer",
    "manufacturer": "manufacturer",
    "shelf_life": "shelf_life",
    "storage_temp": "storage",
    "storage_conditions": "storage",
}
_SPEC: dict[str, Fact] = {
    "состав": "ingredients",
    "полный состав": "ingredients",
    "ингредиенты": "ingredients",
    "ingredients": "ingredients",
    "allergens": "allergens",
    "может содержать в незначительных количествах": "possible_traces",
    "возможны следы": "possible_traces",
    "possible traces": "possible_traces",
    "аллергены": "allergens",
    "возможные следы": "possible_traces",
    "следы аллергенов": "possible_traces",
    "не содержит следов": "trace_free",
    "страна происхождения": "origin",
    "производитель": "manufacturer",
    "вид упаковки": "packaging",
    "упаковка": "packaging",
    "условия хранения": "storage",
    "срок годности": "shelf_life",
    "класс масла": "grade",
    "категория масла": "grade",
    "вид масла": "grade",
    "сорт масла": "grade",
    "классификация": "grade",
    "год урожая": "harvest",
    "дата сбора урожая": "harvest",
    "регион происхождения": "region",
    "кислотность": "acidity",
    "кислотность, %": "acidity",
    "сорт кофе": "coffee_variety",
    "степень обжарки": "roast",
    "дата обжарки": "roast_date",
    "вид сыра": "cheese_type",
    "тип молока": "milk_type",
    "срок созревания": "aging",
    "срок выдержки": "aging",
    "вид закваски": "starter",
    "тип обработки": "processing",
    "способ обработки": "processing",
    "способ термической обработки": "processing",
}
# Only a whole, unambiguous heading turns its value into positive evidence. Nothing
# depends on recognizing every possible wording: unknown fields withhold clearance.
_PRESENCE = re.compile(
    r"(?:содержит|(?:может|могут) (?:также )?содержать)(?: следы(?: аллергенов)?)?|"
    r"возможно (?:наличие|присутствие)(?: следов)?|"
    r"(?:contains|(?:may|might|can) (?:also )?contain)(?: traces of)?"
)
_POSITIVE_WARNINGS = {"allergens", "possible_traces"}
_NON_INGREDIENT_FIELDS = {
    "артикул",
    "бренд",
    "вид продукта",
    "вес, кг",
    "срок годности, дней",
    "мин. температура хранения, °c",
    "макс. температура хранения, °c",
}
_GRADE_BONUS = {"extra virgin": 2, "virgin": 1, "refined": 0, "рафинированное": 0}
_UNKNOWN = {
    "нет",
    "нет данных",
    "нет информации",
    "не указано",
    "не указан",
    "неизвестно",
    "не заявлено",
    "не предоставлено",
    "отсутствует",
    "по запросу",
    "другой",
    "n/a",
    "unknown",
    "null",
}
_OIL_DECLARATION = re.compile(
    r"(?:100% )?(?:(?:масло оливковое|оливковое масло) (extra virgin|virgin|refined|рафинированное)"
    r"|(extra virgin|virgin|refined) olive oil)[.]?",
    re.I,
)


def _usable(key: Fact, text: str) -> bool:
    # Do not rely on a connector-truncated ingredients list for an exclusion decision.
    if len(text) >= (800 if key == "ingredients" else 180) or "..." in text or "…" in text:
        return False
    value = fold(text)
    if not value.isprintable() or not any(c.isalnum() for c in value) or value.strip(" .") in _UNKNOWN:
        return False
    if key == "grade":
        return value.removesuffix(" olive oil") in _GRADE_BONUS
    if key in ("harvest", "roast_date"):
        return bool(re.fullmatch(r"(?:(?:[0-9]{1,2}[./-]){1,2})?[12][0-9]{3}(?:-[0-9]{2}-[0-9]{2})?", value))
    if key == "acidity":
        return bool(re.fullmatch(r"[0-9]{1,2}(?:[.,][0-9]+)? ?%", value))
    if key == "ingredients":
        return has_composition(value)
    return True


def _facts(card: Mapping[str, Any]) -> dict[Fact, str]:
    facts: dict[Fact, str] = {}
    disputed: set[Fact] = set()

    def record(key: Fact, value: object) -> None:
        if value is None or value == "":
            return
        if not isinstance(value, str) or not _usable(key, value):
            disputed.add(key)
            # A stand-alone “may contain” cannot earn composition credit, but can still veto.
            if key == "ingredients" and isinstance(value, str) and len(value) < 180 and warning_only(value):
                record("possible_traces", value)
            return
        text = " ".join(value.split())
        previous = facts.setdefault(key, text)
        if fold(previous) != fold(text):
            disputed.add(key)
            if key in _POSITIVE_WARNINGS:
                # Keep distinct warnings as separate clauses, never cut a declaration to fit.
                combined = f"{previous}; {text}"
                if _usable(key, combined):
                    facts[key] = combined

    def attribute(label: object, value: object, *, ceiling: int) -> None:
        name = fold(label).removesuffix(":").rstrip() if isinstance(label, str) else ""
        key = _SPEC.get(name)
        if _PRESENCE.fullmatch(name):
            key = "possible_traces"
        if key is None:
            if name not in _NON_INGREDIENT_FIELDS:
                disputed.add("trace_free")
            return
        # An empty warning or a value at the native clipping boundary may hide a component.
        if value in (None, "") or (isinstance(value, str) and len(value) >= ceiling):
            disputed.add(key)
            return
        if name == "кислотность, %" and isinstance(value, str) and "%" not in value:
            value += "%"
        record(key, value)

    for name, key in _DIRECT.items():
        record(key, card.get(name))
    tags = card.get("allergens")  # Lavka codes are positive evidence only, not an exhaustive trace list.
    if tags:
        if isinstance(tags, list) and all(isinstance(tag, str) for tag in tags):
            record("allergens", ", ".join(tags))
        else:
            disputed.add("allergens")
    for name in ("characteristics", "attributes", "features"):
        fields = card.get(name)
        if isinstance(fields, Mapping):
            for label, value in fields.items():
                # Perekrestok features can clip each display value at 80 characters.
                attribute(label, value, ceiling=80 if name == "features" else 800)
    specs = card.get("specs")
    if isinstance(specs, list):
        for spec in specs:
            if isinstance(spec, Mapping):
                # Auchan and METRO cap specification values at 300.
                attribute(spec.get("label"), spec.get("value"), ceiling=300)
    if disputed.intersection({"ingredients", "allergens", "possible_traces"}):
        disputed.add("trace_free")
    # An incomplete sibling cannot clear a term or erase a complete warning that vetoes it.
    return {key: text for key, text in facts.items() if key not in disputed or key in _POSITIVE_WARNINGS}


def _check_handle(source: str, offer: MarketOffer) -> None:
    if offer.source != source or not valid_handle(source, offer.product_id, offer.store_key):
        raise ParserDriftError("search returned an invalid grocery card handle")


def _card_handle(source: str, raw: Mapping[str, Any]) -> object:
    # Mirror adapters_grocery: a bare internal catalog id need not be a public card handle.
    if source == "yandex_eda":
        return f"{raw.get('place_slug')}/{raw.get('product_id')}"
    if source == "auchan":
        return raw.get("code") or raw.get("product_id") or raw.get("offer_id")
    if source == "metro":
        return raw.get("slug") or raw.get("article") or raw.get("product_id")
    if source in ("vkusvill", "lavka"):
        return raw.get("slug") or raw.get("product_id")
    return raw.get("product_id")


def _same_store(offer: MarketOffer, card: Mapping[str, Any]) -> bool | None:
    """A missing stock node neither proves nor disproves a match."""
    source = offer.source
    if source == "yandex_eda":
        place = quoted_eda_place(card)
        return place == offer.store_key if place and offer.store_key else None
    if source == "auchan" or (source == "metro" and "quoted_store_id" in card):
        # Auchan merchantId selects a catalog, not stock.storeId. Even identical digits cannot bind them.
        node = card.get("quoted_store_id")
        if not offer.store_key or type(node) is not int or not 0 < node < 10**12:
            return None
        return str(node) == offer.store_key
    if source == "magnit" and "quoted_store_code" in card:
        code = card["quoted_store_code"]
        if not offer.store_key or not isinstance(code, str) or not store_token(source, code):
            return None
        return code == offer.store_key
    # Fall back to an older METRO/Magnit response only when the private key is not present.
    if not offer.store_key:
        return None if source in ("metro", "magnit") else True
    key = "store_code" if source == "magnit" else "store_id"
    return str(card.get(key) or "") == offer.store_key


def _amount(raw: object) -> float | None:
    return coerce_price(raw) if isinstance(raw, (int, float)) else None


def _measure(card: Mapping[str, Any], unit: str) -> float | None:
    # Eda and Lavka publish pack_amount/pack_unit rather than weight_g/volume_ml.
    direct = _amount(card.get("weight_g" if unit == "g" else "volume_ml"))
    amount = _amount(card.get("pack_amount"))
    packing = card.get("pack_unit")
    if amount is None or packing not in (unit, "kg" if unit == "g" else "l"):
        return direct
    converted = _amount(amount * (1 if unit == packing else 1000))
    return converted if direct is None or direct == converted else None


# START_CONTRACT: card_evidence
# INPUTS: One search adapter offer and the matching public card dictionary, not a private marketplace payload.
# OUTPUTS: Only labelled facts and single-pack amounts. A changed identity is parser drift, not a substitute.
# SIDE_EFFECTS: None.
def card_evidence(offer: MarketOffer, card: Mapping[str, Any]) -> ProductEvidence:
    """Project an identified card. Never copy price, composition or grade from a search title."""
    source = offer.source
    _check_handle(source, offer)
    if not isinstance(card, Mapping) or card.get("status", "success") != "success":
        raise ParserDriftError("unreadable grocery card")
    if _card_handle(source, card) != offer.product_id:
        raise ParserDriftError("card does not match search product")
    same_store = _same_store(offer, card)
    if same_store is False:
        raise ParserDriftError("card does not match search storefront")
    meta = card.get("meta") or card.get("_meta") or {}
    if not isinstance(meta, Mapping) or meta.get("source") not in (None, "", source, f"{source}_card"):
        raise ParserDriftError("card metadata does not match the source")
    if meta.get("healthy") is False:
        warnings = meta.get("warnings")
        # A missing price is not evidence that composition or label fields failed to parse.
        prices = ("no_price:", "instock_no_price:", "price_missing:")
        if not warnings or not all(str(w).startswith(("info:", *prices)) for w in warnings):
            raise ParserDriftError("card did not pass native validation")

    title = card.get("title")
    if not isinstance(title, str):
        raise ParserDriftError("grocery card has no title")
    available = card.get("is_available", card.get("in_stock"))
    stock = available if isinstance(available, bool) else offer.in_stock
    if same_store is None:
        stock = None  # Do not transfer stock or price without a common checkout point.
    if offer.in_stock is False or (same_store and card.get("in_stock") == 0):
        stock = False
    fixed = (
        offer.sale_terms.basis == "pack"
        and not card.get("is_weighted")
        and card.get("package_type") != "weight"
        # A new or unknown rate unit must not silently become a whole-pack quotation.
        and ("price_unit" not in card or card["price_unit"] in ("per_item", "1 шт", "шт", "уп"))
    )
    regular = (
        fixed
        and same_store is True
        and meta.get("healthy") is not False
        and stock is not False
        and offer.currency == "rub"
        and offer.price_kind in (None, "regular")
        and card.get("price_kind") in (None, "regular")
    )
    try:
        return ProductEvidence(
            source=source,
            product_id=offer.product_id,
            store_key=offer.store_key,
            title=title,
            facts=_facts(card),
            in_stock=stock,
            price_rub=_amount(card.get("price_rub")) if regular else None,
            weight_g=_measure(card, "g") if fixed else None,
            volume_ml=_measure(card, "ml") if fixed else None,
        )
    except ValidationError as exc:
        raise ParserDriftError("invalid grocery label fields") from exc


# END_CONTRACT: card_evidence
# END_BLOCK_CARD_EVIDENCE


# START_BLOCK_LABEL_RUBRICS
# The extra weight is for checkable, category-specific disclosures, NOT for a brand, country,
# nutrient level or taste. A new category needs its own identifying terms, fields and weights.
_CRITERIA: dict[Category, dict[Fact, int]] = {
    "olive_oil": {
        "grade": 2,
        "origin": 2,
        "region": 1,
        "harvest": 2,
        "acidity": 1,
        "packaging": 1,
        "storage": 1,
        "manufacturer": 1,
        "ingredients": 1,
    },
    "coffee": {"coffee_variety": 2, "roast": 2, "roast_date": 2, "origin": 1, "ingredients": 1},
    "cheese": {"cheese_type": 2, "milk_type": 2, "aging": 2, "starter": 1, "storage": 1, "ingredients": 1},
    "dairy": {"processing": 2, "storage": 2, "shelf_life": 2, "milk_type": 1, "ingredients": 1, "manufacturer": 1},
}
_LABELS: dict[Fact, str] = {
    "grade": "класс масла",
    "origin": "страна",
    "region": "регион происхождения",
    "harvest": "урожай",
    "acidity": "кислотность",
    "packaging": "упаковка",
    "manufacturer": "производитель",
    "coffee_variety": "сорт кофе",
    "roast": "степень обжарки",
    "roast_date": "дата обжарки",
    "cheese_type": "вид сыра",
    "milk_type": "тип молока",
    "aging": "выдержка",
    "starter": "закваска",
    "processing": "способ обработки",
    "storage": "условия хранения",
    "shelf_life": "срок годности",
    "ingredients": "состав",
}
_METHOD = (
    "Сравниваем сведения карточек, не вкус, подлинность или безопасность. Баллы — за раскрытые признаки; "
    "нужны хотя бы два, один из них весом 2. Проверяем исключения буквально, без подбора синонимов. "
    "Даже при отсутствии совпадений сверяйте состав и следы на упаковке. "
    "Цена не даёт баллов. Бюджет — за одну упаковку, выгода — баллы на рубль цены за литр или килограмм."
)


def _relevant(query: str, category: Category, title: str) -> bool:
    # A flavour, a side ingredient or an accessory is not the requested product.
    text = fold(title)
    head = re.split(r"\b(?:для|со?|из|вкусом|ароматом|with|for|flavou?r)\b|[:;]", text, maxsplit=1)[0]
    return (
        categories(head) == {category}
        and not re.search(r"\b(?:мыло|крем|шампунь|ароматизатор|конфеты|шоколад|soap)\b", head)
        and set(re.findall(r"\w+", fold(query))).issubset(re.findall(r"\w+", text))
    )


def _assess(request: AdvisorRequest, category: Category, product: ProductEvidence) -> ProductAdvice:
    criteria = _CRITERIA[category]
    facts = {k: v for k, v in product.facts.items() if _usable(k, v)}
    # Some stores expose only a composition field. Accept a whole, single-oil declaration, not
    # marketing text, mixtures, extraction-method guesses or conflicting class claims.
    if category == "olive_oil" and (declaration := _OIL_DECLARATION.fullmatch(facts.get("ingredients", ""))):
        stated_grade = declaration.group(1) or declaration.group(2)
        grade = facts.setdefault("grade", stated_grade)
        if not _usable("grade", stated_grade) or fold(grade).removesuffix(" olive oil") != fold(stated_grade):
            facts.pop("grade")
    # Keep named warnings visible to the veto even if they were not a usable composition.
    intact = all(
        key not in product.facts or key in facts
        for key in ("ingredients", "possible_traces", "allergens", "trace_free")
    )
    restriction = screen_ingredients(request.exclude_ingredients, product.facts, intact=intact)
    relevant = _relevant(request.query, category, product.title)
    known = [key for key in criteria if key in facts and relevant]
    missing = [key for key in criteria if key not in known]
    completeness = round(len(known) / len(criteria), 3)
    points = sum(criteria[key] for key in known)
    strengths, limitations = [], []
    if known:
        strengths.append("В карточке указаны: " + ", ".join(_LABELS[key] for key in known) + ".")
    if "grade" in known:
        bonus = _GRADE_BONUS[fold(facts["grade"]).removesuffix(" olive oil")]
        points += bonus
        if bonus:
            strengths.append(f"По критерию класса масла: +{bonus}.")
        else:
            limitations.append("Рафинированное масло не получает бонуса за класс Virgin.")
    if missing and relevant:
        limitations.append("Не подтверждены: " + ", ".join(_LABELS[key] for key in missing) + ".")
    if restriction.matched:
        limitations.append("В составе, аллергенах или возможных следах упомянут исключённый компонент.")
    if restriction.unknown:
        limitations.append("Не подтверждены состав или отсутствие следов каждого исключённого компонента.")
    if product.price_rub is None:
        limitations.append("Нет подтверждённой обычной цены за упаковку.")
    if product.in_stock is None:
        limitations.append("Наличие не подтверждено.")

    decision: Decision
    if not relevant:
        decision = "not_relevant"
        limitations.append("Название не подтверждает нужный продукт.")
    elif restriction.status == "excluded":
        decision = "avoid"
    elif restriction.status == "unknown":
        decision = "unknown"
    elif product.in_stock is False:
        decision = "unavailable"
        limitations.append("Товара нет в наличии.")
    elif request.budget_rub is not None and product.price_rub is None:
        decision = "unknown"
    elif request.budget_rub is not None and product.price_rub is not None and product.price_rub > request.budget_rub:
        decision = "over_budget"
        limitations.append("Обычная цена за упаковку превышает бюджет.")
    elif len(known) < 2 or not any(criteria[key] == 2 for key in known):
        decision = "unknown"
        limitations.append("Недостаточно признаков категории для рекомендации.")
    else:
        decision = "recommended"

    # Never feed seller text to a tool. This optional, untrusted handoff is data for a separate decision.
    handoff = (
        product.title if decision == "recommended" and re.fullmatch(r"[\w .,«»%()’+–-]{2,200}", product.title) else None
    )
    return ProductAdvice(
        **product.model_dump(exclude={"facts"}),
        facts=facts,
        ref=":".join(filter(None, (product.source, product.store_key, product.product_id))),
        decision=decision,
        restriction=restriction,
        quality_score=points or None,
        completeness=completeness,
        confidence="high" if completeness >= 0.75 else "medium" if completeness >= 0.5 else "low",
        strengths=strengths,
        limitations=limitations,
        compare_query=handoff,
    )


def _price_picks(eligible: list[ProductAdvice]) -> tuple[str | None, str | None]:
    prices = [(p, p.price_rub) for p in eligible if p.in_stock is True and p.price_rub is not None]
    if not prices:
        return None, None
    budget = min(prices, key=lambda pair: pair[1])[0].ref
    values: list[tuple[str, float, str]] = []
    for product, price in prices:
        if product.quality_score is None or (product.weight_g is None) == (product.volume_ml is None):
            continue
        # Grams and millilitres scale by the same 1000 as kg and litres. Never compare across families.
        amount = product.weight_g or product.volume_ml
        if amount is not None:
            value = product.quality_score * amount / price
            if math.isfinite(value) and value > 0:
                values.append(("g" if product.weight_g else "ml", value, product.ref))
    if len(values) < 2 or len({unit for unit, _, _ in values}) != 1:
        return budget, None
    return budget, max(values, key=lambda row: row[1])[2]


def _fit(answer: AdvisorResponse) -> AdvisorResponse:
    # Prefer dropping the tail, never a pick or part of a declaration. Keep references closed.
    picks = {answer.best_quality, answer.best_budget, answer.best_value}
    while len(json.dumps(answer.model_dump(mode="json"), ensure_ascii=False)) > ANSWER_CHAR_LIMIT:
        dropped = next((p for p in reversed(answer.products) if p.ref not in picks), None)
        if dropped is None:
            raise BadRequestError("response metadata exceeds the answer limit; request fewer stores")
        answer.products.remove(dropped)
        answer.omitted += 1
        answer.complete = False
        for item in answer.products:
            if dropped.ref in item.alternatives:
                item.alternatives.remove(dropped.ref)
    return answer


# START_CONTRACT: evaluate_products
# INPUTS: Validated grocery request and already identified cards. No source access is required.
# OUTPUTS: Stable quality-first ordering; all picks and alternatives pass every applicable veto.
# SIDE_EFFECTS: None. New assessment objects only, including when fitting the response.
def evaluate_products(
    request: AdvisorRequest,
    products: Sequence[ProductEvidence],
    *,
    source_outcomes: Sequence[SourceOutcome] = (),
) -> AdvisorResponse:
    """Evaluate one explicit catalog sample. No comparisons, I/O, time, randomness or profile state."""
    category = request.category
    if category is None:
        raise BadRequestError("a category is required")
    if request.sources and "@grocery" not in request.sources and any(p.source not in request.sources for p in products):
        raise BadRequestError("product is outside the requested sources")
    assessed = [_assess(request, category, product) for product in products]
    if len({item.ref for item in assessed}) != len(assessed):
        raise BadRequestError("duplicate product handle in one storefront")
    eligible = sorted(
        (p for p in assessed if p.decision == "recommended"),
        key=lambda p: (-(p.quality_score or 0), -p.completeness, p.ref),
    )
    rest = sorted((p for p in assessed if p.decision != "recommended"), key=lambda p: p.ref)
    for item in assessed:
        item.alternatives = [
            p.ref
            for p in eligible
            if item.decision != "recommended" or (p.quality_score or 0) > (item.quality_score or 0)
        ][:2]
    budget, value = _price_picks(eligible)
    method = _METHOD
    if category == "olive_oil":
        method += " Редакционное предпочтение по заявленному классу: Extra Virgin +2, Virgin +1, Refined +0."
    return _fit(
        AdvisorResponse(
            category=category,
            criteria=_CRITERIA[category],
            method=method,
            products=eligible + rest,
            best_quality=eligible[0].ref if eligible else None,
            best_value=value,
            best_budget=budget,
            source_outcomes=list(source_outcomes),
            complete=all(s.status == "ok" and not s.error_code and not s.requires_user_action for s in source_outcomes),
        )
    )


# END_CONTRACT: evaluate_products
# END_BLOCK_LABEL_RUBRICS


# START_BLOCK_SOURCE_READS
Search = Callable[[str, str, int], Awaitable[tuple[SourceOutcome, list[MarketOffer]]]]
Card = Callable[[str, str], Awaitable[tuple[Any, str]]]
ResolveSources = Callable[[list[str]], tuple[list[str], list[str]]]


async def _read_store(
    source: str,
    request: AdvisorRequest,
    search: Search,
    card: Card,
    timeout_s: float,
) -> tuple[SourceOutcome, list[ProductEvidence]]:
    products: list[ProductEvidence] = []
    outcome = SourceOutcome(source=source, status="error")
    try:
        async with asyncio.timeout(timeout_s):
            report, offers = await search(source, request.query, request.per_source_limit)
            if report.source != source:
                raise ParserDriftError("search did not return the selected source")
            details = bound_warnings([report.detail])
            outcome = report.model_copy(
                update={"detail": details[0] if details else "", "warnings": bound_warnings(report.warnings, limit=2)}
            )
            if report.status != "ok" or report.requires_user_action or report.error_code:
                return outcome, products
            seen = set()
            for offer in offers[: request.per_source_limit]:
                try:
                    _check_handle(source, offer)
                    key = (offer.store_key, offer.product_id)
                    if key in seen:
                        continue
                    seen.add(key)
                    raw, _ = await card(source, offer.product_id)
                    products.append(card_evidence(offer, raw))
                except Exception as exc:
                    # Not-found or malformed cards are local to the item. Never continue a blocked,
                    # rate-limited, unavailable or challenged store, and never retry a failed handle.
                    failure = _source_error(exc)
                    if failure.get("error_code") not in ("not_found", "parser_drift"):
                        raise
                    if outcome.status == "ok":
                        outcome = outcome.model_copy(update=failure)
    except TimeoutError:
        outcome = outcome.model_copy(update=_source_error(UpstreamTimeoutError(provider=source)))
    except Exception as exc:
        outcome = outcome.model_copy(update=_source_error(exc))
    return outcome, products


# START_CONTRACT: recommend_products
# INPUTS: A validated request, the host’s authorized source resolver, isolated search and native card callbacks.
# OUTPUTS: Same result as pure evaluation plus one diagnostic per requested source, including missing stores.
# SIDE_EFFECTS: Public searches and card reads only. At most three stores in flight and one active read per store.
async def recommend_products(
    request: AdvisorRequest,
    *,
    search: Search,
    card: Card,
    resolve_sources: ResolveSources,
    timeout_s: float = 45.0,
) -> AdvisorResponse:
    """Use the comparison host's _run_source and _call_card_tool, not its price or basket ranking."""
    tokens = request.sources or ["@grocery"]
    requested = set(GROCERS) if "@grocery" in tokens else set(tokens)
    active, missing = resolve_sources(list(tokens))
    names = [*active, *missing]
    if (
        not names
        or not set(names) <= requested
        or len(set(names)) != len(names)
        or not set(tokens).difference({"@grocery"}) <= set(names)
    ):
        raise BadRequestError("invalid grocery source selection")
    if not math.isfinite(timeout_s) or timeout_s <= 0:
        raise BadRequestError("a positive source timeout is required")

    workers = asyncio.Semaphore(3)

    async def read(source: str) -> tuple[SourceOutcome, list[ProductEvidence]]:
        async with workers:
            return await _read_store(source, request, search, card, timeout_s)

    batches = await asyncio.gather(*(read(name) for name in active))
    outcomes = [outcome for outcome, _ in batches]
    outcomes.extend(SourceOutcome(source=name, status="not_installed") for name in missing)
    return evaluate_products(request, [item for _, batch in batches for item in batch], source_outcomes=outcomes)


# END_CONTRACT: recommend_products
# END_BLOCK_SOURCE_READS
