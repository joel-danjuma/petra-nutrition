"""The chat's tools: plain functions over the ports, each with a description and a schema.

Today the graph calls them itself (retrieve calls ``search_recipes``,
build_context calls ``get_pantry``). The ``ToolSpec`` beside each is what a
model would be offered if a later graph lets the model choose when to call
them; the function underneath does not change.
"""

from collections.abc import Mapping
from dataclasses import dataclass

from petra_agent.chat.turn import Turn
from petra_agent.retrieval import RecipeRetrieval, RetrievalRequest, RetrievedRecipe

type JsonSchema = Mapping[str, object]


@dataclass(frozen=True, slots=True)
class ToolSpec:
    name: str
    description: str
    parameters: JsonSchema


def get_pantry(turn: Turn) -> tuple[str, ...]:
    """What the cook has, from the request: ``pantryNames``, else ``currentPantryItems``.

    The agent holds no user data; the API sends the pantry with the turn
    (PREMIUM only, decided there). docs/agent-spec.md section 4, search, step 1.
    """
    return turn.pantry_names or turn.current_pantry_items


async def search_recipes(
    retrieval: RecipeRetrieval, turn: Turn, query: str | None, limit: int
) -> list[RetrievedRecipe]:
    """Library recipes for ``query`` and the cook's pantry, safe for their allergies and diets."""
    return await retrieval.search(
        RetrievalRequest(
            query=query,
            pantry=get_pantry(turn),
            allergies=turn.allergies,
            diets=turn.diets,
            limit=limit,
            owner_id=turn.user_id,
        )
    )


TOOLS: Mapping[str, ToolSpec] = {
    "search_recipes": ToolSpec(
        "search_recipes",
        "Search the recipe library. Results already exclude the cook's allergens and diet, "
        "and say which ingredients they have and which they would need.",
        {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "what the cook is looking for"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 20},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    ),
    "get_pantry": ToolSpec(
        "get_pantry",
        "The ingredients the cook has at home, as sent with this conversation.",
        {"type": "object", "properties": {}, "additionalProperties": False},
    ),
}
