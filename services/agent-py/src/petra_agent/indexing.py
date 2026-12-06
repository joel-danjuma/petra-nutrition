"""Keeping ``agent.recipe_embedding`` in step with the recipes, doing only the work that changed.

A recipe needs embedding when it has no row, when its row was made by another
model (vectors from different models are not comparable), or when the text it
would be embedded from no longer hashes to what the row recorded. Everything
else is skipped before the model is asked anything, so a run over an unchanged
corpus scans and hashes, and embeds and writes nothing.

The hash is of the exact text sent to the model, so it covers the recipe's
content and the ``EmbeddingTextSpec`` together: changing which fields are used,
or how much of the instructions, re-embeds what that change affects and
nothing else.

Batches are written as they are embedded. A run that fails part-way has
committed every batch before the failure, and the next run picks up from
there: nothing it already wrote is stale.
"""

import hashlib
import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Literal, get_args

from petra_agent.log import get_logger
from petra_agent.ports import (
    EMBEDDING_DIMS,
    Embedder,
    EmbeddingIndex,
    EmbeddingRow,
    IndexedState,
    RecipeDocument,
)

log = get_logger(__name__)

TextField = Literal["title", "description", "cuisine", "tags", "ingredients", "instructions"]

# The order fields appear in the text, whatever order they were configured in:
# the configuration is a set, so two spellings of it must hash the same.
TEXT_FIELDS: tuple[TextField, ...] = get_args(TextField)

# Title and ingredients carry most of the retrieval signal. Instructions are
# mostly procedural boilerplate that dilutes it, so only their opening is used.
DEFAULT_TEXT_FIELDS: tuple[TextField, ...] = ("title", "ingredients", "instructions")

# A unit vector's norm, give or take float32 rounding over 384 components.
_NORM_TOLERANCE = 1e-3


class IndexingError(Exception):
    """The run cannot continue safely, e.g. an embedder that breaks its contract."""


@dataclass(frozen=True, slots=True)
class EmbeddingTextSpec:
    fields: frozenset[TextField] = frozenset(DEFAULT_TEXT_FIELDS)
    # How many opening steps, then how many characters of them.
    instruction_steps: int = 2
    instruction_chars: int = 400

    def __post_init__(self) -> None:
        unknown = set(self.fields) - set(TEXT_FIELDS)
        if unknown:
            raise ValueError(f"unknown embedding text fields: {sorted(unknown)}")
        if "title" not in self.fields:
            # Every recipe has a title, so this keeps every text non-empty.
            raise ValueError("embedding text fields must include 'title'")
        if self.instruction_steps < 0 or self.instruction_chars < 0:
            raise ValueError("instruction_steps and instruction_chars must not be negative")


def _clean(text: str | None) -> str:
    """Collapse whitespace, so re-spacing a recipe does not re-embed it."""
    return " ".join((text or "").split())


def _clip(text: str, limit: int) -> str:
    """At most ``limit`` characters, cut at a word boundary where there is one."""
    if len(text) <= limit:
        return text
    cut = text[:limit]
    space = cut.rfind(" ")
    return cut[:space] if space > 0 else cut


def embedding_text(document: RecipeDocument, spec: EmbeddingTextSpec) -> str:
    parts: dict[TextField, str] = {
        "title": _clean(document.title),
        "description": _clean(document.description),
        "cuisine": _clean(document.cuisine),
        "tags": " ".join(t for t in map(_clean, document.tags) if t),
        "ingredients": ", ".join(n for n in map(_clean, document.ingredient_names) if n),
        "instructions": _clip(
            _clean(" ".join(document.instructions[: spec.instruction_steps])),
            spec.instruction_chars,
        ),
    }
    return "\n".join(parts[f] for f in TEXT_FIELDS if f in spec.fields and parts[f])


def content_hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


Staleness = Literal["new", "changed"]


