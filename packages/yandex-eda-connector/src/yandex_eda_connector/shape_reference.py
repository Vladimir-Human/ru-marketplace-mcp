"""Reference shape signatures for Yandex Eda Retail JSON API responses."""
# START_MODULE_CONTRACT
# PURPOSE: Hold captured JSON shape signatures and required key paths for Yandex Eda retail search and card endpoints.
# SCOPE: Pure static reference tuples; no I/O.
# DEPENDS: None (stdlib only).
# LINKS: M-YANDEX-EDA; M-RESILIENCE; R-DRIFT; R-SELFCHECK-GATES-PRICE.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# SEARCH_SHAPE_REFERENCE: Captured shape signature for /eats/v1/full-text-search/v1/search.
# CARD_SHAPE_REFERENCE: Captured shape signature for /api/v2/menu/product.
# SEARCH_REQUIRED_KEYS: Required key families for Yandex Eda retail search responses.
# CARD_REQUIRED_KEYS: Required key families for Yandex Eda product card responses.
# END_MODULE_MAP

from __future__ import annotations

SEARCH_SHAPE_REFERENCE: tuple[str, ...] = (
    "blocks[].payload[].available:bool",
    "blocks[].payload[].brand.slug:<truncated>",
    "blocks[].payload[].business:str",
    "blocks[].payload[].delivery.text:<truncated>",
    "blocks[].payload[].items[]:<truncated>",
    "blocks[].payload[].picture.ratio:<truncated>",
    "blocks[].payload[].picture.url:<truncated>",
    "blocks[].payload[].price_category.title:<truncated>",
    "blocks[].payload[].slug:str",
    "blocks[].payload[].title:str",
    "blocks[].title:str",
    "blocks[].type:str",
    "currency.code:str",
    "currency.sign:str",
    "currency.template:str",
    "currency.text:str",
    "header.text:str",
)

CARD_SHAPE_REFERENCE: tuple[str, ...] = (
    "categories[].id:str",
    "categories[].name:str",
    "detailed_data[].payload.categories[].meta:<truncated>",
    "detailed_data[].payload.categories[].name:<truncated>",
    "detailed_data[].payload.categories[].slug:<truncated>",
    "detailed_data[].payload.energy_values[].name:<truncated>",
    "detailed_data[].payload.energy_values[].value:<truncated>",
    "detailed_data[].payload.icon.dark:str",
    "detailed_data[].payload.icon.light:str",
    "detailed_data[].payload.legal_info.blocks[]:<truncated>",
    "detailed_data[].payload.legal_info.button.text:<truncated>",
    "detailed_data[].payload.legal_info.card_button.image:<truncated>",
    "detailed_data[].payload.legal_info.card_button.text:<truncated>",
    "detailed_data[].payload.legal_info.footer.color:<truncated>",
    "detailed_data[].payload.legal_info.footer.value:<truncated>",
    "detailed_data[].payload.legal_info.title.color:<truncated>",
    "detailed_data[].payload.legal_info.title.value:<truncated>",
    "detailed_data[].payload.legal_info.type:str",
    "detailed_data[].payload.pictures[].scale:<truncated>",
    "detailed_data[].payload.pictures[].url:<truncated>",
    "detailed_data[].payload.product_descriptions[].text:<truncated>",
    "detailed_data[].payload.product_descriptions[].title:<truncated>",
    "detailed_data[].payload.promo_badges[].badgeColor:<truncated>",
    "detailed_data[].payload.promo_badges[].id:<truncated>",
    "detailed_data[].payload.promo_badges[].name:<truncated>",
    "detailed_data[].payload.promo_badges[].pictureUri:<truncated>",
    "detailed_data[].payload.promo_badges[].text:<truncated>",
    "detailed_data[].payload.promo_badges[].textColor:<truncated>",
    "detailed_data[].payload.promo_badges[].type:<truncated>",
    "detailed_data[].payload.text:str",
    "detailed_data[].payload.themed_subtitle.color.dark:<truncated>",
    "detailed_data[].payload.themed_subtitle.color.light:<truncated>",
    "detailed_data[].payload.themed_subtitle.value:str",
    "detailed_data[].payload.themed_title.color.dark:<truncated>",
    "detailed_data[].payload.themed_title.color.light:<truncated>",
    "detailed_data[].payload.themed_title.value:str",
    "detailed_data[].payload.title:str",
    "detailed_data[].title:str",
    "detailed_data[].type:str",
    "menu_item.adult:bool",
    "menu_item.available:bool",
    "menu_item.decimalPrice:str",
    "menu_item.decimalPromoPrice:str",
    "menu_item.description:str",
    "menu_item.id:int",
    "menu_item.inStock:int",
    "menu_item.name:str",
    "menu_item.optionGroups:empty_array",
    "menu_item.picture.scale:str",
    "menu_item.picture.url:str",
    "menu_item.price:int",
    "menu_item.priceColor.dark:str",
    "menu_item.priceColor.light:str",
    "menu_item.promoPrice:int",
    "menu_item.promoTypes[].badgeColor[].theme:<truncated>",
    "menu_item.promoTypes[].badgeColor[].value:<truncated>",
    "menu_item.promoTypes[].id:int",
    "menu_item.promoTypes[].name:str",
    "menu_item.promoTypes[].pictureUri:str",
    "menu_item.promoTypes[].text:str",
    "menu_item.promoTypes[].textColor[].theme:<truncated>",
    "menu_item.promoTypes[].textColor[].value:<truncated>",
    "menu_item.promoTypes[].type:str",
    "menu_item.public_id:str",
    "menu_item.rating.icon.dark:str",
    "menu_item.rating.icon.light:str",
    "menu_item.rating.text:str",
    "menu_item.shippingType:str",
    "menu_item.sku_id:str",
    "menu_item.slug:str",
    "menu_item.uid:str",
    "menu_item.weight:str",
    "menu_item.weight_data.price_per_kg:str",
    "menu_item.weight_data.promo_price_per_kg:str",
    "menu_item.weight_data.quantim_value_g:int",
    "place.currency.code:str",
    "place.currency.sign:str",
    "place.currency.template:str",
    "place.currency.text:str",
)

SEARCH_REQUIRED_KEYS: tuple[tuple[str, ...], ...] = (
    ("blocks",),
    ("header",),
)

CARD_REQUIRED_KEYS: tuple[tuple[str, ...], ...] = (
    ("menu_item.public_id", "menu_item.uid"),
    ("menu_item.name",),
)
