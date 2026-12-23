"""``analyse``: macros per serving for a list of ingredient lines (spec section 4.7).

A port of services/agent/src/nutrition/index.ts. Three steps, and only the
first can involve a model:

1. **Quantity.** ``to_grams`` reads "800 g" and "2 tbsp". Only a count the
   unit-weight table does not know ("2 kohlrabi") goes to one batched
   nutrition-role call, which is asked for grams-each and nothing else, and
   is validated like every other structured answer.
2. **Food.** Staples from the local table, then the food database.
3. **Sum.** Per 100 g scaled by grams, totalled, divided by servings, in code.

The model never does the arithmetic. Every line is reported with where its
numbers came from, and a line that could not be resolved is ``unresolved``,
never counted as zero, so a gap shows instead of hiding in a total.

One difference from the reference: a food database that could not be asked
(``LookupFailed``) leaves that line unresolved for this call only. It is
never cached as "no such food" (KI-23).

Every counted line carries its provenance: the matched row, its FDC id and
food code, how well it names the ingredient (``match_confidence``) and which
dataset version it came from. A match under ``MIN_MATCH_CONFIDENCE`` is not
counted: the line is unresolved with ``reason="low_confidence"`` and the
rejected row is kept for the audit. Any unresolved line makes the breakdown
``estimated``: its totals are a floor.
"""

import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel

from petra_agent.food_measures import to_grams, unit_weight_for
from petra_agent.log import get_logger
from petra_agent.nutrition.matching import MIN_MATCH_CONFIDENCE
from petra_agent.nutrition.staples import is_not_eaten, staple_macros
from petra_agent.ports import (
    ChatMessage,
    FoodDatabase,
    FoodMacros,
    LookupFailed,
    ModelProvider,
    ProviderError,
)
from petra_agent.prompt_store import PROMPTS, PromptStore
from petra_agent.structured import chat_ask, structured

log = get_logger(__name__)

Confidence = Literal["high", "medium", "low"]
Source = Literal["usda", "openfoodfacts", "excluded", "unresolved"]
Reason = Literal["no_quantity", "no_match", "low_confidence", "lookup_failed"]

# Stored with every breakdown. Bump when the matching or the arithmetic
# changes, so a backfill can find the rows an older calculation produced.
CALCULATION = "grounded-v1"

# A per-unit weight over a kilo is a unit error, not a large vegetable.
MAX_GRAMS_EACH = 2000


@dataclass(frozen=True, slots=True)
class IngredientLine:
    name: str
    amount: float
    unit: str


@dataclass(frozen=True, slots=True)
class NutritionFacts:
    calories: float
    protein: float
    carbs: float
    fat: float
    fiber: float | None = None
    sugar: float | None = None
    sodium: float | None = None


@dataclass(frozen=True, slots=True)
class Provenance:
    ingredient: str
    grams: float | None
    source: Source
    matched_as: str | None = None
    fdc_id: int | None = None
    assumption: str | None = None
    food_code: str | None = None
    match_confidence: float | None = None
    dataset_version: str | None = None
    reason: Reason | None = None


@dataclass(frozen=True, slots=True)
class Breakdown:
    per_serving: NutritionFacts
    servings: int
    confidence: Confidence
    items: tuple[Provenance, ...]
    calculation: str = CALCULATION

    @property
    def estimated(self) -> bool:
        """Some ingredient contributed nothing it should have: the totals are a floor."""
        return any(item.source == "unresolved" for item in self.items)

    @property
    def counted(self) -> int:
        """Lines whose macros are in the totals."""
        return sum(1 for item in self.items if item.source in ("usda", "openfoodfacts"))

    @property
    def datasets(self) -> tuple[str, ...]:
        """Every dataset version the totals draw on, sorted."""
        return tuple(
            sorted(
                {
                    item.dataset_version
                    for item in self.items
                    if item.dataset_version and item.source in ("usda", "openfoodfacts")
                }
            )
        )


def js_round(value: float, dp: int = 0) -> float:
    """JavaScript's Math.round (halves up), not Python's halves-to-even."""
    factor = float(10**dp)
    return math.floor(value * factor + 0.5) / factor


def scale_macros(macros: FoodMacros, grams: float) -> NutritionFacts:
    """Per 100 g to a mass: the one line of arithmetic the feature rests on."""
    f = grams / 100

    def scaled(v: float | None) -> float | None:
        return None if v is None else v * f

    return NutritionFacts(
        macros.calories * f,
        macros.protein * f,
        macros.carbs * f,
        macros.fat * f,
        scaled(macros.fiber),
        scaled(macros.sugar),
        scaled(macros.sodium),
    )


def _add(total: NutritionFacts, part: NutritionFacts) -> NutritionFacts:
    def both(a: float | None, b: float | None) -> float | None:
        return None if a is None and b is None else (a or 0) + (b or 0)

    return NutritionFacts(
        total.calories + part.calories,
        total.protein + part.protein,
        total.carbs + part.carbs,
        total.fat + part.fat,
        both(total.fiber, part.fiber),
        both(total.sugar, part.sugar),
        both(total.sodium, part.sodium),
    )


# ---------------------------------------------------------------- step 1: quantities

WEIGHT_PROMPT = "nutrition_weights"


class _WeightRow(BaseModel):
    name: str
    gramsEach: float


class _Weights(BaseModel):
    grams: list[_WeightRow]


