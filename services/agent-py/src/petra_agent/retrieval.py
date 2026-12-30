"""Recipe retrieval, docs/agent-spec.md §5: filter, fuse, then shape for the caller.

The ranking itself is the ``Retriever``'s: one query with every signal and
the exclusions inside it. This module decides what to ask for and what to do
with the answer:

- Allergies and diets become blocked spellings (``food_terms``). An allergy
  is never relaxed. If the diet leaves nothing, the search is rerun with the
  allergies alone, because a diet is a preference and an empty answer is
  worse than one the user can decline (KI-3).
- The query is embedded when an embedder is available. Failing to embed only
  drops the semantic signal; it never fails the search.
- Each recipe gets ``matched``, ``missing`` and ``coverage`` against the
  pantry, staples never counted missing, and a 1.15 boost when a dietary tag
  names one of the caller's diets (KI-28).
"""

from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Literal

from petra_agent.food_terms import (
    allergen_spellings,
    blocked_spellings,
    covers,
    is_staple,
    pantry_term_sets,
)
from petra_agent.log import get_logger
from petra_agent.ports import (
    CandidateFilter,
    Embedder,
    FusedCandidate,
    HybridQuery,
    RecipeDocument,
    Retriever,
)

log = get_logger(__name__)

Reason = Literal["pantry", "lexical", "semantic", "diet"]

# How many candidates each signal contributes before fusion.
CANDIDATES_PER_SIGNAL = 60
DIET_TAG_BOOST = 1.15


@dataclass(frozen=True, slots=True)
class RetrievalRequest:
    query: str | None = None
    pantry: tuple[str, ...] = ()
    allergies: tuple[str, ...] = ()
    diets: tuple[str, ...] = ()
    limit: int = 6
    owner_id: str | None = None
    # More spellings to exclude, for this search only. Never relaxed.
    exclude: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class RetrievedRecipe:
    id: str
    title: str
    image_url: str | None
    cuisine: str | None
    total_time: int
    servings: int
    dietary_tags: tuple[str, ...]
    # Every ingredient, in recipe order, staples included.
    ingredients: tuple[str, ...]
    matched: tuple[str, ...]
    missing: tuple[str, ...]
    coverage: float
    score: float
    reasons: tuple[Reason, ...]


class RecipeRetrieval:
    def __init__(self, retriever: Retriever, embedder: Embedder | None = None) -> None:
        self._retriever = retriever
        self._embedder = embedder

    async def search(self, request: RetrievalRequest) -> list[RetrievedRecipe]:
        vector = await self._embed(request.query)
        pantry = pantry_term_sets(request.pantry)

        blocked = blocked_spellings(request.allergies, request.diets) | request.exclude
        fused = await self._fused(request, pantry, blocked, vector)
        if not fused and request.diets:
            allergens = allergen_spellings(request.allergies) | request.exclude
            fused = await self._fused(request, pantry, allergens, vector)
            if fused:
                log.warning("dietary filter returned nothing; fell back to allergens only")

        shaped = [_shape(c, request) for c in fused[: request.limit]]
        return sorted(shaped, key=lambda r: r.score, reverse=True)

    async def documents(self, ids: Sequence[str]) -> list[RecipeDocument]:
        """The text of recipes a search has already returned, instructions included."""
        return await self._retriever.documents(ids) if ids else []

    async def _embed(self, query: str | None) -> tuple[float, ...] | None:
        if not query or self._embedder is None:
            return None
        try:
            [vector] = await self._embedder.embed([query])
        except Exception as error:
            # Degrades to pantry and lexical rather than failing the search.
            log.warning(
                "query embedding failed; searching without vectors", error=type(error).__name__
            )
            return None
        return tuple(vector)

    async def _fused(
        self,
        request: RetrievalRequest,
        pantry: tuple[tuple[str, ...], ...],
        blocked: frozenset[str],
        vector: tuple[float, ...] | None,
    ) -> list[FusedCandidate]:
        return await self._retriever.retrieve(
            HybridQuery(
                where=CandidateFilter(owner_id=request.owner_id, blocked_terms=blocked),
                pantry_terms=pantry,
                text=request.query,
                vector=vector,
                model=None if vector is None or self._embedder is None else self._embedder.model_id,
                per_signal=CANDIDATES_PER_SIGNAL,
                limit=request.limit,
            )
        )


def against_pantry(recipe: RetrievedRecipe, pantry: Sequence[str]) -> RetrievedRecipe:
    """``recipe`` with what the cook has and lacks measured against ``pantry``.

    For a search that ranked by something else, such as the foods they named.
    """
    matched, missing, coverage = _coverage(recipe.ingredients, pantry)
    return replace(recipe, matched=matched, missing=missing, coverage=coverage)


def _coverage(
    ingredients: Sequence[str], pantry: Sequence[str]
) -> tuple[tuple[str, ...], tuple[str, ...], float]:
    def in_pantry(name: str) -> bool:
        return any(covers(item, name) for item in pantry)

    matched = tuple(n for n in ingredients if in_pantry(n))
    missing = tuple(n for n in ingredients if not in_pantry(n) and not is_staple(n))
    return matched, missing, 1 - len(missing) / len(ingredients) if pantry and ingredients else 0.0


def _shape(candidate: FusedCandidate, request: RetrievalRequest) -> RetrievedRecipe:
    recipe = candidate.recipe
    matched, missing, coverage = _coverage(recipe.ingredients, request.pantry)
    # Dietary tags are a nudge, not a filter: absence proves nothing upstream.
    tagged = any(
        tag.lower() == diet.lower() for diet in request.diets for tag in recipe.dietary_tags
    )
    reasons: tuple[Reason, ...] = candidate.reasons
    return RetrievedRecipe(
        id=recipe.id,
        title=recipe.title,
        image_url=recipe.image_url,
        cuisine=recipe.cuisine,
        total_time=recipe.total_time,
        servings=recipe.servings,
        dietary_tags=recipe.dietary_tags,
        ingredients=recipe.ingredients,
        matched=matched,
        missing=missing,
        coverage=coverage,
        score=candidate.score * DIET_TAG_BOOST if tagged else candidate.score,
        reasons=(*reasons, "diet") if tagged else reasons,
    )
