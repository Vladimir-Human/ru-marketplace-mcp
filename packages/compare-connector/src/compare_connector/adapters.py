"""Per-source search adapters for compare_connector.

Moved verbatim out of server.py (move-only) so server.py stays well under the
architecture file-size cap as new marketplace sources are added. server.py
re-exports every adapter name and ``_SEARCH_IMPLS``, and binds the active host
module via ``_ACTIVE_HOST`` so tests monkeypatching ``server.SOURCES``,
``server.SOURCE_TIMEOUT_S``, ``server.OZON_CARD_*`` or ``server._today_utc`` —
as well as isolated ``spec_from_file_location`` server loads — keep working
identically.
"""
# START_MODULE_CONTRACT
# PURPOSE: Adapt each installed marketplace's native search tool into MarketOffer batches.
# SCOPE: Per-source _search_* adapters, Ozon's bounded single-card read (_read_ozon_card), and _SEARCH_IMPLS.
# REQUIREMENTS: R-COMPARE-CONDITIONAL-PRICE; R-COMPARE-LANDED-DUTY; R-OZON-CUSTOMS-DUTY; R-OZON-SEARCH-NUMERIC; R-COMPARE-DEEP-TRAPS.
#               R-YANDEX-PRICE-ROLE; R-NO-FABRICATION.
# DEPENDS: mcp_core.resilience,tracing; local adapt,customs,decide,isolation,models_output,source_error; host server module state via _ACTIVE_HOST.
# LINKS: M-COMPARE; M-COMPARE-CUSTOMS; M-COMPARE-DECIDE; M-COMPARE-SOURCE-ERROR; M-WB; M-YANDEX; M-OZON; M-AVITO; M-TAOBAO; M-MEGAMARKET; M-LAMODA; M-DNS; M-CITILINK; M-ALIEXPRESS; M-COMPARE-ISOLATION; R-TRACING.stages.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _host: Resolve the active compare_connector.server module (supporting isolated test loads and monkeypatches).
# _search_wildberries: Adapt wb_search with shared conditional-price Wallet handling.
# _search_yandex: Rank only ruble offers; preserve native currency and separate Yandex Pay (Plus).
# _read_ozon_card/_search_ozon: Rank the cheapest comparable Ozon tile by everyday/landed card price within remaining budget.
# _search_compday: Bind one bounded card read to its tile; keep cash-only evidence and a reason on failure.
# _search_avito/_search_taobao/_search_megamarket/_search_lamoda/_search_dns/_search_citilink/_search_aliexpress: Source-native search adapters.
# _SEARCH_IMPLS: Canonical source-name -> adapter dispatch table.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
import sys
import time
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from typing import Any

from mcp_core import resilience as R
from mcp_core.tracing import span

from compare_connector.adapt import (
    OfferBatch,
    _as_count,
    _as_price,
    _quote_currency,
    _stock_from_label,
    _wb_product_url,
)
from compare_connector.customs import CustomsDutyEstimate, ozon_duty_decision
from compare_connector.decide import decide_conditional_price, pick_card_candidate
from compare_connector.isolation import begin_normalization
from compare_connector.models_output import MarketOffer
from compare_connector.source_error import _source_error

SearchAdapter = Callable[[str, int], Awaitable[list[MarketOffer]]]

_ACTIVE_HOST: ContextVar[Any | None] = ContextVar("compare_active_host", default=None)


def _host() -> Any:
    """Return the active compare_connector.server module."""
    host = _ACTIVE_HOST.get()
    if host is not None:
        return host
    return sys.modules["compare_connector.server"]


