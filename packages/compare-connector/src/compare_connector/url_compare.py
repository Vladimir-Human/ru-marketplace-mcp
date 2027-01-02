"""Universal URL-to-compare engine across shipped Russian marketplaces.

Resolves any supported marketplace product URL strictly against the source
registry's ``page_hosts`` (via ``mcp_core.kit.url_on_hosts``) before any
network call, fetches the source product card, extracts a spam-free canonical
search query without ever inventing manufacturer identifiers, and compares
comparable offers across other stores with transparent provenance.
"""
# START_MODULE_CONTRACT
# PURPOSE: Resolve product URLs to registered sources safely, extract canonical search queries from card data, and find cheaper comparable offers across other stores.
# KEYWORDS: storefront conflict, grocery selector, routing slug
# SCOPE: Pure URL host validation against mcp_core.sources.SOURCES, pure card query extraction without MPN/GTIN fabrication, and async compare_from_url orchestration.
# DEPENDS: pydantic; mcp_core.errors,kit,logging,resilience,source_selection,sources; compare_connector.decide,identity,models_output; lazy compare_connector.server dispatch.
#          mcp_core.offer_context; compare_connector.adapt,freshness,grocery_location,offer_flow.
# LINKS: M-URL-COMPARE; M-COMPARE; M-COMPARE-DECIDE; M-SOURCES; M-KIT; R-COMPARE-FROM-URL; R-NAV-HOSTS.invariant; R-NO-FABRICATION; R-COMPARE-CONDITIONAL-PRICE.
#        M-OFFER-FLOW; M-COMPARE-GROCERY-LOCATION; R-OFFER-FRESHNESS.policy; R-OFFER-FRESHNESS.verification; R-YANDEX-PRICE-ROLE.
#        R-GROCERY-LOCATION.routing.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# ResolvedProductUrl: Validated marketplace source, host and card tool resolved from a product URL.
# CanonicalQueryResult: Spam-stripped canonical query, typed ProductIdentity, extracted variants and source price context.
# UrlCompareResponse: Full URL-to-compare output with source provenance, comparison, cheaper comparable alternatives and savings.
# resolve_product_url: Pure strict URL -> SourceSpec resolver using page_hosts + url_on_hosts (zero SSRF).
# unwrap_card_record: Extract the single product record from WB/Detmir/flat card payloads.
# _extract_source_prices: Preserve conditional and foreign amounts as native only; treat Yandex RUR as RUB.
# extract_canonical_query: Pure canonical search-query and variant extractor stripping promo spam without inventing MPN/GTIN.
# _check_eda_store: Reject a link to another branch before the native card can override the requested store.
# _source_confirmed/_alternatives: Require a reported Eda place under a policy; reuse qualified rows without more I/O.
# compare_from_url: Async URL-to-compare entry point resolving URL, fetching card, and comparing across other stores.
# END_MODULE_MAP

from __future__ import annotations

import math
import re
import unicodedata
from collections.abc import Awaitable, Callable, Mapping
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from mcp_core import resilience as R
from mcp_core.errors import BadRequestError
from mcp_core.kit import url_on_hosts
from mcp_core.logging import log_event
from mcp_core.offer_context import OfferContext, observe_offers
from mcp_core.source_selection import SourceSelectionError, canonical, resolve_tokens, selected
from mcp_core.sources import BY_NAME, COMPARE_SOURCES, SOURCES
from pydantic import BaseModel, Field

from compare_connector.adapt import _quote_currency
from compare_connector.decide import _ranks_in_rubles, _select_comparable, _split_comparable_outliers
from compare_connector.freshness import FreshnessPolicy, annotate_offers, assess_freshness
from compare_connector.grocery_location import card_arguments, quoted_eda_place
from compare_connector.identity import (
    ProductIdentity,
    extract_color_tokens,
    extract_packaging_tokens,
    extract_size_tokens,
    identity_from_mapping,
)
from compare_connector.models_output import CompareResponse, MarketOffer, OfferFreshness
from compare_connector.offer_flow import eligible_offer

__all__ = [
    "CanonicalQueryResult",
    "CardFetcher",
    "PriceComparer",
    "ResolvedProductUrl",
    "UrlCompareResponse",
    "compare_from_url",
    "extract_canonical_query",
    "resolve_product_url",
    "unwrap_card_record",
]

