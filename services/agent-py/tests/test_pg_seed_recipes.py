"""PgSeedRecipes against a real database, as petra_agent_ro."""

import asyncpg

from petra_agent.adapters.pg_seed_recipes import PgSeedRecipes
from petra_agent.evals.draft_retrieval import SeedRecipe
from pg import add_user, fresh_database, needs_postgres, retriever_pool, seed

pytestmark = needs_postgres


async def test_reads_every_public_recipe_in_id_order_with_its_ingredients() -> None:
    async with fresh_database() as url, retriever_pool(url) as pool:
        admin = await asyncpg.connect(url)
        try:
            await add_user(admin, "u1")
            await seed(admin, "b", "Dal", ["red lentils", "ghee"], cuisine="Indian")
            await seed(admin, "a", "Toast", ["bread"])
            await seed(admin, "c", "Mine", ["eggs"], is_public=False, created_by_id="u1")
            await admin.execute(
                """UPDATE recipes SET "dietaryTags" = '{vegetarian}' WHERE id = 'b'"""
            )
        finally:
            await admin.close()

        recipes = await PgSeedRecipes(pool).public_recipes()

    assert recipes == [
        SeedRecipe("a", "Toast", None, (), ("bread",)),
        SeedRecipe("b", "Dal", "Indian", ("vegetarian",), ("red lentils", "ghee")),
    ]
