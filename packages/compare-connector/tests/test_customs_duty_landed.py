"""Offline regressions for RF cross-border customs duty math and landed-price comparison.

START_MODULE_CONTRACT
PURPOSE: Prove R-COMPARE-LANDED-DUTY and updated R-OZON-CUSTOMS-DUTY: deterministic pre-2027 (200 EUR / 15% + broker)
         and 2027+ (FZ No. 363-FZ 0 EUR / 22% VAT) pure math, honest rate validation without fabrication, Ozon Global
         and AliExpress landed-price ranking, pre-duty card checks and clear customs warnings.
SCOPE: Pure compare_connector.customs math and compare_prices with native response stubs; no network, no wall clock.
DEPENDS: pytest; stdlib datetime; compare_connector.{customs, models_output, server}; aliexpress/citilink/ozon/wb models.
LINKS: M-COMPARE; M-COMPARE-CUSTOMS; M-COMPARE-DECIDE; R-COMPARE-LANDED-DUTY; R-OZON-CUSTOMS-DUTY; R-NO-FABRICATION.
       M-COMPARE-FRESHNESS; R-OFFER-FRESHNESS.verification.
KEYWORDS: checkout amount, landed total, old rank, price mismatch.
END_MODULE_CONTRACT
START_MODULE_MAP
  test_customs_math_*: Pure pre-2027, 2027+ VAT22, boundary and invalid-input checks.
  test_ozon_global_*: Ozon numeric estimate, unreadable-duty fallback and domestic invariance.
  test_ozon_global_verifies_item_price: Check the second card against the first card’s everyday quote.
  test_aliexpress_*: AliExpress unestimated warning, pre-2027 landed ranking and 2027+ VAT22 landed ranking.
  test_aliexpress_verifies_item_price: Compare the card with the original quote, keeping the landed rank unchanged.
  test_eur_rub_rate_*: Parameter validation, COMPARE_EUR_RUB_RATE env var and invalid-rate handling.
END_MODULE_MAP
"""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace

import pytest
from aliexpress_connector.models_output import AliCardResponse, AliSearchItemOut, AliSearchResponse
from citilink_connector.models_output import CitilinkSearchItemOut, CitilinkSearchResponse
from compare_connector import server
from compare_connector.customs import (
    DEFAULT_BROKER_FEE_RUB,
    REGIME_RF_2027_VAT22,
    REGIME_RF_PRE_2027,
    calculate_customs_duty,
    parse_eur_rub_rate,
)
from fastmcp.exceptions import ToolError
from ozon_connector.models_output import MetaOut, OzonCardResponse, OzonSearchItemOut, OzonSearchResponse
from wb_connector.models_output import WbSearchResponse

PRE_2027 = date(2026, 12, 31)
POST_2027 = date(2027, 1, 1)


# START_BLOCK_PURE_CUSTOMS_MATH_TESTS
@pytest.mark.req("R-COMPARE-LANDED-DUTY", "R-COMPARE-LANDED-DUTY.math", "R-NO-FABRICATION")
def test_customs_math_pre_2027_threshold_formula_and_no_rate_fabrication() -> None:
    assert DEFAULT_BROKER_FEE_RUB == 500.0

    # At or below 200 EUR -> 0.0 duty.
    below = calculate_customs_duty(15000.0, as_of=PRE_2027, eur_rub_rate=100.0)
    assert below is not None
    assert (below.duty_rub, below.landed_price_rub, below.regime) == (0.0, 15000.0, REGIME_RF_PRE_2027)

    exact = calculate_customs_duty(20000.0, as_of=PRE_2027, eur_rub_rate=100.0)
    assert exact is not None
    assert (exact.duty_rub, exact.landed_price_rub, exact.regime) == (0.0, 20000.0, REGIME_RF_PRE_2027)

    # Above 200 EUR -> 15% of excess + broker fee.
    above = calculate_customs_duty(30000.0, as_of=PRE_2027, eur_rub_rate=100.0)
    assert above is not None
    assert (above.duty_rub, above.landed_price_rub, above.regime) == (2000.0, 32000.0, REGIME_RF_PRE_2027)

    no_broker = calculate_customs_duty(30000.0, as_of=PRE_2027, eur_rub_rate=100.0, broker_fee_rub=0.0)
    assert no_broker is not None
    assert (no_broker.duty_rub, no_broker.landed_price_rub) == (1500.0, 31500.0)

    # R-NO-FABRICATION: missing rate before 2027 returns None instead of guessing.
    assert calculate_customs_duty(30000.0, as_of=PRE_2027, eur_rub_rate=None) is None


