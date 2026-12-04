"""Pydantic output models for the FunPay.com MCP connector.

FunPay is a digital & gaming C2C exchange organized by game and section
(``/lots/<id>/`` for keys, gifts, accounts, offline activations and services;
``/chips/<id>/`` for per-unit game currency). Personal seller handles, user
ids, avatars, online status, profile URLs and buyer review author names are
never exposed (``R-NO-PERSONAL-DATA``). Non-RUB quotes populate
``price_native`` + ``currency`` and leave ``price_rub=None``.
"""
# START_MODULE_CONTRACT
# PURPOSE: Define typed FunPay game/section search, offer card and tri-state selfcheck schemas without personal data.
# SCOPE: Digital C2C price/currency/delivery/stock/aggregate-rating models; zero personal identity fields.
# DEPENDS: mcp_core.models; pydantic; stdlib typing.
# LINKS: M-FUNPAY-MODELS; M-FUNPAY; M-FUNPAY-PARSER; M-MODELS; R-FUNPAY-CONNECTOR; R-NO-FABRICATION; R-NO-PERSONAL-DATA.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# MetaOut: Shared provenance envelope carrying source, health and warnings.
# FunpaySectionRefOut: One FunPay game section (/lots/<id>/ or /chips/<id>/).
# FunpayGameMatchOut: One matched FunPay game with its catalog sections.
# FunpaySearchItemOut: One parsed FunPay lot or currency offer row without personal seller identity.
# FunpaySearchResponse: Game/section search response with matched sections and filtered offers.
# FunpayParamOut: One structured offer parameter row (label + value).
# FunpayCardResponse: Full FunPay offer card with verified id, currency discipline, delivery clarity and aggregate rating.
# FunpaySelfcheckEntry / FunpaySelfcheckResponse: Tri-state CLI-only drift canary output.
# END_MODULE_MAP

from __future__ import annotations

from typing import Literal

from mcp_core.models import MetaOutBase, SelfCheckEntryBase, SelfCheckResponseBase
from mcp_core.sources import MARKETPLACE_PRICE_WORDING
from pydantic import BaseModel, ConfigDict, Field


# START_BLOCK_OUTPUT_MODELS
class MetaOut(MetaOutBase):
    """FunPay carries the shared provenance envelope unchanged."""


class FunpaySectionRefOut(BaseModel):
    section_id: int = Field(description="Numeric FunPay section id used in /lots/<id>/ or /chips/<id>/.")
    section_type: Literal["lots", "chips"] = Field(
        description="'lots' for digital items/keys/accounts/services, 'chips' for per-unit game currency."
    )
    category: str = Field(description="FunPay section category label (e.g. 'Ключи', 'Аккаунты', 'Кинары').")
    url: str = Field(default="", description="Canonical https://funpay.com/{lots|chips}/{section_id}/ URL.")


class FunpayGameMatchOut(BaseModel):
    game_id: int | None = Field(default=None, description="Numeric FunPay game id from data-id, if present.")
    game: str = Field(description="Game or platform title reported by FunPay (e.g. 'Steam', 'Cyberpunk 2077').")
    sections: list[FunpaySectionRefOut] = Field(
        default_factory=list,
        description="Available FunPay sections under this game (pass section_id + section_type to funpay_search).",
    )


