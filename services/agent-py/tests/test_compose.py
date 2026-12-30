"""The composed recipe's check: what it refuses, and that no blocked food gets past it."""

import copy
from dataclasses import replace
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from fakes import FakeRetriever, hydrated
from petra_agent.chat.compose import Brief, RecipeDraft, find_sources, recipe_problems
from petra_agent.chat.matching import is_dish, satisfies
from petra_agent.chat.request import RecipeRequest
from petra_agent.chat.turn import Message, Turn
from petra_agent.food_terms import Restrictions, expand_allergen
from petra_agent.retrieval import RecipeRetrieval, RetrievalRequest
from recipe_strategies import ALLERGIES, mentions

NOTHING = Restrictions.of([], [])
BRIEF = Brief(must_use=("chicken", "rice"), restrictions=NOTHING)

GOOD: dict[str, Any] = {
    "title": "Chicken rice",
    "servings": 2,
    "prepTime": 5,
    "cookTime": 20,
    "ingredients": [
        {"name": "chicken thighs", "amount": 300, "unit": "g"},
        {"name": "basmati rice", "amount": 150, "unit": "g"},
        {"name": "garlic", "amount": 2, "unit": "cloves"},
    ],
    "instructions": [
        {"instruction": "Mince the garlic and fry it with the chicken for ten minutes."},
        {"instruction": "Add the rice and water, cover, and simmer until tender."},
    ],
}


def draft(**changes: Any) -> RecipeDraft:
    return RecipeDraft.model_validate({**copy.deepcopy(GOOD), **changes})


def with_ingredient(name: str, step: str | None = None) -> RecipeDraft:
    recipe = copy.deepcopy(GOOD)
    recipe["ingredients"].append({"name": name, "amount": 1, "unit": "tbsp"})
    recipe["instructions"].append({"instruction": step or f"Stir in the {name} at the end."})
    return RecipeDraft.model_validate(recipe)


def test_a_sound_recipe_has_no_problems() -> None:
    assert recipe_problems(draft(), BRIEF) == []
    # "Mince the garlic" is not meat.
    assert recipe_problems(draft(), replace(BRIEF, restrictions=NOTHING)) == []


def test_everyday_wording_is_not_a_problem() -> None:
    called_noodles = with_ingredient("spaghetti", "Toss the noodles through at the end.")
    gathered = with_ingredient("tenderstem broccoli", "Add the greens for three minutes.")

    assert recipe_problems(called_noodles, BRIEF) == []
    assert recipe_problems(gathered, BRIEF) == []


@pytest.mark.parametrize(
    ("changes", "says"),
    [
        ({"title": "Chicken rice with mushrooms"}, "mushroom is used but not in the ingredients"),
        ({"servings": 4}, None),
        ({"prepTime": 0, "cookTime": 0}, "real minutes"),
        (
            {"instructions": [{"instruction": "Cook the chicken well."}] * 2},
            "'basmati rice' is listed but no step uses it",
        ),
    ],
)
def test_what_is_wrong_is_said(changes: dict[str, Any], says: str | None) -> None:
    problems = recipe_problems(draft(**changes), BRIEF)

    assert problems == [] if says is None else any(says in p for p in problems)


def test_what_they_asked_for_is_held_to() -> None:
    brief = Brief(("tofu",), NOTHING, servings=4, max_minutes=20)

    problems = " ".join(recipe_problems(draft(), brief))

    assert "'tofu' was asked for" in problems
    assert "servings must be 4" in problems
    assert "20 minutes or less" in problems


def test_cooking_from_the_pantry_adds_nothing_to_buy() -> None:
    brief = replace(BRIEF, only=("chicken", "rice", "garlic"))

    assert recipe_problems(draft(), brief) == []
    assert recipe_problems(with_ingredient("butter"), brief) == []
    [problem] = recipe_problems(with_ingredient("saffron"), brief)
    assert "'saffron' is not something the cook has" in problem


PLACES = ["ingredient", "title", "step", "note", "tip"]


# No deadline: a correctness property, and a cold first example can be slow.
@settings(deadline=None)
@given(allergy=st.sampled_from(ALLERGIES), place=st.sampled_from(PLACES), data=st.data())
def test_an_allergen_anywhere_in_the_recipe_is_refused(
    allergy: str, place: str, data: st.DataObject
) -> None:
    restrictions = Restrictions.of([allergy], ["gluten-free"])
    term = data.draw(st.sampled_from(sorted(set(expand_allergen(allergy)) & restrictions.blocked)))
    recipe = copy.deepcopy(GOOD)
    if place == "ingredient":
        recipe["ingredients"].append({"name": f"chopped {term}", "amount": 1, "unit": ""})
    elif place == "title":
        recipe["title"] += f" with {term}"
    elif place == "step":
        recipe["instructions"][1]["instruction"] += f" Scatter over {term}."
    elif place == "note":
        recipe["zeroWasteNote"] = f"Leftovers go well with {term}."
    else:
        recipe["instructions"][0]["tip"] = f"A little {term} helps."

    problems = recipe_problems(RecipeDraft.model_validate(recipe), Brief((), restrictions))

    assert any("must avoid" in p for p in problems), (allergy, term, place)


