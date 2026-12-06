"""Groq's OpenAI-compatible chat API behind ChatModel and ModelProvider.

Talks HTTP directly over the shared ``httpx.AsyncClient`` rather than through a
vendor SDK, so the timeouts, the retry rule and what gets logged are all
decided here, in one reviewable place (KI-20).

Every failure leaves as a ``ProviderError`` whose message is safe to show a
user. Logs carry the status and Groq's error code, never a prompt, a reply or
Groq's own message, which can quote either.
"""

import asyncio
import json
import math
import re
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import httpx
from tenacity import AsyncRetrying, RetryCallState, retry_if_exception, stop_after_attempt

from petra_agent.adapters.retry_policy import UpstreamError, backoff_seconds, should_retry
from petra_agent.log import get_logger
from petra_agent.model_routing import ROUTING, RoleRoute, Routing, Tier
from petra_agent.ports import (
    ChatMessage,
    ChatModel,
    Completion,
    ModelProvider,
    ModelRole,
    ProviderUnavailable,
    RateLimited,
)
from petra_agent.settings import Settings

UNAVAILABLE = "AI service is currently unavailable"
DAILY_LIMIT = "Petra has reached today's AI usage limit. It resets at midnight UTC."
# What the TypeScript agent assumed when Groq named no wait.
DEFAULT_RETRY_AFTER_S = 2.0

_DAILY = re.compile(r"per day|\bTPD\b|\bRPD\b", re.IGNORECASE)
_TRY_AGAIN = re.compile(
    r"try again in (?:(?P<h>\d+)h)?(?:(?P<m>\d+)m(?!s))?(?:(?P<s>\d+(?:\.\d+)?)s)?",
    re.IGNORECASE,
)

log = get_logger(__name__)

Sleep = Callable[[float], Awaitable[None]]


class _Malformed(Exception):
    """A 200 whose body is not a usable completion."""


def _retry_after(response: httpx.Response, message: str) -> float | None:
    header = response.headers.get("retry-after")
    if header is not None:
        try:
            return max(0.0, float(header))
        except ValueError:
            pass
        try:
            when = parsedate_to_datetime(header)
        except (TypeError, ValueError):
            when = None
        if when is not None:
            return max(0.0, (when - datetime.now(UTC)).total_seconds())

    found = _TRY_AGAIN.search(message)
    if found is None or not any(found.group(g) for g in ("h", "m", "s")):
        return None
    return (
        int(found.group("h") or 0) * 3600
        + int(found.group("m") or 0) * 60
        + float(found.group("s") or 0)
    )


def _upstream(response: httpx.Response) -> UpstreamError:
    message, code = "", None
    try:
        error = response.json().get("error", {})
        message = str(error.get("message", ""))
        code = str(error["code"]) if error.get("code") else None
    except (ValueError, AttributeError):
        pass
    return UpstreamError(
        response.status_code,
        retry_after_s=_retry_after(response, message),
        daily=response.status_code == 429 and bool(_DAILY.search(message)),
        code=code,
    )


def _text_of(payload: object) -> tuple[str, str | None, int | None]:
    if not isinstance(payload, dict):
        raise _Malformed("body is not an object")
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise _Malformed("no choices")
    message = choices[0].get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, str):
        raise _Malformed("no content")
    model = payload.get("model")
    return content, model if isinstance(model, str) else None, _tokens(payload.get("usage"))


def _tokens(usage: object) -> int | None:
    total = usage.get("total_tokens") if isinstance(usage, dict) else None
    return total if isinstance(total, int) else None


