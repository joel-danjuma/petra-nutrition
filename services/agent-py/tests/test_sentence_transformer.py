"""SentenceTransformerEmbedder: loading, threading and contract checks, without the real model.

The last test loads the real model. It downloads ~90 MB on first run, so it
only runs when PETRA_MODEL_TESTS=1.
"""

import asyncio
import math
import os
import threading

import pytest

from petra_agent.adapters.sentence_transformer import (
    MODEL_ID,
    Encoder,
    SentenceTransformerEmbedder,
)


class FakeEncoder:
    def __init__(self, dims: int = 384) -> None:
        self._dims = dims
        self.batches: list[tuple[list[str], int]] = []
        self.threads: set[str] = set()

    @property
    def dims(self) -> int | None:
        return self._dims

    def encode(self, texts: list[str], batch_size: int) -> list[list[float]]:
        self.batches.append((texts, batch_size))
        self.threads.add(threading.current_thread().name)
        unit = 1 / math.sqrt(self._dims)
        return [[unit] * self._dims for _ in texts]


class Loader:
    def __init__(self, encoder: FakeEncoder) -> None:
        self.encoder = encoder
        self.calls: list[tuple[str, str, str]] = []

    def __call__(self, model_id: str, cache_dir: str, device: str) -> Encoder:
        self.calls.append((model_id, cache_dir, device))
        return self.encoder


def embedder(loader: Loader, *, batch_size: int = 32) -> SentenceTransformerEmbedder:
    return SentenceTransformerEmbedder(cache_dir="/cache", load=loader, batch_size=batch_size)


def test_identity_is_known_without_loading_the_model() -> None:
    loader = Loader(FakeEncoder())
    e = embedder(loader)

    assert (e.model_id, e.dims) == (MODEL_ID, 384)
    assert loader.calls == []


async def test_concurrent_first_calls_load_the_model_once() -> None:
    loader = Loader(FakeEncoder())
    e = embedder(loader)

    await asyncio.gather(e.embed(["a"]), e.embed(["b"]), e.warm_up())

    assert loader.calls == [(MODEL_ID, "/cache", "cpu")]


async def test_encoding_runs_off_the_event_loop_with_the_configured_batch_size() -> None:
    encoder = FakeEncoder()
    e = embedder(Loader(encoder), batch_size=8)

    vectors = await e.embed(["one", "two"])

    assert len(vectors) == 2 and all(len(v) == 384 for v in vectors)
    assert encoder.batches == [(["one", "two"], 8)]
    assert threading.main_thread().name not in encoder.threads


async def test_no_texts_means_no_model() -> None:
    loader = Loader(FakeEncoder())

    assert await embedder(loader).embed([]) == []
    assert loader.calls == []


async def test_a_model_of_another_width_is_refused_and_not_kept() -> None:
    loader = Loader(FakeEncoder(dims=768))
    e = embedder(loader)

    with pytest.raises(ValueError, match="768-dim"):
        await e.warm_up()
    with pytest.raises(ValueError):
        await e.embed(["again"])
    assert len(loader.calls) == 2


@pytest.mark.skipif(
    os.environ.get("PETRA_MODEL_TESTS") != "1",
    reason="downloads all-MiniLM-L6-v2 (~90 MB); set PETRA_MODEL_TESTS=1",
)
async def test_the_real_model_gives_normalised_384_dim_vectors_that_mean_something() -> None:
    real = SentenceTransformerEmbedder(
        cache_dir=os.environ.get("TRANSFORMERS_CACHE_FOR_TESTS", "./.model-cache")
    )

    curry, stew, cake = await real.embed(
        [
            "Chickpea curry\nchickpeas, coconut milk, garam masala",
            "Lentil stew\nred lentils, cumin, tomatoes",
            "Lemon drizzle cake\nflour, sugar, butter, lemons",
        ]
    )

    for vector in (curry, stew, cake):
        assert len(vector) == 384
        assert math.isclose(math.sqrt(sum(x * x for x in vector)), 1.0, abs_tol=1e-4)

    def cosine(a: list[float], b: list[float]) -> float:
        return sum(x * y for x, y in zip(a, b, strict=True))

    assert cosine(curry, stew) > cosine(curry, cake)
