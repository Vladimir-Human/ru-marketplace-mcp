"""Reference shape signatures for Eldorado React Router v7 single-fetch payloads.

Generated from the real captured fixtures under ``tests/fixtures/`` via
``mcp_core.resilience.shape_signature`` over the decoded search chunk and card
route metadata. Used by ``eldorado_search``, ``eldorado_card`` and
``eldorado_selfcheck`` to distinguish structural upstream drift from ordinary
empty results or transport blocks.
"""
# START_MODULE_CONTRACT
# PURPOSE: Hold captured single-fetch shape signatures and required key paths for Eldorado.
# SCOPE: Pure static reference tuples; no I/O.
# DEPENDS: None (stdlib only).
# LINKS: M-ELDORADO; M-RESILIENCE; R-DRIFT; R-SELFCHECK-GATES-PRICE.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# SEARCH_SHAPE_REFERENCE: Captured shape signature for decoded /search.data chunk.
# CARD_SHAPE_REFERENCE: Captured shape signature for decoded /products/<id>.data route summary.
# SEARCH_REQUIRED_KEYS: Required path prefixes for Eldorado search items.
# CARD_REQUIRED_KEYS: Required path prefixes for Eldorado product card.
# END_MODULE_MAP

from __future__ import annotations

SEARCH_SHAPE_REFERENCE: tuple[str, ...] = (
    "items[].badges:null",
    "items[].badges[].background_color:str",
    "items[].badges[].text:str",
    "items[].badges[].text_color:str",
    "items[].badges[].tooltip:str",
    "items[].badges[].url:str",
    "items[].bonus:int",
    "items[].customerPrice:int",
    "items[].discountPercent:int",
    "items[].images[]:str",
    "items[].isLastChance:bool",
    "items[].maxQuantity:int",
    "items[].minEtaHours:int",
    "items[].minEtaLabel:str",
    "items[].priceLabel:str",
    "items[].priceOldLabel:str",
    "items[].productId:str",
    "items[].rating:float",
    "items[].rating:int",
    "items[].reviewsCount:int",
    "items[].skuId:int",
    "items[].slug:str",
    "items[].thumbnail.alt:str",
    "items[].thumbnail.url:str",
    "items[].title:str",
    "total:int",
)

CARD_SHAPE_REFERENCE: tuple[str, ...] = (
    "priceBlock.discountPercent:int",
    "priceBlock.priceLabel:str",
    "priceBlock.priceOldLabel:str",
    "seller.address:str",
    "seller.id:str",
    "seller.inn:str",
    "seller.legalName:str",
    "seller.logoUrl:str",
    "seller.name:str",
    "stickyHeader.imageUrl:str",
    "stickyHeader.name:str",
    "stickyHeader.rating:float",
    "stickyHeader.reviewsCount:int",
    "summary.isOutOfStock:bool",
    "summary.kind:str",
    "summary.leftoversQuantity:int",
    "summary.name:str",
)

SEARCH_REQUIRED_KEYS: tuple[str, ...] = (
    "total",
    "items[].skuId",
    "items[].title",
    "items[].customerPrice",
)

CARD_REQUIRED_KEYS: tuple[str, ...] = (
    "summary.name",
    "summary.isOutOfStock",
    "priceBlock.priceLabel",
)