CardFetcher = Callable[[str, str], Awaitable[tuple[Any, str]]]
PriceComparer = Callable[..., Awaitable[CompareResponse]]

# START_BLOCK_CONSTANTS_AND_MODELS
_MAX_URL_LEN = 2048
_MAX_QUERY_LEN = 120
_CONTROL_OR_SPACE_RE = re.compile(r"[\x00-\x1f\x7f\s]")
_INVISIBLE_UNICODE_RE = re.compile(
    r"[\u00ad\u034f\u061c\u180e\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff\ufe00-\ufe0f\U000e0100-\U000e01ef]"
)
_DECORATIVE_CHARS_RE = re.compile(r"[^\w\s./+-]", re.UNICODE)

# Multi-word phrases precede single words (sorted by descending length in regex compilation).
_PROMO_SPAM_PHRASES: tuple[str, ...] = (
    "100% оригинал",
    "официальная гарантия",
    "быстрая доставка",
    "бесплатная доставка",
    "выгодная цена",
    "цена снижена",
    "хит продаж",
    "топ продаж",
    "в наличии",
    "со склада",
    "в подарок",
    "official warranty",
    "free shipping",
    "fast delivery",
    "best seller",
    "hot sale",
    "new arrival",
    "in stock",
    "top rated",
    "оригинал",
    "оригинальный",
    "оригинальная",
    "оригинальное",
    "бестселлер",
    "распродажа",
    "суперцена",
    "спеццена",
    "гарантия",
    "доставка",
    "рассрочка",
    "новинка",
    "выгодно",
    "подарок",
    "скидка",
    "скидки",
    "акция",
    "кэшбэк",
    "кешбэк",
    "сплит",
    "долями",
    "рекомендуем",
    "рст",
    "еаэс",
    "хит",
    "original",
    "authentic",
    "bestseller",
    "warranty",
    "discount",
    "promo",
    "sale",
    "gift",
    "deal",
)

_PROMO_SPAM_RE = re.compile(
    r"(?<!\w)(?:"
    + "|".join(
        r"\s+".join(re.escape(part) for part in phrase.split())
        for phrase in sorted(_PROMO_SPAM_PHRASES, key=len, reverse=True)
    )
    + r")(?!\w)",
    re.IGNORECASE,
)

_DOSAGE_MEASURE_RE = re.compile(
    r"(?<!\w)(\d+(?:[.,]\d+)?\s*(?:мкг|мг|кг|мл|ме|г|л|шт|капс\w*|таб\w*|iu|mcg|mg|ml|kg|pcs))(?!\w)",
    re.IGNORECASE,
)


class ResolvedProductUrl(BaseModel):
    """Strict registry-backed resolution of a user-supplied product URL."""

    source: str = Field(description="Canonical marketplace source name from mcp_core.sources.")
    url: str = Field(description="Validated product URL.")
    host: str = Field(description="Normalized lowercase hostname.")
    card_tool: str = Field(description="Registered native card tool name for this source.")
    currency: str = Field(default="rub", description="Native currency quoted by this source.")
    text_search: bool = Field(default=True, description="Whether this source participates in text search.")


class CanonicalQueryResult(BaseModel):
    """Pure canonical comparison query and typed product evidence derived from one source card."""

    query: str = Field(description="Spam-stripped canonical search query for cross-store comparison.")
    identity: ProductIdentity = Field(
        default_factory=ProductIdentity,
        description="Typed manufacturer and variant evidence (MPN/GTIN never invented).",
    )
    title: str = Field(default="", description="Original card title, trimmed.")
    cleaned_title: str = Field(default="", description="Card title with seller promo spam removed.")
    stripped_spam_tokens: list[str] = Field(
        default_factory=list, description="Exact promo spam phrases stripped from the title."
    )
    extracted_variants: dict[str, list[str]] = Field(
        default_factory=dict, description="Normalized variant tokens (sizes, packaging, colors, dosage_or_measure)."
    )
    source_price_rub: float | None = Field(
        default=None, description="Everyday RUB price on the source card (None if conditional, missing or foreign)."
    )
    source_price_native: float | None = Field(
        default=None, description="Native price quoted on the source card (including conditional or CNY)."
    )
    source_currency: str = Field(default="rub", description="Lowercase ISO currency of source_price_native.")
    source_price_kind: str | None = Field(default=None, description="Price kind reported on the source card.")
    source_old_price_rub: float | None = Field(default=None, description="Claimed old RUB price on the source card.")
    source_in_stock: bool | None = Field(default=None, description="Stock status reported on the source card.")


