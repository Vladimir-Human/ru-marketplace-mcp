"""Text retention and preview boundaries on synthetic reviews."""
# START_MODULE_CONTRACT
# PURPOSE: Keep normalized text lossless without retaining a second copy of plain words.
# SCOPE: Pure review preparation, Unicode and anonymous duplicate-cluster previews; no marketplace I/O.
# DEPENDS: compare_connector.review_signals, pytest.
# LINKS: M-REVIEW-SIGNALS; R-REVIEW-SIGNALS.text; R-REVIEW-SIGNALS.pure-transparent.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# test_matching_keeps_one_copy_of_canonical_text: Compare raw and folded values, including fallback cases.
# test_contact_runs_are_masked_before_preview_truncation: Keep contacts out of clustered examples.
# END_MODULE_MAP

import pytest
from compare_connector import review_signals


@pytest.mark.req("R-REVIEW-SIGNALS.text")
def test_matching_keeps_one_copy_of_canonical_text():
    plain = "доставка слева kit_8 " * 200 + "прекрасно"
    entries = [
        {"pros": " доставка   слева ", "negative": " kit_8 "},
        {"text": plain, "author": "omitted"},
        {"comment": " Е\u0308ЖИК\u200b！  ", "cons": "Straße...\tтест"},
        {"text": "Ａ ①", "positive": "кофейня  生 茶"},
        {"text": "\u200d\u2060  \n ", "phone": "ignored"},
    ]
    items = review_signals._normalize_reviews(entries)
    assert [(row.raw_text, row.norm_text) for row in items] == [
        ("доставка слева kit_8", "доставка слева kit_8"),
        (plain, plain),
        ("ЁЖИК! Straße... тест", "ежик strasse тест"),
        ("A 1 кофейня 生 茶", "a 1 кофейня 生 茶"),
        # WORD JOINER is not one of the raw removals, but is not a word character either.
        ("\u2060", ""),
    ]
    assert items[0].raw_text is items[0].norm_text
    assert items[1].raw_text is items[1].norm_text


@pytest.mark.req("R-REVIEW-SIGNALS.pure-transparent")
@pytest.mark.parametrize("prefix", ["", "пример " * 15, "пример " * 16])
def test_contact_runs_are_masked_before_preview_truncation(prefix):
    # Two independent content fields may form a single digit run separated by a space.
    record = {"text": prefix + "5550100000", "cons": "5550100001", "negative": "модель 2048"}
    report = review_signals.analyze_review_signals([record, record])
    assert report.duplicates.exact_duplicate_pair_count == 1
    preview = report.duplicates.clusters[0].sample_preview
    assert "[phone]" in preview and len(preview) <= 120
    assert "55501" not in report.model_dump_json()
    if not prefix:
        assert "модель 2048" in preview


@pytest.mark.req("R-REVIEW-SIGNALS.text", "R-REVIEW-SIGNALS.exact-filter")
@pytest.mark.parametrize("separator", ["–", "—", "‑", "·"])
def test_fractional_match_masks_both_contacts_with_punctuation(separator):
    # Shared character shingles put these distinct reviews right on the inclusive threshold.
    suffix = "".join(ch * 4 for ch in "abcdefghijklmnopqrstuvwxyz")
    contact = separator.join(("123", "456", "78", "90"))
    rows = [{"text": "5550100000 +7 " + contact + " " + suffix[:39]}, {"text": "555010000071234567890" + suffix[:83]}]
    report = review_signals.analyze_review_signals(rows, duplicate_threshold=0.56)
    (pair,) = report.duplicates.clusters
    assert pair.review_indices == [0, 1] and pair.min_similarity == 0.56
    assert "[phone]" in pair.sample_preview and suffix[:39] in pair.sample_preview
    assert "55501" not in pair.sample_preview and "456" not in pair.sample_preview


@pytest.mark.req("R-REVIEW-SIGNALS.text", "R-REVIEW-SIGNALS.exact-filter")
def test_boundary_match_keeps_international_email_out_of_the_preview():
    suffix = "".join(letter * 4 for letter in "abcdefghijklmnopqrstuvwxyz")
    rows = [{"text": "buyer@тест.invalid " + suffix[:size]} for size in (44, 88)]
    report = review_signals.analyze_review_signals(rows, duplicate_threshold=0.56)
    (cluster,) = report.duplicates.clusters
    assert cluster.min_similarity == 0.56 and cluster.exact_match_pairs == 0
    assert cluster.sample_preview == "[email] " + suffix[:44]


@pytest.mark.req("R-REVIEW-SIGNALS.text")
@pytest.mark.parametrize("contact", ["отзыв@магазин.invalid", "买家@店铺.invalid", "@покупатель", "@購入者"])
def test_contact_tokens_are_removed_before_preview_limit(contact):
    entry = {"text": "книга " * 19 + contact}
    report = review_signals.analyze_review_signals([entry, entry])
    (cluster,) = report.duplicates.clusters
    assert "@" not in cluster.sample_preview and contact[:3] not in cluster.sample_preview
    assert cluster.sample_preview.startswith("книга " * 19)


@pytest.mark.req("R-REVIEW-SIGNALS.text", "R-REVIEW-SIGNALS.pure-transparent")
@pytest.mark.parametrize(
    "contact",
    [
        "+7 555 010 00 00—@buyer",
        "+7 555 010 00 00,@buyer",
        "+7 555 010 00 00/почта@тест.invalid",
        "buyer@почта.invalid,7 555 010 00 00",
        "https://example.invalid/7 555 010 00 00",
    ],
)
def test_one_mask_cannot_expose_the_rest_of_an_overlapping_contact(contact):
    record = {"text": "доставка " + contact + " отличная"}
    report = review_signals.analyze_review_signals([record, record])
    (cluster,) = report.duplicates.clusters
    assert cluster.sample_preview.startswith("доставка [") and cluster.sample_preview.endswith("] отличная")
    assert not any(char.isdigit() for char in cluster.sample_preview)
    assert not any(word in cluster.sample_preview for word in ("@", "buyer", "почта", "invalid"))
