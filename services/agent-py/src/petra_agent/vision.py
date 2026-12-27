"""Vision: a pantry item from a photo (spec 3.6), and a receipt's food lines (spec 3.7).

The model reads the image; this module decides what to believe. Both
answers are validated with Pydantic and allowed one repair, and the
reference's two silent fallbacks are gone:

- KI-30: an unparseable pantry answer used to come back as a 200 "Unknown
  Food Item". It is now a repair, then an error the client can show.
- KI-31: the result was never checked against the contract. It is now built
  as the contract's model before it leaves.
- KI-29: the image is sniffed from its bytes, not assumed to be JPEG.

The receipt rules are receipt.ts's, kept as they are: lines are dropped, not
guessed at, because every line becomes a pantry row someone cooks from.
"""

import base64
import binascii
import re
from collections.abc import Mapping, Sequence
from typing import Any

from pydantic import BaseModel, Field, ValidationError, field_validator

from petra_agent import contract
from petra_agent.log import get_logger
from petra_agent.nutrition.analyse import js_round
from petra_agent.ports import Completion, Image, VisionModel, VisionTask
from petra_agent.prompt_store import PROMPTS, PromptStore
from petra_agent.structured import Ask, Repair, structured

log = get_logger(__name__)

# The default model's inline limit is 20 MB for the whole request; leave room for
# the prompt and base64.
MAX_IMAGE_BYTES = 15 * 1024 * 1024

CATEGORIES = frozenset(
    {
        "produce", "dairy", "meat", "seafood", "grains", "pantry_staples", "spices",
        "condiments", "beverages", "frozen", "canned", "snacks", "other",
    }
)  # fmt: skip

FOCUS = {
    "fresh_produce": "\n\nFocus on identifying fresh fruits and vegetables. "
    "Pay attention to ripeness and quality indicators.",
    "packaged_food": "\n\nFocus on packaged food items. Look for brand names, "
    "product names, and nutritional information on labels.",
}

# receipt.ts: lines that are never food, a ceiling on lines, a confidence floor.
NOT_FOOD = re.compile(
    r"\b(bag|carrier|total|subtotal|discount|saving|voucher|deposit|change|card|cash|vat"
    r"|points|clubcard|nectar|bleach|detergent|tissue|toilet|shampoo|soap)\b",
    re.IGNORECASE,
)
MAX_RECEIPT_ITEMS = 80
MIN_CONFIDENCE = 0.4


class ImageError(ValueError):
    """The request's image cannot be sent: not base64, too large, or not an image we read."""


def decode_image(payload: str) -> Image:
    """Base64 (a ``data:`` prefix tolerated) to bytes, with the type read from the bytes."""
    text = re.sub(r"^data:[^;,]*;base64,", "", payload.strip())
    try:
        data = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError) as error:
        raise ImageError("image is not valid base64") from error
    if not data:
        raise ImageError("image is empty")
    if len(data) > MAX_IMAGE_BYTES:
        raise ImageError("image is larger than 15 MB")
    mime = sniff_mime(data)
    if mime is None:
        raise ImageError("image must be JPEG, PNG, WebP, HEIC or HEIF")
    return Image(data, mime)


def sniff_mime(data: bytes) -> str | None:
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[4:8] == b"ftyp":
        brand = data[8:12]
        if brand in (b"heic", b"heix", b"hevc", b"hevx"):
            return "image/heic"
        if brand in (b"mif1", b"msf1", b"heif"):
            return "image/heif"
    return None


def _ask(
    vision: VisionModel, task: VisionTask, image: Image, prompt: str, schema: Mapping[str, Any]
) -> Ask:
    async def ask(repair: Repair | None) -> Completion:
        text = prompt if repair is None else f"{prompt}\n\n{repair.instruction()}"
        return await vision.read(task, image, text, schema=schema)

    return ask


