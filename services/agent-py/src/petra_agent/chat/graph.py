"""The chat turn as a LangGraph graph.

    understand -> retrieve -> build_context -> generate -> post_check
                          \\-> compose -/     (when no library recipe answers the request)

This module is the only one that imports LangGraph. It wires the plain
functions in nodes.py into a graph and runs it; swapping the framework means
rewriting this file, not the nodes, the tools or the ports (ADR-003).

Every response is logged with the prompt and model that produced it.
"""

import os
from typing import Any

from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from petra_agent.chat import nodes
from petra_agent.chat.nodes import ChatDeps, ChatState, reply_from_state, turn_to_state
from petra_agent.chat.turn import Reply, Turn
from petra_agent.log import get_logger

log = get_logger(__name__)


type ChatGraph = CompiledStateGraph[ChatState, Any, ChatState, ChatState]


# LangChain's tracing switches. Any of them on would ship every prompt, the
# cook's allergies included, to LangSmith (agent-py CLAUDE.md: never log
# prompts or allergies unredacted).
TRACING_FLAGS = ("LANGSMITH_TRACING", "LANGCHAIN_TRACING_V2", "LANGCHAIN_TRACING")


class TracingEnabled(RuntimeError):
    pass


def refuse_tracing(environ: dict[str, str] | None = None) -> None:
    env = os.environ if environ is None else environ
    on = [
        flag for flag in TRACING_FLAGS if env.get(flag, "").strip().lower() in {"1", "true", "yes"}
    ]
    if on:
        raise TracingEnabled(
            f"{', '.join(on)} would send chat prompts, allergies included, to LangSmith; unset it"
        )


def build_chat_graph(deps: ChatDeps) -> ChatGraph:
    refuse_tracing()

    async def understand(state: ChatState) -> ChatState:
        return await nodes.understand(state, deps)

    async def retrieve(state: ChatState) -> ChatState:
        return await nodes.retrieve(state, deps)

    def after_retrieve(state: ChatState) -> str:
        return "compose" if nodes.needs_composing(state) else "build_context"

    async def compose(state: ChatState) -> ChatState:
        return await nodes.compose(state, deps)

    def build_context(state: ChatState) -> ChatState:
        return nodes.build_context(state, deps)

    async def generate(state: ChatState) -> ChatState:
        return await nodes.generate(state, deps)

    async def post_check(state: ChatState) -> ChatState:
        return await nodes.post_check(state, deps)

    graph = StateGraph(ChatState)
    graph.add_node("understand", understand)
    graph.add_node("retrieve", retrieve)
    graph.add_node("compose", compose)
    graph.add_node("build_context", build_context)
    graph.add_node("generate", generate)
    graph.add_node("post_check", post_check)
    graph.add_edge(START, "understand")
    graph.add_edge("understand", "retrieve")
    graph.add_conditional_edges("retrieve", after_retrieve, ["compose", "build_context"])
    graph.add_edge("compose", "build_context")
    graph.add_edge("build_context", "generate")
    graph.add_edge("generate", "post_check")
    graph.add_edge("post_check", END)
    return graph.compile()


async def run_chat_turn(turn: Turn, deps: ChatDeps, graph: ChatGraph | None = None) -> Reply:
    final = await (graph or build_chat_graph(deps)).ainvoke({"turn": turn_to_state(turn)})
    reply = reply_from_state(final)
    # Never the messages, the profile or the reply text: ids, versions and counts only.
    log.info(
        "chat response",
        prompt_id=reply.prompt_id,
        prompt_version=reply.prompt_version,
        model_id=reply.model_id,
        tokens_used=reply.tokens_used,
        retrieved=len(final.get("retrieved", [])),
        reply_type=reply.type,
        recipe_id=reply.recipe_id,
        cards=len(reply.recipe_ids),
        thread_id=turn.thread_id,
    )
    return reply
