"""compare_prices ranks Ozon Global offers by landed price (everyday + duty) and keeps unreadable duty unranked without a rate (GitHub issue #329; updated 2026-12-03).

START_MODULE_CONTRACT
PURPOSE: Prove updated R-OZON-CUSTOMS-DUTY and R-COMPARE-LANDED-DUTY: an Ozon card with a numeric customs_duty_rub
         populates customs_duty_rub/landed_price_rub/customs_regime='ozon_estimate' and ranks by landed price while
         keeping checkout price in price_native; an unreadable customs payment without a rate pre-2027 stays unranked.
SCOPE: compare_prices over fake ozon/wb sources (the same fakes as test_search_offer_integrity.py).
DEPENDS: pytest; stdlib datetime; compare_connector.server; ozon_connector; wb_connector.
LINKS: M-COMPARE; M-OZON; R-OZON-CUSTOMS-DUTY; R-COMPARE-LANDED-DUTY.
END_MODULE_CONTRACT
"""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace

import pytest
from compare_connector import server
from ozon_connector import server as ozon
from ozon_connector.models_output import MetaOut, OzonCardResponse, OzonSearchResponse
from wb_connector.models_output import WbSearchResponse

QUERY = "смартфон example x 256 гб"
TITLE = "Смартфон Example X 256 ГБ"


def _ozon_tile(sku: int, price: int):
    return ozon._parse_search_tile(
        {
            "sku": sku,
            "mainState": [
                {"type": "textAtom", "textAtom": {"text": TITLE}},
                {"type": "priceV2", "priceV2": {"price": [{"text": f"{price} ₽"}]}},
            ],
        }
    )


def _sources(card: OzonCardResponse) -> dict:
    async def ozon_search(query):
        return OzonSearchResponse(items=[_ozon_tile(1980467719, 64503)])

    async def ozon_card(sku_or_path):
        return card

    async def wb_search(query, **kwargs):
        return WbSearchResponse.model_validate(
            {"items": [{"nm_id": 77, "name": TITLE, "brand": "Example", "price_rub": 72000.0, "in_stock": True}]}
        )

    return {
        "ozon": SimpleNamespace(ozon_search=ozon_search, ozon_card=ozon_card),
        "wildberries": SimpleNamespace(wb_search=wb_search),
    }


async def _compare(monkeypatch: pytest.MonkeyPatch, card: OzonCardResponse):
    monkeypatch.delenv("COMPARE_EUR_RUB_RATE", raising=False)
    monkeypatch.setattr(server, "_today_utc", lambda: date(2026, 12, 3))
    monkeypatch.setattr(server, "SOURCES", _sources(card))
    return await server.compare_prices(query=QUERY, sources=["ozon", "wildberries"], per_source_limit=5)


@pytest.mark.req("R-OZON-CUSTOMS-DUTY", "R-COMPARE-LANDED-DUTY")
async def test_an_offer_with_a_customs_duty_ranks_by_landed_price_and_says_the_total(monkeypatch) -> None:
    card = OzonCardResponse(
        price=68070.0,
        card_price=64503.0,
        is_available=True,
        customs_duty_rub=8167.0,
        _meta=MetaOut(warnings=["customs_duty: ~8 167 ₽ customs payment due on delivery, not in price"]),
    )

    result = await _compare(monkeypatch, card)

    [ozon_row] = [offer for offer in result.offers if offer.source == "ozon"]
    assert ozon_row.price_rub == 76237.0
    assert ozon_row.price_native == 68070.0
    assert ozon_row.customs_duty_rub == 8167.0
    assert ozon_row.landed_price_rub == 76237.0
    assert ozon_row.customs_regime == "ozon_estimate"
    # Domestic WB (72 000 ₽) still beats landed Ozon Global (76 237 ₽).
    assert result.cheapest is not None and result.cheapest.source == "wildberries"
    [note] = [warning for warning in result.warnings if warning.startswith("info:customs_duty_included:")]
    assert "ozon/1980467719" in note and "68 070" in note and "8 167" in note and "76 237" in note


@pytest.mark.req("R-OZON-CUSTOMS-DUTY", "R-COMPARE-LANDED-DUTY")
async def test_a_duty_of_unknown_amount_also_leaves_the_offer_unranked(monkeypatch) -> None:
    card = OzonCardResponse(
        price=68070.0,
        is_available=True,
        _meta=MetaOut(warnings=["customs_duty: a customs payment is due on delivery, amount not stated"]),
    )

    result = await _compare(monkeypatch, card)

    assert [offer.price_rub for offer in result.offers if offer.source == "ozon"] == [None]
    assert any("customs_duty:" in warning and "amount not stated" in warning for warning in result.warnings)


@pytest.mark.req("R-OZON-CUSTOMS-DUTY")
async def test_a_domestic_card_still_ranks_by_its_everyday_price(monkeypatch) -> None:
    result = await _compare(monkeypatch, OzonCardResponse(price=68070.0, card_price=64503.0, is_available=True))

    [ozon_row] = [offer for offer in result.offers if offer.source == "ozon"]
    assert (ozon_row.price_rub, ozon_row.customs_duty_rub, ozon_row.landed_price_rub, ozon_row.customs_regime) == (
        68070.0,
        None,
        None,
        None,
    )
    assert result.cheapest is not None and result.cheapest.source == "ozon"
    assert not any("customs_duty" in warning for warning in result.warnings)
