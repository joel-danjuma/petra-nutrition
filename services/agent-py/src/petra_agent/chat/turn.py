"""A chat turn's input and output as domain values: snake_case, no wire models.

The route converts the contract's ChatRequest into a ``Turn`` and a ``Reply``
back into a ChatResponse; nothing between those two points sees camelCase.
Everything here survives ``asdict`` to JSON, because the graph's state must
(it is checkpointed once a checkpointer is attached).
"""

from dataclasses import dataclass
from typing import Literal

from petra_agent.nutrition.analyse import Breakdown
from petra_agent.ports import ChatRole

ReplyType = Literal["text", "recipe_suggestion", "generated_recipe"]
Difficulty = Literal["EASY", "MEDIUM", "HARD"]

DEFAULT_MAX_RETRIEVED = 6


@dataclass(frozen=True, slots=True)
class Message:
    role: ChatRole
    content: str


@dataclass(frozen=True, slots=True)
class Turn:
    messages: tuple[Message, ...]
    user_id: str
    pantry_names: tuple[str, ...] = ()
    current_pantry_items: tuple[str, ...] = ()
    allergies: tuple[str, ...] = ()
    diets: tuple[str, ...] = ()
    health_goals: tuple[str, ...] = ()
    # The API could not read the profile: allergies may be missing, and the
    # reply must say they were not checked rather than imply they were.
    profile_unavailable: bool = False
    max_retrieved: int = DEFAULT_MAX_RETRIEVED
    thread_id: str | None = None

    @property
    def query(self) -> str | None:
        """The latest user message: what this turn is answering."""
        return next((m.content for m in reversed(self.messages) if m.role == "user"), None)


PROFILE_UNAVAILABLE = (
    "Your saved profile couldn't be loaded, so I couldn't check this against your allergies."
)


@dataclass(frozen=True, slots=True)
class ComposedIngredient:
    name: str
    amount: float
    unit: str
    notes: str | None = None
    # Assumed to be in any kitchen: never something to buy.
    staple: bool = False


@dataclass(frozen=True, slots=True)
class ComposedStep:
    step: int
    instruction: str
    duration: int | None = None
    tip: str | None = None


@dataclass(frozen=True, slots=True)
class ComposedRecipe:
    """A dish written for this cook. It has no id: nothing is stored until they save it."""

    title: str
    description: str | None
    cuisine: str | None
    servings: int
    prep_time: int
    cook_time: int
    difficulty: Difficulty
    ingredients: tuple[ComposedIngredient, ...]
    steps: tuple[ComposedStep, ...]
    safety_note: str | None = None
    zero_waste_note: str | None = None
    # Library recipes it took something from.
    inspired_by: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Reply:
    content: str
    type: ReplyType
    # The library recipes shown as cards, best first.
    recipe_ids: tuple[str, ...]
    model_id: str
    tokens_used: int | None
    prompt_id: str
    prompt_version: int
    compromises: tuple[str, ...] = ()
    assumptions: tuple[str, ...] = ()
    recipe: ComposedRecipe | None = None
    nutrition: Breakdown | None = None

    @property
    def recipe_id(self) -> str | None:
        return self.recipe_ids[0] if self.recipe_ids else None
