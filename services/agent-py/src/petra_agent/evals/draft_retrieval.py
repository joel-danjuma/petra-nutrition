"""Draft candidate retrieval-eval queries from the recipe table, for a person to review and label.

Each draft starts from a plan made with a seeded RNG before any model call:
a query type (an even split across the three), a public recipe to write
about, and a random cook (pantry, allergies, diet). The model only writes the
query's wording. So a rerun with the same seed asks for the same things in
the same order; only the wording varies.

Nothing here judges relevance. Every draft leaves ``relevant_recipe_ids`` and
``graded_relevance`` empty, and the recipe a query was written from is not
recorded anywhere: it is often not the best answer (the cook may be allergic
to it), and knowing it would steer the labelling.

A reply is checked before it is kept, and redrafted with the reason when it
fails: it must be one short line, new, and of its type (a semantic query may
not name the recipe; a lexical one must name the recipe or an ingredient).
"""

import json
import random
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from petra_agent.evals.retrieval_dataset import QUERY_TYPES, QueryType, RetrievalCase, dump_cases
from petra_agent.food_terms import ingredient_key, normalise
from petra_agent.log import get_logger
from petra_agent.ports import ChatMessage, ChatModel, ModelProvider, ProviderError

log = get_logger(__name__)

DEFAULT_COUNT = 150
MAX_ATTEMPTS = 3
MAX_QUERY_CHARS = 160

# As people type them. Most cooks declare nothing.
ALLERGIES = (
    "peanut", "tree nuts", "shellfish", "fish", "dairy", "lactose intolerant", "gluten",
    "coeliac", "egg", "soy", "sesame", "mustard", "celery",
)  # fmt: skip
DIETS = ("vegetarian", "vegan", "pescatarian", "dairy-free", "gluten-free", "halal", "kosher")


@dataclass(frozen=True, slots=True)
class SeedRecipe:
    id: str
    title: str
    cuisine: str | None
    tags: tuple[str, ...]
    ingredients: tuple[str, ...]


class SeedRecipeSource(Protocol):
    async def public_recipes(self) -> list[SeedRecipe]:
        """Every public recipe, in a stable order."""
        ...


@dataclass(frozen=True, slots=True)
class Plan:
    query_type: QueryType
    recipe: SeedRecipe
    pantry: tuple[str, ...]
    allergies: tuple[str, ...]
    diet: str | None


@dataclass
class DraftReport:
    requested: int
    recipes: int
    drafted: int = 0
    model_calls: int = 0
    rejected: dict[str, int] = field(default_factory=dict)
    # False when the model stopped answering part-way; the drafts so far are kept.
    complete: bool = False

    def by_type(self, cases: Sequence[RetrievalCase]) -> dict[str, int]:
        return {t: sum(c.query_type == t for c in cases) for t in QUERY_TYPES}


class Stalled(Exception):
    """The model kept writing queries the checks rejected."""


class Rejected(Exception):
    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(detail)
        self.reason = reason
        self.detail = detail


# ---------------------------------------------------------------- planning


def type_schedule(count: int, rng: random.Random) -> list[QueryType]:
    """``count`` query types, as even a split as divides, in random order."""
    schedule = [QUERY_TYPES[i % len(QUERY_TYPES)] for i in range(count)]
    rng.shuffle(schedule)
    return schedule


def ingredient_pool(recipes: Sequence[SeedRecipe]) -> list[str]:
    """Distinct ingredient names across the corpus, one spelling per ingredient, sorted."""
    names: dict[str, str] = {}
    for recipe in recipes:
        for name in recipe.ingredients:
            clean = " ".join(name.lower().split())
            if clean:
                names.setdefault(ingredient_key(clean), clean)
    return sorted(names.values())


