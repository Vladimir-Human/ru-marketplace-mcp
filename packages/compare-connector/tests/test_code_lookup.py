"""Offline requirement and adversarial tests for compare_connector.code_lookup."""
# START_MODULE_CONTRACT
# PURPOSE: Verify mathematical check digits, product code detection, offer code extraction and match classification.
# SCOPE: Pure offline unit, boundary, false-positive and adversarial ReDoS tests; zero network or browser I/O.
# DEPENDS: compare_connector.code_lookup; compare_connector.models_output; compare_connector.identity; pytest; stdlib time.
# LINKS: M-COMPARE-CODE-LOOKUP; R-COMPARE-CODE-LOOKUP; R-NO-FABRICATION; R-OFFLINE.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# test_check_digit_validators_valid_and_invalid: Prove EAN-13, EAN-8, UPC-A, ISBN-10, ISBN-13 math and rejects.
# test_isbn10_to_isbn13_conversion: Prove deterministic ISBN-10 -> ISBN-13 conversion and None on invalid input.
# test_detect_product_code_positive_and_negative: Prove barcode/MPN detection and zero false positives on Russian/specs/dates.
# test_extract_offer_codes_from_fields_and_title: Prove non-fabricating extraction from MarketOffer, dicts and extra_fields.
# test_classify_code_matches_exact_mismatch_unverified: Prove cross-format matching, edition conflict warnings and immutability.
# test_mpn_scan_stops_at_the_code_limit_without_losing_the_next_model: Bound lookahead for compound part numbers.
# test_adversarial_redos_and_chaos_inputs: Prove <50ms linear runtime on 5000+ char strings, zero-width chars and bad types.
# END_MODULE_MAP

from __future__ import annotations

import time

import pytest
from compare_connector.code_lookup import (
    DetectedCode,
    classify_code_matches,
    detect_product_code,
    extract_offer_codes,
    isbn10_to_isbn13,
    validate_ean8,
    validate_ean13,
    validate_isbn10,
    validate_isbn13,
    validate_upca,
)
from compare_connector.identity import ProductIdentity
from compare_connector.models_output import MarketOffer


# START_BLOCK_CHECK_DIGIT_TESTS
@pytest.mark.req("R-COMPARE-CODE-LOOKUP.check-digits")
@pytest.mark.parametrize(
    ("fn", "valid_samples", "invalid_samples"),
    [
        (
            validate_ean13,
            ["4006381333931", "4600051000057", "9780306406157", "978-0-306-40615-7", "0012345678905", 4006381333931],
            [
                "4006381333932",
                "0000000000000",
                "400638133393",
                "40063813339310",
                "400638133393.1",
                "-4006381333931",
                "978--0306406157",
                "٤٠٠٦٣٨١٣٣٣٩٣١",
                "",
                None,
                True,
                False,
                400638133393.1,
            ],
        ),
        (
            validate_ean8,
            ["96385074", "9638-5074", "00000017", 96385074],
            ["96385075", "00000000", "9638507", "963850740", "-96385074", "9638.5074", None, True, False],
        ),
        (
            validate_upca,
            ["036000291452", "036000-291452", "725272730706", 725272730706],
            ["036000291453", "000000000000", "03600029145", "0360002914521", "-036000291452", None, True, False],
        ),
        (
            validate_isbn10,
            ["0306406152", "0-306-40615-2", "0-8044-2957-X", "080442957x", "5-09-002630-0"],
            [
                "0306406153",
                "0000000000",
                "X306406152",
                "0-8044-2957-Y",
                "030640615",
                "03064061521",
                "-0306406152",
                None,
                True,
                False,
            ],
        ),
        (
            validate_isbn13,
            ["9780306406157", "978-0-306-40615-7", "979-10-90636-07-1", 9780306406157],
            ["4006381333931", "4600051000057", "9780306406158", "0000000000000", "9770306406150", None, True, False],
        ),
    ],
)
def test_check_digit_validators_valid_and_invalid(fn, valid_samples, invalid_samples):
    """Real mathematical check digits accept valid codes and reject tampered, all-zero, float and bool values."""
    for sample in valid_samples:
        assert fn(sample) is True, f"expected valid for {sample!r}"
    for sample in invalid_samples:
        assert fn(sample) is False, f"expected invalid for {sample!r}"


