"""The chat graph: each node called directly, then the graph and the route, over the fakes."""

import json
from dataclasses import replace
from typing import Any

import pytest
from jsonschema import Draft7Validator

from fakes import (
    FakeFoodDatabase,
    FakeLLM,
    FakeModels,
    FakeRecipeStore,
    FakeRetriever,
    RecordingSink,
    StoredRecipe,
    hydrated,
    ingredients,
)
from harness import AUTHED, app_with, capture_logs, serve
from petra_agent import contract
from petra_agent.chat.graph import (
    TracingEnabled,
    build_chat_graph,
    refuse_tracing,
    run_chat_turn,
)
from petra_agent.chat.nodes import CANNOT_ANSWER, ChatDeps, ChatState, retrieve, turn_to_state
from petra_agent.chat.tools import TOOLS, get_pantry
from petra_agent.chat.turn import PROFILE_UNAVAILABLE, Message, Turn
from petra_agent.chat.turn_context import SINK
from petra_agent.ports import ModelProvider, ProviderUnavailable, Retriever
from petra_agent.prompt_store import PROMPTS
from petra_agent.retrieval import RecipeRetrieval

TURN = Turn(
    messages=(Message("user", "chicken with pasta please"),),
    user_id="u1",
    pantry_names=("leeks", "potatoes"),
)

LINGUINE = hydrated("r-ling", "Chicken linguine", "chicken breast", "linguine", "cream")
PENNE = hydrated("r-penne", "Penne with chicken", "chicken thighs", "penne", total_time=50)
BAKE = hydrated("r-bake", "Pasta bake", "chicken", "pasta", "cheddar")
RAGU = hydrated("r-ragu", "Chicken ragu", "chicken mince", "pappardelle")
SOUP = hydrated("r-soup", "Noodle-free soup", "chicken stock", "leeks")
STIR_FRY = hydrated("r-stir", "Chicken stir-fry", "chicken", "peppers", "soy sauce")
SAUCE = hydrated("r-sauce", "Tomato penne", "penne", "tomatoes")


def asked(**fields: Any) -> str:
    """A router answer. A recipe request unless it says otherwise."""
    return json.dumps({"wants_recipe": True, **fields})


CHICKEN_PASTA = asked(ingredients=["chicken", "pasta"], search="chicken pasta")


def written(**changes: Any) -> str:
    """A compose answer that passes every check for chicken and pasta."""
    recipe: dict[str, Any] = {
        "title": "Chicken and tomato penne",
        "description": "Bright and quick.",
        "servings": 2,
        "prepTime": 10,
        "cookTime": 15,
        "difficulty": "easy",
        "ingredients": [
            {"name": "chicken breast", "amount": 300, "unit": "g"},
            {"name": "penne pasta", "amount": 200, "unit": "g"},
            {"name": "tomatoes", "amount": 3, "unit": "whole"},
            {"name": "olive oil", "amount": 1, "unit": "tbsp"},
        ],
        "instructions": [
            {"step": 1, "instruction": "Boil the penne for ten minutes, then drain."},
            {"step": 2, "instruction": "Fry the chicken in the oil until browned through."},
            {"step": 3, "instruction": "Add the tomatoes, simmer, and toss with the penne."},
        ],
        "used": [1],
    }
    return json.dumps({**recipe, **changes})


def models(
    router: str = CHICKEN_PASTA,
    *respond: Any,
    compose: tuple[Any, ...] = (),
) -> FakeModels:
    llm = FakeModels()
    llm.script("router", router, tokens_per_call=5)
    llm.script("respond", *(respond or ("Here you are.",)), tokens_per_call=42)
    if compose:
        llm.script("compose", *compose, tokens_per_call=100)
    return llm


def deps(llm: ModelProvider, *recipes: Any, retriever: Retriever | None = None) -> ChatDeps:
    return ChatDeps(
        retrieval=RecipeRetrieval(retriever or FakeRetriever(*recipes)),
        models=llm,
        prompts=PROMPTS,
    )


def prompt_for(llm: FakeModels, role: Any) -> str:
    """The system prompt of the last call to ``role``."""
    model = llm._models[role]
    return model.calls[-1][0].content


# ---------------------------------------------------------------- tools


def test_the_pantry_is_pantry_names_else_the_current_items() -> None:
    assert get_pantry(TURN) == ("leeks", "potatoes")
    assert get_pantry(replace(TURN, pantry_names=(), current_pantry_items=("rice",))) == ("rice",)
    assert get_pantry(replace(TURN, pantry_names=())) == ()


