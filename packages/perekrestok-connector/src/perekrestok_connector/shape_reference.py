"""Reference shape keys and fingerprints for Perekrestok (perekrestok.ru) customer API payloads.

Pinned to ``tests/fixtures/search_coffee.json`` and ``tests/fixtures/card_bananas.json``
via ``tests/test_shape_reference.py`` so upstream structural drift surfaces loudly.
"""
# START_MODULE_CONTRACT
# PURPOSE: Pin required key paths and parsed output shapes for Perekrestok customer API search and card JSON.
# SCOPE: Immutable tuple constants and pure missing-key helper; no I/O.
# DEPENDS: collections.abc.Iterable.
# LINKS: M-PEREKRESTOK; R-PEREKRESTOK-CONNECTOR; R-DRIFT; R-SHAPE-DRIFT-WARNING.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# SEARCH_REQUIRED_KEYS: Parser-critical paths in /catalog/product/feed JSON whose absence flags structural drift.
# CARD_REQUIRED_KEYS: Parser-critical paths in /catalog/product/plu<plu> JSON whose absence flags structural drift.
# SEARCH_OUTPUT_SHAPE: Measured shape_signature of parsed search_coffee.json items.
# CARD_OUTPUT_SHAPE: Measured shape_signature of parsed card_bananas.json output.
# missing_required_paths: Return required key paths absent from a shape_signature sequence.
# END_MODULE_MAP

from __future__ import annotations

from collections.abc import Iterable

# START_BLOCK_SHAPE_REFERENCES
SEARCH_REQUIRED_KEYS: tuple[str, ...] = (
    "content.items[].masterData.plu",
    "content.items[].title",
    "content.items[].priceTag.price",
    "content.items[].balanceState",
)

CARD_REQUIRED_KEYS: tuple[str, ...] = (
    "content.plu",
    "content.title",
    "content.priceTag.price",
    "content.masterData.unitName",
    "content.balanceState",
)

SEARCH_OUTPUT_SHAPE: tuple[str, ...] = (
    "items[].card_price_rub:null",
    "items[].image_url:str",
    "items[].is_available:bool",
    "items[].is_weighted:bool",
    "items[].old_price_rub:float",
    "items[].package_text:str",
    "items[].price_rub:float",
    "items[].product_id:str",
    "items[].promo_condition:null",
    "items[].rating:float",
    "items[].rating_count:int",
    "items[].review_count:int",
    "items[].title:str",
    "items[].unit:str",
    "items[].url:str",
    "items[].volume_ml:null",
    "items[].weight_g:int",
)

CARD_OUTPUT_SHAPE: tuple[str, ...] = (
    "brand:null",
    "card_price_rub:null",
    "category:str",
    "description:null",
    "features.Белки:str",
    "features.Жиры:str",
    "features.Ккал:str",
    "features.Производитель:str",
    "features.Состав:str",
    "features.Срок хранения макс.:str",
    "features.Страна:str",
    "features.Температура хранения макс.:str",
    "features.Температура хранения мин.:str",
    "features.Тип обработки (фрукты/овощи):str",
    "features.Тип овоща/фрукта/ягоды:str",
    "features.Тип продукта:str",
    "features.Углеводы:str",
    "features.Фасовка:str",
    "image_url:str",
    "is_available:bool",
    "is_weighted:bool",
    "old_price_rub:null",
    "package_text:str",
    "price_rub:float",
    "product_id:str",
    "promo_condition:null",
    "rating:float",
    "rating_count:int",
    "review_count:int",
    "status:str",
    "tier_used:str",
    "title:str",
    "unit:str",
    "url:str",
    "volume_ml:null",
    "weight_g:null",
)


def missing_required_paths(signature: Iterable[str], required: Iterable[str]) -> list[str]:
    """Return every required path that has no matching entry in ``signature``."""
    entries = set(signature)
    return [path for path in required if not any(entry == path or entry.startswith(f"{path}:") for entry in entries)]


# END_BLOCK_SHAPE_REFERENCES
