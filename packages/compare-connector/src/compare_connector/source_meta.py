"""Pure static compare-connector source metadata (card argument names and notes)."""

# START_MODULE_CONTRACT
# PURPOSE: Keep per-source card parameter names and compare_sources notes outside compare_connector.server.
# SCOPE: Pure static lookup tables and pure note-dict builder; zero runtime I/O or connector imports.
# DEPENDS: stdlib collections.abc.
# LINKS: M-COMPARE-SOURCE-META; M-COMPARE; R-COMPARE-SOURCE-SELECTION.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# CARD_ARG_NAMES: Single-string card-tool parameter name per compare source (beyond special-cased WB/Yandex/Detmir).
# STATIC_SOURCE_NOTES: Static compare_sources notes keyed by canonical source name.
# build_source_notes: Compose the compare_sources notes mapping with dynamic detsky_mir install state.
# END_MODULE_MAP

from __future__ import annotations

from collections.abc import Collection

__all__ = ["CARD_ARG_NAMES", "STATIC_SOURCE_NOTES", "build_source_notes"]

CARD_ARG_NAMES: dict[str, str] = {
    "ozon": "sku_or_path",
    "avito": "item_id_or_url",
    "taobao": "item_id_or_url",
    "megamarket": "item_id_or_url",
    "lamoda": "sku_or_url",
    "dns": "product_url",
    "citilink": "product_url",
    "aliexpress": "item_id_or_url",
    "regard": "product_id_or_url",
    "compday": "product_id_or_url",
    "bit28": "product_id_or_url",
    "mvideo": "product_url",
    "eldorado": "product_url",
    "priceru": "item_id_or_url",
    "youla": "item_id_or_url",
    "kns": "slug_or_url",
    "nix": "good_id_or_url",
    "onlinetrade": "product_id_or_url",
    "vkusvill": "slug_or_url",
    "globus": "product_id_or_url",
    "magnit": "product_id_or_url",
    "lenta": "product_id_or_url",
    "auchan": "slug_or_url",
    "metro": "item_id_or_url",
    "pyaterochka": "product_id_or_url",
    "perekrestok": "product_id_or_url",
    "av": "product_id_or_url",
    "dixy": "product_slug_or_url",
    "lavka": "product_id_or_url",
    "yandex_eda": "product_id_or_url",
    "uteka": "product_id_or_url",
    "zdravcity": "alias_or_url",
    "eapteka": "goods_id_or_url",
    "apteka": "product_id_or_url",
    "chitaigorod": "product_id_or_url",
    "petrovich": "product_id_or_url",
    "vseinstrumenti": "product_id_or_url",
    "goldapple": "item_id_or_url",
    "domlenta": "product_id_or_url",
    "baucenter": "article_or_url",
    "maxidom": "product_id_or_url",
    "lemanapro": "product_id_or_url",
    "plati": "product_id_or_url",
    "ggsel": "product_id_or_url",
    "wmcentre": "product_id_or_url",
    "funpay": "offer_id_or_url",
    "playerok": "item_id_or_url",
}

