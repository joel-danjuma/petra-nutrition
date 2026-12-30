"""PgRetriever (queries/hybrid.sql over psycopg) against a real database, as petra_agent_ro.

Example tests pin each signal, the exclusions, hydration and the fusion
arithmetic. The property tests at the end generate corpora and check two
things: nothing returned is blocked or invisible, and the SQL agrees with
FakeRecipeStore, the readable reference, recipe for recipe and rank for rank.
The allergy property through the whole search, profile to response, is in
test_retrieval_postgres.py.
"""

import asyncio
import math
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass

import asyncpg
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from fakes import FakeRecipeStore, StoredEmbedding, StoredRecipe, ingredients
from petra_agent.adapters.pg_retriever import PgRetriever
from petra_agent.food_terms import blocked_spellings, pantry_term_sets
from petra_agent.ports import CandidateFilter, FusedCandidate, HybridQuery, HydratedRecipe
from pg import (
    OWNER,
    add_user,
    direction,
    embed,
    fresh_database,
    needs_postgres,
    retriever_pool,
    seed,
)

pytestmark = needs_postgres

OPEN = CandidateFilter(owner_id=None, blocked_terms=frozenset())
NEAR = direction(0.0)


def blocking(*terms: str, owner: str | None = None) -> CandidateFilter:
    return CandidateFilter(owner_id=owner, blocked_terms=frozenset(terms))


def query(
    where: CandidateFilter = OPEN,
    *,
    pantry: tuple[tuple[str, ...], ...] = (),
    text: str | None = None,
    vector: tuple[float, ...] | None = None,
    model: str = "test-model",
    per_signal: int = 60,
    limit: int = 18,
) -> HybridQuery:
    return HybridQuery(
        where=where,
        pantry_terms=pantry,
        text=text,
        vector=vector,
        model=None if vector is None else model,
        per_signal=per_signal,
        limit=limit,
    )


@dataclass
class Database:
    url: str
    admin: asyncpg.Connection
    search: PgRetriever


@pytest.fixture
async def db() -> AsyncIterator[Database]:
    async with fresh_database() as url, retriever_pool(url) as pool:
        admin = await asyncpg.connect(url)
        try:
            yield Database(url, admin, PgRetriever(pool))
        finally:
            await admin.close()


def ids(hits: list[FusedCandidate]) -> list[str]:
    return [h.id for h in hits]


def ranks(hits: list[FusedCandidate]) -> list[tuple[str, int | None, int | None, int | None]]:
    """Each hit as (id, pantry rank, lexical rank, semantic rank)."""
    return [(h.id, h.pantry_rank, h.lexical_rank, h.semantic_rank) for h in hits]


# ---------------------------------------------------------------- fusion


async def test_scores_are_the_sum_of_one_over_sixty_plus_each_rank(db: Database) -> None:
    # Pantry coverage: curry 1/2, salad 1/4. Semantic distance: salad, cake, curry.
    await seed(db.admin, "curry", "Chickpea curry", ["chickpeas", "coconut milk"])
    await seed(db.admin, "salad", "Chickpea salad", ["chickpeas", "cucumber", "tomato", "feta"])
    await seed(db.admin, "cake", "Lemon cake", ["lemons", "flour"])
    await embed(db.admin, "salad", direction(0.1))
    await embed(db.admin, "cake", direction(0.5))
    await embed(db.admin, "curry", direction(1.0))

    hits = await db.search.retrieve(query(pantry=(("chickpeas",),), vector=NEAR))

    assert ranks(hits) == [("salad", 2, None, 1), ("curry", 1, None, 3), ("cake", None, None, 2)]
    assert [h.score for h in hits] == pytest.approx([1 / 62 + 1 / 61, 1 / 61 + 1 / 63, 1 / 62])
    assert hits[0].reasons == ("pantry", "semantic")