def plan(
    query_type: QueryType, recipes: Sequence[SeedRecipe], pool: Sequence[str], rng: random.Random
) -> Plan:
    recipe = rng.choice(recipes)
    if query_type == "pantry":
        # A pantry query needs a pantry, and one that meets the recipe somewhere.
        own = rng.sample(recipe.ingredients, min(len(recipe.ingredients), rng.randint(2, 4)))
        pantry = _distinct(
            [*(n.lower() for n in own), *rng.sample(pool, min(len(pool), rng.randint(1, 4)))]
        )
    else:
        pantry = _distinct(rng.sample(pool, min(len(pool), rng.choice((0, 0, 3, 4, 5, 6)))))
    allergies = tuple(rng.sample(ALLERGIES, rng.choices((0, 1, 2), weights=(50, 35, 15))[0]))
    diet = rng.choice(DIETS) if rng.random() < 0.4 else None
    return Plan(query_type, recipe, tuple(pantry), allergies, diet)


def _distinct(names: Sequence[str]) -> list[str]:
    seen: dict[str, str] = {}
    for name in names:
        seen.setdefault(ingredient_key(name), " ".join(name.split()))
    return list(seen.values())


# ---------------------------------------------------------------- prompting

SYSTEM = """You write search queries that home cooks type into a recipe app's search box.
You are given a recipe and a cook. Write ONE query of the requested type that this cook might
plausibly type and that the recipe could answer. Sound like a person, not a catalogue: lower
case is fine, short is good, and not every query needs to be a full sentence.

Query types:
- pantry: led by what the cook already has. Mention one to three pantry items, or ask what
  they can make with what they have. Do not name the recipe.
- lexical: names the dish, or one or two of its distinctive ingredients or its cuisine, the
  way someone types keywords. Two to six words.
- semantic: describes what they want (occasion, mood, texture, effort, time, weather)
  WITHOUT naming the dish or any word of its title.

Do not mention the cook's allergies or diet: the app sends those separately.
Reply with a JSON object and nothing else: {"query": "..."}"""


def messages(plan: Plan, retry: str | None = None) -> list[ChatMessage]:
    brief = {
        "query_type": plan.query_type,
        "recipe": {
            "title": plan.recipe.title,
            "cuisine": plan.recipe.cuisine,
            "tags": list(plan.recipe.tags),
            "ingredients": list(plan.recipe.ingredients[:12]),
        },
        "cook": {
            "pantry": list(plan.pantry),
            "allergies": list(plan.allergies),
            "diet": plan.diet,
        },
    }
    text = json.dumps(brief, ensure_ascii=False, indent=2)
    if retry is not None:
        text += f"\n\nYour last query was rejected: {retry}. Write a different one."
    return [ChatMessage("system", SYSTEM), ChatMessage("user", text)]


# ---------------------------------------------------------------- checking

_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$")


def parse_reply(text: str) -> str:
    try:
        payload = json.loads(_FENCE.sub("", text.strip()))
    except json.JSONDecodeError as error:
        raise Rejected("not_json", "the reply was not a JSON object") from error
    query = payload.get("query") if isinstance(payload, dict) else None
    if not isinstance(query, str):
        raise Rejected("not_json", 'the reply had no "query" string')
    return " ".join(query.split()).strip("\"' ")


def _words(text: str) -> set[str]:
    return {w for w in normalise(text) if len(w) > 3}


def check(plan: Plan, query: str, seen: Mapping[str, str]) -> None:
    """Raise ``Rejected`` unless ``query`` is one new, short query of the plan's type."""
    if len(query) < 3:
        raise Rejected("empty", "it was empty")
    if len(query) > MAX_QUERY_CHARS:
        raise Rejected("too_long", f"it was over {MAX_QUERY_CHARS} characters")
    if _dedupe_key(query) in seen:
        raise Rejected("duplicate", "it repeated an earlier query")
    title = _words(plan.recipe.title)
    if plan.query_type == "semantic" and _words(query) & title:
        raise Rejected("names_dish", "a semantic query may not use any word of the recipe title")
    if plan.query_type == "lexical":
        named = title | {w for n in plan.recipe.ingredients for w in _words(n)}
        if not _words(query) & named:
            raise Rejected("off_topic", "a lexical query must name the dish or an ingredient")


