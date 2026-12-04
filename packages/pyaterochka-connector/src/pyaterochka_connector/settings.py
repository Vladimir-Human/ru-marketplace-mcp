"""Pyaterochka connector runtime settings (env-driven via PYATEROCHKA_ prefix)."""
# START_MODULE_CONTRACT
# PURPOSE: Configure operational timeouts, pacing, caching and body caps for Pyaterochka CDP reads.
# SCOPE: Environment-driven settings only; no credentials, tokens or network I/O.
# DEPENDS: Pydantic, pydantic-settings; stdlib functools.
# LINKS: M-PYATEROCHKA; R-PYATEROCHKA-CONNECTOR; R-CREDENTIALS; R-TRANSPORT.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# PyaterochkaSettings: Operational knobs under the PYATEROCHKA_ prefix.
# get_settings: Cached settings loader.
# END_MODULE_MAP

from __future__ import annotations

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

_DEFAULT_MAX_BODY_BYTES = 50 * 1024 * 1024


# START_BLOCK_SETTINGS
class PyaterochkaSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="PYATEROCHKA_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    timeout: float = Field(
        default=30.0,
        ge=5,
        le=60,
        description="Seconds the CDP page extractor may take before the read is abandoned.",
    )
    min_gap: float = Field(default=3.0, ge=0, description="Minimum seconds between 5ka.ru browser navigations.")
    cache_ttl: float = Field(default=120.0, ge=0, description="Seconds to cache healthy reads. 0 disables caching.")
    max_body_bytes: int = Field(default=_DEFAULT_MAX_BODY_BYTES, gt=0)


@lru_cache(maxsize=1)
def get_settings() -> PyaterochkaSettings:
    return PyaterochkaSettings()


# END_BLOCK_SETTINGS
