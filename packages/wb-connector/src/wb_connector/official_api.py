"""Opt-in read-only Wildberries Official Seller API adapter.

Active ONLY when the operator provides ``WB_API_KEY`` at runtime (or sets
``WB_API_MODE=official``). When ``WB_API_KEY`` is unset and ``WB_API_MODE`` is
default (``auto``), every helper returns ``(None, None)`` immediately with zero
network calls so keyless public behavior stays 100% unchanged.

Verified official endpoints (dev.wildberries.ru, read-only):
- ``POST https://content-api.wildberries.ru/content/v2/get/cards/list``
- ``GET  https://discounts-prices-api.wildberries.ru/api/v2/list/goods/filter``
- ``GET  https://feedbacks-api.wildberries.ru/api/v1/feedbacks``
- ``GET  https://feedbacks-api.wildberries.ru/api/v1/questions``

Scope honesty: WB's official Seller API reads ONLY the authenticated seller
account's own catalog, prices, feedbacks, and questions — never arbitrary
third-party marketplace listings.
"""

# START_MODULE_CONTRACT
# PURPOSE: Adapt opt-in read-only Wildberries Seller API endpoints into WB public MCP response models.
# SCOPE: Card, review, question and seller-catalog search reads over allowlisted official WB hosts; zero writes or stored keys.
# DEPENDS: httpx; mcp_core.errors,official_api,resilience,logging; wb_connector.models_output,parse,settings.
# LINKS: M-WB-OFFICIAL; M-WB; M-OFFICIAL-API; R-OFFICIAL-API-OPTIN; R-NO-FABRICATION; R-NO-PERSONAL-DATA.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# try_card: Read seller cards and prices from official Content + Prices APIs when opted in.
# try_reviews: Read seller product feedbacks from official Feedbacks API without buyer names.
# try_questions: Read seller product questions and answers from official Feedbacks API.
# try_search: Search seller's own cards in strict official mode; stay public in auto mode with an info note.
# END_MODULE_MAP

from __future__ import annotations

import logging
from typing import Any

import httpx
from mcp_core import resilience as R
from mcp_core.errors import ConnectorError, ParserDriftError, raise_tool_error
from mcp_core.logging import log_event
from mcp_core.official_api import (
    ApiMode,
    read_secret_env,
    request_json,
    resolve_api_mode,
    should_use_official,
)

from wb_connector.models_output import (
    MetaOut,
    WbCardItem,
    WbCardResponse,
    WbNoResultsResponse,
    WbQuestionItem,
    WbQuestionsResponse,
    WbReviewItem,
    WbReviewsResponse,
    WbSearchResponse,
)
from wb_connector.parse import _decode_mojibake, _normalise_ws, _wb_review_date_ts
from wb_connector.settings import WBSettings

OFFICIAL_HOSTS: frozenset[str] = frozenset(
    {
        "content-api.wildberries.ru",
        "discounts-prices-api.wildberries.ru",
        "feedbacks-api.wildberries.ru",
    }
)
_CONTENT_CARDS_URL = "https://content-api.wildberries.ru/content/v2/get/cards/list"
_PRICES_LIST_URL = "https://discounts-prices-api.wildberries.ru/api/v2/list/goods/filter"
_FEEDBACKS_URL = "https://feedbacks-api.wildberries.ru/api/v1/feedbacks"
_QUESTIONS_URL = "https://feedbacks-api.wildberries.ru/api/v1/questions"
_MAX_CARD_PAGES = 5
_SCOPE_NOTE = (
    "info:official_api_scope: WB official Seller API reads only the authenticated seller account's own products"
)
_STOCK_NOTE = (
    "info:official_api_stock_not_included: WB Content/Prices API omits warehouse stock; total_quantity is null"
)


def _build_client(*, timeout_s: float, proxy: str | None) -> httpx.AsyncClient | None:
    """Seam for offline MockTransport injection; returns None in prod so request_json owns its client."""
    return None


def _resolve(settings: WBSettings) -> tuple[ApiMode, str]:
    mode = resolve_api_mode(settings.api_mode, "WB_API_MODE")
    token = read_secret_env(None, "WB_API_KEY")
    return mode, token


