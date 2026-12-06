"""The chat graph: each node called directly, then the graph and the route, over the fakes."""

from dataclasses import replace
from typing import Any

import pytest
from jsonschema import Draft7Validator

from fakes import FakeLLM, FakeRecipeStore, FakeRetriever, StoredRecipe, hydrated, ingredients
from harness import AUTHED, app_with, capture_logs, serve
from petra_agent.chat.graph import (
    ORDER,
    TracingEnabled,
    build_chat_graph,
    refuse_tracing,
    run_chat_turn,
)
from petra_agent.chat.nodes import (
    ChatDeps,
    ChatState,
    build_context,
    extract_recipe_ref,
    generate,
    post_check,
    retrieve,
    turn_to_state,
)
from petra_agent.chat.tools import TOOLS, get_pantry
from petra_agent.chat.turn import PROFILE_UNAVAILABLE, Message, Turn
from petra_agent.prompt_store import PROMPTS
from petra_agent.retrieval import RecipeRetrieval

TURN = Turn(
    messages=(Message("user", "what can I make tonight?"),),
    user_id="u1",
    pantry_names=("leeks", "potatoes"),
    allergies=("peanut",),
    diets=("vegetarian",),
)

SOUP = hydrated("r-soup", "Leek and potato soup", "leeks", "potatoes", "stock", cuisine="British")
PIE = hydrated("r-pie", "Leek pie", "leeks", "pastry")


def deps(llm: FakeLLM | None = None, retriever: FakeRetriever | None = None) -> ChatDeps:
    return ChatDeps(
        retrieval=RecipeRetrieval(retriever or FakeRetriever(SOUP, PIE)),
        models=llm or FakeLLM(default="Try the soup."),
        prompts=PROMPTS,
    )


def start(turn: Turn = TURN) -> ChatState:
    return {"turn": turn_to_state(turn)}


async def through(node: str, d: ChatDeps, turn: Turn = TURN) -> ChatState:
    """State after running the nodes up to and including ``node``, each called directly."""
    s = start(turn)
    s.update(await retrieve(s, d))
    if node == "retrieve":
        return s
    s.update(build_context(s, d))
    if node == "build_context":
        return s
    s.update(await generate(s, d))
    return s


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


# ---------------------------------------------------------------- retrieve


async def test_retrieve_searches_for_the_latest_message_with_the_cooks_profile() -> None:
    retriever = FakeRetriever(SOUP, PIE)
    turn = replace(
        TURN,
        messages=(
            Message("user", "soup?"),
            Message("assistant", "Sure."),
            Message("user", "leeks"),
        ),
        max_retrieved=1,
    )

    update = await retrieve(start(turn), deps(retriever=retriever))

    [asked] = retriever.queries
    assert asked.text == "leeks"
    assert asked.limit == 1
    assert asked.where.owner_id == "u1"
    assert {"peanut", "peanuts", "chicken"} <= asked.where.blocked_terms
    assert ("leeks",) in asked.pantry_terms
    assert [r["id"] for r in update["retrieved"]] == ["r-soup"]


async def test_no_retrieval_when_the_caller_asks_for_none() -> None:
    retriever = FakeRetriever(SOUP)

    update = await retrieve(start(replace(TURN, max_retrieved=0)), deps(retriever=retriever))

    assert update == {"retrieved": []} and retriever.queries == []


async def test_a_failed_search_still_lets_the_turn_answer() -> None:
    retriever = FakeRetriever(SOUP)
    retriever.fail = RuntimeError("database gone")

    with capture_logs() as logs:
        update = await retrieve(start(), deps(retriever=retriever))

    assert update == {"retrieved": []}
    assert [e["event"] for e in logs] == ["retrieval failed; answering without library recipes"]


# ---------------------------------------------------------------- build_context


async def test_the_system_prompt_carries_the_profile_and_the_recipes() -> None:
    s = await through("build_context", deps())

    system, user = s["llm_messages"]
    assert user == {"role": "user", "content": "what can I make tonight?"}
    assert system["role"] == "system"
    text = system["content"]
    assert "Pantry: leeks, potatoes" in text
    assert "ALLERGIES: peanut" in text
    assert "Dietary restrictions: vegetarian" in text
    assert '[r-soup] "Leek and potato soup" (British) 20 min' in text
    assert "| already have: leeks, potatoes | needs: stock" in text
    assert "{{" not in text
    assert s["prompt"] == {"id": "chat_system", "version": 1}


async def test_an_unavailable_profile_is_named_in_the_prompt() -> None:
    plain = await through("build_context", deps())
    unknown = await through("build_context", deps(), replace(TURN, profile_unavailable=True))

    assert "could not check allergies" not in plain["llm_messages"][0]["content"]
    assert "could not check allergies" in unknown["llm_messages"][0]["content"]


async def test_with_nothing_retrieved_the_prompt_says_so() -> None:
    s = await through("build_context", deps(retriever=FakeRetriever()))

    assert "(no library recipe matched)" in s["llm_messages"][0]["content"]


# ---------------------------------------------------------------- generate