@pytest.mark.req("R-COMPARE-LANDED-DUTY", "R-COMPARE-LANDED-DUTY.math")
def test_customs_math_from_2027_uses_22_percent_vat_without_eur_rate() -> None:
    est = calculate_customs_duty(10000.0, as_of=POST_2027, eur_rub_rate=None)
    assert est is not None
    assert (est.duty_rub, est.landed_price_rub, est.regime) == (2200.0, 12200.0, REGIME_RF_2027_VAT22)

    cheap = calculate_customs_duty(1000.0, as_of=POST_2027, eur_rub_rate=None)
    assert cheap is not None
    assert (cheap.duty_rub, cheap.landed_price_rub, cheap.regime) == (220.0, 1220.0, REGIME_RF_2027_VAT22)


@pytest.mark.req("R-COMPARE-LANDED-DUTY", "R-COMPARE-LANDED-DUTY.math", "R-NO-FABRICATION")
@pytest.mark.parametrize(
    "bad", [None, "", "   ", 0, 0.0, -10.0, float("nan"), float("inf"), float("-inf"), True, "abc"]
)
def test_customs_math_and_rate_parser_reject_invalid_values(bad: object) -> None:
    assert parse_eur_rub_rate(bad) is None
    if isinstance(bad, (int, float)) or bad is None:
        assert calculate_customs_duty(30000.0, as_of=PRE_2027, eur_rub_rate=bad) is None  # type: ignore[arg-type]
        if bad is not None:
            assert calculate_customs_duty(bad, as_of=POST_2027) is None  # type: ignore[arg-type]
    assert parse_eur_rub_rate("105.5") == 105.5
    assert parse_eur_rub_rate(100) == 100.0


# END_BLOCK_PURE_CUSTOMS_MATH_TESTS


# START_BLOCK_OZON_GLOBAL_LANDED_TESTS
def _stub_ozon_vs_wb(
    monkeypatch: pytest.MonkeyPatch, card: OzonCardResponse, wb_price: float, *, as_of: date = PRE_2027
) -> None:
    async def ozon_search(**kwargs):
        return OzonSearchResponse(
            items=[OzonSearchItemOut(sku=1980467719, title="Смартфон Example X 256 ГБ", price=64503.0)]
        )

    async def ozon_card(sku_or_path: str):
        return card

    async def wb_search(**kwargs):
        return WbSearchResponse.model_validate(
            {
                "items": [
                    {
                        "nm_id": 77,
                        "name": "Смартфон Example X 256 ГБ",
                        "brand": "Example",
                        "price_rub": wb_price,
                        "in_stock": True,
                    }
                ]
            }
        )

    monkeypatch.setattr(server, "_today_utc", lambda: as_of)
    monkeypatch.setattr(
        server,
        "SOURCES",
        {
            "ozon": SimpleNamespace(ozon_search=ozon_search, ozon_card=ozon_card),
            "wildberries": SimpleNamespace(wb_search=wb_search),
        },
    )


@pytest.mark.req("R-COMPARE-LANDED-DUTY", "R-COMPARE-LANDED-DUTY.ozon", "R-OZON-CUSTOMS-DUTY")
async def test_ozon_global_widget_duty_ranks_by_landed_price_against_domestic(monkeypatch: pytest.MonkeyPatch) -> None:
    card = OzonCardResponse(
        price=68070.0,
        card_price=64503.0,
        is_available=True,
        customs_duty_rub=8167.0,
        _meta=MetaOut(warnings=["customs_duty: ~8 167 ₽ customs payment due on delivery, not in price"]),
    )

    # Landed Ozon (76 237) loses to domestic WB (72 000).
    _stub_ozon_vs_wb(monkeypatch, card, wb_price=72000.0)
    res_lose = await server.compare_prices("смартфон example x 256 гб", sources=["ozon", "wildberries"])
    ozon_offer = next(o for o in res_lose.offers if o.source == "ozon")
    assert ozon_offer.price_rub == 76237.0
    assert ozon_offer.price_native == 68070.0
    assert ozon_offer.customs_duty_rub == 8167.0
    assert ozon_offer.landed_price_rub == 76237.0
    assert ozon_offer.customs_regime == "ozon_estimate"
    assert res_lose.cheapest is not None and res_lose.cheapest.source == "wildberries"
    assert res_lose.cheapest_comparable is not None and res_lose.cheapest_comparable.source == "wildberries"
    assert any(
        w.startswith("info:customs_duty_included:") and "68 070" in w and "8 167" in w and "76 237" in w
        for w in res_lose.warnings
    )

    # Landed Ozon (76 237) beats pricier domestic WB (80 000).
    _stub_ozon_vs_wb(monkeypatch, card, wb_price=80000.0)
    res_win = await server.compare_prices("смартфон example x 256 гб", sources=["ozon", "wildberries"])
    assert res_win.cheapest is not None and res_win.cheapest.source == "ozon"
    assert res_win.cheapest.price_rub == 76237.0
    assert res_win.cheapest_comparable is not None and res_win.cheapest_comparable.source == "ozon"