class FunpaySearchItemOut(BaseModel):
    offer_id: str = Field(default="", description="FunPay offer id (numeric for lots, dash-separated for chips).")
    offer_kind: Literal["lots", "chips"] = Field(
        default="lots", description="Offer family: 'lots' or 'chips' (game currency)."
    )
    title: str | None = Field(default=None, description="Offer short description or synthesized chips summary.")
    price_rub: float | None = Field(
        default=None,
        description=(
            "Buyer-payable minimum price in genuine RUB only. None for non-RUB quotes (USD/EUR/UAH/KZT), "
            "missing, zero or out-of-stock offers — never 0."
        ),
    )
    price_native: float | None = Field(
        default=None,
        description="Buyer-payable minimum price in FunPay's displayed currency (matches price_rub when RUB); never 0.",
    )
    currency: str | None = Field(
        default=None,
        description="ISO-4217 currency code of the displayed quote ('RUB', 'USD', 'EUR', 'UAH', 'KZT'), else None.",
    )
    unit_label: str | None = Field(
        default=None,
        description=(
            "Pricing unit for per-unit game currency (/chips/, e.g. '1кк' or '1000'); None for single-unit lot offers. "
            "Never confuse a per-unit currency quote with a full game key price."
        ),
    )
    game: str | None = Field(default=None, description="Game or platform title from FunPay breadcrumb.")
    category: str | None = Field(
        default=None,
        description="FunPay section category (e.g. 'Ключи', 'Аккаунты', 'Оффлайн активации', 'Кинары').",
    )
    section_id: int | None = Field(default=None, description="FunPay section id this offer belongs to.")
    section_type: Literal["lots", "chips"] | None = Field(default=None, description="Section family ('lots'/'chips').")
    offer_type: str | None = Field(
        default=None, description="Upstream offer subtype when present (e.g. 'Игра', 'DLC')."
    )
    delivery_type: str | None = Field(
        default=None,
        description=(
            "Delivery or fulfillment kind (e.g. 'Цифровой ключ', 'Подарком', 'Оффлайн активация', 'Игровая валюта')."
        ),
    )
    auto_delivery: bool | None = Field(
        default=None, description="True when FunPay marks the offer with automatic instant delivery (data-auto=1)."
    )
    server: str | None = Field(default=None, description="Game server label when present on the listing.")
    side: str | None = Field(default=None, description="Game faction/side label when present on the listing.")
    region: str | None = Field(default=None, description="Activation or account region when stated (e.g. 'Global').")
    stock_amount: str | None = Field(default=None, description="Displayed stock quantity text (e.g. '4000 кк').")
    in_stock: bool | None = Field(
        default=None, description="Whether the listing is currently available (False when stock is explicitly 0)."
    )
    seller_rating: float | None = Field(
        default=None,
        description="Aggregate seller star rating on 0..5 scale when displayed; None when unrated or hidden.",
    )
    seller_review_count: int | None = Field(
        default=None, description="Aggregate seller review count displayed on the listing row."
    )
    is_verified: bool | None = Field(
        default=None, description="Verification badge when explicitly published by FunPay; usually None."
    )
    url: str = Field(default="", description="Canonical https://funpay.com/{lots|chips}/offer?id=... URL.")


class FunpaySearchResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

    status: str = Field(default="success", description="Response status: success or error.")
    query: str = Field(default="", description="Search query or filter text supplied by the caller.")
    resolved_game: str | None = Field(
        default=None, description="FunPay game whose section was fetched to produce items."
    )
    resolved_category: str | None = Field(
        default=None, description="FunPay section category that was fetched to produce items."
    )
    resolved_section_id: int | None = Field(
        default=None, description="FunPay numeric section id that was fetched to produce items."
    )
    resolved_section_type: Literal["lots", "chips"] | None = Field(
        default=None, description="FunPay section family ('lots' or 'chips') that was fetched."
    )
    sort: str = Field(default="default", description="Sort order applied to returned items.")
    count: int = Field(default=0, description="Number of offers returned in items.")
    total_in_section: int = Field(
        default=0, description="Total matching offers in the fetched section before limit truncation."
    )
    matched_games: list[FunpayGameMatchOut] = Field(
        default_factory=list,
        description="FunPay games and sections discovered by promoFilter (use section_id to drill into other sections).",
    )
    items: list[FunpaySearchItemOut] = Field(
        default_factory=list,
        description="Concrete FunPay offers from the resolved section (personal seller handles are never exposed).",
    )
    meta: MetaOut = Field(default_factory=MetaOut, alias="_meta", description="Validation metadata.")


class FunpayParamOut(BaseModel):
    label: str = Field(description="Structured parameter heading as displayed by FunPay.")
    value: str = Field(description="Structured parameter value as displayed by FunPay.")


class FunpayCardResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

    status: str = Field(default="success", description="Response status: success or error.")
    offer_id: str = Field(default="", description="Verified FunPay offer id matching the requested offer.")
    offer_kind: Literal["lots", "chips"] = Field(
        default="lots", description="Offer family: 'lots' or 'chips' (game currency)."
    )
    title: str | None = Field(default=None, description="Short offer title/summary authored by the seller.")
    description: str | None = Field(default=None, description="Detailed offer description authored by the seller.")
    price_rub: float | None = Field(
        default=None,
        description=(
            "Minimum buyer-payable price in genuine RUB only (excludes higher-fee payment methods). "
            "None for non-RUB quotes, missing, zero or out-of-stock offers — never 0."
        ),
    )
    price_native: float | None = Field(
        default=None,
        description="Minimum buyer-payable price in FunPay's displayed currency (matches price_rub when RUB); never 0.",
    )
    currency: str | None = Field(
        default=None,
        description="ISO-4217 currency code of the displayed quote ('RUB', 'USD', 'EUR', 'UAH', 'KZT'), else None.",
    )
    old_price_rub: float | None = Field(
        default=None,
        description=(
            f"Strikethrough price in RUB ({MARKETPLACE_PRICE_WORDING}) if ever displayed on an active offer; "
            "always None on OOS/inactive."
        ),
    )
    unit_label: str | None = Field(
        default=None,
        description="Per-unit currency quote denominator for chips offers (e.g. '1кк'); None for standard lots.",
    )
    game: str | None = Field(default=None, description="Game or platform title from FunPay breadcrumb.")
    category: str | None = Field(
        default=None, description="FunPay section category (e.g. 'Ключи', 'Аккаунты', 'Оффлайн активации', 'Кинары')."
    )
    section_id: int | None = Field(default=None, description="Parent FunPay section id from back-link.")
    section_type: Literal["lots", "chips"] | None = Field(default=None, description="Parent section family.")
    offer_type: str | None = Field(default=None, description="Offer subtype ('Тип предложения', e.g. 'Игра', 'DLC').")
    delivery_type: str | None = Field(
        default=None,
        description="Fulfillment method ('Способ получения', e.g. 'Цифровой ключ', 'Подарком', 'Игровая валюта').",
    )
    auto_delivery: bool | None = Field(
        default=None, description="True when FunPay shows the automatic delivery badge on the offer header."
    )
    server: str | None = Field(default=None, description="Game server ('Сервер') when present.")
    side: str | None = Field(default=None, description="Game faction/side ('Сторона') when present.")
    region: str | None = Field(default=None, description="Activation or account region ('Регион') when present.")
    stock_amount: str | None = Field(default=None, description="Displayed stock quantity ('Наличие', e.g. '3 шт.').")
    availability: Literal["active", "out_of_stock", "inactive", "unknown"] = Field(
        default="unknown",
        description="Offer availability derived strictly from FunPay stock and checkout controls, never seller prose.",
    )
    in_stock: bool | None = Field(
        default=None, description="True when active with stock available, False when out_of_stock/inactive, else None."
    )
    seller_rating: float | None = Field(
        default=None,
        description="Aggregate seller rating on 0..5 scale ('Рейтинг продавца'); None when '?' or unrated.",
    )
    seller_review_count: int | None = Field(
        default=None, description="Aggregate seller review count from the seller rating summary."
    )
    is_verified: bool | None = Field(
        default=None, description="Verification badge when explicitly published by FunPay; usually None."
    )
    params: list[FunpayParamOut] = Field(
        default_factory=list, description="Structured offer parameters from FunPay's param-list."
    )
    url: str = Field(default="", description="Canonical https://funpay.com/{lots|chips}/offer?id=... URL.")
    meta: MetaOut = Field(default_factory=MetaOut, alias="_meta", description="Validation metadata.")


class FunpaySelfcheckEntry(SelfCheckEntryBase):
    """One FunPay selfcheck sub-check verdict."""

    reason: str | None = Field(default=None, description="Machine-readable reason for drift or inconclusive verdicts.")


class FunpaySelfcheckResponse(SelfCheckResponseBase):
    """Tri-state drift canary result for the FunPay connector."""

    connector: str = Field(default="funpay", description="Connector name.")
    checks: dict[str, FunpaySelfcheckEntry] = Field(default_factory=dict, description="Per-endpoint verdicts.")


# END_BLOCK_OUTPUT_MODELS
