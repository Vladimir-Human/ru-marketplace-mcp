"""Reference shape signatures for Magnit webgate v2 JSON endpoints.

Generated from real captured fixtures under ``tests/fixtures/`` via
``mcp_core.resilience.shape_signature``.
"""
# START_MODULE_CONTRACT
# PURPOSE: Hold captured webgate v2 shape signatures and required key paths for Magnit.
# SCOPE: Pure static reference tuples; no I/O.
# DEPENDS: None (stdlib only).
# LINKS: M-MAGNIT; M-RESILIENCE; R-DRIFT; R-SELFCHECK-GATES-PRICE.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# SEARCH_SHAPE_REFERENCE: Captured shape signature for POST /webgate/v2/goods/search.
# CARD_SHAPE_REFERENCE: Captured shape signature for GET /webgate/v2/goods/{id}/stores/{storeCode}.
# SEARCH_REQUIRED_KEYS: Required key prefixes for search responses.
# CARD_REQUIRED_KEYS: Required key prefixes for card responses.
# END_MODULE_MAP

from __future__ import annotations

SEARCH_SHAPE_REFERENCE: tuple[str, ...] = (
    "category:null",
    "complimentaryItemCount:int",
    "containerConfig.media.backgroundColor:str",
    "containerConfig.media.cornerRadius:int",
    "correctedTerm:str",
    "fastCategories:empty_array",
    "items[].badges[].backgroundColor:str",
    "items[].badges[].backgroundGradient:str",
    "items[].badges[].backgroundIcon:str",
    "items[].badges[].text:str",
    "items[].badges[].textColor:str",
    "items[].catalogType:str",
    "items[].gallery[].type:str",
    "items[].gallery[].url:str",
    "items[].id:str",
    "items[].isAdditionalActionRequired:bool",
    "items[].isBiometryRequired:bool",
    "items[].isForAdults:bool",
    "items[].isInFavorites:null",
    "items[].isLowStock:null",
    "items[].name:str",
    "items[].needPassport:bool",
    "items[].orderProperties.minOrderQuantity:int",
    "items[].orderProperties.orderStepQuantity:int",
    "items[].orders:null",
    "items[].pickupOnly:bool",
    "items[].price:int",
    "items[].productId:str",
    "items[].promotion.discountPercent:null",
    "items[].promotion.endDate:null",
    "items[].promotion.isPromotion:bool",
    "items[].promotion.oldPrice:null",
    "items[].quantity:int",
    "items[].ratings.commentsCount:int",
    "items[].ratings.external:null",
    "items[].ratings.rating:float",
    "items[].ratings.rating:int",
    "items[].ratings.scoresCount:int",
    "items[].seoCode:str",
    "items[].service:str",
    "items[].skuGroupId:null",
    "items[].skuIds:null",
    "items[].storeCode:str",
    "items[].targetCart:str",
    "items[].weighted.isWeighted:bool",
    "items[].weighted.minStep:null",
    "items[].weighted.shelfLabel:null",
    "items[].weighted.shelfWeight:null",
    "items[].weighted.step:null",
    "items[].weighted.unitLabel:null",
    "items[].weighted.unitPrice:null",
    "offerCategoryIds:null",
    "pagination.hasMore:bool",
    "pagination.limit:int",
    "pagination.nextOffset:int",
    "pagination.offset:int",
    "pagination.totalCount:int",
    "resultId:str",
    "term:str",
    "videoDelay:int",
)

CARD_SHAPE_REFERENCE: tuple[str, ...] = (
    "badges:empty_array",
    "categories[]:int",
    "characteristics:empty_array",
    "containerConfig.media.backgroundColor:str",
    "containerConfig.media.cornerRadius:int",
    "details[].groupId:int",
    "details[].groupName:str",
    "details[].isHidden:bool",
    "details[].isHiddenDetails:bool",
    "details[].name:str",
    "details[].parameters:empty_array",
    "details[].parameters[].isCopyable:bool",
    "details[].parameters[].name:str",
    "details[].parameters[].value:str",
    "details[].type:str",
    "details[].value:str",
    "gallery[].type:str",
    "gallery[].url:str",
    "id:str",
    "isBiometryRequired:bool",
    "isForAdults:bool",
    "isMissing:bool",
    "multicard.features[].name:str",
    "multicard.features[].type:str",
    "multicard.name:str",
    "name:str",
    "needPassport:bool",
    "pageUrl:str",
    "pickupOnly:bool",
    "price:int",
    "promotion.discountPercent:int",
    "promotion.endDate:str",
    "promotion.isPromotion:bool",
    "promotion.oldPrice:int",
    "quantity:int",
    "ratings.commentsCount:int",
    "ratings.external:null",
    "ratings.rating:float",
    "ratings.scoresCount:int",
    "seoCode:str",
    "storeCode:str",
    "weighted.isWeighted:bool",
    "weighted.minStep:null",
    "weighted.shelfLabel:null",
    "weighted.shelfWeight:null",
    "weighted.step:null",
    "weighted.unitLabel:null",
    "weighted.unitPrice:null",
)

SEARCH_REQUIRED_KEYS: tuple[str, ...] = (
    "items",
    "pagination",
)

CARD_REQUIRED_KEYS: tuple[str, ...] = (
    "id",
    "name",
    "price",
)
