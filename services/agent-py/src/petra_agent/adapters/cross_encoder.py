"""A sentence-transformers cross-encoder behind ``Reranker``, on CPU.

Defaults to cross-encoder/ms-marco-MiniLM-L-6-v2: trained on web search
relevance, ~90 MB, cached under ``TRANSFORMERS_CACHE`` like the embedder.
It reads query and document together, so it is far slower per pair than a
vector lookup and is only ever run on a short list.

As with the embedder, the model loads once, on first use, and scoring runs in
a worker thread one batch at a time.
"""

import asyncio
from collections.abc import Callable, Sequence
from typing import Protocol

from petra_agent.log import get_logger
from petra_agent.ports import Reranker

log = get_logger(__name__)

MODEL_ID = "cross-encoder/ms-marco-MiniLM-L-6-v2"


class PairScorer(Protocol):
    """The loaded model, narrowed to what this adapter calls."""

    def predict(self, pairs: list[tuple[str, str]], batch_size: int) -> list[float]: ...


class _CrossEncoder:
    def __init__(self, model_id: str, cache_dir: str, device: str) -> None:
        # Imported here, not at module load: it pulls in torch.
        from sentence_transformers import CrossEncoder

        self._model = CrossEncoder(model_id, cache_folder=cache_dir, device=device)

    def predict(self, pairs: list[tuple[str, str]], batch_size: int) -> list[float]:
        scores = self._model.predict(
            pairs, batch_size=batch_size, show_progress_bar=False, convert_to_numpy=True
        )
        return [float(x) for x in scores]


ScorerLoader = Callable[[str, str, str], PairScorer]


class CrossEncoderReranker(Reranker):
    def __init__(
        self,
        *,
        cache_dir: str,
        model_id: str = MODEL_ID,
        device: str = "cpu",
        batch_size: int = 32,
        load: ScorerLoader = _CrossEncoder,
    ) -> None:
        self._cache_dir = cache_dir
        self._model_id = model_id
        self._device = device
        self._batch_size = batch_size
        self._load = load
        self._scorer: PairScorer | None = None
        self._loading = asyncio.Lock()
        self._scoring = asyncio.Lock()

    @property
    def model_id(self) -> str:
        return self._model_id

    async def warm_up(self) -> None:
        await self._loaded()

    async def score(self, query: str, documents: Sequence[str]) -> list[float]:
        if not documents:
            return []
        scorer = await self._loaded()
        pairs = [(query, document) for document in documents]
        async with self._scoring:
            scores = await asyncio.to_thread(scorer.predict, pairs, self._batch_size)
        if len(scores) != len(documents):
            raise RuntimeError(
                f"{self._model_id} returned {len(scores)} scores for {len(documents)}"
            )
        return scores

    async def _loaded(self) -> PairScorer:
        async with self._loading:
            if self._scorer is None:
                log.info("loading reranker", model=self._model_id, device=self._device)
                self._scorer = await asyncio.to_thread(
                    self._load, self._model_id, self._cache_dir, self._device
                )
            return self._scorer