async def test_equal_scores_are_ordered_by_id(db: Database) -> None:
    # Pantry ties on coverage and rating, so id puts a first; semantic puts b first.
    await seed(db.admin, "b", "Bean stew", ["beans"])
    await seed(db.admin, "a", "Bean chilli", ["beans"])
    await embed(db.admin, "b", direction(0.1))
    await embed(db.admin, "a", direction(0.2))

    hits = await db.search.retrieve(query(pantry=(("beans",),), vector=NEAR))

    assert [(h.id, h.pantry_rank, h.semantic_rank) for h in hits] == [("a", 1, 2), ("b", 2, 1)]
    assert hits[0].score == hits[1].score


async def test_each_signal_contributes_at_most_per_signal_and_limit_cuts_the_fusion(
    db: Database,
) -> None:
    for i in range(5):
        await seed(db.admin, f"r{i}", f"Rice dish {i}", ["rice"], rating=i)

    hits = await db.search.retrieve(query(pantry=(("rice",),), per_signal=3, limit=2))

    # Coverage ties at 1.0, so rating breaks it: r4, r3, r2 make the cut.
    assert [(h.id, h.pantry_rank) for h in hits] == [("r4", 1), ("r3", 2)]
    wider = await db.search.retrieve(query(pantry=(("rice",),), per_signal=3, limit=10))
    assert ids(wider) == ["r4", "r3", "r2"]


async def test_documents_reads_the_method_in_the_order_asked(db: Database) -> None:
    await seed(db.admin, "a", "Bean stew", ["beans"], ["Soak the beans.", "Simmer them."])
    await seed(db.admin, "b", "Rice", ["rice"], ["Boil the rice."], cuisine="Thai")

    got = await db.search.documents(["b", "gone", "a", "b"])

    assert [d.id for d in got] == ["b", "a"]
    assert (got[0].cuisine, got[0].ingredient_names) == ("Thai", ("rice",))
    assert [step.split(".")[0] for step in got[1].instructions] == ["Soak the beans", "Simmer them"]


async def test_no_signal_means_no_query(db: Database) -> None:
    assert await db.search.retrieve(query(pantry=(("",),), text=" a ")) == []


# ---------------------------------------------------------------- exclusions


async def test_exclusions_apply_before_ranking_in_every_signal(db: Database) -> None:
    # The satay is the best hit on every signal; the noodles are second.
    await seed(db.admin, "satay", "Satay noodles", ["peanut butter", "noodles"], rating=5)
    await seed(db.admin, "plain", "Sesame-free noodles", ["noodles", "spring onion", "ginger"])
    await embed(db.admin, "satay", direction(0.0))
    await embed(db.admin, "plain", direction(0.3))
    pantry = (("noodles",),)

    unfiltered = await db.search.retrieve(query(pantry=pantry, text="noodles", vector=NEAR))
    filtered = await db.search.retrieve(
        query(blocking("peanut"), pantry=pantry, text="noodles", vector=NEAR)
    )

    assert ids(unfiltered) == ["satay", "plain"]
    # Not merely removed afterwards: the noodles move up to first in each signal.
    assert ranks(filtered) == [("plain", 1, 1, 1)]
    assert filtered[0].score == pytest.approx(3 / 61)


async def test_allergen_and_diet_terms_block_by_title_or_any_ingredient(db: Database) -> None:
    await seed(db.admin, "prawn", "Prawn crackers", ["tapioca starch"])
    await seed(db.admin, "chicken", "Weeknight noodles", ["noodles", "Chicken thighs"])
    await seed(db.admin, "veg", "Vegetable noodles", ["noodles", "pak choi"])
    # A shellfish allergy and a vegetarian diet, expanded upstream.
    where = blocking("prawn", "prawns", "shrimp", "chicken", "beef")

    hits = await db.search.retrieve(
        query(where, pantry=(("noodles",), ("tapioca", "starch")), text="noodles")
    )

    assert ids(hits) == ["veg"]