@dataclass(frozen=True, slots=True)
class _Quantity:
    grams: float | None
    assumption: str | None = None
    from_model: bool = False


async def resolve_quantities(
    lines: Sequence[IngredientLine],
    models: ModelProvider | None,
    prompts: PromptStore = PROMPTS,
) -> list[_Quantity]:
    """Grams for every line; unknown counts asked of a model in one call, if one is given."""
    resolved = []
    for line in lines:
        result = to_grams(line.name, line.amount, line.unit)
        resolved.append(_Quantity(result.grams, result.assumption))

    # Only a count is worth asking about: an unreadable unit is a data problem,
    # and a model asked to guess one invents the unit and the number.
    unknown = [
        i
        for i, line in enumerate(lines)
        if resolved[i].grams is None
        and line.amount > 0
        and unit_weight_for(f"{line.unit} {line.name}") is None
    ]
    if not unknown or models is None:
        return resolved

    asked = "\n".join(
        f"{_js(lines[i].amount)} {lines[i].unit} {lines[i].name}".strip() for i in unknown
    )
    try:
        answer = await structured(
            chat_ask(
                models.model_for("nutrition"),
                [
                    ChatMessage("system", prompts.pinned(WEIGHT_PROMPT).render()),
                    ChatMessage("user", asked),
                ],
            ),
            _Weights,
            label="nutrition weights",
        )
    except ProviderError as error:
        # Unresolved stays unresolved: never zero, which would look measured.
        log.warning(
            "countable-weight estimation failed; those lines stay unresolved",
            error=type(error).__name__,
        )
        return resolved

    for i in unknown:
        line = lines[i]
        hit = next((g for g in answer.value.grams if line.name.lower() in g.name.lower()), None)
        each = None if hit is None else hit.gramsEach
        if each is None or not math.isfinite(each) or each <= 0 or each > MAX_GRAMS_EACH:
            continue
        resolved[i] = _Quantity(
            each * line.amount,
            f"one {line.name} estimated at about {_js(js_round(each))}g",
            from_model=True,
        )
    return resolved


def _js(value: float) -> str:
    return str(int(value)) if value == int(value) else repr(value)


# ---------------------------------------------------------------- steps 2 and 3


@dataclass
class _Tally:
    total: NutritionFacts = field(default_factory=lambda: NutritionFacts(0, 0, 0, 0))
    items: list[Provenance] = field(default_factory=list)
    estimated: int = 0
    unresolved: int = 0


async def analyse(
    lines: Sequence[IngredientLine],
    servings: float,
    foods: FoodDatabase,
    models: ModelProvider | None = None,
) -> Breakdown:
    """Macros per serving.

    With ``models`` None, nothing is estimated: unknown counts stay unresolved.
    """
    portions = max(1, int(js_round(servings)) or 1)
    quantities = await resolve_quantities(lines, models)
    tally = _Tally()

    for line, quantity in zip(lines, quantities, strict=True):
        grams = None if quantity.grams is None else js_round(quantity.grams, 1)
        if is_not_eaten(line.name):
            tally.items.append(
                Provenance(line.name, grams, "excluded", "not eaten — drained or discarded")
            )
            continue
        if quantity.grams is None:
            tally.unresolved += 1
            tally.items.append(Provenance(line.name, None, "unresolved", reason="no_quantity"))
            continue

        match = staple_macros(line.name)
        reason: Reason = "no_match"
        if match is None:
            try:
                match = await foods.lookup(line.name)
            except LookupFailed:
                log.warning("food lookup failed; line left unresolved")
                reason = "lookup_failed"
        if match is None or match.confidence < MIN_MATCH_CONFIDENCE:
            tally.unresolved += 1
            # A rejected row stays visible: what was found, and how poorly it fit.
            tally.items.append(
                Provenance(
                    line.name,
                    grams,
                    "unresolved",
                    None if match is None else match.matched_as,
                    None if match is None else match.fdc_id,
                    quantity.assumption,
                    None if match is None else match.food_code,
                    None if match is None else match.confidence,
                    None if match is None else match.dataset_version,
                    reason if match is None else "low_confidence",
                )
            )
            continue

        tally.total = _add(tally.total, scale_macros(match.macros, quantity.grams))
        if quantity.from_model:
            tally.estimated += 1
        tally.items.append(
            Provenance(
                line.name,
                grams,
                match.source,
                match.matched_as,
                match.fdc_id,
                quantity.assumption,
                match.food_code,
                match.confidence,
                match.dataset_version or None,
            )
        )

    # How the numbers were obtained, not how big they are: a hole beats a guess.
    confidence: Confidence = "low" if tally.unresolved else "medium" if tally.estimated else "high"
    t = tally.total

    def per(v: float | None, dp: int) -> float | None:
        return None if v is None else js_round(v / portions, dp)

    per_serving = NutritionFacts(
        calories=js_round(t.calories / portions),
        protein=js_round(t.protein / portions, 1),
        carbs=js_round(t.carbs / portions, 1),
        fat=js_round(t.fat / portions, 1),
        fiber=per(t.fiber, 1),
        sugar=per(t.sugar, 1),
        sodium=per(t.sodium, 0),
    )
    log.info(
        "nutrition computed",
        ingredients=len(lines),
        unresolved=tally.unresolved,
        estimated=tally.estimated,
        confidence=confidence,
    )
    return Breakdown(per_serving, portions, confidence, tuple(tally.items))
