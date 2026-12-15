"""Read one operator-selected public Ozon product already displayed in Chrome."""
# START_MODULE_CONTRACT
# PURPOSE: Project the selected card's public offer and About Store tooltip without navigation.
# SCOPE: Explicit process opt-in, loopback only, no startup, clicks, requests or cache.
# DEPENDS: M-CHROME-CDP, M-OZON-SELLER, M-ERRORS, M-OFFICIAL-API.
# LINKS: M-OZON-OPEN-CARD; R-OZON-SELLER.open-card; R-NO-PERSONAL-DATA.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# selected_sku: Validate the process opt-in independently of tool arguments.
# _matches: Admit only the selected Ozon product page.
# _snapshot: Read one matched page and discard driver diagnostics.
# read: Validate product identity and reconcile explicit IDs afresh.
# card_payload: Pass the selected public fields to the standard card parser.
# END_MODULE_MAP

from __future__ import annotations

import asyncio
import os
import re
from typing import Any
from urllib.parse import urlsplit

from fastmcp.exceptions import ToolError
from mcp_core.challenge import detect_challenge_url
from mcp_core.errors import (
    BadRequestError,
    ChallengeRequiredError,
    NotFoundError,
    ParserDriftError,
    TransportDownError,
    raise_tool_error,
)
from mcp_core.official_api import resolve_api_mode
from mcp_core.transport import chrome_cdp

from ozon_connector.seller import card_seller_id

TIER = "cdp_open_card"

# State on a single loaded document, never page globals, storage, or network traffic.
# Only the current seller's exact public widget paths can supply an ID. Never
# invoke any action or follow a seller link. Recheck the rendered offer against
# the initial state to reject stale widgets after a client-side product change.
EXTRACT = r"""({sku, disclosure}) => {
    const matches = url => url.origin === 'https://www.ozon.ru' &&
        url.pathname.match(/^\/product\/(?:[^/]*-)?([0-9]+)\/?$/)?.[1] === sku;
    if (!matches(location)) return null;
    const text = el => (el?.innerText ?? el?.textContent ?? '').trim();
    const displayed = text(document.body);
    if (/Доступ ограничен|Подтвердите, что вы не робот|Проверка безопасности/i.test(displayed.slice(0, 800)))
        return {challenge: true};
    const canonical = document.querySelector('link[rel=canonical]')?.href;
    if (!canonical || !matches(new URL(canonical))) return null;
    const states = key => Array.from(document.querySelectorAll('[id^="state-' + key + '-"][data-state]'), el => {
        const raw = el.getAttribute('data-state');
        if (raw.length > 262144) return null;
        try { return JSON.parse(raw); } catch { return null; }
    });
    const one = key => {
        const rows = states(key);
        return rows.length === 1 ? rows[0] : null;
    };
    const sticky = one('webStickyProducts'), heading = one('webProductHeading');
    const current = one('webCurrentSeller'), price = one('webPrice');
    const name = sticky?.seller?.name;
    if (typeof name !== 'string' || name.length > 240 || typeof heading?.title !== 'string') return null;
    if (current?.sellerCell?.name && current.sellerCell.name !== name) return null;
    const links = [sticky.seller.link, heading.seller?.link, current?.sellerCell?.link].filter(Boolean);
    if (new Set(links).size > 1) return null;
    if (String(sticky?.sku) !== sku || !heading?.title || heading.title !== text(document.querySelector('h1')) ||
        sticky.name !== heading.title || !name || current?.sellerCell?.centerBlock?.title?.text !== name ||
        !displayed.includes(name) || !displayed.includes('О магазине') ||
        (heading.seller?.name && heading.seller.name !== name)) return null;
    const ids = [];
    function collect(obj, keys) {
        for (const k of keys) if (obj && Object.hasOwn(obj, k)) {
            const v = obj[k];
            ids.push(typeof v === 'string' && v.length <= 19 || Number.isSafeInteger(v) ? v : null);
        }
    }
    for (const source of [sticky.seller, heading.seller]) collect(source, ['sellerId', 'id']);
    collect(current.sellerCell, ['sellerId']);
    const badge = current.header?.badge;
    for (const entry of [badge?.subscribed, badge?.unsubscribed]) collect(entry?.common?.action?.params, ['sellerId']);
    const compact = s => String(s).replace(/\s/g, '');
    const shown = compact(text(document.querySelector('[data-widget="webPrice"]')));
    const amounts = new Set(shown.match(/[0-9]+(?:[,.][0-9]+)?₽/g) || []);
    if (!price?.price || !amounts.has(compact(price.price)) || typeof price.isAvailable !== 'boolean') return null;
    const buy = Array.from(document.querySelectorAll('[data-widget="webAddToCart"]'))
        .some(el => /в корзину|купить/i.test(text(el)));
    if (price.isAvailable !== buy) return null;
    const offer = {price: price.price, isAvailable: price.isAvailable};
    for (const k of ['cardPrice','originalPrice']) if (price[k] && amounts.has(compact(price[k]))) offer[k] = price[k];
    const duty = states('webIconWithText').find(x => x?.params?.mode === 'customsDuty');
    if (!duty && /таможенн(?:ый|ую|ая)\s+(?:плат[её]ж|пошлин)/i.test(displayed)) return null;
    const result = {sku, title: heading.title, ids, name, price: offer};
    if (duty) result.duty = {params: {mode:'customsDuty'}, textRs: (duty.textRs || [])
        .filter(x => typeof x?.content === 'string' && x.content.includes('₽')).map(x => ({content:x.content}))};
    if (disclosure) {
        const about = (current.trustFactors || []).filter(x =>
            x?.title?.text === 'О магазине' && x.tooltip?.title?.text === 'О магазине');
        if (about.length !== 1) return null;
        const lines = [''];
        for (const atom of about[0].tooltip.subtitle) {
            if (atom.type === 'newLine') lines.push('');
            else if (atom.type === 'text' && typeof atom.content === 'string') lines[lines.length-1] += atom.content;
            else return null;
        }
        result.about = lines.map(s => s.trim()).filter(Boolean).filter((s,i) =>
            !i || /^(?:ИНН|КПП|ОГРН(?:ИП)?|УНП|БИН|USCC|ООО|ИП|АО|ПАО|ОАО|ЗАО|Полное наименование|Full legal name)(?:[\s:：№]|$)/i.test(s)
            || / FZCO$/i.test(s));
    }
    return JSON.stringify(result).length <= 8192 ? result : null;
}"""


