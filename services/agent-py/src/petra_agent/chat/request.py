"""What the cook is asking for, read from their latest message and the few before it.

One router-role call returns ``RequestDraft`` as JSON. It only reads: nothing
it says can relax an allergy, because the profile's restrictions are applied
in code to whatever comes after. If the call fails or its answer is unusable,
``read_plainly`` recognises the obvious phrasings, so "give me a recipe with
chicken and pasta" is still a recipe request when the router is down.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Any

from pydantic import BaseModel, field_validator

from petra_agent.chat.turn import Turn
from petra_agent.food_terms import (
    ALLERGEN_TERMS,
    DIET_EXCLUSIONS,
    FAMILIES,
    FOODS,
    expand_diet,
    ingredient_words,
    mentions,
    term_spellings,
)
from petra_agent.log import get_logger
from petra_agent.ports import ChatMessage, ModelProvider, ProviderError
from petra_agent.prompt_store import PromptStore
from petra_agent.structured import chat_ask, structured

log = get_logger(__name__)

ROUTER_PROMPT = "router"
MAX_NAMED = 8
# How much of the conversation a follow-up may refer back to.
HISTORY = 6
HISTORY_CHARS = 400
MINUTES = range(5, 481)
SERVINGS = range(1, 13)

# Words that ask for a meal without saying what kind.
_NOT_A_DISH = frozenset(
    [
        "dish",
        "recipe",
        "meal",
        "dinner",
        "lunch",
        "supper",
        "breakfast",
        "food",
        "idea",
        "something",
        "quick",
        "easy",
        "simple",
        "healthy",
        "cosy",
        "cozy",
        "nice",
        "good",
        "tasty",
        "light",
        "style",
        "new",
        "weeknight",
    ]
)


@dataclass(frozen=True, slots=True)
class RecipeRequest:
    wants_recipe: bool = False
    ingredients: tuple[str, ...] = ()
    dish: str | None = None
    avoid: tuple[str, ...] = ()
    # Diets asked for here, on top of the profile's. Never instead of them.
    diets: tuple[str, ...] = ()
    max_minutes: int | None = None
    servings: int | None = None
    from_pantry: bool = False
    something_else: bool = False
    write_new: bool = False
    search: str | None = None


def _names(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    names = (v.strip() for v in value if isinstance(v, str))
    return list(dict.fromkeys(n for n in names if 1 < len(n) < 60))[:MAX_NAMED]


class RequestDraft(BaseModel):
    """The router's answer. A field it got wrong is dropped; only wants_recipe is required."""

    wants_recipe: bool
    ingredients: list[str] = []
    dish: str | None = None
    avoid: list[str] = []
    diet: list[str] = []
    max_minutes: int | None = None
    servings: int | None = None
    from_pantry: bool = False
    something_else: bool = False
    write_new: bool = False
    search: str | None = None

    @field_validator("ingredients", "avoid", "diet", mode="before")
    @classmethod
    def _list(cls, value: Any) -> list[str]:
        return _names(value)

    @field_validator("dish", "search", mode="before")
    @classmethod
    def _text(cls, value: Any) -> str | None:
        return value.strip()[:80] or None if isinstance(value, str) else None

    @field_validator("max_minutes", mode="before")
    @classmethod
    def _minutes(cls, value: Any) -> int | None:
        return _whole(value, MINUTES)

    @field_validator("servings", mode="before")
    @classmethod
    def _servings(cls, value: Any) -> int | None:
        return _whole(value, SERVINGS)

    @field_validator("from_pantry", "something_else", "write_new", mode="before")
    @classmethod
    def _flag(cls, value: Any) -> bool:
        return value is True


def _whole(value: Any, allowed: range) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return int(value) if value == int(value) and int(value) in allowed else None


_LIMIT = re.compile(
    r"\b(\d{1,3})\s*[- ]?(minutes?|mins?|hours?|hrs?)\b|\b(half an hour)\b|\b(an hour)\b",
    re.IGNORECASE,
)


def stated_minutes(message: str) -> int | None:
    """A time limit written in the message: "20 minutes", "half an hour"."""
    found = _LIMIT.search(message)
    if found is None:
        return None
    if found[3]:
        return 30
    if found[4]:
        return 60
    minutes = int(found[1]) * (60 if found[2].lower().startswith("h") else 1)
    return minutes if minutes in MINUTES else None


def dish_name(dish: str | None, ingredients: Sequence[str]) -> str | None:
    """The kind of dish, without the ingredients or words that name no kind."""
    if dish is None:
        return None
    named = {w for i in ingredients for w in ingredient_words(i)}
    kept = [
        w
        for w in dish.split()
        if (words := ingredient_words(w))
        and not set(words) <= named | _NOT_A_DISH
        # "Vegetarian" is a diet, read as one, not a kind of dish.
        and not expand_diet(w)
    ]
    return " ".join(kept) or None


def _settle(draft: RequestDraft, message: str) -> RecipeRequest:
    return RecipeRequest(
        wants_recipe=draft.wants_recipe,
        ingredients=tuple(draft.ingredients),
        dish=dish_name(draft.dish, draft.ingredients),
        avoid=tuple(draft.avoid),
        # A diet the food tables do not know excludes nothing (KI-12).
        diets=tuple(d for d in draft.diet if expand_diet(d)),
        max_minutes=draft.max_minutes or (stated_minutes(message) if draft.wants_recipe else None),
        servings=draft.servings,
        from_pantry=draft.from_pantry,
        something_else=draft.something_else,
        write_new=draft.write_new,
        search=draft.search,
    )


