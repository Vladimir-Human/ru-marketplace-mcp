"""Shared URL host policy for connector inputs and browser navigation."""

# START_MODULE_CONTRACT
# PURPOSE: Decide whether a URL belongs to a supplied set of hosts.
# SCOPE: Pure matching only; callers choose the host policy and handle refusal.
# DEPENDS: stdlib collections.abc,urllib.parse.
# LINKS: M-URL-POLICY; R-NAV-HOSTS.invariant; R-NAV-HOSTS.kept-inputs; R-INPUT-TRUST.
# KEYWORDS: apex, subdomains, userinfo, schemeless links.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# url_on_hosts: Exact names match themselves; leading-dot entries match subdomains but not the apex.
# END_MODULE_MAP

from __future__ import annotations

import urllib.parse
from collections.abc import Collection

__all__ = ["url_on_hosts"]


def _has_control_chars(text: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text)


def url_on_hosts(url: str, hosts: Collection[str], *, allow_schemeless: bool = False) -> bool:
    """HTTP(S) on an exact host; only a leading-dot entry admits subdomains.

    Input checks and navigation share this rule (R-NAV-HOSTS.invariant).
    Malformed authorities, userinfo, control chars, leading/empty DNS labels,
    and browser-significant backslashes fail closed. Only input parsers may
    opt into HTTPS for links with no scheme and no //; navigation keeps
    requiring an explicit HTTP(S) scheme.
    """
    if not isinstance(url, str) or not url or _has_control_chars(url):
        return False
    try:
        parts = urllib.parse.urlsplit(url)
        if allow_schemeless and not parts.scheme and "//" not in url:
            parts = urllib.parse.urlsplit("https://" + url)
        _ = parts.port
        raw_host = (parts.hostname or "").lower()
    except ValueError:
        return False
    if (
        not raw_host
        or raw_host.startswith(".")
        or ".." in raw_host
        or parts.username is not None
        or parts.password is not None
        or "@" in parts.netloc
        or "\\" in parts.netloc
    ):
        return False
    host = raw_host[:-1] if raw_host.endswith(".") else raw_host
    allowed = {item.lower().removesuffix(".") for item in hosts}
    return (
        parts.scheme in {"http", "https"}
        and bool(host)
        and (
            host in allowed
            or any(item.startswith(".") and len(host) > len(item) and host.endswith(item) for item in allowed)
        )
    )
