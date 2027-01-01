"""Grocery and express-delivery search adapters for compare_connector."""

# START_MODULE_CONTRACT
# PURPOSE: Adapt the 12 grocery and express-delivery connectors' native search tools into MarketOffer batches.
# SCOPE: Per-source _search_* adapters for VkusVill, Globus, Magnit, Lenta, Auchan, Metro, Pyaterochka, Perekrestok, AV, Dixy, Lavka and Yandex Eda Retail.
# REQUIREMENTS: R-COMPARE-CONDITIONAL-PRICE; R-NO-FABRICATION; R-COMPARE-PRICE-CONTEXT; R-COMPARE-BASKET; R-GROCERY-LOCATION; R-OFFER-FRESHNESS.verification; R-TRACING.stages.
# DEPENDS: compare_connector.adapt, adapters (_host), decide, grocery_location (verified rows and keys), identity, models_output.
# LINKS: M-ADAPTERS-GROCERY; M-COMPARE; M-COMPARE-GROCERY-LOCATION; M-COMPARE-ISOLATION; M-COMPARE-DECIDE; M-VKUSVILL; M-GLOBUS; M-MAGNIT; M-LENTA; M-AUCHAN; M-METRO; M-PYATEROCHKA; M-PEREKRESTOK; M-AV; M-DIXY; M-LAVKA; M-YANDEX-EDA.
#        R-AUCHAN-CONNECTOR.prices; R-COMPARE-BASKET.lines; R-COMPARE-UNIT-PRICE.offer-fields.
# KEYWORDS: range endpoints, conflicting labels, package_display.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _sale_terms: Keep rejected pack evidence, weight steps and conditional online tiers separate.
# _search_vkusvill/_search_globus/_search_magnit/_search_lenta/_search_auchan/_search_metro: Grocery search adapters.
# _search_pyaterochka/_search_perekrestok/_search_av/_search_dixy/_search_lavka/_search_yandex_eda: Grocery search adapters.
# GROCERY_SEARCH_IMPLS: Canonical grocery source-name -> adapter dispatch table merged into adapters._SEARCH_IMPLS.
# END_MODULE_MAP

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from compare_connector import adapters as _adapters
from compare_connector.adapt import _as_price
from compare_connector.decide import decide_conditional_price
from compare_connector.grocery_location import located_search
from compare_connector.identity import ProductIdentity, normalize_gtin
from compare_connector.models_output import MarketOffer, SaleTerms
from compare_connector.shopping import retain_terms

SearchAdapter = Callable[[str, int], Awaitable[list[MarketOffer]]]


def _sale_terms(item: Any, source: str) -> SaleTerms:
    """Separate sale, price and stock units. An unreported sale step stays unknown."""
    unit = getattr(item, "price_unit", "")
    category = getattr(item, "category", None) or ""
    available = getattr(item, "stock_qty", None)
    if source in ("magnit", "lenta"):
        available = getattr(item, "quantity", None)
    elif source == "yandex_eda":
        available = getattr(item, "in_stock", None)
    elif source == "globus":
        available = getattr(item, "stock_max", None)
    elif source == "lavka":
        available = getattr(item, "max_order_qty", None)

    if source == "auchan" and unit == "per_kg":
        step = getattr(item, "basket_step", None)
        return SaleTerms(basis="weight_step", step_kg=step, available=available, stock_step=step, category=category)
    if source == "metro" and unit == "per_pack":
        step = getattr(item, "pack_size", None)
        return SaleTerms(basis="weighed_pack", step_kg=step, available=available, stock_step=step)
    if (
        getattr(item, "is_weighted", False)
        or getattr(item, "package_type", None) == "weight"
        or unit in ("per_kg", "per_100g", "кг", "100 г", "л")
    ):
        if source in ("magnit", "lenta") and getattr(item, "weight_g", None):
            # Magnit reports grams on hand; Lenta and Eda report counts of sale units.
            return SaleTerms(
                basis="weighed_pack",
                step_kg=item.weight_g / 1000,
                available=available,
                stock_step=item.weight_g if source == "magnit" else 1,
            )
        if source == "yandex_eda" and getattr(item, "pack_amount", None) and item.pack_unit in ("g", "kg"):
            step = item.pack_amount / 1000 if item.pack_unit == "g" else item.pack_amount
            return SaleTerms(basis="weighed_pack", step_kg=step, available=available)
        return SaleTerms(basis="weight_step")

    tiers: tuple[tuple[float, float], ...] = ()
    if source == "metro" and unit == "per_item" and getattr(item, "is_promo", None) is False:
        # The summary can be an offline store price. Only explicit online per-item levels are comparable.
        tiers = tuple(
            (t.min_qty, t.price_rub)
            for t in getattr(item, "wholesale_tiers", ())
            if t.channel == "online" and t.price_unit == "per_item"
        )
    return SaleTerms(
        weight_g=getattr(item, "weight_g", None),
        volume_ml=getattr(item, "volume_ml", None),
        ambiguous_pack=source == "auchan" and getattr(item, "ambiguous_pack", False),
        available=available,
        category=category,
        online_tiers=tiers,
    )


