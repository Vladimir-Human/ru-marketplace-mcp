"""Reference shape anchors for Gold Apple /front/api JSON payloads."""
# START_MODULE_CONTRACT
# PURPOSE: Pin required key families for Gold Apple search autocomplete and product-card/base JSON drift checks.
# SCOPE: Immutable path tuples; no I/O or logic.
# DEPENDS: None (stdlib __future__).
# LINKS: M-GOLDAPPLE; R-GOLDAPPLE-CONNECTOR; R-DRIFT; R-SHAPE-DRIFT-WARNING.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# SEARCH_REQUIRED_FAMILIES: Key families checked by resilience.shape_drift_warning on search JSON.
# CARD_REQUIRED_KEYS: Required top-level data keys on product-card/base JSON.
# END_MODULE_MAP

from __future__ import annotations

# START_BLOCK_SHAPE_REFERENCES
SEARCH_REQUIRED_FAMILIES: tuple[tuple[str, ...], ...] = (
    ("data.products[].itemId",),
    ("data.products[].name",),
    ("data.products[].price",),
)

CARD_REQUIRED_KEYS: tuple[str, ...] = ("itemId", "name", "variants")
# END_BLOCK_SHAPE_REFERENCES
