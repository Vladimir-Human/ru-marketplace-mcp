"""Perekrestok connector runtime settings (env-driven via PEREKRESTOK_ prefix)."""
# START_MODULE_CONTRACT
# PURPOSE: Configure operational timeouts, pacing, caching and body caps for Perekrestok CDP reads.
# SCOPE: Environment-driven settings only; no credentials, tokens or network I/O.
# DEPENDS: Pydantic, pydantic-settings; stdlib functools.
# LINKS: M-PEREKRESTOK; R-PEREKRESTOK-CONNECTOR; R-CREDENTIALS; R-TRANSPORT.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# PerekrestokSettings: Operational knobs under the PEREKRESTOK_ prefix.
# get_settings: Cached settings loader.
# END_MODULE_MAP

from __future__ import annotations

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

_DEFAULT_MAX_BODY_BYTES = 50 * 1024 * 1024


# START_BLOCK_SETTINGS
class PerekrestokSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="PEREKRESTOK_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    timeout: float = Field(
        default=30.0,
        ge=5,
        le=60,
        description="Seconds an in-page CDP API fetch may take before the read is abandoned.",
    )
    min_gap: float = Field(default=3.0, ge=0, description="Minimum seconds between perekrestok.ru requests.")
    cache_ttl: float = Field(default=120.0, ge=0, description="Seconds to cache healthy reads. 0 disables caching.")
    max_body_bytes: int = Field(default=_DEFAULT_MAX_BODY_BYTES, gt=0)


@lru_cache(maxsize=1)
def get_settings() -> PerekrestokSettings:
    return PerekrestokSettings()


# END_BLOCK_SETTINGS
