"""The chat graph's nodes: plain functions from state (and the ports) to a state update.

None of them imports LangGraph. Each takes the JSON-shaped state and a
``ChatDeps`` and returns the keys it sets, so each is tested by calling it.

    understand     what the cook is asking for (request.py)
    retrieve       search the library; keep up to three recipes that answer it
    compose        when none does, write one from the best recipe for each part
    build_context  render the pinned system prompt: the cook, and what was found
    generate       one call to the respond-role model for the words around the cards
    post_check     hold those words to the cook's allergies and diet

Which recipes are shown is decided here, in code. The respond model describes
them; it cannot add one, and a card is never lost because it forgot a marker.
"""

import asyncio
import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from typing import Any, TypedDict

from pydantic import TypeAdapter

from petra_agent.chat.compose import compose_recipe, find_sources
from petra_agent.chat.guard import GuardedStreamer, asked_about, suggests
from petra_agent.chat.markdown import strip_markdown
from petra_agent.chat.matching import (
    MAX_CARDS,
    fitting,
    is_dish,
    is_safe,
    named_by_technique,
    search_foods,
    uses,
)
from petra_agent.chat.request import RecipeRequest
from petra_agent.chat.request import understand as read_request
from petra_agent.chat.tools import get_pantry, restrictions_for, search_recipes
from petra_agent.chat.turn import PROFILE_UNAVAILABLE, ComposedRecipe, Reply, Turn
from petra_agent.chat.turn_context import emit_chunk, emit_node, streaming
from petra_agent.enrich import RecipeToEnrich, grounded_nutrition
from petra_agent.food_terms import (
    Restrictions,
    allergen_spellings,
    expand_diet,
    first_mention,
    term_spellings,
)
from petra_agent.log import get_logger
from petra_agent.nutrition.analyse import Breakdown, IngredientLine
from petra_agent.ports import (
    ChatMessage,
    ChatRole,
    FoodDatabase,
    ModelProvider,
    ProviderError,
    RecipeDocument,
)
from petra_agent.prompt_store import PromptStore
from petra_agent.retrieval import RecipeRetrieval, RetrievedRecipe, against_pantry

log = get_logger(__name__)

CHAT_PROMPT = "chat_system"
# Wide enough that a recipe with everything named is found among those with some of it.
SEARCH_POOL = 60
# Macros are a detail on the card; a slow food database must not hold up dinner.
NUTRITION_TIMEOUT_S = 8.0


@dataclass(frozen=True, slots=True)
class ChatDeps:
    retrieval: RecipeRetrieval
    models: ModelProvider
    prompts: PromptStore
    # Macros for a composed recipe; without one it is shown without them.
    foods: FoodDatabase | None = None


class ChatState(TypedDict, total=False):
    """Everything is JSON: dicts and lists, never dataclasses, so state can be checkpointed."""

    turn: dict[str, Any]
    request: dict[str, Any]
    # Every candidate the search returned, for compose to draw on.
    pool: list[dict[str, Any]]
    # The library recipes shown as cards.
    retrieved: list[dict[str, Any]]
    composed: dict[str, Any] | None
    nutrition: dict[str, Any] | None
    assumptions: list[str]
    compromises: list[str]
    prompt: dict[str, Any]
    llm_messages: list[dict[str, str]]
    reply: dict[str, Any]
    # Spent before the reply itself was written.
    tokens: int


# ---------------------------------------------------------------- state <-> domain

# Rebuild the frozen dataclasses, tuples and all, from what survived JSON.
_TURN: TypeAdapter[Turn] = TypeAdapter(Turn)
_REQUEST: TypeAdapter[RecipeRequest] = TypeAdapter(RecipeRequest)
_RECIPES: TypeAdapter[list[RetrievedRecipe]] = TypeAdapter(list[RetrievedRecipe])
_COMPOSED: TypeAdapter[ComposedRecipe | None] = TypeAdapter(ComposedRecipe | None)
_NUTRITION: TypeAdapter[Breakdown | None] = TypeAdapter(Breakdown | None)
_REPLY: TypeAdapter[Reply] = TypeAdapter(Reply)


def turn_to_state(turn: Turn) -> dict[str, Any]:
    return asdict(turn)


