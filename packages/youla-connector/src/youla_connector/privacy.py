"""Pure Youla seller-name disclosure rule."""
# START_MODULE_CONTRACT
# PURPOSE: Keep marketplace-labelled commercial shop/company names only, never private identity.
# SCOPE: Pure seller classification and display-name disclosure; no I/O, no contacts or user ids.
# DEPENDS: mcp_core.resilience; stdlib typing.
# LINKS: M-YOULA-PRIVACY; M-YOULA; R-NO-PERSONAL-DATA.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# is_commercial_seller: True only when Youla explicitly marks a shop or commercial account.
# public_shop_name: Return a shop/company display name only for commercial sellers, otherwise None.
# END_MODULE_MAP

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from mcp_core.resilience import flatten_text

# START_BLOCK_SELLER_PRIVACY

_COMMERCIAL_OWNER_TYPES: frozenset[str] = frozenset({"shop", "company", "business", "store", "pro"})


def is_commercial_seller(owner: Mapping[str, Any] | None) -> bool | None:
    """Whether Youla explicitly classifies this seller as a commercial shop.

    Returns True for explicit shop/company profiles, False for explicit private
    persons (``type == "person"`` and ``is_shop is not True``), and None when
    the payload omits both signals.
    """
    if not isinstance(owner, Mapping):
        return None
    is_shop = owner.get("is_shop")
    owner_type = owner.get("type")
    type_norm = owner_type.strip().lower() if isinstance(owner_type, str) and owner_type.strip() else None
    if is_shop is True or (type_norm in _COMMERCIAL_OWNER_TYPES):
        return True
    if is_shop is False or type_norm == "person":
        return False
    return None


def public_shop_name(owner: Mapping[str, Any] | None) -> str | None:
    """Return a seller display name ONLY for Youla-marked commercial shops.

    Private individuals, unlabelled accounts and ``contractor`` objects always
    resolve to None so personal names never leave the connector (R-NO-PERSONAL-DATA).
    Phone numbers, e-mails and private account ids are never read at all.
    """
    if not isinstance(owner, Mapping):
        return None
    if is_commercial_seller(owner) is not True:
        return None
    return flatten_text(owner.get("name"))


# END_BLOCK_SELLER_PRIVACY
