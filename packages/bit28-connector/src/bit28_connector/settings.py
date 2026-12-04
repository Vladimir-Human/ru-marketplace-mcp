"""28BIT.ru connector settings (env prefix ``BIT28_``).

No credentials: 28BIT's public Webasyst/Shop-Script catalog pages need none.
Everything here is operational — timeouts, politeness gap, body cap, retries,
cache TTL, proxy and selfcheck canary query.
"""
# START_MODULE_CONTRACT
# PURPOSE: Load operational environment settings for bit28-connector without secrets.
# SCOPE: Timeouts, polite pacing, body caps, retries, TTL cache, optional proxy and canary query.
# DEPENDS: pydantic, pydantic_settings; stdlib functools.
# LINKS: M-BIT28; R-CREDENTIALS; R-TRANSPORT.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# Bit28Settings: Env-prefixed operational configuration for 28BIT HTTP reads.
# get_settings: Cached settings loader.
# END_MODULE_MAP

from __future__ import annotations

from functools import lru_cache

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


# START_BLOCK_SETTINGS
class Bit28Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="BIT28_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    timeout: float = Field(
        default=30.0,
        gt=0,
        description="Per-request HTTP timeout in seconds (cards are ~530 KB).",
    )
    min_gap: float = Field(
        default=1.5,
        ge=0,
        description="Minimum seconds between requests to 28bit.ru.",
    )
    max_body_bytes: int = Field(
        default=5_000_000,
        gt=0,
        description="Hard cap on streamed response body bytes (search and card pages reach ~560 KB).",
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
def get_settings() -> Bit28Settings:
    return Bit28Settings()


# END_BLOCK_SETTINGS