async def test_blocked_terms_are_whole_words_and_never_regex(db: Database) -> None:
    await seed(db.admin, "squash", "Butternut squash soup", ["butternut squash"])
    await seed(db.admin, "pesto", "Pesto", ["basil", "pine nut"])
    await seed(db.admin, "literal", "Salt|pepper crisps", ["potatoes"])
    await seed(db.admin, "salted", "Salt baked potatoes", ["potatoes", "salt"])
    pantry = (("squash",), ("basil",), ("potatoes",))

    hits = await db.search.retrieve(query(blocking("nut", "salt|pepper"), pantry=pantry))

    # "salt|pepper" blocks only the recipe that literally says it.
    assert sorted(ids(hits)) == ["salted", "squash"]


async def test_private_recipes_are_visible_to_their_owner_only(db: Database) -> None:
    await add_user(db.admin, "u1")
    await seed(db.admin, "mine", "My tacos", ["tortillas"], is_public=False, created_by_id="u1")
    await seed(db.admin, "public", "Tacos", ["tortillas"])
    pantry = (("tortillas",),)

    assert ids(await db.search.retrieve(query(pantry=pantry))) == ["public"]
    mine = await db.search.retrieve(query(blocking(owner="u1"), pantry=pantry))
    assert sorted(ids(mine)) == ["mine", "public"]


# ---------------------------------------------------------------- signals


async def test_pantry_covers_an_ingredient_only_when_every_term_of_an_item_matches(
    db: Database,
) -> None:
    await seed(db.admin, "sesame", "Sesame greens", ["sesame oil", "greens"])
    await seed(db.admin, "olive", "Garlic bread", ["olive oil", "bread"])

    hits = await db.search.retrieve(query(pantry=(("olive", "oil"),)))

    assert ids(hits) == ["olive"]


# As many items as the pantry that took production past its statement timeout.
FULL_PANTRY = (
    "Basmati Rice", "Black Pepper", "Broccoli", "Bulgur Wheat", "Carrots", "Chicken Thighs",
    "Chickpeas", "Chopped Tomatoes", "Cilantro", "Cumin", "Double Cream", "Eggs", "Feta Cheese",
    "Garlic Cloves", "Greek Yogurt", "Ground Coriander", "Lemons", "Olive Oil", "Oregano",
    "Paprika", "Plain Flour", "Red Onions", "Salmon Fillets", "Salted Butter", "Sea Salt",
    "Spinach", "Tahini Paste", "Whole Milk",
)  # fmt: skip


async def test_a_full_pantry_over_a_real_sized_library_stays_well_inside_the_timeout(
    db: Database,
) -> None:
    # 799 recipes of ten lines each, most lines worded differently, as scraped ones are.
    await db.admin.execute(
        """
        INSERT INTO recipes (id, title, servings, "prepTime", "cookTime", "totalTime",
                             difficulty, "isPublic", "updatedAt")
        SELECT 'r' || n, 'Dish ' || n, 2, 5, 10, 15, 'EASY', true, now()
        FROM generate_series(1, 799) n
        """
    )
    await db.admin.execute(
        """
        INSERT INTO recipe_ingredients (id, "recipeId", name, amount, unit, "order")
        SELECT 'r' || n || '-' || k, 'r' || n,
               lower(($1::text[])[1 + (n * 5 + k * 3) % cardinality($1::text[])])
                 || ', prepared way ' || (n * k) % 97,
               1, '', k
        FROM generate_series(1, 799) n, generate_series(1, 10) k
        """,
        list(FULL_PANTRY),
    )
    await db.admin.execute("ANALYZE")
    asked = query(
        CandidateFilter(None, blocked_spellings(("Shellfish",), ("Gluten-free",))),
        pantry=pantry_term_sets(FULL_PANTRY),
        text="Mediterranean Middle Eastern British",
        limit=20,
    )

    # Production allows ten seconds.
    async with retriever_pool(db.url, "SET statement_timeout = 3000") as pool:
        hits = await PgRetriever(pool).retrieve(asked)

    assert len(hits) == 20
    assert {h.pantry_rank for h in hits} == set(range(1, 21))


