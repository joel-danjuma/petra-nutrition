"""RecipeRetrieval and POST /v1/recipes/retrieve, over the fake store and the fake embedder.

The same allergy property runs against the real query in
test_retrieval_postgres.py.
"""

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from fakes import FakeEmbedder, FakeRecipeStore, StoredEmbedding, StoredRecipe, ingredients
from harness import AUTHED, app_with, serve
from petra_agent.food_terms import allergen_spellings
from petra_agent.retrieval import RecipeRetrieval, RetrievalRequest
from recipe_strategies import GeneratedRecipe, Profile, allergen_in, profiles, recipe_sets


def store_of(*recipes: StoredRecipe, embedder: FakeEmbedder | None = None) -> FakeRecipeStore:
    store = FakeRecipeStore(list(recipes))
    if embedder is not None:
        for r in recipes:
            text = " ".join([r.title, *(i.name for i in r.ingredients)])
            store.embed(r.id, StoredEmbedding(embedder.model_id, "h", tuple(embedder.vector(text))))
    return store


# ---------------------------------------------------------------- what is asked


async def test_allergies_and_diets_are_blocked_in_every_spelling() -> None:
    store = store_of()

    await RecipeRetrieval(store).search(
        RetrievalRequest(pantry=("rice",), allergies=("peanut",), diets=("vegetarian",))
    )

    asked = store.queries[0]
    assert {"peanut", "peanuts", "walnuts", "chicken", "chickens", "anchovies"} <= (
        asked.where.blocked_terms
    )
    assert asked.pantry_terms == (("rice",), ("rices",))


async def test_the_query_is_embedded_with_the_embedders_model() -> None:
    embedder = FakeEmbedder(model_id="mini")
    store = store_of()

    await RecipeRetrieval(store, embedder).search(RetrievalRequest(query="dal"))

    assert embedder.calls == [["dal"]]
    assert store.queries[0].model == "mini"
    assert store.queries[0].vector == tuple(embedder.vector("dal"))


@pytest.mark.parametrize("embedder", [None, FakeEmbedder()])
async def test_without_a_working_embedder_the_search_runs_without_vectors(
    embedder: FakeEmbedder | None,
) -> None:
    if embedder is not None:
        embedder.fail = RuntimeError("model gone")
    store = store_of(StoredRecipe("dal", "Dal", ingredients("lentils")))

    found = await RecipeRetrieval(store, embedder).search(RetrievalRequest(query="dal"))

    assert store.queries[0].vector is None
    assert [(r.id, r.reasons) for r in found] == [("dal", ("lexical",))]


# ---------------------------------------------------------------- relaxing


async def test_a_diet_that_leaves_nothing_is_relaxed_but_allergies_never_are() -> None:
    store = store_of(
        StoredRecipe("chicken", "Chicken rice", ingredients("chicken", "rice")),
        StoredRecipe("satay", "Satay rice", ingredients("peanuts", "rice")),
    )
    request = RetrievalRequest(pantry=("rice",), allergies=("peanut",), diets=("vegetarian",))

    found = await RecipeRetrieval(store).search(request)

    assert [r.id for r in found] == ["chicken"]
    strict, relaxed = store.queries
    assert "chicken" in strict.where.blocked_terms
    assert relaxed.where.blocked_terms == allergen_spellings(["peanut"])


async def test_when_only_allergens_remain_the_answer_is_empty() -> None:
    store = store_of(StoredRecipe("satay", "Satay rice", ingredients("peanuts", "rice")))
    request = RetrievalRequest(pantry=("rice",), allergies=("peanut",), diets=("vegan",))

    assert await RecipeRetrieval(store).search(request) == []
    assert all("peanuts" in q.where.blocked_terms for q in store.queries)


async def test_without_a_diet_there_is_nothing_to_relax() -> None:
    store = store_of(StoredRecipe("satay", "Satay rice", ingredients("peanuts", "rice")))

    await RecipeRetrieval(store).search(RetrievalRequest(pantry=("rice",), allergies=("peanut",)))

    assert len(store.queries) == 1


# ---------------------------------------------------------------- shaping


async def test_matched_missing_and_coverage_never_count_a_staple_as_missing() -> None:
    store = store_of(
        StoredRecipe("pilaf", "Pea pilaf", ingredients("basmati rice", "olive oil", "salt", "peas"))
    )

    [pilaf] = await RecipeRetrieval(store).search(RetrievalRequest(pantry=("rice", "Olive oil")))

    assert pilaf.matched == ("basmati rice", "olive oil")
    assert pilaf.missing == ("peas",)
    assert pilaf.coverage == pytest.approx(0.75)