class UrlCompareResponse(BaseModel):
    """Cross-marketplace comparison initiated from a single product URL."""

    source_url: str = Field(description="Validated input product URL.")
    resolved_source: str = Field(description="Canonical source resolved from source_url.")
    card_tool: str = Field(description="Card inspector tool used to read the source product.")
    canonical_query: str = Field(description="Canonical spam-free query used for cross-store search.")
    source_title: str = Field(default="", description="Title read from the source product card.")
    stripped_spam_tokens: list[str] = Field(default_factory=list, description="Promo spam stripped from source title.")
    extracted_identity: ProductIdentity = Field(
        default_factory=ProductIdentity, description="Typed identity read from the source card (never invented)."
    )
    extracted_variants: dict[str, list[str]] = Field(default_factory=dict, description="Variant tokens extracted.")
    source_price_rub: float | None = Field(default=None, description="Everyday RUB price on the source card.")
    source_price_native: float | None = Field(default=None, description="Native price on the source card.")
    source_currency: str = Field(default="rub", description="Currency of the source card.")
    source_price_kind: str | None = Field(default=None, description="Source card price kind, if reported.")
    source_in_stock: bool | None = Field(default=None, description="Source card stock status, if reported.")
    best_alternative: MarketOffer | None = Field(
        default=None, description="Cheapest comparable everyday RUB offer found at another marketplace."
    )
    cheaper_comparable_offers: list[MarketOffer] = Field(
        default_factory=list,
        description="Comparable everyday RUB offers at other marketplaces strictly cheaper than source_price_rub.",
    )
    savings_rub: float | None = Field(
        default=None,
        description="Positive RUB savings of best_alternative vs source_price_rub (None if not cheaper or unknown).",
    )
    savings_pct: float | None = Field(
        default=None,
        description="Percentage savings of best_alternative vs source_price_rub (None if not cheaper or unknown).",
    )
    comparison: CompareResponse = Field(description="Full underlying cross-marketplace CompareResponse.")
    warnings: list[str] = Field(default_factory=list, description="Transparent URL-compare provenance warnings.")


# END_BLOCK_CONSTANTS_AND_MODELS


# START_BLOCK_URL_RESOLVER
# START_CONTRACT: resolve_product_url
# PURPOSE: Validate a user product URL strictly against mcp_core.sources page_hosts before any network I/O.
# INPUTS: Raw product URL string.
# OUTPUTS: ResolvedProductUrl with canonical source, host and card_tool; raises BadRequestError on any invalid/off-host/unsupported URL.
# SIDE_EFFECTS: None (pure function; zero network or filesystem access).
def resolve_product_url(url: str) -> ResolvedProductUrl:
    """Resolve a marketplace product URL strictly via ``SOURCES`` ``page_hosts`` and ``url_on_hosts``."""
    if not isinstance(url, str):
        raise BadRequestError("url must be a string")
    cleaned = url.strip()
    if not cleaned or len(cleaned) > _MAX_URL_LEN:
        raise BadRequestError(f"url must be between 1 and {_MAX_URL_LEN} characters")
    if _CONTROL_OR_SPACE_RE.search(cleaned) or _INVISIBLE_UNICODE_RE.search(cleaned) or "\\" in cleaned:
        raise BadRequestError("url must not contain whitespace, control, invisible characters or backslashes")
    try:
        parts = urlsplit(cleaned)
        _ = parts.port
    except ValueError as exc:
        raise BadRequestError(f"malformed product url: {exc}") from exc

    if parts.scheme not in {"http", "https"}:
        raise BadRequestError("url must use an explicit http:// or https:// scheme")
    allowed_port = 443 if parts.scheme == "https" else 80
    if parts.port not in (None, allowed_port):
        raise BadRequestError(f"url port {parts.port} is not allowed for {parts.scheme}")
    if parts.username is not None or parts.password is not None:
        raise BadRequestError("url must not contain embedded userinfo credentials")
    raw_host = parts.hostname or ""
    if not raw_host or raw_host.startswith(".") or ".." in raw_host:
        raise BadRequestError("url is missing a valid host")
    host = raw_host.rstrip(".").lower()
    if not host:
        raise BadRequestError("url is missing a valid host")
    if not parts.path or parts.path == "/":
        raise BadRequestError("url must point to a product page, not a site homepage")

    for spec in SOURCES:
        if spec.kind != "marketplace" or not spec.page_hosts:
            continue
        if url_on_hosts(cleaned, spec.page_hosts, allow_schemeless=False):
            if not spec.card_tool:
                raise BadRequestError(f"source {spec.name!r} does not support product card comparison from URL")
            return ResolvedProductUrl(
                source=spec.name,
                url=cleaned,
                host=host,
                card_tool=spec.card_tool,
                currency=spec.currency or "rub",
                text_search=spec.text_search,
            )

    raise BadRequestError(f"unsupported or unrecognized marketplace host: {host!r}")


