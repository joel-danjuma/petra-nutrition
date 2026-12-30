"""Reading a request: the router's answer is bounded, and its absence has a floor."""

import json

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from fakes import FakeModels
from harness import capture_logs
from petra_agent.chat.request import (
    RecipeRequest,
    dish_name,
    read_plainly,
    stated_minutes,
    understand,
)
from petra_agent.chat.turn import Message, Turn
from petra_agent.food_terms import ALLERGEN_TERMS, Restrictions, expand_allergen
from petra_agent.ports import ChatRole, ProviderUnavailable
from petra_agent.prompt_store import PROMPTS


def turn(*said: str) -> Turn:
    roles: tuple[ChatRole, ChatRole] = ("user", "assistant")
    return Turn(tuple(Message(roles[i % 2], text) for i, text in enumerate(said)), "u1")


async def test_the_routers_answer_is_settled_into_a_request() -> None:
    llm = FakeModels()
    llm.script(
        "router",
        json.dumps(
            {
                "wants_recipe": True,
                "ingredients": ["chicken", " pasta ", "", 3],
                "dish": "chicken stir-fry",
                "diet": ["vegetarian", "keto"],
                "servings": 400,
                "max_minutes": None,
                "from_pantry": "maybe",
            }
        ),
    )

    request = await understand(turn("chicken pasta stir fry in 25 minutes"), llm, PROMPTS)

    # Out-of-range and mistyped fields are dropped; the time is read from the words.
    assert request == RecipeRequest(
        wants_recipe=True,
        ingredients=("chicken", "pasta"),
        dish="stir-fry",
        diets=("vegetarian",),
        max_minutes=25,
    )


async def test_the_router_sees_the_conversation_a_follow_up_refers_to() -> None:
    llm = FakeModels()
    model = llm.script("router", '{"wants_recipe": true}')

    await understand(turn("chicken pasta?", "Try the linguine.", "under 30 minutes"), llm, PROMPTS)

    [[_, asked]] = model.calls
    assert "user: chicken pasta?\nassistant: Try the linguine." in asked.content
    assert asked.content.endswith("THE LATEST MESSAGE\nunder 30 minutes")


async def test_without_the_router_the_message_is_read_plainly() -> None:
    llm = FakeModels()
    llm.script("router", ProviderUnavailable("down"))

    with capture_logs() as logs:
        request = await understand(turn("give me a recipe with chicken and pasta"), llm, PROMPTS)

    assert request.wants_recipe and request.ingredients == ("chicken", "pasta")
    assert "chicken" not in repr(logs)


@pytest.mark.parametrize(
    ("message", "wants"),
    [
        ("Give me a quick recipe", True),
        ("what can I make without shopping?", True),
        ("something with salmon", True),
        ("dinner ideas?", True),
        ("chicken with pasta stir fry", True),
        ("make me a vegan chilli", True),
        ("that chicken was great thanks", False),
        ("freeze cooked rice", False),
        ("how long do eggs keep?", False),
        ("thanks, that was lovely", False),
    ],
)
def test_plain_reading_knows_a_recipe_request(message: str, wants: bool) -> None:
    assert read_plainly(message).wants_recipe is wants


def test_plain_reading_hears_what_to_leave_out() -> None:
    request = read_plainly("suggest a recipe with rice but no mushrooms")

    assert (request.ingredients, request.avoid) == (("rice",), ("mushrooms",))


def test_plain_reading_hears_a_diet() -> None:
    assert read_plainly("a gluten free pasta dinner").diets == ("gluten-free",)
    assert read_plainly("make me a vegan chilli").diets == ("vegan",)


# No deadline: a correctness property, and a cold first example can be slow.
@settings(deadline=None)
@given(
    allergen=st.sampled_from(sorted(ALLERGEN_TERMS)),
    phrase=st.sampled_from(
        [
            "I'm allergic to {}.",
            "my son has a {} allergy",
            "she is intolerant to milk and {}",
        ]
    ),
)
async def test_an_allergy_typed_in_the_chat_is_kept_whatever_the_router_says(
    allergen: str, phrase: str
) -> None:
    llm = FakeModels()
    llm.script("router", '{"wants_recipe": true}')

    request = await understand(turn(phrase.format(allergen), "Noted.", "dinner?"), llm, PROMPTS)

    blocked = Restrictions.of((), (), request.avoid).blocked
    assert set(expand_allergen(allergen)) <= blocked | {allergen}, (allergen, request.avoid)


@pytest.mark.parametrize(
    ("message", "minutes"),
    [
        ("in 20 minutes", 20),
        ("a 30-minute dinner", 30),
        ("within 2 hours", 120),
        ("half an hour", 30),
        ("in an hour", 60),
        ("500g of beef", None),
        ("2 minutes", None),
    ],
)
def test_stated_minutes(message: str, minutes: int | None) -> None:
    assert stated_minutes(message) == minutes


@pytest.mark.parametrize(
    ("dish", "named", "kept"),
    [
        ("chicken curry", ["chicken"], "curry"),
        ("quick dinner", [], None),
        ("vegetarian lasagne", [], "lasagne"),
        ("pad thai", [], "pad thai"),
        (None, [], None),
    ],
)
def test_a_dish_is_a_kind_of_dish(dish: str | None, named: list[str], kept: str | None) -> None:
    assert dish_name(dish, named) == kept
