"""``SeedRecipeSource`` over the agent views: every public recipe, for drafting eval queries.

Public only, because an eval case carries no owner: a private recipe could
never be retrieved for it. Ordered by id, so a seeded draft picks the same
recipes on every run against the same data.
"""

from typing import Any

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from petra_agent.evals.draft_retrieval import SeedRecipe, SeedRecipeSource

_PUBLIC_RECIPES = """
    SELECT d.id, d.title, d.cuisine, d.dietary_tags, d.ingredient_names
    FROM agent.recipe_document_v d
    JOIN agent.recipe_search_v v ON v.id = d.id
    WHERE v.is_public
    ORDER BY d.id
"""


class PgSeedRecipes(SeedRecipeSource):
    def __init__(self, pool: AsyncConnectionPool[AsyncConnection[Any]]) -> None:
        self._pool = pool

    async def public_recipes(self) -> list[SeedRecipe]:
        async with self._pool.connection() as connection:
            cursor = connection.cursor(row_factory=dict_row)
            await cursor.execute(_PUBLIC_RECIPES)
            rows = await cursor.fetchall()
        return [
            SeedRecipe(
                id=row["id"],
                title=row["title"],
                cuisine=row["cuisine"],
                tags=tuple(row["dietary_tags"] or ()),
                ingredients=tuple(row["ingredient_names"]),
            )
            for row in rows
        ]
