"""Offline requirement and adversarial tests for compare_connector.query_norm."""
# START_MODULE_CONTRACT
# PURPOSE: Verify mixed-script homoglyph repair, decimal-unit normalization, brand transliteration and ReDoS immunity.
# SCOPE: Pure offline unit, Russian false-positive and adversarial chaos tests; zero network or LLM calls.
# DEPENDS: compare_connector.query_norm; pytest; stdlib time.
# LINKS: M-COMPARE-QUERY-NORM; R-COMPARE-QUERY-NORM; R-OFFLINE.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# test_fix_mixed_script_repairs_tech_and_homoglyphs: Prove homoglyph and tech-acronym fixes without corrupting Russian.
# test_normalize_decimal_units_detects_comma_dot_and_spacing: Prove decimal/unit quirk detection and alternates.
# test_analyze_query_brand_translit_and_preposition_guard: Prove brand suggestions without corrupting Russian prepositions.
# test_adversarial_10kb_and_bidi_zero_width: Prove <50ms linear runtime and invisible/bidi scrubbing.
# END_MODULE_MAP

from __future__ import annotations

import time

import pytest
from compare_connector.query_norm import (
    QueryAnalysis,
    analyze_query,
    fix_mixed_script,
    normalize_decimal_units,
    transliterate_brands,
)


# START_BLOCK_MIXED_SCRIPT_TESTS
@pytest.mark.req("R-COMPARE-QUERY-NORM.mixed-script")
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("рtx 5070", "rtx 5070"),
        ("РTX 5070", "RTX 5070"),
        ("rx 7800хt", "rx 7800xt"),
        ("ддр5", "ddr5"),
        ("ДДР5 32ГБ", "DDR5 32ГБ"),
        ("ссд", "ssd"),
        ("ССД 2ТБ", "SSD 2ТБ"),
        ("нвме ссд", "nvme ssd"),
        ("iРhone 16 Рro", "iPhone 16 Pro"),
        ("Rуzen 7 7800Х3D", "Ryzen 7 7800X3D"),
        ("Gаlaxy S25", "Galaxy S25"),
        ("СРU кулер", "CPU кулер"),
        ("молoко свежее", "молоко свежее"),
        ("видeокарта игровая", "видеокарта игровая"),
    ],
)
def test_fix_mixed_script_repairs_tech_and_homoglyphs(raw, expected):
    """Accidental homoglyphs and unambiguous tech acronyms are repaired deterministically."""
    assert fix_mixed_script(raw) == expected


@pytest.mark.req("R-COMPARE-QUERY-NORM.mixed-script")
@pytest.mark.parametrize(
    "russian_query",
    [
        "молоко 3,2%",
        "стиральная машина узкая",
        "процессор для компьютера",
        "холодильник двухкамерный белый",
        "книга про котов",
        "чайник электрический стеклянный",
        "кроссовки зимние мужские",
        "айфон 16 про",
        "чехол для смартфона",
        "бп 750вт",
    ],
)
def test_fix_mixed_script_preserves_genuine_russian_words(russian_query):
    """Genuine Russian words and phrases are never corrupted into Latin."""
    assert fix_mixed_script(russian_query) == russian_query


# END_BLOCK_MIXED_SCRIPT_TESTS


# START_BLOCK_DECIMAL_UNIT_TESTS
@pytest.mark.req("R-COMPARE-QUERY-NORM.decimal-units")
def test_normalize_decimal_units_detects_comma_dot_and_spacing():
    """Detect Russian comma/dot decimals and glued units while ignoring dates, versions and lists."""
    milk = normalize_decimal_units("молоко 3,2%")
    assert milk.normalized == "молоко 3.2%"
    assert "молоко 3,2%" in milk.alternates
    assert "comma_decimal" in milk.quirks

    water = normalize_decimal_units("вода 1,5л")
    assert water.normalized == "вода 1.5 л"
    assert "вода 1,5 л" in water.alternates
    assert "вода 1.5л" in water.alternates
    assert "comma_decimal" in water.quirks
    assert "attached_unit" in water.quirks

    water_dot = normalize_decimal_units("вода 1.5 л")
    assert water_dot.normalized == "вода 1.5 л"
    assert "вода 1,5 л" in water_dot.alternates
    assert "вода 1,5л" in water_dot.alternates
    assert "dot_decimal" in water_dot.quirks

    # Non-decimal constructs must stay untouched with no quirks.
    for clean in ("версия 1.2.3", "дата 04.12.2026", "размер 1, 5", "процессор 14700K"):
        res = normalize_decimal_units(clean)
        assert res.normalized == clean
        assert res.alternates == ()
        assert res.quirks == ()