class GroqChatModel(ChatModel):
    def __init__(
        self,
        *,
        role: ModelRole,
        model_id: str,
        route: RoleRoute,
        top_p: float,
        settings: Settings,
        http: httpx.AsyncClient,
        sleep: Sleep,
    ) -> None:
        self._role = role
        self._model_id = model_id
        self._route = route
        self._top_p = top_p
        self._settings = settings
        self._http = http
        self._sleep = sleep
        connect = settings.groq_connect_timeout_seconds
        self._timeout = httpx.Timeout(
            connect=connect, read=settings.groq_read_timeout_seconds, write=connect, pool=connect
        )

    @property
    def role(self) -> ModelRole:
        return self._role

    @property
    def model_id(self) -> str:
        return self._model_id

    async def complete(self, messages: Sequence[ChatMessage]) -> Completion:
        response = await self._send(self._body(messages, stream=False), stream=False)
        try:
            text, model, tokens = _text_of(response.json())
        except (ValueError, _Malformed) as error:
            raise self._unavailable("malformed completion", error) from error
        return Completion(text, model or self._model_id, tokens)

    async def stream(
        self, messages: Sequence[ChatMessage], on_delta: Callable[[str], None]
    ) -> Completion:
        # Retries end here: once the stream is open, a delta may be forwarded,
        # and a restart would send it twice (KI-36).
        response = await self._send(self._body(messages, stream=True), stream=True)
        parts: list[str] = []
        tokens: int | None = None
        finished = False
        try:
            async for line in response.aiter_lines():
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    finished = True
                    break
                chunk = json.loads(data)
                for choice in chunk.get("choices") or []:
                    delta = (choice.get("delta") or {}).get("content")
                    if delta:
                        parts.append(delta)
                        on_delta(delta)
                tokens = _tokens((chunk.get("x_groq") or {}).get("usage")) or tokens
        except (httpx.HTTPError, ValueError, AttributeError) as error:
            raise self._unavailable("stream broke", error) from error
        except asyncio.CancelledError:
            # The caller went away. Closing the response below drops the
            # connection, which is how Groq learns to stop generating.
            log.info(
                "groq stream cancelled", role=self._role, model=self._model_id, deltas=len(parts)
            )
            raise
        finally:
            await response.aclose()

        if not finished:
            raise self._unavailable("stream ended before [DONE]", None)
        return Completion("".join(parts), self._model_id, tokens)

    def _body(self, messages: Sequence[ChatMessage], *, stream: bool) -> dict[str, object]:
        route = self._route
        body: dict[str, object] = {
            "model": self._model_id,
            "messages": [{"role": m.role, "content": m.content} for m in messages],
            "temperature": route.temperature,
            "top_p": self._top_p,
            "max_completion_tokens": route.max_tokens,
            "reasoning_effort": route.reasoning_effort,
        }
        if route.json_mode:
            body["response_format"] = {"type": "json_object"}
        if stream:
            body["stream"] = True
        return body

    async def _send(self, body: dict[str, object], *, stream: bool) -> httpx.Response:
        """POST with the retry policy. Returns a 200; raises a ProviderError otherwise."""
        retrying = AsyncRetrying(
            stop=stop_after_attempt(self._settings.groq_max_attempts),
            retry=retry_if_exception(should_retry),
            wait=self._wait,
            sleep=self._sleep,
            before_sleep=self._log_retry,
            reraise=True,
        )
        try:
            async for attempt in retrying:
                with attempt:
                    return await self._attempt(body, stream=stream)
        except UpstreamError as error:
            raise self._mapped(error) from error
        except httpx.HTTPError as error:
            raise self._unavailable("request failed", error) from error
        raise AssertionError("unreachable: tenacity reraises the last failure")

    async def _attempt(self, body: dict[str, object], *, stream: bool) -> httpx.Response:
        request = self._http.build_request(
            "POST",
            f"{self._settings.groq_base_url}/chat/completions",
            json=body,
            headers={"Authorization": f"Bearer {self._settings.groq_api_key.get_secret_value()}"},
            timeout=self._timeout,
        )
        response = await self._http.send(request, stream=stream)
        if response.status_code == 200:
            return response
        if stream:
            await response.aread()
            await response.aclose()
        raise _upstream(response)

    @staticmethod
    def _wait(state: RetryCallState) -> float:
        error = state.outcome.exception() if state.outcome is not None else None
        if error is None:
            return 0.0
        return backoff_seconds(error, attempt=state.attempt_number)

    def _log_retry(self, state: RetryCallState) -> None:
        error = state.outcome.exception() if state.outcome is not None else None
        log.info(
            "retrying groq call",
            role=self._role,
            attempt=state.attempt_number,
            wait_s=round(state.upcoming_sleep, 2),
            reason=error.status if isinstance(error, UpstreamError) else type(error).__name__,
        )

    def _mapped(self, error: UpstreamError) -> Exception:
        fields = {"role": self._role, "model": self._model_id, "status": error.status}
        if error.status in (401, 403):
            log.error("groq rejected the api key", **fields)
            return ProviderUnavailable(UNAVAILABLE)
        if error.status != 429:
            log.warning("groq call failed", code=error.code, **fields)
            return ProviderUnavailable(UNAVAILABLE)

        log.warning(
            "groq rate limited", daily=error.daily, retry_after_s=error.retry_after_s, **fields
        )
        if error.daily:
            return RateLimited(DAILY_LIMIT, retry_after_s=error.retry_after_s, daily=True)
        wait = error.retry_after_s if error.retry_after_s is not None else DEFAULT_RETRY_AFTER_S
        return RateLimited(
            f"Petra is at its rate limit. Try again in about {math.ceil(wait)} seconds.",
            retry_after_s=wait,
        )

    def _unavailable(self, what: str, error: Exception | None) -> ProviderUnavailable:
        log.warning(
            f"groq {what}",
            role=self._role,
            model=self._model_id,
            error=type(error).__name__ if error is not None else None,
        )
        return ProviderUnavailable(UNAVAILABLE)