def test_each_tool_has_a_valid_json_schema() -> None:
    assert set(TOOLS) == {"search_recipes", "get_pantry"}
    for spec in TOOLS.values():
        Draft7Validator.check_schema(dict(spec.parameters))
        assert spec.description


# ---------------------------------------------------------------- library recipes first


async def test_a_recipe_request_is_answered_with_up_to_three_that_have_everything_named() -> None:
    llm = models()

    reply = await run_chat_turn(TURN, deps(llm, SOUP, LINGUINE, STIR_FRY, PENNE, BAKE, RAGU))

    # Soup has only chicken stock; the stir-fry has no pasta. A fourth match is not shown.
    assert reply.recipe_ids == ("r-ling", "r-penne", "r-bake")
    assert (reply.type, reply.recipe_id, reply.recipe) == ("recipe_suggestion", "r-ling", None)
    said = prompt_for(llm, "respond")
    assert '"Chicken linguine" 20 min' in said
    assert "Chicken ragu" not in said and "stir-fry" not in said


async def test_the_cards_do_not_depend_on_what_the_model_writes() -> None:
    reply = await run_chat_turn(TURN, deps(models(CHICKEN_PASTA, "Lovely choice."), LINGUINE))

    assert reply.recipe_ids == ("r-ling",)
    assert reply.content == "Lovely choice."


async def test_a_time_limit_rules_out_slow_recipes_and_ones_without_a_time() -> None:
    router = asked(ingredients=["chicken", "pasta"], max_minutes=30)
    untimed = hydrated("r-0", "Untimed chicken pasta", "chicken", "pasta", total_time=0)

    reply = await run_chat_turn(TURN, deps(models(router), untimed, PENNE, LINGUINE))

    assert reply.recipe_ids == ("r-ling",)


async def test_a_way_of_cooking_is_recognised_from_the_method() -> None:
    noodles = hydrated("r-mein", "Chow mein", "chicken", "egg noodles")
    retriever = FakeRetriever(noodles)
    router = asked(ingredients=["chicken"], dish="stir-fry")

    retriever.methods = ("Stir-fry the chicken over a high heat.",)
    found = await run_chat_turn(TURN, deps(models(router), retriever=retriever))
    retriever.methods = ("Boil everything.",)
    missed = await run_chat_turn(
        TURN,
        deps(models(router, compose=(ProviderUnavailable("down"),)), retriever=retriever),
    )

    assert found.recipe_ids == ("r-mein",) and found.compromises == ()
    assert any("closest" in note for note in missed.compromises)


async def test_what_can_i_make_is_held_to_the_pantry() -> None:
    far = hydrated("r-far", "Feast", "lamb", "figs", "saffron", "almonds")
    near = hydrated("r-near", "Leek mash", "leeks", "potatoes", "cream")

    reply = await run_chat_turn(TURN, deps(models(asked(from_pantry=True)), far, near))

    assert reply.recipe_ids == ("r-near",)


async def test_something_else_does_not_repeat_what_was_offered() -> None:
    turn = replace(
        TURN,
        messages=(
            Message("user", "chicken pasta"),
            Message("assistant", "Try the Chicken linguine tonight."),
            Message("user", "something else"),
        ),
    )
    router = asked(ingredients=["chicken", "pasta"], something_else=True)

    reply = await run_chat_turn(turn, deps(models(router), LINGUINE, PENNE))

    assert reply.recipe_ids == ("r-penne",)


async def test_the_search_carries_the_profile_and_what_was_ruled_out() -> None:
    retriever = FakeRetriever(LINGUINE)
    turn = replace(TURN, allergies=("peanut",), diets=("halal",))
    router = asked(ingredients=["chicken", "pasta"], avoid=["mushroom"], search="chicken pasta")

    await run_chat_turn(turn, deps(models(router), retriever=retriever))

    query = retriever.queries[0]
    assert (query.text, query.where.owner_id) == ("chicken pasta", "u1")
    assert {"peanuts", "bacon", "mushrooms"} <= query.where.blocked_terms
    # Linguine is pasta, so the search ranks it as pasta.
    assert ("linguine",) in query.pantry_terms and ("leeks",) not in query.pantry_terms