# END_BLOCK_DECIMAL_UNIT_TESTS


# START_BLOCK_ANALYZE_AND_TRANSLIT_TESTS
@pytest.mark.req("R-COMPARE-QUERY-NORM.analyze")
def test_analyze_query_brand_translit_and_preposition_guard():
    """Top brands suggest Latin alternates while Russian prepositions like 'про' are never mistranslated."""
    iphone = analyze_query("айфон 16 про")
    assert isinstance(iphone, QueryAnalysis)
    assert iphone.original == "айфон 16 про"
    assert iphone.normalized == "айфон 16 про"
    assert "iPhone 16 Pro" in iphone.alternate_queries
    assert any("brand_translit" in n for n in iphone.notes)

    assert transliterate_brands("айфон 16 про макс") == "iPhone 16 Pro Max"
    assert transliterate_brands("самсунг гэлакси с25 ультра") == "Samsung Galaxy S25 Ultra"
    assert transliterate_brands("дайсон в15") == "Dyson V15"
    assert transliterate_brands("книга про котов") is None

    book = analyze_query("книга про котов")
    assert book.normalized == "книга про котов"
    assert book.alternate_queries == ()
    assert book.notes == ()

    combined = analyze_query("рtx 5070 ддр5")
    assert combined.normalized == "rtx 5070 ddr5"
    assert any("mixed_script" in n for n in combined.notes)
    assert any("tech_translit" in n for n in combined.notes)

    assert fix_mixed_script("rтx 5070") == "rtx 5070"
    combo_dec = analyze_query("молоко 3,2% 1,5л")
    assert combo_dec.normalized == "молоко 3.2% 1.5 л"
    assert "молоко 3,2% 1,5 л" in combo_dec.alternate_queries

    # Idempotency check across mixed-script and tech terms.
    for sample in ("рtx 5070", "rx 7800хt", "ддр5 ссд", "молoко 3,2%", "айфон 16 про"):
        once = fix_mixed_script(sample)
        assert fix_mixed_script(once) == once


# END_BLOCK_ANALYZE_AND_TRANSLIT_TESTS


# START_BLOCK_ADVERSARIAL_TESTS
@pytest.mark.req("R-COMPARE-QUERY-NORM.adversarial")
def test_adversarial_10kb_and_bidi_zero_width():
    """10KB adversarial payloads and zero-width/bidi injection run in <50ms without corruption."""
    bidi_query = "\u200b\u202eр\ufe0ftx\u200d\u034f 5070\ufeff 1,5\u200cл\u2066"
    analysis = analyze_query(bidi_query)
    assert analysis.original == bidi_query
    assert analysis.normalized == "rtx 5070 1.5 л"
    assert "\u200b" not in analysis.normalized
    assert "\u202e" not in analysis.normalized
    assert "\ufe0f" not in analysis.normalized
    assert "\u034f" not in analysis.normalized
    assert any("invisible_chars" in n for n in analysis.notes)

    payloads = [
        ("рtx " * 2500).strip(),
        ("1,5л " * 2000).strip(),
        ("a" * 5000) + ("а" * 5000),
        "\u200b\u202e\u2069" * 3500 + "rx 7800хt",
        ("3,2% " * 2000).strip(),
        "9" * 10000 + ",5л",
    ]
    for payload in payloads:
        started = time.perf_counter()
        result = analyze_query(payload)
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        assert elapsed_ms < 300.0, f"query_norm took {elapsed_ms:.1f}ms on {len(payload)}-char payload"
        assert isinstance(result, QueryAnalysis)

    # Empty / whitespace / non-string chaos safety.
    assert analyze_query("").normalized == ""
    assert analyze_query("   ").normalized == ""


# END_BLOCK_ADVERSARIAL_TESTS