# END_CONTRACT: resolve_product_url
# END_BLOCK_URL_RESOLVER


# START_BLOCK_CANONICAL_QUERY_EXTRACTOR
def unwrap_card_record(
    payload: Mapping[str, Any],
    *,
    source: str = "",
    product_id: str = "",
) -> dict[str, Any]:
    """Extract the single product dict from source-native card envelopes (WB items / Detmir product / flat)."""
    record: dict[str, Any] = dict(payload)
    if source == "wildberries":
        items = record.get("items")
        if isinstance(items, list) and items:
            if product_id:
                matched = [i for i in items if isinstance(i, Mapping) and str(i.get("nm_id") or "") == product_id]
                if len(matched) == 1:
                    return dict(matched[0])
            if len(items) == 1 and isinstance(items[0], Mapping):
                return dict(items[0])
    elif source == "detsky_mir":
        product = record.get("product")
        if isinstance(product, Mapping):
            return dict(product)
    return record


def _clean_text(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    text = unicodedata.normalize("NFKC", _INVISIBLE_UNICODE_RE.sub("", raw))
    return " ".join(text.split())


def _strip_promo_spam(title: str) -> tuple[str, list[str]]:
    stripped: list[str] = []

    def _collect(match: re.Match[str]) -> str:
        token = " ".join(match.group(0).split())
        if token and token.casefold() not in {t.casefold() for t in stripped}:
            stripped.append(token)
        return " "

    cleaned = _PROMO_SPAM_RE.sub(_collect, title)
    cleaned = _DECORATIVE_CHARS_RE.sub(" ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -./+")
    return cleaned, stripped


def _extract_source_prices(
    record: dict[str, Any],
    *,
    source: str,
) -> tuple[float | None, float | None, str, str | None, float | None]:
    currency = _quote_currency(source, record.get("currency"))
    raw_kind = record.get("price_kind")
    price_kind = raw_kind.strip().lower() if isinstance(raw_kind, str) and raw_kind.strip() else None

    if _extract_in_stock(record, source=source) is False:
        return None, None, currency, price_kind, None

    if currency != "rub":
        # Yandex stores the regular amount in price_rub even when its currency says otherwise.
        raw_price = R.first_present(
            record,
            f"price_{currency}",
            "price_cny",
            "price_native",
            "price",
            default=record.get("price_rub") if source == "yandex_market" else None,
        )
    elif source == "ozon":
        raw_price = R.first_present(record, "price", "price_rub", default=None)
    else:
        raw_price = R.first_present(record, "price_rub", "price", default=None)
    parsed_price = R.coerce_price(raw_price)

    if (
        not price_kind
        and source == "yandex_market"
        and parsed_price is None
        and record.get("price_with_plus") is not None
    ):
        price_kind = "subscription"
        native_cond = R.coerce_price(record.get("price_with_plus"))
        return None, native_cond, currency, price_kind, None
    if currency != "rub":
        return None, parsed_price, currency, price_kind, None

    old_price = R.coerce_price(
        R.first_present(
            record,
            "old_price_rub",
            "old_price",
            "base_price_rub",
            "price_old_rub",
            "price_original_rub",
            "price_original",
            "price_before_discount_rub",
            default=None,
        )
    )
    if price_kind and price_kind != "regular":
        return None, parsed_price, "rub", price_kind, old_price
    return parsed_price, parsed_price, "rub", price_kind, old_price


def _extract_in_stock(record: Mapping[str, Any], *, source: str = "") -> bool | None:
    # Publishing an ad does not guarantee stock; a positive hold or closure rules out a purchase.
    state = record.get("availability")
    if (source == "avito" and state == "reserved") or (source == "youla" and state in ("sold", "inactive")):
        return False
    for key in ("in_stock", "is_available", "available"):
        val = record.get(key)
        if isinstance(val, bool):
            return val
    return None


def _contains_token_ci(haystack: str, needle: str) -> bool:
    if not needle:
        return True
    pattern = re.compile(rf"(?<!\w){re.escape(needle)}(?!\w)", re.IGNORECASE)
    return pattern.search(haystack) is not None


def _truncate_words(text: str, max_len: int) -> str:
    if len(text) <= max_len:
        return text
    cut = text[:max_len].rsplit(" ", 1)[0].strip()
    return cut if len(cut) >= 2 else text[:max_len].strip()


# START_CONTRACT: extract_canonical_query
# PURPOSE: Extract a clean canonical search query, typed identity (never inventing MPN/GTIN), variants and price context from a card dict.
# INPUTS: Source-native card mapping, canonical source name, optional requested product_id.
# OUTPUTS: CanonicalQueryResult; raises BadRequestError when no identifying text/fields exist.
# SIDE_EFFECTS: None (pure function).
def extract_canonical_query(
    card: Mapping[str, Any],
    *,
    source: str = "",
    product_id: str = "",
) -> CanonicalQueryResult:
    """Build a spam-free canonical search query and typed identity from source card fields."""
    record = unwrap_card_record(card, source=source, product_id=product_id)
    identity = identity_from_mapping(record, source=source)

    raw_title = _clean_text(R.first_present(record, "title", "name", default=""))
    cleaned_title, stripped_spam = _strip_promo_spam(raw_title)

    explicit_variant_texts = [
        _clean_text(record.get(key))
        for key in ("storage", "memory", "capacity", "color", "colour", "size", "dosage", "volume", "weight")
    ]
    variant_source = " ".join(part for part in (raw_title, identity.model, *explicit_variant_texts) if part)
    sizes = sorted(extract_size_tokens(variant_source))
    packaging = sorted(extract_packaging_tokens(variant_source))
    colors = sorted(extract_color_tokens(variant_source))

    dosage_tokens: list[str] = []
    for key in ("dosage", "volume", "weight", "size"):
        val = _clean_text(record.get(key))
        if val and val.casefold() not in {t.casefold() for t in dosage_tokens}:
            dosage_tokens.append(val)
    for match in _DOSAGE_MEASURE_RE.finditer(raw_title):
        token = " ".join(match.group(1).split())
        if token.casefold() not in {t.casefold() for t in dosage_tokens}:
            dosage_tokens.append(token)

    variants = {
        "sizes": sizes,
        "packaging": packaging,
        "colors": colors,
        "dosage_or_measure": dosage_tokens,
    }

    brand = _clean_text(identity.brand)
    model = _clean_text(identity.model)
    parts: list[str] = []
    if brand and model:
        if _contains_token_ci(model, brand):
            parts.append(model)
        else:
            parts.extend((brand, model))
    elif cleaned_title:
        if brand and not _contains_token_ci(cleaned_title, brand):
            parts.append(brand)
        parts.append(cleaned_title)
    elif brand and identity.mpn:
        parts.extend((brand, identity.mpn))
    elif identity.mpn:
        parts.append(identity.mpn)
    elif identity.gtin:
        parts.append(identity.gtin)

    query = " ".join(parts).strip()
    # Append explicit variant qualifiers not already present in the assembled query.
    extra_qualifiers = [
        *sizes,
        *packaging,
        *[_clean_text(record.get(k)) for k in ("color", "colour")],
        *dosage_tokens,
    ]
    for qualifier in extra_qualifiers:
        if not qualifier:
            continue
        if qualifier in sizes and extract_size_tokens(query) >= {qualifier}:
            continue
        if qualifier in packaging and extract_packaging_tokens(query) >= {qualifier}:
            continue
        if not _contains_token_ci(query, qualifier):
            query = f"{query} {qualifier}".strip()

    query = _truncate_words(" ".join(query.split()), _MAX_QUERY_LEN)
    if len(query) < 2:
        raise BadRequestError("source product card lacks enough identifying fields to build a comparison query")

    price_rub, price_native, currency, price_kind, old_price = _extract_source_prices(record, source=source)
    return CanonicalQueryResult(
        query=query,
        identity=identity,
        title=raw_title,
        cleaned_title=cleaned_title,
        stripped_spam_tokens=stripped_spam,
        extracted_variants=variants,
        source_price_rub=price_rub,
        source_price_native=price_native,
        source_currency=currency,
        source_price_kind=price_kind,
        source_old_price_rub=old_price,
        source_in_stock=_extract_in_stock(record, source=source),
    )


# END_CONTRACT: extract_canonical_query
# END_BLOCK_CANONICAL_QUERY_EXTRACTOR


# START_BLOCK_ASYNC_ORCHESTRATION
def _default_card_fetcher() -> CardFetcher:
    from compare_connector.server import _call_card_tool

    return _call_card_tool


def _default_price_comparer() -> PriceComparer:
    from compare_connector.server import compare_prices

    return compare_prices


def _resolve_target_sources(
    sources: list[str] | None,
    *,
    resolved_source: str,
    exclude_source_store: bool,
) -> list[str] | None:
    if sources is not None:
        raw_tokens = [name.strip() for name in sources if name and name.strip()]
        if any(token.startswith("@") for token in raw_tokens):
            try:
                resolved = resolve_tokens(raw_tokens)
            except SourceSelectionError as exc:
                raise BadRequestError(str(exc)) from exc
            explicit = set(resolved.explicit)
            normalized = [
                name for name in resolved.ordered if name in explicit or (name in BY_NAME and BY_NAME[name].text_search)
            ]
        else:
            normalized = list(dict.fromkeys(canonical(name) for name in raw_tokens))
        if exclude_source_store:
            normalized = [name for name in normalized if name != resolved_source]
        if not normalized:
            raise BadRequestError("no target marketplaces remain after filtering sources")
        return normalized
    if exclude_source_store:
        chosen = selected()
        others = [
            name
            for name in COMPARE_SOURCES
            if name != resolved_source and BY_NAME[name].text_search and (chosen is None or name in chosen)
        ]
        if not others:
            raise BadRequestError("no other comparable marketplaces are available")
        return others
    return None


def _comparison_options(
    options: dict[str, Any] | None, policy: FreshnessPolicy | None
) -> tuple[dict[str, Any] | None, FreshnessPolicy | None]:
    """Validate the internal URL entry too; leave location and checkout to the caller’s shared binding."""
    if options is not None and not isinstance(options, dict):
        raise BadRequestError("options must be an object")
    raw = options.get("freshness") if options is not None else None
    if raw is not None:
        try:
            parsed = FreshnessPolicy.model_validate(raw)
        except ValueError:
            raise BadRequestError("options.freshness is not a valid freshness policy") from None
        if policy is not None and policy != parsed:
            raise BadRequestError("options.freshness conflicts with the comparison policy")
        policy = parsed
    elif policy is not None:
        options = {**(options or {}), "freshness": policy.model_dump(mode="json")}
    return options, policy


def _check_eda_store(url: str) -> None:
    """The Eda card parser prefers the URL store over the supplied place_slug."""
    requested = card_arguments("yandex_eda").get("place_slug")
    if not requested:
        return
    for key, slug in parse_qsl(urlsplit(url).query):
        if key in ("placeSlug", "place_slug") and slug.strip().lower() != requested.lower():
            raise BadRequestError("yandex_eda: URL store conflicts with the selected location")


def _source_confirmed(
    source: str,
    product_id: str,
    card: Mapping[str, Any],
    extracted: CanonicalQueryResult,
    reads: OfferContext,
    policy: FreshnessPolicy,
    in_stock_only: bool,
) -> bool:
    """Reassess the single original card after comparison, not at the time the page was requested."""
    meta = card.get("meta", card.get("_meta", {}))
    if card.get("error") or card.get("status") == "error":
        return False
    if not isinstance(meta, Mapping) or meta.get("healthy", True) is not True:
        return False
    cached = meta.get("cached")
    if cached is not None and not isinstance(cached, bool):
        return False
    record = unwrap_card_record(card, source=source, product_id=product_id)
    if source == "yandex_eda" and not quoted_eda_place(record):
        return False
    if product_id and source in ("wildberries", "detsky_mir", "yandex_market"):
        identifier = "nm_id" if source == "wildberries" else "product_id"
        if str(record.get(identifier) or "") != product_id:
            return False
    # Only actual shop clocks are shop observations. Do not accept arbitrary fields
    # (in particular response observed_at or seller-supplied verification flags).
    clocks = ("source_observed_at", "price_observed_at", "stock_observed_at", "offer_expires_at")
    try:
        evidence = OfferFreshness.model_validate(
            {
                key: next((part[key] for part in (record, card, meta) if part.get(key) is not None), None)
                for key in clocks
            }
        )
    except ValueError:
        return False
    baseline = MarketOffer(
        source=source,
        product_id=product_id,
        price_rub=extracted.source_price_rub,
        in_stock=extracted.source_in_stock,
        freshness=evidence,
    )
    [quote] = annotate_offers([baseline], reads, policy, native_cached=cached, origin="product_card")
    data = quote.freshness
    if data is None or data.price_status != "fresh" or (policy.require_fresh and data.status != "fresh"):
        return False
    if in_stock_only and (quote.in_stock is not True or data.stock_status != "fresh"):
        return False
    # This URL already required one card read. It must be live for a verification
    # request, but we never spend a second verification budget on this source.
    return not policy.verify_before_recommendation or data.cache_hit is False


def _alternatives(
    comparison: CompareResponse, query: str, source: str, policy: FreshnessPolicy | None, in_stock_only: bool
) -> tuple[list[MarketOffer], list[str]]:
    """Use existing card checks, never verify the same shortlist a second time."""
    evidence = list(comparison.offers)
    if policy is not None and comparison.total_offers > len(evidence):
        # The answer-size guard retains its winners independently of the visible prefix.
        winner = comparison.cheapest_comparable
        if winner is not None and winner not in evidence:
            evidence.append(winner)
    priced = [
        row
        for row in evidence
        if row.source != source and _ranks_in_rubles(row) and (not in_stock_only or row.in_stock is True)
    ]
    priced.sort(key=lambda row: row.price_rub or float("inf"))
    comparable, warnings = _select_comparable(query, priced)
    # Remember outliers in the unfiltered evidence. A stale competitor disappearing
    # must not promote a suspected replica into the alternatives.
    _, candidates = _split_comparable_outliers(comparable)
    if policy is None:
        return candidates, warnings
    eligible = []
    for row in candidates:
        facts = assess_freshness(row, policy)
        current = row.model_copy(update={"freshness": facts})
        if facts.price_status == "fresh" and eligible_offer(current, policy, in_stock_only=in_stock_only):
            eligible.append(current)
    excluded = len(candidates) - len(eligible)
    if excluded:
        warnings.append(f"alternative_freshness: {excluded} offer(s) lack a confirmed price under the policy")
    _, ranked = _split_comparable_outliers(eligible)
    return ranked, warnings


# START_CONTRACT: compare_from_url
# PURPOSE: Resolve a product URL safely, inspect its source card, extract canonical query and compare across other stores.
# INPUTS: url, optional sources/per_source_limit/in_stock_only/eur_rub_rate/exclude_source_store, optional card_fetcher/price_comparer.
#         Optional shared comparison options and their validated freshness policy; no new public registration here.
# OUTPUTS: UrlCompareResponse with source provenance, full CompareResponse, best alternative, cheaper offers and honest savings.
# SIDE_EFFECTS: Validate the host and Eda store before reading the source card or comparing other stores.
async def compare_from_url(
    url: str,
    *,
    sources: list[str] | None = None,
    per_source_limit: int = 10,
    in_stock_only: bool = False,
    eur_rub_rate: float | None = None,
    exclude_source_store: bool = False,
    card_fetcher: CardFetcher | None = None,
    price_comparer: PriceComparer | None = None,
    options: dict[str, Any] | None = None,
    policy: FreshnessPolicy | None = None,
) -> UrlCompareResponse:
    """Resolve a marketplace product URL, fetch its card and compare comparable offers across other stores."""
    resolved = resolve_product_url(url)
    options, policy = _comparison_options(options, policy)
    if isinstance(per_source_limit, bool) or not (1 <= per_source_limit <= 20):
        raise BadRequestError("per_source_limit must be an integer between 1 and 20")
    if eur_rub_rate is not None:
        if isinstance(eur_rub_rate, bool):
            raise BadRequestError("eur_rub_rate must be a finite positive number")
        try:
            rate_val = float(eur_rub_rate)
        except (TypeError, ValueError, OverflowError) as exc:
            raise BadRequestError("eur_rub_rate must be a finite positive number") from exc
        if not math.isfinite(rate_val) or rate_val <= 0:
            raise BadRequestError("eur_rub_rate must be a finite positive number")
    if resolved.source == "yandex_eda":
        _check_eda_store(resolved.url)

    fetcher = _default_card_fetcher() if card_fetcher is None else card_fetcher
    comparer = _default_price_comparer() if price_comparer is None else price_comparer

    log_event("compare_from_url.start", source=resolved.source, host=resolved.host)
    with observe_offers(refresh=policy is not None and policy.verify_before_recommendation) as reads:
        raw_card, requested_id = await fetcher(resolved.source, resolved.url)
    card_dict: Mapping[str, Any] = (
        raw_card.model_dump(mode="json", by_alias=False)
        if hasattr(raw_card, "model_dump")
        else (raw_card if isinstance(raw_card, Mapping) else {})
    )
    extracted = extract_canonical_query(card_dict, source=resolved.source, product_id=requested_id)

    target_sources = _resolve_target_sources(
        sources,
        resolved_source=resolved.source,
        exclude_source_store=exclude_source_store,
    )
    comparison = await comparer(
        query=extracted.query,
        per_source_limit=per_source_limit,
        sources=target_sources,
        in_stock_only=in_stock_only,
        eur_rub_rate=eur_rub_rate,
        **({"options": options} if options is not None else {}),
    )

    non_outlier_other, warnings = _alternatives(comparison, extracted.query, resolved.source, policy, in_stock_only)
    best_alternative = non_outlier_other[0] if non_outlier_other else None
    cheaper_offers: list[MarketOffer] = []
    savings_rub: float | None = None
    savings_pct: float | None = None

    if extracted.source_currency != "rub":
        warnings.append(
            f"info:source_foreign_currency: source card quotes {extracted.source_currency.upper()}, "
            "so RUB savings against the source card are not calculated"
        )
    elif extracted.source_price_rub is None:
        warnings.append(
            "info:source_price_unavailable: source card has no everyday RUB price, "
            "so RUB savings against the source card are not calculated"
        )
    elif policy is not None and not _source_confirmed(
        resolved.source, requested_id, card_dict, extracted, reads, policy, in_stock_only
    ):
        warnings.append("source_freshness: source card price not confirmed under the policy; no savings calculated")
    else:
        src_price = extracted.source_price_rub
        cheaper_offers = [
            offer for offer in non_outlier_other if offer.price_rub is not None and offer.price_rub < src_price
        ]
        if (
            best_alternative is not None
            and best_alternative.price_rub is not None
            and best_alternative.price_rub < src_price
        ):
            savings_rub = round(src_price - best_alternative.price_rub, 2)
            savings_pct = round((savings_rub / src_price) * 100.0, 2)

    return UrlCompareResponse(
        source_url=resolved.url,
        resolved_source=resolved.source,
        card_tool=resolved.card_tool,
        canonical_query=extracted.query,
        source_title=extracted.title,
        stripped_spam_tokens=extracted.stripped_spam_tokens,
        extracted_identity=extracted.identity,
        extracted_variants=extracted.extracted_variants,
        source_price_rub=extracted.source_price_rub,
        source_price_native=extracted.source_price_native,
        source_currency=extracted.source_currency,
        source_price_kind=extracted.source_price_kind,
        source_in_stock=extracted.source_in_stock,
        best_alternative=best_alternative,
        cheaper_comparable_offers=cheaper_offers,
        savings_rub=savings_rub,
        savings_pct=savings_pct,
        comparison=comparison,
        warnings=warnings,
    )


# END_CONTRACT: compare_from_url
# END_BLOCK_ASYNC_ORCHESTRATION
