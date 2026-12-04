"""Reference shape signatures for M.Video BFF JSON endpoints.

Generated from the real captured fixtures under ``tests/fixtures/`` via
``mcp_core.resilience.shape_signature``. Used by ``mvideo_search``,
``mvideo_card`` and ``mvideo_selfcheck`` to distinguish structural upstream
drift from ordinary empty results or transport failures.
"""
# START_MODULE_CONTRACT
# PURPOSE: Hold captured BFF shape signatures and required key paths for M.Video.
# SCOPE: Pure static reference tuples; no I/O.
# DEPENDS: None (stdlib only).
# LINKS: M-MVIDEO; M-RESILIENCE; R-DRIFT; R-SELFCHECK-GATES-PRICE.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# SEARCH_SHAPE_REFERENCE: Captured shape signature for /bff/products/v2/search.
# DETAILS_SHAPE_REFERENCE: Captured shape signature for /bff/product-details/list.
# PRICES_SHAPE_REFERENCE: Captured shape signature for /bff/products/prices.
# CARD_SHAPE_REFERENCE: Captured shape signature for /bff/product-details.
# SEARCH_REQUIRED_KEYS: Required path prefixes for search IDs.
# DETAILS_REQUIRED_KEYS: Required path prefixes for product details list.
# PRICES_REQUIRED_KEYS: Required path prefixes for product prices.
# CARD_REQUIRED_KEYS: Required path prefixes for single product card.
# END_MODULE_MAP

from __future__ import annotations

SEARCH_SHAPE_REFERENCE: tuple[str, ...] = (
    "body.categories[].children[].children:<truncated>",
    "body.categories[].children[].count:<truncated>",
    "body.categories[].children[].id:<truncated>",
    "body.categories[].children[].name:<truncated>",
    "body.categories[].children[].translitName:<truncated>",
    "body.categories[].count:int",
    "body.categories[].id:str",
    "body.categories[].name:str",
    "body.categories[].translitName:str",
    "body.context:str",
    "body.filters[].codes[]:int",
    "body.filters[].criterias[].count:<truncated>",
    "body.filters[].criterias[].name:<truncated>",
    "body.filters[].criterias[].selected:<truncated>",
    "body.filters[].criterias[].translitName:<truncated>",
    "body.filters[].criterias[].translitValue:<truncated>",
    "body.filters[].criterias[].value:<truncated>",
    "body.filters[].name:str",
    "body.filters[].selected:bool",
    "body.filters[].translitName:str",
    "body.filters[].type:str",
    "body.products[]:str",
    "body.selected_categories_ids:empty_array",
    "body.stencils.400839571.adctx:str",
    "body.total:int",
    "body.type:str",
    "messages:empty_array",
    "success:bool",
)

DETAILS_SHAPE_REFERENCE: tuple[str, ...] = (
    "body.products[].brandId:str",
    "body.products[].brandName:str",
    "body.products[].category.id:str",
    "body.products[].category.name:str",
    "body.products[].image:str",
    "body.products[].images[]:str",
    "body.products[].isMprimeSubscription:bool",
    "body.products[].isPreorder:bool",
    "body.products[].materialCisNumber:str",
    "body.products[].materialSource:str",
    "body.products[].modelName:str",
    "body.products[].name:str",
    "body.products[].nameTranslit:str",
    "body.products[].productId:str",
    "body.products[].productType:str",
    "body.products[].properties:null",
    "body.products[].propertiesPortion[].id:<truncated>",
    "body.products[].propertiesPortion[].measure:<truncated>",
    "body.products[].propertiesPortion[].name:<truncated>",
    "body.products[].propertiesPortion[].nameDescription:<truncated>",
    "body.products[].propertiesPortion[].priority:<truncated>",
    "body.products[].propertiesPortion[].value:<truncated>",
    "body.products[].propertiesPortion[].valueDescription:<truncated>",
    "body.products[].rating.count:int",
    "body.products[].rating.percent:null",
    "body.products[].rating.star:float",
    "body.products[].rating.star:int",
    "body.products[].saleLegal:bool",
    "body.products[].status.availableOnlyInRetailStore:bool",
    "body.products[].status.isCannotBeExchanged:bool",
    "body.products[].status.isPrepayment:bool",
    "body.products[].status.showCase:bool",
    "body.products[].status.soldOut:bool",
    "body.products[].sublicense:bool",
    "body.products[].supplier.address:str",
    "body.products[].supplier.id:str",
    "body.products[].supplier.inn:str",
    "body.products[].supplier.marketingName:str",
    "body.products[].supplier.name:str",
    "body.products[].supplier.ogrn:str",
    "body.products[].supplier.phone:str",
    "body.products[].supplier.workSchedule:str",
    "body.products[].supplier:null",
    "body.products[].usedProductType:null",
    "body.products[].vendorCatalog:null",
    "body.products[].weight:float",
    "messages:empty_array",
    "success:bool",
)

