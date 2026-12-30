"""Meal plans: structure, library ids and allergy safety are checked in code, with one repair."""

import json
from collections.abc import Sequence
from typing import Any

import pytest

from fakes import FakeLLM, FakeRecipeStore, StoredRecipe, ingredients
from harness import AUTHED, app_with, capture_logs, serve
from petra_agent.meal_plan import PlanRequest, generate_meal_plan
from petra_agent.ports import FusedCandidate, HybridQuery, RecipeDocument, Retriever
from petra_agent.retrieval import RecipeRetrieval
from petra_agent.structured import StructuredOutputError

STORE = FakeRecipeStore(
    [
        StoredRecipe("dal", "Tarka dal", ingredients("red lentils", "ghee", "rice"), total_time=35),
        StoredRecipe("satay", "Satay rice", ingredients("peanut butter", "rice")),
        StoredRecipe("chicken", "Chicken rice", ingredients("chicken thighs", "rice")),
    ]
)

REQUEST = PlanRequest(
    days=2,
    slots=("lunch", "dinner"),
    servings=2,
    pantry=("rice",),
    allergies=("peanut",),
    diets=("vegetarian",),
)


def meal(slot: str, title: str, *items: str, recipe_id: str | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"slot": slot, "title": title, "ingredients": list(items)}
    if recipe_id:
        out["recipeId"] = recipe_id
    return out


def plan(*days: list[dict[str, Any]], notes: list[str] | None = None) -> str:
    return json.dumps(
        {
            "days": [{"day": i, "meals": m} for i, m in enumerate(days, start=1)],
            "notes": notes or [],
        }
    )


GOOD = plan(
    [meal("dinner", "Dal", "lentils", recipe_id="dal"), meal("lunch", "Bean salad", "beans")],
    [meal("lunch", "Tomato soup", "tomatoes"), meal("dinner", "Veg curry", "cauliflower")],
    notes=["Make double the dal.", " ", "Soak the beans."],
)


async def run(llm: FakeLLM, request: PlanRequest = REQUEST) -> Any:
    return await generate_meal_plan(request, RecipeRetrieval(STORE), llm)


async def test_a_good_plan_comes_back_in_slot_order_with_library_meals_in_the_librarys_words() -> (
    None
):
    llm = FakeLLM(GOOD)

    with capture_logs() as logs:
        result = await run(llm)

    day1 = result.days[0]
    assert [m.slot for m in day1.meals] == ["lunch", "dinner"]
    dal = day1.meals[1]
    assert (dal.title, dal.recipe_id, dal.ingredients, dal.prep_minutes) == (
        "Tarka dal",
        "dal",
        ("red lentils", "ghee", "rice"),
        35,
    )
    assert result.notes == ("Make double the dal.", "Soak the beans.")
    [line] = [e for e in logs if e["event"] == "meal plan response"]
    assert (line["prompt_id"], line["library_used"]) == ("meal_plan", 1)


async def test_only_safe_library_recipes_are_offered() -> None:
    llm = FakeLLM(GOOD)

    await run(llm)

    prompt = llm.calls[0][1][0].content
    assert "[dal]" in prompt
    # The peanut recipe is filtered by retrieval; the chicken by the meal plan's diet check,
    # even if retrieval had relaxed the diet.
    assert "[satay]" not in prompt and "[chicken]" not in prompt
    assert "Allergies: peanut" in prompt and "Diet: vegetarian" in prompt