def _extract_official_prices(goods_entry: dict[str, Any] | None) -> tuple[float | None, float | None]:
    """Return (price_rub, price_original_rub) without fabricating 0 or mislabeling WB Club as WB Wallet."""
    if not isinstance(goods_entry, dict):
        return None, None
    sizes = goods_entry.get("sizes")
    if not isinstance(sizes, list):
        return None, None
    for size in sizes:
        if not isinstance(size, dict):
            continue
        base = R.coerce_price(size.get("price"))
        discounted = R.coerce_price(size.get("discountedPrice"))
        current = discounted if discounted is not None else base
        original = base if (base is not None and current is not None and base > current) else None
        if current is not None or original is not None:
            return current, original
    return None, None


def _extract_card_color(card: dict[str, Any]) -> str:
    chars = card.get("characteristics")
    if not isinstance(chars, list):
        return ""
    for ch in chars:
        if not isinstance(ch, dict):
            continue
        name = str(ch.get("name") or "").strip().lower()
        if name == "цвет":
            val = ch.get("value")
            if isinstance(val, list) and len(val) == 1 and isinstance(val[0], str):
                return val[0].strip()
            if isinstance(val, str):
                return val.strip()
    return ""


def _card_to_item(card: dict[str, Any], goods_by_nm: dict[int, dict[str, Any]]) -> dict[str, Any]:
    nm_id = R.coerce_int(card.get("nmID"))
    price_rub, price_orig = _extract_official_prices(goods_by_nm.get(nm_id) if nm_id is not None else None)
    return {
        "nm_id": nm_id,
        "name": _decode_mojibake(card.get("title") or card.get("vendorCode") or ""),
        "brand": _decode_mojibake(card.get("brand") or ""),
        "color": _extract_card_color(card),
        "supplier": "",
        "supplier_id": None,
        "supplier_rating": None,
        "review_rating": None,
        "feedbacks": None,
        "total_quantity": None,
        "in_stock": False,
        "price_rub": price_rub,
        "price_original_rub": price_orig,
        "wallet_price_rub": None,
        "price_kind": "regular" if price_rub is not None else "",
        "transport": "official_api",
    }


async def _fetch_cards(
    settings: WBSettings,
    token: str,
    *,
    proxy: str | None,
    text_search: str | None = None,
    wanted_nms: set[int] | None = None,
) -> list[dict[str, Any]]:
    headers = {"Authorization": token}
    client = _build_client(timeout_s=settings.timeout, proxy=proxy)
    collected: list[dict[str, Any]] = []
    cursor: dict[str, Any] = {"limit": 100}
    for _ in range(_MAX_CARD_PAGES):
        filt: dict[str, Any] = {"withPhoto": -1}
        if text_search:
            filt["textSearch"] = text_search
        resp = await request_json(
            "POST",
            _CONTENT_CARDS_URL,
            allowed_hosts=OFFICIAL_HOSTS,
            provider="wb",
            headers=headers,
            json_body={"settings": {"cursor": cursor, "filter": filt}},
            timeout_s=settings.timeout,
            max_bytes=settings.max_body_bytes,
            retries=settings.net_retries,
            backoff_s=settings.net_backoff_s,
            proxy=proxy,
            client=client,
            extra_secrets=(token,),
        )
        if not isinstance(resp.data, dict) or not isinstance(resp.data.get("cards"), list):
            raise ParserDriftError("WB Content API response missing cards array", provider="wb")
        cards = [c for c in resp.data["cards"] if isinstance(c, dict)]
        collected.extend(cards)
        if wanted_nms is not None:
            found = {R.coerce_int(c.get("nmID")) for c in collected}
            if wanted_nms.issubset(found):
                break
        resp_cursor = resp.data.get("cursor")
        if not isinstance(resp_cursor, dict) or len(cards) < 100:
            break
        next_updated = resp_cursor.get("updatedAt")
        next_nm = resp_cursor.get("nmID")
        if not next_updated or not next_nm:
            break
        cursor = {"limit": 100, "updatedAt": next_updated, "nmID": next_nm}
    return collected


