"""Reference shape keys and fingerprints for Pyaterochka (5ka.ru) v2 payloads.

Pinned to ``tests/fixtures/search_milk.json`` and ``tests/fixtures/card_milk.json``
via ``tests/test_shape_reference.py`` so upstream structural drift surfaces loudly.
"""
# START_MODULE_CONTRACT
# PURPOSE: Pin required key paths and parsed output shapes for Pyaterochka v2 search and card JSON.
# SCOPE: Immutable tuple constants and pure missing-key helper; no I/O.
# DEPENDS: collections.abc.Iterable.
# LINKS: M-PYATEROCHKA; R-PYATEROCHKA-CONNECTOR; R-DRIFT; R-SHAPE-DRIFT-WARNING.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# SEARCH_REQUIRED_KEYS: Parser-critical paths in v2 search JSON whose absence flags structural drift.
# CARD_REQUIRED_KEYS: Parser-critical paths in v2 card JSON whose absence flags structural drift.
# SEARCH_OUTPUT_SHAPE: Measured shape_signature of parsed search_milk.json items.
# CARD_OUTPUT_SHAPE: Measured shape_signature of parsed card_milk.json output.
# missing_required_paths: Return required key paths absent from a shape_signature sequence.
# END_MODULE_MAP

from __future__ import annotations

from collections.abc import Iterable

# START_BLOCK_SHAPE_REFERENCES
SEARCH_REQUIRED_KEYS: tuple[str, ...] = (
    "products[].plu",
    "products[].name",
    "products[].prices.regular",
    "products[].uom",
    "products[].is_available",
)

CARD_REQUIRED_KEYS: tuple[str, ...] = (
    "plu",
    "name",
    "prices[].value",
    "prices[].placement_type",
    "uom",
    "is_available",
)

SEARCH_OUTPUT_SHAPE: tuple[str, ...] = (
    "items[].card_price_rub:float",
    "items[].card_price_rub:null",
    "items[].image_url:str",
    "items[].is_available:bool",
    "items[].is_weighted:bool",
    "items[].old_price_rub:float",
    "items[].old_price_rub:null",
    "items[].package_text:str",
    "items[].price_rub:float",
    "items[].product_id:str",
    "items[].promo_condition:null",
    "items[].promo_condition:str",
    "items[].rating:float",
    "items[].review_count:int",
    "items[].title:str",
    "items[].unit:str",
    "items[].url:str",
    "items[].volume_ml:int",
    "items[].weight_g:null",
)

CARD_OUTPUT_SHAPE: tuple[str, ...] = (
    "brand:str",
    "card_price_rub:null",
    "category:str",
    "image_url:str",
    "ingredients:str",
    "is_available:bool",
    "is_weighted:bool",
    "nutrients.белки:str",
    "nutrients.жиры:str",
    "nutrients.ккал:str",
    "nutrients.углеводы:str",
    "old_price_rub:null",
    "package_text:str",
    "price_rub:float",
    "product_id:str",
    "promo_condition:null",
    "rating:float",
    "review_count:int",
    "status:str",
    "tier_used:str",
    "title:str",
    "unit:str",
    "url:str",
    "volume_ml:int",
    "weight_g:int",
)


def missing_required_paths(signature: Iterable[str], required: Iterable[str]) -> list[str]:
    """Return every required path that has no matching entry in ``signature``."""
    entries = set(signature)
    return [path for path in required if not any(entry == path or entry.startswith(f"{path}:") for entry in entries)]


# END_BLOCK_SHAPE_REFERENCES
