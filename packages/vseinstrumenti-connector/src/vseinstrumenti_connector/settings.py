"""VseInstrumenti.ru connector runtime settings (env-driven via VSEINSTRUMENTI_ prefix)."""
# START_MODULE_CONTRACT
# PURPOSE: Configure operational timeouts, pacing, caching and body caps for VseInstrumenti.ru CDP reads.
# SCOPE: Environment-driven settings only; no credentials, tokens or network I/O.
# DEPENDS: Pydantic, pydantic-settings; stdlib functools.
# LINKS: M-VSEINSTRUMENTI; R-VSEINSTRUMENTI-CONNECTOR; R-CREDENTIALS; R-TRANSPORT.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# VseinstrumentiSettings: Operational knobs under the VSEINSTRUMENTI_ prefix.
# get_settings: Cached settings loader.
# END_MODULE_MAP

from __future__ import annotations

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

_DEFAULT_MAX_BODY_BYTES = 50 * 1024 * 1024


# START_BLOCK_SETTINGS
class VseinstrumentiSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="VSEINSTRUMENTI_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    timeout: float = Field(
        default=30.0,
        ge=5,
        le=45,
        description=(
            "Seconds the rendered page's extractor may take before the read is abandoned. "
            "This is the budget of the browser read, not of the navigation."
        ),
    )
    min_gap: float = Field(
        default=3.5,
        ge=0,
        description="Minimum seconds between VseInstrumenti.ru browser navigations.",
    )
    cache_ttl: float = Field(default=120.0, ge=0, description="Seconds to cache upstream reads. 0 disables caching.")
    max_body_bytes: int = Field(default=_DEFAULT_MAX_BODY_BYTES, gt=0)
    selfcheck_query: str = Field(
        default="перфоратор bosch",
        min_length=2,
        description="Evergreen query used by CLI-only vseinstrumenti_selfcheck.",
    )


@lru_cache(maxsize=1)
def get_settings() -> VseinstrumentiSettings:
    return VseinstrumentiSettings()


# END_BLOCK_SETTINGS