async def _search_wildberries(query: str, limit: int) -> list[MarketOffer]:
    """Adapt ``wb_search`` results.

    Fields are read as typed attributes on ``WbCardItem`` rather than by string
    key, so a rename upstream fails mypy here instead of silently turning a price
    into ``None``. WB's search can answer with no ``items`` at all, hence the guard.
    """
    server = _host().SOURCES["wildberries"]
    response = await server.wb_search(query=query, page=1)
    begin_normalization()

    batch = OfferBatch([], response)
    for item in (getattr(response, "items", None) or [])[:limit]:
        # A Wallet-only tile quotes the Wallet price; otherwise the tile price is
        # the everyday one and the Wallet amount beside it is the conditional one.
        everyday = item.price_rub if item.price_kind in ("", "regular") else None
        wallet = item.wallet_price_rub if item.price_kind != "wallet" else item.price_rub
        decision = decide_conditional_price("wildberries", str(item.nm_id or ""), everyday, wallet, "wallet")
        batch.append(
            MarketOffer(
                source="wildberries",
                product_id=str(item.nm_id or ""),
                title=item.name,
                brand=item.brand,
                seller=item.supplier,
                # A struck price is not an everyday fallback for Wallet-only tiles.
                price_rub=decision.rank_price_rub,
                price_native=item.price_rub,
                price_kind=item.price_kind or None,
                rating=item.review_rating,
                rating_count=item.feedbacks,
                # WB's legacy bool uses False for an unreported quantity;
                # total_quantity tells an unknown from a sold-out.
                in_stock=item.in_stock if item.total_quantity is not None else None,
                url=_wb_product_url(item.nm_id),
            )
        )
        if decision.note:
            batch.warnings.append(decision.note)
    return batch


async def _search_yandex(query: str, limit: int) -> list[MarketOffer]:
    """Adapt ``yandex_search`` results.

    Only the everyday ``price_rub`` in RUB (or Yandex RUR) ranks; ``price_with_plus``
    needs paying with Yandex Pay (earlier Plus), so it rides along in a separate field, never ranked.
    """
    server = _host().SOURCES["yandex_market"]
    response = await server.yandex_search(query=query, page=1, limit=limit)
    begin_normalization()
    batch = OfferBatch([], response)
    for item in (getattr(response, "items", None) or [])[:limit]:
        currency = _quote_currency("yandex_market", getattr(item, "currency", None))
        decision = decide_conditional_price(
            "yandex_market", item.product_id, item.price_rub, item.price_with_plus, "subscription", currency
        )
        batch.append(
            MarketOffer(
                source="yandex_market",
                product_id=item.product_id,
                variant_id=getattr(item, "sku_id", "") or "",
                title=item.title,
                brand=item.brand,
                seller=item.seller,
                currency=currency,
                price_rub=decision.rank_price_rub if currency == "rub" else None,
                price_native=item.price_rub if item.price_rub is not None else item.price_with_plus,
                price_kind="regular"
                if item.price_rub is not None
                else ("subscription" if item.price_with_plus is not None else None),
                price_with_subscription_rub=item.price_with_plus if currency == "rub" else None,
                rating=item.rating,
                rating_count=item.rating_count,
                in_stock=item.in_stock,
                url=item.url,
                image_url=getattr(item, "image", ""),
            )
        )
        if decision.note:
            batch.warnings.append(decision.note)
    return batch


async def _read_ozon_card(
    server: Any, sku: str, seconds: float
) -> tuple[float | None, float | None, bool | None, CustomsDutyEstimate | None, str]:
    """Everyday price, card price, stock, customs estimate and warning/error from one Ozon card."""
    host = _host()
    if seconds < host.OZON_CARD_MIN_S:
        return None, None, None, None, f"the {host.SOURCE_TIMEOUT_S:.0f}s source timeout is nearly spent"
    try:
        with span("card.verify"):
            card = await asyncio.wait_for(server.ozon_card(sku_or_path=sku), timeout=seconds)
    except TimeoutError:
        return None, None, None, None, f"no answer within {seconds:.0f}s"
    except Exception as exc:
        error = _source_error(exc)
        return None, None, None, None, str(error.get("error_code") or error.get("status") or "error")
    avail = getattr(card, "is_available", None)
    card_in_stock = avail if isinstance(avail, bool) else None
    everyday = _as_price(getattr(card, "price", None))
    if everyday is None:
        return None, None, card_in_stock, None, "the card shows no everyday price"
    duty = _as_price(getattr(card, "customs_duty_rub", None))
    card_warnings = getattr(card.meta, "warnings", None) or []
    if duty is not None or any(str(w).startswith("customs_duty:") for w in card_warnings):
        as_of = host._CUSTOMS_AS_OF.get() or host._today_utc()
        est, note = ozon_duty_decision(sku, everyday, duty, as_of=as_of, eur_rub_rate=host._EUR_RUB_RATE.get())
        if est is None:
            return None, None, card_in_stock, None, note
        return everyday, _as_price(getattr(card, "card_price", None)), card_in_stock, est, note
    return everyday, _as_price(getattr(card, "card_price", None)), card_in_stock, None, ""