async def test_lexical_matches_titles_and_ingredients_through_trigrams(db: Database) -> None:
    await seed(db.admin, "curry", "Chickpea curry", ["chickpeas"])
    await seed(db.admin, "eggs", "Baked eggs", ["eggs", "harissa"])
    await seed(db.admin, "cake", "Lemon cake", ["lemons"])

    typo = await db.search.retrieve(query(text="chikpea curry"))
    by_ingredient = await db.search.retrieve(query(text="harissa"))

    assert ids(typo) == ["curry"]
    assert [(h.id, h.reasons) for h in by_ingredient] == [("eggs", ("lexical",))]


async def test_semantic_reads_only_vectors_from_the_asked_model(db: Database) -> None:
    await seed(db.admin, "a", "Soup", ["leeks"])
    await seed(db.admin, "b", "Stew", ["beef"])
    await embed(db.admin, "a", direction(0.0), model="old-model")
    await embed(db.admin, "b", direction(1.0), model="test-model")

    hits = await db.search.retrieve(query(vector=NEAR))

    assert [(h.id, h.semantic_rank) for h in hits] == [("b", 1)]


async def test_hnsw_returns_per_signal_rows_past_ef_search_and_blocked_neighbours(
    db: Database,
) -> None:
    # 100 embedded recipes; the 15 nearest are blocked. With sequential scans
    # and sorts off, the planner can only answer through the HNSW index, in
    # distance order: untuned, that yields its default 40, less the 15 blocked.
    for i in range(100):
        name = "walnut" if i < 15 else "lentil"
        await seed(db.admin, f"r{i:03}", f"Dish {i}", [name])
        await embed(db.admin, f"r{i:03}", direction(i * 0.01))
    async with retriever_pool(db.url, "SET enable_seqscan = off", "SET enable_sort = off") as pool:
        hits = await PgRetriever(pool).retrieve(
            query(blocking("walnut"), vector=NEAR, per_signal=60, limit=100)
        )

    assert [(h.id, h.semantic_rank) for h in hits] == [(f"r{i:03}", i - 14) for i in range(15, 75)]


async def test_recipes_come_back_hydrated_with_ingredients_in_recipe_order(
    db: Database,
) -> None:
    await seed(
        db.admin, "dal", "Tarka dal", ["red lentils", "ghee", "cumin seeds"], cuisine="Indian"
    )
    await db.admin.execute(
        """UPDATE recipes SET "dietaryTags" = '{vegetarian}', "imageUrl" = 'x.jpg'
           WHERE id = 'dal'"""
    )

    [hit] = await db.search.retrieve(query(pantry=(("lentils",),)))

    assert hit.recipe == HydratedRecipe(
        id="dal",
        title="Tarka dal",
        image_url="x.jpg",
        cuisine="Indian",
        total_time=15,
        servings=2,
        dietary_tags=("vegetarian",),
        ingredients=("red lentils", "ghee", "cumin seeds"),
    )


# ---------------------------------------------------------------- properties

# Words chosen to collide: substrings of each other, case variants, and terms
# that mean something as regex. A recipe is built from these, and so is
# everything asked of it.
WORDS = ["nut", "Nuts", "butternut", "pine nut", "peanut", "salt", "salt|pepper", "a.b", "axb"]
TERMS = ["nut", "nuts", "peanut", "salt", "salt|pepper", "a.b", "pine", "butternut", "squash"]


@dataclass(frozen=True)
class GeneratedRecipe:
    title: tuple[str, ...]
    ingredients: tuple[str, ...]
    is_public: bool
    rating: int
    embedded: bool


recipes = st.builds(
    GeneratedRecipe,
    title=st.lists(st.sampled_from(WORDS), min_size=1, max_size=2).map(tuple),
    ingredients=st.lists(
        st.lists(st.sampled_from([*WORDS, "squash", "oil"]), min_size=1, max_size=2).map(" ".join),
        min_size=1,
        max_size=3,
    ).map(tuple),
    is_public=st.booleans(),
    rating=st.integers(0, 2),
    embedded=st.booleans(),
)
corpora = st.lists(recipes, min_size=1, max_size=6)
filters = st.builds(
    CandidateFilter,
    owner_id=st.sampled_from([None, OWNER]),
    blocked_terms=st.frozensets(st.sampled_from(TERMS), max_size=3),
)
pantries = st.lists(
    st.lists(st.sampled_from(TERMS), min_size=1, max_size=2).map(tuple), max_size=3
).map(tuple)
vectors = st.sampled_from([None, direction(0.0), direction(math.pi / 2)])


