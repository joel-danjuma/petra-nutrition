"""A real database for adapter tests: every API migration applied, read as petra_agent_ro.

Migrations come straight from services/api/prisma/migrations, so tests run
the same SQL `prisma migrate deploy` does. Rows are seeded as the admin; code
under test gets a pool whose connections `SET ROLE petra_agent_ro`, and so
holds only that role's grants.

Needs a disposable Postgres with pgvector, as a superuser:

    PETRA_TEST_POSTGRES_URL=postgresql://postgres:postgres@localhost:5432/postgres

Every such test is marked ``integration``. Without the URL they skip, unless
PETRA_REQUIRE_POSTGRES=1, as CI sets it: there a missing database fails the
run instead of passing it with nothing tested.
"""

import asyncio
import math
import os
import uuid
from collections.abc import AsyncIterator, Iterator, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import asyncpg
import pytest
from asyncpg.pool import PoolConnectionProxy
from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool

ADMIN_URL = os.environ.get("PETRA_TEST_POSTGRES_URL")
REQUIRED = os.environ.get("PETRA_REQUIRE_POSTGRES") == "1"
MIGRATIONS = Path(__file__).resolve().parents[2] / "api" / "prisma" / "migrations"

needs_postgres = [
    pytest.mark.integration,
    pytest.mark.skipif(
        ADMIN_URL is None and not REQUIRED,
        reason="set PETRA_TEST_POSTGRES_URL to a disposable pgvector Postgres",
    ),
]


async def _migrate(connection: asyncpg.Connection) -> None:
    for migration in sorted(MIGRATIONS.glob("*/migration.sql")):
        await connection.execute(migration.read_text())


@asynccontextmanager
async def fresh_database() -> AsyncIterator[str]:
    """A new, migrated database for the duration; yields its URL."""
    assert ADMIN_URL is not None, "PETRA_REQUIRE_POSTGRES=1 but PETRA_TEST_POSTGRES_URL is unset"
    name = f"petra_test_{uuid.uuid4().hex[:12]}"
    server = await asyncpg.connect(ADMIN_URL)
    await server.execute(f'CREATE DATABASE "{name}"')
    url = ADMIN_URL.rsplit("/", 1)[0] + f"/{name}"
    try:
        admin = await asyncpg.connect(url)
        try:
            await _migrate(admin)
        finally:
            await admin.close()
        yield url
    finally:
        await server.execute(f'DROP DATABASE "{name}" WITH (FORCE)')
        await server.close()


async def agent_pool(url: str, *settings: str) -> asyncpg.Pool:
    """A pool as petra_agent_ro, with any extra session ``settings`` (``SET …``) applied."""

    async def as_agent(connection: "PoolConnectionProxy[asyncpg.Record]", /) -> None:
        # On every acquire, not just on connect, so a pool reset can't undo it.
        await connection.execute("SET ROLE petra_agent_ro")
        for statement in settings:
            await connection.execute(statement)

    return await asyncpg.create_pool(url, min_size=1, max_size=2, setup=as_agent)


@asynccontextmanager
async def retriever_pool(url: str, *settings: str) -> AsyncIterator[AsyncConnectionPool[Any]]:
    """A psycopg pool as petra_agent_ro, configured as the app's, plus ``settings`` (``SET …``)."""

    async def as_agent(connection: AsyncConnection[Any]) -> None:
        await connection.execute("SET ROLE petra_agent_ro")
        for statement in settings:
            await connection.execute(statement)

    pool: AsyncConnectionPool[Any] = AsyncConnectionPool(
        url, min_size=1, max_size=2, open=False, configure=as_agent, kwargs={"autocommit": True}
    )
    await pool.open(wait=True, timeout=10)
    try:
        yield pool
    finally:
        await pool.close()


async def add_user(admin: asyncpg.Connection, user_id: str) -> None:
    await admin.execute(
        """INSERT INTO users (id, email, "firstName", "lastName", "passwordHash", "updatedAt")
           VALUES ($1, $1 || '@example.test', 'Test', 'User', 'x', now())""",
        user_id,
    )


async def seed(
    admin: asyncpg.Connection,
    rid: str,
    title: str,
    ingredient_names: Sequence[str],
    steps: Sequence[str] = (),
    *,
    cuisine: str | None = None,
    rating: float = 0.0,
    is_public: bool = True,
    created_by_id: str | None = None,
) -> None:
    await admin.execute(
        """
        INSERT INTO recipes (id, title, servings, "prepTime", "cookTime", "totalTime",
                             difficulty, cuisine, rating, "isPublic", "createdById",
                             "updatedAt")
        VALUES ($1, $2, 2, 5, 10, 15, 'EASY', $3, $4, $5, $6, now())
        """,
        rid,
        title,
        cuisine,
        rating,
        is_public,
        created_by_id,
    )
    # Inserted in reverse, so ordering in the views is what puts them right.
    for order, name in reversed(list(enumerate(ingredient_names))):
        await admin.execute(
            """INSERT INTO recipe_ingredients (id, "recipeId", name, amount, unit, "order")
               VALUES ($1, $2, $3, 1, '', $4)""",
            f"{rid}-i{order}",
            rid,
            name,
            order,
        )
    for step, text in reversed(list(enumerate(steps, start=1))):
        await admin.execute(
            """INSERT INTO recipe_instructions (id, "recipeId", step, instruction)
               VALUES ($1, $2, $3, $4)""",
            f"{rid}-s{step}",
            rid,
            step,
            text,
        )


def direction(angle: float) -> tuple[float, ...]:
    """A unit vector at ``angle`` radians from the first axis, toward the second.

    Cosine distance from ``direction(0)`` is ``1 - cos(angle)``, so the angle
    fixes a recipe's semantic rank exactly.
    """
    return (math.cos(angle), math.sin(angle), *([0.0] * 382))


async def embed(
    admin: asyncpg.Connection, rid: str, vector: Sequence[float], model: str = "test-model"
) -> None:
    literal = "[" + ",".join(repr(float(x)) for x in vector) + "]"
    await admin.execute(
        """INSERT INTO agent.recipe_embedding (recipe_id, model_id, content_hash, embedding)
           VALUES ($1, $2, 'h', $3::vector)""",
        rid,
        model,
        literal,
    )


# The user that owns generated private recipes; present in every database_url.
OWNER = "u1"


def module_database() -> Iterator[str]:
    """One migrated database for a module's generated examples; each clears the recipes first.

    The body of conftest's ``database_url`` fixture.

    Hypothesis drives these tests synchronously, so this owns an event loop of
    its own, and each example runs its async body in a fresh one.
    """
    loop = asyncio.new_event_loop()
    database = fresh_database()
    try:
        url = loop.run_until_complete(database.__aenter__())
        try:
            loop.run_until_complete(_add_owner(url))
            yield url
        finally:
            loop.run_until_complete(database.__aexit__(None, None, None))
    finally:
        loop.close()


async def _add_owner(url: str) -> None:
    admin = await asyncpg.connect(url)
    try:
        await add_user(admin, OWNER)
    finally:
        await admin.close()