async def test_with_no_pantry_nothing_is_had() -> None:
    store = store_of(StoredRecipe("dal", "Dal", ingredients("lentils", "salt")))

    [dal] = await RecipeRetrieval(store).search(RetrievalRequest(query="dal"))

    assert (dal.matched, dal.missing, dal.coverage) == ((), ("lentils",), 0.0)


async def test_a_matching_dietary_tag_boosts_the_score_and_says_so() -> None:
    store = store_of(
        StoredRecipe("a", "Rice bowl", ingredients("rice")),
        StoredRecipe("b", "Rice salad", ingredients("rice"), dietary_tags=("Vegetarian",)),
    )

    found = await RecipeRetrieval(store).search(
        RetrievalRequest(pantry=("rice",), diets=("vegetarian",))
    )

    # a ranks first on pantry (an id tie-break); b's tag lifts it above.
    assert [(r.id, r.reasons) for r in found] == [("b", ("pantry", "diet")), ("a", ("pantry",))]
    assert found[0].score == pytest.approx(1.15 / 62)


async def test_the_limit_bounds_what_is_asked_for_and_returned() -> None:
    store = store_of(*(StoredRecipe(f"r{i}", f"Rice {i}", ingredients("rice")) for i in range(5)))

    found = await RecipeRetrieval(store).search(RetrievalRequest(pantry=("rice",), limit=2))

    assert len(found) == 2
    assert store.queries[0].limit == 2


# ---------------------------------------------------------------- the property


def _stored(index: int, recipe: GeneratedRecipe) -> StoredRecipe:
    return StoredRecipe(
        f"r{index:02}",
        recipe.title,
        ingredients(*recipe.ingredients),
        is_public=recipe.is_public,
        created_by_id=None if recipe.is_public else "u1",
        rating=recipe.rating,
    )


# No deadline: this is a correctness property, and a busy machine can slow one example.
@settings(max_examples=300, deadline=None)
@given(corpus=recipe_sets, profile=profiles, owner=st.sampled_from([None, "u1"]))
async def test_no_returned_recipe_contains_an_expanded_allergen_term(
    corpus: list[GeneratedRecipe], profile: Profile, owner: str | None
) -> None:
    embedder = FakeEmbedder()
    store = store_of(*(_stored(i, r) for i, r in enumerate(corpus)), embedder=embedder)

    found = await RecipeRetrieval(store, embedder).search(
        RetrievalRequest(
            query=profile.query,
            pantry=profile.pantry,
            allergies=profile.allergies,
            diets=profile.diets,
            limit=50,
            owner_id=owner,
        )
    )

    for hit in found:
        recipe = corpus[int(hit.id[1:])]
        assert allergen_in(profile.allergies, recipe.title, recipe.ingredients) is None


# ---------------------------------------------------------------- the route


async def test_the_route_answers_in_the_contracts_shape_and_filters() -> None:
    store = store_of(
        StoredRecipe("satay", "Satay noodles", ingredients("peanut butter", "noodles")),
        StoredRecipe(
            "soba",
            "Soba noodles",
            ingredients("noodles", "spring onions"),
            cuisine="Japanese",
            total_time=20,
        ),
    )
    body = {"pantry": ["Noodles"], "allergies": ["Peanuts"], "limit": 5}

    async with serve(app_with(store=store)) as agent:
        response = await agent.post("/v1/recipes/retrieve", json=body, headers=AUTHED)

    assert response.status_code == 200
    assert response.json() == {
        "success": True,
        "data": {
            "recipes": [
                {
                    "id": "soba",
                    "title": "Soba noodles",
                    "imageUrl": None,
                    "cuisine": "Japanese",
                    "totalTime": 20,
                    "servings": 2,
                    "dietaryTags": [],
                    "matched": ["noodles"],
                    "missing": ["spring onions"],
                    "coverage": 0.5,
                    "score": pytest.approx(1 / 61),
                    "reasons": ["pantry"],
                }
            ]
        },
    }


async def test_the_route_rejects_a_limit_outside_the_contract() -> None:
    async with serve(app_with()) as agent:
        response = await agent.post("/v1/recipes/retrieve", json={"limit": 51}, headers=AUTHED)

    assert response.status_code == 400