def turn_from_state(state: ChatState) -> Turn:
    return _TURN.validate_python(state["turn"])


def request_from_state(state: ChatState) -> RecipeRequest:
    return _REQUEST.validate_python(state.get("request", {}))


def recipes_from_state(state: ChatState) -> list[RetrievedRecipe]:
    return _RECIPES.validate_python(state.get("retrieved", []))


def reply_from_state(state: Mapping[str, Any]) -> Reply:
    return _REPLY.validate_python(state["reply"])


# ---------------------------------------------------------------- understand


async def understand(state: ChatState, deps: ChatDeps) -> ChatState:
    emit_node("router")
    turn = turn_from_state(state)
    request = await read_request(turn, deps.models, deps.prompts)
    request, notes = _within_limits(request, turn)
    return {"request": asdict(request), "compromises": notes, "assumptions": []}


def _within_limits(request: RecipeRequest, turn: Turn) -> tuple[RecipeRequest, list[str]]:
    """The request without what this cook cannot have, and what to tell them about it."""
    if not request.wants_recipe:
        return request, []
    restrictions = restrictions_for(turn, replace(request, avoid=()))
    kept: list[str] = []
    notes: list[str] = []
    for name in request.ingredients:
        if restrictions.mention(name) is None:
            kept.append(name)
        elif (swap := restrictions.gluten_free(name)) is not None:
            kept.append(swap)
            notes.append(f"{name.capitalize()} normally contains gluten, so look for {swap}.")
        else:
            notes.append(_left_out(name, turn, request))
    dish = request.dish
    if dish is not None and restrictions.mention(dish) is not None:
        if restrictions.gluten_free(dish) is None:
            notes.append(_left_out(dish, turn, request))
            dish = None
        else:
            notes.append(f"{dish.capitalize()} normally contains gluten, so this avoids it.")
    return replace(request, ingredients=tuple(kept), dish=dish), notes


def _left_out(name: str, turn: Turn, request: RecipeRequest) -> str:
    for allergy in turn.allergies:
        if first_mention(name, allergen_spellings([allergy])) is not None:
            return (
                f"You asked for {name}, but your profile lists an allergy ({allergy}), "
                "so I've left it out."
            )
    for diet in (*turn.diets, *request.diets):
        if first_mention(name, term_spellings(expand_diet(diet))) is not None:
            return (
                f"You asked for {name}, which doesn't fit your diet ({diet}), so I've left it out."
            )
    return f"I've left out {name}, which doesn't fit your profile."


# ---------------------------------------------------------------- retrieve


async def retrieve(state: ChatState, deps: ChatDeps) -> ChatState:
    turn, request = turn_from_state(state), request_from_state(state)
    if turn.max_retrieved == 0 or not request.wants_recipe:
        return {"retrieved": [], "pool": []}
    emit_node("search")
    restrictions = restrictions_for(turn, request)
    pantry = get_pantry(turn)
    try:
        found = await search_recipes(
            deps.retrieval,
            turn,
            request.search or turn.query,
            SEARCH_POOL,
            # They asked for a dish with these foods, whatever else is in the cupboard.
            pantry=search_foods(request.ingredients) if request.ingredients else pantry,
            request=request,
        )
    except Exception as error:
        # Retrieval is help, not the answer: a failed search still gets a reply.
        log.warning(
            "retrieval failed; answering without library recipes", error=type(error).__name__
        )
        found = []
    pool = [against_pantry(r, pantry) for r in found if is_safe(r, restrictions)]
    if request.something_else:
        pool = _not_offered_before(pool, turn)
    cards = (
        []
        if request.write_new
        else fitting(
            request,
            pool,
            has_pantry=bool(pantry),
            documents=await _methods(request, pool, deps.retrieval),
        )
    )
    limit = min(MAX_CARDS, turn.max_retrieved)
    log.info(
        "library searched",
        found=len(found),
        fitting=len(cards),
        named=len(request.ingredients),
        thread_id=turn.thread_id,
    )
    return {"retrieved": [asdict(r) for r in cards[:limit]], "pool": [asdict(r) for r in pool]}


