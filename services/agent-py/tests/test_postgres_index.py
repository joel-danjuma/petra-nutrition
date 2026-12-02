"""PostgresEmbeddingIndex against a real database, as petra_agent_ro.

The embedder is the fake: this is about the database, not the model. See
tests/pg.py for what the database is and how to point the tests at one.
"""

from collections.abc import AsyncIterator
from dataclasses import dataclass

import asyncpg
import pytest

from fakes import FakeEmbedder
from petra_agent.adapters.postgres_index import PostgresEmbeddingIndex
from petra_agent.indexing import EmbeddingTextSpec, build_index
from petra_agent.ports import EmbeddingRow
from pg import agent_pool, fresh_database, needs_postgres, seed

SPEC = EmbeddingTextSpec()

pytestmark = needs_postgres


@dataclass
class Database:
    admin: asyncpg.Connection
    index: PostgresEmbeddingIndex


@pytest.fixture
async def db() -> AsyncIterator[Database]:
    async with fresh_database() as url:
        admin = await asyncpg.connect(url)
        pool = await agent_pool(url)
        try:
            yield Database(admin, PostgresEmbeddingIndex(pool))
        finally:
            await pool.close()
            await admin.close()


async def stored(admin: asyncpg.Connection) -> dict[str, tuple[str, str, int, object]]:
    rows = await admin.fetch(
        """SELECT recipe_id, model_id, content_hash, vector_dims(embedding) AS dims, updated_at
           FROM agent.recipe_embedding ORDER BY recipe_id"""
    )
    return {
        r["recipe_id"]: (r["model_id"], r["content_hash"], r["dims"], r["updated_at"]) for r in rows
    }


async def test_scan_pages_in_id_order_with_ordered_ingredients_and_steps(db: Database) -> None:
    await seed(db.admin, "b", "Pea risotto", ["arborio", "peas"], ["Toast the rice.", "Add stock."])
    await seed(db.admin, "a", "Plain rice", ["rice"])
    await seed(db.admin, "c", "Dal", ["lentils"])

    first = await db.index.scan(None, 2)
    rest = await db.index.scan(first[-1].document.id, 2)

    assert [e.document.id for e in first + rest] == ["a", "b", "c"]
    risotto = first[1].document
    assert risotto.ingredient_names == ("arborio", "peas")
    assert risotto.instructions == ("Toast the rice.", "Add stock.")
    assert all(e.stored is None for e in first + rest)
    assert [d.id for d in await db.index.documents(["c", "missing", "a"])] == ["a", "c"]


async def test_a_second_run_does_zero_work_and_leaves_every_row_untouched(db: Database) -> None:
    for i in range(5):
        await seed(db.admin, f"r{i}", f"Dish {i}", ["onion", "garlic"], ["Fry the onion."])
    embedder = FakeEmbedder(model_id="fake-minilm")

    first = await build_index(db.index, embedder, SPEC, page_size=2, batch_size=2)
    assert (first.embedded, first.written) == (5, 5)
    before = await stored(db.admin)
    assert {(m, d) for m, _, d, _ in before.values()} == {("fake-minilm", 384)}

    embedder.calls.clear()
    second = await build_index(db.index, embedder, SPEC, page_size=2, batch_size=2)

    assert (second.scanned, second.to_embed, second.embedded, second.written) == (5, 0, 0, 0)
    assert embedder.calls == []
    assert await stored(db.admin) == before


async def test_editing_one_ingredient_re_embeds_that_recipe_only(db: Database) -> None:
    await seed(db.admin, "keep", "Toast", ["bread"])
    await seed(db.admin, "edit", "Omelette", ["eggs"])
    embedder = FakeEmbedder()
    await build_index(db.index, embedder, SPEC)
    before = await stored(db.admin)

    await db.admin.execute(
        """UPDATE recipe_ingredients SET name = 'duck eggs' WHERE "recipeId" = 'edit'"""
    )
    report = await build_index(db.index, embedder, SPEC)
    after = await stored(db.admin)

    assert report.stale == {"changed": 1}
    assert after["keep"] == before["keep"]
    assert after["edit"][1] != before["edit"][1]


async def test_upsert_skips_current_rows_and_deleted_recipes(db: Database) -> None:
    await seed(db.admin, "here", "Soup", ["leek"])
    unit = tuple([1 / 384**0.5] * 384)
    rows = [EmbeddingRow("here", "h1", unit), EmbeddingRow("gone", "h1", unit)]

    assert await db.index.upsert("m", rows) == 1
    assert await db.index.upsert("m", rows) == 0
    assert await db.index.upsert("m2", rows) == 1

    await db.admin.execute("DELETE FROM recipes WHERE id = 'here'")
    assert await stored(db.admin) == {}
