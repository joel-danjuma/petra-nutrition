"""POST /v1/chat/stream: frames, failures, heartbeats, and a client that hangs up mid-reply."""

import asyncio
import json
from collections.abc import AsyncIterator, Callable, MutableMapping, Sequence
from typing import Any

import httpx
import pytest

from fakes import FakeLLM, FakeRecipeStore, StoredRecipe, ingredients
from harness import AUTHED, KEY, app_with, capture_logs, serve, settings
from petra_agent import contract
from petra_agent.adapters.openrouter import FallbackChatModel, OpenRouterModels
from petra_agent.chat.stream import ChatEventStream, encode_frame
from petra_agent.ports import (
    ChatMessage,
    ChatModel,
    Completion,
    ModelRole,
    ProviderUnavailable,
    RateLimited,
)

CHAT: dict[str, Any] = {
    "messages": [{"role": "user", "content": "leek ideas?"}],
    "user": {"id": "u1"},
    "context": {"pantryNames": ["leeks"]},
    "options": {"threadId": "session-9"},
}

# What the router reads in CHAT.
ROUTED = '{"wants_recipe": true, "ingredients": ["leek"], "search": "leek"}'

STORE = FakeRecipeStore([StoredRecipe("gratin", "Leek gratin", ingredients("leeks", "cream"))])


def frames(body: str) -> list[dict[str, Any]]:
    """Each SSE frame as {event, data}; a heartbeat comment as {event: "ping"}."""
    out: list[dict[str, Any]] = []
    for block in body.split("\n\n"):
        if not block:
            continue
        if block.startswith(":"):
            out.append({"event": "ping"})
            continue
        fields = dict(line.split(": ", 1) for line in block.splitlines())
        out.append({"event": fields["event"], "data": json.loads(fields["data"])})
    return out


# ---------------------------------------------------------------- the happy path


async def test_a_turn_streams_progress_then_sanitised_chunks_then_done() -> None:
    llm = FakeLLM(ROUTED, "The **leek gratin** suits you. [recipe:gratin]")
    app = app_with(store=STORE, llm=llm)  # Before capturing: create_app configures logging.

    with capture_logs() as logs:
        async with serve(app) as agent:
            response = await agent.post("/v1/chat/stream", json=CHAT, headers=AUTHED)

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["cache-control"] == "no-cache, no-transform"
    assert response.headers["x-accel-buffering"] == "no"
    got = frames(response.text)
    assert [f["data"]["node"] for f in got if f["event"] == "node"] == ["router", "search"]
    assert got[1]["data"] == {"node": "search", "label": "Looking through your recipes"}
    chunks = [f["data"]["content"] for f in got if f["event"] == "chunk"]
    [done] = [f for f in got if f["event"] == "done"]
    assert got[-1] is done
    assert "".join(chunks) == done["data"]["content"] == "The leek gratin suits you."
    assert not any("*" in c or "[recipe" in c for c in chunks)
    assert (done["data"]["recipeId"], done["data"]["recipeIds"]) == ("gratin", ["gratin"])
    for frame in got:
        contract.StreamEvent.model_validate(frame)
    [line] = [e for e in logs if e["event"] == "chat response"]
    assert (line["prompt_id"], line["model_id"], line["thread_id"]) == (
        "chat_system",
        "fake-llm",
        "session-9",
    )


async def test_the_stream_declares_no_content_length() -> None:
    # A stream's length is unknown when its headers go out. A declared one (even
    # 0) makes a real HTTP server refuse every frame after the headers: h11,
    # under uvicorn, raises "Too much data for declared Content-Length". The
    # in-process transport does not enforce it, so assert the header itself.
    app = app_with(store=STORE, llm=FakeLLM(ROUTED, "Leek gratin."))

    async with serve(app) as agent:
        response = await agent.post("/v1/chat/stream", json=CHAT, headers=AUTHED)

    assert response.status_code == 200
    assert "content-length" not in response.headers


def test_frames_are_one_data_line_of_json() -> None:
    frame = encode_frame("chunk", {"content": "two\n\nlines"}).decode()

    assert frame == 'event: chunk\ndata: {"content":"two\\n\\nlines"}\n\n'


# ---------------------------------------------------------------- failures


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (
            ProviderUnavailable("AI service is currently unavailable"),
            "AI service is currently unavailable",
        ),
        (
            RateLimited("Petra is at its rate limit. Try again in about 3 seconds."),
            "Petra is at its rate limit. Try again in about 3 seconds.",
        ),
        (RuntimeError("secret internal detail"), "AI service is currently unavailable"),
    ],
)
async def test_a_failed_turn_ends_in_an_error_frame(error: Exception, message: str) -> None:
    async with serve(app_with(store=STORE, llm=FakeLLM(ROUTED, error))) as agent:
        response = await agent.post("/v1/chat/stream", json=CHAT, headers=AUTHED)

    got = frames(response.text)
    assert got[-1] == {
        "event": "error",
        "data": {"code": "AGENT_STREAM_FAILED", "message": message},
    }
    assert not any(f["event"] == "done" for f in got)
    assert "secret internal detail" not in response.text


async def test_a_bad_body_is_refused_before_the_stream_opens() -> None:
    async with serve(app_with()) as agent:
        response = await agent.post("/v1/chat/stream", json={"messages": []}, headers=AUTHED)

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"


# ---------------------------------------------------------------- the response itself


Message = MutableMapping[str, Any]


