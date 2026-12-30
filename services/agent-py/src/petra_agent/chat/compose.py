"""One new recipe, stitched from the useful parts of up to three library recipes.

Runs when nothing in the library answers the request. The request is taken
apart into what the dish must contain and what kind of dish it is ("chicken",
"pasta", "stir-fry"); for each part the best library recipe is found, and the
compose-role model writes one dish from their methods.

The prompt states the cook's restrictions, but safety does not rest on it.
``recipe_problems`` checks every word of the answer in code: blocked foods
anywhere in it, an ingredient without an amount, one that no step uses, a step
that uses something unlisted, a missing request. The problems go back to the
model once; a recipe that still has one is never shown.
"""

import asyncio
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, Field, field_validator

from petra_agent.chat.matching import is_dish, is_safe, satisfies, search_foods, uses
from petra_agent.chat.request import RecipeRequest
from petra_agent.chat.tools import get_pantry, search_recipes
from petra_agent.chat.turn import ComposedIngredient, ComposedRecipe, ComposedStep, Difficulty, Turn
from petra_agent.food_terms import (
    FOODS,
    STAPLES,
    Restrictions,
    covers,
    family_words,
    ingredient_words,
    is_staple,
    mentions,
    singular,
    term_spellings,
)
from petra_agent.log import get_logger
from petra_agent.ports import ChatMessage, ModelProvider, ProviderError, RecipeDocument
from petra_agent.prompt_store import PromptStore
from petra_agent.retrieval import RecipeRetrieval, RetrievedRecipe
from petra_agent.structured import chat_ask, structured

log = get_logger(__name__)

COMPOSE_PROMPT = "compose"
MAX_SOURCES = 3
PART_CANDIDATES = 20
# Both attempts together. The API gives a whole chat reply 60 s, and past this
# the closest library recipes now beat a new one later.
COMPOSE_TIMEOUT_S = 40.0
MAX_METHOD_CHARS = 1200
MAX_PANTRY = 40


# ---------------------------------------------------------------- what the model returns


def _text(value: Any) -> Any:
    return value.strip() if isinstance(value, str) else value


class IngredientDraft(BaseModel):
    name: str = Field(min_length=2, max_length=80)
    amount: float = Field(gt=0, le=10_000, allow_inf_nan=False)
    unit: str = ""
    notes: str | None = None

    _trim = field_validator("name", "unit", "notes", mode="before")(_text)

    @field_validator("unit", mode="before")
    @classmethod
    def _no_unit(cls, value: Any) -> Any:
        return "" if value is None else value


class StepDraft(BaseModel):
    instruction: str = Field(min_length=10)
    duration: float | None = None
    tip: str | None = None

    _trim = field_validator("instruction", "tip", mode="before")(_text)

    @field_validator("duration", mode="before")
    @classmethod
    def _minutes(cls, value: Any) -> Any:
        number = isinstance(value, int | float) and not isinstance(value, bool)
        return value if number and 0 <= value <= 1440 else None


class RecipeDraft(BaseModel):
    title: str = Field(min_length=3, max_length=120)
    description: str | None = None
    cuisine: str | None = None
    servings: int = Field(ge=1, le=12)
    prepTime: int = Field(ge=0, le=480)
    cookTime: int = Field(ge=0, le=1440)
    difficulty: Difficulty = "MEDIUM"
    ingredients: list[IngredientDraft] = Field(min_length=1, max_length=30)
    instructions: list[StepDraft] = Field(min_length=2, max_length=20)
    safetyNote: str | None = None
    zeroWasteNote: str | None = None
    used: list[int] = []

    _trim = field_validator("title", "description", "cuisine", mode="before")(_text)

    @field_validator("difficulty", mode="before")
    @classmethod
    def _upper(cls, value: Any) -> Any:
        level = value.strip().upper() if isinstance(value, str) else ""
        return level if level in ("EASY", "MEDIUM", "HARD") else "MEDIUM"

    @field_validator("used", mode="before")
    @classmethod
    def _numbers(cls, value: Any) -> list[int]:
        if not isinstance(value, list):
            return []
        return [v for v in value if isinstance(v, int) and not isinstance(v, bool)]


# ---------------------------------------------------------------- the check


@dataclass(frozen=True, slots=True)
class Brief:
    """What the dish has to satisfy, as the check and the prompt both read it."""

    must_use: tuple[str, ...]
    restrictions: Restrictions
    servings: int | None = None
    max_minutes: int | None = None
    # Set when they asked to cook from what they have: nothing else is allowed.
    only: tuple[str, ...] | None = None


# "Mince the garlic" is a verb; "mince" alone is meat.
_TO_MINCE = re.compile(
    r"\bmince\s+(?=(?:(?:the|your|a|some|\d+)\s+)*"
    r"(?:garlic|ginger|shallot|onion|chill?i|herb|parsley|coriander|clove|lemongrass))",
    re.IGNORECASE,
)
_FOOD_SPELLINGS = frozenset(term_spellings(t for t in FOODS if " " not in t))
# A step may gather several: "add the vegetables and the remaining ingredients".
_GATHERS = re.compile(
    r"\b(?:vegetables|veg|veggies|greens|herbs|spices|aromatics|everything|ingredients)\b",
    re.IGNORECASE,
)
_STAPLE_WORDS = frozenset(w for s in STAPLES for w in ingredient_words(s))