@pytest.mark.req("R-COMPARE-LANDED-DUTY.ozon", "R-OFFER-FRESHNESS.verification")
@pytest.mark.parametrize("observed,verified", [(68_070, True), (76_237, False), (68_070.01, False)])
async def test_ozon_global_verifies_item_price(monkeypatch, observed, verified):
    # The first card sets the rank. The opt-in second read must check the item, not the old total.
    card = OzonCardResponse(price=68_070, card_price=64_503, customs_duty_rub=8_167, is_available=True)
    _stub_ozon_vs_wb(monkeypatch, card, wb_price=80_000)
    calls = []

    async def ozon_card(*, sku_or_path):
        calls.append(sku_or_path)
        return card if len(calls) == 1 else card.model_copy(update={"price": observed})

    monkeypatch.setattr(server.SOURCES["ozon"], "ozon_card", ozon_card)
    result = await server.compare_prices(
        "смартфон example x 256 гб", sources=["ozon"], options={"freshness": {"verify_before_recommendation": True}}
    )

    [offer] = result.offers
    assert calls == ["1980467719", "1980467719"]
    assert (offer.price_native, offer.customs_duty_rub, offer.price_rub, offer.landed_price_rub) == (
        68_070,
        8_167,
        76_237,
        76_237,
    )
    assert offer.freshness.verification_status == ("card_verified" if verified else "verification_mismatch")
    assert offer.freshness.price_verified is verified
    assert result.cheapest == result.cheapest_comparable == (offer if verified else None)


@pytest.mark.req("R-COMPARE-LANDED-DUTY", "R-COMPARE-LANDED-DUTY.ozon", "R-OZON-CUSTOMS-DUTY")
async def test_ozon_global_unreadable_duty_uses_rate_or_2027_vat_else_stays_unranked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    card = OzonCardResponse(
        price=30000.0,
        is_available=True,
        _meta=MetaOut(warnings=["customs_duty: a customs payment is due on delivery, amount not stated"]),
    )

    # Pre-2027 without rate -> unranked (R-NO-FABRICATION).
    monkeypatch.delenv("COMPARE_EUR_RUB_RATE", raising=False)
    _stub_ozon_vs_wb(monkeypatch, card, wb_price=35000.0, as_of=PRE_2027)
    res_unranked = await server.compare_prices("смартфон example x 256 гб", sources=["ozon", "wildberries"])
    ozon_unranked = next(o for o in res_unranked.offers if o.source == "ozon")
    assert ozon_unranked.price_rub is None
    assert ozon_unranked.customs_duty_rub is None
    assert res_unranked.cheapest is not None and res_unranked.cheapest.source == "wildberries"
    assert any("customs_duty:" in w and "amount not stated" in w for w in res_unranked.warnings)

    # Pre-2027 with eur_rub_rate=100 -> duty 2000, landed 32000 -> beats WB 35000.
    res_pre = await server.compare_prices(
        "смартфон example x 256 гб", sources=["ozon", "wildberries"], eur_rub_rate=100.0
    )
    ozon_pre = next(o for o in res_pre.offers if o.source == "ozon")
    assert (ozon_pre.price_rub, ozon_pre.price_native, ozon_pre.customs_duty_rub, ozon_pre.landed_price_rub) == (
        32000.0,
        30000.0,
        2000.0,
        32000.0,
    )
    assert ozon_pre.customs_regime == REGIME_RF_PRE_2027
    assert res_pre.cheapest is not None and res_pre.cheapest.source == "ozon"
    assert any(w.startswith("info:customs_duty_estimated:") and "ozon/1980467719" in w for w in res_pre.warnings)

    # From 2027-01-01 without eur_rub_rate -> 22% VAT (6600), landed 36600 -> loses to WB 35000.
    _stub_ozon_vs_wb(monkeypatch, card, wb_price=35000.0, as_of=POST_2027)
    res_2027 = await server.compare_prices("смартфон example x 256 гб", sources=["ozon", "wildberries"])
    ozon_2027 = next(o for o in res_2027.offers if o.source == "ozon")
    assert (ozon_2027.price_rub, ozon_2027.price_native, ozon_2027.customs_duty_rub, ozon_2027.landed_price_rub) == (
        36600.0,
        30000.0,
        6600.0,
        36600.0,
    )
    assert ozon_2027.customs_regime == REGIME_RF_2027_VAT22
    assert res_2027.cheapest is not None and res_2027.cheapest.source == "wildberries"
    assert any(w.startswith("info:customs_duty_estimated:") and "rf_2027_vat22" in w for w in res_2027.warnings)


