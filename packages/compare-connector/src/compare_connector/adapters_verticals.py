"""Pharmacy, books, DIY, and beauty search adapters merged into compare_connector.adapters."""

# START_MODULE_CONTRACT
# PURPOSE: Adapt the 12 pharmacy, books, DIY, and beauty connectors' native search tools into MarketOffer batches.
# SCOPE: Select explicit dosage, pack and DIY unit labels before rendering them in offer titles.
#        Per-source _search_* adapters keep conditional club/loyalty/booking/aggregator prices separate.
# DEPENDS: compare_connector.adapt, compare_connector.decide, compare_connector.models_output, host module via compare_connector.adapters._host; compare_connector.isolation.
# LINKS: M-COMPARE-ADAPTERS-VERTICALS; M-COMPARE; R-COMPARE-CONDITIONAL-PRICE; R-NO-FABRICATION; M-COMPARE-ISOLATION; R-TRACING.stages.
#        M-DOMLENTA-PARSER; R-DOMLENTA-CONNECTOR.prices; R-COMPARE-UNIT-PRICE.offer-fields; R-COMPARE-BASKET.lines.
# KEYWORDS: KGM, LTR, ST, shelf rate, sale increment.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _missing_dosage/_missing_pack_count: Select pharmacy facts not already shown at each stage.
# _pharmacy_title: Keep explicit dosage & pack count visible in title so compare never conflates packs.
# _missing_diy_unit: Select a non-piece selling unit not already present in the name.
# _title_with_diy_unit: Append non-piece DIY selling units (м², уп., упак., кор., м.п., л, кг) when absent from title.
# _search_uteka/_search_zdravcity/_search_eapteka/_search_apteka: Pharmacy adapters.
# _search_chitaigorod/_search_petrovich/_search_vseinstrumenti/_search_goldapple: Books, DIY, and beauty adapters.
# _search_domlenta: Carry the primary kg/l rate separately from the size in the title.
# _search_baucenter/_search_maxidom/_search_lemanapro: Other DIY chain adapters.
# VERTICAL_SEARCH_IMPLS: Source-name -> adapter mapping merged into _SEARCH_IMPLS.
# END_MODULE_MAP

from __future__ import annotations

from collections.abc import Awaitable, Callable

from compare_connector.adapt import OfferBatch, _as_price
from compare_connector.adapters import _host
from compare_connector.decide import decide_conditional_price
from compare_connector.isolation import begin_normalization
from compare_connector.models_output import MarketOffer, SaleTerms

SearchAdapter = Callable[[str, int], Awaitable[list[MarketOffer]]]


# START_BLOCK_OFFER_TITLES
def _missing_dosage(low: str, dosage: str | None) -> str | None:
    if dosage and dosage.lower() not in low:
        return dosage
    return None


def _missing_pack_count(low: str, out: str, pack_count: int | None) -> int | None:
    """Check № against the title with dosage, but шт only against the original lowercase title."""
    if pack_count is not None and f"№{pack_count}" not in out and f"{pack_count} шт" not in low:
        return pack_count
    return None


def _pharmacy_title(title: str, dosage: str | None, pack_count: int | None) -> str:
    """Keep explicit dosage & pack count visible in title so compare never conflates packs."""
    out = title or ""
    low = out.lower()
    dosage = _missing_dosage(low, dosage)
    if dosage is not None:
        out = f"{out} {dosage}".strip()
    pack_count = _missing_pack_count(low, out, pack_count)
    if pack_count is not None:
        out = f"{out} №{pack_count}".strip()
    return out


def _missing_diy_unit(base: str, price_unit: str) -> str | None:
    unit = (price_unit or "").strip()
    if unit and unit.lower() not in {"шт", "шт."} and unit.casefold() not in base.casefold():
        return unit
    return None


def _title_with_diy_unit(title: str, price_unit: str) -> str:
    """Append non-piece DIY selling units (м², уп., упак., кор., м.п., л, кг) when absent from title."""
    base = (title or "").strip()
    unit = _missing_diy_unit(base, price_unit)
    if unit is not None:
        return f"{base} (цена за {unit})" if base else f"цена за {unit}"
    return base