def _dedupe_key(query: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9\s]", " ", query.lower()).split())


# ---------------------------------------------------------------- the run


async def draft_queries(
    source: SeedRecipeSource,
    models: ModelProvider,
    *,
    count: int = DEFAULT_COUNT,
    seed: int = 0,
    model: str | None = None,
    max_attempts: int = MAX_ATTEMPTS,
) -> tuple[list[RetrievalCase], DraftReport]:
    """Up to ``count`` unlabelled cases. Stops early, ``complete`` False, if the model fails.

    A plan whose drafts are all rejected is replaced by a fresh plan of the
    same type, so the split stays even.
    """
    recipes = await source.public_recipes()
    report = DraftReport(requested=count, recipes=len(recipes))
    if not recipes:
        raise ValueError("there are no public recipes to draft queries from")

    rng = random.Random(seed)
    pool = ingredient_pool(recipes)
    chat = models.model_for("eval_draft", model=model)
    cases: list[RetrievalCase] = []
    seen: dict[str, str] = {}

    try:
        for query_type in type_schedule(count, rng):
            query, chosen = await _draft_one(
                query_type, recipes, pool, rng, chat, seen, report, max_attempts
            )
            case_id = f"ret-{len(cases) + 1:04d}"
            seen[_dedupe_key(query)] = case_id
            cases.append(
                RetrievalCase(
                    id=case_id,
                    query=query,
                    query_type=query_type,
                    pantry=list(chosen.pantry),
                    allergies=list(chosen.allergies),
                    diet=chosen.diet,
                    relevant_recipe_ids=[],
                    graded_relevance={},
                )
            )
    except (ProviderError, Stalled) as error:
        log.warning("drafting stopped early", drafted=len(cases), reason=str(error))
    else:
        report.complete = True

    report.drafted = len(cases)
    return cases, report


async def _draft_one(
    query_type: QueryType,
    recipes: Sequence[SeedRecipe],
    pool: Sequence[str],
    rng: random.Random,
    chat: ChatModel,
    seen: Mapping[str, str],
    report: DraftReport,
    max_attempts: int,
) -> tuple[str, Plan]:
    # A bound on fresh plans too, so a model that never complies ends the run
    # instead of spinning.
    for _ in range(10):
        chosen = plan(query_type, recipes, pool, rng)
        retry: str | None = None
        for _ in range(max_attempts):
            report.model_calls += 1
            completion = await chat.complete(messages(chosen, retry))
            try:
                query = parse_reply(completion.text)
                check(chosen, query, seen)
            except Rejected as rejected:
                report.rejected[rejected.reason] = report.rejected.get(rejected.reason, 0) + 1
                retry = rejected.detail
                continue
            return query, chosen
    raise Stalled(f"no acceptable {query_type} query in 10 plans")


# ---------------------------------------------------------------- the review file


def manifest_path(review: Path) -> Path:
    return review.with_name(review.name + ".meta.json")


def write_review(
    review: Path, cases: Sequence[RetrievalCase], report: DraftReport, *, model: str, seed: int
) -> None:
    """The drafts as JSONL, plus a sidecar recording how they were made (no recipe ids)."""
    review.parent.mkdir(parents=True, exist_ok=True)
    review.write_text(dump_cases(cases))
    meta = {
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "model": model,
        "seed": seed,
        "requested": report.requested,
        "drafted": report.drafted,
        "by_type": report.by_type(cases),
        "complete": report.complete,
        "public_recipes": report.recipes,
        "model_calls": report.model_calls,
        "rejected": report.rejected,
        "note": "Unlabelled drafts. Label relevance, then move reviewed cases into "
        "evals/datasets/retrieval.jsonl.",
    }
    manifest_path(review).write_text(json.dumps(meta, indent=2) + "\n")