GLUTEN_FOODS = ["pasta", "Penne", "bread", "soy sauce", "noodles", "flour", "barley", "couscous"]


@settings(deadline=None)
@given(
    allergy=st.sampled_from(ALLERGIES),
    food=st.sampled_from(GLUTEN_FOODS),
    qualified=st.booleans(),
)
def test_gluten_free_excuses_gluten_and_nothing_else(
    allergy: str, food: str, qualified: bool
) -> None:
    name = f"gluten-free {food}" if qualified else food
    problems = recipe_problems(
        with_ingredient(name), Brief((), Restrictions.of([allergy], ["gluten-free"]))
    )
    refused = any("must avoid" in p for p in problems)

    grain = food in ("barley", "couscous")
    # The allergy's own words, checked without the code under test's exception.
    about_gluten = allergy in ("Gluten", "coeliac")
    allergic = not about_gluten and any(mentions(t, food) for t in expand_allergen(allergy))
    if not qualified or grain or allergic:
        assert refused, (allergy, name)
    elif about_gluten:
        assert not refused, (allergy, name)


# ---------------------------------------------------------------- sources


TURN = Turn((Message("user", "chicken and pasta stir-fry"),), "u1")
REQUEST = RecipeRequest(wants_recipe=True, ingredients=("chicken", "pasta"), dish="stir-fry")


async def pool(*recipes: Any) -> Any:
    retrieval = RecipeRetrieval(FakeRetriever(*recipes))
    return await retrieval.search(RetrievalRequest(query="x", limit=20))


async def test_each_source_brings_a_part_the_others_lack() -> None:
    found = await pool(
        hydrated("roast", "Roast chicken", "chicken", "lemon"),
        hydrated("stir", "Chicken stir-fry", "chicken", "ginger"),
        hydrated("penne", "Tomato penne", "penne", "tomatoes"),
        hydrated("beef", "Beef stir-fry", "beef"),
    )

    chosen = await find_sources(TURN, REQUEST, NOTHING, found, RecipeRetrieval(FakeRetriever()))

    # The stir-fry covers two parts, so the roast is not needed.
    assert [r.id for r in chosen] == ["stir", "penne"]


async def test_a_part_the_search_missed_is_searched_for_and_checked() -> None:
    elsewhere = FakeRetriever(
        hydrated("satay", "Satay linguine", "linguine", "peanuts"),
        hydrated("ling", "Lemon linguine", "linguine", "lemon"),
    )
    found = await pool(hydrated("stir", "Chicken stir-fry", "chicken"))

    chosen = await find_sources(
        TURN, REQUEST, Restrictions.of(["peanut"], []), found, RecipeRetrieval(elsewhere)
    )

    assert [r.id for r in chosen] == ["stir", "ling"]
    assert [q.text for q in elsewhere.queries] == ["pasta"]


async def test_a_failed_part_costs_only_that_part() -> None:
    broken = FakeRetriever()
    broken.fail = RuntimeError("gone")
    found = await pool(hydrated("stir", "Chicken stir-fry", "chicken"))

    chosen = await find_sources(TURN, REQUEST, NOTHING, found, RecipeRetrieval(broken))

    assert [r.id for r in chosen] == ["stir"]


# ---------------------------------------------------------------- matching


@pytest.mark.parametrize(
    ("wanted", "name", "yes"),
    [
        ("pasta", "linguine", True),
        ("pasta", "gluten-free penne", True),
        ("gluten-free pasta", "gluten-free penne", True),
        ("gluten-free pasta", "penne", False),
        ("chicken", "boneless chicken breasts", True),
        ("chicken", "chicken stock", False),
        ("chicken stock", "chicken stock", True),
        ("rice", "rice vinegar", False),
        ("pepper", "ground black pepper", False),
        ("bell pepper", "red bell peppers", True),
        ("fish", "salmon fillet", True),
        ("courgette", "zucchini", True),
        ("", "rice", False),
    ],
)
def test_satisfies(wanted: str, name: str, yes: bool) -> None:
    assert satisfies(wanted, name) is yes


@pytest.mark.parametrize(
    ("dish", "title", "cuisine", "yes"),
    [
        ("stir-fry", "Beef stir fry", None, True),
        ("stir-fry", "Stir-fried greens", None, True),
        ("thai curry", "Green curry", "Thai", True),
        ("curry", "Lentil soup", None, False),
        ("pasta", "Penne with peas", None, True),
        ("Italian", "Risotto", "Italian", True),
    ],
)
async def test_is_dish(dish: str, title: str, cuisine: str | None, yes: bool) -> None:
    [recipe] = await pool(hydrated("r", title, "rice", cuisine=cuisine))

    assert is_dish(dish, recipe) is yes
