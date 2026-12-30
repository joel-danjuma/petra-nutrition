"""Run the labelled retrieval set through a retrieval configuration and score it.

Every config runs the production search, ``RecipeRetrieval``, over
``PgRetriever``: the same allergen and diet filtering, diet fallback and
shaping a caller gets. A config only changes what that search is given:

    dense-only        the semantic signal alone
    trigram-only      the lexical (pg_trgm) signal alone
    pantry-only       the pantry-overlap signal alone
    hybrid            all three, fused (production)
    hybrid+reranker   hybrid, then the top 30 reordered by a cross-encoder
    hybrid-title-ingredients, hybrid-full-text
                      hybrid, with vectors from a different embedding text

The two text variants are indexed under their own model id
(``<embedding model>#<variant>``) beside the production rows, which they never
touch. Indexing is idempotent, so only the first run of a variant embeds
anything.

Latency is wall time per search, measured after the models are loaded and one
search has warmed the connection pool. It covers embedding the query, the SQL
and, for the reranker, rescoring.
"""

import hashlib
import json
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from pathlib import Path

from petra_agent.evals.metrics import mean, ndcg_at_k, percentile, recall_at_k, reciprocal_rank
from petra_agent.evals.retrieval_dataset import QUERY_TYPES, RetrievalCase
from petra_agent.indexing import EmbeddingTextSpec, IndexReport, build_index
from petra_agent.ports import (
    RRF_K,
    Embedder,
    EmbeddingIndex,
    FusedCandidate,
    HybridQuery,
    HydratedRecipe,
    RecipeDocument,
    Reranker,
    Retriever,
    Signal,
)
from petra_agent.retrieval import RecipeRetrieval, RetrievalRequest

# The deepest cutoff any metric reads.
DEPTH = 10
RERANK_TOP = 30

ALL_SIGNALS: frozenset[Signal] = frozenset({"pantry", "lexical", "semantic"})


@dataclass(frozen=True, slots=True)
class TextVariant:
    name: str
    spec: EmbeddingTextSpec


@dataclass(frozen=True, slots=True)
class EvalConfig:
    name: str
    description: str
    signals: frozenset[Signal] = ALL_SIGNALS
    rerank: bool = False
    variant: TextVariant | None = None


TITLE_INGREDIENTS = TextVariant(
    "title-ingredients", EmbeddingTextSpec(fields=frozenset({"title", "ingredients"}))
)
# Every field and every step. MiniLM reads at most 256 word pieces, so long
# recipes are cut short by the model: part of what this variant measures.
FULL_TEXT = TextVariant(
    "full-text",
    EmbeddingTextSpec(
        fields=frozenset(
            {"title", "description", "cuisine", "tags", "ingredients", "instructions"}
        ),
        instruction_steps=50,
        instruction_chars=2000,
    ),
)

CONFIGS: Mapping[str, EvalConfig] = {
    c.name: c
    for c in (
        EvalConfig("dense-only", "semantic signal only", frozenset({"semantic"})),
        EvalConfig("trigram-only", "lexical (pg_trgm) signal only", frozenset({"lexical"})),
        EvalConfig("pantry-only", "pantry-overlap signal only", frozenset({"pantry"})),
        EvalConfig("hybrid", "all three signals, RRF-fused (production)"),
        EvalConfig(
            "hybrid+reranker",
            f"hybrid, top {RERANK_TOP} reordered by a cross-encoder",
            rerank=True,
        ),
        EvalConfig(
            "hybrid-title-ingredients",
            "hybrid, vectors embedded from title and ingredients only",
            variant=TITLE_INGREDIENTS,
        ),
        EvalConfig(
            "hybrid-full-text",
            "hybrid, vectors embedded from every field and every step",
            variant=FULL_TEXT,
        ),
    )
}


def variant_model_id(embedder: Embedder, variant: TextVariant) -> str:
    return f"{embedder.model_id}#{variant.name}"


# ---------------------------------------------------------------- composing a config


