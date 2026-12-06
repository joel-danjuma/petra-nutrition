"""Vision (spec 3.6, 3.7): images, the pantry item, the receipt rules, and the Gemini adapter."""

import base64
import json
from typing import Any

import pytest

from fakes import FakeVisionModel
from harness import AUTHED, app_with, capture_logs, serve
from petra_agent.adapters.gemini import (
    DEFAULT_MODEL,
    DENIED,
    FAILED,
    NOT_CONFIGURED,
    RATE_LIMITED,
    GeminiVision,
)
from petra_agent.ports import Image, ProviderUnavailable, RateLimited
from petra_agent.structured import StructuredOutputError
from petra_agent.vision import (
    ImageError,
    decode_image,
    read_receipt,
    receipt_items,
    recognise_item,
    sniff_mime,
)

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + bytes(16)
PNG = base64.b64encode(PNG_BYTES).decode()
IMAGE = Image(PNG_BYTES, "image/png")

# ---------------------------------------------------------------- images


@pytest.mark.parametrize(
    ("head", "mime"),
    [
        (b"\xff\xd8\xff\xe0", "image/jpeg"),
        (b"\x89PNG\r\n\x1a\n", "image/png"),
        (b"RIFF\x00\x00\x00\x00WEBPVP8 ", "image/webp"),
        (b"\x00\x00\x00\x18ftypheic", "image/heic"),
        (b"\x00\x00\x00\x18ftypmif1", "image/heif"),
        (b"GIF89a", None),
        (b"%PDF-1.7", None),
    ],
)
def test_the_type_is_read_from_the_bytes(head: bytes, mime: str | None) -> None:
    assert sniff_mime(head + bytes(16)) == mime


def test_a_data_uri_prefix_is_tolerated() -> None:
    assert decode_image(f"data:image/png;base64,{PNG}") == IMAGE


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        ("not base64!!", "not valid base64"),
        (base64.b64encode(b"GIF89a" + bytes(10)).decode(), "must be JPEG, PNG"),
        (base64.b64encode(b"\xff\xd8\xff" + bytes(16 * 1024 * 1024)).decode(), "larger than 15 MB"),
    ],
)
def test_an_unusable_image_is_refused(payload: str, message: str) -> None:
    with pytest.raises(ImageError, match=message):
        decode_image(payload)


# ---------------------------------------------------------------- pantry item


def item(**changes: Any) -> str:
    base: dict[str, Any] = {
        "name": " Carrots ",
        "category": "Produce",
        "brand": "",
        "estimatedQuantity": None,
        "unit": None,
        "confidence": 1.7,
        "nutritionPer100g": {"calories": 41, "protein": 0.9, "carbs": None, "fat": 0.2},
    }
    base.update(changes)
    return json.dumps(base)


async def test_an_item_is_cleaned_into_the_contract_shape() -> None:
    vision = FakeVisionModel(item())

    with capture_logs() as logs:
        result = await recognise_item(vision, IMAGE, "pantry_item")

    assert (result.name, result.category, result.brand, result.confidence) == (
        "Carrots",
        "produce",
        None,
        1.0,
    )
    assert result.nutritionPer100g is not None and result.nutritionPer100g.calories == 41
    [line] = [e for e in logs if e["event"] == "vision response"]
    assert (line["prompt_id"], line["model_id"]) == ("vision_pantry_item", "fake-vision")
    # The schema goes with the request, so the provider can constrain its answer.
    schema = vision.schemas[0]
    properties = None if schema is None else schema.get("properties")
    assert isinstance(properties, dict) and "name" in properties


@pytest.mark.parametrize(
    ("context", "focus"),
    [("fresh_produce", "fresh fruits"), ("packaged_food", "packaged food items"), ("x", None)],
)
async def test_the_context_adds_its_focus_line(context: str, focus: str | None) -> None:
    vision = FakeVisionModel(item())

    await recognise_item(vision, IMAGE, context)

    prompt = vision.calls[0][2]
    assert prompt.rstrip().endswith("}") if focus is None else focus in prompt


async def test_an_unknown_category_becomes_other() -> None:
    result = await recognise_item(
        FakeVisionModel(item(category="vegetables")), IMAGE, "pantry_item"
    )

    assert result.category == "other"


async def test_a_missing_name_is_repaired_once_with_the_image_sent_again() -> None:
    vision = FakeVisionModel(item(name=""), item())

    result = await recognise_item(vision, IMAGE, "pantry_item")

    assert result.name == "Carrots"
    assert [c[1] for c in vision.calls] == [IMAGE, IMAGE]
    assert "did not meet the required format" in vision.calls[1][2]


async def test_no_unknown_food_item_fallback_ki_30() -> None:
    with pytest.raises(StructuredOutputError):
        await recognise_item(FakeVisionModel("I see carrots", "still prose"), IMAGE, "pantry_item")


# ---------------------------------------------------------------- receipt


def line(name: str, **more: Any) -> dict[str, Any]:
    return {"name": name, "category": "dairy", "confidence": 0.9, **more}


def test_the_receipt_rules_keep_only_believable_food_lines() -> None:
    lines: list[Any] = [
        line("Semi-skimmed milk", quantity=1, unit="l", expiresInDays=6.5),
        line("Carrier bag"),
        line("Clubcard points"),
        line("Mystery line", confidence=0.2),
        line("semi-skimmed MILK"),
        line("", category="dairy"),
        line("Eggs", category="EGGS", quantity=0, unit=" ", brand=" Happy Hens "),
        line("Old cheese", expiresInDays=99999),
        "not a line",
    ]

    items = receipt_items(lines)

    assert [i.name for i in items] == ["Semi-skimmed milk", "Eggs"]
    milk, eggs = items
    assert (milk.quantity, milk.unit, milk.expiresInDays) == (1, "l", 7)
    assert (eggs.category, eggs.quantity, eggs.unit, eggs.brand) == (
        "other",
        None,
        None,
        "Happy Hens",
    )