def _not_offered_before(pool: list[RetrievedRecipe], turn: Turn) -> list[RetrievedRecipe]:
    said = " ".join(m.content.lower() for m in turn.messages if m.role == "assistant")
    return [r for r in pool if r.title.lower() not in said]


async def _methods(
    request: RecipeRequest, pool: Sequence[RetrievedRecipe], retrieval: RecipeRetrieval
) -> dict[str, RecipeDocument]:
    """The methods, when only they can show that a dish is a stir-fry."""
    if not pool or not named_by_technique(request.dish):
        return {}
    able = [r.id for r in pool if all(uses(i, r) for i in request.ingredients)]
    try:
        return {d.id: d for d in await retrieval.documents(able)}
    except Exception as error:
        log.warning("could not read recipe methods", error=type(error).__name__)
        return {}


# ---------------------------------------------------------------- compose


def needs_composing(state: ChatState) -> bool:
    return request_from_state(state).wants_recipe and not state.get("retrieved")


async def compose(state: ChatState, deps: ChatDeps) -> ChatState:
    turn, request = turn_from_state(state), request_from_state(state)
    emit_node("compose_recipe")
    restrictions = restrictions_for(turn, request)
    pool = _RECIPES.validate_python(state.get("pool", []))
    sources = await find_sources(turn, request, restrictions, pool, deps.retrieval)
    made = await compose_recipe(
        turn, request, restrictions, sources, deps.retrieval, deps.models, deps.prompts
    )
    if made is None:
        return _nearest(state, turn, request, pool)
    recipe = made.recipe
    emit_node("nutrition")
    nutrition = await _nutrition(recipe, deps)
    return {
        "composed": asdict(recipe),
        "nutrition": None if nutrition is None else asdict(nutrition),
        "assumptions": _assumptions(recipe, request, made.sources, bool(get_pantry(turn))),
        "tokens": made.tokens_used,
    }


def _nearest(
    state: ChatState, turn: Turn, request: RecipeRequest, pool: Sequence[RetrievedRecipe]
) -> ChatState:
    """No recipe could be written that passed: the closest library ones, said to be only that."""
    wanted = request.ingredients
    near = [
        r
        for r in pool
        if not (wanted or request.dish)
        or any(uses(i, r) for i in wanted)
        or (request.dish is not None and is_dish(request.dish, r))
    ][: min(MAX_CARDS, turn.max_retrieved)]
    notes = list(state.get("compromises", []))
    if near:
        notes.append("Nothing in the library has everything you asked for. These are the closest.")
    return {"retrieved": [asdict(r) for r in near], "composed": None, "compromises": notes}


async def _nutrition(recipe: ComposedRecipe, deps: ChatDeps) -> Breakdown | None:
    if deps.foods is None:
        return None
    lines = tuple(IngredientLine(i.name, i.amount, i.unit) for i in recipe.ingredients)
    try:
        async with asyncio.timeout(NUTRITION_TIMEOUT_S):
            found = await grounded_nutrition(
                RecipeToEnrich(recipe.title, recipe.cuisine, recipe.servings, lines, ()),
                deps.models,
                deps.foods,
            )
    except TimeoutError:
        log.warning("nutrition timed out; the recipe is shown without it")
        return None
    # Nothing matched is zeros, which would read as measured.
    return found if found is not None and found.counted else None


def _assumptions(
    recipe: ComposedRecipe,
    request: RecipeRequest,
    sources: Sequence[RetrievedRecipe],
    has_pantry: bool,
) -> list[str]:
    """What was decided for them, so they need not work it out from the card."""
    out = []
    if sources:
        out.append(f"Built from ideas in {_and([s.title for s in sources])}.")
    else:
        out.append("Nothing in the library came close, so this one is written from scratch.")
    if request.servings is None:
        out.append(f"Written to serve {recipe.servings}.")
    if staples := [i.name for i in recipe.ingredients if i.staple]:
        out.append(f"Assumes you have {_and(staples)}.")
    if request.from_pantry and not has_pantry:
        out.append("I couldn't see your pantry, so check you have everything.")
    return out


def _and(items: Sequence[str]) -> str:
    return items[0] if len(items) == 1 else f"{', '.join(items[:-1])} and {items[-1]}"


# ---------------------------------------------------------------- build_context