class SignalsOnly(Retriever):
    """Passes on only the chosen signals' inputs; the others are switched off."""

    def __init__(self, inner: Retriever, signals: frozenset[Signal]) -> None:
        self._inner = inner
        self._signals = signals

    async def retrieve(self, query: HybridQuery) -> list[FusedCandidate]:
        dense = "semantic" in self._signals
        return await self._inner.retrieve(
            replace(
                query,
                pantry_terms=query.pantry_terms if "pantry" in self._signals else (),
                text=query.text if "lexical" in self._signals else None,
                vector=query.vector if dense else None,
                model=query.model if dense else None,
            )
        )

    async def documents(self, ids: Sequence[str]) -> list[RecipeDocument]:
        return await self._inner.documents(ids)


def rerank_text(recipe: HydratedRecipe) -> str:
    """What the cross-encoder reads for a recipe: its name, cuisine and ingredients."""
    cuisine = f" ({recipe.cuisine})" if recipe.cuisine else ""
    return f"{recipe.title}{cuisine}. Ingredients: {', '.join(recipe.ingredients)}"


class Reranked(Retriever):
    """Asks for at least ``top_n``, reorders those by the reranker, then cuts to the limit.

    A reordered candidate's score becomes 1 / (RRF_K + its new rank), so it
    stays positive and in the new order, and the dietary-tag boost later in
    the search scales it just as it scales a fused score.
    """

    def __init__(self, inner: Retriever, reranker: Reranker, top_n: int = RERANK_TOP) -> None:
        self._inner = inner
        self._reranker = reranker
        self._top_n = top_n

    async def retrieve(self, query: HybridQuery) -> list[FusedCandidate]:
        wide = await self._inner.retrieve(replace(query, limit=max(query.limit, self._top_n)))
        if not query.text or not query.text.strip() or not wide:
            return wide[: query.limit]
        head, tail = wide[: self._top_n], wide[self._top_n :]
        scores = await self._reranker.score(query.text, [rerank_text(c.recipe) for c in head])
        order = sorted(range(len(head)), key=lambda i: (-scores[i], i))
        reranked = [
            replace(head[i], score=1 / (RRF_K + rank)) for rank, i in enumerate(order, start=1)
        ]
        return [*reranked, *tail][: query.limit]

    async def documents(self, ids: Sequence[str]) -> list[RecipeDocument]:
        return await self._inner.documents(ids)


class KeyedEmbedder(Embedder):
    """An embedder whose vectors are filed, and searched, under another model id."""

    def __init__(self, inner: Embedder, model_id: str) -> None:
        self._inner = inner
        self._model_id = model_id

    @property
    def model_id(self) -> str:
        return self._model_id

    @property
    def dims(self) -> int:
        return self._inner.dims

    async def warm_up(self) -> None:
        await self._inner.warm_up()

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        return await self._inner.embed(texts)


def build_search(
    config: EvalConfig,
    retriever: Retriever,
    embedder: Embedder,
    reranker: Reranker | None = None,
) -> RecipeRetrieval:
    """The production search, given only what ``config`` allows."""
    stack: Retriever = SignalsOnly(retriever, config.signals)
    if config.rerank:
        if reranker is None:
            raise ValueError(f"{config.name} needs a reranker")
        stack = Reranked(stack, reranker)
    if "semantic" not in config.signals:
        # No query embedding, so its cost is not charged to a config that ignores it.
        return RecipeRetrieval(stack, None)
    if config.variant is not None:
        embedder = KeyedEmbedder(embedder, variant_model_id(embedder, config.variant))
    return RecipeRetrieval(stack, embedder)


async def prepare_index(
    config: EvalConfig, index: EmbeddingIndex, embedder: Embedder
) -> IndexReport | None:
    """Bring a text variant's rows up to date. Production's rows are ``petra-agent index``'s."""
    if config.variant is None or "semantic" not in config.signals:
        return None
    return await build_index(
        index,
        embedder,
        config.variant.spec,
        model_id=variant_model_id(embedder, config.variant),
    )