STATIC_SOURCE_NOTES: dict[str, str] = {
    "ozon": "requires curl_cffi and, when Cloudflare challenges, a logged-in Chrome on the CDP port",
    "yandex_market": "reports both an everyday price and a conditional Yandex Pay (earlier Plus) price",
    "taobao": "reports yuan prices and is never ranked against rubles",
    "megamarket": "reachable only through the operator's Chrome (ServicePipe)",
    "lamoda": "search through the operator's Chrome; cards via anonymous GraphQL",
    "dns": "reachable only through the operator's Chrome (Qrator)",
    "citilink": "reachable only through the operator's Chrome (Qrator)",
    "aliexpress": (
        "reachable only through the operator's Chrome (x5sec); a challenged session "
        "surfaces as a transport error, and coupon prices are reported as warnings, "
        "never ranked as plain rubles"
    ),
    "regard": "anonymous HTTP — Moscow PC hardware & electronics specialist",
    "compday": "anonymous HTTP — Moscow PC hardware; search shows cash price, one card read ranks everyday card price",
    "bit28": "anonymous HTTP — Moscow PC hardware; individual checkout is cash-only (never ranked against everyday prices)",
    "mvideo": "anonymous HTTP BFF (Moscow default region; regular price only, M.Club bonuses excluded)",
    "eldorado": "anonymous HTTP single-fetch data (regular price only, M.Club bonuses excluded)",
    "priceru": "anonymous HTTP — Russian price aggregator (/v4/ JSON API; multi-shop ranges stay unranked until verified via priceru_card)",
    "youla": "anonymous HTTP — Russian classifieds (condition_on_card=True prevents silent used wins)",
    "kns": "anonymous HTTP — Moscow PC hardware discounter (everyday price ranks; club price stays conditional)",
    "nix": "anonymous HTTP — Moscow PC hardware supermarket (everyday Moscow retail price ranks; superprice stays conditional)",
    "onlinetrade": "needs your Chrome — ServicePipe (cp1251 search; ON-club prices kept conditional)",
    "vkusvill": "anonymous HTTP — Russian fresh grocery catalog (everyday single-unit price ranks; multi-buy and green/loyalty prices kept separate)",
    "globus": "anonymous HTTPS — Globus hypermarket groceries (everyday price ranks; Мой Глобус card and bulk prices kept separate)",
    "magnit": "anonymous HTTP webgate v2 — Russian grocery retail (everyday price ranks; 'По карте' loyalty prices kept conditional)",
    "lenta": "needs your Chrome — Qrator PoW (auto-clears, no login; everyday priceRegular ranks, 'Карта №1' kept conditional)",
    "auchan": "anonymous HTTP — Russian grocery hypermarket (/v1/ JSON API; 'Карта АШАН' and per-100g deli quotes kept separate)",
    "metro": "anonymous HTTP — Metro Cash & Carry Russia (Supergraph GraphQL; single-unit online price ranks, wholesale tiers kept separate)",
    "pyaterochka": "needs your Chrome — ServicePipe (Pyaterochka 5ka.ru grocery; everyday price ranks, Х5 Клуб/multi-buy kept conditional)",
    "perekrestok": "needs your Chrome — ServicePipe (Perekrestok grocery; everyday price ranks, Х5 Клуб/multi-buy kept conditional)",
    "av": "needs your Chrome — ServicePipe (Azbuka Vkusa grocery; Vkusomania loyalty prices kept separate)",
    "dixy": "needs your Chrome — Qrator (Dixy grocery; Klub Druzey Dixy card prices kept separate)",
    "lavka": "anonymous HTTP — Yandex Lavka express grocery delivery (everyday price ranks; first-order and Plus/Pay prices kept separate)",
    "yandex_eda": "anonymous HTTP retail multi-store search + warm Chrome CDP cards (business='shop' only; Plus/Pay prices kept separate)",
    "uteka": "anonymous HTTP — Russian pharmacy price aggregator (search ranges stay unranked; concrete single-pharmacy quotes via uteka_card)",
    "zdravcity": "anonymous HTTP — Russian online pharmacy (warehouse order price ranks; in-pharmacy booking-only prices kept conditional)",
    "eapteka": "anonymous HTTP — Sber EApteka Bitrix SSR pharmacy catalog (everyday price ranks; conditional personal prices kept separate)",
    "apteka": "needs your Chrome — Qrator 432 on HTTP (single-pack prices rank; multi-variant 'от X ₽' tiles stay non-ranking)",
    "chitaigorod": "anonymous HTTP — Chitai-gorod books & stationery JSON:API (regular price ranks; bonus points/offline reserve kept separate)",
    "petrovich": "needs your Chrome — Qrator JS check (everyday retail price ranks; 'Карта Петрович' club prices kept conditional)",
    "vseinstrumenti": "needs your Chrome — ServicePipe (DIY, tools & hardware; OOS historical 'Последняя цена' excluded)",
    "goldapple": "needs your Chrome — device-check + in-page GET JSON (beauty; everyday price ranks, loyalty-card prices kept separate)",
    "domlenta": "anonymous HTTP — DOM Лента / ex-OBI DIY JSON API (everyday RUB price with explicit DIY units; club prices kept separate)",
    "baucenter": "anonymous HTTP — Baucenter DIY Next.js SSR (dual-unit flooring/paint prices labeled; club prices kept separate)",
    "maxidom": "anonymous HTTP — Maxidom DIY Bitrix SSR (everyday price ranks; Maxidom card discounts kept conditional)",
    "lemanapro": "needs your Chrome — QRATOR 401 on HTTP (Lemana PRO DIY catalog; dual units labeled, Pro/club prices kept separate)",
    "plati": "anonymous HTTP — Digiseller/Plati.market digital goods JSON API (RUB only; offline-activation/shared-account/rental traps tagged)",
    "ggsel": "anonymous HTTP — GGSel digital goods JSON API (RUB price_wmr only; delivery traps tagged, dummy price=0 ignored)",
    "wmcentre": "anonymous HTTP — WMCentre digital goods SSR HTML (wmcentre.net -> wmcentre.su; RUB only, delivery traps tagged)",
    "funpay": "anonymous HTTP — FunPay C2C gaming exchange (RUB only; zero seller PII, lots & per-unit chips)",
    "playerok": "anonymous HTTP — Playerok C2C gaming marketplace (RUB only; zero seller PII, delivery traps tagged)",
}


def build_source_notes(installed: Collection[str], deselected: Collection[str]) -> dict[str, str]:
    """Return the compare_sources notes dict with dynamic detsky_mir availability."""
    detsky_mir_note = (
        "installed for direct card/category lookups but excluded from text comparison — "
        "its API has no working text search"
        if "detsky_mir" in installed
        else ("deselected by MARKETPLACE_SOURCES" if "detsky_mir" in deselected else "not installed")
    )
    return {"detsky_mir": detsky_mir_note, **STATIC_SOURCE_NOTES}
