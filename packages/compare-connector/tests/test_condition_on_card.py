"""A source whose search rows never state the item's condition cannot name cheapest_comparable.

START_MODULE_CONTRACT
PURPOSE: Prove R-COMPARE-CONDITION-ON-CARD through the public compare_prices entry: classifieds rows (Avito, Youla;
         the condition lives on the card) stay in offers and may be cheapest, but are no like-for-like candidates
         unless the query itself asks for a used item.
SCOPE: compare_prices with the Avito, Youla and Citilink search tools replaced by native responses; the real adapters.
DEPENDS: pytest; compare_connector.server; avito/youla/citilink output models; mcp_core.sources.
LINKS: M-COMPARE-DECIDE; M-SOURCES; R-COMPARE-CONDITION-ON-CARD; live run 2026-11-17 (an Avito "iPhone 16, 128 ГБ"
       row at 45 200 ₽ was cheapest_comparable; its card said «Б/у»).
END_MODULE_CONTRACT
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from avito_connector.models_output import AvitoSearchItemOut, AvitoSearchResponse
from citilink_connector.models_output import CitilinkSearchItemOut, CitilinkSearchResponse
from compare_connector import server
from mcp_core.sources import BY_NAME, SOURCES
from youla_connector.models_output import YoulaSearchItemOut, YoulaSearchResponse


def _stub(monkeypatch: pytest.MonkeyPatch, avito_rows: list[tuple[int, str, float]]) -> None:
    async def avito_search(**kwargs):
        items = [
            AvitoSearchItemOut(item_id=i, title=t, price_rub=p, url=f"https://www.avito.ru/{i}")
            for i, t, p in avito_rows
        ]
        return AvitoSearchResponse(items=items, count=len(items))

    async def citilink_search(**kwargs):
        items = [
            CitilinkSearchItemOut(product_id="2001", title="Смартфон Apple iPhone 16 128 ГБ, черный", price_rub=68990)
        ]
        return CitilinkSearchResponse(items=items)

    monkeypatch.setitem(server.SOURCES, "avito", SimpleNamespace(avito_search=avito_search))
    monkeypatch.setitem(server.SOURCES, "citilink", SimpleNamespace(citilink_search=citilink_search))


@pytest.mark.req("R-COMPARE-CONDITION-ON-CARD", "R-COMPARE-DEEP-TRAPS.classifieds-and-conditions")
@pytest.mark.parametrize("status", ["reserved", "active", "unknown"])
async def test_status_controls_purchase_but_does_not_invent_stock(monkeypatch, status):
    _stub(monkeypatch, [])
    row = AvitoSearchItemOut(
        item_id=8609346018,
        title="iPhone 16, 128 ГБ",
        price_rub=45200,
        url="https://www.avito.ru/8609346018",
        availability=status,
    )

    async def search(**kwargs):
        return AvitoSearchResponse(items=[row], count=1)

    monkeypatch.setitem(server.SOURCES, "avito", SimpleNamespace(avito_search=search))
    query = "iphone 16 128gb б/у"
    shops = ["avito", "citilink"]
    result = await server.compare_prices(query, sources=shops, eur_rub_rate=100)
    ad = next(item for item in result.offers if item.source == "avito")
    assert ad.price_rub == 45200 and ad.in_stock is (False if status == "reserved" else None)
    expected = "citilink" if status == "reserved" else "avito"
    assert result.cheapest_comparable.source == result.cheapest.source == expected
    strict = await server.compare_prices(query, sources=shops, eur_rub_rate=100, in_stock_only=True)
    assert strict.cheapest is None and strict.cheapest_comparable is None


@pytest.mark.req("R-COMPARE-CONDITION-ON-CARD")
async def test_an_avito_row_is_never_cheapest_comparable_for_an_unqualified_query(monkeypatch) -> None:
    _stub(monkeypatch, [(8609346018, "iPhone 16, 128 ГБ, SIM + eSIM", 45200)])

    result = await server.compare_prices("iphone 16 128gb", sources=["avito", "citilink"])

    assert (result.cheapest.source, result.cheapest.price_rub) == ("avito", 45200)
    assert (result.cheapest_comparable.source, result.cheapest_comparable.product_id) == ("citilink", "2001")
    assert any(w.startswith("comparable_price:") for w in result.warnings)


@pytest.mark.req("R-COMPARE-CONDITION-ON-CARD")
async def test_an_avito_row_may_be_cheapest_comparable_when_the_query_asks_for_used(monkeypatch) -> None:
    _stub(monkeypatch, [(8609346018, "iPhone 16, 128 ГБ, SIM + eSIM", 45200)])

    result = await server.compare_prices("iphone 16 128gb б/у", sources=["avito", "citilink"])

    assert (result.cheapest_comparable.source, result.cheapest_comparable.price_rub) == ("avito", 45200)


@pytest.mark.req("R-COMPARE-CONDITION-ON-CARD")
async def test_a_youla_row_is_excluded_from_cheapest_comparable_unless_used_requested(monkeypatch) -> None:
    async def youla_search(**kwargs):
        items = [
            YoulaSearchItemOut(
                item_id="6823a0d1b2c3d4e5f6071829",
                title="iPhone 16, 128 ГБ, SIM + eSIM",
                price_rub=45200.0,
                url="https://youla.ru/moskva/telefony/iphone-16-6823a0d1b2c3d4e5f6071829",
            )
        ]
        return YoulaSearchResponse(items=items, count=len(items))

    async def citilink_search(**kwargs):
        items = [
            CitilinkSearchItemOut(product_id="2001", title="Смартфон Apple iPhone 16 128 ГБ, черный", price_rub=68990)
        ]
        return CitilinkSearchResponse(items=items)

    monkeypatch.setitem(server.SOURCES, "youla", SimpleNamespace(youla_search=youla_search))
    monkeypatch.setitem(server.SOURCES, "citilink", SimpleNamespace(citilink_search=citilink_search))

    unqualified = await server.compare_prices("iphone 16 128gb", sources=["youla", "citilink"])
    assert (unqualified.cheapest.source, unqualified.cheapest.price_rub) == ("youla", 45200.0)
    assert (unqualified.cheapest_comparable.source, unqualified.cheapest_comparable.product_id) == ("citilink", "2001")
    assert any(w.startswith("comparable_price:") for w in unqualified.warnings)

    used = await server.compare_prices("iphone 16 128gb б/у", sources=["youla", "citilink"])
    assert (used.cheapest_comparable.source, used.cheapest_comparable.price_rub) == ("youla", 45200.0)


@pytest.mark.req("R-COMPARE-CONDITION-ON-CARD")
def test_only_sources_that_keep_the_condition_on_the_card_are_marked() -> None:
    assert {spec.name for spec in SOURCES if spec.condition_on_card} == {"avito", "youla"}
    assert BY_NAME["avito"].card_tool == "avito_card"
    assert BY_NAME["youla"].card_tool == "youla_card"
