"""analyse() and the staples table, over FakeFoodDatabase and FakeLLM (spec 4.7)."""

import json

import pytest

from fakes import FakeFoodDatabase, FakeLLM
from petra_agent.food_measures import to_grams, unit_weight_for
from petra_agent.nutrition.analyse import IngredientLine, analyse, js_round, scale_macros
from petra_agent.nutrition.staples import is_not_eaten, normalise_food_key, staple_macros
from petra_agent.ports import FoodMacros, FoodMatch, ProviderUnavailable

LEEK = FoodMatch(FoodMacros(61, 1.5, 14.2, 0.3, fiber=1.8, sodium=20), "usda", "Leeks, raw", 169246)
CHICKEN = FoodMatch(
    FoodMacros(120, 22.5, 0, 2.6, sodium=45), "usda", "Chicken, breast, raw", 171477
)


def foods(**more: FoodMatch) -> FakeFoodDatabase:
    return FakeFoodDatabase({"leeks": LEEK, "chicken breasts": CHICKEN, **more})


def line(name: str, amount: float, unit: str = "") -> IngredientLine:
    return IngredientLine(name, amount, unit)


# ---------------------------------------------------------------- measures and staples


@pytest.mark.parametrize(
    ("name", "amount", "unit", "grams", "basis"),
    [
        ("flour", 1, "cup", 240 * 0.53, "volume"),
        ("olive oil", 2, "tbsp", 2 * 15 * 0.92, "volume"),
        ("leeks", 800, "g", 800, "mass"),
        ("chicken breasts", 2, "", 348, "count"),
        ("garlic", 3, "cloves", 9, "count"),
    ],
)
def test_to_grams(name: str, amount: float, unit: str, grams: float, basis: str) -> None:
    result = to_grams(name, amount, unit)

    assert result.grams == pytest.approx(grams)
    assert result.basis == basis


@pytest.mark.parametrize(("name", "amount"), [("kohlrabi", 2), ("salt", 0), ("salt", -1)])
def test_what_cannot_be_read_is_unresolved_not_zero(name: str, amount: float) -> None:
    assert to_grams(name, amount, "").grams is None


def test_the_most_specific_unit_weight_wins() -> None:
    weight = unit_weight_for("cherry tomatoes")

    assert weight is not None and (weight.key, weight.grams) == ("cherry tomato", 17)


@pytest.mark.parametrize(
    ("name", "matched_as"),
    [
        ("extra virgin olive oil", "Oil, olive, salad or cooking"),
        ("unsalted butter", "Butter, salted"),
        ("freshly ground black pepper", "Spices, pepper, black"),
        ("sweet smoked paprika", "Spices, paprika"),
        ("flaky sea salt", "Salt, table"),
    ],
)
def test_staples_resolve_locally(name: str, matched_as: str) -> None:
    match = staple_macros(name)

    assert match is not None and match.matched_as == matched_as


@pytest.mark.parametrize("name", ["peanut butter", "almond flour", "butter beans", "garlic", ""])
def test_a_one_word_staple_never_matches_as_a_suffix(name: str) -> None:
    assert staple_macros(name) is None


def test_water_is_not_eaten_but_watercress_is() -> None:
    assert is_not_eaten("Boiling water") and is_not_eaten(" water ")
    assert not is_not_eaten("watercress") and not is_not_eaten("coconut water")


def test_food_keys_are_lower_case_singular_and_unpunctuated() -> None:
    assert normalise_food_key("  Chicken Breasts!! ") == "chicken breast"


def test_rounding_is_javascripts() -> None:
    assert (js_round(2.5), js_round(-2.5), js_round(0.25, 1)) == (3, -2, 0.3)


# ---------------------------------------------------------------- analyse


async def test_a_fully_resolved_dish_is_high_confidence_and_summed_in_code() -> None:
    lines = [line("leeks", 400, "g"), line("chicken breasts", 2), line("olive oil", 2, "tbsp")]

    result = await analyse(lines, 4, foods())

    oil_g = 2 * 15 * 0.92
    expected = (61 * 4 + 120 * 3.48 + 884 * oil_g / 100) / 4
    assert result.confidence == "high"
    assert result.per_serving.calories == js_round(expected)
    assert result.per_serving.sodium == js_round((20 * 4 + 45 * 3.48) / 4)
    assert [(i.ingredient, i.source) for i in result.items] == [
        ("leeks", "usda"),
        ("chicken breasts", "usda"),
        ("olive oil", "usda"),
    ]
    assert result.items[1].assumption == "one chicken breast at about 174g"


async def test_a_line_that_cannot_be_counted_makes_it_low_and_shows_the_gap() -> None:
    result = await analyse(
        [line("leeks", 400, "g"), line("mystery spice", 1, "sachet")], 2, foods()
    )

    assert result.confidence == "low"
    assert result.items[1].source == "unresolved"


async def test_drained_water_is_excluded_not_unresolved() -> None:
    result = await analyse([line("leeks", 400, "g"), line("water", 2, "l")], 2, foods())

    assert result.confidence == "high"
    assert (result.items[1].source, result.items[1].grams) == ("excluded", 2000)


async def test_an_unknown_count_is_weighed_by_the_model_once_and_marked_medium() -> None:
    llm = FakeLLM(json.dumps({"grams": [{"name": "kohlrabi", "gramsEach": 250.4}]}))

    result = await analyse([line("kohlrabi", 2)], 1, foods(kohlrabi=LEEK), llm)

    assert [role for role, _ in llm.calls] == ["nutrition"]
    assert result.confidence == "medium"
    assert result.items[0].grams == pytest.approx(500.8)
    assert result.items[0].assumption == "one kohlrabi estimated at about 250g"


@pytest.mark.parametrize("each", [0, -5, 2001])
async def test_an_implausible_model_weight_is_ignored(each: float) -> None:
    llm = FakeLLM(json.dumps({"grams": [{"name": "kohlrabi", "gramsEach": each}]}))

    result = await analyse([line("kohlrabi", 2)], 1, foods(kohlrabi=LEEK), llm)

    assert result.items[0].source == "unresolved"


async def test_a_failed_weight_call_leaves_lines_unresolved_not_zero() -> None:
    llm = FakeLLM(ProviderUnavailable("down"))

    result = await analyse([line("kohlrabi", 2), line("leeks", 100, "g")], 1, foods(), llm)

    assert result.confidence == "low"
    assert result.items[0].source == "unresolved"
    assert result.per_serving.calories == 61


async def test_a_database_that_could_not_be_asked_leaves_that_line_unresolved() -> None:
    db = FakeFoodDatabase({"leeks": LEEK}, failing=["chicken breasts"])

    result = await analyse([line("leeks", 100, "g"), line("chicken breasts", 1)], 1, db)

    assert result.confidence == "low"
    assert [i.source for i in result.items] == ["usda", "unresolved"]


async def test_servings_round_and_never_fall_below_one() -> None:
    lines = [line("leeks", 100, "g")]

    assert (await analyse(lines, 0, foods())).servings == 1
    assert (await analyse(lines, 2.5, foods())).servings == 3


def test_scaling_is_per_100_grams() -> None:
    scaled = scale_macros(FoodMacros(200, 10, 20, 5, sodium=100), 250)

    assert (scaled.calories, scaled.protein, scaled.sodium, scaled.fiber) == (500, 25, 250, None)