def _listed(values: Sequence[str], empty: str) -> str:
    return ", ".join(values) if values else empty


def recipe_lines(recipes: Sequence[RetrievedRecipe]) -> str:
    lines = []
    for r in recipes:
        cuisine = f" ({r.cuisine})" if r.cuisine else ""
        time = f" {r.total_time} min" if r.total_time else ""
        lines.append(
            f'"{r.title}"{cuisine}{time}'
            f" | already have: {_listed(r.matched, 'nothing listed')}"
            f" | needs: {_listed(r.missing, 'nothing more')}"
        )
    return "\n".join(lines)


def _briefing(state: ChatState) -> str:
    """What this turn found or wrote, for the model that has to talk about it."""
    request = request_from_state(state)
    composed = _COMPOSED.validate_python(state.get("composed"))
    recipes = recipes_from_state(state)
    parts: list[str] = []
    if composed is not None:
        parts.append(
            "You have just written this dish for them. The app shows the full recipe as a card "
            "under your reply, so do not list ingredients or steps.\n"
            f"Title: {composed.title}\n"
            f"Serves {composed.servings}, {composed.prep_time + composed.cook_time} minutes\n"
            f"Every ingredient: {', '.join(i.name for i in composed.ingredients)}\n"
            "In two or three sentences, name the dish, say why it suits what they asked for, and "
            "give the one thing that makes it work. Mention no food that is not in it."
        )
    elif recipes:
        ask = (
            "name each one by its exact title and say what sets it apart."
            if len(recipes) > 1
            else "name it by its exact title and say what makes it suit them."
        )
        parts.append(
            "The app shows these library recipes as cards under your reply, so do not list "
            "ingredients or steps.\n"
            f"{recipe_lines(recipes)}\n"
            f"In two or three sentences, {ask} Offer no other dish."
        )
    elif request.wants_recipe:
        parts.append(
            "They want a recipe and you have none to show this time. Say so in one sentence and "
            "suggest how to change the request, such as another ingredient or more time. Do not "
            "write a recipe or invent a dish."
        )
    else:
        parts.append(
            "They have not asked for a recipe. Answer what they said. Do not write out a recipe; "
            "if one would help, offer to find it."
        )
    if notes := state.get("compromises"):
        parts.append(
            "Say this plainly too, in one sentence, naming no substitute that is not above:\n"
            + "\n".join(notes)
        )
    return "\n\n".join(parts)


def build_context(state: ChatState, deps: ChatDeps) -> ChatState:
    turn, request = turn_from_state(state), request_from_state(state)
    prompt = deps.prompts.pinned(CHAT_PROMPT)
    system = prompt.render(
        pantry=_listed(get_pantry(turn), "not shared"),
        diets=_listed([*turn.diets, *request.diets], "none"),
        health_goals=_listed(turn.health_goals, "none"),
        allergies=_listed(turn.allergies, "none declared"),
        profile_note=(
            "Their saved profile could not be loaded, so their allergies may be missing from "
            "this list: say once, briefly, that you could not check allergies."
            if turn.profile_unavailable
            else ""
        ),
        briefing=_briefing(state),
    )
    # The caller's messages follow unmodified, system messages included (spec 4.8).
    messages = [{"role": "system", "content": system}]
    messages += [{"role": m.role, "content": m.content} for m in turn.messages]
    return {
        "prompt": {"id": prompt.id, "version": prompt.version},
        "llm_messages": messages,
    }


# ---------------------------------------------------------------- generate

_ROLES: dict[str, ChatRole] = {"system": "system", "user": "user", "assistant": "assistant"}

# Markers from before cards were chosen in code; an old reply in the history
# can teach a model to write one.
_ANY_MARKER = re.compile(r"\s*\[recipe:[^\]]*\]", re.IGNORECASE)
_DANGLING = re.compile(r"\s*\[recipe:[^\]]*$", re.IGNORECASE)


def clean_reply(text: str) -> str:
    """The reply as the app shows it: no markdown, no recipe markers."""
    return _DANGLING.sub("", _ANY_MARKER.sub("", strip_markdown(text))).strip()