# END_BLOCK_OZON_GLOBAL_LANDED_TESTS


# START_BLOCK_ALIEXPRESS_LANDED_TESTS
def _stub_ali_vs_citilink(
    monkeypatch: pytest.MonkeyPatch,
    ali_rows: list[tuple[str, str, float]],
    citilink_rows: list[tuple[str, str, float]],
    *,
    as_of: date = PRE_2027,
) -> None:
    async def ali_search(**kwargs):
        return AliSearchResponse(
            items=[AliSearchItemOut(item_id=pid, title=title, price_rub=price) for pid, title, price in ali_rows]
        )

    async def citilink_search(**kwargs):
        return CitilinkSearchResponse(
            items=[
                CitilinkSearchItemOut(product_id=pid, title=title, price_rub=price)
                for pid, title, price in citilink_rows
            ]
        )

    monkeypatch.setattr(server, "_today_utc", lambda: as_of)
    monkeypatch.setattr(
        server,
        "SOURCES",
        {
            "aliexpress": SimpleNamespace(aliexpress_search=ali_search),
            "citilink": SimpleNamespace(citilink_search=citilink_search),
        },
    )


@pytest.mark.req("R-COMPARE-LANDED-DUTY", "R-COMPARE-LANDED-DUTY.aliexpress", "R-NO-FABRICATION")
async def test_aliexpress_pre_2027_without_rate_keeps_price_and_warns_unestimated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("COMPARE_EUR_RUB_RATE", raising=False)
    _stub_ali_vs_citilink(
        monkeypatch,
        [("100500111111", "Процессор Intel Core i5-14600K OEM", 30000.0)],
        [("2001", "Процессор Intel Core i5-14600K OEM", 31000.0)],
        as_of=PRE_2027,
    )

    result = await server.compare_prices("Intel Core i5-14600K", sources=["aliexpress", "citilink"])

    ali = next(o for o in result.offers if o.source == "aliexpress")
    assert (ali.price_rub, ali.price_native, ali.customs_duty_rub, ali.landed_price_rub, ali.customs_regime) == (
        30000.0,
        30000.0,
        None,
        None,
        None,
    )
    assert result.cheapest is not None and result.cheapest.source == "aliexpress"
    assert any(
        w.startswith("customs_duty_unestimated:") and "eur_rub_rate" in w and "COMPARE_EUR_RUB_RATE" in w
        for w in result.warnings
    )