async def test_a_relaxed_diet_never_reaches_a_card() -> None:
    # FakeRetriever does not filter, as a search whose diet was relaxed would not.
    turn = replace(TURN, diets=("vegetarian",))
    router = asked(ingredients=["pasta"])

    reply = await run_chat_turn(turn, deps(models(router), LINGUINE, SAUCE))

    assert reply.recipe_ids == ("r-sauce",)


# ---------------------------------------------------------------- composing


async def test_when_nothing_fits_one_recipe_is_stitched_from_the_parts() -> None:
    llm = models(compose=(written(used=[1, 2]),))
    retriever = FakeRetriever(STIR_FRY, SAUCE, SOUP)
    retriever.methods = ("Slice the chicken thinly across the grain.",)

    reply = await run_chat_turn(TURN, deps(llm, retriever=retriever))

    assert (reply.type, reply.recipe_ids) == ("generated_recipe", ())
    assert reply.recipe is not None and reply.recipe.title == "Chicken and tomato penne"
    # One source for the chicken, another for the pasta; ids are set in code.
    assert reply.recipe.inspired_by == ("r-stir", "r-sauce")
    assert [i.staple for i in reply.recipe.ingredients] == [False, False, False, True]
    assert "Built from ideas in Chicken stir-fry and Tomato penne." in reply.assumptions
    sources = prompt_for(llm, "compose")
    assert "1. Chicken stir-fry" in sources and "2. Tomato penne" in sources
    assert "Slice the chicken thinly" in sources
    assert reply.tokens_used == 142
    assert "Every ingredient: chicken breast, penne pasta" in prompt_for(llm, "respond")


async def test_with_no_library_at_all_it_is_written_from_scratch_and_says_so() -> None:
    retriever = FakeRetriever()
    retriever.fail = RuntimeError("database gone")

    with capture_logs() as logs:
        reply = await run_chat_turn(
            TURN, deps(models(compose=(written(used=[]),)), retriever=retriever)
        )

    assert reply.recipe is not None and reply.recipe.inspired_by == ()
    assert any("from scratch" in note for note in reply.assumptions)
    assert "retrieval failed; answering without library recipes" in [e["event"] for e in logs]


async def test_a_new_recipe_is_written_when_that_is_what_they_asked_for() -> None:
    router = asked(ingredients=["chicken", "pasta"], write_new=True)

    reply = await run_chat_turn(TURN, deps(models(router, compose=(written(),)), LINGUINE))

    assert reply.type == "generated_recipe"


async def test_a_recipe_that_fails_its_checks_twice_is_never_shown() -> None:
    bad = written(title="Chicken penne with peanuts")
    turn = replace(TURN, allergies=("peanut",))

    reply = await run_chat_turn(turn, deps(models(compose=(bad, bad)), STIR_FRY, SOUP))

    assert reply.recipe is None
    # The nearest library recipe instead, called that.
    assert reply.recipe_ids == ("r-stir",)
    assert any("closest" in note for note in reply.compromises)


async def test_a_recipe_that_takes_too_long_gives_way_to_the_closest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("petra_agent.chat.compose.COMPOSE_TIMEOUT_S", 0.0)

    reply = await run_chat_turn(TURN, deps(models(compose=(written(),)), STIR_FRY))

    assert (reply.recipe, reply.recipe_ids) == (None, ("r-stir",))


async def test_with_neither_a_recipe_nor_a_library_the_reply_does_not_invent_one() -> None:
    llm = models(compose=(ProviderUnavailable("down"),))

    reply = await run_chat_turn(TURN, deps(llm))

    assert (reply.type, reply.recipe_ids, reply.recipe) == ("text", (), None)
    assert "Do not write a recipe" in prompt_for(llm, "respond")


async def test_a_composed_recipe_carries_grounded_nutrition_when_there_is_any() -> None:
    d = replace(deps(models(compose=(written(),))), foods=FakeFoodDatabase({}))

    reply = await run_chat_turn(TURN, d)

    # Only the olive oil is in the staple table: a floor, and it says so.
    assert reply.nutrition is not None and reply.nutrition.estimated


# ---------------------------------------------------------------- allergies and diet


