"""``Retriever`` over Postgres: queries/hybrid.sql, run through a psycopg 3 async pool.

The statement is read once from the package and only ever executed with bound
parameters. Terms become regular expressions here, escaped, so a blocked term
or a pantry item called "c++" or "salt|pepper" is matched literally.
"""

from collections.abc import Iterable, Sequence
from importlib import resources
from typing import Any, LiteralString

from psycopg import AsyncConnection
from psycopg.rows import DictRow, dict_row
from psycopg_pool import AsyncConnectionPool

from petra_agent.adapters.postgres_index import vector_literal
from petra_agent.ports import (
    FusedCandidate,
    HybridQuery,
    HydratedRecipe,
    RecipeDocument,
    Retriever,
)

# A packaged file, read once. Request values only ever reach it as parameters.
HYBRID_SQL = (resources.files("petra_agent") / "queries" / "hybrid.sql").read_text()

_TUNE_HNSW: LiteralString = (
    "SELECT set_config('hnsw.ef_search', %s, true),"
    " set_config('hnsw.iterative_scan', 'strict_order', true)"
)

_DOCUMENTS: LiteralString = """
    SELECT id, title, description, cuisine, dietary_tags, ingredient_names, instructions
    FROM agent.recipe_document_v
    WHERE id = ANY(%s::text[])
"""

# Outside a bracket expression, these are the characters an ARE gives meaning.
_ARE_SPECIAL = frozenset("\\^$.|?*+()[]{}")

type Pool = AsyncConnectionPool[AsyncConnection[Any]]


def _literal(word: str) -> str:
    return "".join(f"\\{c}" if c in _ARE_SPECIAL else c for c in word)


def word_pattern(terms: Iterable[str]) -> str | None:
    """Match any of ``terms`` as a whole word, for ``~*``; None when there are none.

    ``\\y`` is Postgres's word boundary: ``nut`` matches "pine nut" but not
    "butternut". Terms are matched literally, never as regex.
    """
    words = sorted({t for t in terms if t})
    if not words:
        return None
    return r"\y(" + "|".join(map(_literal, words)) + r")\y"


def parameters(query: HybridQuery) -> dict[str, object]:
    """The bound values for hybrid.sql, by placeholder name."""
    items: list[int] = []
    patterns: list[str] = []
    counts: list[int] = []
    for number, terms in enumerate(query.pantry_items):
        for term in terms:
            items.append(number)
            patterns.append(r"\y(" + _literal(term) + r")\y")
            counts.append(len(terms))
    return {
        "owner": query.where.owner_id,
        "blocked": word_pattern(query.where.blocked_terms),
        "term_items": items,
        "term_patterns": patterns,
        "term_counts": counts,
        "text": query.lexical_text,
        "vector": None if query.vector is None else vector_literal(query.vector),
        "model": query.model,
        "per_signal": query.per_signal,
        "limit": query.limit,
    }


def _candidate(row: DictRow) -> FusedCandidate:
    return FusedCandidate(
        recipe=HydratedRecipe(
            id=row["id"],
            title=row["title"],
            image_url=row["image_url"],
            cuisine=row["cuisine"],
            total_time=row["total_time"],
            servings=row["servings"],
            dietary_tags=tuple(row["dietary_tags"] or ()),
            ingredients=tuple(row["ingredients"]),
        ),
        score=row["score"],
        pantry_rank=row["pantry_rank"],
        lexical_rank=row["lexical_rank"],
        semantic_rank=row["semantic_rank"],
    )


def _document(row: DictRow) -> RecipeDocument:
    return RecipeDocument(
        id=row["id"],
        title=row["title"],
        description=row["description"],
        cuisine=row["cuisine"],
        tags=tuple(row["dietary_tags"] or ()),
        ingredient_names=tuple(row["ingredient_names"]),
        instructions=tuple(row["instructions"]),
    )


class PgRetriever(Retriever):
    def __init__(self, pool: Pool) -> None:
        self._pool = pool

    async def retrieve(self, query: HybridQuery) -> list[FusedCandidate]:
        if not query.signals:
            return []
        async with self._pool.connection() as connection, connection.transaction():
            if query.vector is not None:
                await _tune_hnsw(connection, query.per_signal)
            cursor = connection.cursor(row_factory=dict_row)
            await cursor.execute(HYBRID_SQL, parameters(query))
            rows = await cursor.fetchall()
        return [_candidate(row) for row in rows]

    async def documents(self, ids: Sequence[str]) -> list[RecipeDocument]:
        async with self._pool.connection() as connection:
            cursor = connection.cursor(row_factory=dict_row)
            await cursor.execute(_DOCUMENTS, [list(ids)])
            rows = {row["id"]: row for row in await cursor.fetchall()}
        return [_document(rows[i]) for i in dict.fromkeys(ids) if i in rows]


async def _tune_hnsw(connection: AsyncConnection[Any], k: int) -> None:
    """Let an HNSW scan return ``k`` rows that survive the filters.

    By default the scan yields at most ``hnsw.ef_search`` (40) rows and stops,
    and those are filtered afterwards: ask for 60, or block a few of the
    nearest, and fewer come back than were asked for. ``strict_order``
    (pgvector 0.8) keeps scanning, in distance order, until the LIMIT is met.
    Both are transaction-local.
    """
    await connection.execute(_TUNE_HNSW, [str(max(k, 40))])
