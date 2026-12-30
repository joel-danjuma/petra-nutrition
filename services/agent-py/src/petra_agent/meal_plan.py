"""POST /v1/meal-plans/generate: a validated multi-day meal plan.

1. Library recipes that fit the cook are retrieved, already filtered for
   their allergies and diet, and offered to the model by id. If the search
   fails, the plan is made without them; every check below still applies.
2. One meal_plan-role call returns the plan as JSON, validated as
   ``PlanDraft`` and then checked in code, with one repair allowed:
   - every requested day appears once, and each day has exactly the
     requested slots, once each;
   - a ``recipeId`` must be one the library offered;
   - no meal's title or ingredients name anything the cook's allergies or
     diet exclude, matched as whole words in every spelling, as retrieval
     matches them, except that "gluten-free pasta" is fine where gluten is
     the only reason to avoid pasta.
   The prompt states the exclusions too, but safety does not rest on it: a
   plan that still breaks one after the repair is never returned.
3. A library meal takes the library's title and ingredients, not the model's
   paraphrase.
"""

from collections.abc import Sequence
from dataclasses import dataclass

from pydantic import BaseModel, Field

from petra_agent.food_terms import Restrictions
from petra_agent.log import get_logger
from petra_agent.ports import ChatMessage, ModelProvider
from petra_agent.prompt_store import PROMPTS, PromptStore
from petra_agent.retrieval import RecipeRetrieval, RetrievalRequest, RetrievedRecipe
from petra_agent.structured import chat_ask, structured

log = get_logger(__name__)

MEAL_PLAN_PROMPT = "meal_plan"
LIBRARY_SIZE = 20
MAX_NOTES = 3

Slot = str


class MealDraft(BaseModel):
    slot: str
    title: str = Field(min_length=1)
    description: str | None = None
    recipeId: str | None = None
    ingredients: list[str] = []
    prepMinutes: int | None = Field(default=None, ge=0)


class DayDraft(BaseModel):
    day: int = Field(ge=1)
    meals: list[MealDraft]


class PlanDraft(BaseModel):
    days: list[DayDraft]
    notes: list[str] = []


@dataclass(frozen=True, slots=True)
class PlanRequest:
    days: int
    slots: tuple[Slot, ...]
    servings: int
    pantry: tuple[str, ...] = ()
    allergies: tuple[str, ...] = ()
    diets: tuple[str, ...] = ()
    health_goals: tuple[str, ...] = ()
    cuisines: tuple[str, ...] = ()
    notes: str | None = None
    owner_id: str | None = None


def _listed(values: Sequence[str], empty: str) -> str:
    return ", ".join(values) if values else empty


def library_lines(recipes: Sequence[RetrievedRecipe]) -> str:
    if not recipes:
        return "(none matched; plan your own dishes)"
    return "\n".join(
        f'[{r.id}] "{r.title}"' + (f" ({r.cuisine})" if r.cuisine else "") + f" {r.total_time} min"
        for r in recipes
    )


def plan_problems(
    draft: PlanDraft,
    request: PlanRequest,
    library: Sequence[RetrievedRecipe],
    restrictions: Restrictions,
) -> list[str]:
    """Everything wrong with an otherwise well-formed plan, as instructions to fix it."""
    problems: list[str] = []
    wanted_days = set(range(1, request.days + 1))
    got_days = [d.day for d in draft.days]
    if sorted(got_days) != sorted(wanted_days):
        problems.append(f"days must be numbered 1 to {request.days}, each exactly once")
    known = {r.id: r for r in library}
    for day in draft.days:
        slots = [m.slot for m in day.meals]
        if sorted(slots) != sorted(request.slots):
            wanted = ", ".join(request.slots)
            problems.append(f"day {day.day} must have exactly these meals, once each: {wanted}")
        for meal in day.meals:
            where = f"day {day.day} {meal.slot} '{meal.title}'"
            if meal.recipeId is not None and meal.recipeId not in known:
                problems.append(f"{where}: recipeId must be one of the library ids, or omitted")
            recipe = known.get(meal.recipeId) if meal.recipeId else None
            named = [meal.title, *meal.ingredients]
            if recipe is not None:
                named += [recipe.title, *recipe.ingredients]
            # "Gluten-free wraps" in the ingredients lets the title say "wraps".
            licensed = restrictions.licence(named[1:])
            hit = next(
                (
                    found
                    for text, allowed in [
                        (named[0], licensed),
                        *((n, frozenset()) for n in named[1:]),
                    ]
                    if (found := restrictions.mention(text, allowed)) is not None
                ),
                None,
            )
            if hit is not None:
                problems.append(f"{where} contains '{hit}', which this cook must avoid")
    return problems