def _wording(state: ChatState) -> tuple[Restrictions, frozenset[str]]:
    """What the reply's words must not offer, and the blocked words they may use anyway."""
    turn, request = turn_from_state(state), request_from_state(state)
    restrictions = restrictions_for(turn, request)
    composed = _COMPOSED.validate_python(state.get("composed"))
    if composed is not None:
        return restrictions, restrictions.licence(i.name for i in composed.ingredients)
    if not request.wants_recipe:
        return restrictions, asked_about(turn.query or "", restrictions)
    return restrictions, frozenset()


async def generate(state: ChatState, deps: ChatDeps) -> ChatState:
    """One respond-role call. When the turn streams, readers see sanitised text as it arrives.

    Streamed or not, the reply is the whole text with markdown stripped; that
    is what ``done`` carries, and it wins over whatever chunks the reader
    assembled (section 8.1).
    """
    turn = turn_from_state(state)
    messages = _messages(state)
    model = deps.models.model_for("respond")
    if streaming():
        restrictions, allowed = _wording(state)
        streamer = GuardedStreamer(restrictions, allowed)
        completion = await model.stream(messages, lambda delta: emit_chunk(streamer.feed(delta)))
        content = clean_reply(completion.text)
        emit_chunk(streamer.finish(content))
    else:
        completion = await model.complete(messages)
        content = clean_reply(completion.text)

    composed = _COMPOSED.validate_python(state.get("composed"))
    ids = () if composed is not None else tuple(r["id"] for r in state.get("retrieved", []))
    spent = state.get("tokens", 0)
    reply = Reply(
        content=content,
        type="generated_recipe" if composed else "recipe_suggestion" if ids else "text",
        recipe_ids=ids,
        model_id=completion.model,
        tokens_used=spent + (completion.tokens_used or 0)
        if spent or completion.tokens_used is not None
        else None,
        prompt_id=state["prompt"]["id"],
        prompt_version=state["prompt"]["version"],
        compromises=(
            *state.get("compromises", []),
            *((PROFILE_UNAVAILABLE,) if turn.profile_unavailable else ()),
        ),
        assumptions=tuple(state.get("assumptions", [])),
        recipe=composed,
        nutrition=_NUTRITION.validate_python(state.get("nutrition")),
    )
    return {"reply": asdict(reply)}


def _messages(state: ChatState) -> list[ChatMessage]:
    return [ChatMessage(_ROLES[m["role"]], m["content"]) for m in state["llm_messages"]]


# ---------------------------------------------------------------- post_check

CANNOT_ANSWER = (
    "I couldn't answer that in a way I'm sure is safe for the allergies and diet in your "
    "profile. Ask me for a recipe and I'll check every ingredient first."
)


async def post_check(state: ChatState, deps: ChatDeps) -> ChatState:
    """A reply that offers a food this cook must avoid is rewritten once, then replaced."""
    restrictions, allowed = _wording(state)
    reply = reply_from_state(state)
    offered = suggests(reply.content, restrictions, allowed)
    if offered is None and reply.content:
        return {}
    log.warning("reply rejected; asking for one rewrite", empty=not reply.content)
    content = ""
    if offered is not None:
        try:
            completion = await deps.models.model_for("respond").complete(
                [
                    *_messages(state),
                    ChatMessage("assistant", reply.content),
                    ChatMessage(
                        "user",
                        f"Your reply mentions {offered}, which I must avoid. Write the reply "
                        "again without naming it or anything else I must avoid. Reply with the "
                        "new text only.",
                    ),
                ]
            )
            content = clean_reply(completion.text)
        except ProviderError as error:
            log.warning("rewrite failed", error=type(error).__name__)
    if not content or suggests(content, restrictions, allowed) is not None:
        content = _plain_reply(state)
    return {"reply": asdict(replace(reply, content=content))}


def _plain_reply(state: ChatState) -> str:
    """Words that need no model, about cards already checked."""
    composed = _COMPOSED.validate_python(state.get("composed"))
    recipes = recipes_from_state(state)
    if composed is not None:
        return f"I've written you a recipe: {composed.title}."
    if recipes:
        return f"Here's what fits from the library: {_and([r.title for r in recipes])}."
    if request_from_state(state).wants_recipe:
        return "I don't have a recipe that fits that. Try another ingredient, or allow more time."
    return CANNOT_ANSWER