_ASKS = re.compile(
    r"\b(give|find|show|suggest|recommend|create|write|make|get|want|need|send)\b[^.?!]*\brecipes?\b"
    r"|\brecipes? (with|using)\b"
    r"|\bwhat (can|should|could) (i|we) (cook|make|have for)\b"
    r"|\b(something|dinner|lunch|breakfast|supper|meal) (with|from|using|for)\b"
    r"|\b(dinner|lunch|breakfast|supper|meal) ideas?\b"
    r"|^\W*(?:please )?(cook|make) (me|us)\b",
    re.IGNORECASE,
)
# "Chicken with pasta stir fry": a few words, all about food, asking nothing.
_SHORT = 8
_ABOUT = re.compile(
    r"\?|\b(how|why|is|are|can|does|do|did|should|when|where|which|was|were|thanks?|store|freeze"
    r"|keep|substitute|calories|protein)\b",
    re.IGNORECASE,
)
_DIETS = {
    diet: re.compile(r"\b" + "[- ]".join(map(re.escape, diet.split("-"))) + r"\b")
    for diet in DIET_EXCLUSIONS
}
_ALLERGIC = re.compile(
    r"\b(?:allerg\w+|intoleran\w+) to ([^.?!;\n]{2,80})"
    r"|\b([a-z]+(?: [a-z]+)?) (?:allergy|intolerance)\b",
    re.IGNORECASE,
)
_PANTRY = re.compile(
    r"\b(what|with what) (i|we)('ve| have)( got)?\b|\bwithout shopping\b|\bneeds? using\b"
    r"|\bmy (pantry|fridge|cupboards?)\b",
    re.IGNORECASE,
)
_LEFT_OUT = re.compile(
    r"\b(?:no|not|without|avoid|hate|except)\s+((?:[a-z]+\s+)?[a-z]+)", re.IGNORECASE
)
_FOOD_SPELLINGS = frozenset(term_spellings([*FOODS, *FAMILIES]))
_ALLERGEN_SPELLINGS = _FOOD_SPELLINGS | frozenset(term_spellings(ALLERGEN_TERMS))


def declared_allergies(turn: Turn) -> tuple[str, ...]:
    """Foods the cook has said, in this conversation, that they or a guest react to.

    Read in code, not left to the router: a profile without the allergy is
    exactly when someone types it.
    """
    said = [m.content for m in turn.messages if m.role == "user"]
    parts = [part for text in said for hit in _ALLERGIC.findall(text) for part in hit if part]
    return tuple(
        dict.fromkeys(m[0].lower() for p in parts for m in mentions(p, _ALLERGEN_SPELLINGS))
    )


def read_plainly(message: str) -> RecipeRequest:
    """The request without a model: a floor for when the router cannot answer."""
    avoided = {m[0].lower() for part in _LEFT_OUT.findall(message) for m in foods_in(part)}
    named = dict.fromkeys(m[0].lower() for m in foods_in(message) if m[0].lower() not in avoided)
    just_food = bool(named) and len(message.split()) <= _SHORT and not _ABOUT.search(message)
    return RecipeRequest(
        wants_recipe=just_food or _ASKS.search(message) is not None,
        ingredients=tuple(named)[:MAX_NAMED],
        avoid=tuple(sorted(avoided)),
        diets=tuple(d for d, said in _DIETS.items() if said.search(message.lower())),
        max_minutes=stated_minutes(message),
        from_pantry=_PANTRY.search(message) is not None,
    )


def foods_in(text: str) -> list[re.Match[str]]:
    return mentions(text, _FOOD_SPELLINGS)


def _conversation(turn: Turn) -> str:
    said = [m for m in turn.messages if m.role != "system"][-HISTORY:]
    *before, latest = said
    lines = [f"{m.role}: {m.content[:HISTORY_CHARS]}" for m in before]
    earlier = "EARLIER IN THE CONVERSATION\n" + "\n".join(lines) + "\n\n" if lines else ""
    return f"{earlier}THE LATEST MESSAGE\n{latest.content}"


async def understand(turn: Turn, models: ModelProvider, prompts: PromptStore) -> RecipeRequest:
    request = await _read(turn, models, prompts)
    avoid = dict.fromkeys((*request.avoid, *declared_allergies(turn)))
    return replace(request, avoid=tuple(avoid))


async def _read(turn: Turn, models: ModelProvider, prompts: PromptStore) -> RecipeRequest:
    message = turn.query
    if not message:
        return RecipeRequest()
    try:
        answer = await structured(
            chat_ask(
                models.model_for("router"),
                [
                    ChatMessage("system", prompts.pinned(ROUTER_PROMPT).render()),
                    ChatMessage("user", _conversation(turn)),
                ],
            ),
            RequestDraft,
            label="router",
        )
    except ProviderError as error:
        log.warning("router failed; reading the message plainly", error=type(error).__name__)
        return read_plainly(message)
    return _settle(answer.value, message)
