"""structured(): parse, validate, one repair, and nothing unvalidated returned."""

import pytest
from pydantic import BaseModel, Field

from fakes import FakeLLM
from harness import capture_logs
from petra_agent.ports import ChatMessage, ProviderUnavailable, RateLimited
from petra_agent.structured import (
    InvalidOutput,
    StructuredOutputError,
    chat_ask,
    parse_json_object,
    structured,
)


class Dish(BaseModel):
    name: str = Field(min_length=1)
    minutes: int = Field(ge=0, le=600)


ASK = [ChatMessage("system", "Reply with JSON."), ChatMessage("user", "A dish, please.")]


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ('{"a": 1}', {"a": 1}),
        ('```json\n{"a": 1}\n```', {"a": 1}),
        ('Sure! {"a": {"b": 2}} Hope that helps.', {"a": {"b": 2}}),
    ],
)
def test_the_json_object_is_found_wherever_the_model_put_it(text: str, value: object) -> None:
    assert parse_json_object(text) == value


@pytest.mark.parametrize("text", ["no json here", "{not json}", "}{"])
def test_no_object_is_a_problem_not_a_crash(text: str) -> None:
    with pytest.raises(InvalidOutput):
        parse_json_object(text)


async def test_a_valid_answer_is_taken_first_time() -> None:
    llm = FakeLLM('{"name": "Dal", "minutes": 30}')

    result = await structured(chat_ask(llm.model_for("enrich"), ASK), Dish, label="dish")

    assert (result.value, result.repaired, len(llm.calls)) == (
        Dish(name="Dal", minutes=30),
        False,
        1,
    )


async def test_an_invalid_answer_gets_one_repair_with_the_problems_listed() -> None:
    llm = FakeLLM('{"name": "Dal", "minutes": 9000}', '{"name": "Dal", "minutes": 40}')

    result = await structured(chat_ask(llm.model_for("enrich"), ASK), Dish, label="dish")

    assert (result.value.minutes, result.repaired) == (40, True)
    repair_turn = llm.calls[1][1]
    assert [m.role for m in repair_turn] == ["system", "user", "assistant", "user"]
    assert repair_turn[2].content == '{"name": "Dal", "minutes": 9000}'
    assert "minutes: Input should be less than or equal to 600" in repair_turn[3].content
    # The problem names the field, never echoes the value.
    assert "9000" not in repair_turn[3].content


async def test_two_invalid_answers_raise_and_return_nothing() -> None:
    llm = FakeLLM("not json", '{"name": ""}')

    with capture_logs() as logs, pytest.raises(StructuredOutputError) as error:
        await structured(chat_ask(llm.model_for("enrich"), ASK), Dish, label="dish")

    assert isinstance(error.value, ProviderUnavailable)
    assert str(error.value) == "AI service is currently unavailable"
    assert len(llm.calls) == 2
    [rejected] = [e for e in logs if e["event"] == "structured output rejected after one repair"]
    assert rejected["problems"] == 2


async def test_a_callers_check_drives_the_repair_and_its_text_is_never_logged() -> None:
    llm = FakeLLM('{"name": "Satay", "minutes": 20}', '{"name": "Dal", "minutes": 20}')

    def no_peanuts(dish: Dish) -> list[str]:
        return [f"'{dish.name}' contains peanut"] if dish.name == "Satay" else []

    with capture_logs() as logs:
        result = await structured(
            chat_ask(llm.model_for("enrich"), ASK), Dish, label="dish", check=no_peanuts
        )

    assert result.value.name == "Dal"
    assert "'Satay' contains peanut" in llm.calls[1][1][-1].content
    assert "peanut" not in repr(logs)


async def test_a_provider_failure_is_not_a_validation_failure_and_is_not_retried() -> None:
    llm = FakeLLM(RateLimited("slow down"))

    with pytest.raises(RateLimited):
        await structured(chat_ask(llm.model_for("enrich"), ASK), Dish, label="dish")

    assert len(llm.calls) == 1
