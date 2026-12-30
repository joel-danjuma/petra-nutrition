"""Does a library recipe answer this request? Pure functions, no model.

A recipe is offered only when it uses everything the cook named, is the kind
of dish they asked for, fits their time limit, and names nothing they must not
eat. Strict on purpose: someone who names chicken and pasta is describing one
dish, and a recipe with half of it is a different dish. When nothing fits, the
near misses are what compose builds a new dish from.
"""

import re
from collections.abc import Iterable, Mapping, Sequence

from petra_agent.chat.request import RecipeRequest
from petra_agent.food_terms import (
    FAMILIES,
    Restrictions,
    covers,
    family_words,
    ingredient_words,
    is_staple,
    singular,
)
from petra_agent.ports import RecipeDocument
from petra_agent.retrieval import RetrievedRecipe

MAX_CARDS = 3
# "What can I make with what I have?" is answered by a dish that is mostly in,
# or that is one or two items away.
MIN_PANTRY_COVERAGE = 0.5
MAX_MISSING = 2

# Made from a food without being it: chicken stock is not chicken.
_DERIVED = frozenset(
    [
        "stock",
        "broth",
        "bouillon",
        "cube",
        "gravy",
        "seasoning",
        "vinegar",
        "wine",
        "oil",
        "sauce",
        "milk",
        "flour",
        "paste",
        "puree",
        "powder",
        "extract",
        "essence",
        "noodle",
    ]
)


def satisfies(wanted: str, name: str) -> bool:
    """Whether ``name`` is the food ``wanted`` asks for: penne is pasta, stock is not chicken."""
    asked, given = set(ingredient_words(wanted)), set(ingredient_words(name))
    if not asked or (is_staple(name) and not is_staple(wanted)):
        return False
    if (given & _DERIVED) - asked:
        return False
    return covers(wanted, name) or asked <= family_words(given)


def uses(wanted: str, recipe: RetrievedRecipe) -> bool:
    return any(satisfies(wanted, name) for name in (*recipe.ingredients, recipe.title))


# ---------------------------------------------------------------- kinds of dish

_STEMS = {
    "fried": "fry", "frying": "fry", "roasted": "roast", "roasting": "roast", "baked": "bake",
    "baking": "bake", "grilled": "grill", "grilling": "grill", "steamed": "steam",
    "steaming": "steam", "braised": "braise", "braising": "braise", "stewed": "stew",
    "curried": "curry", "poached": "poach", "poaching": "poach", "cooked": "cook",
    "cooker": "cook", "cooking": "cook", "slowly": "slow", "lasagna": "lasagne",
}  # fmt: skip

# Ways of cooking, which a method shows even when the title does not say.
_TECHNIQUES = frozenset({"stir", "fry", "roast", "bake", "grill", "steam", "braise", "poach"})


def _stems(text: str) -> list[str]:
    words = (singular(w) for w in re.findall(r"[a-z]+", text.lower()))
    return [_STEMS.get(w, w) for w in words]


def is_dish(dish: str, recipe: RetrievedRecipe, document: RecipeDocument | None = None) -> bool:
    """The recipe calls itself this kind of dish, or, for a way of cooking, is cooked that way."""
    wanted = _stems(dish)
    if not wanted:
        return True
    says = _stems(" ".join([recipe.title, recipe.cuisine or "", *recipe.dietary_tags]))
    if set(wanted) <= family_words(says):
        return True
    if document is None or not set(wanted) <= _TECHNIQUES:
        return False
    phrase = f" {' '.join(wanted)} "
    return any(phrase in f" {' '.join(_stems(step))} " for step in document.instructions)


def named_by_technique(dish: str | None) -> bool:
    """Whether a recipe's method could show it is this dish, so is worth reading."""
    return dish is not None and set(_stems(dish)) <= _TECHNIQUES


# ---------------------------------------------------------------- fitting


def is_safe(recipe: RetrievedRecipe, restrictions: Restrictions) -> bool:
    """Retrieval relaxes a diet that leaves nothing. A card never does."""
    return all(restrictions.mention(text) is None for text in (recipe.title, *recipe.ingredients))


def in_time(recipe: RetrievedRecipe, limit: int | None) -> bool:
    """A total of 0 is an import without timings: unknown, so it cannot meet a limit."""
    return limit is None or 0 < recipe.total_time <= limit


def _from_pantry(recipe: RetrievedRecipe) -> bool:
    return recipe.coverage >= MIN_PANTRY_COVERAGE or len(recipe.missing) <= MAX_MISSING


def fitting(
    request: RecipeRequest,
    recipes: Iterable[RetrievedRecipe],
    *,
    has_pantry: bool,
    documents: Mapping[str, RecipeDocument],
) -> list[RetrievedRecipe]:
    """The recipes that answer the request, in the order given, one per title."""
    out: dict[str, RetrievedRecipe] = {}
    for recipe in recipes:
        if (
            all(uses(name, recipe) for name in request.ingredients)
            and (request.dish is None or is_dish(request.dish, recipe, documents.get(recipe.id)))
            and in_time(recipe, request.max_minutes)
            and (not (request.from_pantry and has_pantry) or _from_pantry(recipe))
        ):
            out.setdefault(recipe.title.strip().lower(), recipe)
    return list(out.values())


def search_foods(names: Sequence[str]) -> tuple[str, ...]:
    """The foods to rank by: each name, and the members of a general one such as pasta."""
    out: list[str] = []
    for name in names:
        words = ingredient_words(name)
        out += [name, *(FAMILIES.get(words[0], ()) if len(words) == 1 else ())]
    return tuple(dict.fromkeys(out))