async def _search_ozon(query: str, limit: int, *, in_stock_only: bool | None = None) -> list[MarketOffer]:
    """Adapt ``ozon_search`` results; one card read ranks the cheapest comparable tile by everyday/landed price."""
    started = time.monotonic()
    host = _host()
    server = host.SOURCES["ozon"]
    response = await server.ozon_search(query=query)
    begin_normalization()
    batch = OfferBatch([], response)
    tiles = [
        (item, str(item.sku or ""), _as_price(item.price)) for item in (getattr(response, "items", None) or [])[:limit]
    ]
    sku = pick_card_candidate(
        query,
        ((tile_sku, item.title or "", price, _stock_from_label(item.stock)) for item, tile_sku, price in tiles),
        in_stock_only=host._IN_STOCK_ONLY.get() if in_stock_only is None else in_stock_only,
    )
    everyday, card_price, card_in_stock, customs_est, problem = None, None, None, None, ""
    if sku is not None:
        seconds = host.SOURCE_TIMEOUT_S - (time.monotonic() - started) - host.OZON_CARD_MARGIN_S
        everyday, card_price, card_in_stock, customs_est, problem = await host._read_ozon_card(server, sku, seconds)
    card_applied = False
    for item, tile_sku, price in tiles:
        verified_tile = tile_sku == sku and not card_applied
        if verified_tile:
            card_applied = True
        ranked = everyday is not None and verified_tile
        if ranked:
            decision = decide_conditional_price(
                "ozon", tile_sku, everyday, price if card_price is None else card_price, "card"
            )
        else:
            decision = decide_conditional_price("ozon", tile_sku, None, price, "card")
        tile_stock = _stock_from_label(item.stock)
        est = customs_est if ranked else None
        batch.append(
            MarketOffer(
                source="ozon",
                product_id=tile_sku,
                title=item.title or "",
                brand="",
                seller="",
                price_rub=est.landed_price_rub if est is not None else decision.rank_price_rub,
                price_native=everyday if ranked else price,
                price_kind=None if ranked or price is None else "card",
                customs_duty_rub=est.duty_rub if est is not None else None,
                landed_price_rub=est.landed_price_rub if est is not None else None,
                customs_regime=est.regime if est is not None else None,
                rating=R.coerce_rating(item.rating),
                rating_count=_as_count(item.rating_count),
                in_stock=card_in_stock if (verified_tile and card_in_stock is not None) else tile_stock,
                url=item.url or "",
                image_url=getattr(item, "image_url", ""),
            )
        )
        if decision.note:
            batch.warnings.append(decision.note)
    if problem:
        batch.warnings.append(
            problem
            if problem.startswith(("customs_duty:", "info:customs_duty_"))
            else f"ozon_card_unread: ozon/{sku}: {problem}; Ozon tiles quote the Ozon Card price, so none is ranked"
        )
    return batch


