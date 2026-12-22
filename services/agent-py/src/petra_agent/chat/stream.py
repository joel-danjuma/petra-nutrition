"""POST /v1/chat/stream: a chat turn as Server-Sent Events, in the contract's StreamEvent frames.

    event: node    {"node": "search", "label": "Looking through your recipes"}
    event: chunk   {"content": "..."}          sanitised text, as it arrives
    event: done    ChatResponse                 exactly once, on success
    event: error   {"code": "AGENT_STREAM_FAILED", "message": "..."}
    : ping                                      every 15 s while nothing else is sent

Frames are written only by ``encode_frame``: one ``data:`` line of compact
JSON, which can never contain the blank line that ends a frame (section 8.4).

The turn runs in its own task while this response watches the client. When
the client goes away, the task is cancelled at once, not at the next write:
cancellation reaches the model call, which closes the upstream connection,
so the provider stops generating and billing. The cancellation is logged.

Nothing is retried once the stream has started. A failure becomes an error
frame, and the client keeps the chunks it has; a rerun could not take them
back.
"""

import asyncio
import contextvars
import json
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import suppress
from typing import Any

from starlette.responses import Response
from starlette.types import Receive, Scope, Send

from petra_agent.chat.turn_context import SINK
from petra_agent.log import get_logger
from petra_agent.ports import GraphNode, ProviderError, TurnSink

log = get_logger(__name__)

HEARTBEAT_S = 15.0
HEARTBEAT = b": ping\n\n"
STREAM_FAILED = "AGENT_STREAM_FAILED"
UNAVAILABLE = "AI service is currently unavailable"

HEADERS: Mapping[str, str] = {
    "Cache-Control": "no-cache, no-transform",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}


def encode_frame(event: str, data: object) -> bytes:
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return f"event: {event}\ndata: {payload}\n\n".encode()


class QueueSink(TurnSink):
    """Frames into the response's queue, in the order the turn emits them."""

    def __init__(self, queue: "asyncio.Queue[bytes | None]") -> None:
        self._queue = queue
        self.chunks_sent = 0

    def node(self, node: GraphNode, label: str) -> None:
        self._queue.put_nowait(encode_frame("node", {"node": node, "label": label}))

    def chunk(self, text: str) -> None:
        self.chunks_sent += 1
        self._queue.put_nowait(encode_frame("chunk", {"content": text}))

    def interrupt(self, question: str, options: Sequence[str]) -> None:
        self._queue.put_nowait(
            encode_frame("interrupt", {"question": question, "options": list(options)})
        )


class _Disconnected(Exception):
    pass


async def _until_disconnect(receive: Receive) -> None:
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            return


class ChatEventStream(Response):
    """Runs ``turn`` and streams its frames; ``turn`` returns the ``done`` payload."""

    media_type = "text/event-stream"

    def __init__(
        self,
        turn: Callable[[], Awaitable[Mapping[str, Any]]],
        *,
        thread_id: str | None,
        heartbeat_s: float = HEARTBEAT_S,
    ) -> None:
        super().__init__(headers=dict(HEADERS), media_type=self.media_type)
        # Response.__init__ declares the length of its (empty) body, which on a
        # stream makes uvicorn refuse every frame after the headers.
        self.raw_headers = [(k, v) for k, v in self.raw_headers if k != b"content-length"]
        self._turn = turn
        self._thread_id = thread_id
        self._heartbeat_s = heartbeat_s

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        started = time.monotonic()
        queue: asyncio.Queue[bytes | None] = asyncio.Queue()
        sink = QueueSink(queue)
        context = contextvars.copy_context()
        context.run(SINK.set, sink)
        producing = asyncio.create_task(self._produce(queue), context=context)
        disconnect = asyncio.create_task(_until_disconnect(receive))

        try:
            await send({"type": "http.response.start", "status": 200, "headers": self.raw_headers})
            while True:
                frame = await self._next(queue, disconnect)
                if frame is None:
                    break
                await send({"type": "http.response.body", "body": frame, "more_body": True})
            await send({"type": "http.response.body", "body": b"", "more_body": False})
        except (_Disconnected, OSError):
            # OSError: a server that reports the disconnect by failing the write.
            await _cancel(producing)
            log.info(
                "chat stream cancelled: client disconnected",
                chunks_sent=sink.chunks_sent,
                elapsed_ms=round((time.monotonic() - started) * 1000),
                thread_id=self._thread_id,
            )
        finally:
            disconnect.cancel()
            await _cancel(producing)

    async def _next(
        self, queue: "asyncio.Queue[bytes | None]", disconnect: "asyncio.Task[None]"
    ) -> bytes | None:
        """The next frame, a heartbeat after a quiet spell, or ``_Disconnected``."""
        getting = asyncio.ensure_future(queue.get())
        try:
            done, _ = await asyncio.wait(
                {getting, disconnect},
                timeout=self._heartbeat_s,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            if not getting.done():
                getting.cancel()
        if disconnect in done:
            raise _Disconnected
        if getting in done:
            return getting.result()
        return HEARTBEAT

    async def _produce(self, queue: "asyncio.Queue[bytes | None]") -> None:
        try:
            done = await self._turn()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            log.exception("chat stream failed", thread_id=self._thread_id)
            # A ProviderError's message is written to be shown; anything else is not.
            message = str(error) if isinstance(error, ProviderError) else UNAVAILABLE
            queue.put_nowait(encode_frame("error", {"code": STREAM_FAILED, "message": message}))
        else:
            queue.put_nowait(encode_frame("done", dict(done)))
        finally:
            queue.put_nowait(None)


async def _cancel(task: "asyncio.Task[None]") -> None:
    if task.done():
        return
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task