async def _search_vkusvill(query: str, limit: int) -> list[MarketOffer]:
    """Adapt ``vkusvill_search`` results (everyday single-unit price ranks; preserves per-unit/weight context)."""
    server = _adapters._host().SOURCES["vkusvill"]
    batch, rows = await located_search("vkusvill", server.vkusvill_search, limit, query=query, page=1, limit=limit)
    for item, store_key in rows:
        pid = item.slug or item.product_id
        title = item.title
        if item.price_unit in ("кг", "100 г", "л"):
            low = title.lower()
            if (
                f"/{item.price_unit}" not in low
                and f"({item.price_unit})" not in low
                and f"за {item.price_unit}" not in low
            ):
                title = f"{title} (за {item.price_unit})" if title else f"(за {item.price_unit})"
        elif item.weight_text and item.weight_text.lower() not in title.lower():
            title = f"{title}, {item.weight_text}" if title else item.weight_text
        cond_price = item.card_price_rub if item.card_price_rub is not None else item.wholesale_price_rub
        cond_kind = "card" if item.card_price_rub is not None else "wholesale"
        decision = decide_conditional_price("vkusvill", pid, item.price_rub, cond_price, cond_kind)
        batch.append(
            MarketOffer(
                source="vkusvill",
                store_key=store_key,
                sale_terms=_sale_terms(item, "vkusvill"),
                product_id=pid,
                title=title,
                brand="ВкусВилл",
                seller="ВкусВилл",
                price_rub=decision.rank_price_rub,
                price_native=item.price_rub if item.price_rub is not None else cond_price,
                price_kind="regular" if item.price_rub is not None else (cond_kind if cond_price is not None else None),
                rating=item.rating,
                rating_count=None,
                in_stock=item.in_stock,
                url=item.url,
                image_url=item.image,
            )
        )
        retain_terms(batch[-1], item)
        if decision.note:
            batch.warnings.append(decision.note)
    return batch


async def _search_globus(query: str, limit: int) -> list[MarketOffer]:
    """Adapt ``globus_search`` results (everyday price ranks; Мой Глобус card price stays conditional)."""
    server = _adapters._host().SOURCES["globus"]
    batch, rows = await located_search(
        "globus", server.globus_search, limit, query=query, page=1, limit=min(max(limit, 1), 40)
    )
    for item, store_key in rows:
        decision = decide_conditional_price("globus", item.product_id, item.price_rub, item.card_price_rub, "card")
        title = item.title or ""
        if item.package_type == "weight" and item.price_unit and item.price_unit not in title:
            title = f"{title} ({item.price_unit})".strip()
        batch.append(
            MarketOffer(
                source="globus",
                store_key=store_key,
                sale_terms=_sale_terms(item, "globus"),
                product_id=item.product_id,
                identity=ProductIdentity(gtin=normalize_gtin(getattr(item, "ean", None))),
                title=title,
                brand="",
                seller="Глобус",
                price_rub=decision.rank_price_rub,
                price_native=item.price_rub if item.price_rub is not None else item.card_price_rub,
                price_kind="regular"
                if item.price_rub is not None
                else ("card" if item.card_price_rub is not None else None),
                rating=None,
                rating_count=None,
                in_stock=item.in_stock,
                url=item.url or "",
                image_url=item.image_url or "",
            )
        )
        retain_terms(batch[-1], item)
        if decision.note:
            batch.warnings.append(decision.note)
    return batch


