"""Enrichment (spec 3.5): validated output, step tips, and grounded nutrition."""

import json
from dataclasses import replace
from typing import Any

import pytest

from fakes import FakeFoodDatabase, FakeLLM
from harness import AUTHED, app_with, capture_logs, serve
from petra_agent.enrich import RecipeToEnrich, enrich_recipe, step_tips
from petra_agent.nutrition.analyse import IngredientLine
from petra_agent.ports import FoodMacros, FoodMatch, ProviderUnavailable
from petra_agent.structured import StructuredOutputError

LEEKS = FoodMatch(
    FoodMacros(61, 1.5, 14.2, 0.3, fiber=1.8, sodium=20), "usda", "Leeks, raw", 169246, None, 1.0,
    "FDC SR Legacy 2019-04-01",
)  # fmt: skip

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


async def test_a_valid_answer_with_resolvable_ingredients_gets_grounded_macros() -> None:
    llm = FakeLLM(answer())

    with capture_logs() as logs:
        result = await enrich_recipe(RECIPE, llm, FakeFoodDatabase({"leeks": LEEKS}))

    assert (result.prep_time, result.cook_time, result.difficulty) == (10, 25, "EASY")
    # 400 g leeks + 30 g butter, over two servings, from the database and the staples table.
    assert result.nutrition is not None and result.breakdown is not None
    assert result.nutrition.calories == round((61 * 4 + 717 * 0.3) / 2)
    assert not result.breakdown.estimated
    assert result.step_tips[0].step == 1 and len(result.step_tips) == 1
    [line] = [e for e in logs if e["event"] == "enrich response"]
    assert (line["prompt_id"], line["prompt_version"], line["model_id"]) == (
        "enrich",
        2,
        "fake-llm",
    )
    assert (line["nutrition"], line["nutrition_estimated"]) == ("grounded", False)


async def test_the_pinned_prompt_no_longer_asks_the_model_for_macros() -> None:
    llm = FakeLLM(answer())

    await enrich_recipe(RECIPE, llm, FakeFoodDatabase({"leeks": LEEKS}))

    [(_, messages)] = [c for c in llm.calls if c[0] == "enrich"]
    assert "nutrition" not in messages[0].content.lower()


async def test_a_models_macros_are_ignored_even_if_it_volunteers_them() -> None:
    llm = FakeLLM(answer(nutrition={"calories": 999, "protein": 1, "carbs": 1, "fat": 1}))

    result = await enrich_recipe(RECIPE, llm, FakeFoodDatabase({"leeks": LEEKS}))

    assert result.nutrition is not None and result.nutrition.calories != 999


async def test_an_unmatched_ingredient_keeps_the_grounded_totals_flagged_estimated() -> None:
    # The leeks are unknown; the butter comes from the staples table.
    result = await enrich_recipe(RECIPE, FakeLLM(answer()), FakeFoodDatabase({}))

    assert result.nutrition is not None and result.breakdown is not None
    assert result.nutrition.calories == round(717 * 0.3 / 2)
    assert result.breakdown.estimated
    assert [i.reason for i in result.breakdown.items] == ["no_match", None]


async def test_a_failed_lookup_is_flagged_estimated_with_its_reason() -> None:
    db = FakeFoodDatabase({}, failing=["leeks"])

    result = await enrich_recipe(RECIPE, FakeLLM(answer()), db)

    assert result.breakdown is not None and result.breakdown.estimated
    assert result.breakdown.items[0].reason == "lookup_failed"


async def test_nothing_matched_means_no_nutrition_rather_than_zeros() -> None:
    recipe = replace(RECIPE, ingredients=(IngredientLine("leeks", 400, "g"),))

    result = await enrich_recipe(recipe, FakeLLM(answer()), FakeFoodDatabase({}))

    assert result.nutrition is None
    assert result.breakdown is not None and result.breakdown.counted == 0


async def test_a_crashed_calculation_costs_the_nutrition_not_the_enrichment() -> None:
    class Broken(FakeFoodDatabase):
        async def lookup(self, ingredient_name: str) -> FoodMatch | None:
            raise RuntimeError("bug")

    result = await enrich_recipe(RECIPE, FakeLLM(answer()), Broken({}))

    assert (result.nutrition, result.breakdown, result.prep_time) == (None, None, 10)


@pytest.mark.parametrize(
    "bad",
    [
        {"prepTime": 600},
        {"cookTime": -1},
        {"difficulty": "EXTREME"},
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
    assert data["nutrition"]["estimated"] is False
    breakdown = data["nutritionBreakdown"]
    assert (breakdown["estimated"], breakdown["calculation"]) == (False, "grounded-v1")
    assert breakdown["datasets"] == ["FDC SR Legacy 2019-04-01"]
    assert breakdown["items"][0] == {
        "ingredient": "leeks",
        "grams": 400,
        "source": "usda",
        "matchedAs": "Leeks, raw",
        "fdcId": 169246,
        "matchConfidence": 1.0,
        "datasetVersion": "FDC SR Legacy 2019-04-01",
    }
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


async def test_the_route_answers_null_nutrition_when_nothing_matched() -> None:
    app = app_with(llm=FakeLLM(by_role={"enrich": answer()}), foods=FakeFoodDatabase({}))

    async with serve(app) as agent:
        response = await agent.post("/v1/recipes/enrich", json=BODY, headers=AUTHED)

    data = response.json()["data"]
    assert data["nutrition"] is None
    assert data["nutritionBreakdown"]["items"][0]["reason"] == "no_match"


async def test_the_nutrition_route_returns_the_grounded_breakdown_alone() -> None:
    llm = FakeLLM()
    app = app_with(llm=llm, foods=FakeFoodDatabase({"leeks": LEEKS}))
    body = {
        "servings": 2,
        "ingredients": [
            {"name": "leeks", "amount": 400, "unit": "g"},
            {"name": "unobtainium", "amount": 5, "unit": "g"},
        ],
    }

    async with serve(app) as agent:
        response = await agent.post("/v1/recipes/nutrition", json=body, headers=AUTHED)

    assert response.status_code == 200
    breakdown = response.json()["data"]["breakdown"]
    assert breakdown["perServing"]["calories"] == round(61 * 4 / 2)
    assert breakdown["estimated"] is True
    assert [i["source"] for i in breakdown["items"]] == ["usda", "unresolved"]
    assert llm.calls == []  # nothing here needed a model


async def test_the_nutrition_route_refuses_an_unknown_field() -> None:
    body = {"servings": 2, "ingredients": [], "title": "x"}

    async with serve(app_with()) as agent:
        response = await agent.post("/v1/recipes/nutrition", json=body, headers=AUTHED)

    assert response.status_code == 400