class FallbackChatModel(ChatModel):
    """Retries once on another model when the first is rate- or usage-limited (§7, KI-36).

    A stream falls back only if the limit came before its first token. Groq
    refuses before streaming anything, so that is the case today, and the
    guard keeps it true if a provider ever fails mid-reply.
    """

    def __init__(self, primary: ChatModel, fallback: ChatModel) -> None:
        self._primary = primary
        self._fallback = fallback

    @property
    def role(self) -> ModelRole:
        return self._primary.role

    @property
    def model_id(self) -> str:
        return self._primary.model_id

    async def complete(self, messages: Sequence[ChatMessage]) -> Completion:
        try:
            return await self._primary.complete(messages)
        except RateLimited:
            self._log_fallback()
            return await self._fallback.complete(messages)

    async def stream(
        self, messages: Sequence[ChatMessage], on_delta: Callable[[str], None]
    ) -> Completion:
        sent = False

        def forward(delta: str) -> None:
            nonlocal sent
            sent = True
            on_delta(delta)

        try:
            return await self._primary.stream(messages, forward)
        except RateLimited:
            # Never once a token has gone out: a second model would start the
            # reply over, and the reader would see its opening twice (KI-36).
            if sent:
                raise
            self._log_fallback()
            return await self._fallback.stream(messages, on_delta)

    def _log_fallback(self) -> None:
        log.warning(
            "rate limited; falling back",
            role=self.role,
            model=self._primary.model_id,
            fallback=self._fallback.model_id,
        )


class GroqModels(ModelProvider):
    """``model_for(role)``: the one way a node reaches a Groq model, routed by config."""

    def __init__(
        self,
        settings: Settings,
        http: httpx.AsyncClient,
        *,
        sleep: Sleep = asyncio.sleep,
        routing: Routing = ROUTING,
    ) -> None:
        self._settings = settings
        self._http = http
        self._sleep = sleep
        self._routing = routing

    def model_for(self, role: ModelRole, *, model: str | None = None) -> ChatModel:
        route = self._routing.route(role)
        primary = self._chat(role, model or self._tier(route.tier), route)
        if model is not None or route.fallback_tier is None:
            return primary
        fallback_route = route.model_copy(update={"reasoning_effort": "low"})
        return FallbackChatModel(
            primary, self._chat(role, self._tier(route.fallback_tier), fallback_route)
        )

    def _tier(self, tier: Tier) -> str:
        return (
            self._settings.groq_model_smart if tier == "smart" else self._settings.groq_model_fast
        )

    def _chat(self, role: ModelRole, model_id: str, route: RoleRoute) -> GroqChatModel:
        return GroqChatModel(
            role=role,
            model_id=model_id,
            route=route,
            top_p=self._routing.top_p,
            settings=self._settings,
            http=self._http,
            sleep=self._sleep,
        )
