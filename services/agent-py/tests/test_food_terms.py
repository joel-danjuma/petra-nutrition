"""food_terms: the reference implementation's cases, then properties of the safety vocabulary.

The example tables are packages/food-measures/tests/ingredients.test.ts and
services/agent/tests/allergen-safety.test.ts, row for row, so the port is held
to the same answers as the TypeScript it replaces.
"""

import re

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from petra_agent.adapters.pg_retriever import word_pattern
from petra_agent.food_terms import (
    ALLERGEN_TERMS,
    DIET_EXCLUSIONS,
    STAPLES,
    allergen_spellings,
    blocked_spellings,
    covers,
    expand_allergen,
    expand_diet,
    ingredient_key,
    ingredient_terms,
    ingredient_words,
    is_staple,
    normalise,
    pantry_term_sets,
    same_ingredient,
    singular,
    spellings,
    term_spellings,
)

# ---------------------------------------------------------------- identity


@pytest.mark.parametrize(
    ("plural", "one"),
    [
        ("apples", "apple"),
        ("tomatoes", "tomato"),
        ("anchovies", "anchovy"),
        ("berries", "berry"),
        ("peaches", "peach"),
        ("radishes", "radish"),
        ("boxes", "box"),
        ("sausages", "sausage"),
        ("cheeses", "cheese"),
        ("olives", "olive"),
        ("chillies", "chilli"),
        ("leaves", "leaf"),
        ("peas", "pea"),
        ("glass", "glass"),
        ("couscous", "couscous"),
        ("asparagus", "asparagus"),
        ("bass", "bass"),
    ],
)
def test_singular(plural: str, one: str) -> None:
    assert singular(plural) == one


@pytest.mark.parametrize(
    ("name", "words"),
    [
        ("2 large free-range Eggs", ["egg"]),
        ("Tinned tomatoes", ["tinned", "tomato"]),
        ("Garlic cloves, crushed", ["garlic"]),
        ("Spinach (fresh)", ["spinach"]),
        ("Extra virgin olive oil", ["olive", "oil"]),
        ("to taste", []),
    ],
)
def test_ingredient_words(name: str, words: list[str]) -> None:
    assert ingredient_words(name) == words


@pytest.mark.parametrize(
    ("a", "b", "same", "covered"),
    [
        ("Apples", "apple", True, True),
        ("Olive oil", "sesame oil", False, False),
        ("Unsalted butter", "butter", True, True),
        ("Garlic", "garlic cloves", True, True),
        ("Olive oil", "extra virgin olive oil", True, True),
        ("Tinned tomatoes", "tomatoes", False, False),
        ("Tomatoes", "tinned tomatoes", False, True),
        ("Tomato puree", "tomatoes", False, False),
        ("Greek yoghurt", "greek salad", False, False),
        ("Lemon", "lemon juice", False, True),
        ("Garlic powder", "garlic", False, False),
        ("Dried basil", "fresh basil", False, False),
    ],
)
def test_same_ingredient_and_covers(a: str, b: str, same: bool, covered: bool) -> None:
    assert same_ingredient(a, b) is same
    assert covers(a, b) is covered


def test_an_empty_or_descriptor_only_name_covers_nothing_and_keys_as_itself() -> None:
    assert not covers("to taste", "salt")
    assert not covers("", "salt")
    assert ingredient_key("To taste") == "to taste"
    assert not same_ingredient("to taste", "as needed")


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("scallions", "spring onion"),
        ("green onions", "spring onions"),
        ("zucchini", "courgette"),
        ("eggplant", "aubergine"),
        ("cilantro", "coriander"),
        ("red chili", "red chillies"),
        ("Greek yogurt", "greek yoghurt"),
        ("garbanzo beans", "chickpeas"),
        ("chick peas", "chickpea"),
    ],
)
def test_synonyms_are_the_same_ingredient(a: str, b: str) -> None:
    assert same_ingredient(a, b)
    assert covers(a, b)


@pytest.mark.parametrize(
    "name",
    [
        "salt",
        "sea salt",
        "flaky sea salt",
        "olive oil",
        "extra virgin olive oil",
        "oil",
        "butter",
        "unsalted butter",
        "black pepper",
        "freshly ground black pepper",
        "dried oregano",
        "bay leaves",
        "chilli flakes",
        "garlic powder",
        "plain flour",
        "water",
    ],
)
def test_staples(name: str) -> None:
    assert is_staple(name)


@pytest.mark.parametrize(
    "name",
    [
        "garlic",
        "fresh basil",
        "red pepper",
        "peanut butter",
        "bell pepper",
        "sesame oil",
        "olives",
        "chicken breast",
        "to taste",
        "",
    ],
)
def test_not_staples(name: str) -> None:
    assert not is_staple(name)


def test_every_listed_staple_is_a_staple() -> None:
    assert all(is_staple(s) for s in STAPLES)


# ---------------------------------------------------------------- spellings


def test_spellings_are_singular_plural_and_synonyms() -> None:
    assert spellings("Apples") == ("apple", "apples")
    assert spellings("anchovy") == ("anchovy", "anchovys", "anchovies")
    assert "peaches" in spellings("peach")
    assert "tomatoes" in spellings("tomato")
    assert set(spellings("spring onion")) >= {"spring onions", "scallions", "green onion"}
    assert term_spellings(["", "  "]) == ()


def test_a_pantry_item_is_every_combination_of_its_terms_spellings() -> None:
    assert pantry_term_sets(["Olive oils", "to taste", "Scallions"]) == (
        ("olive", "oil"),
        ("olive", "oils"),
        ("olives", "oil"),
        ("olives", "oils"),
        ("spring onion",),
        ("spring onions",),
        ("scallion",),
        ("scallions",),
        ("green onion",),
        ("green onions",),
    )


