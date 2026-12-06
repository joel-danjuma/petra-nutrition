"""Ranking metrics for the retrieval eval. Pure, no dependencies.

Each per-query metric takes the ranked ids a search returned, best first, and
returns ``None`` when the case has nothing to find: a query whose correct
answer is "no recipe" (every candidate breaks the cook's allergies, say) has
no recall to measure. Callers report those cases separately rather than
averaging them in as zeros or ones.

Grades follow retrieval_dataset: 0 to 3, and nDCG uses the exponential gain
``2**grade - 1``, so a perfect match outweighs two partial ones.
"""

import math
from collections.abc import Collection, Iterable, Mapping, Sequence


def recall_at_k(ranked: Sequence[str], relevant: Collection[str], k: int) -> float | None:
    """The share of the relevant recipes found in the top ``k``."""
    _check_k(k)
    if not relevant:
        return None
    found = set(ranked[:k]) & set(relevant)
    return len(found) / len(set(relevant))


def reciprocal_rank(ranked: Sequence[str], relevant: Collection[str]) -> float | None:
    """1 / the 1-based rank of the first relevant recipe; 0 when none was returned."""
    if not relevant:
        return None
    wanted = set(relevant)
    for position, recipe_id in enumerate(ranked, start=1):
        if recipe_id in wanted:
            return 1 / position
    return 0.0


def dcg_at_k(ranked: Sequence[str], grades: Mapping[str, int], k: int) -> float:
    _check_k(k)
    return sum(
        (2.0 ** grades.get(recipe_id, 0) - 1) / math.log2(position + 1)
        for position, recipe_id in enumerate(ranked[:k], start=1)
    )


def ndcg_at_k(ranked: Sequence[str], grades: Mapping[str, int], k: int) -> float | None:
    """DCG of the top ``k`` over the DCG of the best possible ranking of the graded recipes.

    Unjudged recipes count as grade 0, so a search that returns something
    nobody graded is not rewarded for it.
    """
    ideal_order = sorted(grades, key=lambda r: grades[r], reverse=True)
    ideal = dcg_at_k(ideal_order, grades, k)
    if ideal == 0:
        return None
    return dcg_at_k(ranked, grades, k) / ideal


def mean(values: Iterable[float | None]) -> float | None:
    """The mean of the values that are not None; None when there are none."""
    present = [v for v in values if v is not None]
    return sum(present) / len(present) if present else None


def percentile(values: Sequence[float], p: float) -> float:
    """The ``p``th percentile (0 to 100), linearly interpolated between the nearest ranks."""
    if not values:
        raise ValueError("percentile of no values")
    if not 0 <= p <= 100:
        raise ValueError("p must be between 0 and 100")
    ordered = sorted(values)
    position = (len(ordered) - 1) * p / 100
    lower = math.floor(position)
    upper = math.ceil(position)
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)


def _check_k(k: int) -> None:
    if k < 1:
        raise ValueError("k must be at least 1")
