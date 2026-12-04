"""Security, chaos, ReDoS, homoglyph, overflow, and task-leak hardening tests for compare-connector."""

from __future__ import annotations

import asyncio
import math
import time
from datetime import date

import pytest
from compare_connector import adapt, customs, decide, identity, isolation
from compare_connector.models_output import MarketOffer, SourceOutcome
from fastmcp.exceptions import ToolError

# ---------------------------------------------------------- identity ReDoS ----


def test_identity_model_mismatch_no_exponential_redos() -> None:
    t0 = time.perf_counter()
    assert identity.model_mismatch("a" * 24 + "я", "x") is None
    elapsed_short = time.perf_counter() - t0
    assert elapsed_short < 0.30, f"exponential ReDoS on 24 chars: {elapsed_short:.3f}s"

    t1 = time.perf_counter()
    assert identity.model_mismatch("a" * 1200 + "я", "x") is None
    assert identity.model_mismatch("1" * 1200 + "я", "x") is None
    assert identity.model_mismatch("a1-" * 1600 + "a1я", "x") is None
    assert identity.model_mismatch("1." * 1600 + "1я", "x") is None
    assert identity.model_mismatch("iPhone 16", "1" * 10000) == "missing iphone"
    assert identity.model_mismatch("iPhone 16", "1" * 10000 + "я") == "missing iphone"
    elapsed_long = time.perf_counter() - t1
    assert elapsed_long < 0.50, f"non-linear ReDoS on long inputs: {elapsed_long:.3f}s"


# ------------------------------------------ homoglyph / ZWSP / bidi bypass ----


@pytest.mark.parametrize(
    ("query", "title"),
    [
        # Model suffixes with Cyrillic lookalikes, ZWSP, variation selectors, or RLO
        ("iPhone 16", "Apple iPhone 16 Pr\u043e"),
        ("iPhone 16", "Apple iPhone 16 M\u0430x"),
        ("iPhone 16", "Apple iPhone 16 \u041c\u0430x"),
        ("iPhone 16", "Apple iPhone 16 Pr\u200bo"),
        ("iPhone 16", "Apple iPhone 16 Pr\ufe0fo"),
        ("RTX 4070", "Gigabyte RTX 4070 \u0422i"),
        ("iPhone 16", "iPhone 16 \u202eorP"),
        # Copy / accessory / condition bypasses
        ("iPhone 16", "Кoпия Apple iPhone 16"),
        ("iPhone 16", "К\u200bопия Apple iPhone 16"),
        ("iPhone 16", "Чeхол iPhone 16"),
        ("iPhone 16", "Чех\u200bол iPhone 16"),
        ("iPhone 16", "Ч\ufe0fехол iPhone 16"),
        ("iPhone 16", "Вoсстановленный iPhone 16"),
        ("iPhone 16", "Б\u200b/у iPhone 16"),
        ("iPhone 16", "Б\ufe0f/у iPhone 16"),
        # Variant conflicts with homoglyphs
        ("iPhone 16 256GB", "Apple iPhone 16 128G\u0412"),
        ("Ryzen 5 7500F BOX", "AMD Ryzen 5 7500F \u041eEM"),
        ("Ryzen 5 7500F OEM", "AMD Ryzen 5 7500F B\u041e\u0425"),
        ("iPhone 16 black", "Apple iPhone 16 whit\u0435"),
    ],
)
def test_comparable_offer_rejects_homoglyph_zwsp_and_bidi_spoofing(query: str, title: str) -> None:
    offer = MarketOffer(source="ozon", title=title, price_rub=50000.0, in_stock=True)
    comparable = decide._is_comparable_offer(
        offer,
        query,
        identity.extract_size_tokens(query),
        query_packaging=identity.extract_packaging_tokens(query),
        query_colors=identity.extract_color_tokens(query),
    )
    assert comparable is False
    response = decide.build_response(
        query,
        [(SourceOutcome(source="ozon", status="ok", offers_returned=1), [offer])],
        decide.ResponseOptions(active=["ozon"], missing=[]),
    )
    assert response.cheapest_comparable is None


# ---------------------------------------------- adapt 4300-digit int guard ----


def test_adapt_numeric_card_id_rejects_4300_digit_strings() -> None:
    huge = "9" * 5000
    with pytest.raises(ToolError):
        adapt._numeric_card_id("wildberries", huge)
    with pytest.raises(ToolError):
        adapt._numeric_card_id("wildberries", f"https://www.wildberries.ru/catalog/{huge}/detail.aspx")


# ------------------------------------------------- customs overflow / nan ----


def test_customs_duty_guards_overflow_inf_nan_and_string_rate() -> None:
    assert customs.calculate_customs_duty(10**400, as_of=date(2026, 12, 31), eur_rub_rate=100.0) is None
    assert customs.calculate_customs_duty(1.5e308, as_of=date(2027, 1, 1)) is None

    est_nan, note_nan = customs.ozon_duty_decision(
        "123", float("nan"), 1000.0, as_of=date(2026, 12, 1), eur_rub_rate=100.0
    )
    assert est_nan is None
    assert "nan" not in note_nan.lower()

    est_str, note_str = customs.ozon_duty_decision(
        "123",
        50000.0,
        None,
        as_of=date(2026, 12, 1),
        eur_rub_rate="100.0",  # type: ignore[arg-type]
    )
    assert est_str is not None
    assert math.isfinite(est_str.landed_price_rub)
    assert "100 RUB/EUR" in note_str


# -------------------------------------------- isolation duplicate task leak ----


async def test_gather_sources_duplicate_names_leaks_no_tasks() -> None:
    started = 0
    cancelled = 0

    async def hanging_runner(name: str) -> tuple[SourceOutcome, list[MarketOffer]]:
        nonlocal started, cancelled
        started += 1
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled += 1
            raise
        return SourceOutcome(source=name, status="ok"), []

    before = set(asyncio.all_tasks())
    results = await isolation.gather_sources(["hanging", "hanging"], hanging_runner, overall_timeout_s=0.05)
    after = set(asyncio.all_tasks()) - before

    assert len(results) == 2
    assert all(outcome.status == "timeout" for outcome, _ in results)
    assert after == set(), f"leaked background tasks: {[t.get_name() for t in after]}"
    assert started == cancelled
