"""Where a streaming turn's frames go: a ``TurnSink`` in a context variable.

Not in graph state, because state must survive JSON and a sink is a live
object. A non-streaming turn has no sink, and every emit is a no-op. The
stream route sets the sink in the context it runs the turn's task in, and
asyncio carries it into every node.
"""

from collections.abc import Mapping
from contextvars import ContextVar

from petra_agent.log import get_logger
from petra_agent.ports import GraphNode, TurnSink

log = get_logger(__name__)

SINK: ContextVar[TurnSink | None] = ContextVar("petra_turn_sink", default=None)

# Product copy, rendered verbatim (services/agent/src/graph/turn-context.ts).
LABELS: Mapping[GraphNode, str] = {
    "router": "Reading your message",
    "search": "Looking through your recipes",
    "compose_recipe": "Writing you a recipe",
    "nutrition": "Working out the macros",
    "respond": "Putting it into words",
}


def streaming() -> bool:
    return SINK.get() is not None


def emit_node(node: GraphNode) -> None:
    sink = SINK.get()
    if sink is not None:
        sink.node(node, LABELS[node])


def emit_chunk(text: str) -> None:
    sink = SINK.get()
    if sink is not None and text:
        sink.chunk(text)