async def test_generate_asks_the_respond_role_and_keeps_a_known_recipe() -> None:
    llm = FakeLLM("The leek and potato soup uses what you have. [recipe:R-SOUP]")

    s = await through("generate", deps(llm))

    assert [role for role, _ in llm.calls] == ["respond"]
    assert s["reply"]["content"] == "The leek and potato soup uses what you have."
    assert (s["reply"]["type"], s["reply"]["recipe_id"]) == ("recipe_suggestion", "r-soup")
    assert (s["reply"]["model_id"], s["reply"]["tokens_used"]) == ("fake-llm", 42)
    assert (s["reply"]["prompt_id"], s["reply"]["prompt_version"]) == ("chat_system", 1)


async def test_an_invented_recipe_id_is_dropped() -> None:
    s = await through("generate", deps(FakeLLM("Try my famous stew. [recipe:r-stew]")))

    assert s["reply"]["content"] == "Try my famous stew."
    assert (s["reply"]["type"], s["reply"]["recipe_id"]) == ("text", None)


async def test_an_unavailable_profile_becomes_a_compromise() -> None:
    s = await through("generate", deps(), replace(TURN, profile_unavailable=True))

    assert s["reply"]["compromises"] == (PROFILE_UNAVAILABLE,)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Soup! [recipe:a]", ("Soup!", "a")),
        ("Soup! [recipe: A ]", ("Soup!", "a")),
        ("[recipe:x] Soup [recipe:a]", ("Soup", "a")),
        ("No marker.", ("No marker.", None)),
    ],
)
def test_recipe_markers_are_matched_against_the_candidates(
    text: str, expected: tuple[str, str | None]
) -> None:
    assert extract_recipe_ref(text, ["a", "b"]) == expected


async def test_post_check_passes_the_reply_through_for_now() -> None:
    s = await through("generate", deps())

    assert post_check(s, deps()) == {}


# ---------------------------------------------------------------- the graph


async def test_the_graph_runs_the_four_nodes_in_order() -> None:
    graph = build_chat_graph(deps())

    ran = [
        node async for update in graph.astream(start(), stream_mode="updates") for node in update
    ]

    assert tuple(ran) == ORDER == ("retrieve", "build_context", "generate", "post_check")


async def test_every_response_logs_its_prompt_and_model_and_nothing_personal() -> None:
    llm = FakeLLM("Make the soup. [recipe:r-soup]", model_id="openai/gpt-oss-20b")
    turn = replace(TURN, thread_id="session-1")

    with capture_logs() as logs:
        reply = await run_chat_turn(turn, deps(llm))

    [line] = [e for e in logs if e["event"] == "chat response"]
    assert {k: line[k] for k in ("prompt_id", "prompt_version", "model_id")} == {
        "prompt_id": "chat_system",
        "prompt_version": 1,
        "model_id": "openai/gpt-oss-20b",
    }
    assert (line["retrieved"], line["recipe_id"], line["thread_id"]) == (2, "r-soup", "session-1")
    assert reply.recipe_id == "r-soup"
    for private in ("peanut", "leeks", "what can I make", "Make the soup"):
        assert private not in repr(logs)


# ---------------------------------------------------------------- the route


CHAT: dict[str, Any] = {
    "messages": [{"role": "user", "content": "leek ideas?"}],
    "user": {"id": "u1"},
    "context": {"pantryNames": ["leeks"], "allergies": ["gluten"]},
}


async def test_the_route_answers_with_a_chat_response() -> None:
    store = FakeRecipeStore(
        [
            StoredRecipe("pie", "Leek pie", ingredients("leeks", "pastry")),
            StoredRecipe("gratin", "Leek gratin", ingredients("leeks", "cream")),
        ]
    )
    llm = FakeLLM("Leek gratin, no pastry needed. [recipe:gratin]")

    async with serve(app_with(store=store, llm=llm)) as agent:
        response = await agent.post("/v1/chat", json=CHAT, headers=AUTHED)

    assert response.status_code == 200
    assert response.json() == {
        "success": True,
        "data": {
            "content": "Leek gratin, no pastry needed.",
            "type": "recipe_suggestion",
            "recipeId": "gratin",
            "model": "fake-llm",
            "tokensUsed": 42,
            "assumptions": [],
            "compromises": [],
        },
    }
    # The pastry recipe never reached the model: retrieval filtered it for gluten.
    assert "Leek pie" not in llm.last_prompt
    assert "Leek gratin" in llm.last_prompt


async def test_the_route_reports_an_unavailable_profile() -> None:
    body = {**CHAT, "context": {"profileUnavailable": True}}

    async with serve(app_with()) as agent:
        response = await agent.post("/v1/chat", json=body, headers=AUTHED)

    assert response.json()["data"]["compromises"] == [PROFILE_UNAVAILABLE]


@pytest.mark.parametrize("flag", ["LANGSMITH_TRACING", "LANGCHAIN_TRACING_V2"])
def test_langsmith_tracing_is_refused(monkeypatch: pytest.MonkeyPatch, flag: str) -> None:
    monkeypatch.setenv(flag, "true")

    with pytest.raises(TracingEnabled, match=flag):
        build_chat_graph(deps())
    refuse_tracing({flag: "false"})
