"""Generated recipe sets and allergy profiles, and the independent check they are held to.

Shared by the allergy properties in test_retrieval.py (fake store) and
test_retrieval_postgres.py (the real query), so both are held to one
definition of "contains an allergen".

The vocabulary is built to collide: allergen terms in singular, regular
plural and capitalised forms, inside longer names ("Peanut butter", "king
prawns"), next to words that contain them without naming them ("butternut
squash", "coconut milk", "eggplant"), and safe words besides.
"""

import re
from dataclasses import dataclass

from hypothesis import strategies as st

from petra_agent.food_terms import expand_allergen

INGREDIENTS = [
    # Allergens and diet terms, as recipes print them.
    "Peanut butter", "peanuts", "Satay sauce", "walnuts", "Pine nuts", "almond flour",
    "king prawns", "Prawn", "crab sticks", "Mussels", "anchovies", "Anchovy paste", "cod",
    "salmon fillet", "Eggs", "egg yolk", "mayonnaise", "milk", "Cheddar", "double cream",
    "butter", "Greek yoghurt", "yogurt", "plain flour", "spaghetti", "noodles", "breadcrumbs",
    "soy sauce", "tofu", "sesame oil", "tahini", "bacon", "Chorizo", "chicken thighs",
    "beef mince", "celery sticks", "Kiwis", "mustard seeds", "honey",
    # Near misses: an allergen's letters inside a word that is not that allergen.
    "butternut squash", "coconut", "eggplant", "nutmeg", "chestnut mushrooms",
    # Safe.
    "rice", "red lentils", "tomatoes", "leeks", "spinach", "chickpeas", "garlic", "olive oil",
    "salt", "potatoes", "ginger", "lemon", "spring onions",
]  # fmt: skip

TITLE_WORDS = [
    "Curry", "Stew", "Salad", "Noodles", "Satay", "Prawn", "Nut roast", "Cheese", "Bake",
    "Soup", "Tofu", "Chicken", "Lentil", "Pesto", "Tart", "Eggs", "Fishcakes",
]  # fmt: skip

ALLERGIES = [
    "peanut", "Peanuts", "tree nuts", "nut allergy", "Shellfish", "no shellfish", "prawns",
    "fish", "anchovies", "dairy", "lactose intolerant", "Gluten", "coeliac", "egg", "eggs",
    "soy", "Sesame seeds", "pork", "celery", "mustard", "Kiwi fruit", "crab", "milk",
]  # fmt: skip

DIETS = ["vegan", "vegetarian", "pescatarian", "dairy-free", "gluten free", "halal", "keto"]

QUERIES = ["curry", "noodles", "something with prawns", "nut roast", "creamy pasta", "soup"]


@dataclass(frozen=True)
class GeneratedRecipe:
    title: str
    ingredients: tuple[str, ...]
    is_public: bool
    rating: int


@dataclass(frozen=True)
class Profile:
    allergies: tuple[str, ...]
    diets: tuple[str, ...]
    pantry: tuple[str, ...]
    query: str | None


recipes = st.builds(
    GeneratedRecipe,
    title=st.lists(st.sampled_from(TITLE_WORDS), min_size=1, max_size=2).map(" ".join),
    ingredients=st.lists(st.sampled_from(INGREDIENTS), min_size=1, max_size=5, unique=True).map(
        tuple
    ),
    is_public=st.booleans(),
    rating=st.integers(0, 3),
)

recipe_sets = st.lists(recipes, min_size=1, max_size=8)

profiles = st.builds(
    Profile,
    allergies=st.lists(st.sampled_from(ALLERGIES), min_size=1, max_size=3).map(tuple),
    diets=st.lists(st.sampled_from(DIETS), max_size=2).map(tuple),
    pantry=st.lists(st.sampled_from(INGREDIENTS), max_size=4).map(tuple),
    query=st.none() | st.sampled_from(QUERIES),
)


def _forms(term: str) -> list[str]:
    """``term`` and its regular plurals, written out independently of food_terms."""
    forms = [term, term + "s"]
    if re.search(r"(ch|sh|x|z|s|o)$", term):
        forms.append(term + "es")
    if re.search(r"[^aeiou]y$", term):
        forms.append(term[:-1] + "ies")
    return forms


def mentions(term: str, text: str) -> bool:
    """Whether ``text`` names ``term``, singular or plural, as a whole word, in any case."""
    alternatives = "|".join(re.escape(f) for f in _forms(term))
    return re.search(rf"\b({alternatives})\b", text, re.IGNORECASE) is not None


def allergen_in(allergies: tuple[str, ...], title: str, ingredients: tuple[str, ...]) -> str | None:
    """The first expanded allergen term the title or an ingredient names, if any."""
    for allergy in allergies:
        for term in expand_allergen(allergy):
            for text in (title, *ingredients):
                if mentions(term, text):
                    return f"{allergy!r} -> {term!r} in {text!r}"
    return None