def _rid(index: int) -> str:
    # Zero-padded, so id order is insertion order and both stores break ties alike.
    return f"r{index:02}"


def _mentions(term: str, text: str) -> bool:
    return re.search(rf"\b{re.escape(term)}\b", text, re.IGNORECASE) is not None


async def _search_both(
    url: str, corpus: list[GeneratedRecipe], asked: HybridQuery
) -> tuple[list[FusedCandidate], list[FusedCandidate]]:
    fake = FakeRecipeStore()
    admin = await asyncpg.connect(url)
    try:
        await admin.execute("DELETE FROM recipes")
        for index, recipe in enumerate(corpus):
            rid, title = _rid(index), " ".join(recipe.title)
            owner = None if recipe.is_public else OWNER
            await seed(
                admin,
                rid,
                title,
                recipe.ingredients,
                rating=recipe.rating,
                is_public=recipe.is_public,
                created_by_id=owner,
            )
            # Distinct angles, so no two recipes tie on distance.
            vector = direction(0.1 + index * 0.2)
            stored = StoredRecipe(
                rid,
                title,
                ingredients(*recipe.ingredients),
                is_public=recipe.is_public,
                created_by_id=owner,
                rating=recipe.rating,
            )
            fake.recipes.append(stored)
            if recipe.embedded:
                await embed(admin, rid, vector)
                fake.embed(rid, StoredEmbedding("test-model", "h", vector))
    finally:
        await admin.close()

    async with retriever_pool(url) as pool:
        sql = await PgRetriever(pool).retrieve(asked)
    return sql, await fake.retrieve(asked)


PROPERTY_SETTINGS = settings(
    max_examples=60,
    deadline=None,
    database=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)


@PROPERTY_SETTINGS
@given(
    corpus=corpora,
    where=filters,
    pantry=pantries,
    text=st.sampled_from([None, "nut", "salt", "squash", "pine nut"]),
    vector=vectors,
)
def test_nothing_returned_is_blocked_or_invisible(
    database_url: str,
    corpus: list[GeneratedRecipe],
    where: CandidateFilter,
    pantry: tuple[tuple[str, ...], ...],
    text: str | None,
    vector: tuple[float, ...] | None,
) -> None:
    asked = query(where, pantry=pantry, text=text, vector=vector, limit=50)
    sql, _ = asyncio.run(_search_both(database_url, corpus, asked))

    for hit in sql:
        recipe = corpus[int(hit.id[1:])]
        assert recipe.is_public or where.owner_id == OWNER
        for term in where.blocked_terms:
            for text_ in (" ".join(recipe.title), *recipe.ingredients):
                assert not _mentions(term, text_), (hit.id, term, text_)


@PROPERTY_SETTINGS
@given(corpus=corpora, where=filters, pantry=pantries, vector=vectors)
def test_the_sql_agrees_with_the_reference_store(
    database_url: str,
    corpus: list[GeneratedRecipe],
    where: CandidateFilter,
    pantry: tuple[tuple[str, ...], ...],
    vector: tuple[float, ...] | None,
) -> None:
    # Lexical is left out: the fake scores word overlap, not trigrams.
    asked = query(where, pantry=pantry, vector=vector, limit=50)
    sql, reference = asyncio.run(_search_both(database_url, corpus, asked))

    assert [(h.id, h.pantry_rank, h.semantic_rank) for h in sql] == [
        (h.id, h.pantry_rank, h.semantic_rank) for h in reference
    ]
    assert [h.score for h in sql] == pytest.approx([h.score for h in reference])
