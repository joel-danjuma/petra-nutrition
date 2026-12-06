"""The retrieval eval end to end against Postgres: real query, real index, fake models.

Recipes are seeded as the admin; the search and the variant indexing run as
petra_agent_ro, as the command would.
"""

from collections.abc import AsyncIterator
from dataclasses import dataclass

import asyncpg
import pytest

from fakes import FakeEmbedder
from petra_agent.adapters.pg_retriever import PgRetriever
from petra_agent.adapters.postgres_index import PostgresEmbeddingIndex
from petra_agent.evals.retrieval_dataset import RetrievalCase
from petra_agent.evals.retrieval_eval import (
    CONFIGS,
    breakdown,
    build_search,
    evaluate,
    prepare_index,
    search_model_id,
)
from petra_agent.indexing import EmbeddingTextSpec, build_index
from pg import agent_pool, fresh_database, needs_postgres, retriever_pool, seed

pytestmark = needs_postgres


@dataclass
class Stack:
    admin: asyncpg.Connection
    retriever: PgRetriever
    index: PostgresEmbeddingIndex
    embedder: FakeEmbedder


@pytest.fixture
async def stack() -> AsyncIterator[Stack]:
    async with fresh_database() as url, retriever_pool(url) as search_pool:
        admin = await asyncpg.connect(url)
        index_pool = await agent_pool(url)
        try:
            await seed(admin, "soup", "Leek and potato soup", ["leeks", "potatoes", "butter"])
            await seed(admin, "pie", "Leek pie", ["leeks", "pastry"])
            await seed(admin, "cake", "Lemon drizzle cake", ["lemons", "flour", "sugar"])
            await seed(admin, "curry", "Chickpea curry", ["chickpeas", "rice", "coconut"])
            embedder = FakeEmbedder(model_id="mini")
            index = PostgresEmbeddingIndex(index_pool)
            await build_index(index, embedder, EmbeddingTextSpec())
            yield Stack(admin, PgRetriever(search_pool), index, embedder)
        finally:
            await index_pool.close()
            await admin.close()


def labelled(case_id: str, query: str, query_type: str, **fields: object) -> RetrievalCase:
    grades = fields.pop("grades", {})
    assert isinstance(grades, dict)
    return RetrievalCase.model_validate(
        {
            "id": case_id,
            "query": query,
            "query_type": query_type,
            "pantry": fields.get("pantry", []),
            "allergies": fields.get("allergies", []),
            "diet": fields.get("diet"),
            "relevant_recipe_ids": [r for r, g in grades.items() if g >= 1],
            "graded_relevance": grades,
        }
    )


CASES = [
    labelled("ret-1", "potato soup", "lexical", grades={"soup": 3, "pie": 1}),
    labelled(
        "ret-2", "what can I make", "pantry", pantry=["chickpeas", "rice"], grades={"curry": 3}
    ),
    labelled("ret-3", "lemon cake", "semantic", grades={"cake": 3}),
    labelled("ret-4", "leek pie", "lexical", allergies=["gluten"], grades={"pie": 0}),
]


@pytest.mark.parametrize("name", ["dense-only", "trigram-only", "pantry-only", "hybrid"])
async def test_each_signal_config_runs_against_the_real_query(stack: Stack, name: str) -> None:
    search = build_search(CONFIGS[name], stack.retriever, stack.embedder)

    results = await evaluate(CASES, search)

    by_id = {r.id: r for r in results}
    # The pastry recipe never comes back for a gluten allergy, in any config.
    assert "pie" not in by_id["ret-4"].retrieved
    rows = breakdown(results)
    assert (rows["all"].cases, rows["all"].scored) == (4, 3)
    if name == "pantry-only":
        assert by_id["ret-2"].retrieved[0] == "curry"
        assert by_id["ret-3"].retrieved == ()
    if name == "trigram-only":
        assert by_id["ret-1"].retrieved[0] == "soup"


async def test_a_text_variant_is_indexed_and_searched_under_its_own_id(stack: Stack) -> None:
    config = CONFIGS["hybrid-title-ingredients"]
    production = await stack.admin.fetch(
        "SELECT recipe_id, content_hash, updated_at FROM agent.recipe_embedding ORDER BY 1"
    )

    report = await prepare_index(config, stack.index, stack.embedder)
    results = await evaluate(CASES, build_search(config, stack.retriever, stack.embedder))

    assert report is not None and report.stale == {"new": 4}
    model_id = search_model_id(config, stack.embedder)
    assert model_id == "mini#title-ingredients"
    assert await stack.index.coverage(model_id) == (4, 4)
    untouched = await stack.admin.fetch(
        """SELECT recipe_id, content_hash, updated_at FROM agent.recipe_embedding
           WHERE model_id = 'mini' ORDER BY 1"""
    )
    assert untouched == production
    assert {r.id for r in results} == {c.id for c in CASES}