async def _search_magnit(query: str, limit: int) -> list[MarketOffer]:
    """Adapt ``magnit_search`` results (everyday price_rub ranks; 'По карте' stays conditional)."""
    server = _adapters._host().SOURCES["magnit"]
    batch, rows = await located_search("magnit", server.magnit_search, limit, query=query, offset=0, limit=limit)
    for item, store_key in rows:
        decision = decide_conditional_price("magnit", item.product_id, item.price_rub, item.card_price_rub, "card")
        title = item.title or ""
        if item.is_weighted and item.unit and item.unit.lower() not in title.lower():
            title = f"{title} (за {item.unit})"
        batch.append(
            MarketOffer(
                source="magnit",
                store_key=store_key,
                sale_terms=_sale_terms(item, "magnit"),
                product_id=item.product_id,
                title=title,
                brand="",
                seller="Магнит",
                price_rub=decision.rank_price_rub,
                price_native=item.price_rub if item.price_rub is not None else item.card_price_rub,
                price_kind="regular"
                if item.price_rub is not None
                else ("card" if item.card_price_rub is not None else None),
                rating=item.rating,
                rating_count=item.rating_count,
                in_stock=item.in_stock,
                url=item.url,
                image_url=item.image,
            )
        )
        retain_terms(batch[-1], item)
        if decision.note:
            batch.warnings.append(decision.note)
    return batch


async def _search_lenta(query: str, limit: int) -> list[MarketOffer]:
    """Adapt ``lenta_search`` results (regular price_rub ranks; 'Карта №1' stays conditional)."""
    server = _adapters._host().SOURCES["lenta"]
    batch, rows = await located_search("lenta", server.lenta_search, limit, query=query, offset=0, limit=limit)
    for item, store_key in rows:
        decision = decide_conditional_price("lenta", item.product_id, item.price_rub, item.card_price_rub, "card")
        title = item.title or ""
        if item.is_weighted and item.unit and item.unit.lower() not in title.lower():
            title = f"{title} (за {item.unit})"
        batch.append(
            MarketOffer(
                source="lenta",
                store_key=store_key,
                sale_terms=_sale_terms(item, "lenta"),
                product_id=item.product_id,
                title=title,
                brand="",
                seller="Лента",
                price_rub=decision.rank_price_rub,
                price_native=item.price_rub if item.price_rub is not None else item.card_price_rub,
                price_kind="regular"
                if item.price_rub is not None
                else ("card" if item.card_price_rub is not None else None),
                rating=item.rating,
                rating_count=item.rating_count,
                in_stock=item.in_stock,
                url=item.url,
                image_url=item.image,
            )
        )
        retain_terms(batch[-1], item)
        if decision.note:
            batch.warnings.append(decision.note)
    return batch


async def _search_auchan(query: str, limit: int) -> list[MarketOffer]:
    """Adapt ``auchan_search`` results keeping «Карта АШАН» and per-100g deli quotes honest."""
    server = _adapters._host().SOURCES["auchan"]
    batch, rows = await located_search("auchan", server.auchan_search, limit, query=query, limit=limit)
    for item, store_key in rows:
        pid = item.code or item.product_id or item.offer_id
        title = item.title or ""
        if item.price_unit == "per_kg" and "кг" not in title.lower():
            title = f"{title} (за 1 кг)"
        elif item.price_unit == "per_100g" and "100" not in title.lower():
            title = f"{title} (за 100 г)"
        everyday = _as_price(item.price_rub)
        card = _as_price(item.card_price_rub)
        decision = decide_conditional_price("auchan", pid, everyday, card, "card")
        batch.append(
            MarketOffer(
                source="auchan",
                store_key=store_key,
                sale_terms=_sale_terms(item, "auchan"),
                product_id=pid,
                title=title,
                brand=item.brand or "",
                seller="",
                price_rub=decision.rank_price_rub,
                price_native=everyday if everyday is not None else card,
                price_kind="regular" if everyday is not None else ("card" if card is not None else None),
                rating=item.rating,
                rating_count=item.review_count,
                in_stock=item.in_stock,
                url=item.url or "",
                image_url=item.image or "",
            )
        )
        retain_terms(batch[-1], item)
        if decision.note:
            batch.warnings.append(decision.note)
    return batch


