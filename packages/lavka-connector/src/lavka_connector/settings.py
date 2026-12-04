"""Yandex Lavka connector runtime settings (env-driven via LAVKA_ prefix)."""
# START_MODULE_CONTRACT
# PURPOSE: Configure operational timeouts, pacing, caching, public delivery coordinates and proxy for Yandex Lavka.
# SCOPE: Environment-driven settings only; public default central Moscow coordinates, no credentials or network I/O.
# DEPENDS: Pydantic, pydantic-settings; stdlib functools.
# LINKS: M-LAVKA; R-LAVKA-CONNECTOR; R-NO-PERSONAL-DATA; R-TRANSPORT.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# LavkaSettings: Operational knobs under the LAVKA_ prefix.
# get_settings: Cached settings loader.
# END_MODULE_MAP

from __future__ import annotations

from functools import lru_cache

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

_DEFAULT_MAX_BODY_BYTES = 10 * 1024 * 1024

# Public central Moscow (Tverskaya/Pushkinskaya Square) default coordinates.
# Inside the Kremlin walls (55.7558, 37.6173) Lavka returns DEPOT_NOT_FOUND;
# Tverskaya Square resolves to a public central Moscow depot without using any
# personal address or IP geolocation.
DEFAULT_MOSCOW_LAT = 55.7602
DEFAULT_MOSCOW_LON = 37.6085


# START_BLOCK_SETTINGS
class LavkaSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="LAVKA_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    lat: float = Field(
        default=DEFAULT_MOSCOW_LAT,
        ge=-90.0,
        le=90.0,
        description="Public delivery zone latitude for Lavka depot selection (default central Moscow Tverskaya).",
    )
    lon: float = Field(
        default=DEFAULT_MOSCOW_LON,
        ge=-180.0,
        le=180.0,
        description="Public delivery zone longitude for Lavka depot selection (default central Moscow Tverskaya).",
    )
    timeout: float = Field(default=20.0, ge=3.0, le=60.0, description="Per-request HTTP timeout in seconds.")
    min_gap: float = Field(default=3.5, ge=0.0, description="Minimum seconds between Lavka HTTP requests.")
    cache_ttl: float = Field(default=120.0, ge=0.0, description="Seconds to cache healthy responses; 0 disables.")
    csrf_ttl: float = Field(default=1800.0, ge=60.0, description="Seconds to reuse anonymous CSRF session tokens.")
    max_body_bytes: int = Field(default=_DEFAULT_MAX_BODY_BYTES, gt=0)
    net_retries: int = Field(default=2, ge=0, le=5, description="Gateway/transport retries (never retries 429).")
    net_backoff_s: float = Field(default=0.6, ge=0.0, description="Base retry backoff in seconds.")
    proxy: SecretStr = Field(default=SecretStr(""), description="Optional HTTP/SOCKS proxy URL.")
    selfcheck_query: str = Field(default="молоко", min_length=1, description="Evergreen search query for selfcheck.")


@lru_cache(maxsize=1)
def get_settings() -> LavkaSettings:
    return LavkaSettings()


# END_BLOCK_SETTINGS