def recipe_problems(draft: RecipeDraft, brief: Brief) -> list[str]:
    """Everything wrong with an otherwise well-formed recipe, as instructions to fix it."""
    problems: list[str] = []
    names = [i.name for i in draft.ingredients]
    restrictions = brief.restrictions

    for name in names:
        if (hit := restrictions.mention(name)) is not None:
            problems.append(f"'{name}' contains {hit}, which this cook must avoid: remove it")

    # The list has been held to the rule word by word. Prose may then say
    # "pasta" for the "gluten-free penne" the list vouches for.
    licensed = restrictions.licence(names)
    steps = [s.instruction for s in draft.instructions]
    prose = [
        draft.title,
        draft.description,
        draft.safetyNote,
        draft.zeroWasteNote,
        *steps,
        *(s.tip for s in draft.instructions),
        *(i.notes for i in draft.ingredients),
        *(i.unit for i in draft.ingredients),
    ]
    said = {
        hit
        for text in prose
        if text and (hit := restrictions.mention(_TO_MINCE.sub("", text), licensed)) is not None
    }
    if said:
        listed = ", ".join(sorted(said))
        problems.append(f"the text mentions {listed}, which this cook must avoid: rewrite it")

    for wanted in brief.must_use:
        if not any(satisfies(wanted, name) for name in names):
            problems.append(f"'{wanted}' was asked for and is not an ingredient")

    if brief.only is not None:
        have = brief.only
        for name in names:
            if not is_staple(name) and not any(covers(h, name) or covers(name, h) for h in have):
                problems.append(f"'{name}' is not something the cook has: use only what is listed")

    listed_words = family_words(w for n in names for w in ingredient_words(n))
    # People call spaghetti in a stir-fry noodles, and the reverse.
    pasta = frozenset({"pasta", "noodle"})
    if listed_words & pasta:
        listed_words |= pasta
    method = " ".join(steps)
    unlisted = {
        word
        for m in mentions(_TO_MINCE.sub("", f"{draft.title}. {method}"), _FOOD_SPELLINGS)
        if not set(ingredient_words(word := singular(m[0].lower()))) <= listed_words | _STAPLE_WORDS
    }
    if unlisted:
        problems.append(
            f"{', '.join(sorted(unlisted))} is used but not in the ingredients: list it or drop it"
        )
    used_words = family_words(ingredient_words(method))
    if used_words & pasta:
        used_words |= pasta
    gathered = _GATHERS.search(method) is not None
    for name in names:
        words = family_words(ingredient_words(name))
        if words and not gathered and not is_staple(name) and not words & used_words:
            problems.append(f"'{name}' is listed but no step uses it")

    if brief.servings is not None and draft.servings != brief.servings:
        problems.append(f"servings must be {brief.servings}")
    minutes = draft.prepTime + draft.cookTime
    if minutes == 0:
        problems.append("prepTime and cookTime must be real minutes")
    elif brief.max_minutes is not None and minutes > brief.max_minutes:
        problems.append(f"prepTime plus cookTime must be {brief.max_minutes} minutes or less")
    return problems


# ---------------------------------------------------------------- sources


async def find_sources(
    turn: Turn,
    request: RecipeRequest,
    restrictions: Restrictions,
    pool: Sequence[RetrievedRecipe],
    retrieval: RecipeRetrieval,
) -> list[RetrievedRecipe]:
    """The best recipe for each part of the request, three at most, each covering something new.

    ``pool`` is what the search already found, best first. A part nothing in
    it covers gets a search of its own; one that fails costs that part only.
    """
    dish = request.dish

    def has(part: str, recipe: RetrievedRecipe) -> bool:
        return is_dish(part, recipe) if part == dish else uses(part, recipe)

    parts = [*request.ingredients, *([dish] if dish else [])]
    if not parts:
        return list(pool[:MAX_SOURCES])

    async def search(part: str) -> list[RetrievedRecipe]:
        foods = () if part == dish else search_foods([part])
        try:
            found = await search_recipes(
                retrieval, turn, part, PART_CANDIDATES, pantry=foods, request=request
            )
        except Exception as error:
            log.warning("search for part of a dish failed", error=type(error).__name__)
            return []
        return [r for r in found if is_safe(r, restrictions)]

    uncovered = [p for p in parts if not any(has(p, r) for r in pool)]
    extra = dict(zip(uncovered, await asyncio.gather(*map(search, uncovered)), strict=True))

    chosen: list[RetrievedRecipe] = []
    for part in parts:
        if len(chosen) == MAX_SOURCES:
            break
        if any(has(part, r) for r in chosen):
            continue
        # Of the recipes with this part, the one with most of the others too.
        able = [r for r in (*extra.get(part, ()), *pool) if has(part, r)]
        if able:
            chosen.append(max(able, key=lambda r: sum(has(p, r) for p in parts)))
    return chosen


