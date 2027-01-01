"""Yandex's conditional price is named as the page names it: paying with Yandex Pay («Пэй»).

START_MODULE_CONTRACT
PURPOSE: Prove R-YANDEX-PAY-WORDING: the field descriptions, guide text and compare notes call Yandex's
         conditional price the Yandex Pay price (earlier Yandex Plus) and claim no subscription or percentage.
SCOPE: Pydantic field descriptions of the Yandex and compare output models, the yandex guides, the skills,
       comparison notes, conditional savings and exported amounts for Market, Eda and Lavka.
DEPENDS: compare_connector.decide/models_output/server/export; Yandex, Eda and Lavka models; Eda parser;
         mcp_core.resources; pytest.
LINKS: M-YANDEX; M-COMPARE; M-COMPARE-DECIDE; R-YANDEX-PAY-WORDING; audit cycle 1 finding F-B3 (2026-11-17).
       M-COMPARE-EXPORT; M-COMPARE-CONDITIONAL-SUMMARY; R-COMPARE-CONDITIONAL-PRICE; R-NO-FABRICATION.
       R-COMPARE-CONDITIONAL-SUMMARY.summary; R-COMPARE-EXPORT.compare-formats.
KEYWORDS: first order, grocery discounts, ambiguous subscription, conditional price.
END_MODULE_CONTRACT
START_MODULE_MAP
  test_*: Keep Market payment labels distinct from ambiguous grocery amounts on each public surface.
  yandex_comparison: Run the actual comparison with in-memory search replies and history disabled.
END_MODULE_MAP
"""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from compare_connector import server
from compare_connector.decide import decide_conditional_price
from compare_connector.export import format_compare_csv, format_compare_markdown
from compare_connector.models_output import MarketOffer
from lavka_connector.models_output import LavkaSearchItemOut, LavkaSearchResponse
from mcp_core import resources
from yandex_connector.models_output import YandexCardResponse, YandexProduct, YandexSearchResponse
from yandex_eda_connector.models_output import YandexEdaSearchResponse
from yandex_eda_connector.parser import parse_fts_search_response

ROOT = Path(__file__).resolve().parents[3]
# A subscription claim or a typical discount the 2026-11-17 audit did not see (one card: 2 %).
STALE = re.compile(r"25\s*[-–]\s*30\s*%|Plus subscription|Plus-subscriber|paid subscription \(Yandex Plus\)", re.I)


def _descriptions() -> dict[str, str]:
    return {
        "YandexProduct.price_with_plus": YandexProduct.model_fields["price_with_plus"].description or "",
        "YandexCardResponse.price_with_plus": YandexCardResponse.model_fields["price_with_plus"].description or "",
        "MarketOffer.price_with_subscription_rub": MarketOffer.model_fields["price_with_subscription_rub"].description
        or "",
    }


@pytest.mark.req("R-YANDEX-PAY-WORDING")
def test_the_conditional_yandex_price_fields_name_yandex_pay() -> None:
    for name, text in _descriptions().items():
        assert "Yandex Pay" in text, name
        assert not STALE.search(text), name


@pytest.mark.req("R-YANDEX-PAY-WORDING")
def test_guides_and_skills_claim_no_subscription_or_typical_discount() -> None:
    texts = {f"guide:{key}": resources.GUIDES[key] for key in ("yandex_card", "yandex_search")}
    for rel in (
        "skills/yandex-connector/SKILL.md",
        "skills/compare-prices/SKILL.md",
        "README.en.md",
        "docs/TOOLS.ru.md",
    ):
        texts[rel] = (ROOT / rel).read_text(encoding="utf-8")
    for name, text in texts.items():
        assert not STALE.search(text), name
        assert "подписку Яндекс Плюс" not in text, name


