"""The indexer, against the fake store and embedder: what is embedded, and what is not."""

import dataclasses
from collections.abc import Sequence
from typing import cast

import pytest

from fakes import FakeEmbedder, FakeRecipeStore, StoredRecipe, ingredients
from petra_agent.indexing import (
    EmbeddingTextSpec,
    IndexingError,
    TextField,
    build_index,
    content_hash,
    embedding_text,
)
from petra_agent.ports import RecipeDocument

SPEC = EmbeddingTextSpec()


def recipe(rid: str, *, cuisine: str | None = None) -> StoredRecipe:
    return StoredRecipe(rid, f"Recipe {rid}", ingredients("salt"), cuisine=cuisine)


def corpus(n: int) -> list[StoredRecipe]:
    return [
        StoredRecipe(f"r{i:02d}", f"Dish number {i}", ingredients("onion", "garlic"))
        for i in range(n)
    ]


DOC = RecipeDocument(
    id="r1",
    title="Tomato  basil pasta",
    description="Quick weeknight dinner",
    cuisine="Italian",
    tags=("vegetarian",),
    ingredient_names=("tomato", "basil", "spaghetti"),
    instructions=("Boil the pasta.", "Slice the tomatoes.", "Toss with basil."),
)


async def text_of(store: FakeRecipeStore, recipe_id: str) -> str:
    [doc] = await store.documents([recipe_id])
    return embedding_text(doc, SPEC)


# ---------------------------------------------------------------- the text


def test_default_text_is_title_ingredients_and_the_opening_steps() -> None:
    text = embedding_text(DOC, SPEC)

    assert text == (
        "Tomato basil pasta\ntomato, basil, spaghetti\nBoil the pasta. Slice the tomatoes."
    )


def test_optional_fields_appear_in_a_fixed_order_whatever_order_they_were_given() -> None:
    a = EmbeddingTextSpec(fields=frozenset({"title", "cuisine", "tags", "description"}))
    b = EmbeddingTextSpec(fields=frozenset({"description", "tags", "title", "cuisine"}))

    assert embedding_text(DOC, a) == embedding_text(DOC, b)
    assert embedding_text(DOC, a) == (
        "Tomato basil pasta\nQuick weeknight dinner\nItalian\nvegetarian"
    )


def test_instructions_are_clipped_at_a_word_boundary() -> None:
    spec = EmbeddingTextSpec(instruction_steps=3, instruction_chars=20)

    assert embedding_text(DOC, spec).splitlines()[-1] == "Boil the pasta."


def test_empty_fields_leave_no_blank_lines() -> None:
    text = embedding_text(dataclasses.replace(DOC, ingredient_names=(), instructions=()), SPEC)

    assert text == "Tomato basil pasta"


def test_respacing_a_recipe_does_not_change_its_hash() -> None:
    respaced = dataclasses.replace(
        DOC, title="  Tomato basil   pasta ", ingredient_names=("tomato ", " basil", "spaghetti")
    )

    assert content_hash(embedding_text(respaced, SPEC)) == content_hash(embedding_text(DOC, SPEC))


def test_spec_rejects_unknown_fields_and_a_missing_title() -> None:
    with pytest.raises(ValueError, match="unknown"):
        EmbeddingTextSpec(fields=cast(frozenset[TextField], frozenset({"title", "rating"})))
    with pytest.raises(ValueError, match="title"):
        EmbeddingTextSpec(fields=frozenset({"ingredients"}))


# ---------------------------------------------------------------- idempotence


async def test_a_second_run_does_zero_work() -> None:
    store = FakeRecipeStore(corpus(7))
    embedder = FakeEmbedder()

    first = await build_index(store, embedder, SPEC, page_size=3, batch_size=2)
    assert (first.scanned, first.embedded, first.written) == (7, 7, 7)
    assert first.stale == {"new": 7}

    embedder.calls.clear()
    store.upserts.clear()
    snapshot = dict(store.embeddings)

    second = await build_index(store, embedder, SPEC, page_size=3, batch_size=2)

    assert second.scanned == 7
    assert (second.to_embed, second.embedded, second.written, second.batches) == (0, 0, 0, 0)
    assert embedder.calls == []
    assert store.upserts == []
    assert store.embeddings == snapshot


async def test_only_the_changed_recipe_is_re_embedded() -> None:
    store = FakeRecipeStore(corpus(5))
    embedder = FakeEmbedder()
    await build_index(store, embedder, SPEC)
    embedder.calls.clear()

    store.recipes[2] = dataclasses.replace(
        store.recipes[2], ingredients=ingredients("onion", "garlic", "chilli")
    )
    report = await build_index(store, embedder, SPEC)

    assert report.stale == {"changed": 1}
    assert embedder.calls == [[await text_of(store, "r02")]]
    assert report.written == 1


async def test_a_field_the_spec_does_not_use_never_triggers_work() -> None:
    store = FakeRecipeStore(corpus(3))
    embedder = FakeEmbedder()
    await build_index(store, embedder, SPEC)
    embedder.calls.clear()

    store.recipes[0] = dataclasses.replace(store.recipes[0], cuisine="Thai", description="New")
    report = await build_index(store, embedder, SPEC)

    assert report.to_embed == 0
    assert embedder.calls == []


