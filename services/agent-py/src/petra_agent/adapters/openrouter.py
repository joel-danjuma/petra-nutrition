"""OpenRouter behind ChatModel, ModelProvider and VisionModel: one key, many vendors' models.

Talks HTTP directly over the shared ``httpx.AsyncClient`` rather than through a
vendor SDK, so the timeouts, the retry rule and what gets logged are all
decided here, in one reviewable place (KI-20).

Three things differ from a plain OpenAI-compatible API:

- A failure after the provider accepted the request arrives inside a 200, as
  an ``error`` object in the body or in a stream chunk. Both are failures here.
- Prompts carry allergies, so every request asks for providers that do not
  store prompts or train on them (``data_collection: deny``). A model offered
  only by providers that do is refused by OpenRouter rather than used.
- A parameter the model does not support (``temperature`` on some reasoning
  models, say) is ignored rather than rejected, so any model can fill any role.

Every failure leaves as a ``ProviderError`` whose message is safe to show a
user. Logs carry the status and OpenRouter's error code, never a prompt, a reply or
OpenRouter's own message, which can quote either.
"""

import asyncio
import base64
import json
import math
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import httpx
from tenacity import AsyncRetrying, RetryCallState, retry_if_exception, stop_after_attempt

from petra_agent.adapters.retry_policy import UpstreamError, backoff_seconds, should_retry
from petra_agent.log import get_logger
from petra_agent.model_routing import ROUTING, RoleRoute, Routing, Tier
from petra_agent.ports import (
    ChatMessage,
    ChatModel,
    Completion,
    Image,
    ModelProvider,
    ModelRole,
    ProviderUnavailable,
    RateLimited,
    VisionModel,
    VisionTask,
)
from petra_agent.settings import Settings

UNAVAILABLE = "AI service is currently unavailable"
DAILY_LIMIT = "Petra has reached today's AI usage limit. It resets at midnight UTC."
# Assumed when a rate limit names no wait.
DEFAULT_RETRY_AFTER_S = 2.0
# Output budgets from spec 3.6 and 3.7.
VISION_MAX_TOKENS: Mapping[VisionTask, int] = {"pantry_item": 1024, "receipt": 4096}

_DAILY = re.compile(r"per[ -]day", re.IGNORECASE)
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


def _error_type(error: dict[str, Any]) -> str | None:
    """OpenRouter's typed code ("rate_limit_exceeded"), else its numeric one."""
    metadata = error.get("metadata")
    kind = metadata.get("error_type") if isinstance(metadata, dict) else None
    code = kind or error.get("code")
    return str(code) if code else None


def _upstream(response: httpx.Response) -> UpstreamError:
    message, code = "", None
    try:
        error = response.json().get("error", {})
        message = str(error.get("message", ""))
        code = _error_type(error)
    except (ValueError, AttributeError):
        pass
    return UpstreamError(
        response.status_code,
        retry_after_s=_retry_after(response, message),
        daily=response.status_code == 429 and bool(_DAILY.search(message)),
        code=code,
    )


def _raise_embedded(payload: object) -> None:
    """Raise the error a 200 body or a stream chunk carries, if it carries one."""
    error = payload.get("error") if isinstance(payload, dict) else None
    if not isinstance(error, dict):
        return
    try:
        status = int(error.get("code") or 502)
    except (TypeError, ValueError):
        status = 502
    message = str(error.get("message", ""))
    raise UpstreamError(
        status,
        daily=status == 429 and bool(_DAILY.search(message)),
        code=_error_type(error),
    )


def _text_of(payload: object) -> tuple[str, str | None]:
    if not isinstance(payload, dict):
        raise _Malformed("body is not an object")
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise _Malformed("no choices")
    message = choices[0].get("message")
    content = message.get("content") if isinstance(message, dict) else None
    # Blank as well as missing: a reasoning model that spends its whole budget
    # thinking answers 200 with nothing in it.
    if not isinstance(content, str) or not content.strip():
        raise _Malformed("no content")
    return content, _model_of(payload)


def _model_of(payload: dict[str, Any]) -> str | None:
    model = payload.get("model")
    return model if isinstance(model, str) else None


@dataclass(frozen=True, slots=True)
class _Usage:
    tokens: int | None = None
    # What this call cost the account, in US dollars, as OpenRouter billed it.
    cost_usd: float | None = None


def _usage(raw: object) -> _Usage:
    if not isinstance(raw, dict):
        return _Usage()
    tokens, cost = raw.get("total_tokens"), raw.get("cost")
    return _Usage(
        tokens if isinstance(tokens, int) else None,
        float(cost) if isinstance(cost, int | float) else None,
    )