@pytest.mark.req("R-COMPARE-LANDED-DUTY", "R-COMPARE-LANDED-DUTY.aliexpress")
async def test_aliexpress_pre_2027_with_rate_ranks_by_landed_price_above_and_below_threshold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("COMPARE_EUR_RUB_RATE", raising=False)
    # Above 200 EUR: Ali 30 000 + 2 000 duty = 32 000 > Citilink 31 000 -> Citilink wins.
    _stub_ali_vs_citilink(
        monkeypatch,
        [("100500111111", "Процессор Intel Core i5-14600K OEM", 30000.0)],
        [("2001", "Процессор Intel Core i5-14600K OEM", 31000.0)],
        as_of=PRE_2027,
    )
    above = await server.compare_prices("Intel Core i5-14600K", sources=["aliexpress", "citilink"], eur_rub_rate=100.0)
    ali = next(o for o in above.offers if o.source == "aliexpress")
    assert (ali.price_rub, ali.price_native, ali.customs_duty_rub, ali.landed_price_rub, ali.customs_regime) == (
        32000.0,
        30000.0,
        2000.0,
        32000.0,
        REGIME_RF_PRE_2027,
    )
    assert above.cheapest is not None and above.cheapest.source == "citilink"
    assert above.cheapest_comparable is not None and above.cheapest_comparable.source == "citilink"
    assert any(w.startswith("info:customs_duty_estimated:") and "rf_pre_2027" in w for w in above.warnings)

    # Below 200 EUR via env COMPARE_EUR_RUB_RATE: Ali 18 000 + 0 duty = 18 000 < Citilink 21 000 -> Ali wins.
    monkeypatch.setenv("COMPARE_EUR_RUB_RATE", "100")
    _stub_ali_vs_citilink(
        monkeypatch,
        [("100500222222", "Процессор Intel Core i5-14600K OEM", 18000.0)],
        [("2002", "Процессор Intel Core i5-14600K OEM", 21000.0)],
        as_of=PRE_2027,
    )
    below = await server.compare_prices("Intel Core i5-14600K", sources=["aliexpress", "citilink"])
    ali_below = next(o for o in below.offers if o.source == "aliexpress")
    assert (
        ali_below.price_rub,
        ali_below.price_native,
        ali_below.customs_duty_rub,
        ali_below.landed_price_rub,
        ali_below.customs_regime,
    ) == (18000.0, 18000.0, 0.0, 18000.0, REGIME_RF_PRE_2027)
    assert below.cheapest is not None and below.cheapest.source == "aliexpress"


