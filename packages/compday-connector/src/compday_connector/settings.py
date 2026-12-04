"""CompDay.ru connector settings (env prefix ``COMPDAY_``).

No credentials: CompDay's public catalog pages need none. Everything here is
operational — timeouts, politeness gap, response body cap, retries, cache TTL,
proxy and selfcheck canary query.
"""
# START_MODULE_CONTRACT
# PURPOSE: Load operational environment settings for compday-connector without secrets.
# SCOPE: Timeouts, polite pacing, body caps, retries, TTL cache, optional proxy and canary query.
# DEPENDS: pydantic, pydantic_settings; stdlib functools.
# LINKS: M-COMPDAY; R-CREDENTIALS; R-TRANSPORT.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# CompdaySettings: Env-prefixed operational configuration for CompDay HTTP reads.
# get_settings: Cached settings loader.
# END_MODULE_MAP

from __future__ import annotations

from functools import lru_cache

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


# START_BLOCK_SETTINGS
class CompdaySettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="COMPDAY_",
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
        description="Minimum seconds between requests to compday.ru.",
    )
    max_body_bytes: int = Field(
        default=4_000_000,
        gt=0,
        description="Hard cap on streamed response body bytes (search pages reach ~350 KB).",
    )
    net_retries: int = Field(
        default=2,
        ge=0,
        le=5,
        description="Retries after the first attempt for transport errors and 502/503/504.",
    )
    net_backoff_s: float = Field(
        default=0.8,
        ge=0,
        description="Base backoff between retries; doubles per attempt.",
    )
    cache_ttl: float = Field(
        default=180.0,
        ge=0,
        description="Seconds to cache validated upstream HTML reads. 0 disables caching.",
    )
    proxy: SecretStr = Field(
        default=SecretStr(""),
        description=(
            "Optional proxy URL. Empty honours standard HTTPS_PROXY/ALL_PROXY variables. "
            "Wrapped in SecretStr so credentials never leak to logs or repr."
        ),
    )
    selfcheck_query: str = Field(
        default="Ryzen 7 9700X",
        min_length=2,
        description="Baseline hardware query for the drift canary.",
    )


@lru_cache(maxsize=1)
def get_settings() -> CompdaySettings:
    return CompdaySettings()


# END_BLOCK_SETTINGS