def selected_sku(api_mode: str) -> str | None:
    sku = os.environ.get("OZON_OPEN_CARD_SKU")
    if sku is None:
        return None
    try:
        web = resolve_api_mode(api_mode, "OZON_API_MODE") == "web"
    except BadRequestError:
        web = False
    if not web or not chrome_cdp.CDP_IS_LOOPBACK or not re.fullmatch("[1-9][0-9]{0,18}", sku):
        raise_tool_error(BadRequestError("Open card requires a positive SKU, OZON_API_MODE=web and loopback Chrome"))
    return sku


def _matches(url: str, sku: str) -> bool:
    parts = urlsplit(url)
    return bool(
        parts.scheme == "https"
        and parts.netloc == "www.ozon.ru"
        and re.fullmatch(rf"/product/(?:[^/]*-)?{sku}/?", parts.path)
        and not detect_challenge_url(url)
    )


async def _snapshot(sku: str, disclosure: bool) -> Any:
    try:
        async with asyncio.timeout(20), chrome_cdp._attach_browser() as browser:
            pages = [p for p in browser.contexts[0].pages if _matches(p.url, sku)]
            if not pages:
                raise_tool_error(NotFoundError("Selected Ozon product tab is not open", provider="ozon"))
            if len(pages) != 1:
                raise_tool_error(BadRequestError("Multiple Ozon tabs match the selected product"))
            page = pages[0]
            before = page.url
            result = await page.evaluate(EXTRACT, {"sku": sku, "disclosure": disclosure})
            return result if page.url == before else None
    except ToolError:
        raise
    except Exception:
        # Browser exceptions can quote page data.
        pass
    raise_tool_error(TransportDownError("Cannot read the selected Ozon tab", provider="ozon"))


async def read(sku: str, *, seller_id: int | None = None) -> dict[str, Any]:
    row = await _snapshot(sku, seller_id is not None)
    if isinstance(row, dict) and row.get("challenge"):
        raise_tool_error(ChallengeRequiredError("Ozon product tab requires verification", provider="ozon"))
    if not isinstance(row, dict) or row.get("sku") != sku or not isinstance(row.get("ids"), list):
        raise_tool_error(ParserDriftError("Cannot verify the selected Ozon product", provider="ozon"))
    if (
        not isinstance(row.get("name"), str)
        or not isinstance(row.get("title"), str)
        or not isinstance(row.get("price"), dict)
    ):
        raise_tool_error(ParserDriftError("Missing public Ozon offer fields", provider="ozon"))
    current = card_seller_id(*[{"sellerId": v} for v in row["ids"]])
    if seller_id is not None and current != seller_id:
        raise_tool_error(NotFoundError("Selected card has no matching unambiguous seller", provider="ozon"))
    row["seller_id"] = current
    return row


async def card_payload(selected: str, requested: str) -> dict[str, Any]:
    if selected != requested:
        raise_tool_error(BadRequestError("Requested SKU differs from the selected Ozon tab"))
    row = await read(selected)
    widgets = {
        "webProductHeading": {
            "title": row["title"],
            "seller": {"name": row["name"], "sellerId": row["seller_id"]},
        },
        "webPrice": row["price"],
    }
    if row.get("duty"):
        widgets["webIconWithText"] = row["duty"]
    return {"widgetStates": widgets}