async def test_gluten_free_and_asking_for_pasta_gets_gluten_free_pasta() -> None:
    turn = replace(TURN, diets=("gluten-free",))
    good = json.loads(written())
    good["ingredients"][1]["name"] = "gluten-free penne pasta"
    llm = models(compose=(written(), json.dumps(good)))

    reply = await run_chat_turn(turn, deps(llm, LINGUINE, STIR_FRY))

    # No library card: linguine is gluten, and so is the soy sauce.
    assert reply.recipe is not None
    assert "gluten-free penne pasta" in [i.name for i in reply.recipe.ingredients]
    assert any("gluten-free pasta" in note for note in reply.compromises)
    assert "Must contain: chicken, gluten-free pasta" in prompt_for(llm, "compose")


async def test_an_allergen_they_ask_for_is_left_out_and_explained() -> None:
    curry = hydrated("r-curry", "Chickpea curry", "chickpeas", "rice")
    turn = replace(TURN, allergies=("shellfish",))
    router = asked(ingredients=["prawn"], dish="curry")

    reply = await run_chat_turn(
        turn, deps(models(router, "I left out the prawns. Try the chickpea curry."), curry)
    )

    assert reply.recipe_ids == ("r-curry",)
    [note] = reply.compromises
    assert "prawn" in note and "shellfish" in note
    assert reply.content.startswith("I left out the prawns")


async def test_a_reply_that_offers_an_allergen_is_rewritten() -> None:
    turn = replace(TURN, allergies=("peanut",))
    llm = models(CHICKEN_PASTA, "Lovely with a handful of peanuts.", "Lovely with basil.")

    with capture_logs() as logs:
        reply = await run_chat_turn(turn, deps(llm, LINGUINE))

    assert reply.content == "Lovely with basil."
    assert "peanut" not in repr(logs)


async def test_a_reply_that_still_offers_an_allergen_is_replaced() -> None:
    turn = replace(TURN, allergies=("peanut",))
    unsafe = "Scatter over peanuts."

    cards = await run_chat_turn(turn, deps(models(CHICKEN_PASTA, unsafe, unsafe), LINGUINE))
    question = await run_chat_turn(turn, deps(models('{"wants_recipe": false}', unsafe, unsafe)))
    down = await run_chat_turn(
        turn, deps(models(CHICKEN_PASTA, unsafe, ProviderUnavailable("down")), LINGUINE)
    )

    assert cards.content == down.content == "Here's what fits from the library: Chicken linguine."
    assert question.content == CANNOT_ANSWER


async def test_a_streamed_allergen_is_never_sent() -> None:
    turn = replace(TURN, allergies=("peanut",))
    sink = RecordingSink()
    token = SINK.set(sink)
    try:
        reply = await run_chat_turn(
            turn,
            deps(
                models(CHICKEN_PASTA, "This is quick. Scatter over peanuts. Enjoy.", "All good."),
                LINGUINE,
            ),
        )
    finally:
        SINK.reset(token)

    assert sink.text == "This is quick."
    assert reply.content == "All good."
    assert [e[1] for e in sink.events if e[0] == "node"] == ["router", "search"]


# ---------------------------------------------------------------- not a recipe request


async def test_an_ordinary_question_gets_words_and_no_card() -> None:
    llm = models('{"wants_recipe": false}', "About 74 degrees. [recipe:r-ling]")
    retriever = FakeRetriever(LINGUINE)

    reply = await run_chat_turn(TURN, deps(llm, retriever=retriever))

    assert (reply.type, reply.recipe_ids, reply.content) == ("text", (), "About 74 degrees.")
    assert retriever.queries == []
    assert "have not asked for a recipe" in prompt_for(llm, "respond")


async def test_no_retrieval_when_the_caller_asks_for_none() -> None:
    retriever = FakeRetriever(LINGUINE)
    state: ChatState = {
        "turn": turn_to_state(replace(TURN, max_retrieved=0)),
        "request": {"wants_recipe": True},
    }

    assert await retrieve(state, deps(models(), retriever=retriever)) == {
        "retrieved": [],
        "pool": [],
    }
    assert retriever.queries == []


async def test_the_system_prompt_carries_the_profile() -> None:
    llm = models()
    turn = replace(TURN, allergies=("peanut",), diets=("halal",), profile_unavailable=True)

    reply = await run_chat_turn(turn, deps(llm, LINGUINE))

    said = prompt_for(llm, "respond")
    assert "Pantry: leeks, potatoes" in said
    assert "ALLERGIES: peanut" in said and "Dietary restrictions: halal" in said
    assert "could not check allergies" in said
    assert "{{" not in said
    assert reply.compromises == (PROFILE_UNAVAILABLE,)