@pytest.mark.req("R-YANDEX-PAY-WORDING")
def test_compare_names_the_yandex_amount_as_the_yandex_pay_price() -> None:
    alone = decide_conditional_price("yandex_market", "1", None, 900.0, "subscription")
    beside = decide_conditional_price("yandex_market", "1", 940.0, 900.0, "subscription")

    assert alone.note == "conditional_price: yandex_market/1: 900 RUB requires paying with Yandex Pay; not ranked"
    assert beside.note == "info:conditional_price_available: yandex_market/1: 900 RUB with Yandex Pay"


# START_BLOCK_GROCERY_CONDITIONS
@pytest.fixture(params=[(src, amount) for src in ("yandex_market", "yandex_eda", "lavka") for amount in (100, None)])
async def yandex_comparison(request, monkeypatch):
    source, regular = request.param
    row = {"product_id": "12345", "title": "Чай", "price_rub": regular}
    if source == "yandex_eda":
        # The first-order badge is folded into the same numeric field as Plus/Pay.
        item = {"id": "12345", "title": "Чай", "price": 70, "old_price": regular, "badges": ["first_order"]}
        shop = {"business": "shop", "slug": "store_1", "available": True, "items": [item]}
        items, *_ = parse_fts_search_response({"blocks": [{"type": "places", "payload": [shop]}]})
        page = YandexEdaSearchResponse(items=items, count=1)
    elif source == "lavka":
        page = LavkaSearchResponse(items=[LavkaSearchItemOut(**row, is_available=True, plus_price_rub=70)])
    else:
        page = YandexSearchResponse(items=[YandexProduct(**row, in_stock=True, price_with_plus=70)])

    async def search(**kwargs):
        return page

    tool = "yandex_search" if source == "yandex_market" else f"{source}_search"
    monkeypatch.setattr(server, "SOURCES", {source: SimpleNamespace(**{tool: search})})
    monkeypatch.setenv("MARKETPLACE_SOURCES", source)
    monkeypatch.setattr(server, "try_record_observations", lambda _: None)
    monkeypatch.delenv("COMPARE_GROCERY_LOCATION", raising=False)
    result = await server.compare_prices("чай", sources=[source], eur_rub_rate=100)
    (offer,) = result.offers
    assert (offer.source, offer.price_rub, offer.price_with_subscription_rub) == (source, regular, 70)
    assert offer.price_kind == ("regular" if regular else "subscription")
    assert result.cheapest == (offer if regular else None)
    return result, "Yandex Pay" if source == "yandex_market" else "unspecified conditions"


@pytest.mark.req("R-YANDEX-PAY-WORDING.text", "R-COMPARE-CONDITIONAL-PRICE.adapters", "R-NO-FABRICATION")
def test_only_market_names_pay_in_conditional_price_notes(yandex_comparison):
    result, label = yandex_comparison
    prefix = "info:conditional_price_available:" if result.cheapest else "conditional_price:"
    (note,) = [warning for warning in result.warnings if warning.startswith(prefix)]
    assert "70 RUB" in note and label in note and "subscription" not in note


@pytest.mark.req("R-COMPARE-CONDITIONAL-SUMMARY.summary", "R-NO-FABRICATION")
def test_savings_summary_does_not_guess_a_grocery_subscription(yandex_comparison):
    result, label = yandex_comparison
    (note,) = [warning for warning in result.warnings if warning.startswith("info:conditional_savings:")]
    assert label in note and "subscription" not in note
    assert ("saves 30 ₽" if result.cheapest else "no everyday RUB price") in note


@pytest.mark.req("R-COMPARE-EXPORT.compare-formats", "R-YANDEX-PAY-WORDING.text", "R-NO-FABRICATION")
@pytest.mark.parametrize("render", [format_compare_markdown, format_compare_csv])
def test_exports_distinguish_pay_from_unspecified_grocery_conditions(yandex_comparison, render):
    result, label = yandex_comparison
    assert f"70 ₽ ({label})" in render(result)
    # A saved conditional-only row can carry just the native amount and legacy price_kind.
    if result.cheapest is None:
        row = result.offers[0].model_dump(exclude={"price_with_subscription_rub"})
        assert f"70 ₽ ({label})" in render({"offers": [row]})


# END_BLOCK_GROCERY_CONDITIONS
