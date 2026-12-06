"""Recipe enrichment, docs/agent-spec.md section 3.5: what an imported recipe lacks.

Times, difficulty, per-serving nutrition, a "cook it safe" note, a "nothing
gets binned" note, and up to three cooking tips tied to steps. One
enrich-role call, validated as ``EnrichmentDraft`` with one repair allowed;
then the model's macros are replaced by ``analyse()``'s computed ones unless
those are low confidence (an ingredient could not be resolved) or the
lookup failed, so the recipe screen and the chat agree about a dish.

The bounds are the reference's ``validateEnrichment``: reject, don't repair
in code, so nothing implausible reaches the database. Step tips are filtered,
not rejected, as there: a tip for a step that does not exist is dropped.
"""

import asyncio
import math
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

from petra_agent.log import get_logger
from petra_agent.nutrition.analyse import Breakdown, IngredientLine, analyse, js_round
from petra_agent.ports import ChatMessage, FoodDatabase, ModelProvider
from petra_agent.prompt_store import PROMPTS, PromptStore
from petra_agent.structured import chat_ask, structured

log = get_logger(__name__)

ENRICH_PROMPT = "enrich"
MAX_TIPS = 3
MIN_NOTE_CHARS = 15
MIN_TIP_CHARS = 11

Difficulty = Literal["EASY", "MEDIUM", "HARD"]


def _optional_amount(value: Any) -> float | None:
    """An optional macro that is not a non-negative number is dropped, not rejected."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value) if math.isfinite(value) and value >= 0 else None


class DraftNutrition(BaseModel):
    calories: float = Field(ge=0, le=3000)
    protein: float = Field(ge=0, le=300)
    carbs: float = Field(ge=0, le=500)
    fat: float = Field(ge=0, le=300)
    fiber: float | None = None
    sugar: float | None = None
    sodium: float | None = None

    @field_validator("fiber", "sugar", "sodium", mode="before")
    @classmethod
    def _optional(cls, value: Any) -> float | None:
        return _optional_amount(value)


class EnrichmentDraft(BaseModel):
    """What the model must return; the bounds are validateEnrichment's."""

    prepTime: float = Field(ge=0, le=480)
    cookTime: float = Field(ge=0, le=1440)
    difficulty: Difficulty
    nutrition: DraftNutrition
    safetyNote: str = Field(min_length=MIN_NOTE_CHARS)
    zeroWasteNote: str = Field(min_length=MIN_NOTE_CHARS)
    stepTips: list[Any] = []

    @field_validator("difficulty", mode="before")
    @classmethod
    def _upper(cls, value: Any) -> Any:
        return value.strip().upper() if isinstance(value, str) else value

    @field_validator("safetyNote", "zeroWasteNote", mode="before")
    @classmethod
    def _trimmed(cls, value: Any) -> Any:
        return value.strip() if isinstance(value, str) else value


@dataclass(frozen=True, slots=True)
class RecipeToEnrich:
    title: str
    cuisine: str | None
    servings: int
    ingredients: tuple[IngredientLine, ...]
    # (step number, instruction), in order.
    instructions: tuple[tuple[int, str], ...]


@dataclass(frozen=True, slots=True)
class StepTip:
    step: int
    tip: str


@dataclass(frozen=True, slots=True)
class Enrichment:
    prep_time: int
    cook_time: int
    difficulty: Difficulty
    calories: float
    protein: float
    carbs: float
    fat: float
    fiber: float | None
    sugar: float | None
    sodium: float | None
    safety_note: str
    zero_waste_note: str
    step_tips: tuple[StepTip, ...]
    # Where the macros came from, for the log: computed, or the model's estimate.
    nutrition_source: Literal["computed", "model"]


def step_tips(raw: Sequence[Any], step_count: int) -> tuple[StepTip, ...]:
    """The first three tips that name a real step and say something (over ten characters)."""
    kept: list[StepTip] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        step, tip = item.get("step"), str(item.get("tip") or "").strip()
        number = step if isinstance(step, int | float) and not isinstance(step, bool) else None
        if number is None or number != int(number) or not 1 <= number <= step_count:
            continue
        if len(tip) < MIN_TIP_CHARS:
            continue
        kept.append(StepTip(int(number), tip))
    return tuple(kept[:MAX_TIPS])


def recipe_message(recipe: RecipeToEnrich) -> str:
    ingredients = "; ".join(
        f"{_js(i.amount)} {i.unit} {i.name}".strip() for i in recipe.ingredients
    )
    steps = "\n".join(f"{step}. {text}" for step, text in recipe.instructions)
    return (
        f"Recipe: {recipe.title}\n"
        f"Cuisine: {recipe.cuisine or 'unspecified'}\n"
        f"Servings: {recipe.servings}\n"
        f"Ingredients: {ingredients}\n"
        f"Method:\n{steps}"
    )


def _js(value: float) -> str:
    return str(int(value)) if value == int(value) else repr(value)


async def enrich_recipe(
    recipe: RecipeToEnrich,
    models: ModelProvider,
    foods: FoodDatabase,
    prompts: PromptStore = PROMPTS,
) -> Enrichment:
    prompt = prompts.pinned(ENRICH_PROMPT)
    answer = await structured(
        chat_ask(
            models.model_for("enrich"),
            [ChatMessage("system", prompt.render()), ChatMessage("user", recipe_message(recipe))],
        ),
        EnrichmentDraft,
        label="enrich",
    )
    draft = answer.value
    computed = await _computed(recipe, models, foods)
    n = draft.nutrition
    enrichment = Enrichment(
        prep_time=int(js_round(draft.prepTime)),
        cook_time=int(js_round(draft.cookTime)),
        difficulty=draft.difficulty,
        calories=n.calories,
        protein=n.protein,
        carbs=n.carbs,
        fat=n.fat,
        fiber=n.fiber,
        sugar=n.sugar,
        sodium=n.sodium,
        safety_note=draft.safetyNote,
        zero_waste_note=draft.zeroWasteNote,
        step_tips=step_tips(draft.stepTips, len(recipe.instructions)),
        nutrition_source="model",
    )
    if computed is not None:
        c = computed.per_serving
        enrichment = replace(
            enrichment,
            calories=c.calories,
            protein=c.protein,
            carbs=c.carbs,
            fat=c.fat,
            fiber=c.fiber,
            sugar=c.sugar,
            sodium=c.sodium,
            nutrition_source="computed",
        )
    log.info(
        "enrich response",
        prompt_id=prompt.id,
        prompt_version=prompt.version,
        model_id=answer.completion.model,
        repaired=answer.repaired,
        nutrition_source=enrichment.nutrition_source,
        step_tips=len(enrichment.step_tips),
    )
    return enrichment


async def _computed(
    recipe: RecipeToEnrich, models: ModelProvider, foods: FoodDatabase
) -> Breakdown | None:
    """``analyse()``'s macros when they can be trusted; None keeps the model's estimate.

    Low confidence means a line could not be counted, and a total missing an
    ingredient would come back as a confident-looking understatement. A
    lookup failure keeps the estimate too: the rest of the enrichment is
    still worth returning, so a nutrition outage does not fail an import.
    """
    try:
        computed = await analyse(recipe.ingredients, recipe.servings, foods, models)
    except asyncio.CancelledError:
        raise
    except Exception as error:
        log.warning(
            "nutrition computation failed; keeping the estimate", error=type(error).__name__
        )
        return None
    if computed.confidence == "low":
        log.info(
            "keeping the model's nutrition estimate", reason="ingredient resolution incomplete"
        )
        return None
    return computed
