"""Baucenter connector settings (env prefix ``BAUCENTER_``)."""
# START_MODULE_CONTRACT
# PURPOSE: Load operational settings for Baucenter (baucenter.ru) from BAUCENTER_* env vars.
# SCOPE: Timeouts, pacing, byte cap, retries, cache TTL, proxy secret, and canary query.
# DEPENDS: pydantic, pydantic-settings; stdlib functools.
# LINKS: M-BAUCENTER; R-BAUCENTER-CONNECTOR; R-CREDENTIALS; R-TRANSPORT.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# BaucenterSettings: Pydantic BaseSettings reading BAUCENTER_* operational knobs.
# get_settings: Cached singleton settings loader.
# END_MODULE_MAP

from __future__ import annotations

from functools import lru_cache

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


# START_BLOCK_SETTINGS
class BaucenterSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="BAUCENTER_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    timeout: float = Field(default=20.0, gt=0, description="Per-request timeout in seconds for Baucenter HTTP calls.")
    min_gap: float = Field(default=1.2, ge=0, description="Minimum seconds between requests to baucenter.ru.")
    max_body_bytes: int = Field(default=4_000_000, gt=0, description="Hard streamed response body cap in bytes.")
    net_retries: int = Field(default=2, ge=0, le=5, description="Retries for transport faults and 502/503/504 only.")
    net_backoff_s: float = Field(default=0.8, ge=0, description="Base retry backoff in seconds.")
    cache_ttl: float = Field(default=120.0, ge=0, description="TTL cache duration in seconds; 0 disables cache.")
    proxy: SecretStr = Field(default=SecretStr(""), description="Optional proxy URL stored as SecretStr.")
    selfcheck_query: str = Field(default="шуруповерт", min_length=2, description="Canary search query.")


@lru_cache(maxsize=1)
def get_settings() -> BaucenterSettings:
    return BaucenterSettings()


# END_BLOCK_SETTINGS