async def _fetch_prices_map(
    settings: WBSettings,
    token: str,
    *,
    proxy: str | None,
    filter_nm_id: int | None = None,
) -> dict[int, dict[str, Any]]:
    headers = {"Authorization": token}
    client = _build_client(timeout_s=settings.timeout, proxy=proxy)
    params: dict[str, Any] = {"limit": 1000, "offset": 0}
    if filter_nm_id is not None:
        params["filterNmID"] = filter_nm_id
    resp = await request_json(
        "GET",
        _PRICES_LIST_URL,
        allowed_hosts=OFFICIAL_HOSTS,
        provider="wb",
        headers=headers,
        params=params,
        timeout_s=settings.timeout,
        max_bytes=settings.max_body_bytes,
        retries=settings.net_retries,
        backoff_s=settings.net_backoff_s,
        proxy=proxy,
        client=client,
        extra_secrets=(token,),
    )
    if not isinstance(resp.data, dict):
        raise ParserDriftError("WB Prices API response is not a JSON object", provider="wb")
    inner = resp.data.get("data")
    if not isinstance(inner, dict) or not isinstance(inner.get("listGoods"), list):
        raise ParserDriftError("WB Prices API response missing data.listGoods array", provider="wb")
    out: dict[int, dict[str, Any]] = {}
    for entry in inner["listGoods"]:
        if isinstance(entry, dict):
            nm_id = R.coerce_int(entry.get("nmID"))
            if nm_id is not None:
                out[nm_id] = entry
    return out


# START_BLOCK_PUBLIC_ADAPTERS


async def try_card(
    settings: WBSettings,
    nm_ids: list[int],
    dest: str,
    *,
    proxy: str | None,
) -> tuple[WbCardResponse | None, str | None]:
    """Attempt wb_card via WB Seller Content + Prices APIs; return (None, note) for web path."""
    try:
        mode, token = _resolve(settings)
        if not should_use_official(mode, bool(token), provider="wb", env_hint="WB_API_KEY"):
            return None, None
        wanted = set(nm_ids)
        text_search = str(nm_ids[0]) if len(nm_ids) == 1 else None
        cards = await _fetch_cards(settings, token, proxy=proxy, text_search=text_search, wanted_nms=wanted)
        matched = [c for c in cards if R.coerce_int(c.get("nmID")) in wanted]
        if not matched and mode == "auto":
            return (
                None,
                "info:official_api_fallback: requested nm_id(s) not in authenticated WB seller catalog; read via public web path",
            )
        filter_nm = nm_ids[0] if len(nm_ids) == 1 else None
        goods_by_nm = await _fetch_prices_map(settings, token, proxy=proxy, filter_nm_id=filter_nm)
        order = {nm: idx for idx, nm in enumerate(nm_ids)}
        matched.sort(key=lambda c: order.get(R.coerce_int(c.get("nmID")) or -1, len(nm_ids)))
        item_dicts = [_card_to_item(c, goods_by_nm) for c in matched]
        warnings = R.validate_items(item_dicts, require_title=True)
        warnings.extend([_SCOPE_NOTE, _STOCK_NOTE])
        log_event("[M-WB-OFFICIAL][BLOCK_PUBLIC_ADAPTERS] wb_card.done", level=logging.DEBUG, items=len(item_dicts))
        return (
            WbCardResponse(
                dest=dest,
                count=len(item_dicts),
                items=[WbCardItem(**d) for d in item_dicts],
                meta=MetaOut(
                    source="wb_card",
                    healthy=not R.health_warnings(warnings),
                    warnings=warnings,
                    source_tier="official_api",
                ),
            ),
            None,
        )
    except ConnectorError as exc:
        raise_tool_error(exc)


