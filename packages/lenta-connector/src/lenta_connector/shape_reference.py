"""Reference shape signatures for Lenta api-gateway v1 catalog JSON endpoints.

Generated from real captured fixtures under ``tests/fixtures/`` via
``mcp_core.resilience.shape_signature``.
"""
# START_MODULE_CONTRACT
# PURPOSE: Hold captured api-gateway v1 shape signatures and required key paths for Lenta.
# SCOPE: Pure static reference tuples; no I/O.
# DEPENDS: None (stdlib only).
# LINKS: M-LENTA; M-RESILIENCE; R-DRIFT; R-SELFCHECK-GATES-PRICE.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# SEARCH_SHAPE_REFERENCE: Captured shape signature for POST /api-gateway/v1/catalog/items.
# CARD_SHAPE_REFERENCE: Captured shape signature for GET /api-gateway/v1/catalog/items/{id}.
# SEARCH_REQUIRED_KEYS: Required key names for search responses.
# CARD_REQUIRED_KEYS: Required key names for product card responses.
# END_MODULE_MAP

from __future__ import annotations

SEARCH_SHAPE_REFERENCE: tuple[str, ...] = (
    "categories[].id:int",
    "categories[].name:str",
    "categories[].slug:str",
    "filters:empty_array",
    "items[].count:int",
    "items[].display.name:str",
    "items[].display.package:str",
    "items[].features.isBlockedForSale:bool",
    "items[].features.isWeight:bool",
    "items[].id:int",
    "items[].name:str",
    "items[].prices.cost:int",
    "items[].prices.costRegular:int",
    "items[].prices.isLoyaltyCardPrice:bool",
    "items[].prices.isPromoactionPrice:bool",
    "items[].prices.isQuantPrice:bool",
    "items[].prices.isSubscriptionPrice:bool",
    "items[].prices.price:int",
    "items[].prices.priceRegular:int",
    "items[].quantityDiscount:empty_array",
    "items[].quantityDiscountPromo:empty_array",
    "items[].rating.rate:float",
    "items[].rating.votes:int",
    "items[].slug:str",
    "items[].storeId:int",
    "items[].units.itemUnit:str",
    "items[].units.itemUnitQuantity:int",
    "items[].units.saleUnit:str",
    "items[].units.saleUnitQuantity:int",
    "items[].weight.gross:int",
    "items[].weight.net:int",
    "items[].weight.package:str",
    "recommendationId:str",
    "total:int",
)

CARD_SHAPE_REFERENCE: tuple[str, ...] = (
    "attributes[].alias:str",
    "attributes[].name:str",
    "attributes[].value:str",
    "count:int",
    "display.name:str",
    "display.package:str",
    "features.isBlockedForSale:bool",
    "features.isWeight:bool",
    "id:int",
    "name:str",
    "nutrition.calories:int",
    "nutrition.carbs:float",
    "nutrition.fat:float",
    "nutrition.protein:int",
    "prices.cost:int",
    "prices.costRegular:int",
    "prices.isLoyaltyCardPrice:bool",
    "prices.isPromoactionPrice:bool",
    "prices.isQuantPrice:bool",
    "prices.isSubscriptionPrice:bool",
    "prices.price:int",
    "prices.priceRegular:int",
    "rating.rate:float",
    "rating.votes:int",
    "slug:str",
    "storeId:int",
    "units.itemUnit:str",
    "units.saleUnit:str",
    "weight.gross:int",
    "weight.net:int",
    "weight.package:str",
)

SEARCH_REQUIRED_KEYS: tuple[str, ...] = (
    "items",
    "total",
)

CARD_REQUIRED_KEYS: tuple[str, ...] = (
    "id",
    "name",
    "prices",
)
