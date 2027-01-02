"""Digital goods and C2C gaming search adapters merged into compare_connector.adapters."""

# START_MODULE_CONTRACT
# PURPOSE: Adapt the 5 digital-goods and C2C gaming connectors' native search tools into MarketOffer batches.
# SCOPE: Per-source _search_* adapters preserving delivery-type trap tags (offline_activation, shared_account, rental) and strict RUB currency discipline.
# DEPENDS: compare_connector.adapt, compare_connector.models_output, host module via compare_connector.adapters._host; compare_connector.isolation.
# LINKS: M-COMPARE-ADAPTERS-DIGITAL; M-COMPARE; R-COMPARE-CONDITIONAL-PRICE; R-NO-FABRICATION; R-NO-PERSONAL-DATA; M-COMPARE-ISOLATION; R-TRACING.stages.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _is_rental: Carry explicit access terms independently of a potentially translated title.
# _tag_digital_title: Append delivery-trap tags (offline_activation, shared_account, rental) when not already present.
# _search_plati/_search_ggsel/_search_wmcentre: Digiseller digital goods adapters.
# _search_funpay/_search_playerok: C2C gaming exchange/marketplace adapters.
# DIGITAL_SEARCH_IMPLS: Source-name -> adapter mapping merged into _SEARCH_IMPLS.
# END_MODULE_MAP

from __future__ import annotations

from collections.abc import Awaitable, Callable

from compare_connector.adapt import OfferBatch, _as_price
from compare_connector.adapters import _host
from compare_connector.isolation import begin_normalization
from compare_connector.models_output import MarketOffer

SearchAdapter = Callable[[str, int], Awaitable[list[MarketOffer]]]

_DIGITAL_TRAP_LABELS: dict[str, str] = {
    "offline_activation": "оффлайн-активация",
    "shared_account": "общий аккаунт",
    "rental": "аренда",
}


def _is_rental(delivery_type: str | None) -> bool:
    return (delivery_type or "").strip().casefold() in ("rental", "аренда")


def _tag_digital_title(title: str, delivery_type: str | None) -> str:
    """Keep offline-activation/shared-account/rental trap labels explicit in comparison titles."""
    base = (title or "").strip()
    tag = _DIGITAL_TRAP_LABELS.get((delivery_type or "").strip().lower())
    low = base.lower()
    if not tag or tag.split()[0] in low or "offline" in low or "rent" in low:
        return base
    return f"{base} [{tag}]" if base else f"[{tag}]"


async def _search_plati(query: str, limit: int) -> list[MarketOffer]:
    """Adapt ``plati_search`` results (Digiseller JSON API; RUB only, delivery traps tagged)."""
    server = _host().SOURCES["plati"]
    response = await server.plati_search(query=query, page=1, limit=limit, currency="RUB")
    begin_normalization()
    offers = [
        MarketOffer(
            source="plati",
            is_rental=_is_rental(it.delivery_type),
            product_id=it.product_id,
            title=_tag_digital_title(it.title, it.delivery_type),
            brand="",
            seller=it.seller_name or "",
            price_rub=_as_price(it.price_rub),
            price_native=_as_price(it.price_native),
            currency=(getattr(it, "currency", None) or "RUB").lower(),
            in_stock=it.in_stock,
            url=it.url or "",
            image_url=it.image or "",
        )
        for it in (getattr(response, "items", None) or [])[:limit]
    ]
    return OfferBatch(offers, response)


async def _search_ggsel(query: str, limit: int) -> list[MarketOffer]:
    """Adapt ``ggsel_search`` results (GGSel JSON API; RUB only, delivery traps tagged)."""
    server = _host().SOURCES["ggsel"]
    response = await server.ggsel_search(query=query, limit=limit, currency="RUB")
    begin_normalization()
    offers = [
        MarketOffer(
            source="ggsel",
            is_rental=_is_rental(it.delivery_type),
            product_id=it.product_id,
            title=_tag_digital_title(it.title, it.delivery_type),
            brand="",
            seller="",
            price_rub=_as_price(it.price_rub),
            price_native=_as_price(it.price_native),
            currency=(getattr(it, "currency", None) or "RUB").lower(),
            in_stock=it.in_stock,
            url=it.url or "",
            image_url=it.image or "",
        )
        for it in (getattr(response, "items", None) or [])[:limit]
    ]
    return OfferBatch(offers, response)


