"""Ingredient quantities to grams: a port of packages/food-measures/src/index.ts.

Only what nutrition needs: ``to_grams`` and ``unit_weight_for``, with their
tables verbatim, so the recipe screen's macros and the agent's agree. Nothing
here estimates. A quantity it cannot read comes back unresolved, never as a
confident guess, and the caller decides what to do: ask a model for the one
number it cannot derive, or report the line as uncounted.
"""

import math
import re
from dataclasses import dataclass
from typing import Literal

MASS_G: dict[str, float] = {
    "g": 1, "gram": 1, "grams": 1,
    "kg": 1000, "kilogram": 1000, "kilograms": 1000,
    "oz": 28.3495, "ounce": 28.3495, "ounces": 28.3495,
    "lb": 453.592, "lbs": 453.592, "pound": 453.592, "pounds": 453.592,
}  # fmt: skip

# UK/metric conventions: a cup is 240 ml.
VOLUME_ML: dict[str, float] = {
    "ml": 1, "millilitre": 1, "millilitres": 1, "milliliter": 1, "milliliters": 1,
    "l": 1000, "litre": 1000, "litres": 1000, "liter": 1000, "liters": 1000,
    "cup": 240, "cups": 240,
    "fl oz": 29.5735,
}  # fmt: skip

# In teaspoons; a teaspoon is 5 ml.
SPOON_TSP: dict[str, float] = {
    "tsp": 1, "teaspoon": 1, "teaspoons": 1,
    "tbsp": 3, "tbs": 3, "tablespoon": 3, "tablespoons": 3,
}  # fmt: skip

ML_PER_TSP = 5

# Only where water's 1.0 is badly wrong. First match wins.
DENSITY_G_PER_ML: tuple[tuple[re.Pattern[str], float], ...] = tuple(
    (re.compile(pattern, re.IGNORECASE), value)
    for pattern, value in (
        (r"\bflour\b", 0.53),
        (r"\b(sugar|caster|granulated)\b", 0.85),
        (r"\b(oil|olive oil|vegetable oil)\b", 0.92),
        (r"\bhoney\b|\bsyrup\b|\btreacle\b", 1.42),
        (r"\b(butter|margarine)\b", 0.91),
        (r"\b(rice|lentil|quinoa|couscous|bulgur)\b", 0.85),
        (r"\b(oat|oats|breadcrumb|breadcrumbs)\b", 0.4),
        (r"\bsalt\b", 1.2),
        (r"\b(cream|yoghurt|yogurt)\b", 1.01),
        (r"\b(cheese|parmesan|cheddar)\b", 0.45),
    )
)

# Typical weight of one of a countable thing. Longest key wins.
UNIT_WEIGHTS_G: dict[str, float] = {
    "chicken breast": 174, "chicken thigh": 116, "chicken drumstick": 90,
    "salmon fillet": 170, "cod fillet": 180, "steak": 225, "pork chop": 185,
    "sausage": 60, "rasher of bacon": 25, "bacon rasher": 25, "egg": 50,
    "garlic clove": 3, "clove of garlic": 3, "onion": 150, "red onion": 130,
    "shallot": 30, "bell pepper": 150, "pepper": 150, "tomato": 120,
    "cherry tomato": 17, "potato": 170, "sweet potato": 180, "carrot": 60,
    "courgette": 200, "zucchini": 200, "aubergine": 300, "eggplant": 300,
    "mushroom": 20, "lemon": 100, "lime": 65, "orange": 130, "apple": 180,
    "banana": 120, "avocado": 150, "celery stalk": 40, "spring onion": 15,
    "chilli": 15, "chili": 15, "bay leaf": 0.2, "slice of bread": 35,
    "tortilla": 45, "can": 400, "tin": 400, "sprig": 2, "handful": 30,
    "bunch": 70, "pinch": 0.4, "dash": 1, "stick of butter": 113,
}  # fmt: skip

# More words first, then longer, as the TypeScript's sort orders them.
_UNIT_KEYS = sorted(UNIT_WEIGHTS_G, key=lambda k: (-len(k.split(" ")), -len(k)))


def _norm_unit(unit: str) -> str:
    """ "Tbsp." and " tbsp" are one unit."""
    return re.sub(r"\.$", "", (unit or "").strip().lower())


def _ml_per(unit: str) -> float | None:
    if unit in VOLUME_ML:
        return VOLUME_ML[unit]
    if unit in SPOON_TSP:
        return SPOON_TSP[unit] * ML_PER_TSP
    return None


def density(ingredient: str) -> float:
    return next((value for pattern, value in DENSITY_G_PER_ML if pattern.search(ingredient)), 1.0)


@dataclass(frozen=True, slots=True)
class UnitWeight:
    grams: float
    key: str


def unit_weight_for(ingredient: str) -> UnitWeight | None:
    """The weight of one of something, most specific key first, matched word by word.

    A key word matches a name word by prefix either way, so "cloves" satisfies
    "clove" and "tomatoes" satisfies "tomato" without a stemmer.
    """
    words = [w for w in re.split(r"[^a-z]+", ingredient.lower()) if w]
    if not words:
        return None
    for key in _UNIT_KEYS:
        key_words = [w for w in re.split(r"[^a-z]+", key) if w]
        if all(any(w.startswith(kw) or kw.startswith(w) for w in words) for kw in key_words):
            return UnitWeight(UNIT_WEIGHTS_G[key], key)
    return None


Basis = Literal["mass", "volume", "count", "unresolved"]


@dataclass(frozen=True, slots=True)
class GramsResult:
    grams: float | None
    basis: Basis
    # What was assumed (a density, a unit weight), for the audit trail.
    assumption: str | None = None


def to_grams(ingredient: str, amount: float, unit: str) -> GramsResult:
    """One ingredient line in grams.

    Exact for mass, through a density for volume, through a unit weight for a count.
    """
    key = _norm_unit(unit)
    if not math.isfinite(amount) or amount <= 0:
        return GramsResult(None, "unresolved")
    if key in MASS_G:
        return GramsResult(amount * MASS_G[key], "mass")
    ml = _ml_per(key)
    if ml is not None:
        d = density(ingredient)
        return GramsResult(
            amount * ml * d, "volume", None if d == 1 else f"{ingredient} at {_js_number(d)} g/ml"
        )
    weight = unit_weight_for(f"{key} {ingredient}".strip())
    if weight is not None:
        return GramsResult(
            amount * weight.grams,
            "count",
            f"one {weight.key} at about {_js_number(weight.grams)}g",
        )
    return GramsResult(None, "unresolved")


def _js_number(value: float) -> str:
    """As JavaScript prints a number: 0.53, 150 (not 150.0)."""
    return str(int(value)) if value == int(value) else repr(value)
