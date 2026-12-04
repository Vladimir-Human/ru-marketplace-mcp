"""FunPay.com connector runtime settings (env-driven via FUNPAY_ prefix)."""
# START_MODULE_CONTRACT
# PURPOSE: Configure operational timeouts, pacing, caching, retries, body caps and proxy for FunPay HTTP reads.
# SCOPE: Environment-driven settings only; no credentials, tokens or network I/O.
# DEPENDS: pydantic, pydantic-settings; stdlib functools.
# LINKS: M-FUNPAY; M-FUNPAY-SETTINGS; R-FUNPAY-CONNECTOR.transport-cache-selfcheck; R-CREDENTIALS; R-TRANSPORT.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# FunpaySettings: Operational knobs under the FUNPAY_ prefix.
# get_settings: Cached settings loader.
# END_MODULE_MAP

from __future__ import annotations

from functools import lru_cache

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

# Large FunPay sections (e.g. Steam Keys /lots/1008/, Steam Offline /lots/1405/)
# ship ~4.4 MB of SSR HTML; a 20 MB cap stays bounded while admitting large sections.
_DEFAULT_MAX_BODY_BYTES = 20 * 1024 * 1024


# START_BLOCK_SETTINGS
class FunpaySettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="FUNPAY_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    timeout: float = Field(default=20.0, ge=3.0, le=60.0, description="Per-request HTTP timeout in seconds.")
    min_gap: float = Field(default=3.5, ge=0.0, description="Minimum seconds between consecutive FunPay HTTP requests.")
    cache_ttl: float = Field(default=120.0, ge=0.0, description="TTL cache duration in seconds; 0 disables caching.")
    max_body_bytes: int = Field(default=_DEFAULT_MAX_BODY_BYTES, gt=0, description="Maximum response bytes to stream.")
    net_retries: int = Field(default=2, ge=0, le=5, description="Transient transport/502-504 retry count.")
    net_backoff_s: float = Field(default=0.8, ge=0.0, le=10.0, description="Base exponential backoff in seconds.")
    proxy: SecretStr = Field(default=SecretStr(""), description="Optional HTTP/SOCKS proxy URL (redacted in repr).")
    selfcheck_query: str = Field(
        default="Cyberpunk 2077",
        description="Evergreen game query probed by funpay_selfcheck.",
    )


@lru_cache(maxsize=1)
def get_settings() -> FunpaySettings:
    return FunpaySettings()


# END_BLOCK_SETTINGS