async def _search_metro(query: str, limit: int) -> list[MarketOffer]:
    """Adapt ``metro_search`` results ranking strictly single-unit online price_rub."""
    server = _adapters._host().SOURCES["metro"]
    batch, rows = await located_search("metro", server.metro_search, limit, query=query, page=1, limit=limit)
    for item, store_key in rows:
        pid = item.slug or item.article or item.product_id
        title = item.title or ""
        title_low = title.lower()
        if item.price_unit == "per_kg" and "кг" not in title_low:
            title = f"{title} (за 1 кг)"
        elif item.price_unit == "per_pack" and item.weight_g and "г" not in title_low and "кг" not in title_low:
            title = f"{title} (~{item.weight_g} г)"
        price = _as_price(item.price_rub)
        batch.append(
            MarketOffer(
                source="metro",
                store_key=store_key,
                sale_terms=_sale_terms(item, "metro"),
                product_id=pid,
                title=title,
                brand=item.brand or "",
                seller="",
                price_rub=price,
                price_native=price,
                price_kind="regular" if price is not None else None,
                rating=item.rating,
                rating_count=None,
                in_stock=item.in_stock,
                url=item.url or "",
                image_url=item.image or "",
            )
        )
        retain_terms(batch[-1], item)
    return batch


async def _search_pyaterochka(query: str, limit: int) -> list[MarketOffer]:
    """Adapt ``pyaterochka_search`` results (everyday price_rub ranks; Х5 Клуб/multi-buy stays conditional)."""
    server = _adapters._host().SOURCES["pyaterochka"]
    batch, rows = await located_search(
        "pyaterochka", server.pyaterochka_search, limit, query=query, limit=min(max(limit, 1), 50)
    )
    for item, store_key in rows:
        decision = decide_conditional_price(
            "pyaterochka", str(item.product_id or ""), item.price_rub, item.card_price_rub, "card"
        )
        title = item.title or ""
        title_low = title.lower()
        if item.is_weighted and item.unit and item.unit.lower() not in title_low:
            title = f"{title} (за {item.unit})"
        elif not item.is_weighted and item.package_text and item.package_text.lower() not in title_low:
            title = f"{title} ({item.package_text})"
        batch.append(
            MarketOffer(
                source="pyaterochka",
                store_key=store_key,
                sale_terms=_sale_terms(item, "pyaterochka"),
                product_id=str(item.product_id or ""),
                title=title,
                brand="",
                seller="Пятёрочка",
                price_rub=decision.rank_price_rub,
                price_native=item.price_rub if item.price_rub is not None else item.card_price_rub,
                price_kind="regular"
                if item.price_rub is not None
                else ("card" if item.card_price_rub is not None else None),
                rating=item.rating,
                rating_count=item.review_count,
                in_stock=item.is_available,
                url=item.url or "",
                image_url=item.image_url or "",
            )
        )
        retain_terms(batch[-1], item)
        if decision.note:
            batch.warnings.append(decision.note)
    return batch


