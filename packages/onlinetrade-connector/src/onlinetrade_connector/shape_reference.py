"""Reference shape signatures for the OnlineTrade.ru extractors.

Generated from the captured fixtures (see ``tests/fixtures/*.provenance.json``)
by running the real extractors over the captures in jsdom and fingerprinting
with ``mcp_core.resilience.shape_signature``. Two consumers:

* ``onlinetrade_selfcheck`` compares a live payload against
  ``SEARCH_SHAPE_REFERENCE`` and reports HOW the shape moved (missing/added
  paths) instead of only "zero tiles";
* ``tests/test_shape_reference.py`` asserts the references still agree with
  the fixtures, so the registry cannot go stale silently.

Never edit by hand: regenerate by re-running the extractor over a fresh
captured page and replacing the fingerprint.
"""
# START_MODULE_CONTRACT
# PURPOSE: Pin captured OnlineTrade search and card extractor payload shapes for runtime and selfcheck drift checks.
# SCOPE: Immutable fingerprint tuples measured from committed fixtures; no I/O or logic.
# DEPENDS: None (stdlib __future__).
# LINKS: M-ONLINETRADE; R-ONLINETRADE-CONNECTOR; R-DRIFT; R-SHAPE-DRIFT-WARNING.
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
    "items[].club_price_text:null",
    "items[].image_url:str",
    "items[].is_available:bool",
    "items[].mpn:str",
    "items[].old_price_marked:bool",
    "items[].old_price_text:null",
    "items[].price_meta:null",
    "items[].price_text:str",
    "items[].price_texts.attached[]:str",
    "items[].price_texts.other:empty_array",
    "items[].product_id:str",
    "items[].rating_text:str",
    "items[].review_count_text:str",
    "items[].title:str",
    "items[].url:str",
    "page_url:str",
    "servicepipe_wall:bool",
    "title:str",
)

CARD_SHAPE_REFERENCE: tuple[str, ...] = (
    "canonical_url:str",
    "club_price_text:null",
    "is_available:bool",
    "mpn:str",
    "not_found:bool",
    "old_price_marked:bool",
    "old_price_text:str",
    "page_title:str",
    "page_url:str",
    "price_meta:str",
    "price_text:str",
    "price_texts.attached[]:str",
    "price_texts.other:empty_array",
    "product_id:str",
    "rating_text:str",
    "review_count_text:str",
    "servicepipe_wall:bool",
    "title:str",
)

# Paths whose PRESENCE the parser depends on; the value type may vary with the
# data (e.g. null on an unpriced or unrated tile). A live payload missing one
# of these keys entirely is structural drift.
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
