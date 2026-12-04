"""Reference shape signatures for Azbuka Vkusa (av.ru) search and card payloads."""
# START_MODULE_CONTRACT
# PURPOSE: Pin captured av.ru search and card JSON payload shapes for runtime and selfcheck drift checks.
# SCOPE: Immutable fingerprint tuples measured from committed fixtures; no I/O or logic.
# DEPENDS: None (stdlib __future__).
# LINKS: M-AV; R-AV-CONNECTOR; R-DRIFT; R-SHAPE-DRIFT-WARNING.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# SEARCH_REQUIRED_KEYS: Parser-critical search paths whose absence flags structural drift.
# CARD_REQUIRED_KEYS: Parser-critical OCC product card paths whose absence flags structural drift.
# END_MODULE_MAP

from __future__ import annotations

# START_BLOCK_SHAPE_REFERENCES
SEARCH_REQUIRED_KEYS: tuple[str, ...] = (
    "results[].code",
    "results[].name",
    "results[].priceData",
    "results[].stockData",
    "pagination.totalNumberOfResults",
)

CARD_REQUIRED_KEYS: tuple[str, ...] = (
    "code",
    "name",
    "priceData",
    "stockData",
)
# END_BLOCK_SHAPE_REFERENCES