def search_model_id(config: EvalConfig, embedder: Embedder) -> str | None:
    if "semantic" not in config.signals:
        return None
    if config.variant is not None:
        return variant_model_id(embedder, config.variant)
    return embedder.model_id


# ---------------------------------------------------------------- running


@dataclass(frozen=True, slots=True)
class CaseResult:
    id: str
    query_type: str
    retrieved: tuple[str, ...]
    latency_ms: float
    recall_at_5: float | None
    recall_at_10: float | None
    reciprocal_rank: float | None
    ndcg_at_10: float | None


def request_for(case: RetrievalCase) -> RetrievalRequest:
    return RetrievalRequest(
        query=case.query,
        pantry=tuple(case.pantry),
        allergies=tuple(case.allergies),
        diets=() if case.diet is None else (case.diet,),
        limit=DEPTH,
    )


def score_case(case: RetrievalCase, retrieved: Sequence[str], latency_ms: float) -> CaseResult:
    relevant = case.relevant_recipe_ids
    return CaseResult(
        id=case.id,
        query_type=case.query_type,
        retrieved=tuple(retrieved),
        latency_ms=latency_ms,
        recall_at_5=recall_at_k(retrieved, relevant, 5),
        recall_at_10=recall_at_k(retrieved, relevant, 10),
        reciprocal_rank=reciprocal_rank(retrieved[:DEPTH], relevant),
        ndcg_at_10=ndcg_at_k(retrieved, case.graded_relevance, 10),
    )


async def evaluate(
    cases: Sequence[RetrievalCase],
    search: RecipeRetrieval,
    *,
    clock: Callable[[], float] = time.perf_counter,
) -> list[CaseResult]:
    """Each case, searched once and scored. Call ``warm_up`` first, or latency includes loading."""
    results: list[CaseResult] = []
    for case in cases:
        started = clock()
        found = await search.search(request_for(case))
        elapsed_ms = (clock() - started) * 1000
        results.append(score_case(case, [r.id for r in found], elapsed_ms))
    return results


async def warm_up(
    search: RecipeRetrieval,
    case: RetrievalCase,
    embedder: Embedder | None,
    reranker: Reranker | None,
) -> None:
    """Load the models and run one untimed search, so the first timed one is typical."""
    if embedder is not None:
        await embedder.warm_up()
    if reranker is not None:
        await reranker.warm_up()
    await search.search(request_for(case))


# ---------------------------------------------------------------- reporting


@dataclass(frozen=True, slots=True)
class Summary:
    cases: int
    # Cases with at least one relevant recipe: the ones recall and MRR are defined for.
    scored: int
    recall_at_5: float | None
    recall_at_10: float | None
    mrr: float | None
    ndcg_at_10: float | None
    p50_ms: float | None
    p95_ms: float | None


def summarise(results: Sequence[CaseResult]) -> Summary:
    latencies = [r.latency_ms for r in results]
    return Summary(
        cases=len(results),
        scored=sum(r.recall_at_10 is not None for r in results),
        recall_at_5=mean(r.recall_at_5 for r in results),
        recall_at_10=mean(r.recall_at_10 for r in results),
        mrr=mean(r.reciprocal_rank for r in results),
        ndcg_at_10=mean(r.ndcg_at_10 for r in results),
        p50_ms=percentile(latencies, 50) if latencies else None,
        p95_ms=percentile(latencies, 95) if latencies else None,
    )


def breakdown(results: Sequence[CaseResult]) -> dict[str, Summary]:
    """Overall first, then one row per query type, each type present even when empty."""
    rows = {"all": summarise(results)}
    for query_type in QUERY_TYPES:
        rows[query_type] = summarise([r for r in results if r.query_type == query_type])
    return rows


@dataclass(frozen=True, slots=True)
class RunInfo:
    config: EvalConfig
    run_date: date
    dataset: Path
    dataset_sha256: str
    model_id: str | None
    coverage: tuple[int, int] | None
    reranker: str | None
    indexed: IndexReport | None


