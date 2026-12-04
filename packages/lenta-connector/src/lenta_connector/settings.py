"""Lenta connector settings (env prefix ``LENTA_``).

No credentials: lenta.com sits behind Qrator JS PoW (HTTP 401 on anonymous HTTP),
which clears automatically in the operator's Chrome over CDP with no login required.
"""
# START_MODULE_CONTRACT
# PURPOSE: Load operational configuration for the Lenta CDP connector from env/defaults.
# SCOPE: Timeouts, polite pacing, body cap, TTL cache, delivery mode, selfcheck query.
# DEPENDS: functools.lru_cache; pydantic Field; pydantic_settings BaseSettings.
# LINKS: M-LENTA; R-CREDENTIALS; R-TRANSPORT.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# LentaSettings: Operational settings with env prefix LENTA_.
# get_settings: Cached singleton settings loader.
# END_MODULE_MAP

from __future__ import annotations

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


# START_BLOCK_SETTINGS
class LentaSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="LENTA_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    timeout: float = Field(
        default=30.0,
        gt=0,
        description="Per-operation CDP timeout in seconds.",
    )
    min_gap: float = Field(
        default=2.0,
        ge=0,
        description="Minimum seconds between Lenta CDP operations.",
    )
    qrator_wait_s: float = Field(
        default=12.0,
        ge=1.0,
        le=30.0,
        description="Passive wait budget in seconds for Qrator JS check and guest session cookies.",
    )
    max_body_bytes: int = Field(
        default=6_000_000,
        gt=0,
        description="Hard byte cap on a single in-page JSON API response.",
    )
    cache_ttl: float = Field(
        default=180.0,
        ge=0,
        description="Seconds to cache validated API JSON responses in memory. 0 disables caching.",
    )
    delivery_mode: str = Field(
        default="pickup",
        description="Default Lenta delivery mode header ('pickup' or 'delivery').",
    )
    selfcheck_query: str = Field(
        default="молоко 3.2%",
        min_length=2,
        description="Baseline grocery search query for the drift canary.",
    )


@lru_cache(maxsize=1)
def get_settings() -> LentaSettings:
    return LentaSettings()


# END_BLOCK_SETTINGS
