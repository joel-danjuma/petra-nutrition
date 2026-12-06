"""Enrichment (spec 3.5): validated output, step tips, and computed nutrition."""

import json
from typing import Any

import pytest

from fakes import FakeFoodDatabase, FakeLLM
from harness import AUTHED, app_with, capture_logs, serve
from petra_agent.enrich import RecipeToEnrich, enrich_recipe, step_tips
from petra_agent.nutrition.analyse import IngredientLine
from petra_agent.ports import FoodMacros, FoodMatch, ProviderUnavailable
from petra_agent.structured import StructuredOutputError

LEEKS = FoodMatch(FoodMacros(61, 1.5, 14.2, 0.3, fiber=1.8, sodium=20), "usda", "Leeks, raw")

RECIPE = RecipeToEnrich(
    title="Leek soup",
    cuisine=None,
    servings=2,
    ingredients=(IngredientLine("leeks", 400, "g"), IngredientLine("butter", 30, "g")),
    instructions=((1, "Soften the leeks in butter."), (2, "Add stock and simmer.")),
)


def answer(**changes: Any) -> str:
    base: dict[str, Any] = {
        "prepTime": 10,
        "cookTime": 25,
        "difficulty": "easy",
        "nutrition": {"calories": 250, "protein": 3, "carbs": 15, "fat": 14, "fiber": 2},
        "safetyNote": "Simmer the soup for a full five minutes before serving.",
        "zeroWasteNote": "Fry the dark green leek tops and scatter them on top.",
        "stepTips": [
            {"step": 1, "tip": "Cook the leeks low so they sweeten without browning."},
            {"step": 7, "tip": "This step does not exist in the recipe at all."},
            {"step": 2, "tip": "Short"},
        ],
    }
    base.update(changes)
    return json.dumps(base)


async def test_a_valid_answer_with_resolvable_ingredients_gets_computed_macros() -> None:
    llm = FakeLLM(answer())

    with capture_logs() as logs:
        result = await enrich_recipe(RECIPE, llm, FakeFoodDatabase({"leeks": LEEKS}))

    assert (result.prep_time, result.cook_time, result.difficulty) == (10, 25, "EASY")
    # 400 g leeks + 30 g butter, over two servings, from the database and the staples table.
    assert result.nutrition_source == "computed"
    assert result.calories == round((61 * 4 + 717 * 0.3) / 2)
    assert result.step_tips[0].step == 1 and len(result.step_tips) == 1
    [line] = [e for e in logs if e["event"] == "enrich response"]
    assert (line["prompt_id"], line["prompt_version"], line["model_id"]) == (
        "enrich",
        1,
        "fake-llm",
    )


async def test_the_models_estimate_stays_when_an_ingredient_cannot_be_resolved() -> None:
    result = await enrich_recipe(RECIPE, FakeLLM(answer()), FakeFoodDatabase({}))

    assert (result.nutrition_source, result.calories, result.fiber) == ("model", 250, 2)


async def test_the_models_estimate_stays_when_the_lookup_fails() -> None:
    db = FakeFoodDatabase({}, failing=["leeks"])

    result = await enrich_recipe(RECIPE, FakeLLM(answer()), db)

    assert result.nutrition_source == "model"


@pytest.mark.parametrize(
    "bad",
    [
        {"prepTime": 600},
        {"cookTime": -1},
        {"difficulty": "EXTREME"},
        {"nutrition": {"calories": 4000, "protein": 1, "carbs": 1, "fat": 1}},
        {"nutrition": {"calories": 400, "protein": 1, "carbs": 1}},
        {"safetyNote": "Be careful."},
    ],
)
async def test_an_implausible_answer_is_repaired_once(bad: dict[str, Any]) -> None:
    llm = FakeLLM(answer(**bad), answer())

    result = await enrich_recipe(RECIPE, llm, FakeFoodDatabase({}))

    assert result.prep_time == 10
    assert len([c for c in llm.calls if c[0] == "enrich"]) == 2


async def test_two_implausible_answers_never_reach_the_caller() -> None:
    llm = FakeLLM(answer(prepTime=900), answer(prepTime=901))

    with pytest.raises(StructuredOutputError):
        await enrich_recipe(RECIPE, llm, FakeFoodDatabase({}))


def test_step_tips_keep_three_real_steps_with_something_to_say() -> None:
    raw: list[Any] = [{"step": s, "tip": f"Useful tip number {s} here."} for s in (1, 2, 2.0, 3, 4)]
    raw += [
        {"step": 1.5, "tip": "Not a whole step number."},
        "nonsense",
        {"step": True, "tip": "x" * 20},
    ]

    tips = step_tips(raw, step_count=4)

    assert [t.step for t in tips] == [1, 2, 2]


def test_negative_optional_macros_are_dropped_not_rejected() -> None:
    from petra_agent.enrich import DraftNutrition

    n = DraftNutrition.model_validate(
        {"calories": 1, "protein": 1, "carbs": 1, "fat": 1, "sugar": -3, "sodium": "lots"}
    )

    assert (n.sugar, n.sodium) == (None, None)


# ---------------------------------------------------------------- the route

BODY = {
    "title": "Leek soup",
    "servings": 2,
    "ingredients": [{"name": "leeks", "amount": 400, "unit": "g"}],
    "instructions": [
        {"step": 1, "instruction": "Soften the leeks."},
        {"step": 2, "instruction": "Simmer."},
    ],
}


async def test_the_route_returns_the_contract_shape() -> None:
    app = app_with(
        llm=FakeLLM(by_role={"enrich": answer()}), foods=FakeFoodDatabase({"leeks": LEEKS})
    )

    async with serve(app) as agent:
        response = await agent.post("/v1/recipes/enrich", json=BODY, headers=AUTHED)

    data = response.json()["data"]
    assert response.status_code == 200
    assert data["difficulty"] == "EASY"
    assert data["nutrition"]["calories"] == round(61 * 4 / 2)
    assert data["stepTips"] == [
        {"step": 1, "tip": "Cook the leeks low so they sweeten without browning."}
    ]


@pytest.mark.parametrize(
    ("llm", "status"),
    [
        (FakeLLM(by_role={"enrich": "not json"}), 503),
        (FakeLLM(ProviderUnavailable("AI service is currently unavailable")), 503),
    ],
)
async def test_the_route_reports_a_model_that_cannot_answer(llm: FakeLLM, status: int) -> None:
    async with serve(app_with(llm=llm)) as agent:
        response = await agent.post("/v1/recipes/enrich", json=BODY, headers=AUTHED)

    assert response.status_code == status
    assert response.json()["error"]["code"] == "AI_UNAVAILABLE"
