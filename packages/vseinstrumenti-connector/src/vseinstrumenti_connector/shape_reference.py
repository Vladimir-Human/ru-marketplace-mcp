"""Reference shape signatures for the VseInstrumenti.ru extractors.

Generated from the captured fixtures (see ``tests/fixtures/*.provenance.json``)
by running the real extractors over the captures in jsdom and fingerprinting
with ``mcp_core.resilience.shape_signature``.
"""
# START_MODULE_CONTRACT
# PURPOSE: Pin captured VseInstrumenti.ru search and card extractor payload shapes for drift checks.
# SCOPE: Immutable fingerprint tuples measured from committed fixtures; no I/O or logic.
# DEPENDS: None (stdlib __future__).
# LINKS: M-VSEINSTRUMENTI; R-VSEINSTRUMENTI-CONNECTOR; R-DRIFT; R-SHAPE-DRIFT-WARNING.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# SEARCH_SHAPE_REFERENCE: Measured shape_signature of SEARCH_EXTRACT_JS on fixtures/search_grid.html.
# CARD_SHAPE_REFERENCE: Measured shape_signature of CARD_EXTRACT_JS on fixtures/card.html.
# SEARCH_REQUIRED_KEYS: Parser-critical search paths whose absence flags structural drift.
# END_MODULE_MAP

from __future__ import annotations

# START_BLOCK_SHAPE_REFERENCES
SEARCH_SHAPE_REFERENCE: tuple[str, ...] = (
    "empty_notice:bool",
    "items[].availability_text:null",
    "items[].availability_text:str",
    "items[].image_url:str",
    "items[].is_available:bool",
    "items[].old_price_marked:bool",
    "items[].old_price_text:null",
    "items[].old_price_text:str",
    "items[].price_meta:null",
    "items[].price_text:null",
    "items[].price_text:str",
    "items[].price_texts.attached:empty_array",
    "items[].price_texts.attached[]:str",
    "items[].price_texts.other:empty_array",
    "items[].product_id:str",
    "items[].rating_text:str",
    "items[].review_count_text:str",
    "items[].sku_code:str",
    "items[].title:str",
    "items[].url:str",
    "page_url:str",
    "servicepipe_wall:bool",
    "title:str",
)

CARD_SHAPE_REFERENCE: tuple[str, ...] = (
    "availability_text:str",
    "brand:str",
    "canonical_url:str",
    "description:str",
    "image_url:str",
    "is_available:bool",
    "model:str",
    "not_found:bool",
    "old_price_marked:bool",
    "old_price_text:str",
    "page_title:str",
    "page_url:str",
    "price_meta:str",
    "price_text:str",
    "price_texts.attached[]:str",
    "price_texts.other[]:str",
    "product_id:str",
    "rating_text:str",
    "review_count_text:str",
    "servicepipe_wall:bool",
    "sku_code:str",
    "specs[].name:str",
    "specs[].value:str",
    "title:str",
)

SEARCH_REQUIRED_KEYS: tuple[str, ...] = (
    "items[].product_id",
    "items[].title",
    "items[].price_text",
    "items[].url",
    "empty_notice",
    "servicepipe_wall",
    "title",
)
# END_BLOCK_SHAPE_REFERENCES