async def _search_avito(query: str, limit: int) -> list[MarketOffer]:
    """Adapt ``avito_search`` results.

    Avito is classifieds: no brand, no star rating on listings — seller
    reputation lives behind avito_seller, not on a search row. price_rub is
    already a float (None for priceless ads) from the connector itself.
    """
    server = _host().SOURCES["avito"]
    response = await server.avito_search(query=query, page=1)
    begin_normalization()

    offers: list[MarketOffer] = []
    for item in (getattr(response, "items", None) or [])[:limit]:
        offers.append(
            MarketOffer(
                source="avito",
                product_id=str(item.item_id or ""),
                title=item.title or "",
                brand="",
                seller=item.seller_name or "",
                price_rub=item.price_rub,
                rating=None,
                rating_count=None,
                in_stock=False if getattr(item, "availability", None) == "reserved" else None,
                url=item.url or "",
            )
        )
    return OfferBatch(offers, response, region=getattr(response, "location_id", "") or "")


async def _search_taobao(query: str, limit: int) -> list[MarketOffer]:
    """Adapt ``taobao_search`` results, keeping the price in yuan.

    price_rub stays None so a yuan figure can never win a ruble ranking, and
    the actual price travels in price_native with currency="cny". Converting
    here would mean baking in an exchange rate that goes stale silently and
    fabricates bargains; reporting the yuan price and letting the caller
    convert is the honest option.
    """
    host = _host()
    server = host.SOURCES["taobao"]
    response = await server.taobao_search(query=query, page=1)
    begin_normalization()

    offers: list[MarketOffer] = []
    for item in (getattr(response, "items", None) or [])[:limit]:
        item_id = str(item.item_id or "")
        url = item.url or ""
        if item_id and host._is_tmall_url(url):
            host._RECENT_TMALL_IDS[item_id] = None
            host._RECENT_TMALL_IDS.move_to_end(item_id)
            while len(host._RECENT_TMALL_IDS) > host._MAX_TMALL_IDS:
                host._RECENT_TMALL_IDS.popitem(last=False)
        elif item_id in host._RECENT_TMALL_IDS and url:
            host._RECENT_TMALL_IDS.pop(item_id, None)
        offers.append(
            MarketOffer(
                source="taobao",
                product_id=item_id,
                title=item.title or "",
                brand="",
                seller=item.shop_name or "",
                price_rub=None,  # never rank yuan against rubles directly
                currency="cny",
                price_native=getattr(item, "price_cny", None),
                rating=None,
                rating_count=None,
                in_stock=None,
                url=url,
            )
        )
    return OfferBatch(offers, response)


async def _search_megamarket(query: str, limit: int) -> list[MarketOffer]:
    """Adapt ``megamarket_search`` results (CDP tier; rating present)."""
    server = _host().SOURCES["megamarket"]
    response = await server.megamarket_search(query=query)
    begin_normalization()
    offers: list[MarketOffer] = []
    for item in (getattr(response, "items", None) or [])[:limit]:
        offers.append(
            MarketOffer(
                source="megamarket",
                product_id=str(item.item_id or ""),
                title=item.title or "",
                brand="",
                seller="",
                price_rub=item.price_rub,
                rating=item.rating,
                rating_count=item.rating_count,
                # The search payload reports isAvailable per item, so pass it
                # through rather than discarding a stock signal we already have.
                in_stock=getattr(item, "is_available", None),
                url=item.url or "",
                image_url=getattr(item, "image_url", ""),
            )
        )
    return OfferBatch(offers, response)


async def _search_lamoda(query: str, limit: int) -> list[MarketOffer]:
    """Adapt ``lamoda_search`` results (CDP tier; Lamoda exposes no ratings)."""
    server = _host().SOURCES["lamoda"]
    response = await server.lamoda_search(query=query)
    begin_normalization()

    offers: list[MarketOffer] = []
    for item in (getattr(response, "items", None) or [])[:limit]:
        offers.append(
            MarketOffer(
                source="lamoda",
                product_id=str(item.sku or ""),
                title=item.title or "",
                brand=item.brand or "",
                seller="",
                price_rub=item.price_rub,
                rating=None,
                rating_count=None,
                in_stock=None,
                url=item.url or "",
            )
        )
    return OfferBatch(offers, response)


