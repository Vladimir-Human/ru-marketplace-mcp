"""WB connector settings (pydantic-settings BaseSettings, env_prefix='WB_').

All tunable parameters are configurable via environment variables with a WB_
prefix, e.g. WB_TIMEOUT, WB_WALL_TIMEOUT, WB_MIN_GAP, WB_DEFAULT_DEST,
WB_MAX_BODY_BYTES, WB_NET_RETRIES, WB_NET_BACKOFF_S, WB_CACHE_TTL, WB_PROXY,
WB_TRANSPORT, WB_DOM_FALLBACK, WB_DOM_WAIT_S, WB_DOM_MIN_GAP, WB_DOM_SETTLE_MS,
WB_DOM_STORE_WAIT_S, WB_DOM_OFFERS_WAIT_S, WB_DOM_MAX_CARDS.

WB public catalog APIs need no credentials, so this settings object holds only
operational knobs — timeouts, rate-limit gap, retry budget, body-size cap, cache
TTL, and proxy.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class WBSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="WB_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    timeout: float = Field(
        default=15.0,
        gt=0,
        description="Per-request HTTP timeout in seconds (connect+read combined).",
    )
    wall_timeout: float = Field(
        default=45.0,
        gt=0,
        description="Whole-request wall-clock budget in seconds, bounding retries.",
    )
    min_gap: float = Field(
        default=1.5,
        ge=0,
        description="Polite gap between WB requests in seconds (residential-IP rate limit).",
    )
    default_dest: str = Field(
        default="-1257786",
        description="Default WB region ID. -1257786 = Moscow. Required for valid prices/stocks.",
    )
    max_body_bytes: int = Field(
        default=52428800,
        ge=1024,
        description="Hard cap on response body bytes (CDN compromise / MITM defense).",
    )
    net_retries: int = Field(
        default=2,
        ge=0,
        le=10,
        description="Transport-level retries after the first try (httpx transport errors only).",
    )
    net_backoff_s: float = Field(
        default=0.8,
        ge=0,
        description="Backoff between transport retries in seconds.",
    )
    cache_ttl: float = Field(
        default=120.0,
        ge=0,
        description="Seconds to cache upstream reads. 0 disables caching. An agent asking price, then reviews, then a comparison hits the same SKU repeatedly.",
    )
    proxy: SecretStr = Field(
        default=SecretStr(""),
        description=(
            "Optional proxy URL. Empty means honour the standard HTTPS_PROXY/ALL_PROXY variables. "
            "May carry user:pass credentials, so it is a SecretStr: repr/dump show '**********', "
            "and only the outbound fetch ever unwraps it."
        ),
    )
    transport: Literal["api", "dom"] = Field(
        default="api",
        description=(
            "How wb_search / wb_card read WB. 'api' = public JSON hosts (card.wb.ru, search.wb.ru). "
            "'dom' = render search and product pages in the operator's scraping-profile Chrome over CDP "
            "and read the text (for installations where the API hosts answer 403)."
        ),
    )
    dom_fallback: bool = Field(
        default=True,
        description=(
            "In 'api' mode, read wb_search / wb_card through the scraping Chrome when WB's API "
            "refuses this address (HTTP 401/403/498 or the edge's HTML wall). Only the refusal "
            "falls back: 429, network errors, parser drift and bad requests keep their own errors. "
            "Set to 0 to restore the API-only behaviour."
        ),
    )
    dom_wait_s: float = Field(
        default=15.0,
        gt=0,
        le=60,
        description="dom transport: how long to wait for WB's automatic browser check and the page to render.",
    )
    dom_min_gap: float = Field(
        default=3.0,
        ge=0,
        description="dom transport: minimum seconds between two WB page navigations.",
    )
    dom_settle_ms: int = Field(
        default=1500,
        ge=0,
        le=10000,
        description="dom transport: fixed wait after navigation before polling the page.",
    )
    dom_store_wait_s: float = Field(
        default=6.0,
        ge=0,
        le=30,
        description="dom transport: extra wait on a product page for the store block after prices render.",
    )
    dom_offers_wait_s: float = Field(
        default=3.0,
        ge=0,
        le=30,
        description="dom transport: extra wait after the store block for «Все N предложений от X ₽».",
    )
    dom_max_cards: int = Field(
        default=5,
        ge=1,
        le=20,
        description="dom transport: max product pages wb_card opens per call (each is a navigation).",
    )
    basket_fallback: str = Field(
        default="basket-28",
        min_length=1,
        pattern=r"^basket-\d+$",
        description="Fallback basket host prefix when SKU vol is not in the lookup table. Must match 'basket-N' pattern.",
    )
    api_key: SecretStr = Field(
        default=SecretStr(""),
        description=(
            "Optional Wildberries Seller API token (WB_API_KEY) supplied at runtime for opt-in read-only "
            "official API access. Empty keeps keyless public access unchanged."
        ),
    )
    api_mode: Literal["auto", "official", "web"] = Field(
        default="auto",
        description=(
            "Official API routing mode (WB_API_MODE): 'auto' uses official API when WB_API_KEY is set and "
            "falls back to web for third-party/public operations, 'official' uses official API only, "
            "'web' forces keyless public access."
        ),
    )


@lru_cache(maxsize=1)
def get_settings() -> WBSettings:
    return WBSettings()
