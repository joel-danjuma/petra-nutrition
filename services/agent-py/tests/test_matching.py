"""match_confidence: the score stored with every grounded nutrition match."""

import pytest
from hypothesis import given
from hypothesis import strategies as st

from petra_agent.food_terms import ingredient_words
from petra_agent.nutrition.matching import (
    MIN_MATCH_CONFIDENCE,
    NEUTRAL_DESCRIPTORS,
    match_confidence,
)


@pytest.mark.parametrize(
    ("ingredient", "description", "expected"),
    [
        ("chickpeas", "Chickpeas, NFS", 1.0),
        ("chickpeas", "Chickpeas, puffed", 0.85),
        ("spring onions", "Onions, spring or scallions (includes tops and bulb), raw", 1.0),
        ("scallions", "Onions, spring or scallions, raw", 1.0),
        ("leeks", "Leeks, (bulb and lower leaf-portion), raw", 1.0),
        ("chicken breast", "Chicken, broilers or fryers, breast, meat only, cooked, roasted", 1.0),
        ("2 large free-range eggs", "Egg, whole, raw, fresh", 1.0),
    ],
)
def test_right_foods_score_high(ingredient: str, description: str, expected: float) -> None:
    assert match_confidence(ingredient, description) == expected


@pytest.mark.parametrize(
    ("ingredient", "description"),
    [
        # The wrong cut: half the name, and the row names something else.
        ("chicken thigh", "Chicken, broilers or fryers, breast, meat only, raw"),
        ("coconut milk", "Milk, whole, 3.25% milkfat"),
        ("tomato", "Potatoes, baked"),
    ],
)
def test_wrong_foods_fall_under_the_threshold(ingredient: str, description: str) -> None:
    assert match_confidence(ingredient, description) < MIN_MATCH_CONFIDENCE


def test_a_processed_form_scores_below_the_plain_food() -> None:
    plain = match_confidence("chickpeas", "Chickpeas (garbanzo beans), mature seeds, raw")
    flour = match_confidence("chickpeas", "Chickpea flour (besan)")
    assert plain > flour


def test_no_significant_words_scores_zero() -> None:
    assert match_confidence("a pinch of", "Salt, table") == 0.0
    assert match_confidence("", "Salt, table") == 0.0


# ---------------------------------------------------------------- properties

WORD = st.sampled_from(
    [
        "leek",
        "chicken",
        "breast",
        "thigh",
        "rice",
        "lentil",
        "carrot",
        "puffed",
        "flour",
        "juice",
        "cheddar",
        "spinach",
        "raw",
        "nfs",
        "drained",
    ]
)
NAME = st.lists(WORD, min_size=1, max_size=5).map(" ".join)


@given(NAME, NAME)
def test_the_score_is_between_zero_and_one(ingredient: str, description: str) -> None:
    assert 0.0 <= match_confidence(ingredient, description) <= 1.0


@given(NAME)
def test_a_name_matches_itself_fully(name: str) -> None:
    # Unless it is only descriptors, which name no food at all.
    words = set(ingredient_words(name))
    if words and not words <= NEUTRAL_DESCRIPTORS:
        assert match_confidence(name, name) == 1.0


@given(NAME, NAME, st.sampled_from(["puffed", "flour", "juice", "cheddar"]))
def test_an_extra_food_word_never_raises_the_score(
    ingredient: str, description: str, extra: str
) -> None:
    before = match_confidence(ingredient, description)
    after = match_confidence(ingredient, f"{description} {extra}")
    assert after <= before or extra in ingredient_words(ingredient)


@given(NAME, NAME, st.sampled_from(sorted(NEUTRAL_DESCRIPTORS)))
def test_a_neutral_descriptor_never_changes_the_score(
    ingredient: str, description: str, descriptor: str
) -> None:
    if descriptor in ingredient_words(ingredient):
        return
    assert match_confidence(ingredient, f"{description} {descriptor}") == match_confidence(
        ingredient, description
    )


@given(NAME, NAME)
def test_naming_half_the_ingredient_or_less_never_passes(ingredient: str, description: str) -> None:
    wanted = set(ingredient_words(ingredient))
    shared = wanted & set(ingredient_words(description))
    if wanted and len(shared) * 2 <= len(wanted):
        assert match_confidence(ingredient, description) < MIN_MATCH_CONFIDENCE