# ---------------------------------------------------------------- the graph


async def nodes_run(d: ChatDeps) -> list[str]:
    graph = build_chat_graph(d)
    start: ChatState = {"turn": turn_to_state(TURN)}
    return [n async for update in graph.astream(start, stream_mode="updates") for n in update]


async def test_the_graph_composes_only_when_the_library_has_no_answer() -> None:
    assert await nodes_run(deps(models(), LINGUINE)) == [
        "understand",
        "retrieve",
        "build_context",
        "generate",
        "post_check",
    ]
    assert "compose" in await nodes_run(deps(models(compose=(written(),))))


async def test_every_response_logs_its_prompt_and_model_and_nothing_personal() -> None:
    turn = replace(TURN, thread_id="session-1", allergies=("peanut",))

    with capture_logs() as logs:
        await run_chat_turn(turn, deps(models(compose=(written(),)), STIR_FRY))

    [line] = [e for e in logs if e["event"] == "chat response"]
    assert (line["prompt_id"], line["prompt_version"]) == ("chat_system", 2)
    assert (line["model_id"], line["thread_id"]) == ("fake-model", "session-1")
    assert (line["reply_type"], line["cards"]) == ("generated_recipe", 0)
    for private in ("peanut", "leeks", "chicken", "Here you are"):
        assert private not in repr(logs)


# ---------------------------------------------------------------- the route


CHAT: dict[str, Any] = {
    "messages": [{"role": "user", "content": "leek ideas?"}],
    "user": {"id": "u1"},
    "context": {"pantryNames": ["leeks"], "allergies": ["gluten"]},
}


async def test_the_route_answers_with_the_library_recipes() -> None:
    store = FakeRecipeStore(
        [
            StoredRecipe("pie", "Leek pie", ingredients("leeks", "pastry")),
            StoredRecipe("gratin", "Leek gratin", ingredients("leeks", "cream")),
            StoredRecipe("soup", "Leek soup", ingredients("leeks", "potatoes")),
        ]
    )
    llm = models(asked(ingredients=["leek"]), "Both are easy.")

    async with serve(app_with(store=store, llm=llm)) as agent:
        response = await agent.post("/v1/chat", json=CHAT, headers=AUTHED)

    assert response.status_code == 200
    data = response.json()["data"]
    # The pie never got this far: retrieval filtered its pastry for gluten.
    assert sorted(data.pop("recipeIds")) == ["gratin", "soup"]
    assert data.pop("recipeId") in ("gratin", "soup")
    assert data == {
        "content": "Both are easy.",
        "type": "recipe_suggestion",
        "model": "fake-model",
        "tokensUsed": 42,
        "assumptions": [],
        "compromises": [],
    }


async def test_the_route_answers_with_a_composed_recipe() -> None:
    llm = models(compose=(written(),))

    async with serve(app_with(store=FakeRecipeStore([]), llm=llm)) as agent:
        response = await agent.post(
            "/v1/chat",
            json={"messages": [{"role": "user", "content": "chicken pasta"}], "user": {"id": "u"}},
            headers=AUTHED,
        )

    data = response.json()["data"]
    contract.ChatResponse.model_validate(data)
    assert data["type"] == "generated_recipe"
    assert "recipeId" not in data and "recipeIds" not in data
    assert data["generatedRecipe"]["instructions"][0] == {
        "step": 1,
        "instruction": "Boil the penne for ten minutes, then drain.",
    }
    assert data["generatedRecipe"]["difficulty"] == "EASY"


async def test_the_route_reports_an_unavailable_profile() -> None:
    body = {**CHAT, "context": {"profileUnavailable": True}}
    llm = FakeLLM('{"wants_recipe": false}', default="Happy cooking.")

    async with serve(app_with(llm=llm)) as agent:
        response = await agent.post("/v1/chat", json=body, headers=AUTHED)

    assert response.json()["data"]["compromises"] == [PROFILE_UNAVAILABLE]


@pytest.mark.parametrize("flag", ["LANGSMITH_TRACING", "LANGCHAIN_TRACING_V2"])
def test_langsmith_tracing_is_refused(monkeypatch: pytest.MonkeyPatch, flag: str) -> None:
    monkeypatch.setenv(flag, "true")

    with pytest.raises(TracingEnabled, match=flag):
        build_chat_graph(deps(models()))
    refuse_tracing({flag: "false"})
