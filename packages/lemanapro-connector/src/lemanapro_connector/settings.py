"""Lemana PRO connector settings (env prefix ``LEMANAPRO_``)."""
# START_MODULE_CONTRACT
# PURPOSE: Load operational settings for Lemana PRO (lemanapro.ru) from LEMANAPRO_* env vars.
# SCOPE: Timeouts, CDP wait, pacing gap, byte cap, cache TTL, and selfcheck canary query.
# DEPENDS: pydantic, pydantic-settings; stdlib functools.
# LINKS: M-LEMANAPRO; R-LEMANAPRO-CONNECTOR; R-CREDENTIALS; R-TRANSPORT.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# LemanaproSettings: Pydantic BaseSettings reading LEMANAPRO_* operational knobs.
# get_settings: Cached singleton settings loader.
# END_MODULE_MAP

from __future__ import annotations

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


# START_BLOCK_SETTINGS
class LemanaproSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="LEMANAPRO_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    timeout: float = Field(default=35.0, gt=0, description="Evaluation timeout in seconds for Lemana PRO CDP reads.")
    min_gap: float = Field(
        default=2.5, ge=0, description="Minimum seconds between consecutive navigations to lemanapro.ru."
    )
    wait_ms: int = Field(
        default=7000, ge=500, le=30000, description="Milliseconds to let Lemana PRO settle after navigation."
    )
    max_body_bytes: int = Field(default=4_000_000, gt=0, description="Hard extracted JSON byte cap.")
    cache_ttl: float = Field(default=120.0, ge=0, description="TTL cache duration in seconds; 0 disables cache.")
    selfcheck_query: str = Field(default="шуруповерт", min_length=2, description="Canary search query.")


@lru_cache(maxsize=1)
def get_settings() -> LemanaproSettings:
    return LemanaproSettings()


# END_BLOCK_SETTINGS