def asgi_call(body: bytes) -> tuple[Callable[[], Any], list[Message], asyncio.Event]:
    """A receive that delivers ``body`` and then reports a disconnect once ``hang_up`` is set."""
    sent: list[Message] = []
    hang_up = asyncio.Event()
    delivered = False

    async def receive() -> Message:
        nonlocal delivered
        if not delivered:
            delivered = True
            return {"type": "http.request", "body": body, "more_body": False}
        await hang_up.wait()
        return {"type": "http.disconnect"}

    return receive, sent, hang_up


async def test_a_quiet_turn_sends_heartbeats() -> None:
    async def slow_turn() -> dict[str, Any]:
        await asyncio.sleep(0.05)
        return {"content": "ok", "type": "text", "assumptions": [], "compromises": []}

    receive, sent, _ = asgi_call(b"")

    async def send(message: Message) -> None:
        sent.append(message)

    await ChatEventStream(slow_turn, thread_id=None, heartbeat_s=0.01)(
        {"type": "http"}, receive, send
    )

    body = b"".join(m.get("body", b"") for m in sent).decode()
    assert body.startswith(": ping\n\n")
    assert frames(body)[-1]["event"] == "done"
    assert sent[-1] == {"type": "http.response.body", "body": b"", "more_body": False}


# ---------------------------------------------------------------- disconnect


def scope(path: str) -> dict[str, Any]:
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [(b"content-type", b"application/json"), (b"x-internal-key", KEY.encode())],
        "client": ("test", 1),
        "server": ("agent", 80),
    }


async def test_a_client_that_hangs_up_cancels_the_model_call_and_is_logged() -> None:
    # The model sends one delta, then stalls, as a slow upstream would.
    llm = FakeLLM(ROUTED, "Leek gratin is lovely tonight.", hang_after=1)
    app = app_with(store=STORE, llm=llm)
    receive, sent, hang_up = asgi_call(json.dumps(CHAT).encode())

    async def send(message: Message) -> None:
        sent.append(message)
        if b"event: chunk" in message.get("body", b""):
            hang_up.set()  # The reader has seen the first words, and leaves.

    with capture_logs() as logs:
        async with app.router.lifespan_context(app):
            await asyncio.wait_for(app(scope("/v1/chat/stream"), receive, send), timeout=5)

    body = b"".join(m.get("body", b"") for m in sent).decode()
    events = [f["event"] for f in frames(body)]
    assert events == ["node", "node", "chunk"]
    # The upstream call was cancelled, not left running, and never retried.
    assert llm.cancelled
    assert [role for role, _ in llm.calls] == ["router", "respond"] and llm.streamed == ["Leek "]
    [line] = [e for e in logs if e["event"] == "chat stream cancelled: client disconnected"]
    assert (line["chunks_sent"], line["thread_id"]) == (1, "session-9")
    assert not any(e["event"] == "chat response" for e in logs)


# ---------------------------------------------------------------- never retry after a token


class ScriptedStream(ChatModel):
    """Sends ``deltas``, then raises ``error``."""

    def __init__(self, deltas: Sequence[str], error: Exception | None, model_id: str) -> None:
        self.deltas = list(deltas)
        self.error = error
        self._model_id = model_id
        self.calls = 0

    @property
    def role(self) -> ModelRole:
        return "respond"

    @property
    def model_id(self) -> str:
        return self._model_id

    async def complete(self, messages: Sequence[ChatMessage]) -> Completion:
        raise AssertionError("streaming only")

    async def stream(
        self, messages: Sequence[ChatMessage], on_delta: Callable[[str], None]
    ) -> Completion:
        self.calls += 1
        for delta in self.deltas:
            on_delta(delta)
        if self.error is not None:
            raise self.error
        return Completion("".join(self.deltas), self._model_id)


async def test_a_stream_never_falls_back_once_a_token_has_been_sent() -> None:
    primary = ScriptedStream(["Hello"], RateLimited("limited"), "smart")
    fallback = ScriptedStream(["Hi"], None, "fast")
    seen: list[str] = []

    with pytest.raises(RateLimited):
        await FallbackChatModel(primary, fallback).stream([], seen.append)

    assert seen == ["Hello"] and fallback.calls == 0


async def test_a_stream_limited_before_its_first_token_falls_back_once() -> None:
    primary = ScriptedStream([], RateLimited("limited"), "smart")
    fallback = ScriptedStream(["Hi"], None, "fast")
    seen: list[str] = []

    reply = await FallbackChatModel(primary, fallback).stream([], seen.append)

    assert (seen, reply.model, fallback.calls) == (["Hi"], "fast", 1)


class StallingBody(httpx.AsyncByteStream):
    """One SSE delta, then silence until closed."""

    def __init__(self) -> None:
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b'data: {"choices":[{"index":0,"delta":{"content":"Leek"}}]}\n\n'
        await asyncio.Event().wait()

    async def aclose(self) -> None:
        self.closed = True


async def test_cancelling_an_openrouter_stream_closes_the_upstream_connection_and_logs_it() -> None:
    body = StallingBody()
    transport = httpx.MockTransport(lambda request: httpx.Response(200, stream=body))
    async with httpx.AsyncClient(transport=transport) as http:
        model = OpenRouterModels(settings(), http).model_for("respond")
        first = asyncio.Event()

        with capture_logs() as logs:
            task = asyncio.create_task(model.stream([], lambda delta: first.set()))
            await asyncio.wait_for(first.wait(), timeout=5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    assert body.closed
    [line] = [e for e in logs if e["event"] == "openrouter stream cancelled"]
    assert (line["role"], line["deltas"]) == ("respond", 1)
