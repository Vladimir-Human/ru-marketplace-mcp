"""Youla.ru connector settings (env prefix ``YOULA_``).

No credentials: Youla's public GraphQL search board and v1 product endpoint
answer anonymous requests. Every setting here is operational — timeouts,
politeness gap, body cap, retries, cache TTL, default city ObjectId (Moscow)
and optional proxy.
"""
# START_MODULE_CONTRACT
# PURPOSE: Load operational Youla.ru connector settings from environment variables.
# SCOPE: Timeouts, pacing, body cap, retries, cache TTL, default city id and SecretStr proxy.
# DEPENDS: functools.lru_cache; pydantic Field/SecretStr; pydantic_settings BaseSettings.
# LINKS: M-YOULA-SETTINGS; M-YOULA; R-CREDENTIALS; R-TRANSPORT.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# YoulaSettings: Validated YOULA_-prefixed operational configuration.
# get_settings: Cached singleton settings loader.
# END_MODULE_MAP

from __future__ import annotations

from functools import lru_cache

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

MOSCOW_CITY_ID = "576d0612d53f3d80945f8b5d"


class YoulaSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="YOULA_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    timeout: float = Field(
        default=25.0,
        gt=0,
        description="Per-request HTTP timeout in seconds.",
    )
    min_gap: float = Field(
        default=1.5,
        ge=0,
        description="Minimum seconds between consecutive Youla requests.",
    )
    max_body_bytes: int = Field(
        default=4_000_000,
        gt=0,
        description="Hard cap on one streamed response body in bytes.",
    )
    net_retries: int = Field(
        default=2,
        ge=0,
        le=5,
        description="Retries after the first attempt on network faults or 502/503/504.",
    )
    net_backoff_s: float = Field(
        default=0.8,
        ge=0,
        description="Base backoff in seconds between retries; doubles per attempt.",
    )
    cache_ttl: float = Field(
        default=120.0,
        ge=0,
        description="Seconds to cache validated upstream reads. 0 disables caching.",
    )
    city_id: str = Field(
        default=MOSCOW_CITY_ID,
        description="Default 24-hex Youla city ObjectId (Moscow by default; empty string searches all Russia).",
    )
    proxy: SecretStr = Field(
        default=SecretStr(""),
        description=(
            "Optional proxy URL. Empty honours standard HTTPS_PROXY/ALL_PROXY variables. "
            "Stored as SecretStr so credentials never leak into repr/dump output."
        ),
    )
    selfcheck_query: str = Field(
        default="ноутбук",
        min_length=2,
        description="Evergreen baseline search query for the drift canary.",
    )


@lru_cache(maxsize=1)
def get_settings() -> YoulaSettings:
    return YoulaSettings()
