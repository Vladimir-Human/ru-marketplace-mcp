"""Gold Apple connector runtime settings (env-driven via GOLDAPPLE_ prefix)."""
# START_MODULE_CONTRACT
# PURPOSE: Configure operational timeouts, pacing, caching, public city FIAS UUID and body caps for Gold Apple CDP reads.
# SCOPE: Environment-driven settings only; no credentials, tokens or network I/O.
# DEPENDS: Pydantic, pydantic-settings; stdlib functools.
# LINKS: M-GOLDAPPLE; R-GOLDAPPLE-CONNECTOR; R-CREDENTIALS; R-TRANSPORT.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# GoldappleSettings: Operational knobs under the GOLDAPPLE_ prefix.
# get_settings: Cached settings loader.
# END_MODULE_MAP

from __future__ import annotations

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

_DEFAULT_MAX_BODY_BYTES = 10 * 1024 * 1024
# Public Moscow FIAS UUID used by goldapple.ru anonymous web sessions.
_DEFAULT_MOSCOW_CITY_ID = "0c5b2444-70a0-4932-980c-b4dc0d3f02b5"


# START_BLOCK_SETTINGS
class GoldappleSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="GOLDAPPLE_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    timeout: float = Field(
        default=30.0,
        ge=5,
        le=45,
        description="Seconds an in-page Chrome CDP fetch may take before aborting.",
    )
    min_gap: float = Field(
        default=4.0,
        ge=0,
        description="Minimum seconds between Gold Apple CDP requests (guards against per-tab burst 403s).",
    )
    session_wait_s: float = Field(
        default=6.0,
        ge=1,
        le=20,
        description="Maximum seconds to wait passively for Gold Apple's JS device check to settle.",
    )
    cache_ttl: float = Field(default=120.0, ge=0, description="Seconds to cache upstream reads. 0 disables caching.")
    max_body_bytes: int = Field(default=_DEFAULT_MAX_BODY_BYTES, gt=0)
    city_id: str = Field(
        default=_DEFAULT_MOSCOW_CITY_ID,
        description="Public FIAS city UUID for catalog pricing (Moscow default).",
    )
    selfcheck_query: str = Field(
        default="тушь vivienne sabo",
        min_length=2,
        description="Evergreen beauty query used by CLI-only goldapple_selfcheck.",
    )


@lru_cache(maxsize=1)
def get_settings() -> GoldappleSettings:
    return GoldappleSettings()


# END_BLOCK_SETTINGS
