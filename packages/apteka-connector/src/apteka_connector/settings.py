"""Apteka.ru connector operational settings (env prefix ``APTEKA_``)."""
# START_MODULE_CONTRACT
# PURPOSE: Load operational Apteka.ru CDP connector settings from environment variables.
# SCOPE: Timeouts, pacing, render wait, body cap, cache TTL and selfcheck query.
# DEPENDS: functools.lru_cache; pydantic Field; pydantic_settings BaseSettings.
# LINKS: M-APTEKA-SETTINGS; M-APTEKA; R-CREDENTIALS; R-TRANSPORT.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# AptekaSettings: Validated APTEKA_-prefixed operational configuration.
# get_settings: Cached singleton settings loader.
# END_MODULE_MAP

from __future__ import annotations

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


# START_BLOCK_SETTINGS
class AptekaSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="APTEKA_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    timeout: float = Field(default=30.0, gt=0, description="Per-page evaluation timeout in seconds.")
    min_gap: float = Field(default=2.5, ge=0, description="Minimum seconds between consecutive Apteka.ru navigations.")
    render_wait_ms: int = Field(
        default=3500, ge=250, le=15_000, description="Wait in ms for SPA search/card DOM hydration after navigation."
    )
    max_body_bytes: int = Field(default=4_000_000, gt=0, description="Hard cap on one evaluated JSON result in bytes.")
    cache_ttl: float = Field(
        default=120.0, ge=0, description="Seconds to cache validated upstream reads. 0 disables caching."
    )
    selfcheck_query: str = Field(
        default="ибупрофен 400",
        min_length=2,
        description="Evergreen baseline search query for the drift canary.",
    )


@lru_cache(maxsize=1)
def get_settings() -> AptekaSettings:
    return AptekaSettings()


# END_BLOCK_SETTINGS
