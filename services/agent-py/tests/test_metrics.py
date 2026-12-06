"""The ranking metrics: hand-worked examples, then the properties each must keep."""

import math

import pytest
from hypothesis import given
from hypothesis import strategies as st

from petra_agent.evals.metrics import (
    dcg_at_k,
    mean,
    ndcg_at_k,
    percentile,
    recall_at_k,
    reciprocal_rank,
)

# ---------------------------------------------------------------- examples


def test_recall_counts_relevant_recipes_found_in_the_cutoff() -> None:
    ranked = ["a", "x", "b", "y", "z", "c"]

    assert recall_at_k(ranked, {"a", "b", "c", "d"}, 5) == 0.5
    assert recall_at_k(ranked, {"a", "b", "c", "d"}, 10) == 0.75
    assert recall_at_k([], {"a"}, 5) == 0.0
    assert recall_at_k(ranked, set(), 5) is None


def test_reciprocal_rank_is_one_over_the_first_relevant_position() -> None:
    assert reciprocal_rank(["x", "y", "a", "b"], {"a", "b"}) == pytest.approx(1 / 3)
    assert reciprocal_rank(["a"], {"a"}) == 1.0
    assert reciprocal_rank(["x"], {"a"}) == 0.0
    assert reciprocal_rank(["x"], set()) is None


def test_ndcg_by_hand() -> None:
    grades = {"a": 3, "b": 2, "c": 1}
    # DCG of [b, x, a]: (2^2-1)/log2(2) + 0 + (2^3-1)/log2(4) = 3 + 3.5
    # Ideal [a, b, c]: 7/1 + 3/log2(3) + 1/2
    ideal = 7 + 3 / math.log2(3) + 0.5

    assert dcg_at_k(["b", "x", "a"], grades, 10) == pytest.approx(6.5)
    assert ndcg_at_k(["b", "x", "a"], grades, 10) == pytest.approx(6.5 / ideal)
    assert ndcg_at_k(["a", "b", "c"], grades, 10) == pytest.approx(1.0)
    # Only grade-0 judgements: nothing to find.
    assert ndcg_at_k(["a"], {"a": 0}, 10) is None


def test_ndcg_ignores_what_falls_past_the_cutoff() -> None:
    grades = {"a": 3}

    assert ndcg_at_k(["x", "y", "a"], grades, 2) == 0.0
    assert ndcg_at_k(["x", "a"], grades, 2) == pytest.approx(1 / math.log2(3))


def test_mean_skips_cases_with_nothing_to_find() -> None:
    assert mean([1.0, None, 0.0]) == 0.5
    assert mean([None, None]) is None


def test_percentiles_interpolate_between_ranks() -> None:
    values = [10.0, 20.0, 30.0, 40.0]

    assert percentile(values, 50) == 25.0
    assert percentile(values, 95) == pytest.approx(38.5)
    assert percentile(values, 0) == 10.0
    assert percentile(values, 100) == 40.0
    assert percentile([7.0], 95) == 7.0
    with pytest.raises(ValueError):
        percentile([], 50)


@pytest.mark.parametrize("k", [0, -1])
def test_a_cutoff_below_one_is_refused(k: int) -> None:
    with pytest.raises(ValueError):
        recall_at_k(["a"], {"a"}, k)


# ---------------------------------------------------------------- properties

ids = st.sampled_from([f"r{i}" for i in range(12)])
rankings = st.lists(ids, max_size=15, unique=True)
relevant_sets = st.sets(ids, min_size=1, max_size=6)
grade_maps = st.dictionaries(ids, st.integers(0, 3), max_size=8)


@given(ranked=rankings, relevant=relevant_sets, k=st.integers(1, 15))
def test_recall_is_a_share_that_never_falls_as_the_cutoff_grows(
    ranked: list[str], relevant: set[str], k: int
) -> None:
    at_k = recall_at_k(ranked, relevant, k)
    deeper = recall_at_k(ranked, relevant, k + 1)

    assert at_k is not None and deeper is not None
    assert 0.0 <= at_k <= deeper <= 1.0


@given(relevant=relevant_sets, k=st.integers(1, 15))
def test_a_ranking_that_leads_with_every_relevant_recipe_is_perfect(
    relevant: set[str], k: int
) -> None:
    ranked = sorted(relevant)

    assert recall_at_k(ranked, relevant, max(k, len(ranked))) == 1.0
    assert reciprocal_rank(ranked, relevant) == 1.0


@given(ranked=rankings, grades=grade_maps, k=st.integers(1, 15))
def test_ndcg_is_between_zero_and_one_and_one_for_the_ideal_order(
    ranked: list[str], grades: dict[str, int], k: int
) -> None:
    score = ndcg_at_k(ranked, grades, k)
    ideal = sorted(grades, key=lambda r: grades[r], reverse=True)

    if any(grades.values()):
        assert score is not None and -1e-9 <= score <= 1 + 1e-9
        assert ndcg_at_k(ideal, grades, k) == pytest.approx(1.0)
    else:
        assert score is None


@given(ranked=rankings, grades=grade_maps)
def test_moving_a_better_recipe_ahead_of_a_worse_one_never_lowers_ndcg(
    ranked: list[str], grades: dict[str, int]
) -> None:
    for i in range(len(ranked) - 1):
        a, b = ranked[i], ranked[i + 1]
        if grades.get(b, 0) > grades.get(a, 0):
            swapped = [*ranked[:i], b, a, *ranked[i + 2 :]]
            assert dcg_at_k(swapped, grades, 15) >= dcg_at_k(ranked, grades, 15)


@given(values=st.lists(st.floats(0, 1e6), min_size=1, max_size=50), p=st.floats(0, 100))
def test_a_percentile_lies_within_the_values_and_rises_with_p(
    values: list[float], p: float
) -> None:
    assert min(values) <= percentile(values, p) <= max(values)
    assert percentile(values, p) <= percentile(values, min(100.0, p + 5)) + 1e-9