async def test_a_new_model_is_indexed_beside_the_old_one() -> None:
    store = FakeRecipeStore(corpus(4))
    await build_index(store, FakeEmbedder(model_id="old"), SPEC)
    old_rows = {k: v for k, v in store.embeddings.items() if k[1] == "old"}

    newer = FakeEmbedder(model_id="new")
    report = await build_index(store, newer, SPEC)

    assert report.stale == {"new": 4}
    assert {k[1] for k in store.embeddings} == {"old", "new"}
    assert {k: v for k, v in store.embeddings.items() if k[1] == "old"} == old_rows
    assert (await build_index(store, newer, SPEC)).to_embed == 0


async def test_a_text_variant_is_indexed_under_its_own_id_without_touching_the_live_rows() -> None:
    store = FakeRecipeStore(corpus(3))
    embedder = FakeEmbedder(model_id="mini")
    await build_index(store, embedder, SPEC)
    live = dict(store.embeddings)

    variant = EmbeddingTextSpec(fields=frozenset({"title"}))
    report = await build_index(store, embedder, variant, model_id="mini#title")

    assert report.stale == {"new": 3}
    assert {k: v for k, v in store.embeddings.items() if k[1] == "mini"} == live
    assert {k[1] for k in store.embeddings} == {"mini", "mini#title"}
    # Each id keeps its own text: rerunning either is a no-op.
    assert (await build_index(store, embedder, SPEC)).to_embed == 0
    assert (await build_index(store, embedder, variant, model_id="mini#title")).to_embed == 0


async def test_changing_the_spec_re_embeds_only_what_it_changes() -> None:
    store = FakeRecipeStore([recipe("a", cuisine="Thai"), recipe("b")])
    embedder = FakeEmbedder()
    await build_index(store, embedder, SPEC)

    with_cuisine = EmbeddingTextSpec(fields=frozenset({"title", "ingredients", "cuisine"}))
    report = await build_index(store, embedder, with_cuisine)

    # "b" has no cuisine, so its text, and its hash, are unchanged.
    assert report.stale == {"changed": 1}
    assert [rows[0].recipe_id for rows in store.upserts[-1:]] == ["a"]


# ---------------------------------------------------------------- batching


async def test_batches_cross_page_boundaries_and_flush_the_remainder() -> None:
    store = FakeRecipeStore(corpus(7))
    embedder = FakeEmbedder()

    report = await build_index(store, embedder, SPEC, page_size=3, batch_size=4)

    assert [len(call) for call in embedder.calls] == [4, 3]
    assert [len(rows) for rows in store.upserts] == [4, 3]
    assert report.batches == 2
    assert len(store.embeddings) == 7


async def test_a_page_exactly_full_still_finds_the_end() -> None:
    store = FakeRecipeStore(corpus(6))

    report = await build_index(store, FakeEmbedder(), SPEC, page_size=3, batch_size=10)

    assert report.scanned == 6
    assert len(store.embeddings) == 6


async def test_dry_run_counts_but_never_embeds_or_writes() -> None:
    store = FakeRecipeStore(corpus(5))
    embedder = FakeEmbedder()

    report = await build_index(store, embedder, SPEC, dry_run=True)

    assert report.stale == {"new": 5}
    assert (report.embedded, report.written) == (0, 0)
    assert embedder.calls == []
    assert not embedder.warmed
    assert store.upserts == []


# ---------------------------------------------------------------- failure


async def test_a_failed_run_keeps_its_batches_and_the_rerun_finishes_the_rest() -> None:
    store = FakeRecipeStore(corpus(6))

    class FailsSecondCall(FakeEmbedder):
        async def embed(self, texts: Sequence[str]) -> list[list[float]]:
            if self.calls:
                self.calls.append(list(texts))
                raise RuntimeError("model fell over")
            return await super().embed(texts)

    with pytest.raises(RuntimeError, match="fell over"):
        await build_index(store, FailsSecondCall(), SPEC, batch_size=2)
    assert len(store.embeddings) == 2

    embedder = FakeEmbedder()
    report = await build_index(store, embedder, SPEC, batch_size=2)

    assert report.stale == {"new": 4}
    assert len(store.embeddings) == 6


async def test_an_embedder_of_the_wrong_width_is_refused_before_anything_is_read() -> None:
    store = FakeRecipeStore(corpus(2), fail={"scan"})

    with pytest.raises(IndexingError, match="768-dim"):
        await build_index(store, FakeEmbedder(dims=768), SPEC)


async def test_vectors_that_break_the_contract_are_never_written() -> None:
    store = FakeRecipeStore(corpus(2))

    class Unnormalised(FakeEmbedder):
        def vector(self, text: str) -> list[float]:
            return [2.0 * x for x in super().vector(text)]

    with pytest.raises(IndexingError, match="normalised"):
        await build_index(store, Unnormalised(), SPEC)
    assert store.upserts == []


async def test_a_recipe_deleted_mid_run_is_skipped_not_fatal() -> None:
    store = FakeRecipeStore(corpus(3))
    embedder = FakeEmbedder()

    class DeletesDuringEmbed(FakeEmbedder):
        async def embed(self, texts: Sequence[str]) -> list[list[float]]:
            store.recipes = store.recipes[1:]
            return await embedder.embed(texts)

    report = await build_index(store, DeletesDuringEmbed(), SPEC)

    assert (report.embedded, report.written) == (3, 2)
    assert ("r00", "fake-minilm") not in store.embeddings
    assert ("r01", "fake-minilm") in store.embeddings