@pytest.mark.parametrize(
    ("bad", "problem"),
    [
        (plan([meal("lunch", "Spicy noodles", "peanuts"), meal("dinner", "Dal", "lentils")],
              [meal("lunch", "Soup", "leeks"), meal("dinner", "Curry", "chickpeas")]),
         "contains 'peanuts', which this cook must avoid"),
        (plan([meal("lunch", "Soup", "leeks"), meal("dinner", "Chicken pie", "pastry")],
              [meal("lunch", "Soup", "leeks"), meal("dinner", "Curry", "chickpeas")]),
         "contains 'chicken', which this cook must avoid"),
        (plan([meal("lunch", "Soup", "leeks"), meal("dinner", "Dal", "lentils")]),
         "days must be numbered 1 to 2"),
        (plan([meal("lunch", "Soup", "leeks")],
              [meal("lunch", "Soup", "leeks"), meal("dinner", "Curry", "chickpeas")]),
         "day 1 must have exactly these meals, once each: lunch, dinner"),
        (plan([meal("lunch", "Soup", "leeks"), meal("dinner", "Mystery", "x", recipe_id="nope")],
              [meal("lunch", "Soup", "leeks"), meal("dinner", "Curry", "chickpeas")]),
         "recipeId must be one of the library ids"),
    ],
)  # fmt: skip
async def test_a_broken_plan_is_sent_back_once_with_the_reason(bad: str, problem: str) -> None:
    llm = FakeLLM(bad, GOOD)

    result = await run(llm)

    assert len(result.days) == 2
    assert problem in llm.calls[1][1][-1].content


async def test_a_plan_still_unsafe_after_the_repair_is_never_returned() -> None:
    unsafe = plan(
        [meal("lunch", "Satay", "peanut butter"), meal("dinner", "Dal", "lentils")],
        [meal("lunch", "Soup", "leeks"), meal("dinner", "Curry", "chickpeas")],
    )

    with capture_logs() as logs, pytest.raises(StructuredOutputError):
        await run(FakeLLM(unsafe, unsafe))

    assert "peanut" not in repr(logs)


class TimedOut(Retriever):
    async def retrieve(self, query: HybridQuery) -> list[FusedCandidate]:
        raise TimeoutError("canceling statement due to statement timeout")

    async def documents(self, ids: Sequence[str]) -> list[RecipeDocument]:
        raise TimeoutError("canceling statement due to statement timeout")


OWN_DISHES = plan(
    [meal("lunch", "Bean salad", "beans"), meal("dinner", "Dal", "lentils")],
    [meal("lunch", "Tomato soup", "tomatoes"), meal("dinner", "Veg curry", "cauliflower")],
)


async def test_a_failed_search_still_gets_a_plan() -> None:
    llm = FakeLLM(OWN_DISHES)

    with capture_logs() as logs:
        result = await generate_meal_plan(REQUEST, RecipeRetrieval(TimedOut()), llm)

    assert len(result.days) == 2
    assert "none matched; plan your own dishes" in llm.calls[0][1][0].content
    [warning] = [e for e in logs if e["log_level"] == "warning"]
    assert warning["error"] == "TimeoutError"
    assert "peanut" not in repr(logs)


async def test_a_plan_made_without_the_library_is_still_checked_for_allergies() -> None:
    unsafe = plan(
        [meal("lunch", "Satay", "peanut butter"), meal("dinner", "Dal", "lentils")],
        [meal("lunch", "Soup", "leeks"), meal("dinner", "Curry", "chickpeas")],
    )

    with pytest.raises(StructuredOutputError):
        await generate_meal_plan(REQUEST, RecipeRetrieval(TimedOut()), FakeLLM(unsafe, unsafe))


async def test_the_route_answers_in_the_contract_shape() -> None:
    body = {"days": 2, "slots": ["lunch", "dinner"], "pantry": ["rice"], "allergies": ["peanut"],
            "dietaryRestrictions": ["vegetarian"]}  # fmt: skip
    app = app_with(store=STORE, llm=FakeLLM(by_role={"meal_plan": GOOD}))

    async with serve(app) as agent:
        response = await agent.post("/v1/meal-plans/generate", json=body, headers=AUTHED)

    data = response.json()["data"]
    assert response.status_code == 200
    assert [len(d["meals"]) for d in data["days"]] == [2, 2]
    assert data["days"][0]["meals"][1]["recipeId"] == "dal"
    assert data["compromises"] == []


async def test_the_route_rejects_more_than_two_weeks() -> None:
    async with serve(app_with()) as agent:
        response = await agent.post("/v1/meal-plans/generate", json={"days": 15}, headers=AUTHED)

    assert response.status_code == 400
