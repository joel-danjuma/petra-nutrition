"""``EmbeddingIndex`` over the ``agent`` schema, with nothing more than petra_agent_ro's grants.

Reads go through ``agent.recipe_document_v``, never ``public``. Vectors travel
as pgvector's text form (``[0.1,0.2,...]``) and are cast in SQL, so no codec
needs registering on the pool and the numbers never reach the query string.
"""

from collections.abc import Sequence

import asyncpg

from petra_agent.ports import (
    EmbeddingIndex,
    EmbeddingRow,
    IndexedState,
    IndexEntry,
    RecipeDocument,
)

_COLUMNS = """
    d.id, d.title, d.description, d.cuisine, d.dietary_tags,
    d.ingredient_names, d.instructions, e.model_id, e.content_hash
"""

# Two statements rather than one with `$1 IS NULL OR d.id > $1`: a prepared
# statement can settle on a generic plan, and that predicate would stop it
# from being a range scan over the primary key.
_FIRST_PAGE = f"""
    SELECT {_COLUMNS}
    FROM agent.recipe_document_v d
    LEFT JOIN agent.recipe_embedding e ON e.recipe_id = d.id AND e.model_id = $1
    ORDER BY d.id
    LIMIT $2
"""

_NEXT_PAGE = f"""
    SELECT {_COLUMNS}
    FROM agent.recipe_document_v d
    LEFT JOIN agent.recipe_embedding e ON e.recipe_id = d.id AND e.model_id = $1
    WHERE d.id > $2
    ORDER BY d.id
    LIMIT $3
"""

_DOCUMENTS = """
    SELECT d.id, d.title, d.description, d.cuisine, d.dietary_tags,
           d.ingredient_names, d.instructions, NULL AS model_id, NULL AS content_hash
    FROM agent.recipe_document_v d
    WHERE d.id = ANY($1::text[])
    ORDER BY d.id
"""

_COVERAGE = """
    SELECT count(e.recipe_id) AS embedded, count(*) AS recipes
    FROM agent.recipe_document_v d
    LEFT JOIN agent.recipe_embedding e ON e.recipe_id = d.id AND e.model_id = $1
"""

# The join drops rows for recipes deleted since the scan, which would otherwise
# fail the batch on the foreign key. The WHERE on the conflict leaves a current
# row untouched — no new tuple, no updated_at bump — so two indexers racing,
# or a retried batch, write nothing twice. RETURNING counts what changed.
_UPSERT = """
    INSERT INTO agent.recipe_embedding AS e (recipe_id, model_id, content_hash, embedding)
    SELECT u.recipe_id, $1, u.content_hash, u.embedding::vector
    FROM unnest($2::text[], $3::text[], $4::text[]) AS u(recipe_id, content_hash, embedding)
    JOIN agent.recipe_search_v v ON v.id = u.recipe_id
    ON CONFLICT (recipe_id, model_id) DO UPDATE
    SET content_hash = EXCLUDED.content_hash,
        embedding = EXCLUDED.embedding,
        updated_at = now()
    WHERE e.content_hash IS DISTINCT FROM EXCLUDED.content_hash
    RETURNING e.recipe_id
"""


def _entry(row: asyncpg.Record) -> IndexEntry:
    document = RecipeDocument(
        id=row["id"],
        title=row["title"],
        description=row["description"],
        cuisine=row["cuisine"],
        tags=tuple(row["dietary_tags"] or ()),
        ingredient_names=tuple(row["ingredient_names"]),
        instructions=tuple(row["instructions"]),
    )
    stored = (
        None
        if row["model_id"] is None
        else IndexedState(model_id=row["model_id"], content_hash=row["content_hash"])
    )
    return IndexEntry(document=document, stored=stored)


def vector_literal(vector: Sequence[float]) -> str:
    # repr is the shortest string that round-trips the float exactly.
    return "[" + ",".join(repr(float(x)) for x in vector) + "]"


class PostgresEmbeddingIndex(EmbeddingIndex):
    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    async def documents(self, ids: Sequence[str]) -> list[RecipeDocument]:
        rows = await self._pool.fetch(_DOCUMENTS, list(ids))
        return [_entry(row).document for row in rows]

    async def scan(self, model_id: str, after: str | None, limit: int) -> list[IndexEntry]:
        rows = (
            await self._pool.fetch(_FIRST_PAGE, model_id, limit)
            if after is None
            else await self._pool.fetch(_NEXT_PAGE, model_id, after, limit)
        )
        return [_entry(row) for row in rows]

    async def coverage(self, model_id: str) -> tuple[int, int]:
        row = await self._pool.fetchrow(_COVERAGE, model_id)
        if row is None:
            raise RuntimeError("the coverage aggregate returned no row")
        return row["embedded"], row["recipes"]

    async def upsert(self, model_id: str, rows: Sequence[EmbeddingRow]) -> int:
        if not rows:
            return 0
        changed = await self._pool.fetch(
            _UPSERT,
            model_id,
            [r.recipe_id for r in rows],
            [r.content_hash for r in rows],
            [vector_literal(r.vector) for r in rows],
        )
        return len(changed)
