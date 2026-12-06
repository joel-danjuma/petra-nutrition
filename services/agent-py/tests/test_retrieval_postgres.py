"""The allergy property through the whole search, against the real query.

For any generated recipe set and allergy profile (with diets, a pantry and a
query alongside), RecipeRetrieval over PgRetriever returns no recipe whose
title or ingredients name a term the profile's allergies expand to, in any
case or plural. Diets may be relaxed when they leave nothing; allergies never
are, and this is where that is held to account.

Recipes are seeded and embedded (with the fake embedder's vectors, so the
semantic signal runs too) as the admin; the search runs as petra_agent_ro.
"""

import asyncio

import asyncpg
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from fakes import FakeEmbedder
from petra_agent.adapters.pg_retriever import PgRetriever
from petra_agent.retrieval import RecipeRetrieval, RetrievalRequest, RetrievedRecipe
from pg import OWNER, embed, needs_postgres, retriever_pool, seed
from recipe_strategies import GeneratedRecipe, Profile, allergen_in, profiles, recipe_sets

pytestmark = needs_postgres


async def _search(
    url: str, corpus: list[GeneratedRecipe], profile: Profile, owner: str | None
) -> list[RetrievedRecipe]:
    embedder = FakeEmbedder()
    admin = await asyncpg.connect(url)
    try:
        await admin.execute("DELETE FROM recipes")
        for index, recipe in enumerate(corpus):
            rid = f"r{index:02}"
            await seed(
                admin,
                rid,
                recipe.title,
                recipe.ingredients,
                rating=recipe.rating,
                is_public=recipe.is_public,
                created_by_id=None if recipe.is_public else OWNER,
            )
            text = " ".join([recipe.title, *recipe.ingredients])
            await embed(admin, rid, embedder.vector(text), model=embedder.model_id)
    finally:
        await admin.close()

    async with retriever_pool(url) as pool:
        return await RecipeRetrieval(PgRetriever(pool), embedder).search(
            RetrievalRequest(
                query=profile.query,
                pantry=profile.pantry,
                allergies=profile.allergies,
                diets=profile.diets,
                limit=50,
                owner_id=owner,
            )
        )


@settings(
    max_examples=100,
    deadline=None,
    database=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(corpus=recipe_sets, profile=profiles, owner=st.sampled_from([None, OWNER]))
def test_no_returned_recipe_contains_an_expanded_allergen_term(
    database_url: str, corpus: list[GeneratedRecipe], profile: Profile, owner: str | None
) -> None:
    found = asyncio.run(_search(database_url, corpus, profile, owner))

    for hit in found:
        recipe = corpus[int(hit.id[1:])]
        assert recipe.is_public or owner == OWNER
        assert allergen_in(profile.allergies, recipe.title, recipe.ingredients) is None


def test_the_property_can_fail(database_url: str) -> None:
    """The same check, on a search that ignores allergies, catches what it should."""
    corpus = [GeneratedRecipe("Satay", ("Peanut butter", "rice"), is_public=True, rating=0)]
    profile = Profile(allergies=(), diets=(), pantry=("rice",), query=None)

    [hit] = asyncio.run(_search(database_url, corpus, profile, None))

    assert allergen_in(("peanut",), corpus[0].title, corpus[0].ingredients) is not None
    assert hit.id == "r00"