async def _search_dns(query: str, limit: int) -> list[MarketOffer]:
    """Adapt ``dns_search`` results (CDP tier; electronics, no ratings on tiles)."""
    server = _host().SOURCES["dns"]
    response = await server.dns_search(query=query)
    begin_normalization()
    offers: list[MarketOffer] = []
    for item in (getattr(response, "items", None) or [])[:limit]:
        offers.append(
            MarketOffer(
                source="dns",
                product_id=str(item.product_id or ""),
                title=item.title or "",
                brand="",
                seller="",
                price_rub=item.price_rub,
                rating=None,
                rating_count=None,
                in_stock=None,
                url=item.url or "",
                image_url=getattr(item, "image_url", ""),
            )
        )
    return OfferBatch(offers, response)


async def _search_citilink(query: str, limit: int) -> list[MarketOffer]:
    """Adapt ``citilink_search`` results (CDP tier; electronics)."""
    server = _host().SOURCES["citilink"]
    response = await server.citilink_search(query=query)
    begin_normalization()

    offers: list[MarketOffer] = []
    for item in (getattr(response, "items", None) or [])[:limit]:
        offers.append(
            MarketOffer(
                source="citilink",
                product_id=str(item.product_id or ""),
                title=item.title or "",
                brand="",
                seller="",
                price_rub=item.price_rub,
                rating=None,
                rating_count=None,
                in_stock=None,
                url=item.url or "",
            )
        )
    return OfferBatch(offers, response)


async def _search_aliexpress(query: str, limit: int) -> list[MarketOffer]:
    """Adapt ``aliexpress_search`` results (CDP tier; prices in rubles).

    The connector already untangles the tile's base/current price pair, so
    price_rub carries the current price. The page runs in the operator's Chrome:
    x5sec challenges surface as a ChallengeRequiredError from the connector,
    which compare reports as source_unavailable rather than a data result.
    """
    server = _host().SOURCES["aliexpress"]
    response = await server.aliexpress_search(query=query)
    begin_normalization()
    offers: list[MarketOffer] = []
    for item in (getattr(response, "items", None) or [])[:limit]:
        offers.append(
            MarketOffer(
                source="aliexpress",
                product_id=str(item.item_id or ""),
                title=item.title or "",
                brand="",
                seller="",
                price_rub=item.price_rub,
                rating=item.rating,
                rating_count=None,
                in_stock=None,
                url=item.url or "",
                image_url=getattr(item, "image_url", ""),
            )
        )
    return OfferBatch(offers, response)


async def _search_regard(query: str, limit: int) -> list[MarketOffer]:
    """Adapt ``regard_search`` results (anonymous JSON API; PC hardware)."""
    server = _host().SOURCES["regard"]
    response = await server.regard_search(query=query, page=1, limit=limit)
    begin_normalization()
    offers: list[MarketOffer] = []
    for item in (getattr(response, "items", None) or [])[:limit]:
        offers.append(
            MarketOffer(
                source="regard",
                product_id=item.product_id,
                title=item.title,
                brand=item.brand,
                seller="Регард",
                price_rub=item.price_rub,
                rating=item.rating,
                rating_count=item.review_count,
                in_stock=item.in_stock,
                url=item.url,
                image_url=item.image,
            )
        )
    return OfferBatch(offers, response)