def source_lines(sources: Sequence[RetrievedRecipe], documents: dict[str, RecipeDocument]) -> str:
    if not sources:
        return "(none in the library helps)"
    blocks = []
    for number, recipe in enumerate(sources, start=1):
        document = documents.get(recipe.id)
        steps = " ".join(document.instructions)[:MAX_METHOD_CHARS] if document else ""
        cuisine = f" ({recipe.cuisine})" if recipe.cuisine else ""
        blocks.append(
            f"{number}. {recipe.title}{cuisine}\n"
            f"Ingredients: {', '.join(recipe.ingredients)}\n"
            f"Method: {steps or 'not recorded'}"
        )
    return "\n\n".join(blocks)


# ---------------------------------------------------------------- composing


@dataclass(frozen=True, slots=True)
class Composed:
    recipe: ComposedRecipe
    sources: tuple[RetrievedRecipe, ...]
    tokens_used: int


async def compose_recipe(
    turn: Turn,
    request: RecipeRequest,
    restrictions: Restrictions,
    sources: Sequence[RetrievedRecipe],
    retrieval: RecipeRetrieval,
    models: ModelProvider,
    prompts: PromptStore,
) -> Composed | None:
    """A checked recipe, or None when the model could not write one that passes."""
    try:
        documents = {d.id: d for d in await retrieval.documents([r.id for r in sources])}
    except Exception as error:
        # Their ingredients still help; the methods are lost.
        log.warning("could not read the source recipes", error=type(error).__name__)
        documents = {}

    pantry = tuple(p for p in get_pantry(turn) if restrictions.mention(p) is None)
    brief = Brief(
        must_use=request.ingredients,
        restrictions=restrictions,
        servings=request.servings,
        max_minutes=request.max_minutes,
        only=(*request.ingredients, *pantry) if request.from_pantry and pantry else None,
    )
    prompt = prompts.pinned(COMPOSE_PROMPT)
    system = prompt.render(
        must_use=_listed(request.ingredients, "nothing in particular"),
        dish=request.dish or "whatever suits",
        servings=str(request.servings or "2, unless they say otherwise"),
        time=f"{request.max_minutes} minutes at most, start to finish"
        if request.max_minutes
        else "no limit given; be realistic",
        pantry=_listed(pantry[:MAX_PANTRY], "not shared"),
        staples=", ".join(s for s in STAPLES if restrictions.mention(s) is None),
        pantry_rule=(
            "They want to cook from what they have: use nothing beyond these two lists."
            if brief.only is not None
            else "Prefer what they have, and keep anything they must buy to a few ordinary things."
        ),
        restrictions=_listed(
            [*turn.allergies, *turn.diets, *request.diets, *(f"no {a}" for a in request.avoid)],
            "nothing declared",
        ),
        blocked=_listed(sorted({singular(b) for b in restrictions.blocked}), "none"),
        gluten_free_rule=(
            "Gluten-free versions are fine when named in full in the ingredients, such as "
            '"gluten-free pasta" or "tamari".'
            if restrictions.mention("pasta") and restrictions.gluten_free("pasta")
            else ""
        ),
        sources=source_lines(sources, documents),
    )
    try:
        async with asyncio.timeout(COMPOSE_TIMEOUT_S):
            answer = await structured(
                chat_ask(
                    models.model_for("compose"),
                    [ChatMessage("system", system), ChatMessage("user", turn.query or "")],
                ),
                RecipeDraft,
                label="compose",
                check=lambda draft: recipe_problems(draft, brief),
            )
    except (ProviderError, TimeoutError) as error:
        log.warning("no recipe composed", error=type(error).__name__)
        return None
    draft = answer.value
    # The model says which numbers it used; the ids are ours, never its.
    taken = tuple(s for n, s in enumerate(sources, start=1) if n in draft.used)
    log.info(
        "recipe composed",
        prompt_id=prompt.id,
        prompt_version=prompt.version,
        model_id=answer.completion.model,
        repaired=answer.repaired,
        sources_offered=len(sources),
        sources_used=len(taken),
    )
    return Composed(_settle(draft, taken), taken, answer.completion.tokens_used or 0)


def _listed(values: Sequence[str], empty: str) -> str:
    return ", ".join(values) if values else empty


def _settle(draft: RecipeDraft, sources: Sequence[RetrievedRecipe]) -> ComposedRecipe:
    return ComposedRecipe(
        title=draft.title,
        description=draft.description or None,
        cuisine=draft.cuisine or None,
        servings=draft.servings,
        prep_time=draft.prepTime,
        cook_time=draft.cookTime,
        difficulty=draft.difficulty,
        ingredients=tuple(
            ComposedIngredient(i.name, i.amount, i.unit, i.notes or None, is_staple(i.name))
            for i in draft.ingredients
        ),
        steps=tuple(
            ComposedStep(
                number,
                s.instruction,
                None if s.duration is None else round(s.duration),
                s.tip or None,
            )
            for number, s in enumerate(draft.instructions, start=1)
        ),
        safety_note=draft.safetyNote or None,
        zero_waste_note=draft.zeroWasteNote or None,
        inspired_by=tuple(s.id for s in sources),
    )
