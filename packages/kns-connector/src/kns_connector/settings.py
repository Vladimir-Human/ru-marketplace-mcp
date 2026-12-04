"""KNS connector settings (env prefix ``KNS_``).

No credentials: kns.ru public search, catalog and product pages need none.
Everything here is operational — timeouts, politeness gap, body caps, cache TTL,
proxy, and the selfcheck canary query.
"""
# START_MODULE_CONTRACT
# PURPOSE: Load operational configuration for the KNS connector from env/defaults.
# SCOPE: Timeouts, polite pacing, body cap, retries, TTL cache, optional proxy, selfcheck query.
# DEPENDS: functools.lru_cache; pydantic Field/SecretStr; pydantic_settings BaseSettings.
# LINKS: M-KNS; R-CREDENTIALS; R-TRANSPORT.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# KnsSettings: Operational settings with env prefix KNS_.
# get_settings: Cached singleton settings loader.
# END_MODULE_MAP

from __future__ import annotations

from functools import lru_cache

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


# START_BLOCK_SETTINGS
class KnsSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="KNS_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    timeout: float = Field(
        default=30.0,
        gt=0,
        description="Per-request HTTP timeout in seconds.",
    )
    min_gap: float = Field(
        default=1.5,
        ge=0,
        description="Minimum seconds between requests to kns.ru.",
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
        description="Seconds to cache validated HTML pages in memory. 0 disables caching.",
    )
    proxy: SecretStr = Field(
        default=SecretStr(""),
        description=(
            "Optional proxy URL. Empty honours HTTPS_PROXY/ALL_PROXY. "
            "Stored as SecretStr so credentials never appear in repr or logs."
        ),
    )
    selfcheck_query: str = Field(
        default="i5-14600K",
        min_length=2,
        description="Baseline PC hardware search query for the drift canary.",
    )


@lru_cache(maxsize=1)
def get_settings() -> KnsSettings:
    return KnsSettings()


# END_BLOCK_SETTINGS