def dataset_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _summary_json(summary: Summary) -> dict[str, object]:
    return {
        "cases": summary.cases,
        "scored": summary.scored,
        "recall@5": summary.recall_at_5,
        "recall@10": summary.recall_at_10,
        "mrr": summary.mrr,
        "ndcg@10": summary.ndcg_at_10,
        "latency_ms": {"p50": summary.p50_ms, "p95": summary.p95_ms},
    }


def results_json(info: RunInfo, results: Sequence[CaseResult]) -> dict[str, object]:
    config = info.config
    return {
        "config": config.name,
        "description": config.description,
        "date": info.run_date.isoformat(),
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "dataset": {
            "path": str(info.dataset),
            "sha256": info.dataset_sha256,
            "cases": len(results),
        },
        "retrieval": {
            "signals": sorted(config.signals),
            "depth": DEPTH,
            "embedding_model": info.model_id,
            "embedding_coverage": (
                None
                if info.coverage is None
                else {"embedded": info.coverage[0], "recipes": info.coverage[1]}
            ),
            "text_variant": (
                None
                if config.variant is None
                else {
                    "name": config.variant.name,
                    "fields": sorted(config.variant.spec.fields),
                    "instruction_steps": config.variant.spec.instruction_steps,
                    "instruction_chars": config.variant.spec.instruction_chars,
                }
            ),
            "reranker": (
                None if info.reranker is None else {"model": info.reranker, "top_n": RERANK_TOP}
            ),
        },
        "metrics": {name: _summary_json(s) for name, s in breakdown(results).items()},
        "cases": [
            {
                "id": r.id,
                "query_type": r.query_type,
                "retrieved": list(r.retrieved),
                "latency_ms": round(r.latency_ms, 3),
                "recall@5": r.recall_at_5,
                "recall@10": r.recall_at_10,
                "reciprocal_rank": r.reciprocal_rank,
                "ndcg@10": r.ndcg_at_10,
            }
            for r in results
        ],
    }


def _cell(value: float | None, digits: int = 3) -> str:
    return "–" if value is None else f"{value:.{digits}f}"


def results_markdown(info: RunInfo, results: Sequence[CaseResult]) -> str:
    config = info.config
    lines = [
        f"# Retrieval eval: {config.name} ({info.run_date.isoformat()})",
        "",
        f"{config.description}. {len(results)} labelled cases from `{info.dataset}`.",
    ]
    if info.model_id is not None:
        lines.append(f"Embeddings: `{info.model_id}`.")
    if info.coverage is not None and info.coverage[0] < info.coverage[1]:
        lines.append(
            f"**Only {info.coverage[0]} of {info.coverage[1]} recipes have embeddings for this "
            "model**, so the semantic signal could not see the rest."
        )
    if info.reranker is not None:
        lines.append(f"Reranker: `{info.reranker}` on the top {RERANK_TOP}.")
    lines += [
        "",
        "| query_type | cases | scored | recall@5 | recall@10 | MRR | nDCG@10 | p50 ms | p95 ms |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for name, s in breakdown(results).items():
        lines.append(
            f"| {name} | {s.cases} | {s.scored} | {_cell(s.recall_at_5)} | "
            f"{_cell(s.recall_at_10)} | {_cell(s.mrr)} | {_cell(s.ndcg_at_10)} | "
            f"{_cell(s.p50_ms, 1)} | {_cell(s.p95_ms, 1)} |"
        )
    lines += [
        "",
        "`scored` counts the cases with at least one relevant recipe; recall, MRR and nDCG "
        "average over those. MRR is over the top 10.",
        "",
    ]
    return "\n".join(lines)


def write_results(out_dir: Path, info: RunInfo, results: Sequence[CaseResult]) -> tuple[Path, Path]:
    """``<date>-<config>.json`` and ``.md`` in ``out_dir``; a same-day rerun replaces them."""
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = f"{info.run_date.isoformat()}-{info.config.name}"
    json_path, md_path = out_dir / f"{stem}.json", out_dir / f"{stem}.md"
    json_path.write_text(json.dumps(results_json(info, results), indent=2) + "\n")
    md_path.write_text(results_markdown(info, results))
    return json_path, md_path
