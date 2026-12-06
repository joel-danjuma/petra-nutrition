"""Structured model output: parse, validate with Pydantic, and allow one repair.

Every feature that asks a model for data (enrichment, meal plans, weights,
vision) goes through ``structured``:

1. The model answers. Any code fence is stripped and the first ``{`` to the
   last ``}`` is taken, as the reference's ``parseJson`` does.
2. The answer is validated by a Pydantic model, then by the caller's own
   checks (an allergen in a meal plan, say), which return problems as text.
3. If either fails, the model is asked once more with the specific problems
   listed, never the user's data echoed back. That second answer is held to
   the same rules. If it fails too, ``StructuredOutputError`` is raised, and
   nothing unvalidated is ever returned.

A provider failure (rate limit, outage) is not a validation failure and is
never retried here: it propagates as it is.
"""

import json
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ValidationError

from petra_agent.log import get_logger
from petra_agent.ports import ChatMessage, ChatModel, Completion, ProviderUnavailable

log = get_logger(__name__)

UNAVAILABLE = "AI service is currently unavailable"
MAX_PROBLEMS = 12

_FENCE = re.compile(r"```(?:json)?\s*([\s\S]*?)```")


class StructuredOutputError(ProviderUnavailable):
    """The model's answer failed validation twice. Shown to callers as an outage."""

    def __init__(self, label: str, problems: Sequence[str]) -> None:
        super().__init__(UNAVAILABLE)
        self.label = label
        self.problems = tuple(problems)


class InvalidOutput(Exception):
    """Raised by a caller's check, or by parsing, with the problems to send back."""

    def __init__(self, problems: Sequence[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = tuple(problems)


def parse_json_object(text: str) -> Any:
    """The JSON object in a reply that may wrap it in prose or a fence."""
    body = text.strip()
    fence = _FENCE.search(body)
    if fence:
        body = fence.group(1).strip()
    start, end = body.find("{"), body.rfind("}")
    if start == -1 or end < start:
        raise InvalidOutput(["the reply contained no JSON object"])
    try:
        return json.loads(body[start : end + 1])
    except json.JSONDecodeError as error:
        raise InvalidOutput([f"the JSON did not parse: {error.msg}"]) from error


def validation_problems(error: ValidationError) -> list[str]:
    """Where and why, never the offending value. Sent to the model, never logged."""
    problems = []
    for item in error.errors():
        where = ".".join(str(part) for part in item["loc"]) or "the object"
        problems.append(f"{where}: {item['msg']}")
    return problems


@dataclass(frozen=True, slots=True)
class Repair:
    """The answer that failed and why, for the second attempt."""

    previous: str
    problems: tuple[str, ...]

    def instruction(self) -> str:
        listed = "\n".join(f"- {p}" for p in self.problems[:MAX_PROBLEMS])
        return (
            "Your previous reply did not meet the required format:\n"
            f"{listed}\n"
            "Reply again with ONE corrected JSON object and nothing else."
        )


Ask = Callable[[Repair | None], Awaitable[Completion]]


def chat_ask(model: ChatModel, messages: Sequence[ChatMessage]) -> Ask:
    """Ask a chat model; a repair continues the conversation with its last answer."""

    async def ask(repair: Repair | None) -> Completion:
        if repair is None:
            return await model.complete(messages)
        return await model.complete(
            [
                *messages,
                ChatMessage("assistant", repair.previous),
                ChatMessage("user", repair.instruction()),
            ]
        )

    return ask


@dataclass(frozen=True, slots=True)
class Structured[M: BaseModel]:
    value: M
    completion: Completion
    repaired: bool


async def structured[M: BaseModel](
    ask: Ask,
    schema: type[M],
    *,
    label: str,
    check: Callable[[M], Sequence[str]] | None = None,
) -> Structured[M]:
    """A validated ``schema`` from the model, allowing one repair.

    ``check`` returns the problems with an otherwise well-formed answer; an
    empty list accepts it.
    """
    repair: Repair | None = None
    for attempt in (1, 2):
        completion = await ask(repair)
        try:
            value = schema.model_validate(parse_json_object(completion.text))
        except ValidationError as error:
            problems = validation_problems(error)
        except InvalidOutput as error:
            problems = list(error.problems)
        else:
            problems = list(check(value)) if check is not None else []
            if not problems:
                if attempt == 2:
                    log.info("structured output repaired", label=label)
                return Structured(value, completion, repaired=attempt == 2)
        if attempt == 2:
            # A count only: a caller's problems can name the user's allergens.
            log.warning(
                "structured output rejected after one repair", label=label, problems=len(problems)
            )
            raise StructuredOutputError(label, problems)
        log.info(
            "structured output invalid; asking for one repair", label=label, problems=len(problems)
        )
        repair = Repair(completion.text, tuple(problems))
    raise AssertionError("unreachable")