@pytest.mark.req("R-COMPARE-CODE-LOOKUP.check-digits")
def test_isbn10_to_isbn13_conversion():
    """Valid ISBN-10 (including trailing X) converts to valid 978-prefixed ISBN-13; invalid input returns None."""
    assert isbn10_to_isbn13("0-306-40615-2") == "9780306406157"
    assert isbn10_to_isbn13("0-8044-2957-X") == "9780804429573"
    assert isbn10_to_isbn13("080442957x") == "9780804429573"
    assert validate_isbn13(isbn10_to_isbn13("0-8044-2957-X")) is True

    for bad in ("0-306-40615-3", "0000000000", "9780306406157", "", None, True, 123.45):
        assert isbn10_to_isbn13(bad) is None


# END_BLOCK_CHECK_DIGIT_TESTS


# START_BLOCK_DETECT_TESTS
@pytest.mark.req("R-COMPARE-CODE-LOOKUP.detect")
@pytest.mark.parametrize(
    ("query", "expected_kind", "expected_norm", "expected_ean13"),
    [
        ("978-0-306-40615-7", "isbn13", "9780306406157", "9780306406157"),
        ("ISBN: 9780306406157", "isbn13", "9780306406157", "9780306406157"),
        ("4006381333931", "ean13", "4006381333931", "4006381333931"),
        ("EAN 4600051000057", "ean13", "4600051000057", "4600051000057"),
        ("0-306-40615-2", "isbn10", "0306406152", "9780306406157"),
        ("ISBN-10 0-8044-2957-X", "isbn10", "080442957X", "9780804429573"),
        ("036000291452", "upca", "036000291452", "0036000291452"),
        ("96385074", "ean8", "96385074", None),
        ("BX8071514700K", "mpn", "BX8071514700K", None),
        ("Intel Core i7-14700K BX8071514700K", "mpn", "BX8071514700K", None),
        ("100-100001084WOF", "mpn", "100100001084WOF", None),
        ("MZ-V9P2T0BW", "mpn", "MZV9P2T0BW", None),
        ("Samsung 990 PRO 2TB mz-v9p2t0bw", "mpn", "MZV9P2T0BW", None),
        ("GV-N5070GAMING OC-12GD", "mpn", "GVN5070GAMINGOC12GD", None),
        ("Видеокарта Gigabyte GV-N5070GAMING OC-12GD", "mpn", "GVN5070GAMINGOC12GD", None),
        ("CMK32GX5M2B6000C30", "mpn", "CMK32GX5M2B6000C30", None),
        ("90YV0K20-M0NA00", "mpn", "90YV0K20M0NA00", None),
    ],
)
def test_detect_product_code_positive(query, expected_kind, expected_norm, expected_ean13):
    """Detect barcodes and vendor MPNs accurately with canonical normalization."""
    detected = detect_product_code(query)
    assert detected is not None, f"expected detection for {query!r}"
    assert detected.kind == expected_kind
    assert detected.normalized == expected_norm
    assert detected.canonical_ean13 == expected_ean13


@pytest.mark.req("R-COMPARE-CODE-LOOKUP.detect")
@pytest.mark.parametrize(
    "query",
    [
        "молоко 3,2% 1л",
        "стиральная машина узкая",
        "чайник электрический 1500Вт",
        "кофе в зернах 1000г",
        "2026-12-07",
        "07-12-2026",
        "04.12.2026",
        "96385074 ₽",
        "96385074 руб",
        "50000RUB",
        "199USD",
        "1000ML",
        "20000MAH",
        "256GB",
        "1000GB",
        "RTX 5070",
        "RTX5070",
        "RX 7800XT",
        "RX7800XT",
        "RTX 4070 Ti Super",
        "Intel Core i7-14700K",
        "Ryzen 7 7800X3D",
        "DDR5-6000",
        "LGA1700",
        "Wi-Fi 6E",
        "USB-C 100W",
        "+7 916 123-45-67",
        "4006381333932",
        "0000000000000",
        "https://www.ozon.ru/product/bx8071514700k-123456/",
        "",
        "   ",
        None,
        True,
    ],
)
def test_detect_product_code_rejects_false_positives(query):
    """Ordinary Russian queries, dates, prices, weights, capacities, consumer tiers and invalid barcodes yield None."""
    assert detect_product_code(query) is None