def _clamp_confidence(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return 0.5
    return max(0.0, min(1.0, float(value)))


def _category(value: Any) -> str:
    text = value.strip().lower() if isinstance(value, str) else ""
    return text if text in CATEGORIES else "other"


def _blank_to_none(value: Any) -> Any:
    return None if isinstance(value, str) and not value.strip() else value


# ---------------------------------------------------------------- pantry item


class _Per100g(BaseModel):
    calories: float | None = Field(default=None, ge=0)
    protein: float | None = Field(default=None, ge=0)
    carbs: float | None = Field(default=None, ge=0)
    fat: float | None = Field(default=None, ge=0)


class PantryItemDraft(BaseModel):
    """One item, as the model must return it. ``name`` and ``category`` are required."""

    name: str = Field(min_length=1)
    category: str
    brand: str | None = None
    estimatedQuantity: float | None = Field(default=None, gt=0)
    unit: str | None = None
    confidence: float = 0.5
    nutritionPer100g: _Per100g | None = None

    @field_validator("name", mode="before")
    @classmethod
    def _trim(cls, value: Any) -> Any:
        return value.strip() if isinstance(value, str) else value

    @field_validator("category", mode="before")
    @classmethod
    def _closed_set(cls, value: Any) -> str:
        return _category(value)

    @field_validator("brand", "unit", "estimatedQuantity", mode="before")
    @classmethod
    def _blank(cls, value: Any) -> Any:
        return _blank_to_none(value)

    @field_validator("confidence", mode="before")
    @classmethod
    def _clamped(cls, value: Any) -> float:
        return _clamp_confidence(value)


async def recognise_item(
    vision: VisionModel, image: Image, context: str, prompts: PromptStore = PROMPTS
) -> contract.DetectedPantryItem:
    prompt = prompts.pinned("vision_pantry_item")
    text = prompt.render(focus=FOCUS.get(context, ""))
    answer = await structured(
        _ask(vision, "pantry_item", image, text, PantryItemDraft.model_json_schema()),
        PantryItemDraft,
        label="vision pantry item",
    )
    draft = answer.value
    log.info(
        "vision response",
        task="pantry_item",
        prompt_id=prompt.id,
        prompt_version=prompt.version,
        model_id=answer.completion.model,
        repaired=answer.repaired,
    )
    per100 = draft.nutritionPer100g
    return contract.DetectedPantryItem(
        name=draft.name,
        category=draft.category,
        brand=draft.brand,
        estimatedQuantity=draft.estimatedQuantity,
        unit=draft.unit,
        confidence=draft.confidence,
        nutritionPer100g=(
            None if per100 is None else contract.NutritionPer100g(**per100.model_dump())
        ),
    )


# ---------------------------------------------------------------- receipt


class _ReceiptLineSchema(BaseModel):
    """What the model is asked for. Lines are then parsed leniently, one by one."""

    name: str
    category: str
    brand: str | None = None
    quantity: float | None = None
    unit: str | None = None
    expiresInDays: int | None = None
    confidence: float


class _ReceiptSchema(BaseModel):
    store: str | None = None
    items: list[_ReceiptLineSchema]


class ReceiptDraft(BaseModel):
    """The answer's shape only; each line is judged by ``receipt_items``."""

    store: Any = None
    items: list[Any]


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def receipt_items(lines: Sequence[Any]) -> list[contract.ReceiptItem]:
    """receipt.ts's parseReceipt, line by line: normalise, validate, then drop the doubtful."""
    seen: set[str] = set()
    items: list[contract.ReceiptItem] = []
    for line in lines[:MAX_RECEIPT_ITEMS]:
        if not isinstance(line, dict):
            continue
        quantity = _number(line.get("quantity"))
        expires = _number(line.get("expiresInDays"))
        brand, unit = line.get("brand"), line.get("unit")
        candidate = {
            "name": line["name"].strip() if isinstance(line.get("name"), str) else "",
            "category": _category(line.get("category")),
            "brand": brand.strip() if isinstance(brand, str) and brand.strip() else None,
            "quantity": quantity if quantity is not None and quantity > 0 else None,
            "unit": unit.strip() if isinstance(unit, str) and unit.strip() else None,
            "expiresInDays": None if expires is None else int(js_round(expires)),
            "confidence": _clamp_confidence(line.get("confidence")),
        }
        try:
            item = contract.ReceiptItem.model_validate(candidate)
        except ValidationError:
            continue
        if item.confidence < MIN_CONFIDENCE or NOT_FOOD.search(item.name):
            continue
        # The same thing bought twice is one pantry row, the first kept (KI-38).
        key = item.name.lower()
        if key in seen:
            continue
        seen.add(key)
        items.append(item)
    return items


async def read_receipt(
    vision: VisionModel, image: Image, prompts: PromptStore = PROMPTS
) -> contract.ReceiptResponse:
    prompt = prompts.pinned("vision_receipt")
    answer = await structured(
        _ask(vision, "receipt", image, prompt.render(), _ReceiptSchema.model_json_schema()),
        ReceiptDraft,
        label="vision receipt",
    )
    draft = answer.value
    items = receipt_items(draft.items)
    store = draft.store.strip() if isinstance(draft.store, str) and draft.store.strip() else None
    log.info(
        "vision response",
        task="receipt",
        prompt_id=prompt.id,
        prompt_version=prompt.version,
        model_id=answer.completion.model,
        repaired=answer.repaired,
        lines=len(draft.items),
        kept=len(items),
    )
    return contract.ReceiptResponse(items=items, store=store)
