"""Yandex Eda Retail connector runtime settings (env-driven via YANDEX_EDA_ prefix)."""
# START_MODULE_CONTRACT
# PURPOSE: Configure operational timeouts, pacing, caching, public delivery coordinates and proxy for Yandex Eda Retail.
# SCOPE: Environment-driven settings only; public default central Moscow coordinates, no credentials or network I/O.
# DEPENDS: Pydantic, pydantic-settings; stdlib functools.
# LINKS: M-YANDEX-EDA; R-YANDEX-EDA-CONNECTOR; R-NO-PERSONAL-DATA; R-TRANSPORT.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# YandexEdaSettings: Operational knobs under the YANDEX_EDA_ prefix.
# get_settings: Cached settings loader.
# END_MODULE_MAP

from __future__ import annotations

from functools import lru_cache

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

_DEFAULT_MAX_BODY_BYTES = 10 * 1024 * 1024

# Public default central Moscow coordinates (Tverskaya/Kremlin area).
DEFAULT_MOSCOW_LAT = 55.7602
DEFAULT_MOSCOW_LON = 37.6085


# START_BLOCK_SETTINGS
class YandexEdaSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="YANDEX_EDA_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    lat: float = Field(
        default=DEFAULT_MOSCOW_LAT,
        ge=-90.0,
        le=90.0,
        description="Public delivery zone latitude for Yandex Eda retail stores (default central Moscow).",
    )
    lon: float = Field(
        default=DEFAULT_MOSCOW_LON,
        ge=-180.0,
        le=180.0,
        description="Public delivery zone longitude for Yandex Eda retail stores (default central Moscow).",
    )
    timeout: float = Field(default=25.0, ge=5.0, le=45.0, description="Per-request HTTP/CDP evaluation timeout (s).")
    min_gap: float = Field(default=3.5, ge=0.0, description="Minimum seconds between Yandex Eda requests.")
    cache_ttl: float = Field(default=120.0, ge=0.0, description="Seconds to cache healthy responses; 0 disables.")
    max_body_bytes: int = Field(default=_DEFAULT_MAX_BODY_BYTES, gt=0)
    net_retries: int = Field(default=2, ge=0, le=5, description="Gateway/transport retries (never retries 429).")
    net_backoff_s: float = Field(default=0.6, ge=0.0, description="Base retry backoff in seconds.")
    proxy: SecretStr = Field(default=SecretStr(""), description="Optional HTTP/SOCKS proxy URL.")
    selfcheck_query: str = Field(default="яблоки", min_length=1, description="Evergreen retail query for selfcheck.")


@lru_cache(maxsize=1)
def get_settings() -> YandexEdaSettings:
    return YandexEdaSettings()


# END_BLOCK_SETTINGS