class _Transport:
    """One model's calls to the completions endpoint: timeouts, retries, errors, logs.

    ``role`` names the caller in the logs. Shared by chat and vision, so both
    fail, retry and stay quiet about prompts in the same way.
    """

    def __init__(
        self,
        *,
        role: str,
        model_id: str,
        read_timeout_s: float,
        settings: Settings,
        http: httpx.AsyncClient,
        sleep: Sleep,
    ) -> None:
        self._role = role
        self._model_id = model_id
        self._settings = settings
        self._http = http
        self._sleep = sleep
        connect = settings.openrouter_connect_timeout_seconds
        self._timeout = httpx.Timeout(
            connect=connect, read=read_timeout_s, write=connect, pool=connect
        )

    async def complete(self, body: dict[str, object]) -> Completion:
        response = await self.send(body, stream=False)
        try:
            payload = response.json()
            _raise_embedded(payload)
            text, model = _text_of(payload)
        except UpstreamError as error:
            raise self.mapped(error) from error
        except (ValueError, _Malformed) as error:
            raise self.unavailable("malformed completion", error) from error
        usage = _usage(payload.get("usage"))
        return Completion(text, model or self._model_id, usage.tokens, usage.cost_usd)

    async def send(self, body: dict[str, object], *, stream: bool) -> httpx.Response:
        """POST with the retry policy. Returns a 200; raises a ProviderError otherwise."""
        retrying = AsyncRetrying(
            stop=stop_after_attempt(self._settings.openrouter_max_attempts),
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
            raise self.mapped(error) from error
        except httpx.HTTPError as error:
            raise self.unavailable("request failed", error) from error
        raise AssertionError("unreachable: tenacity reraises the last failure")

    async def _attempt(self, body: dict[str, object], *, stream: bool) -> httpx.Response:
        request = self._http.build_request(
            "POST",
            f"{self._settings.openrouter_base_url}/chat/completions",
            json=body,
            headers={
                "Authorization": f"Bearer {self._settings.openrouter_api_key.get_secret_value()}"
            },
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
            "retrying openrouter call",
            role=self._role,
            attempt=state.attempt_number,
            wait_s=round(state.upcoming_sleep, 2),
            reason=error.status if isinstance(error, UpstreamError) else type(error).__name__,
        )

    def mapped(self, error: UpstreamError) -> Exception:
        fields = {"role": self._role, "model": self._model_id, "status": error.status}
        if error.status in (401, 403):
            # 403 is also a spending limit on the key, or a moderation block.
            log.error("openrouter refused the key or request", code=error.code, **fields)
            return ProviderUnavailable(UNAVAILABLE)
        if error.status == 402:
            log.error("openrouter account is out of credits", **fields)
            return ProviderUnavailable(UNAVAILABLE)
        if error.status != 429:
            log.warning("openrouter call failed", code=error.code, **fields)
            return ProviderUnavailable(UNAVAILABLE)

        log.warning(
            "openrouter rate limited",
            daily=error.daily,
            retry_after_s=error.retry_after_s,
            **fields,
        )
        if error.daily:
            return RateLimited(DAILY_LIMIT, retry_after_s=error.retry_after_s, daily=True)
        wait = error.retry_after_s if error.retry_after_s is not None else DEFAULT_RETRY_AFTER_S
        return RateLimited(
            f"Petra is at its rate limit. Try again in about {math.ceil(wait)} seconds.",
            retry_after_s=wait,
        )

    def unavailable(self, what: str, error: Exception | None) -> ProviderUnavailable:
        log.warning(
            f"openrouter {what}",
            role=self._role,
            model=self._model_id,
            error=type(error).__name__ if error is not None else None,
        )
        return ProviderUnavailable(UNAVAILABLE)


class OpenRouterChatModel(ChatModel):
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
        self._transport = _Transport(
            role=role,
            model_id=model_id,
            read_timeout_s=settings.openrouter_read_timeout_seconds,
            settings=settings,
            http=http,
            sleep=sleep,
        )

    @property
    def role(self) -> ModelRole:
        return self._role

    @property
    def model_id(self) -> str:
        return self._model_id

    async def complete(self, messages: Sequence[ChatMessage]) -> Completion:
        return await self._transport.complete(self._body(messages, stream=False))

    async def stream(
        self, messages: Sequence[ChatMessage], on_delta: Callable[[str], None]
    ) -> Completion:
        # Retries end here: once the stream is open, a delta may be forwarded,
        # and a restart would send it twice (KI-36).
        response = await self._transport.send(self._body(messages, stream=True), stream=True)
        parts: list[str] = []
        usage = _Usage()
        model: str | None = None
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
                _raise_embedded(chunk)
                model = _model_of(chunk) or model
                for choice in chunk.get("choices") or []:
                    delta = (choice.get("delta") or {}).get("content")
                    if delta:
                        parts.append(delta)
                        on_delta(delta)
                if chunk.get("usage"):
                    usage = _usage(chunk["usage"])
        except UpstreamError as error:
            raise self._transport.mapped(error) from error
        except (httpx.HTTPError, ValueError, AttributeError) as error:
            raise self._transport.unavailable("stream broke", error) from error
        except asyncio.CancelledError:
            # The caller went away. Closing the response below drops the
            # connection, which is how OpenRouter learns to stop generating.
            log.info(
                "openrouter stream cancelled",
                role=self._role,
                model=self._model_id,
                deltas=len(parts),
            )
            raise
        finally:
            await response.aclose()

        if not finished:
            raise self._transport.unavailable("stream ended before [DONE]", None)
        text = "".join(parts)
        if not text.strip():
            raise self._transport.unavailable("empty reply", None)
        return Completion(text, model or self._model_id, usage.tokens, usage.cost_usd)

    def _body(self, messages: Sequence[ChatMessage], *, stream: bool) -> dict[str, object]:
        route = self._route
        body: dict[str, object] = {
            "model": self._model_id,
            "messages": [{"role": m.role, "content": m.content} for m in messages],
            "temperature": route.temperature,
            "top_p": self._top_p,
            "max_tokens": route.max_tokens,
            # The reasoning itself is never shown, so it is not sent back.
            "reasoning": {"effort": route.reasoning_effort, "exclude": True},
            "provider": {"data_collection": "deny"},
        }
        if route.json_mode:
            body["response_format"] = {"type": "json_object"}
        if stream:
            body["stream"] = True
        return body


class OpenRouterVision(VisionModel):
    """One image and a prompt to JSON text, on ``OPENROUTER_MODEL_VISION``.

    The image goes inline with its sniffed type (KI-29), after the prompt. No
    temperature: the default model's vendor has deprecated it, and reading a
    label needs none.
    """

    def __init__(
        self, settings: Settings, http: httpx.AsyncClient, *, sleep: Sleep = asyncio.sleep
    ) -> None:
        self._model_id = settings.openrouter_model_vision
        self._settings = settings
        self._http = http
        self._sleep = sleep

    async def read(
        self,
        task: VisionTask,
        image: Image,
        prompt: str,
        *,
        schema: Mapping[str, object] | None = None,
    ) -> Completion:
        transport = _Transport(
            role=f"vision_{task}",
            model_id=self._model_id,
            read_timeout_s=self._settings.openrouter_vision_timeout_seconds,
            settings=self._settings,
            http=self._http,
            sleep=self._sleep,
        )
        encoded = base64.b64encode(image.data).decode("ascii")
        return await transport.complete(
            {
                "model": self._model_id,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": prompt},
                            {
                                "type": "image_url",
                                "image_url": {"url": f"data:{image.mime_type};base64,{encoded}"},
                            },
                        ],
                    }
                ],
                "max_tokens": VISION_MAX_TOKENS[task],
                # Reading a label needs no deliberation, and thinking spends max_tokens.
                "reasoning": {"effort": "minimal", "exclude": True},
                "provider": {"data_collection": "deny"},
                "response_format": _json_format(task, schema),
            }
        )


def _json_format(task: VisionTask, schema: Mapping[str, object] | None) -> dict[str, object]:
    if schema is None:
        return {"type": "json_object"}
    # Not strict: strict mode wants every property required, and these have
    # optional ones. The caller validates the answer either way.
    return {
        "type": "json_schema",
        "json_schema": {"name": task, "strict": False, "schema": dict(schema)},
    }


class FallbackChatModel(ChatModel):
    """Retries once on another model when the first is rate- or usage-limited (§7, KI-36).

    A stream falls back only if the limit came before its first token. A
    provider can hit its limit mid-reply, and that must not start a second one.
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


class OpenRouterModels(ModelProvider):
    """``model_for(role)``: the one way a node reaches a OpenRouter model, routed by config."""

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
            self._settings.openrouter_model_smart
            if tier == "smart"
            else self._settings.openrouter_model_fast
        )

    def _chat(self, role: ModelRole, model_id: str, route: RoleRoute) -> OpenRouterChatModel:
        return OpenRouterChatModel(
            role=role,
            model_id=model_id,
            route=route,
            top_p=self._routing.top_p,
            settings=self._settings,
            http=self._http,
            sleep=self._sleep,
        )