async def try_reviews(
    settings: WBSettings,
    imt_id: int,
    limit: int,
    sort_mode: str,
    *,
    proxy: str | None,
) -> tuple[WbReviewsResponse | None, str | None]:
    """Attempt wb_reviews via WB Seller Feedbacks API; strips buyer userName (R-NO-PERSONAL-DATA)."""
    try:
        mode, token = _resolve(settings)
        if not should_use_official(mode, bool(token), provider="wb", env_hint="WB_API_KEY"):
            return None, None
        headers = {"Authorization": token}
        client = _build_client(timeout_s=settings.timeout, proxy=proxy)
        pool: list[dict[str, Any]] = []
        for answered in ("true", "false"):
            resp = await request_json(
                "GET",
                _FEEDBACKS_URL,
                allowed_hosts=OFFICIAL_HOSTS,
                provider="wb",
                headers=headers,
                params={"isAnswered": answered, "take": 5000, "skip": 0, "order": "dateDesc"},
                timeout_s=settings.timeout,
                max_bytes=settings.max_body_bytes,
                retries=settings.net_retries,
                backoff_s=settings.net_backoff_s,
                proxy=proxy,
                client=client,
                extra_secrets=(token,),
            )
            if not isinstance(resp.data, dict) or not isinstance(resp.data.get("data"), dict):
                raise ParserDriftError("WB Feedbacks API response missing data object", provider="wb")
            rows = resp.data["data"].get("feedbacks")
            if not isinstance(rows, list):
                raise ParserDriftError("WB Feedbacks API response missing data.feedbacks list", provider="wb")
            for row in rows:
                if not isinstance(row, dict):
                    continue
                details = row.get("productDetails")
                row_imt = (
                    R.coerce_int(details.get("imtId")) if isinstance(details, dict) else R.coerce_int(row.get("imtId"))
                )
                if row_imt == imt_id:
                    pool.append(row)
        if not pool and mode == "auto":
            return (
                None,
                "info:official_api_fallback: imt_id has no feedbacks in authenticated WB seller account; read via public web path",
            )
        if sort_mode == "worst":
            pool.sort(
                key=lambda f: (R.coerce_int(f.get("productValuation")) or 99, -_wb_review_date_ts(f.get("createdDate")))
            )
        elif sort_mode == "best":
            pool.sort(
                key=lambda f: (
                    -(R.coerce_int(f.get("productValuation")) or 0),
                    -_wb_review_date_ts(f.get("createdDate")),
                )
            )
        else:
            pool.sort(key=lambda f: -_wb_review_date_ts(f.get("createdDate")))
        feedback_items = [
            WbReviewItem(
                rating=R.coerce_int(f.get("productValuation")),
                text=_decode_mojibake(f.get("text", ""))[:1500],
                pros=_decode_mojibake(f.get("pros", ""))[:500],
                cons=_decode_mojibake(f.get("cons", ""))[:500],
                date=str(f.get("createdDate") or f.get("date") or "") or None,
            )
            for f in pool[:limit]
        ]
        warnings = R.validate_review_block(
            {
                "returned": len(feedback_items),
                "feedbacks": [item.model_dump() for item in feedback_items],
                "feedback_count": None,
            }
        )
        warnings.append(_SCOPE_NOTE)
        warnings.append(
            "info:official_api_partial_reviews: WB Feedbacks API scanned up to 5000 answered + 5000 unanswered "
            "store-wide feedbacks filtered by imtId; feedback_count is omitted"
        )
        return (
            WbReviewsResponse(
                imt_id=imt_id,
                sort=sort_mode,
                pool_size=len(pool),
                feedback_count=None,
                valuation=None,
                valuation_distribution=None,
                feedbacks=feedback_items,
                host_used="feedbacks-api.wildberries.ru",
                meta=MetaOut(
                    source="wb_reviews",
                    healthy=not R.health_warnings(warnings),
                    warnings=warnings,
                    source_tier="official_api",
                ),
            ),
            None,
        )
    except ConnectorError as exc:
        raise_tool_error(exc)