# END_BLOCK_OFFER_TITLES


async def _search_uteka(query: str, limit: int) -> list[MarketOffer]:
    """Adapt ``uteka_search`` results without ranking unverified multi-pharmacy 'от X ₽' minimums."""
    server = _host().SOURCES["uteka"]
    response = await server.uteka_search(query=query, page=1, limit=min(max(limit, 1), 24))
    begin_normalization()
    batch = OfferBatch([], response)
    for item in (getattr(response, "items", None) or [])[:limit]:
        batch.append(
            MarketOffer(
                source="uteka",
                product_id=item.product_id,
                title=_pharmacy_title(item.title, item.dosage, item.pack_count),
                brand=item.manufacturer or "",
                seller="",
                price_rub=None,
                price_native=item.min_price_rub,
                price_kind="aggregator_min" if item.min_price_rub is not None else None,
                rating=item.rating,
                rating_count=item.review_count,
                in_stock=item.in_stock,
                url=item.url or "",
                image_url=item.image_url or "",
            )
        )
    return batch


async def _search_zdravcity(query: str, limit: int) -> list[MarketOffer]:
    """Adapt ``zdravcity_search`` results (warehouse order ranks; booking-only stays conditional)."""
    server = _host().SOURCES["zdravcity"]
    response = await server.zdravcity_search(query=query, page=1, limit=min(max(limit, 1), 24))
    begin_normalization()
    batch = OfferBatch([], response)
    for item in (getattr(response, "items", None) or [])[:limit]:
        decision = decide_conditional_price(
            "zdravcity", item.alias, item.price_rub, item.booking_price_rub, "pharmacy_booking"
        )
        batch.append(
            MarketOffer(
                source="zdravcity",
                product_id=item.alias,
                title=_pharmacy_title(item.title, item.dosage, item.pack_count),
                brand=item.brand or "",
                seller="Здравсити",
                price_rub=decision.rank_price_rub,
                price_native=item.price_rub if item.price_rub is not None else item.booking_price_rub,
                price_kind="regular"
                if item.price_rub is not None
                else ("pharmacy_booking" if item.booking_price_rub is not None else None),
                rating=None,
                rating_count=None,
                in_stock=item.in_stock,
                url=item.url or "",
                image_url=item.image_url or "",
            )
        )
        if decision.note:
            batch.warnings.append(decision.note)
    return batch


async def _search_eapteka(query: str, limit: int) -> list[MarketOffer]:
    """Adapt ``eapteka_search`` results (direct everyday pharmacy catalog price)."""
    server = _host().SOURCES["eapteka"]
    response = await server.eapteka_search(query=query, page=1, limit=min(max(limit, 1), 25))
    begin_normalization()
    batch = OfferBatch([], response)
    for item in (getattr(response, "items", None) or [])[:limit]:
        batch.append(
            MarketOffer(
                source="eapteka",
                product_id=item.goods_id,
                title=_pharmacy_title(item.title, item.dosage, item.pack_count),
                brand=item.brand or item.manufacturer or "",
                seller="ЕАПТЕКА",
                price_rub=item.price_rub,
                price_kind="regular" if item.price_rub is not None else None,
                rating=None,
                rating_count=None,
                in_stock=item.in_stock,
                url=item.url or "",
                image_url=item.image_url or "",
            )
        )
    return batch


