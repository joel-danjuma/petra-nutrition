"""The chat graph's nodes: plain functions from state (and the ports) to a state update.

None of them imports LangGraph. Each takes the JSON-shaped state and a
``ChatDeps`` and returns the keys it sets, so each is tested by calling it.

    retrieve       search the library for the latest message (the search_recipes tool)
    build_context  render the pinned system prompt with the cook's profile and the recipes
    generate       one call to the respond-role model; parse the recipe marker
    post_check     a pass-through for now; where checks on the reply will go
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import Any, TypedDict

from petra_agent.chat.markdown import SafeStreamer, strip_markdown
from petra_agent.chat.tools import get_pantry, search_recipes
from petra_agent.chat.turn import PROFILE_UNAVAILABLE, Message, Reply, Turn
from petra_agent.chat.turn_context import emit_chunk, emit_node, streaming
from petra_agent.log import get_logger
from petra_agent.ports import ChatMessage, ChatRole, ModelProvider
from petra_agent.prompt_store import PromptStore
from petra_agent.retrieval import RecipeRetrieval, RetrievedRecipe

log = get_logger(__name__)

CHAT_PROMPT = "chat_system"


@dataclass(frozen=True, slots=True)
class ChatDeps:
    retrieval: RecipeRetrieval
    models: ModelProvider
    prompts: PromptStore


class ChatState(TypedDict, total=False):
    """Everything is JSON: dicts and lists, never dataclasses, so state can be checkpointed."""

    turn: dict[str, Any]
    retrieved: list[dict[str, Any]]
    prompt: dict[str, Any]
    llm_messages: list[dict[str, str]]
    reply: dict[str, Any]


# ---------------------------------------------------------------- state <-> domain


def turn_to_state(turn: Turn) -> dict[str, Any]:
    return asdict(turn)


def turn_from_state(state: ChatState) -> Turn:
    data = dict(state["turn"])
    data["messages"] = tuple(Message(**m) for m in data["messages"])
    for key in ("pantry_names", "current_pantry_items", "allergies", "diets", "health_goals"):
        data[key] = tuple(data[key])
    return Turn(**data)


def recipes_from_state(state: ChatState) -> list[RetrievedRecipe]:
    recipes = []
    for item in state.get("retrieved", []):
        data = dict(item)
        for key in ("dietary_tags", "ingredients", "matched", "missing", "reasons"):
            data[key] = tuple(data[key])
        recipes.append(RetrievedRecipe(**data))
    return recipes


def reply_from_state(state: Mapping[str, Any]) -> Reply:
    data = dict(state["reply"])
    data["compromises"] = tuple(data["compromises"])
    return Reply(**data)


# ---------------------------------------------------------------- retrieve


async def retrieve(state: ChatState, deps: ChatDeps) -> ChatState:
    turn = turn_from_state(state)
    if turn.max_retrieved == 0:
        return {"retrieved": []}
    emit_node("search")
    try:
        found = await search_recipes(deps.retrieval, turn, turn.query, turn.max_retrieved)
    except Exception as error:
        # Retrieval is help, not the answer: a failed search still gets a reply.
        log.warning(
            "retrieval failed; answering without library recipes", error=type(error).__name__
        )
        found = []
    return {"retrieved": [asdict(r) for r in found]}


# ---------------------------------------------------------------- build_context


def _listed(values: Sequence[str], empty: str) -> str:
    return ", ".join(values) if values else empty


def recipe_lines(recipes: Sequence[RetrievedRecipe]) -> str:
    if not recipes:
        return "(no library recipe matched)"
    lines = []
    for r in recipes:
        cuisine = f" ({r.cuisine})" if r.cuisine else ""
        lines.append(
            f'[{r.id}] "{r.title}"{cuisine} {r.total_time} min'
            f" | already have: {_listed(r.matched, 'nothing listed')}"
            f" | needs: {_listed(r.missing, 'nothing more')}"
        )
    return "\n".join(lines)


def build_context(state: ChatState, deps: ChatDeps) -> ChatState:
    turn = turn_from_state(state)
    prompt = deps.prompts.pinned(CHAT_PROMPT)
    system = prompt.render(
        pantry=_listed(get_pantry(turn), "not shared"),
        diets=_listed(turn.diets, "none"),
        health_goals=_listed(turn.health_goals, "none"),
        allergies=_listed(turn.allergies, "none declared"),
        profile_note=(
            "Their saved profile could not be loaded, so their allergies may be missing from "
            "this list: say once, briefly, that you could not check allergies."
            if turn.profile_unavailable
            else ""
        ),
        recipes=recipe_lines(recipes_from_state(state)),
    )
    # The caller's messages follow unmodified, system messages included (spec 4.8).
    messages = [{"role": "system", "content": system}]
    messages += [{"role": m.role, "content": m.content} for m in turn.messages]
    return {"prompt": {"id": prompt.id, "version": prompt.version}, "llm_messages": messages}


# ---------------------------------------------------------------- generate

_ROLES: Mapping[str, ChatRole] = {"system": "system", "user": "user", "assistant": "assistant"}

_MARKER = re.compile(r"\[recipe:\s*([^\]\s]+)\s*\]", re.IGNORECASE)
# Every marker, empty or not, is removed from what the reader sees.
_ANY_MARKER = re.compile(r"\s*\[recipe:[^\]]*\]", re.IGNORECASE)
# A marker cut off by the end of the reply (a token limit, say): never shown.
_DANGLING = re.compile(r"\s*\[recipe:[^\]]*$", re.IGNORECASE)


def extract_recipe_ref(text: str, candidates: Sequence[str]) -> tuple[str, str | None]:
    """The reply without ``[recipe:<id>]`` markers, and the id if it names a candidate.

    An id the model made up is dropped, never passed on: only a recipe
    retrieval actually returned can become a card. A marker the reply ends in
    the middle of is removed too.
    """
    known = {c.lower(): c for c in candidates}
    recipe_id = next(
        (known[m.group(1).lower()] for m in _MARKER.finditer(text) if m.group(1).lower() in known),
        None,
    )
    return _DANGLING.sub("", _ANY_MARKER.sub("", text)).strip(), recipe_id


async def generate(state: ChatState, deps: ChatDeps) -> ChatState:
    """One respond-role call. When the turn streams, readers see sanitised text as it arrives.

    Streamed or not, the reply is the whole text, markdown stripped and the
    recipe marker parsed out; that is what ``done`` carries, and it wins over
    whatever chunks the reader assembled (section 8.1).
    """
    turn = turn_from_state(state)
    messages = [ChatMessage(_ROLES[m["role"]], m["content"]) for m in state["llm_messages"]]
    model = deps.models.model_for("respond")
    candidates = [r["id"] for r in state.get("retrieved", [])]
    if streaming():
        streamer = SafeStreamer()
        completion = await model.stream(messages, lambda delta: emit_chunk(streamer.feed(delta)))
        content, recipe_id = extract_recipe_ref(strip_markdown(completion.text), candidates)
        emit_chunk(streamer.finish(content))
    else:
        completion = await model.complete(messages)
        content, recipe_id = extract_recipe_ref(strip_markdown(completion.text), candidates)
    reply = Reply(
        content=content,
        type="recipe_suggestion" if recipe_id is not None else "text",
        recipe_id=recipe_id,
        model_id=completion.model,
        tokens_used=completion.tokens_used,
        prompt_id=state["prompt"]["id"],
        prompt_version=state["prompt"]["version"],
        compromises=(PROFILE_UNAVAILABLE,) if turn.profile_unavailable else (),
    )
    return {"reply": asdict(reply)}


# ---------------------------------------------------------------- post_check


def post_check(state: ChatState, deps: ChatDeps) -> ChatState:
    """Pass-through, for now. Where the reply will be checked before it leaves:
    the allergen terms against the text, as compose's validator does (spec 6.4)."""
    return {}