async def try_questions(
    settings: WBSettings,
    imt_id: int,
    limit: int,
    skip: int,
    answered_only: bool,
    *,
    proxy: str | None,
) -> tuple[WbQuestionsResponse | None, str | None]:
    """Attempt wb_questions via WB Seller Questions API."""
    try:
        mode, token = _resolve(settings)
        if not should_use_official(mode, bool(token), provider="wb", env_hint="WB_API_KEY"):
            return None, None
        headers = {"Authorization": token}
        client = _build_client(timeout_s=settings.timeout, proxy=proxy)
        states = ("true",) if answered_only else ("true", "false")
        matched: list[dict[str, Any]] = []
        for answered in states:
            resp = await request_json(
                "GET",
                _QUESTIONS_URL,
                allowed_hosts=OFFICIAL_HOSTS,
                provider="wb",
                headers=headers,
                params={"isAnswered": answered, "take": 5000, "skip": 0, "order": "dateDesc"},
                timeout_s=settings.timeout,
                max_bytes=settings.max_body_bytes,
                retries=settings.net_retries,
                backoff_s=settings.net_backoff_s,
                proxy=proxy,
                client=client,
                extra_secrets=(token,),
            )
            if not isinstance(resp.data, dict) or not isinstance(resp.data.get("data"), dict):
                raise ParserDriftError("WB Questions API response missing data object", provider="wb")
            rows = resp.data["data"].get("questions")
            if not isinstance(rows, list):
                raise ParserDriftError("WB Questions API response missing data.questions list", provider="wb")
            for raw in rows:
                if not isinstance(raw, dict):
                    continue
                details = raw.get("productDetails")
                row_imt = (
                    R.coerce_int(details.get("imtId")) if isinstance(details, dict) else R.coerce_int(raw.get("imtId"))
                )
                if row_imt == imt_id:
                    matched.append(raw)
        if not matched and mode == "auto":
            return (
                None,
                "info:official_api_fallback: imt_id has no questions in authenticated WB seller account; read via public web path",
            )
        page_rows = matched[skip : skip + limit]
        items: list[WbQuestionItem] = []
        for raw in page_rows:
            ans = raw.get("answer")
            ans_dict = ans if isinstance(ans, dict) else {}
            ans_text = _normalise_ws(_decode_mojibake(ans_dict.get("text")))
            details = raw.get("productDetails")
            row_nm = R.coerce_int(details.get("nmId")) if isinstance(details, dict) else R.coerce_int(raw.get("nmId"))
            items.append(
                WbQuestionItem(
                    question_id=str(raw.get("id") or ""),
                    text=_normalise_ws(_decode_mojibake(raw.get("text")))[:1500],
                    date=raw.get("createdDate"),
                    answered=bool(ans_text),
                    answer_text=ans_text[:1500],
                    answer_date=ans_dict.get("createDate"),
                    nm_id=row_nm,
                )
            )
        warnings = [_SCOPE_NOTE]
        return (
            WbQuestionsResponse(
                imt_id=imt_id,
                total_available=len(matched),
                returned=len(items),
                skip=skip,
                answered_count=sum(1 for q in items if q.answered),
                has_more=(skip + len(items)) < len(matched),
                questions=items,
                meta=MetaOut(
                    source="wb_questions",
                    healthy=True,
                    warnings=warnings,
                    source_tier="official_api",
                ),
            ),
            None,
        )
    except ConnectorError as exc:
        raise_tool_error(exc)


async def try_search(
    settings: WBSettings,
    query: str,
    dest: str,
    page: int,
    *,
    proxy: str | None,
) -> tuple[WbSearchResponse | WbNoResultsResponse | None, str | None]:
    """Handle wb_search routing: public in auto mode, seller-catalog-only in official mode."""
    try:
        mode, token = _resolve(settings)
        if not should_use_official(mode, bool(token), provider="wb", env_hint="WB_API_KEY"):
            return None, None
        if mode == "auto":
            return (
                None,
                "info:official_api_unsupported: WB official API searches only the authenticated seller's own cards, "
                "not the public marketplace; used public web search",
            )
        cards = await _fetch_cards(settings, token, proxy=proxy, text_search=query.strip())
        seller_note = (
            "info:official_api_seller_catalog_only: WB official API searched only the authenticated seller's own "
            "cards, not the public marketplace"
        )
        page_size = 100
        start = (page - 1) * page_size
        page_cards = cards[start : start + page_size]
        if not page_cards:
            return (
                WbNoResultsResponse(
                    query=query,
                    page=page,
                    total_ids=len(cards),
                    meta=MetaOut(source="wb_search", healthy=True, warnings=[seller_note], source_tier="official_api"),
                ),
                None,
            )
        goods_by_nm = await _fetch_prices_map(settings, token, proxy=proxy)
        item_dicts = [_card_to_item(c, goods_by_nm) for c in page_cards]
        warnings = R.validate_items(item_dicts, require_title=True)
        warnings.extend([seller_note, _STOCK_NOTE])
        return (
            WbSearchResponse(
                query=query,
                page=page,
                page_size=page_size,
                total_ids=len(cards),
                count=len(item_dicts),
                items=[WbCardItem(**d) for d in item_dicts],
                meta=MetaOut(
                    source="wb_search",
                    healthy=not R.health_warnings(warnings),
                    warnings=warnings,
                    source_tier="official_api",
                ),
            ),
            None,
        )
    except ConnectorError as exc:
        raise_tool_error(exc)


# END_BLOCK_PUBLIC_ADAPTERS