# END_BLOCK_DETECT_TESTS


# START_BLOCK_EXTRACT_AND_CLASSIFY_TESTS
@pytest.mark.req("R-COMPARE-CODE-LOOKUP.extract")
def test_extract_offer_codes_from_fields_and_title():
    """Extract normalized codes from MarketOffer, dict and extra_fields without fabricating invalid ones."""
    offer = MarketOffer(
        source="regard",
        product_id="555123",
        variant_id="BX8071514700K",
        title="Процессор Intel Core i7-14700K BOX (BX8071514700K) EAN 4006381333931",
        identity=ProductIdentity(gtin="4006381333931", mpn="BX8071514700K"),
    )
    codes = extract_offer_codes(offer)
    by_kind = {(c.kind, c.normalized): c for c in codes}
    assert ("ean13", "4006381333931") in by_kind
    assert ("mpn", "BX8071514700K") in by_kind
    # Structured identity fields take precedence over duplicate title matches.
    assert by_kind[("ean13", "4006381333931")].field == "identity.gtin"
    assert by_kind[("mpn", "BX8071514700K")].field == "identity.mpn"

    # Dict with extra_fields and invalid barcode that must NOT be fabricated.
    raw_offer = {
        "source": "ozon",
        "product_id": "999",
        "variant_id": "",
        "title": "Книга по физике 4006381333932",
    }
    assert extract_offer_codes(raw_offer) == ()
    extra_codes = extract_offer_codes(raw_offer, extra_fields={"isbn": "0-306-40615-2"})
    assert len(extra_codes) == 1
    assert extra_codes[0].kind == "isbn10"
    assert extra_codes[0].canonical_ean13 == "9780306406157"


@pytest.mark.req("R-COMPARE-CODE-LOOKUP.classify")
def test_classify_code_matches_exact_mismatch_unverified():
    """Tag exact (including ISBN-10 <-> ISBN-13), mismatch (conflicting same kind) and unverified offers."""
    query_code = detect_product_code("ISBN 0-306-40615-2")
    assert query_code is not None

    offers = [
        MarketOffer(
            source="ozon",
            product_id="101",
            title="Книга (ISBN 978-0-306-40615-7)",
            price_rub=1200.0,
        ),
        MarketOffer(
            source="wildberries",
            product_id="202",
            title="Книга 2-е издание (ISBN 978-0-8044-2957-3)",
            price_rub=950.0,
        ),
        MarketOffer(
            source="yandex_market",
            product_id="303",
            title="Книга без кода в карточке",
            price_rub=1100.0,
        ),
    ]
    snapshot_before = [o.model_dump() for o in offers]
    report = classify_code_matches(query_code, offers)

    assert report.exact_count == 1
    assert report.mismatch_count == 1
    assert report.unverified_count == 1
    assert [m.status for m in report.matches] == ["exact", "mismatch", "unverified"]
    assert any(w.startswith("code_mismatch:") and "wildberries/202" in w for w in report.warnings)
    assert any(w.startswith("info:code_lookup:") for w in report.warnings)
    # Immutability check: input offers are never mutated.
    assert [o.model_dump() for o in offers] == snapshot_before


@pytest.mark.req("R-COMPARE-CODE-LOOKUP.classify")
def test_classify_mpn_revisions_and_unverified_only_warning():
    """MPN revision conflict emits mismatch; all-unverified results warn about title-only fuzzy matches."""
    offers_conflict = [
        MarketOffer(source="regard", product_id="1", title="Intel i7-14700K BOX BX8071514700K"),
        MarketOffer(source="kns", product_id="2", title="Intel i7-14700K OEM CM8071504820805"),
        MarketOffer(
            source="nix",
            product_id="3",
            title="Intel i7-14700K BOX BX8071514700K / CM8071504820805",
        ),
    ]
    report = classify_code_matches("BX8071514700K", offers_conflict)
    assert [m.status for m in report.matches] == ["exact", "mismatch", "mismatch"]
    assert report.exact_count == 1
    assert report.mismatch_count == 2

    # Different code kind (offer has EAN-13 only, query asks MPN) -> unverified, NOT mismatch!
    unverified_offers = [
        MarketOffer(source="wildberries", product_id="9", title="SSD 2TB EAN 4006381333931"),
    ]
    unverified_report = classify_code_matches("MZ-V9P2T0BW", unverified_offers)
    assert unverified_report.matches[0].status == "unverified"
    assert unverified_report.mismatch_count == 0
    assert any(w.startswith("code_unverified:") for w in unverified_report.warnings)

    # None / non-code query returns clean neutral report.
    neutral = classify_code_matches(None, unverified_offers)
    assert neutral.query_code is None
    assert neutral.warnings == ()