@pytest.mark.req("R-COMPARE-LANDED-DUTY", "R-COMPARE-LANDED-DUTY.aliexpress")
async def test_aliexpress_from_2027_applies_22_percent_vat_without_eur_rate(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("COMPARE_EUR_RUB_RATE", raising=False)
    # From 2027-01-01: Ali 10 000 + 22% VAT (2 200) = 12 200 > Citilink 11 500 -> Citilink wins.
    _stub_ali_vs_citilink(
        monkeypatch,
        [("100500333333", "SSD Samsung 990 PRO 1TB", 10000.0)],
        [("2003", "SSD Samsung 990 PRO 1TB", 11500.0)],
        as_of=POST_2027,
    )

    result = await server.compare_prices("SSD Samsung 990 PRO 1TB", sources=["aliexpress", "citilink"])

    ali = next(o for o in result.offers if o.source == "aliexpress")
    assert (ali.price_rub, ali.price_native, ali.customs_duty_rub, ali.landed_price_rub, ali.customs_regime) == (
        12200.0,
        10000.0,
        2200.0,
        12200.0,
        REGIME_RF_2027_VAT22,
    )
    assert result.cheapest is not None and result.cheapest.source == "citilink"
    assert result.cheapest_comparable is not None and result.cheapest_comparable.source == "citilink"
    assert any(w.startswith("info:customs_duty_estimated:") and "rf_2027_vat22" in w for w in result.warnings)


@pytest.mark.req("R-COMPARE-LANDED-DUTY.aliexpress", "R-COMPARE-MODEL-LIST", "R-COMPARE-SIZE-LIST")
@pytest.mark.parametrize(
    "query, listed, quoted, landed, single, domestic, comparable",
    [
        (
            "dyson v15 detect",
            "Пылесос Dyson V12 / V15 Detect Slim",
            39990,
            48787.8,
            "Пылесос Dyson V15 Detect Absolute",
            69990,
            "citilink",
        ),
        (
            "dyson v12/v15 detect",
            "Пылесос Dyson V12 / V15 Detect Slim",
            39990,
            48787.8,
            "Пылесос Dyson V15 Detect Absolute",
            69990,
            "aliexpress",
        ),
        (
            "iphone 16 256gb",
            "Смартфон Apple iPhone 16 128GB/256GB/512GB",
            52990,
            64647.8,
            "Смартфон Apple iPhone 16 256 ГБ, черный",
            79990,
            "citilink",
        ),
    ],
)
async def test_aliexpress_landed_price_preserves_variant_eligibility(
    monkeypatch, query, listed, quoted, landed, single, domestic, comparable
):
    monkeypatch.delenv("COMPARE_EUR_RUB_RATE", raising=False)
    monkeypatch.delenv("COMPARE_AUTO_CBR_FX", raising=False)
    _stub_ali_vs_citilink(
        monkeypatch, [("100500123456", listed, quoted)], [("2001", single, domestic)], as_of=POST_2027
    )
    result = await server.compare_prices(query, sources=["aliexpress", "citilink"])
    assert (result.cheapest.source, result.cheapest.price_native, result.cheapest.price_rub) == (
        "aliexpress",
        quoted,
        landed,
    )
    assert result.cheapest.customs_regime == REGIME_RF_2027_VAT22
    assert result.cheapest_comparable.source == comparable


@pytest.mark.req("R-COMPARE-LANDED-DUTY.aliexpress", "R-OFFER-FRESHNESS.verification")
@pytest.mark.parametrize(
    "as_of,base,duty,card_price,verified",
    [
        (PRE_2027, 30_000, 2_000, 30_000, True),
        (PRE_2027, 30_000, 2_000, 32_000, False),  # New item price equals the old landed estimate.
        (PRE_2027, 30_000, 2_000, 30_000.01, False),  # Freshness needs equality, not a sub-ruble delta.
        (PRE_2027, 20_000, 0, 20_000, True),
        (POST_2027, 30_000, 6_600, 30_000, True),
    ],
)
async def test_aliexpress_verifies_item_price(monkeypatch, as_of, base, duty, card_price, verified):
    item_id, title = "100500111111", "Intel Core i5-14600K"
    _stub_ali_vs_citilink(monkeypatch, [(item_id, title, base)], [], as_of=as_of)
    calls = []

    async def card(*, item_id_or_url):
        calls.append(item_id_or_url)
        return AliCardResponse(item_id=item_id, title=title, price_rub=card_price)

    monkeypatch.setattr(server.SOURCES["aliexpress"], "aliexpress_card", card, raising=False)
    result = await server.compare_prices(
        title,
        sources=["aliexpress"],
        eur_rub_rate=100,
        options={"freshness": {"verify_before_recommendation": True}},
    )

    assert calls == [item_id]
    [offer] = result.offers
    assert (offer.price_native, offer.customs_duty_rub, offer.landed_price_rub) == (base, duty, base + duty)
    assert offer.price_rub == base + duty
    assert offer.freshness.verification_status == ("card_verified" if verified else "verification_mismatch")
    assert offer.freshness.price_verified is verified
    assert result.cheapest == result.cheapest_comparable == (offer if verified else None)


@pytest.mark.req("R-COMPARE-LANDED-DUTY", "R-COMPARE-LANDED-DUTY.validation", "R-NO-FABRICATION")
@pytest.mark.parametrize("bad_rate", [0.0, -50.0, float("nan"), float("inf"), float("-inf"), True])
async def test_eur_rub_rate_parameter_rejects_invalid_values(
    monkeypatch: pytest.MonkeyPatch, bad_rate: float | bool
) -> None:
    _stub_ali_vs_citilink(monkeypatch, [], [("2001", "Kettle", 1000.0)], as_of=PRE_2027)
    with pytest.raises(ToolError, match="eur_rub_rate"):
        await server.compare_prices("Kettle", sources=["citilink"], eur_rub_rate=bad_rate)  # type: ignore[arg-type]


@pytest.mark.req("R-COMPARE-LANDED-DUTY", "R-COMPARE-LANDED-DUTY.validation", "R-NO-FABRICATION")
async def test_invalid_env_eur_rub_rate_is_ignored_loudly_and_explicit_param_overrides_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_ali_vs_citilink(
        monkeypatch,
        [("100500111111", "Процессор Intel Core i5-14600K OEM", 30000.0)],
        [],
        as_of=PRE_2027,
    )
    monkeypatch.setenv("COMPARE_EUR_RUB_RATE", "nan")
    bad_env = await server.compare_prices("Intel Core i5-14600K", sources=["aliexpress"])
    assert bad_env.offers[0].customs_duty_rub is None
    assert any("COMPARE_EUR_RUB_RATE" in w and "invalid_eur_rub_rate:" in w for w in bad_env.warnings)
    assert any(w.startswith("customs_duty_unestimated:") for w in bad_env.warnings)

    # Explicit parameter overrides env var.
    monkeypatch.setenv("COMPARE_EUR_RUB_RATE", "80")
    overridden = await server.compare_prices("Intel Core i5-14600K", sources=["aliexpress"], eur_rub_rate=100.0)
    assert overridden.offers[0].customs_duty_rub == 2000.0
    assert overridden.offers[0].landed_price_rub == 32000.0


# END_BLOCK_ALIEXPRESS_LANDED_TESTS
