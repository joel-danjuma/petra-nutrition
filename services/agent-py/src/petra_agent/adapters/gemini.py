"""``VisionModel`` over the Gemini API, through Google's google-genai SDK.

Replaces the reference's raw POST to the retired ``gemini-pro-vision`` with
the key in the URL (KI-13). The SDK sends the key in a header, and nothing
here logs a URL, a request or an error object: only the HTTP status.

- The model is GEMINI_VISION_MODEL, by default ``gemini-3.5-flash-lite``:
  stable, image input, structured output, the lowest-cost current model.
  Pinned, not a ``-latest`` alias, as Google recommends for production.
- The image goes inline with its sniffed type (KI-29); the prompt first, as
  Google recommends for a single image.
- JSON output with the caller's schema. No temperature, top-p or top-k:
  Google deprecated them from Gemini 3.6 Flash and 3.5 Flash-Lite on, and
  says future models will reject them.
- 429 is ``RateLimited``; everything else that fails is
  ``ProviderUnavailable``, with the reference's messages (spec 3.6).
"""

from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING

from petra_agent.log import get_logger
from petra_agent.ports import (
    Completion,
    Image,
    ProviderUnavailable,
    RateLimited,
    VisionModel,
    VisionTask,
)

if TYPE_CHECKING:
    from google import genai

log = get_logger(__name__)

DEFAULT_MODEL = "gemini-3.5-flash-lite"
NOT_CONFIGURED = "Image recognition is not configured"
RATE_LIMITED = "Image recognition is temporarily unavailable due to rate limits"
DENIED = "Image recognition access denied"
FAILED = "Failed to recognize image content"

# Output budgets from spec 3.6 and 3.7.
MAX_OUTPUT_TOKENS: Mapping[VisionTask, int] = {"pantry_item": 1024, "receipt": 4096}

ClientFactory = Callable[[str, int], "genai.Client"]


def _client(api_key: str, timeout_ms: int) -> "genai.Client":
    # Imported here, not at module load: the SDK takes seconds to import, and
    # app boot and every test run should not pay that for a scan nobody made.
    from google import genai
    from google.genai import types

    return genai.Client(api_key=api_key, http_options=types.HttpOptions(timeout=timeout_ms))


class GeminiVision(VisionModel):
    def __init__(
        self,
        *,
        api_key: str | None,
        model: str = DEFAULT_MODEL,
        timeout_s: float = 30.0,
        client: ClientFactory = _client,
    ) -> None:
        self._model = model
        self._api_key = api_key
        self._timeout_ms = int(timeout_s * 1000)
        self._make_client = client
        self._client_instance: genai.Client | None = None

    async def read(
        self,
        task: VisionTask,
        image: Image,
        prompt: str,
        *,
        schema: Mapping[str, object] | None = None,
    ) -> Completion:
        if not self._api_key:
            raise ProviderUnavailable(NOT_CONFIGURED)
        if self._client_instance is None:
            self._client_instance = self._make_client(self._api_key, self._timeout_ms)
        client = self._client_instance
        from google.genai import errors, types

        config = types.GenerateContentConfig(
            max_output_tokens=MAX_OUTPUT_TOKENS[task],
            response_mime_type="application/json",
            response_json_schema=None if schema is None else dict(schema),
        )
        try:
            response = await client.aio.models.generate_content(
                model=self._model,
                contents=[
                    prompt,
                    types.Part.from_bytes(data=image.data, mime_type=image.mime_type),
                ],
                config=config,
            )
        except errors.APIError as error:
            log.warning("gemini call failed", task=task, model=self._model, status=error.code)
            if error.code == 429:
                raise RateLimited(RATE_LIMITED) from error
            if error.code == 403:
                raise ProviderUnavailable(DENIED) from error
            raise ProviderUnavailable(FAILED) from error
        except Exception as error:
            # Transport failures (timeouts, resets). Only the type is logged.
            log.warning(
                "gemini call failed", task=task, model=self._model, error=type(error).__name__
            )
            raise ProviderUnavailable(FAILED) from error

        text = response.text
        if not text:
            raise ProviderUnavailable(FAILED)
        usage = response.usage_metadata
        return Completion(
            text,
            response.model_version or self._model,
            None if usage is None else usage.total_token_count,
        )

    async def aclose(self) -> None:
        if self._client_instance is not None:
            await self._client_instance.aio.aclose()
