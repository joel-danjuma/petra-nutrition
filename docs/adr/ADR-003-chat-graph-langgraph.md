# ADR-003: Chat as a LangGraph graph, with everything else framework-free

- **Status:** Accepted
- **Date:** 2026-12-02
- **Scope:** the Python agent (`services/agent-py`)
- **Update, 2026-12-30:** the turn now has the conditional route and the
  compose step this decision anticipated. services/agent-py/README.md has the
  current graph.

ADR-001 and ADR-002 are not in this folder yet. ADR-002 is reserved for the
retrieval evaluation, which needs labelled results first.

## Context

The Python agent is replacing the TypeScript one behind the same contract.
The TypeScript chat turn is a LangGraph graph (router, clarify, search,
compose, nutrition, respond; docs/agent-spec.md §4). The first Python chat
turn is smaller and linear:

```
retrieve -> build_context -> generate -> post_check
```

Even that has to grow into the full graph:

- conditional routing;
- a bounded compose retry loop;
- a clarify step that pauses the turn and resumes it with the user's answer;
- per-node progress frames in the SSE stream;
- state checkpointed in Redis between requests.

We had to decide whether the Python turn is built on a graph framework, and
if so how much of the agent that framework gets to own.

## Decision

**Use LangGraph for orchestration only.** `petra_agent/chat/graph.py` is the
one module that imports it. It turns plain functions into nodes, wires the
edges, and runs the graph.

**Keep everything else framework-free:**

| Concern | What it is | Not |
|---|---|---|
| Models | the `ChatModel` / `ModelProvider` ports, Groq over `httpx` (`adapters/groq.py`) | LangChain chat model classes |
| Model choice | `config/model_routing.toml`, validated at import | per-node model constructors |
| Prompts | `prompts/<name>/v<N>.md` with front matter, pinned in `config/prompts.toml` | `PromptTemplate`, prompt hubs |
| Nodes | `chat/nodes.py`: `(state, deps) -> update`, no framework import | LangChain runnables, chains |
| Tools | `chat/tools.py`: plain async functions plus a JSON-schema `ToolSpec` | `@tool`, `ToolNode`, agent executors |
| Retrieval, safety | `retrieval.py`, `food_terms.py`, the SQL | LangChain retrievers or vector stores |
| State | a `TypedDict` of JSON values | message objects, Pydantic state models |
| Observability | our structlog lines | LangSmith (refused at boot, below) |

## Why LangGraph

**What it gives us, that we would otherwise write ourselves:**

- **The graph we need next.** Conditional edges, a bounded compose retry
  loop, and `interrupt()` with resume for the clarify node. Writing those as
  hand-rolled control flow is where the TypeScript agent's turn logic was
  hardest to follow before it moved to a graph.
- **Checkpointing.** Pausing a turn and resuming it on the next request
  needs state saved between requests, keyed by thread. LangGraph's
  checkpointer interface is small, and we can implement it over plain Redis
  (no RediSearch), as the TypeScript agent's `checkpointer.ts` already does.
- **Streaming per node.** `astream(stream_mode="updates")` yields each node
  as it finishes, which is what the contract's `node` progress frames need.
- **The same model as the TypeScript agent.** Both agents' graphs have the
  same shape, node names and state rule (state must survive JSON), which
  makes porting and comparing behaviour node by node straightforward.

**The honest cost:**

- **More than today's graph needs.** For four linear nodes, LangGraph adds
  little over awaiting four functions in a row. We take it now for the
  branching, interrupts and checkpointing that come next, and so the nodes are
  shaped for a graph from the start.
- **18 packages.** These include `langchain-core` and `langsmith`, LangChain's
  tracing client.
- **API churn.** LangGraph moves quickly between releases.

**Alternatives considered:**

- **Plain `asyncio` orchestration.** Simplest today. Rejected because
  interrupt/resume and checkpointed state would have to be built and tested
  by us, and they are the hard part.
- **LangChain agents or tool-calling executors.** Rejected. They take over
  the model calls, the prompts and the tool loop, which are exactly the parts
  we keep in our own code for safety and testability.
- **A hand-written state machine.** Rejected for the same reason as plain
  `asyncio`, with more code.

## Consequences

- **The framework is contained.** If LangGraph's API moves, or we drop it, the
  change is `chat/graph.py`. Nodes, tools, ports, prompts and routing are
  untouched.
- **Nodes are tested without LangGraph.** Each node is called directly with
  `FakeLLM` and `FakeRetriever`. Only one test runs the compiled graph, to
  check the node order.
- **State stays JSON.** Values are dicts and lists, with conversion to domain
  dataclasses at the node boundary, so a checkpointer can be attached without
  changing a node.
- **LangSmith tracing is refused.** `build_chat_graph` raises if
  `LANGSMITH_TRACING`, `LANGCHAIN_TRACING_V2` or `LANGCHAIN_TRACING` is on.
  Tracing would send every prompt, the cook's allergies included, to a third
  party. Our own log line per response carries `prompt_id`, `prompt_version`
  and `model_id`, and never message text or profile data.
- **Tools are not offered to the model yet.** The graph calls
  `search_recipes` and `get_pantry` itself. Letting the model choose would need
  tool calls in the `ChatModel` port and a tool loop in the graph. The tool
  functions and their schemas would not change.
- **Streaming does not go through LangGraph's streaming.** `/v1/chat/stream`
  passes a frame sink to the nodes through a context variable (state must
  stay JSON). The response runs the graph in its own task and cancels it the
  moment the client disconnects. The model call is cancelled with it, which
  closes the upstream connection.
- **Not yet ported from the TypeScript turn:**
  - the router, clarify, compose and nutrition nodes;
  - checkpointing;
  - the keyword-sniffed response types.

  The reply is `text`, or `recipe_suggestion` when the model names a recipe
  retrieval actually returned.
