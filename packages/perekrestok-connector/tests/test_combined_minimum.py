"""Keep a structured minimum alongside the X5 label in both native price layouts."""

import pytest
from perekrestok_connector.parser import resolve_price_tag


@pytest.mark.req("R-PEREKRESTOK-CONNECTOR.prices", "R-NO-FABRICATION")
@pytest.mark.parametrize(
    "prices",
    [{"price": 19900, "unitPriceWithConditionalDiscount": 14900}, {"price": 14900, "grossPrice": 19900}],
)
def test_club_badge_does_not_replace_the_minimum(prices):
    tag = {**prices, "discountMinimumAmount": 2, "discountCondition": "Х5 Клуб"}
    regular, old, conditional, label = resolve_price_tag(tag, is_available=True)
    assert (regular, old, conditional) == (199, None, 149)
    assert "Х5 Клуб" in label and "от 2 шт" in label