async def _search_apteka(query: str, limit: int) -> list[MarketOffer]:
    """Adapt ``apteka_search`` results (single-pack prices rank; multi-variant 'от X ₽' stays non-ranking)."""
    server = _host().SOURCES["apteka"]
    response = await server.apteka_search(query=query, limit=min(max(limit, 1), 25))
    begin_normalization()
    batch = OfferBatch([], response)
    for item in (getattr(response, "items", None) or [])[:limit]:
        is_concrete = item.price_rub is not None and not item.is_from_price
        batch.append(
            MarketOffer(
                source="apteka",
                product_id=item.product_id,
                title=item.title or "",
                brand=item.brand or "",
                seller="Аптека.ру",
                price_rub=item.price_rub if is_concrete else None,
                price_native=item.price_rub if is_concrete else item.min_price_rub,
                price_kind="regular" if is_concrete else ("variant_min" if item.min_price_rub is not None else None),
                rating=item.rating,
                rating_count=None,
                in_stock=None,
                url=item.url or "",
                image_url=item.image_url or "",
            )
        )
    return batch


async def _search_chitaigorod(query: str, limit: int) -> list[MarketOffer]:
    """Adapt ``chitaigorod_search`` results (regular price only; OOS/bonuses excluded)."""
    server = _host().SOURCES["chitaigorod"]
    response = await server.chitaigorod_search(query=query, page=1, limit=min(max(limit, 1), 48))
    begin_normalization()
    offers: list[MarketOffer] = []
    for item in (getattr(response, "items", None) or [])[:limit]:
        author_prefix = f"{item.authors[0]} — " if item.authors else ""
        title = item.title or ""
        if author_prefix and item.authors[0].lower() not in title.lower():
            title = f"{author_prefix}{title}"
        offers.append(
            MarketOffer(
                source="chitaigorod",
                product_id=item.product_id or item.slug,
                title=title,
                brand=item.publisher or "",
                price_rub=item.price_rub,
                rating=item.rating,
                rating_count=item.review_count,
                in_stock=item.in_stock,
                url=item.url or "",
                image_url=item.image or "",
            )
        )
    return OfferBatch(offers, response)


async def _search_petrovich(query: str, limit: int) -> list[MarketOffer]:
    """Adapt ``petrovich_search`` results (retail price ranks; 'Карта Петрович' club price stays conditional)."""
    server = _host().SOURCES["petrovich"]
    response = await server.petrovich_search(query=query, page=1, limit=min(max(limit, 1), 40))
    begin_normalization()
    batch = OfferBatch([], response)
    for item in (getattr(response, "items", None) or [])[:limit]:
        decision = decide_conditional_price("petrovich", item.product_id, item.price_rub, item.card_price_rub, "club")
        title = item.title or ""
        if item.unit and item.unit not in ("шт", "шт.") and item.unit.lower() not in title.lower():
            title = f"{title} ({item.unit})"
        price_native = item.price_rub if item.price_rub is not None else item.card_price_rub
        price_kind = "regular" if item.price_rub is not None else ("club" if item.card_price_rub is not None else None)
        batch.append(
            MarketOffer(
                source="petrovich",
                product_id=item.product_id,
                variant_id=item.mpn or "",
                title=title,
                brand=item.brand or "",
                price_rub=decision.rank_price_rub,
                price_native=price_native,
                price_kind=price_kind,
                rating=item.rating,
                rating_count=item.review_count,
                in_stock=item.in_stock,
                url=item.url or "",
                image_url=item.image or "",
            )
        )
        if decision.note:
            batch.warnings.append(decision.note)
    return batch


async def _search_vseinstrumenti(query: str, limit: int) -> list[MarketOffer]:
    """Adapt ``vseinstrumenti_search`` results (CDP tier; DIY/tools/hardware)."""
    server = _host().SOURCES["vseinstrumenti"]
    response = await server.vseinstrumenti_search(query=query)
    begin_normalization()
    offers: list[MarketOffer] = []
    for item in (getattr(response, "items", None) or [])[:limit]:
        everyday = _as_price(item.price_rub)
        offers.append(
            MarketOffer(
                source="vseinstrumenti",
                product_id=str(item.product_id or ""),
                title=item.title or "",
                brand="",
                seller="",
                price_rub=everyday,
                rating=item.rating,
                rating_count=item.review_count,
                in_stock=item.is_available,
                url=item.url or "",
                image_url=getattr(item, "image_url", "") or "",
            )
        )
    return OfferBatch(offers, response)