@pytest.mark.req("R-COMPARE-CODE-LOOKUP.classify", "R-COMPARE-CODE-LOOKUP.extract")
def test_upca_ean13_cross_match_and_marketplace_numeric_id_guard():
    """UPC-A matches 0-prefixed EAN-13; bare 8/10-digit marketplace product_ids do not fabricate barcodes."""
    upca_report = classify_code_matches(
        "036000291452",
        [MarketOffer(source="ozon", product_id="1600000002", title="Товар EAN 0036000291452")],
    )
    assert upca_report.exact_count == 1
    assert upca_report.matches[0].status == "exact"

    # Bare 10-digit Ozon SKU (1600000002 happens to pass ISBN-10 mod-11) and 8-digit WB nm_id (96385074 passes EAN-8)
    # must NOT cause false barcode mismatches when no barcode is exposed on the offer.
    isbn_report = classify_code_matches(
        "978-0-306-40615-7",
        [
            MarketOffer(source="ozon", product_id="1600000002", title="Книга без указания кода"),
            MarketOffer(source="wildberries", product_id="96385074", title="Книга без указания кода"),
        ],
    )
    assert isbn_report.mismatch_count == 0
    assert isbn_report.unverified_count == 2
    assert [m.status for m in isbn_report.matches] == ["unverified", "unverified"]

    # Bare 12-digit numeric product_id / variant_id (internal store SKU) must NOT trigger false UPC-A mismatch.
    ean_report = classify_code_matches(
        "4548736132566",
        [
            {"source": "ozon", "product_id": "036000291452", "title": "Sony WH-1000XM5"},
            {"source": "yandex_market", "product_id": "99", "variant_id": "036000291452", "title": "Sony WH-1000XM5"},
        ],
    )
    assert ean_report.mismatch_count == 0
    assert ean_report.unverified_count == 2


@pytest.mark.req("R-COMPARE-CODE-LOOKUP.detect", "R-COMPARE-CODE-LOOKUP.extract", "R-COMPARE-CODE-LOOKUP.classify")
def test_rejects_spec_ratios_camelcase_and_space_glued_specs():
    """RAM/storage ratios, memory specs, CamelCase names and 4300+ digit ints never pass as MPNs/barcodes."""
    for false_mpn in (
        "12/256GB",
        "16GB/512GB",
        "256GB/512GB",
        "120Hz/144Hz",
        "100W/65W",
        "DDR5-6000MHz",
        "AMD64-bit",
        "Type-C2.0",
        "GalaxyS24Ultra",
        "MacBook14Pro",
        "Win11Pro",
        "S24Ultra",
    ):
        assert detect_product_code(false_mpn) is None, f"false-positive MPN: {false_mpn!r}"

    # Real S24 Ultra with 12/256GB in title is unverified against SM-S928B, NOT mismatch!
    s24_report = classify_code_matches(
        "SM-S928B",
        [{"source": "ozon", "product_id": "1", "title": "Смартфон Samsung Galaxy S24 Ultra 12/256GB титановый"}],
    )
    assert s24_report.matches[0].status == "unverified"
    assert s24_report.mismatch_count == 0

    # Space-glued spec after motherboard MPN must NOT corrupt B650M-PLUS!
    mobo_codes = extract_offer_codes(
        {"source": "dns", "product_id": "1", "title": "Материнская плата ASUS TUF B650M-PLUS DDR5-6000MHz"}
    )
    assert [(c.kind, c.normalized) for c in mobo_codes] == [("mpn", "B650MPLUS")]
    mobo_report = classify_code_matches(
        "B650M-PLUS",
        [{"source": "dns", "product_id": "1", "title": "Материнская плата ASUS TUF B650M-PLUS DDR5-6000MHz"}],
    )
    assert mobo_report.exact_count == 1

    # 4300+ digit int must never raise ValueError (int_max_str_digits).
    huge = 10**5000
    assert validate_ean13(huge) is False
    assert validate_ean8(huge) is False
    assert validate_upca(huge) is False
    assert validate_isbn10(huge) is False
    assert validate_isbn13(huge) is False
    assert isbn10_to_isbn13(huge) is None


