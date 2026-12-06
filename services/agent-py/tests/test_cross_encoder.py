"""CrossEncoderReranker: loading, threading and contract checks, without the real model.

The last test loads the real model (~90 MB on first run), so it only runs
when PETRA_MODEL_TESTS=1.
"""

import asyncio
import os
import threading

import pytest

from petra_agent.adapters.cross_encoder import MODEL_ID, CrossEncoderReranker, PairScorer


class FakeScorer:
    def __init__(self) -> None:
        self.batches: list[tuple[list[tuple[str, str]], int]] = []
        self.threads: set[str] = set()

    def predict(self, pairs: list[tuple[str, str]], batch_size: int) -> list[float]:
        self.batches.append((pairs, batch_size))
        self.threads.add(threading.current_thread().name)
        # Longer shared prefix, higher score: enough to see an order.
        return [float(len(os.path.commonprefix([q, d]))) for q, d in pairs]


class Loader:
    def __init__(self, scorer: PairScorer) -> None:
        self.scorer = scorer
        self.calls: list[tuple[str, str, str]] = []

    def __call__(self, model_id: str, cache_dir: str, device: str) -> PairScorer:
        self.calls.append((model_id, cache_dir, device))
        return self.scorer


def test_the_model_is_named_without_loading_it() -> None:
    loader = Loader(FakeScorer())
    reranker = CrossEncoderReranker(cache_dir="/cache", load=loader)

    assert reranker.model_id == MODEL_ID == "cross-encoder/ms-marco-MiniLM-L-6-v2"
    assert loader.calls == []


async def test_concurrent_first_calls_load_the_model_once() -> None:
    loader = Loader(FakeScorer())
    reranker = CrossEncoderReranker(cache_dir="/cache", load=loader)

    await asyncio.gather(reranker.score("q", ["a"]), reranker.score("q", ["b"]), reranker.warm_up())

    assert loader.calls == [(MODEL_ID, "/cache", "cpu")]


async def test_scoring_pairs_the_query_with_each_document_off_the_event_loop() -> None:
    scorer = FakeScorer()
    reranker = CrossEncoderReranker(cache_dir="/cache", load=Loader(scorer), batch_size=4)

    scores = await reranker.score("leek soup", ["leek pie", "lemon cake"])

    assert scores == [5.0, 2.0]
    assert scorer.batches == [([("leek soup", "leek pie"), ("leek soup", "lemon cake")], 4)]
    assert threading.main_thread().name not in scorer.threads


async def test_no_documents_means_no_model() -> None:
    loader = Loader(FakeScorer())

    assert await CrossEncoderReranker(cache_dir="/c", load=loader).score("q", []) == []
    assert loader.calls == []


async def test_a_short_answer_from_the_model_is_an_error() -> None:
    class Short(FakeScorer):
        def predict(self, pairs: list[tuple[str, str]], batch_size: int) -> list[float]:
            return [1.0]

    reranker = CrossEncoderReranker(cache_dir="/c", load=Loader(Short()))

    with pytest.raises(RuntimeError, match="1 scores for 2"):
        await reranker.score("q", ["a", "b"])


@pytest.mark.skipif(
    os.environ.get("PETRA_MODEL_TESTS") != "1",
    reason="downloads ms-marco-MiniLM-L-6-v2 (~90 MB); set PETRA_MODEL_TESTS=1",
)
async def test_the_real_model_prefers_the_matching_recipe() -> None:
    real = CrossEncoderReranker(
        cache_dir=os.environ.get("TRANSFORMERS_CACHE_FOR_TESTS", "./.model-cache")
    )

    soup, cake = await real.score(
        "warming leek and potato soup",
        [
            "Leek and potato soup. Ingredients: leeks, potatoes, stock, butter",
            "Lemon drizzle cake. Ingredients: flour, sugar, butter, lemons",
        ],
    )

    assert soup > cake