# ---------------------------------------------------------------- allergens and diets


def test_an_allergy_expands_to_the_words_recipes_use() -> None:
    assert set(expand_allergen("dairy")) >= {"butter", "cheese", "cream", "parmesan", "yoghurt"}
    assert set(expand_allergen("Shellfish allergy")) >= {"prawn", "shellfish", "allergy"}
    # A literal allergy with no category is still blocked as itself.
    assert expand_allergen("celery") == ("celery",)


def test_expansion_over_blocks_where_the_reference_does() -> None:
    # KI-11: "peanut" contains "nut", and "eggplant" contains "egg".
    assert "walnut" in expand_allergen("peanut")
    assert "meringue" in expand_allergen("eggplant")
    # The spec's third example is wrong: "avocado" does not contain "cod", and
    # the TypeScript gives this same answer.
    assert expand_allergen("avocado") == ("avocado",)
    # "Nut allergy" pulls in peanut; coeliac pulls in gluten.
    assert "satay" in expand_allergen("tree nuts")
    assert "couscous" in expand_allergen("coeliac")


@pytest.mark.parametrize(
    ("diet", "expected"),
    [
        ("vegan", DIET_EXCLUSIONS["vegan"]),
        ("Plant based vegetarian", DIET_EXCLUSIONS["vegetarian"]),
        ("lacto-vegetarian", DIET_EXCLUSIONS["vegetarian"]),
        ("Dairy free", ALLERGEN_TERMS["dairy"]),
        ("glutenfree", ALLERGEN_TERMS["gluten"]),
        ("halal", ALLERGEN_TERMS["pork"]),
        ("keto", ()),
    ],
)
def test_a_diet_expands_to_what_it_excludes(diet: str, expected: tuple[str, ...]) -> None:
    assert expand_diet(diet) == expected


def test_every_single_word_term_survives_the_normaliser() -> None:
    # If the plural rule, a synonym or a preparation word ever turned a term
    # into something outside its own list, word-level checks would stop
    # matching it. ("yogurt" folds to "yoghurt", which is why both are listed.)
    for listed in ALLERGEN_TERMS.values():
        for term in (t for t in listed if " " not in t):
            assert len(normalise(term)) == 1
            assert normalise(term)[0] in listed


def test_diets_block_alongside_allergies_but_allergies_stand_alone() -> None:
    both = blocked_spellings(["peanut"], ["vegetarian"])
    alone = allergen_spellings(["peanut"])

    assert {"chickens", "peanuts"} <= both
    assert "peanuts" in alone and "chicken" not in alone


# ---------------------------------------------------------------- properties

# Allergy profiles as people type them: categories, items, plurals, phrases,
# case, and words that are not allergens at all.
ALLERGIES = [
    "peanut", "Peanuts", "tree nuts", "nut allergy", "Shellfish", "no shellfish", "prawns",
    "fish", "anchovies", "dairy", "lactose intolerant", "Gluten", "coeliac", "egg", "eggs",
    "soy", "Sesame seeds", "pork", "celery", "mustard", "Kiwi fruit", "crab", "milk",
]  # fmt: skip


def plural_like(term: str) -> st.SearchStrategy[str]:
    """``term`` as a recipe might print it: any case, singular or a regular plural."""
    forms = [term, term + "s"]
    if re.search(r"(ch|sh|x|z|s|o)$", term):
        forms.append(term + "es")
    if re.search(r"[^aeiou]y$", term):
        forms.append(term[:-1] + "ies")
    return st.sampled_from(forms).flatmap(
        lambda form: st.sampled_from([form, form.upper(), form.capitalize()])
    )


filler = st.sampled_from(["fresh", "king", "smoked", "tinned", "a", "of", "with", "2", "(diced)"])


def mentioning(term: str) -> st.SearchStrategy[str]:
    """An ingredient line that names ``term`` as a whole word, among other words."""
    around = st.lists(filler, max_size=2)
    return st.tuples(around, plural_like(term), around).map(
        lambda parts: " ".join([*parts[0], parts[1], *parts[2]])
    )


def _as_python(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern.replace(r"\y", r"\b"), re.IGNORECASE)


# No deadline: a correctness property, and a cold first example can be slow.
@settings(deadline=None)
@given(
    profile=st.lists(st.sampled_from(ALLERGIES), min_size=1, max_size=3),
    data=st.data(),
)
def test_any_line_naming_an_expanded_allergen_term_is_blocked(
    profile: list[str], data: st.DataObject
) -> None:
    term = data.draw(st.sampled_from(sorted({t for a in profile for t in expand_allergen(a)})))
    line = data.draw(mentioning(term))

    pattern = word_pattern(allergen_spellings(profile))

    assert pattern is not None
    assert _as_python(pattern).search(line), (profile, term, line)


# No deadline, as above.
@settings(deadline=None)
@given(
    profile=st.lists(st.sampled_from(ALLERGIES), max_size=3),
    diets=st.lists(
        st.sampled_from(["vegan", "vegetarian", "pescatarian", "halal", "keto"]), max_size=2
    ),
)
def test_adding_a_diet_never_unblocks_an_allergen(profile: list[str], diets: list[str]) -> None:
    assert allergen_spellings(profile) <= blocked_spellings(profile, diets)


@given(name=st.text(max_size=30))
def test_identity_takes_any_text(name: str) -> None:
    words = ingredient_words(name)

    assert all(re.fullmatch(r"[a-z]{2,}", w) for w in words)
    assert " ".join(ingredient_terms(name)) == " ".join(words)
    assert ingredient_key(name) == (" ".join(words) or name.strip().lower())
