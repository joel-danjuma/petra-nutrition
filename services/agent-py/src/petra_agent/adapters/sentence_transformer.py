"""Local sentence embeddings: all-MiniLM-L6-v2 through sentence-transformers, on CPU.

Chosen for the same reasons as the TypeScript agent's ONNX port of the same
model: no key, no rate limit, no per-call cost. The trade is a ~90 MB download
on first use, cached under ``TRANSFORMERS_CACHE``, and a few seconds of load.

384 dimensions, mean-pooled and L2-normalised, so cosine distance and the dot
product order identically. The model id is recorded with every stored vector;
this one differs from the TypeScript agent's (``Xenova/all-MiniLM-L6-v2``), so
the two never mistake each other's vectors for their own.

Encoding is CPU-bound and synchronous, so it runs in a worker thread, one batch
at a time: torch already uses every core, and concurrent batches would only
contend for them. A cancelled caller stops waiting at once; the thread finishes
the batch it is on and its result is dropped.
"""

import asyncio
from collections.abc import Callable, Sequence
from typing import Protocol

from petra_agent.log import get_logger
from petra_agent.ports import EMBEDDING_DIMS, Embedder

log = get_logger(__name__)

MODEL_ID = "sentence-transformers/all-MiniLM-L6-v2"


class Encoder(Protocol):
    """The loaded model, narrowed to what this adapter calls."""

    @property
    def dims(self) -> int | None: ...

    def encode(self, texts: list[str], batch_size: int) -> list[list[float]]: ...


class _SentenceTransformerEncoder:
    def __init__(self, model_id: str, cache_dir: str, device: str) -> None:
        # Imported here, not at module load: it pulls in torch, which costs
        # seconds that app boot and `index --dry-run` should not pay.
        from sentence_transformers import SentenceTransformer

        self._model = SentenceTransformer(model_id, cache_folder=cache_dir, device=device)

    @property
    def dims(self) -> int | None:
        dims = self._model.get_embedding_dimension()
        return None if dims is None else int(dims)

    def encode(self, texts: list[str], batch_size: int) -> list[list[float]]:
        matrix = self._model.encode(
            texts,
            batch_size=batch_size,
            normalize_embeddings=True,
            convert_to_numpy=True,
            show_progress_bar=False,
        )
        return [[float(x) for x in row] for row in matrix]


EncoderLoader = Callable[[str, str, str], Encoder]


class SentenceTransformerEmbedder(Embedder):
    def __init__(
        self,
        *,
        cache_dir: str,
        model_id: str = MODEL_ID,
        device: str = "cpu",
        batch_size: int = 32,
        load: EncoderLoader = _SentenceTransformerEncoder,
    ) -> None:
        self._cache_dir = cache_dir
        self._model_id = model_id
        self._device = device
        self._batch_size = batch_size
        self._load = load
        self._encoder: Encoder | None = None
        self._loading = asyncio.Lock()
        self._encoding = asyncio.Lock()

    @property
    def model_id(self) -> str:
        return self._model_id

    @property
    def dims(self) -> int:
        # Declared rather than read from the model, so a caller can check it
        # without loading anything; ``warm_up`` refuses a model that disagrees.
        return EMBEDDING_DIMS

    async def warm_up(self) -> None:
        await self._loaded()

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        if not texts:
            return []
        encoder = await self._loaded()
        async with self._encoding:
            vectors = await asyncio.to_thread(encoder.encode, list(texts), self._batch_size)
        if len(vectors) != len(texts):
            raise RuntimeError(f"{self._model_id} returned {len(vectors)} vectors for {len(texts)}")
        return vectors

    async def _loaded(self) -> Encoder:
        async with self._loading:
            if self._encoder is None:
                log.info("loading embedding model", model=self._model_id, device=self._device)
                encoder = await asyncio.to_thread(
                    self._load, self._model_id, self._cache_dir, self._device
                )
                if encoder.dims != EMBEDDING_DIMS:
                    raise ValueError(
                        f"{self._model_id} produces {encoder.dims}-dim vectors, "
                        f"expected {EMBEDDING_DIMS}"
                    )
                self._encoder = encoder
            return self._encoder