async def _search_wmcentre(query: str, limit: int) -> list[MarketOffer]:
    """Adapt ``wmcentre_search`` results (WMCentre SSR HTML; RUB only, delivery traps tagged)."""
    server = _host().SOURCES["wmcentre"]
    response = await server.wmcentre_search(query=query, page=1, limit=limit)
    begin_normalization()
    offers = [
        MarketOffer(
            source="wmcentre",
            is_rental=_is_rental(it.delivery_type),
            product_id=it.product_id,
            title=_tag_digital_title(it.title, it.delivery_type),
            brand="",
            seller=it.seller_name or "",
            price_rub=_as_price(it.price_rub),
            price_native=_as_price(it.price_native),
            currency=(getattr(it, "currency", None) or "RUB").lower(),
            in_stock=it.in_stock,
            url=it.url or "",
            image_url=it.image or "",
        )
        for it in (getattr(response, "items", None) or [])[:limit]
    ]
    return OfferBatch(offers, response)


async def _search_funpay(query: str, limit: int) -> list[MarketOffer]:
    """Adapt ``funpay_search`` results (C2C gaming exchange; RUB only, zero seller PII)."""
    server = _host().SOURCES["funpay"]
    response = await server.funpay_search(query=query, limit=min(max(limit, 1), 50))
    begin_normalization()
    offers: list[MarketOffer] = []
    for it in (getattr(response, "items", None) or [])[:limit]:
        title = _tag_digital_title(it.title, it.delivery_type)
        unit = getattr(it, "unit_label", None) or ""
        if unit and unit.casefold() not in title.casefold():
            title = f"{title} ({unit})" if title else unit
        offers.append(
            MarketOffer(
                source="funpay",
                is_rental=_is_rental(it.delivery_type),
                product_id=str(it.offer_id or ""),
                title=title,
                brand=it.game or "",
                seller="",
                price_rub=_as_price(it.price_rub),
                price_native=_as_price(it.price_native),
                currency=(it.currency or "RUB").lower() if getattr(it, "currency", None) else "rub",
                rating=it.seller_rating,
                rating_count=it.seller_review_count,
                in_stock=it.in_stock,
                url=it.url or "",
                image_url="",
            )
        )
    return OfferBatch(offers, response)


async def _search_playerok(query: str, limit: int) -> list[MarketOffer]:
    """Adapt ``playerok_search`` results (C2C gaming marketplace; RUB only, zero seller PII)."""
    server = _host().SOURCES["playerok"]
    response = await server.playerok_search(query=query, limit=min(max(limit, 1), 50))
    begin_normalization()
    offers = [
        MarketOffer(
            source="playerok",
            is_rental=_is_rental(it.delivery_type),
            product_id=str(it.item_id or it.slug or ""),
            title=_tag_digital_title(it.title, it.delivery_type),
            brand=it.game or "",
            seller="",
            price_rub=_as_price(it.price_rub),
            price_native=_as_price(it.price_native),
            currency=(it.currency or "RUB").lower() if getattr(it, "currency", None) else "rub",
            rating=it.seller_rating,
            rating_count=it.seller_review_count,
            in_stock=it.in_stock,
            url=it.url or "",
            image_url=getattr(it, "image_url", "") or "",
        )
        for it in (getattr(response, "items", None) or [])[:limit]
    ]
    return OfferBatch(offers, response)


DIGITAL_SEARCH_IMPLS: dict[str, SearchAdapter] = {
    "plati": _search_plati,
    "ggsel": _search_ggsel,
    "wmcentre": _search_wmcentre,
    "funpay": _search_funpay,
    "playerok": _search_playerok,
}