@pytest.mark.req("R-COMPARE-CODE-LOOKUP.extract")
def test_repeated_offer_text_scanned_once_without_losing_field_rules(monkeypatch):
    from compare_connector import code_lookup

    scans = []
    original = code_lookup._scan_text_codes

    def record(text, *, field=""):
        scans.append(field)
        return original(text, field=field)

    monkeypatch.setattr(code_lookup, "_scan_text_codes", record)
    fields = ("variant_id", "product_id", "title")
    offer = dict.fromkeys(fields, "Процессор Intel BX8071514700K в коробке")
    result = extract_offer_codes(offer)
    assert [(code.normalized, code.field) for code in result] == [("BX8071514700K", "variant_id")]
    assert scans == ["variant_id"]
    # A bare store ID is suppressed, but the same value in the title is evidence.
    codes = extract_offer_codes(dict.fromkeys(fields, "036000291452"))
    assert [(code.kind, code.field) for code in codes] == [("upca", "title")]


@pytest.mark.req("R-COMPARE-CODE-LOOKUP.detect", "R-COMPARE-CODE-LOOKUP.extract")
def test_mpn_scan_stops_at_the_code_limit_without_losing_the_next_model(monkeypatch):
    from compare_connector import code_lookup

    pattern = code_lookup._MPN_TOKEN_RE
    visited = 0

    class Tokens:
        @staticmethod
        def finditer(text):
            nonlocal visited
            for match in pattern.finditer(text):
                visited += 1
                yield match

    monkeypatch.setattr(code_lookup, "_MPN_TOKEN_RE", Tokens)
    # The first prefix is standalone; the next one owns the space-separated suffix.
    prefix = ["GV-N5070GAMING", "GV-N5060GAMING OC-12GD"]
    models = [f"BX8071{i:05}K" for i in range(400)]
    codes = extract_offer_codes({"title": " ".join(prefix + models)})
    assert [c.raw for c in codes] == prefix + models[:30]
    assert visited <= 34  # 32 models, one compound suffix and at most one lookahead


# END_BLOCK_EXTRACT_AND_CLASSIFY_TESTS


# START_BLOCK_ADVERSARIAL_TESTS
@pytest.mark.req("R-COMPARE-CODE-LOOKUP.detect", "R-COMPARE-CODE-LOOKUP.extract")
def test_adversarial_redos_and_chaos_inputs():
    """5000+ char adversarial inputs with zero-width/bidi chars complete under 50ms without crashes."""
    payloads = [
        "9" * 6000,
        "A-" * 3000 + "1234",
        "978-" * 1500 + "0-306-40615-7",
        "\u200b\u202e\ufeff" * 1500 + "BX8071514700K",
        "GV-N5070GAMING " * 400 + "OC-12GD",
        "1234-5678-" * 600,
    ]
    for payload in payloads:
        started = time.perf_counter()
        _ = detect_product_code(payload)
        _ = extract_offer_codes({"title": payload, "product_id": payload, "variant_id": payload})
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        assert elapsed_ms < 50.0, f"adversarial payload took {elapsed_ms:.1f}ms"

    # Zero-width, bidi, CGJ and variation-selector characters around/inside a real code are stripped cleanly.
    cleaned = detect_product_code("\u200bBX80715\ufe0f\u034f14700K\u202e")
    assert cleaned == DetectedCode(
        kind="mpn",
        raw="BX8071514700K",
        normalized="BX8071514700K",
        canonical_ean13=None,
        field="",
    )


# END_BLOCK_ADVERSARIAL_TESTS
