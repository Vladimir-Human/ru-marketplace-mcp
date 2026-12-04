"""M.Video connector runtime settings (env-driven via ``MVIDEO_`` prefix).

No credentials: M.Video's public BFF catalog endpoints require only anonymous
region/session cookies (defaulting to Moscow: CityCZ_975, region 1, shop S002).
"""
# START_MODULE_CONTRACT
# PURPOSE: Load operational settings for the M.Video anonymous HTTP connector.
# SCOPE: Timeouts, pacing, body caps, cache TTL, proxy and validated anonymous region codes.
# DEPENDS: pydantic; pydantic_settings; stdlib functools.
# LINKS: M-MVIDEO; R-CREDENTIALS; R-TRANSPORT; R-INPUT-TRUST.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# MvideoSettings: Env-prefixed operational settings with strict region cookie shape guards.
# get_settings: Cached settings loader.
# END_MODULE_MAP

from __future__ import annotations

from functools import lru_cache

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


# START_BLOCK_SETTINGS
class MvideoSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="MVIDEO_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    timeout: float = Field(default=25.0, gt=0, description="Per-request HTTP timeout in seconds.")
    min_gap: float = Field(
        default=2.0,
        ge=0,
        description="Minimum seconds between outbound M.Video BFF requests.",
    )
    max_body_bytes: int = Field(
        default=6_000_000,
        gt=0,
        description="Hard byte cap on one streamed HTTP response body.",
    )
    net_retries: int = Field(
        default=2,
        ge=0,
        le=5,
        description="Bounded retries on transient transport errors and 502/503/504 responses.",
    )
    net_backoff_s: float = Field(
        default=0.8,
        ge=0,
        description="Base retry backoff in seconds; doubles per attempt.",
    )
    cache_ttl: float = Field(
        default=120.0,
        ge=0,
        description="Seconds to cache validated upstream responses. 0 disables caching.",
    )
    proxy: SecretStr = Field(
        default=SecretStr(""),
        description=(
            "Optional proxy URL. Empty honours HTTPS_PROXY/ALL_PROXY. Stored as SecretStr so credentials stay redacted."
        ),
    )
    city_id: str = Field(
        default="CityCZ_975",
        pattern=r"^[A-Za-z0-9_-]{1,32}$",
        description="Anonymous M.Video city cookie value (default CityCZ_975 = Moscow).",
    )
    region_id: str = Field(
        default="1",
        pattern=r"^\d{1,6}$",
        description="Anonymous M.Video region id cookie value (default 1 = Moscow).",
    )
    region_shop: str = Field(
        default="S002",
        pattern=r"^[A-Za-z0-9_-]{1,16}$",
        description="Anonymous M.Video regional shop code cookie value (default S002).",
    )
    timezone_offset: str = Field(
        default="3",
        pattern=r"^-?\d{1,2}$",
        description="Anonymous M.Video timezone offset hours cookie value (default 3).",
    )
    selfcheck_query: str = Field(
        default="ноутбук",
        min_length=2,
        description="Evergreen query used by the CLI drift canary.",
    )


@lru_cache(maxsize=1)
def get_settings() -> MvideoSettings:
    return MvideoSettings()


# END_BLOCK_SETTINGS
