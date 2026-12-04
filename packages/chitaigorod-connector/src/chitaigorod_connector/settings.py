"""Chitai-gorod connector settings (env prefix ``CHITAIGOROD_``).

Chitai-gorod's public catalog JSON API uses only an anonymous guest cookie
obtained via ``HEAD https://www.chitai-gorod.ru/`` — zero user credentials.
Every setting here is an operational knob: timeout, pacing gap, body cap,
retry policy, cache TTL, city ID, optional proxy, and canary search query.
"""
# START_MODULE_CONTRACT
# PURPOSE: Load operational configuration for the Chitai-gorod connector from CHITAIGOROD_* env vars.
# SCOPE: Timeouts, pacing, byte cap, retries, cache TTL, Moscow default city id, proxy secret, and selfcheck query.
# DEPENDS: pydantic, pydantic-settings; stdlib functools.
# LINKS: M-CHITAIGOROD; R-CHITAIGOROD-CONNECTOR; R-CREDENTIALS; R-TRANSPORT.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# ChitaigorodSettings: Pydantic BaseSettings reading CHITAIGOROD_* operational knobs.
# get_settings: Cached singleton settings loader.
# END_MODULE_MAP

from __future__ import annotations

from functools import lru_cache

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


# START_BLOCK_SETTINGS
class ChitaigorodSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="CHITAIGOROD_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    timeout: float = Field(
        default=20.0,
        gt=0,
        description="Per-request timeout in seconds for Chitai-gorod API calls.",
    )
    min_gap: float = Field(
        default=1.0,
        ge=0,
        description="Minimum seconds between consecutive requests to Chitai-gorod.",
    )
    max_body_bytes: int = Field(
        default=4_000_000,
        gt=0,
        description="Hard cap on a streamed response body in bytes.",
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
    city_id: int = Field(
        default=213,
        gt=0,
        description=(
            "Upstream customerCityId for chitaigorod_search (213 = Moscow by default). "
            "Note: upstream's product card endpoint (/slug/{slug}) ignores city query params and reports Moscow defaults."
        ),
    )
    proxy: SecretStr = Field(
        default=SecretStr(""),
        description=(
            "Optional proxy URL. Empty honours standard HTTPS_PROXY/ALL_PROXY variables. "
            "Stored as SecretStr so credentials never appear in logs or dumps."
        ),
    )
    selfcheck_query: str = Field(
        default="Мастер и Маргарита",
        min_length=2,
        description="Baseline search query for the drift canary — an evergreen book title on Chitai-gorod.",
    )


@lru_cache(maxsize=1)
def get_settings() -> ChitaigorodSettings:
    return ChitaigorodSettings()


# END_BLOCK_SETTINGS
