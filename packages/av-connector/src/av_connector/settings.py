"""Azbuka Vkusa (av.ru) connector runtime settings (env-driven via AV_ prefix)."""
# START_MODULE_CONTRACT
# PURPOSE: Configure operational timeouts, pacing, caching and body caps for Azbuka Vkusa CDP reads.
# SCOPE: Environment-driven settings only; no credentials, tokens or network I/O.
# DEPENDS: Pydantic, pydantic-settings; stdlib functools.
# LINKS: M-AV; R-AV-CONNECTOR; R-CREDENTIALS; R-TRANSPORT.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# AvSettings: Operational knobs under the AV_ prefix.
# get_settings: Cached settings loader.
# END_MODULE_MAP

from __future__ import annotations

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

_DEFAULT_MAX_BODY_BYTES = 20 * 1024 * 1024


# START_BLOCK_SETTINGS
class AvSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="AV_",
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
    min_gap: float = Field(default=3.5, ge=0, description="Minimum seconds between Azbuka Vkusa browser requests.")
    cache_ttl: float = Field(default=120.0, ge=0, description="Seconds to cache healthy upstream reads. 0 disables.")
    max_body_bytes: int = Field(default=_DEFAULT_MAX_BODY_BYTES, gt=0)
    wait_ms: int = Field(default=5000, ge=0, le=30000, description="Settle delay in ms when opening av.ru.")


@lru_cache(maxsize=1)
def get_settings() -> AvSettings:
    return AvSettings()


# END_BLOCK_SETTINGS