async def _search_goldapple(query: str, limit: int) -> list[MarketOffer]:
    """Adapt ``goldapple_search`` results (CDP tier; beauty/cosmetics, loyalty separated)."""
    server = _host().SOURCES["goldapple"]
    response = await server.goldapple_search(query=query, limit=min(limit, 10))
    begin_normalization()
    offers: list[MarketOffer] = []
    notes: list[str] = []
    for item in (getattr(response, "items", None) or [])[:limit]:
        pid = str(item.item_id or "")
        everyday = _as_price(item.price_rub)
        loyalty = _as_price(getattr(item, "card_price_rub", None))
        decision = decide_conditional_price("goldapple", pid, everyday, loyalty, "loyalty")
        if decision.note:
            notes.append(decision.note)
        title = item.title or ""
        vol = getattr(item, "volume_or_shade", None) or ""
        if vol and vol.casefold() not in title.casefold():
            title = f"{title} ({vol})" if title else vol
        offers.append(
            MarketOffer(
                source="goldapple",
                product_id=pid,
                title=title,
                brand=item.brand or "",
                seller="",
                price_rub=decision.rank_price_rub,
                price_native=loyalty if (decision.rank_price_rub is None and loyalty is not None) else None,
                price_kind="loyalty" if (decision.rank_price_rub is None and loyalty is not None) else None,
                rating=item.rating,
                rating_count=item.review_count,
                in_stock=item.in_stock,
                url=item.url or "",
                image_url=getattr(item, "image_url", "") or "",
            )
        )
    batch = OfferBatch(offers, response)
    batch.warnings.extend(notes)
    return batch


async def _search_domlenta(query: str, limit: int) -> list[MarketOffer]:
    """Adapt ``domlenta_search`` results (DIY; club/pro prices separated, non-piece units labeled)."""
    server = _host().SOURCES["domlenta"]
    response = await server.domlenta_search(query=query, page=1, limit=min(max(limit, 1), 48))
    begin_normalization()
    batch = OfferBatch([], response)
    for item in (getattr(response, "items", None) or [])[:limit]:
        pid = str(item.product_id or "")
        everyday = _as_price(item.price_rub)
        club = _as_price(getattr(item, "club_price_rub", None))
        decision = decide_conditional_price("domlenta", pid, everyday, club, "loyalty")
        price_unit = getattr(item, "price_unit", "")
        # KGM/LTR are already rates, not the price of the pack named in the title. No sale step is reported.
        rate_unit = {"кг": "kg", "л": "l"}.get(price_unit)
        batch.append(
            MarketOffer(
                source="domlenta",
                product_id=pid,
                title=_title_with_diy_unit(item.title, price_unit),
                brand=item.brand or "",
                seller="ДОМ Лента",
                price_rub=decision.rank_price_rub,
                unit_price_unit=rate_unit,
                unit_price_rub=decision.rank_price_rub if rate_unit else None,
                sale_terms=SaleTerms(basis="weight_step" if rate_unit else "pack"),
                price_native=everyday if everyday is not None else club,
                price_kind="regular" if everyday is not None else ("loyalty" if club is not None else None),
                rating=None,
                rating_count=None,
                in_stock=item.in_stock,
                url=item.url or "",
                image_url=getattr(item, "image", "") or "",
            )
        )
        if decision.note:
            batch.warnings.append(decision.note)
    return batch