PRICES_SHAPE_REFERENCE: tuple[str, ...] = (
    "body.materialPrices[].bonusRubles.breakdown[]:<truncated>",
    "body.materialPrices[].bonusRubles.productId:str",
    "body.materialPrices[].bonusRubles.total:int",
    "body.materialPrices[].price.applyPersonalPrice:bool",
    "body.materialPrices[].price.basePrice:int",
    "body.materialPrices[].price.basePromoPrice:int",
    "body.materialPrices[].price.discounts:empty_array",
    "body.materialPrices[].price.discounts[]:<truncated>",
    "body.materialPrices[].price.isFinalPrice:bool",
    "body.materialPrices[].price.isSpasiboApplicable:bool",
    "body.materialPrices[].price.isSpasiboAvailability:bool",
    "body.materialPrices[].price.productId:str",
    "body.materialPrices[].price.salePrice:int",
    "body.materialPrices[].productId:str",
    "messages:empty_array",
    "success:bool",
)

CARD_SHAPE_REFERENCE: tuple[str, ...] = (
    "body.blocksOrder:null",
    "body.brandId:str",
    "body.brandName:str",
    "body.brandNameTranslit:str",
    "body.category.id:str",
    "body.category.name:str",
    "body.certificates[]:str",
    "body.customNotifications:empty_array",
    "body.description:str",
    "body.groups[].groupId:str",
    "body.groups[].level:int",
    "body.groups[].name:str",
    "body.groups[].seoId:str",
    "body.groups[].translitName:str",
    "body.image:str",
    "body.images3d:empty_array",
    "body.imagesBig:empty_array",
    "body.images[]:str",
    "body.instructions[]:str",
    "body.isMprimeSubscription:bool",
    "body.isPreorder:bool",
    "body.isWatchOnlineBtnVisible:bool",
    "body.linkRosreestrCertificate:str",
    "body.materialCisNumber:str",
    "body.materialSource:str",
    "body.modelName:str",
    "body.multiofferInfo:null",
    "body.name:str",
    "body.nameTranslit:str",
    "body.productId:str",
    "body.productType:str",
    "body.properties.all[].name:str",
    "body.properties.all[].priority:int",
    "body.properties.all[].properties[]:<truncated>",
    "body.properties.key[].name:str",
    "body.properties.key[].priority:int",
    "body.properties.key[].properties[]:<truncated>",
    "body.rating.count:int",
    "body.rating.percent:null",
    "body.rating.star:float",
    "body.saleLegal:bool",
    "body.status.availableOnlyInRetailStore:bool",
    "body.status.isCannotBeExchanged:bool",
    "body.status.isPrepayment:bool",
    "body.status.showCase:bool",
    "body.status.soldOut:bool",
    "body.sublicense:bool",
    "body.supplier:null",
    "body.usedProductType:null",
    "body.variants[][].attributeId:int",
    "body.variants[][].attributeName:str",
    "body.variants[][].values[]:<truncated>",
    "body.vendorCatalog:null",
    "body.videos[]:str",
    "body.watchOnlineBtnId:null",
    "body.weight:float",
    "messages:empty_array",
    "success:bool",
)

SEARCH_REQUIRED_KEYS: tuple[str, ...] = (
    "success",
    "body.products[]",
    "body.total",
)

DETAILS_REQUIRED_KEYS: tuple[str, ...] = (
    "success",
    "body.products[].productId",
    "body.products[].name",
)

PRICES_REQUIRED_KEYS: tuple[str, ...] = (
    "success",
    "body.materialPrices[].productId",
    "body.materialPrices[].price.salePrice",
)

CARD_REQUIRED_KEYS: tuple[str, ...] = (
    "success",
    "body.productId",
    "body.name",
)
