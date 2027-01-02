"""Query filters need affirmative evidence unless the query itself requests a negation.

START_MODULE_CONTRACT
PURPOSE: Check local negation in grocery deal matching.
SCOPE: Pure ranking of synthetic offers, without store access or history.
DEPENDS: compare_connector.deals, deal_models, models_output; pytest.
LINKS: M-COMPARE-DEALS; R-COMPARE-GROCERY-DEALS.ranking; R-NO-FABRICATION.
END_MODULE_CONTRACT
START_MODULE_MAP
  test_query_*: Only the term directly qualified by a negation changes meaning.
END_MODULE_MAP
"""

from datetime import UTC, datetime

import pytest
from compare_connector.deal_models import DealCandidate, DealRequest, DealTerms
from compare_connector.deals import rank_deals
from compare_connector.models_output import MarketOffer


def _deal(pid: str, title: str, brand: str = "") -> DealCandidate:
    return DealCandidate(
        MarketOffer(source="globus", product_id=pid, title=title, brand=brand, price_rub=80, in_stock=True),
        observed_at="2026-12-21T11:59:00Z",
        fresh=True,
        terms=(DealTerms(promotion_type="direct_discount", old_price_rub=100),),
    )


@pytest.mark.req("R-COMPARE-GROCERY-DEALS.ranking", "R-NO-FABRICATION")
@pytest.mark.parametrize(
    ("query", "unrelated"),
    [
        ("кофе", "Напиток без кофе 250 г"),
        ("кофе 250 г", "Напиток НЕ кофе 250 г"),
        ("кофе", "Напиток NOT «кофе» 250 г"),
        ("кофе без сахара", "Кофе с добавлением сахара без молока 250 г"),
    ],
)
def test_query_attaches_negation_to_the_correct_term(query, unrelated):
    rows = [_deal("coffee", "Кофе без сахара 250 г"), _deal("other", unrelated)]
    now = datetime(2026, 12, 21, 12, tzinfo=UTC)
    if query == "кофе":
        category = rank_deals(DealRequest(category="кофе"), rows, now=now)
        assert [row.product_id for row in category.promotions] == ["coffee"]
    result = rank_deals(DealRequest(query=query), rows, now=now)
    assert [row.product_id for row in result.promotions] == ["coffee"]


@pytest.mark.req("R-COMPARE-GROCERY-DEALS.ranking", "R-NO-FABRICATION")
def test_query_checks_negation_in_brand_text_too():
    rows = [_deal("yes", "Напиток 250 г", "Alfa"), _deal("no", "Напиток 250 г", "Not Alfa")]
    result = rank_deals(DealRequest(query="Alfa напиток"), rows, now=datetime(2026, 12, 21, 12, tzinfo=UTC))
    assert [row.product_id for row in result.promotions] == ["yes"]
