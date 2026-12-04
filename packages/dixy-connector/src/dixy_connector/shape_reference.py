"""Reference shape keys for Dixy (dixy.ru) search and card payloads."""
# START_MODULE_CONTRACT
# PURPOSE: Pin captured dixy.ru search and card JSON payload paths for runtime and selfcheck drift checks.
# SCOPE: Immutable key tuples measured from committed fixtures; no I/O or logic.
# DEPENDS: None (stdlib __future__).
# LINKS: M-DIXY; R-DIXY-CONNECTOR; R-DRIFT; R-SHAPE-DRIFT-WARNING.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# SEARCH_REQUIRED_KEYS: Parser-critical search listing keys whose absence flags structural drift.
# CARD_REQUIRED_KEYS: Parser-critical initElementData card keys whose absence flags structural drift.
# END_MODULE_MAP

from __future__ import annotations

# START_BLOCK_SHAPE_REFERENCES
SEARCH_REQUIRED_KEYS: tuple[str, ...] = (
    "cards[].title",
    "cards[].url",
    "cards[].priceSimple",
    "pagenData.element_count",
)

CARD_REQUIRED_KEYS: tuple[str, ...] = (
    "code",
    "title",
    "priceSimple",
)
# END_BLOCK_SHAPE_REFERENCES