async def _search_perekrestok(query: str, limit: int) -> list[MarketOffer]:
    """Adapt ``perekrestok_search`` results (everyday price_rub ranks; Х5 Клуб/multi-buy stays conditional)."""
    server = _adapters._host().SOURCES["perekrestok"]
    batch, rows = await located_search(
        "perekrestok",
        server.perekrestok_search,
        limit,
        query=query,
        page=1,
        limit=min(max(limit, 1), 48),
        sort="relevance",
    )
    for item, store_key in rows:
        decision = decide_conditional_price(
            "perekrestok", str(item.product_id or ""), item.price_rub, item.card_price_rub, "card"
        )
        title = item.title or ""
        title_low = title.lower()
        if item.is_weighted and item.unit and item.unit.lower() not in title_low:
            title = f"{title} (за {item.unit})"
        elif not item.is_weighted and item.package_text and item.package_text.lower() not in title_low:
            title = f"{title} ({item.package_text})"
        batch.append(
            MarketOffer(
                source="perekrestok",
                store_key=store_key,
                sale_terms=_sale_terms(item, "perekrestok"),
                product_id=str(item.product_id or ""),
                title=title,
                brand="",
                seller="Перекрёсток",
                price_rub=decision.rank_price_rub,
                price_native=item.price_rub if item.price_rub is not None else item.card_price_rub,
                price_kind="regular"
                if item.price_rub is not None
                else ("card" if item.card_price_rub is not None else None),
                rating=item.rating,
                rating_count=item.rating_count,
                in_stock=item.is_available,
                url=item.url or "",
                image_url=item.image_url or "",
            )
        )
        retain_terms(batch[-1], item)
        if decision.note:
            batch.warnings.append(decision.note)
    return batch


async def _search_av(query: str, limit: int) -> list[MarketOffer]:
    """Adapt ``av_search`` results (CDP tier; grocery, Vkusomania loyalty separated)."""
    server = _adapters._host().SOURCES["av"]
    batch, rows = await located_search("av", server.av_search, limit, query=query, page=1, sort="popular")
    for item, store_key in rows:
        pid = str(item.product_id or "")
        everyday = _as_price(item.price_rub)
        card_price = _as_price(getattr(item, "card_price_rub", None))
        decision = decide_conditional_price("av", pid, everyday, card_price, "card")
        title = item.title or ""
        pkg = (getattr(item, "package_text", None) or "").strip()
        if pkg and pkg.casefold() not in title.casefold():
            title = f"{title} ({pkg})" if title else pkg
        batch.append(
            MarketOffer(
                source="av",
                store_key=store_key,
                sale_terms=_sale_terms(item, "av"),
                product_id=pid,
                title=title,
                brand="",
                seller="",
                price_rub=decision.rank_price_rub,
                price_native=everyday if everyday is not None else card_price,
                price_kind="regular" if everyday is not None else ("card" if card_price is not None else None),
                rating=item.rating,
                rating_count=item.review_count,
                in_stock=item.is_available,
                url=item.url or "",
                image_url=getattr(item, "image_url", None) or "",
            )
        )
        retain_terms(batch[-1], item)
        if decision.note:
            batch.warnings.append(decision.note)
    return batch


async def _search_dixy(query: str, limit: int) -> list[MarketOffer]:
    """Adapt ``dixy_search`` results (CDP tier; grocery, Klub Druzey Dixy card separated)."""
    server = _adapters._host().SOURCES["dixy"]
    batch, rows = await located_search("dixy", server.dixy_search, limit, query=query, page=1, limit=min(limit, 60))
    for item, store_key in rows:
        pid = str(item.product_id or "")
        everyday = _as_price(item.price_rub)
        card_price = _as_price(getattr(item, "card_price_rub", None))
        decision = decide_conditional_price("dixy", pid, everyday, card_price, "card")
        title = item.title or ""
        unit_low = (getattr(item, "unit", None) or "").strip().lower()
        if getattr(item, "is_weighted", None) is True and unit_low in {"кг", "kg", "1 кг", "1 kg"}:
            if "кг" not in title.casefold() and "kg" not in title.casefold():
                title = f"{title} (1 кг)" if title else "1 кг"
        else:
            wt = (getattr(item, "weight_text", None) or "").strip()
            if wt and wt.casefold() not in title.casefold():
                title = f"{title} ({wt})" if title else wt
        batch.append(
            MarketOffer(
                source="dixy",
                store_key=store_key,
                sale_terms=_sale_terms(item, "dixy"),
                product_id=pid,
                title=title,
                brand=getattr(item, "brand", None) or "",
                seller="",
                price_rub=decision.rank_price_rub,
                price_native=everyday if everyday is not None else card_price,
                price_kind="regular" if everyday is not None else ("card" if card_price is not None else None),
                rating=item.rating,
                rating_count=None,
                in_stock=item.is_available,
                url=item.url or "",
                image_url=getattr(item, "image_url", None) or "",
            )
        )
        retain_terms(batch[-1], item)
        if decision.note:
            batch.warnings.append(decision.note)
    return batch


