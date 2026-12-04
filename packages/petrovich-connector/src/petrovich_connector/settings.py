"""Petrovich connector settings (env prefix ``PETROVICH_``).

Petrovich gates its storefront behind Qrator JS proof-of-work and binds its
catalog JSON API to the short-lived anonymous session initialized on page load.
No user credentials or login are needed; every setting here is an operational
knob (city, timeout, pacing, session wait, byte cap, cache TTL, canary query).
"""
# START_MODULE_CONTRACT
# PURPOSE: Load operational configuration for the Petrovich connector from PETROVICH_* env vars.
# SCOPE: CDP evaluation timeout, pacing gap, session wait, body cap, cache TTL, city code, and canary query.
# DEPENDS: pydantic, pydantic-settings; stdlib functools.
# LINKS: M-PETROVICH; R-PETROVICH-CONNECTOR; R-CREDENTIALS; R-TRANSPORT.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# PetrovichSettings: Pydantic BaseSettings reading PETROVICH_* operational knobs.
# get_settings: Cached singleton settings loader.
# END_MODULE_MAP

from __future__ import annotations

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


# START_BLOCK_SETTINGS
class PetrovichSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="PETROVICH_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    timeout: float = Field(
        default=30.0,
        gt=0,
        description="Per-operation timeout in seconds for Petrovich CDP page/fetch calls.",
    )
    min_gap: float = Field(
        default=2.0,
        ge=0,
        description="Minimum seconds between consecutive Petrovich CDP requests.",
    )
    session_wait_s: float = Field(
        default=12.0,
        gt=0,
        le=30.0,
        description="Max seconds to wait for Qrator auto-reload and anonymous session init on petrovich.ru.",
    )
    max_body_bytes: int = Field(
        default=4_000_000,
        gt=0,
        description="Hard cap on one in-page JSON response body in bytes.",
    )
    cache_ttl: float = Field(
        default=120.0,
        ge=0,
        description="Seconds to cache validated upstream responses in memory. 0 disables caching.",
    )
    city_code: str = Field(
        default="msk",
        pattern=r"^[a-z]{2,16}$",
        description="Upstream Petrovich city_code query parameter ('msk' = Moscow, 'spb' = Saint Petersburg).",
    )
    selfcheck_query: str = Field(
        default="шуруповерт makita",
        min_length=2,
        description="Baseline search query for the drift canary — a high-volume DIY tool term on Petrovich.",
    )


@lru_cache(maxsize=1)
def get_settings() -> PetrovichSettings:
    return PetrovichSettings()


# END_BLOCK_SETTINGS