async def _search_compday(query: str, limit: int, *, in_stock_only: bool | None = None) -> list[MarketOffer]:
    """Adapt ``compday_search``: tiles show cash-only price; read one card for the cheapest comparable tile's regular price."""
    started = time.monotonic()
    host = _host()
    server = host.SOURCES["compday"]
    response = await server.compday_search(query=query, page=1, limit=limit)
    begin_normalization()
    batch = OfferBatch([], response)
    tiles = [
        (item, item.product_id or "", _as_price(item.price_cash_rub))
        for item in (getattr(response, "items", None) or [])[:limit]
    ]
    pid = pick_card_candidate(
        query,
        ((tile_pid, item.title or "", cash, item.in_stock) for item, tile_pid, cash in tiles),
        in_stock_only=host._IN_STOCK_ONLY.get() if in_stock_only is None else in_stock_only,
    )
    everyday, card_cash, card_in_stock = None, None, None
    if pid is not None:
        target = next((item.url or pid for item, tile_pid, _ in tiles if tile_pid == pid), pid)
        seconds = host.SOURCE_TIMEOUT_S - (time.monotonic() - started) - 3.0
        if seconds < 5.0:
            problem = "time_budget"
        else:
            try:
                with span("card.verify"):
                    card = await asyncio.wait_for(server.compday_card(product_id_or_url=target), timeout=seconds)
            except TimeoutError:
                problem = "timeout"
            except Exception as exc:
                failure = _source_error(exc)
                problem = str(failure.get("error_code") or failure["status"])
            else:
                if getattr(card, "product_id", None) != pid:
                    problem = "identity_mismatch"
                elif (everyday := _as_price(getattr(card, "price_rub", None))) is None:
                    problem = "no_regular_price"
                else:
                    card_cash = _as_price(getattr(card, "price_cash_rub", None))
                    card_in_stock = getattr(card, "in_stock", None)
                    problem = ""
        if problem:
            batch.warnings.append(f"compday_card_unread: compday/{pid}: {problem}; cash-only prices are not ranked")
    applied = False
    for item, tile_pid, cash in tiles:
        verified = tile_pid == pid and not applied and everyday is not None
        if verified:
            applied = True
        decision = decide_conditional_price(
            "compday",
            tile_pid,
            everyday if verified else None,
            card_cash if (verified and card_cash is not None) else cash,
            "cash",
        )
        batch.append(
            MarketOffer(
                source="compday",
                product_id=tile_pid,
                title=item.title,
                price_rub=decision.rank_price_rub,
                price_native=everyday if verified else cash,
                price_kind="regular" if verified else ("cash" if cash is not None else None),
                in_stock=card_in_stock if (verified and card_in_stock is not None) else item.in_stock,
                url=item.url,
                image_url=item.image,
            )
        )
        if decision.note:
            batch.warnings.append(decision.note)
    return batch


async def _search_bit28(query: str, limit: int) -> list[MarketOffer]:
    """Adapt ``bit28_search``: 28BIT individual checkout is cash-only, so offers carry price_kind='cash' via decide_conditional_price."""
    server = _host().SOURCES["bit28"]
    response = await server.bit28_search(query=query, page=1, limit=limit)
    begin_normalization()
    batch = OfferBatch([], response)
    for item in (getattr(response, "items", None) or [])[:limit]:
        pid = item.product_id or item.slug
        cash = _as_price(item.price_rub)
        decision = decide_conditional_price("bit28", pid, None, cash, "cash")
        batch.append(
            MarketOffer(
                source="bit28",
                product_id=pid,
                variant_id=item.sku or "",
                title=item.title,
                brand=item.brand,
                price_rub=decision.rank_price_rub,
                price_native=cash,
                price_kind=item.price_kind,
                rating=item.rating,
                rating_count=item.review_count,
                in_stock=item.in_stock,
                url=item.url,
                image_url=item.image,
            )
        )
        if decision.note:
            batch.warnings.append(decision.note)
    return batch


async def _search_mvideo(query: str, limit: int) -> list[MarketOffer]:
    """Adapt ``mvideo_search`` results (anonymous HTTP BFF; regular price only, bonuses excluded)."""
    server = _host().SOURCES["mvideo"]
    response = await server.mvideo_search(query=query, limit=min(max(limit, 1), 48))
    begin_normalization()
    offers: list[MarketOffer] = []
    for item in (getattr(response, "items", None) or [])[:limit]:
        offers.append(
            MarketOffer(
                source="mvideo",
                product_id=str(item.product_id or ""),
                title=item.title or "",
                brand=item.brand or "",
                seller=item.seller or "",
                price_rub=item.price_rub,
                rating=item.rating,
                rating_count=item.review_count,
                in_stock=item.is_available,
                url=item.url or "",
                image_url=getattr(item, "image_url", ""),
            )
        )
    return OfferBatch(offers, response)


