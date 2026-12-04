"""Eldorado connector runtime settings (env-driven via ``ELDORADO_`` prefix).

No credentials: Eldorado's React Router single-fetch ``.data`` routes answer
plain anonymous HTTPS without login or browser cookies.
"""
# START_MODULE_CONTRACT
# PURPOSE: Load operational settings for the Eldorado anonymous HTTP connector.
# SCOPE: Timeouts, pacing, body caps, retries, cache TTL, proxy and canary query.
# DEPENDS: pydantic; pydantic_settings; stdlib functools.
# LINKS: M-ELDORADO; R-CREDENTIALS; R-TRANSPORT.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# EldoradoSettings: Env-prefixed operational settings.
# get_settings: Cached settings loader.
# END_MODULE_MAP

from __future__ import annotations

from functools import lru_cache

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


# START_BLOCK_SETTINGS
class EldoradoSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="ELDORADO_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    timeout: float = Field(default=25.0, gt=0, description="Per-request HTTP timeout in seconds.")
    min_gap: float = Field(
        default=2.0,
        ge=0,
        description="Minimum seconds between outbound Eldorado HTTP requests.",
    )
    max_body_bytes: int = Field(
        default=6_000_000,
        gt=0,
        description="Hard byte cap on one streamed HTTP response body.",
    )
    net_retries: int = Field(
        default=2,
        ge=0,
        le=5,
        description="Bounded retries on transient transport errors and 502/503/504 responses.",
    )
    net_backoff_s: float = Field(
        default=0.8,
        ge=0,
        description="Base retry backoff in seconds; doubles per attempt.",
    )
    cache_ttl: float = Field(
        default=120.0,
        ge=0,
        description="Seconds to cache validated upstream responses. 0 disables caching.",
    )
    proxy: SecretStr = Field(
        default=SecretStr(""),
        description=(
            "Optional proxy URL. Empty honours HTTPS_PROXY/ALL_PROXY. Stored as SecretStr so credentials stay redacted."
        ),
    )
    selfcheck_query: str = Field(
        default="ноутбук",
        min_length=2,
        description="Evergreen query used by the CLI drift canary.",
    )


@lru_cache(maxsize=1)
def get_settings() -> EldoradoSettings:
    return EldoradoSettings()


# END_BLOCK_SETTINGS
