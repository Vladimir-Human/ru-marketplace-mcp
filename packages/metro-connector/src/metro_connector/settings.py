"""Metro connector settings (env prefix ``METRO_``).

No credentials: supergraph.metro-cc.ru/graphql catalog, product, and review
queries need none. Everything here is operational — default Metro TC storeId
(10 = Moscow default), timeouts, politeness gap, body caps, cache TTL, optional
proxy, and the selfcheck canary query.
"""
# START_MODULE_CONTRACT
# PURPOSE: Load operational configuration for the Metro connector from env/defaults.
# SCOPE: Store selection, timeouts, polite pacing, body cap, retries, TTL cache, optional proxy, selfcheck query.
# DEPENDS: functools.lru_cache; pydantic Field/SecretStr; pydantic_settings BaseSettings.
# LINKS: M-METRO; R-CREDENTIALS; R-TRANSPORT.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# MetroSettings: Operational settings with env prefix METRO_.
# get_settings: Cached singleton settings loader.
# END_MODULE_MAP

from __future__ import annotations

from functools import lru_cache

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


# START_BLOCK_SETTINGS
class MetroSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="METRO_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    store_id: int = Field(
        default=10,
        ge=1,
        le=99999,
        description="Default Metro TC storeId (10 = Moscow default trade center).",
    )
    timeout: float = Field(
        default=25.0,
        gt=0,
        description="Per-request HTTP timeout in seconds.",
    )
    min_gap: float = Field(
        default=1.5,
        ge=0,
        description="Minimum seconds between requests to supergraph.metro-cc.ru.",
    )
    max_body_bytes: int = Field(
        default=6_000_000,
        gt=0,
        description="Hard streaming byte cap on a single HTTP response body.",
    )
    net_retries: int = Field(
        default=2,
        ge=0,
        le=5,
        description="Bounded retries after the first attempt for transport errors and 502/503/504.",
    )
    net_backoff_s: float = Field(
        default=1.0,
        ge=0,
        description="Base backoff delay in seconds between retries; doubles per attempt.",
    )
    cache_ttl: float = Field(
        default=180.0,
        ge=0,
        description="Seconds to cache validated GraphQL payloads in memory. 0 disables caching.",
    )
    proxy: SecretStr = Field(
        default=SecretStr(""),
        description=(
            "Optional proxy URL. Empty honours HTTPS_PROXY/ALL_PROXY. "
            "Stored as SecretStr so credentials never appear in repr or logs."
        ),
    )
    selfcheck_query: str = Field(
        default="молоко 3.2%",
        min_length=2,
        description="Baseline grocery search query for the drift canary.",
    )


@lru_cache(maxsize=1)
def get_settings() -> MetroSettings:
    return MetroSettings()


# END_BLOCK_SETTINGS