async def _search_eldorado(query: str, limit: int) -> list[MarketOffer]:
    """Adapt ``eldorado_search`` results (anonymous HTTP single-fetch; regular price only, bonuses excluded)."""
    server = _host().SOURCES["eldorado"]
    response = await server.eldorado_search(query=query, limit=min(max(limit, 1), 60))
    begin_normalization()
    offers: list[MarketOffer] = []
    for item in (getattr(response, "items", None) or [])[:limit]:
        offers.append(
            MarketOffer(
                source="eldorado",
                product_id=str(item.product_id or ""),
                title=item.title or "",
                brand="",
                seller="",
                price_rub=item.price_rub,
                rating=item.rating,
                rating_count=item.review_count,
                in_stock=item.is_available,
                url=item.url or "",
                image_url=getattr(item, "image_url", ""),
            )
        )
    return OfferBatch(offers, response)


async def _search_priceru(query: str, limit: int) -> list[MarketOffer]:
    """Adapt ``priceru_search`` results without ranking unverified multi-shop 'от X ₽' ranges."""
    server = _host().SOURCES["priceru"]
    response = await server.priceru_search(query=query, page=1, limit=limit)
    begin_normalization()
    batch = OfferBatch([], response, region=str(getattr(response, "region_id", "") or ""))
    for item in (getattr(response, "items", None) or [])[:limit]:
        is_concrete = item.item_type == "offer" and item.price_rub is not None
        batch.append(
            MarketOffer(
                source="priceru",
                product_id=item.item_id,
                title=item.title or "",
                brand=item.brand or "",
                seller=item.shop_name or "",
                price_rub=item.price_rub if is_concrete else None,
                price_native=item.price_rub if is_concrete else item.min_price_rub,
                price_kind="regular" if is_concrete else ("aggregator_min" if item.min_price_rub is not None else None),
                rating=item.rating,
                rating_count=item.review_count,
                in_stock=item.in_stock,
                url=item.url or "",
                image_url=item.image_url or "",
            )
        )
    return batch


async def _search_youla(query: str, limit: int) -> list[MarketOffer]:
    """Adapt ``youla_search`` results (classifieds: condition_on_card=True prevents silent used wins)."""
    server = _host().SOURCES["youla"]
    response = await server.youla_search(query=query, limit=limit)
    begin_normalization()
    offers: list[MarketOffer] = []
    for item in (getattr(response, "items", None) or [])[:limit]:
        offers.append(
            MarketOffer(
                source="youla",
                product_id=item.item_id,
                title=item.title or "",
                brand="",
                seller="",
                price_rub=item.price_rub,
                rating=None,
                rating_count=None,
                in_stock=None,
                url=item.url or "",
                image_url=item.image_url or "",
            )
        )
    return OfferBatch(offers, response, region=getattr(response, "city_id", "") or "")


async def _search_kns(query: str, limit: int) -> list[MarketOffer]:
    """Adapt ``kns_search`` results (everyday price ranks; club price stays conditional)."""
    server = _host().SOURCES["kns"]
    response = await server.kns_search(query=query, page=1, limit=limit)
    begin_normalization()
    batch = OfferBatch([], response)
    for item in (getattr(response, "items", None) or [])[:limit]:
        pid = item.slug or item.product_id
        decision = decide_conditional_price("kns", pid, item.price_rub, item.club_price_rub, "club")
        batch.append(
            MarketOffer(
                source="kns",
                product_id=pid,
                title=item.title,
                brand="",
                seller="",
                price_rub=decision.rank_price_rub,
                price_native=item.price_rub if item.price_rub is not None else item.club_price_rub,
                price_kind="regular"
                if item.price_rub is not None
                else ("club" if item.club_price_rub is not None else None),
                rating=item.rating,
                rating_count=item.review_count,
                in_stock=item.in_stock,
                url=item.url,
                image_url=item.image,
            )
        )
        if decision.note:
            batch.warnings.append(decision.note)
    return batch