async def _search_lavka(query: str, limit: int) -> list[MarketOffer]:
    """Adapt ``lavka_search`` results separating everyday RUB from first-order/Plus prices."""
    server = _adapters._host().SOURCES["lavka"]
    batch, rows = await located_search("lavka", server.lavka_search, limit, query=query, limit=min(max(limit, 1), 40))
    for item, store_key in rows:
        pid = str(item.slug or item.product_id or "")
        everyday = _as_price(item.price_rub)
        plus_p = _as_price(getattr(item, "plus_price_rub", None))
        first_p = _as_price(getattr(item, "first_order_price_rub", None))
        cond_price = plus_p if plus_p is not None else first_p
        cond_kind = "subscription" if plus_p is not None else ("first_order" if first_p is not None else "")
        decision = decide_conditional_price("lavka", pid, everyday, cond_price, cond_kind or "subscription")
        title = item.title or ""
        if item.weight_text and item.weight_text.lower() not in title.lower():
            title = f"{title} ({item.weight_text})" if title else item.weight_text
        batch.append(
            MarketOffer(
                source="lavka",
                store_key=store_key,
                sale_terms=_sale_terms(item, "lavka"),
                product_id=pid,
                title=title,
                brand="",
                seller="Яндекс Лавка",
                price_rub=decision.rank_price_rub,
                price_native=everyday if everyday is not None else cond_price,
                price_kind="regular" if everyday is not None else (cond_kind or None),
                price_with_subscription_rub=plus_p,
                rating=None,
                rating_count=None,
                in_stock=item.is_available,
                url=item.url or "",
                image_url=item.image_url or "",
            )
        )
        retain_terms(batch[-1], item)
        if decision.note:
            batch.warnings.append(decision.note)
    return batch


async def _search_yandex_eda(query: str, limit: int) -> list[MarketOffer]:
    """Adapt ``yandex_eda_search`` retail grocery results separating everyday RUB from Plus/Pay prices."""
    server = _adapters._host().SOURCES["yandex_eda"]
    batch, rows = await located_search(
        "yandex_eda", server.yandex_eda_search, limit, query=query, limit=min(max(limit, 1), 40)
    )
    for item, store_key in rows:
        pid = str(item.card_handle or item.product_id or "")
        everyday = _as_price(item.price_rub)
        plus_p = _as_price(getattr(item, "plus_price_rub", None))
        decision = decide_conditional_price("yandex_eda", pid, everyday, plus_p, "subscription")
        title = item.title or ""
        if item.weight_text and item.weight_text.lower() not in title.lower():
            title = f"{title} ({item.weight_text})" if title else item.weight_text
        batch.append(
            MarketOffer(
                source="yandex_eda",
                store_key=store_key,
                sale_terms=_sale_terms(item, "yandex_eda"),
                product_id=pid,
                title=title,
                brand="",
                seller=item.store_title or "",
                price_rub=decision.rank_price_rub,
                price_native=everyday if everyday is not None else plus_p,
                price_kind="regular" if everyday is not None else ("subscription" if plus_p is not None else None),
                price_with_subscription_rub=plus_p,
                rating=None,
                rating_count=None,
                in_stock=item.is_available,
                url=item.url or "",
                image_url=item.image_url or "",
            )
        )
        retain_terms(batch[-1], item)
        if decision.note:
            batch.warnings.append(decision.note)
    return batch


GROCERY_SEARCH_IMPLS: dict[str, SearchAdapter] = {
    "vkusvill": _search_vkusvill,
    "globus": _search_globus,
    "magnit": _search_magnit,
    "lenta": _search_lenta,
    "auchan": _search_auchan,
    "metro": _search_metro,
    "pyaterochka": _search_pyaterochka,
    "perekrestok": _search_perekrestok,
    "av": _search_av,
    "dixy": _search_dixy,
    "lavka": _search_lavka,
    "yandex_eda": _search_yandex_eda,
}