async def _search_baucenter(query: str, limit: int) -> list[MarketOffer]:
    """Adapt ``baucenter_search`` results (DIY; club prices separated, non-piece units labeled)."""
    server = _host().SOURCES["baucenter"]
    response = await server.baucenter_search(query=query, page=1, limit=min(max(limit, 1), 36))
    begin_normalization()
    batch = OfferBatch([], response)
    for item in (getattr(response, "items", None) or [])[:limit]:
        pid = str(item.product_id or "")
        everyday = _as_price(item.price_rub)
        club = _as_price(getattr(item, "club_price_rub", None))
        decision = decide_conditional_price("baucenter", pid, everyday, club, "loyalty")
        batch.append(
            MarketOffer(
                source="baucenter",
                product_id=pid,
                title=_title_with_diy_unit(item.title, getattr(item, "price_unit", "")),
                brand=item.brand or "",
                seller="Бауцентр",
                price_rub=decision.rank_price_rub,
                price_native=everyday if everyday is not None else club,
                price_kind="regular" if everyday is not None else ("loyalty" if club is not None else None),
                rating=item.rating,
                rating_count=item.review_count,
                in_stock=item.in_stock,
                url=item.url or "",
                image_url=getattr(item, "image", "") or "",
            )
        )
        if decision.note:
            batch.warnings.append(decision.note)
    return batch


async def _search_maxidom(query: str, limit: int) -> list[MarketOffer]:
    """Adapt ``maxidom_search`` results (DIY; Maxidom card discounts separated, non-piece units labeled)."""
    server = _host().SOURCES["maxidom"]
    response = await server.maxidom_search(query=query, page=1, limit=min(max(limit, 1), 30))
    begin_normalization()
    batch = OfferBatch([], response)
    for item in (getattr(response, "items", None) or [])[:limit]:
        pid = str(item.product_id or "")
        everyday = _as_price(item.price_rub)
        club = _as_price(getattr(item, "club_price_rub", None))
        decision = decide_conditional_price("maxidom", pid, everyday, club, "card")
        batch.append(
            MarketOffer(
                source="maxidom",
                product_id=pid,
                title=_title_with_diy_unit(item.title, getattr(item, "price_unit", "")),
                brand="",
                seller="Максидом",
                price_rub=decision.rank_price_rub,
                price_native=everyday if everyday is not None else club,
                price_kind="regular" if everyday is not None else ("card" if club is not None else None),
                rating=None,
                rating_count=None,
                in_stock=item.in_stock,
                url=item.url or "",
                image_url=getattr(item, "image", "") or "",
            )
        )
        if decision.note:
            batch.warnings.append(decision.note)
    return batch


async def _search_lemanapro(query: str, limit: int) -> list[MarketOffer]:
    """Adapt ``lemanapro_search`` results (CDP DIY; Pro/club prices separated, non-piece units labeled)."""
    server = _host().SOURCES["lemanapro"]
    response = await server.lemanapro_search(query=query, page=1, limit=min(max(limit, 1), 48))
    begin_normalization()
    batch = OfferBatch([], response)
    for item in (getattr(response, "items", None) or [])[:limit]:
        pid = str(item.product_id or "")
        everyday = _as_price(item.price_rub)
        club = _as_price(getattr(item, "club_price_rub", None))
        decision = decide_conditional_price("lemanapro", pid, everyday, club, "loyalty")
        batch.append(
            MarketOffer(
                source="lemanapro",
                product_id=pid,
                title=_title_with_diy_unit(item.title, getattr(item, "price_unit", "")),
                brand=item.brand or "",
                seller="Лемана ПРО",
                price_rub=decision.rank_price_rub,
                price_native=everyday if everyday is not None else club,
                price_kind="regular" if everyday is not None else ("loyalty" if club is not None else None),
                rating=item.rating,
                rating_count=item.review_count,
                in_stock=item.in_stock,
                url=item.url or "",
                image_url=getattr(item, "image", "") or "",
            )
        )
        if decision.note:
            batch.warnings.append(decision.note)
    return batch


VERTICAL_SEARCH_IMPLS: dict[str, SearchAdapter] = {
    "uteka": _search_uteka,
    "zdravcity": _search_zdravcity,
    "eapteka": _search_eapteka,
    "apteka": _search_apteka,
    "chitaigorod": _search_chitaigorod,
    "petrovich": _search_petrovich,
    "vseinstrumenti": _search_vseinstrumenti,
    "goldapple": _search_goldapple,
    "domlenta": _search_domlenta,
    "baucenter": _search_baucenter,
    "maxidom": _search_maxidom,
    "lemanapro": _search_lemanapro,
}