async def _search_nix(query: str, limit: int) -> list[MarketOffer]:
    """Adapt ``nix_search`` results (everyday Moscow retail price ranks; superprice stays conditional)."""
    server = _host().SOURCES["nix"]
    response = await server.nix_search(query=query, page=1, limit=limit)
    begin_normalization()
    batch = OfferBatch([], response)
    for item in (getattr(response, "items", None) or [])[:limit]:
        decision = decide_conditional_price("nix", item.good_id, item.price_rub, item.superprice_rub, "prepayment")
        batch.append(
            MarketOffer(
                source="nix",
                product_id=item.good_id,
                title=item.title,
                brand="",
                seller="",
                price_rub=decision.rank_price_rub,
                price_native=item.price_rub if item.price_rub is not None else item.superprice_rub,
                price_kind="regular"
                if item.price_rub is not None
                else ("prepayment" if item.superprice_rub is not None else None),
                rating=None,
                rating_count=None,
                in_stock=item.in_stock,
                url=item.url,
            )
        )
        if decision.note:
            batch.warnings.append(decision.note)
    return batch


async def _search_onlinetrade(query: str, limit: int) -> list[MarketOffer]:
    """Adapt ``onlinetrade_search`` results (CDP tier; ServicePipe-gated electronics/hardware)."""
    server = _host().SOURCES["onlinetrade"]
    response = await server.onlinetrade_search(query=query)
    begin_normalization()
    offers: list[MarketOffer] = []
    notes: list[str] = []
    for item in (getattr(response, "items", None) or [])[:limit]:
        pid = str(item.product_id or "")
        everyday = _as_price(item.price_rub)
        club = _as_price(getattr(item, "club_price_rub", None))
        decision = decide_conditional_price("onlinetrade", pid, everyday, club, "club")
        if decision.note:
            notes.append(decision.note)
        offers.append(
            MarketOffer(
                source="onlinetrade",
                product_id=pid,
                title=item.title or "",
                brand="",
                seller="",
                price_rub=decision.rank_price_rub,
                price_native=club if (decision.rank_price_rub is None and club is not None) else None,
                price_kind="club" if (decision.rank_price_rub is None and club is not None) else None,
                rating=item.rating,
                rating_count=item.review_count,
                in_stock=item.is_available,
                url=item.url or "",
                image_url=getattr(item, "image_url", "") or "",
            )
        )
    batch = OfferBatch(offers, response)
    batch.warnings.extend(notes)
    return batch


_SEARCH_IMPLS: dict[str, SearchAdapter] = {
    "wildberries": _search_wildberries,
    "yandex_market": _search_yandex,
    "ozon": _search_ozon,
    "avito": _search_avito,
    "taobao": _search_taobao,
    "megamarket": _search_megamarket,
    "lamoda": _search_lamoda,
    "dns": _search_dns,
    "citilink": _search_citilink,
    "aliexpress": _search_aliexpress,
    "regard": _search_regard,
    "compday": _search_compday,
    "bit28": _search_bit28,
    "mvideo": _search_mvideo,
    "eldorado": _search_eldorado,
    "priceru": _search_priceru,
    "youla": _search_youla,
    "kns": _search_kns,
    "nix": _search_nix,
    "onlinetrade": _search_onlinetrade,
}

from compare_connector.adapters_digital import DIGITAL_SEARCH_IMPLS  # noqa: E402
from compare_connector.adapters_grocery import GROCERY_SEARCH_IMPLS  # noqa: E402
from compare_connector.adapters_verticals import VERTICAL_SEARCH_IMPLS  # noqa: E402

_SEARCH_IMPLS.update(GROCERY_SEARCH_IMPLS)
_SEARCH_IMPLS.update(VERTICAL_SEARCH_IMPLS)
_SEARCH_IMPLS.update(DIGITAL_SEARCH_IMPLS)