def staleness(stored: IndexedState | None, digest: str) -> Staleness | None:
    """Why this recipe must be embedded, or None when its row is current.

    ``stored`` is the recipe's row for the model being indexed; rows for other
    models are not this run's business. There is deliberately no "force": the
    model id pins the weights, and a row whose text matches is, by definition,
    what the model would write again. To rebuild everything, index under a new
    model id or change the text spec.
    """
    if stored is None:
        return "new"
    if stored.content_hash != digest:
        return "changed"
    return None


@dataclass(slots=True)
class IndexReport:
    scanned: int = 0
    # Why each embedded recipe was stale.
    stale: dict[Staleness, int] = field(default_factory=dict)
    # Texts sent to the model.
    embedded: int = 0
    # Rows the database actually changed. Below ``embedded`` only when a
    # recipe was deleted mid-run, or another indexer got there first.
    written: int = 0
    batches: int = 0

    @property
    def to_embed(self) -> int:
        return sum(self.stale.values())


@dataclass(frozen=True, slots=True)
class _Pending:
    recipe_id: str
    digest: str
    text: str


def _check_vectors(vectors: Sequence[Sequence[float]], expected: int, dims: int) -> None:
    if len(vectors) != expected:
        raise IndexingError(f"embedder returned {len(vectors)} vectors for {expected} texts")
    for vector in vectors:
        if len(vector) != dims:
            raise IndexingError(f"embedder returned a {len(vector)}-dim vector, expected {dims}")
        if not all(math.isfinite(x) for x in vector):
            raise IndexingError("embedder returned a non-finite component")
        if abs(math.sqrt(sum(x * x for x in vector)) - 1.0) > _NORM_TOLERANCE:
            raise IndexingError("embedder returned a vector that is not L2-normalised")


async def build_index(
    index: EmbeddingIndex,
    embedder: Embedder,
    spec: EmbeddingTextSpec,
    *,
    page_size: int = 500,
    batch_size: int = 64,
    dry_run: bool = False,
    on_batch: Callable[[IndexReport], None] | None = None,
    model_id: str | None = None,
) -> IndexReport:
    """Embed every stale recipe; touch nothing else.

    Rows are written under ``model_id``, the embedder's own by default. Pass
    another to index a variant of the text (a different ``spec``) beside the
    live rows: each model id has its own row per recipe.

    ``dry_run`` scans and counts what would be embedded without asking the
    model or writing, so it never loads the model either.
    """
    if page_size < 1 or batch_size < 1:
        raise ValueError("page_size and batch_size must be at least 1")
    if embedder.dims != EMBEDDING_DIMS:
        raise IndexingError(
            f"{embedder.model_id} produces {embedder.dims}-dim vectors; "
            f"agent.recipe_embedding holds {EMBEDDING_DIMS}"
        )

    key = model_id or embedder.model_id
    report = IndexReport()
    pending: list[_Pending] = []

    async def flush(batch: list[_Pending]) -> None:
        vectors = await embedder.embed([p.text for p in batch])
        _check_vectors(vectors, len(batch), EMBEDDING_DIMS)
        rows = [
            EmbeddingRow(p.recipe_id, p.digest, tuple(v))
            for p, v in zip(batch, vectors, strict=True)
        ]
        report.written += await index.upsert(key, rows)
        report.embedded += len(batch)
        report.batches += 1
        log.info(
            "embedded batch",
            batch=report.batches,
            scanned=report.scanned,
            embedded=report.embedded,
            written=report.written,
        )
        if on_batch is not None:
            on_batch(report)

    after: str | None = None
    while True:
        page = await index.scan(key, after, page_size)
        for entry in page:
            report.scanned += 1
            text = embedding_text(entry.document, spec)
            digest = content_hash(text)
            reason = staleness(entry.stored, digest)
            if reason is None:
                continue
            report.stale[reason] = report.stale.get(reason, 0) + 1
            if not dry_run:
                pending.append(_Pending(entry.document.id, digest, text))

        while len(pending) >= batch_size:
            batch, pending = pending[:batch_size], pending[batch_size:]
            await flush(batch)

        if len(page) < page_size:
            break
        after = page[-1].document.id

    if pending:
        await flush(pending)

    return report
