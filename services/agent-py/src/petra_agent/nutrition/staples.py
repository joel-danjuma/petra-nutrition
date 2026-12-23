"""Reference macros for staples, held locally, and foods that never reach the plate.

A port of services/agent/src/nutrition/foods.ts (STAPLE_MACROS, isNotEaten,
normaliseFoodKey). Staples are checked before any database: olive oil is 100%
fat whatever a name search returns, and a pasta dish losing its oil to an
empty search came out at 5 g of fat a serving instead of about 30.

All figures per 100 g, from USDA reference entries.
"""

import re

from petra_agent.food_terms import FORM_WORDS, ingredient_key, ingredient_words, singular
from petra_agent.ports import FoodMacros, FoodMatch


def _m(calories: float, protein: float, carbs: float, fat: float, **more: float) -> FoodMacros:
    return FoodMacros(calories, protein, carbs, fat, **more)


# Bump when a figure below changes, so stored provenance says which table it used.
STAPLES_VERSION = "Petra staples v1 (USDA SR Legacy figures)"

STAPLE_MACROS: dict[str, tuple[FoodMacros, str]] = {
    "olive oil": (_m(884, 0, 0, 100), "Oil, olive, salad or cooking"),
    "vegetable oil": (_m(884, 0, 0, 100), "Oil, vegetable"),
    "sunflower oil": (_m(884, 0, 0, 100), "Oil, sunflower"),
    "oil": (_m(884, 0, 0, 100), "Oil, vegetable"),
    "butter": (_m(717, 0.85, 0.06, 81.1, sodium=576), "Butter, salted"),
    "salt": (_m(0, 0, 0, 0, sodium=38758), "Salt, table"),
    "sea salt": (_m(0, 0, 0, 0, sodium=38758), "Salt, table"),
    "black pepper": (_m(251, 10.4, 63.9, 3.3, fiber=25.3), "Spices, pepper, black"),
    "white pepper": (_m(296, 10.4, 68.6, 2.1, fiber=26.2), "Spices, pepper, white"),
    "paprika": (_m(282, 14.1, 54, 12.9, fiber=34.9), "Spices, paprika"),
    "smoked paprika": (_m(282, 14.1, 54, 12.9, fiber=34.9), "Spices, paprika"),
    "garlic powder": (_m(331, 16.6, 72.7, 0.7, fiber=9), "Spices, garlic powder"),
    "onion powder": (_m(341, 10.4, 79.1, 1, fiber=15.2), "Spices, onion powder"),
    "ground cumin": (_m(375, 17.8, 44.2, 22.3, fiber=10.5), "Spices, cumin seed"),
    "ground coriander": (_m(298, 12.4, 55, 17.8, fiber=41.9), "Spices, coriander seed"),
    "ground cinnamon": (_m(247, 4, 80.6, 1.2, fiber=53.1), "Spices, cinnamon, ground"),
    "ground nutmeg": (_m(525, 5.8, 49.3, 36.3, fiber=20.8), "Spices, nutmeg, ground"),
    "turmeric": (_m(312, 9.7, 67.1, 3.3, fiber=22.7), "Spices, turmeric, ground"),
    "curry powder": (_m(325, 14.3, 55.8, 14, fiber=53.2), "Spices, curry powder"),
    "cayenne pepper": (_m(318, 12, 56.6, 17.3, fiber=27.2), "Spices, pepper, red or cayenne"),
    "chilli flakes": (_m(318, 12, 56.6, 17.3, fiber=27.2), "Spices, pepper, red, crushed"),
    "red pepper flakes": (_m(318, 12, 56.6, 17.3, fiber=27.2), "Spices, pepper, red, crushed"),
    "dried oregano": (_m(265, 9, 68.9, 4.3, fiber=42.5), "Spices, oregano, dried"),
    "dried basil": (_m(233, 23, 47.8, 4, fiber=37.7), "Spices, basil, dried"),
    "dried thyme": (_m(276, 9.1, 63.9, 7.4, fiber=37), "Spices, thyme, dried"),
    "dried rosemary": (_m(331, 4.9, 64.1, 15.2, fiber=42.6), "Spices, rosemary, dried"),
    "dried parsley": (_m(292, 26.6, 50.6, 5.5, fiber=26.7), "Spices, parsley, dried"),
    "dried mixed herbs": (_m(265, 9, 68.9, 4.3, fiber=42.5), "Spices, mixed dried herbs"),
    "bay leaf": (_m(313, 7.6, 75, 8.4, fiber=26.3), "Spices, bay leaf"),
    "sugar": (_m(387, 0, 100, 0, sugar=99.8), "Sugars, granulated"),
    "plain flour": (_m(364, 10.3, 76.3, 1, fiber=2.7), "Wheat flour, white, all-purpose"),
    "flour": (_m(364, 10.3, 76.3, 1, fiber=2.7), "Wheat flour, white, all-purpose"),
}

_BY_KEY = {ingredient_key(name): row for name, row in STAPLE_MACROS.items()}
# Staples named in more than one word, longest key first.
_MULTI_WORD = sorted(((k, v) for k, v in _BY_KEY.items() if " " in k), key=lambda kv: -len(kv[0]))


def staple_macros(name: str) -> FoodMatch | None:
    """Reference macros for a staple: an exact identity, then with its form set aside,
    then a multi-word staple as a suffix. Never a one-word staple as a suffix:
    "peanut butter" is not butter and "almond flour" is not flour."""
    words = ingredient_words(name)
    if not words:
        return None
    key = " ".join(words)
    row = (
        _BY_KEY.get(key)
        or _BY_KEY.get(" ".join(w for w in words if w not in FORM_WORDS))
        or next((r for k, r in _MULTI_WORD if key.endswith(f" {k}")), None)
    )
    if row is None:
        return None
    # A curated identity, not a search hit: full confidence by construction.
    return FoodMatch(
        macros=row[0],
        source="usda",
        matched_as=row[1],
        confidence=1.0,
        dataset_version=STAPLES_VERSION,
    )


_NOT_EATEN = re.compile(r"^\s*(cold |hot |boiling |warm |filtered |tap )?water\s*$", re.IGNORECASE)


def is_not_eaten(name: str) -> bool:
    """Water a dish is cooked in and drained of: excluded, not unresolved (KI-24)."""
    return _NOT_EATEN.search(name.strip()) is not None


def normalise_food_key(name: str) -> str:
    """Cache key and search query: lower-case, punctuation gone, each word singular."""
    words = re.sub(r"[^a-z0-9\s]", " ", name.lower()).split()
    return " ".join(singular(w) for w in words)
