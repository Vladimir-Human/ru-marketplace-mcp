"""WMCentre connector settings (env prefix ``WMCENTRE_``).

WMCentre serves public SSR HTML over anonymous HTTPS without credentials, so
every setting here is an operational knob: timeout, politeness gap, body cap,
retry policy, cache TTL, optional proxy, and the canary search query.
"""
# START_MODULE_CONTRACT
# PURPOSE: Load operational configuration for the WMCentre connector from WMCENTRE_* env vars.
# SCOPE: Timeouts, pacing, byte cap, retries, cache TTL, proxy secret, and selfcheck baseline query.
# DEPENDS: pydantic, pydantic-settings; stdlib functools.
# LINKS: M-WMCENTRE; R-WMCENTRE-CONNECTOR; R-CREDENTIALS; R-TRANSPORT.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# WmcentreSettings: Pydantic BaseSettings reading WMCENTRE_* operational knobs.
# get_settings: Cached singleton settings loader.
# END_MODULE_MAP

from __future__ import annotations

from functools import lru_cache

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


# START_BLOCK_SETTINGS
class WmcentreSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="WMCENTRE_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    timeout: float = Field(
        default=20.0,
        gt=0,
        description="Per-request timeout in seconds for WMCentre SSR HTML requests.",
    )
    min_gap: float = Field(
        default=1.0,
        ge=0,
        description="Minimum seconds between consecutive requests to wmcentre.su.",
    )
    max_body_bytes: int = Field(
        default=4_000_000,
        gt=0,
        description="Hard cap on a streamed HTML response body in bytes (pages are typically 12-70 KB).",
    )
    net_retries: int = Field(
        default=2,
        ge=0,
        le=5,
        description="Retries after the first attempt for transport faults and 502/503/504 gateway statuses only.",
    )
    net_backoff_s: float = Field(
        default=0.8,
        ge=0,
        description="Base backoff in seconds between retries; doubles per attempt.",
    )
    cache_ttl: float = Field(
        default=120.0,
        ge=0,
        description="Seconds to cache validated upstream responses in memory. 0 disables caching.",
    )
    proxy: SecretStr = Field(
        default=SecretStr(""),
        description=(
            "Optional proxy URL. Empty means honour standard HTTPS_PROXY/ALL_PROXY variables. "
            "Stored as SecretStr so credentials never appear in logs or dumps."
        ),
    )
    selfcheck_query: str = Field(
        default="Cyberpunk 2077",
        min_length=2,
        description="Baseline search query for the drift canary — a high-volume digital game on WMCentre.",
    )


@lru_cache(maxsize=1)
def get_settings() -> WmcentreSettings:
    return WmcentreSettings()


# END_BLOCK_SETTINGS