def test_a_receipt_reads_at_most_eighty_lines() -> None:
    assert len(receipt_items([line(f"Food {i}") for i in range(100)])) == 80


async def test_a_receipt_comes_back_with_its_store() -> None:
    answer = json.dumps({"store": " Corner shop ", "items": [line("Butter")]})

    result = await read_receipt(FakeVisionModel(answer), IMAGE)

    assert (result.store, [i.name for i in result.items]) == ("Corner shop", ["Butter"])


async def test_a_receipt_without_items_is_repaired_once() -> None:
    vision = FakeVisionModel(json.dumps({"store": "x"}), json.dumps({"items": []}))

    result = await read_receipt(vision, IMAGE)

    assert result.items == [] and len(vision.calls) == 2


# ---------------------------------------------------------------- routes


@pytest.mark.parametrize(
    ("path", "body", "reply"),
    [
        ("/v1/vision/pantry-items", {"image": PNG}, item()),
        ("/v1/vision/receipt", {"image": PNG}, json.dumps({"items": [line("Butter")]})),
    ],
)
async def test_the_routes_answer_in_the_contract_shape(
    path: str, body: dict[str, Any], reply: str
) -> None:
    async with serve(app_with(vision=FakeVisionModel(reply))) as agent:
        response = await agent.post(path, json=body, headers=AUTHED)

    assert response.status_code == 200, response.text
    assert response.json()["success"] is True


async def test_a_bad_image_is_a_400_before_any_model_call() -> None:
    vision = FakeVisionModel()

    async with serve(app_with(vision=vision)) as agent:
        response = await agent.post("/v1/vision/receipt", json={"image": "aGk="}, headers=AUTHED)

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INVALID_IMAGE"
    assert vision.calls == []


# ---------------------------------------------------------------- the Gemini adapter


class FakeModels:
    def __init__(self, outcome: Any) -> None:
        self.outcome = outcome
        self.calls: list[dict[str, Any]] = []

    async def generate_content(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


class FakeAio:
    def __init__(self, models: FakeModels) -> None:
        self.models = models
        self.closed = False

    async def aclose(self) -> None:
        self.closed = True


class FakeClient:
    def __init__(self, outcome: Any) -> None:
        self.aio = FakeAio(FakeModels(outcome))
        self.made: list[tuple[str, int]] = []


def adapter(
    outcome: Any, *, api_key: str | None = "AIza-test-key"
) -> tuple[GeminiVision, FakeClient]:
    fake = FakeClient(outcome)

    def make(key: str, timeout_ms: int) -> Any:
        fake.made.append((key, timeout_ms))
        return fake

    return GeminiVision(api_key=api_key, client=make, timeout_s=30), fake


class Response:
    def __init__(self, text: str | None) -> None:
        self.text = text
        self.model_version = "gemini-3.5-flash-lite-001"
        self.usage_metadata = type("U", (), {"total_token_count": 321})()


async def test_the_request_uses_the_pinned_model_json_output_and_no_sampling_parameters() -> None:
    vision, fake = adapter(Response('{"name": "x"}'))

    completion = await vision.read("receipt", IMAGE, "Read it.", schema={"type": "object"})

    [call] = fake.aio.models.calls
    assert call["model"] == DEFAULT_MODEL == "gemini-3.5-flash-lite"
    prompt, part = call["contents"]
    assert prompt == "Read it." and part.inline_data.mime_type == "image/png"
    config = call["config"]
    assert (config.response_mime_type, config.max_output_tokens) == ("application/json", 4096)
    assert config.response_json_schema == {"type": "object"}
    assert (config.temperature, config.top_p, config.top_k) == (None, None, None)
    assert (completion.text, completion.model, completion.tokens_used) == (
        '{"name": "x"}',
        "gemini-3.5-flash-lite-001",
        321,
    )
    assert fake.made == [("AIza-test-key", 30000)]


async def test_without_a_key_it_says_so_and_makes_no_client() -> None:
    vision, fake = adapter(Response("{}"), api_key=None)

    with pytest.raises(ProviderUnavailable, match=NOT_CONFIGURED):
        await vision.read("pantry_item", IMAGE, "x")

    assert fake.made == []


@pytest.mark.parametrize(
    ("code", "error", "message"),
    [
        (429, RateLimited, RATE_LIMITED),
        (403, ProviderUnavailable, DENIED),
        (500, ProviderUnavailable, FAILED),
    ],
)
async def test_api_errors_map_to_the_references_messages_and_never_log_the_key(
    code: int, error: type[Exception], message: str
) -> None:
    from google.genai import errors

    vision, _ = adapter(errors.APIError(code, {"error": {"message": "key=AIza-test-key"}}))

    with capture_logs() as logs, pytest.raises(error, match=message):
        await vision.read("pantry_item", IMAGE, "x")

    assert [e["status"] for e in logs if e["event"] == "gemini call failed"] == [code]
    assert "AIza-test-key" not in repr(logs)


async def test_a_transport_failure_or_an_empty_answer_is_unavailable() -> None:
    for outcome in (TimeoutError("slow"), Response(None)):
        vision, _ = adapter(outcome)
        with pytest.raises(ProviderUnavailable, match=FAILED):
            await vision.read("pantry_item", IMAGE, "x")


async def test_closing_closes_the_client_only_once_it_exists() -> None:
    vision, fake = adapter(Response("{}"))
    await vision.aclose()
    assert not fake.aio.closed

    await vision.read("pantry_item", IMAGE, "x")
    await vision.aclose()
    assert fake.aio.closed
