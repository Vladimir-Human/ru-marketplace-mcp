"""An independent all-pairs oracle for the review similarity prefilter."""
# START_MODULE_CONTRACT
# PURPOSE: Keep every qualifying review pair and reject provably impossible overlaps before scoring.
# SCOPE: Pure synthetic character and word shingles; no connector I/O or clock-based assertions.
# DEPENDS: compare_connector.review_signals; pytest; stdlib itertools, math.
# LINKS: M-REVIEW-SIGNALS; R-REVIEW-SIGNALS.exact-filter.
# KEYWORDS: Jaccard, prefix, exhaustive pairs, equality, diversity.
# END_MODULE_CONTRACT
# START_MODULE_MAP
# _similar: Full-set similarity independent of the production filter.
# test_*: Compare the index with exhaustive scoring and exercise the public analyzer.
# END_MODULE_MAP

import math
from itertools import combinations

import pytest
from compare_connector import review_signals as analyzer


def _similar(a, b, threshold):
    return any(len(x & y) / len(x | y) >= threshold for x, y in zip(a, b, strict=True) if x and y)


@pytest.mark.req("R-REVIEW-SIGNALS.exact-filter")
def test_exact_decimal_cutoff_and_transitive_clusters():
    # 0.56 * 100 rounds above 56 even though 56 / 100 meets the exact cutoff.
    long = "".join(letter * 4 for letter in "abcdefghijklmnopqrstuvwxyz")
    short = long[:60]
    assert len({long[i : i + 5] for i in range(len(long) - 4)}) == 100
    for texts in ([short, long], [long, short]):
        rows = [{"text": s} for s in texts]
        exact = analyzer.analyze_review_signals(rows, duplicate_threshold=0.56).duplicates
        assert exact.pair_count == 1 and exact.clusters[0].min_similarity == 0.56
        higher = analyzer.analyze_review_signals(rows, duplicate_threshold=math.nextafter(0.56, 1.0))
        assert higher.duplicates.pair_count == 0

    # At 0.75 the duplicate pair and two nearby lengths connect all four, but the extremes do not match.
    chain = [{"text": long[:n]} for n in (31, 31, 40, 52)]
    result = analyzer.analyze_review_signals(chain).duplicates
    assert (result.pair_count, result.exact_duplicate_pair_count) == (4, 1)
    assert [c.review_indices for c in result.clusters] == [[0, 1, 2, 3]]
    assert (result.clusters[0].min_similarity, result.clusters[0].max_similarity) == (0.75, 1.0)


@pytest.mark.req("R-REVIEW-SIGNALS.exact-filter")
def test_filter_discards_unattainable_scores_without_losing_boundary_matches():
    # Two four-token groups share a prefix token but at most 3/5 of their union.
    sets = [frozenset(s) for s in ("acde", "bcfg", "de", "fg", "12345678", "123456")]
    for axis in (0, 1):
        table = [(s, frozenset()) if axis == 0 else (frozenset(), s) for s in sets]
        pairs = analyzer._candidate_group_pairs(table, 0.75)
        assert (0, 1) not in pairs
        assert (4, 5) in pairs


@pytest.mark.req("R-REVIEW-SIGNALS.exact-filter")
def test_filtered_pairs_match_exhaustive_two_axis_scoring():
    # Vary lengths, tied document frequencies, non-positive cutoff, singleton and empty projections.
    grams = [frozenset(c) for size in range(7) for c in combinations("abcdef", size)]
    table = [(left, grams[(index * 13 + 9) % len(grams)]) for index, left in enumerate(grams)]
    table.extend([(frozenset(), frozenset()), table[0], table[-1]])
    # The custom threshold equality also has to survive amid unrelated groups on the other axis.
    table.extend((frozenset(), frozenset(f"term{i}" for i in range(n))) for n in (100, 56))
    all_pairs = list(combinations(range(len(table)), 2))
    assert analyzer._candidate_group_pairs(table, 0.0) == all_pairs
    for threshold in (1 / 3, 0.5, 0.56, 0.75, 0.8, 1.0):
        candidates = analyzer._candidate_group_pairs(table, threshold)
        expected = [(i, j) for i, j in all_pairs if _similar(table[i], table[j], threshold)]
        actual = [(i, j) for i, j in candidates if _similar(table[i], table[j], threshold)]
        assert actual == expected