@dataclass(frozen=True, slots=True)
class PlannedMeal:
    slot: Slot
    title: str
    description: str | None
    recipe_id: str | None
    ingredients: tuple[str, ...]
    prep_minutes: int | None


@dataclass(frozen=True, slots=True)
class PlannedDay:
    day: int
    meals: tuple[PlannedMeal, ...]


@dataclass(frozen=True, slots=True)
class MealPlan:
    days: tuple[PlannedDay, ...]
    notes: tuple[str, ...]


def _settle(draft: PlanDraft, request: PlanRequest, library: Sequence[RetrievedRecipe]) -> MealPlan:
    """Days in order, meals in the requested slot order, library meals in the library's words."""
    known = {r.id: r for r in library}
    days = []
    for day in sorted(draft.days, key=lambda d: d.day):
        by_slot = {m.slot: m for m in day.meals}
        meals = []
        for slot in request.slots:
            meal = by_slot[slot]
            recipe = known.get(meal.recipeId) if meal.recipeId else None
            meals.append(
                PlannedMeal(
                    slot=slot,
                    title=recipe.title if recipe else meal.title.strip(),
                    description=meal.description,
                    recipe_id=recipe.id if recipe else None,
                    # Every library ingredient: the recipe's own list is the truth.
                    ingredients=recipe.ingredients if recipe else tuple(meal.ingredients),
                    prep_minutes=recipe.total_time if recipe else meal.prepMinutes,
                )
            )
        days.append(PlannedDay(day.day, tuple(meals)))
    return MealPlan(tuple(days), tuple(n.strip() for n in draft.notes if n.strip())[:MAX_NOTES])


async def _library(request: PlanRequest, retrieval: RecipeRetrieval) -> list[RetrievedRecipe]:
    try:
        return await retrieval.search(
            RetrievalRequest(
                query=" ".join([*request.cuisines, request.notes or ""]).strip() or None,
                pantry=request.pantry,
                allergies=request.allergies,
                diets=request.diets,
                limit=LIBRARY_SIZE,
                owner_id=request.owner_id,
            )
        )
    except Exception as error:
        # As in chat: the library is help, not the answer.
        log.warning(
            "retrieval failed; planning without library recipes", error=type(error).__name__
        )
        return []


async def generate_meal_plan(
    request: PlanRequest,
    retrieval: RecipeRetrieval,
    models: ModelProvider,
    prompts: PromptStore = PROMPTS,
) -> MealPlan:
    library = await _library(request, retrieval)
    restrictions = Restrictions.of(request.allergies, request.diets)
    # Retrieval relaxes a diet that leaves nothing; a meal plan does not.
    library = [
        r
        for r in library
        if all(restrictions.mention(text) is None for text in (r.title, *r.ingredients))
    ]
    prompt = prompts.pinned(MEAL_PLAN_PROMPT)
    system = prompt.render(
        days=str(request.days),
        slots=", ".join(request.slots),
        servings=str(request.servings),
        pantry=_listed(request.pantry, "not shared"),
        health_goals=_listed(request.health_goals, "none"),
        cuisines=_listed(request.cuisines, "any"),
        wishes=request.notes or "none",
        allergies=_listed(request.allergies, "none declared"),
        diets=_listed(request.diets, "none"),
        library=library_lines(library),
    )
    answer = await structured(
        chat_ask(
            models.model_for("meal_plan"),
            [ChatMessage("system", system), ChatMessage("user", "Plan the meals now.")],
        ),
        PlanDraft,
        label="meal plan",
        check=lambda draft: plan_problems(draft, request, library, restrictions),
    )
    plan = _settle(answer.value, request, library)
    log.info(
        "meal plan response",
        prompt_id=prompt.id,
        prompt_version=prompt.version,
        model_id=answer.completion.model,
        repaired=answer.repaired,
        days=len(plan.days),
        library_offered=len(library),
        library_used=sum(m.recipe_id is not None for d in plan.days for m in d.meals),
    )
    return plan
