"""The retrieval eval: what each config asks the search for, the runner, the report, the command.

Fakes throughout (store, embedder, reranker, clock). The same configs run
against Postgres in test_retrieval_eval_postgres.py.
"""

import json
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path

import pytest

from fakes import FakeEmbedder, FakeRecipeStore, StoredEmbedding, StoredRecipe, ingredients
from petra_agent import cli
from petra_agent.evals.retrieval_dataset import RetrievalCase, dump_cases
from petra_agent.evals.retrieval_eval import (
    CONFIGS,
    FULL_TEXT,
    CaseResult,
    EvalConfig,
    Reranked,
    RunInfo,
    SignalsOnly,
    breakdown,
    build_search,
    evaluate,
    prepare_index,
    rerank_text,
    search_model_id,
    write_results,
)
from petra_agent.indexing import EmbeddingTextSpec, build_index
from petra_agent.ports import (
    RRF_K,
    CandidateFilter,
    HybridQuery,
    HydratedRecipe,
    Reranker,
    Signal,
)
from petra_agent.retrieval import RetrievalRequest
from petra_agent.settings import IndexSettings

OPEN = CandidateFilter(owner_id=None, blocked_terms=frozenset())


def cli_request(query: str) -> RetrievalRequest:
    return RetrievalRequest(query=query, pantry=("leeks",), limit=10)


def corpus() -> list[StoredRecipe]:
    return [
        StoredRecipe("soup", "Leek soup", ingredients("leeks", "potatoes")),
        StoredRecipe("pie", "Leek pie", ingredients("leeks", "pastry")),
        StoredRecipe("cake", "Lemon cake", ingredients("lemons", "flour")),
        StoredRecipe("curry", "Chickpea curry", ingredients("chickpeas", "rice")),
    ]


async def indexed_store(embedder: FakeEmbedder) -> FakeRecipeStore:
    store = FakeRecipeStore(corpus())
    await build_index(store, embedder, EmbeddingTextSpec())
    return store


class ScriptedReranker(Reranker):
    """Scores by a fixed preference list: earlier in ``prefer`` is better."""

    def __init__(self, prefer: Sequence[str]) -> None:
        self.prefer = list(prefer)
        self.calls: list[tuple[str, list[str]]] = []
        self.warmed = False

    @property
    def model_id(self) -> str:
        return "fake-cross-encoder"

    async def warm_up(self) -> None:
        self.warmed = True

    async def score(self, query: str, documents: Sequence[str]) -> list[float]:
        self.calls.append((query, list(documents)))
        return [
            -next((i for i, title in enumerate(self.prefer) if d.startswith(title)), 99)
            for d in documents
        ]


def case(
    case_id: str,
    query: str,
    query_type: str = "lexical",
    *,
    pantry: Sequence[str] = (),
    allergies: Sequence[str] = (),
    diet: str | None = None,
    grades: dict[str, int] | None = None,
) -> RetrievalCase:
    graded = grades or {}
    return RetrievalCase.model_validate(
        {
            "id": case_id,
            "query": query,
            "query_type": query_type,
            "pantry": list(pantry),
            "allergies": list(allergies),
            "diet": diet,
            "relevant_recipe_ids": [r for r, g in graded.items() if g >= 1],
            "graded_relevance": graded,
        }
    )


# ---------------------------------------------------------------- configs


def test_the_configs_are_the_seven_asked_for() -> None:
    assert sorted(CONFIGS) == [
        "dense-only",
        "hybrid",
        "hybrid+reranker",
        "hybrid-full-text",
        "hybrid-title-ingredients",
        "pantry-only",
        "trigram-only",
    ]
    assert CONFIGS["hybrid-title-ingredients"].variant is not None
    assert CONFIGS["hybrid-title-ingredients"].variant.spec.fields == {"title", "ingredients"}
    assert FULL_TEXT.spec.fields == {
        "title",
        "description",
        "cuisine",
        "tags",
        "ingredients",
        "instructions",
    }


@pytest.mark.parametrize(
    ("signals", "kept"),
    [
        (frozenset({"semantic"}), (False, False, True)),
        (frozenset({"lexical"}), (False, True, False)),
        (frozenset({"pantry"}), (True, False, False)),
        (frozenset({"pantry", "lexical", "semantic"}), (True, True, True)),
    ],
)
async def test_signals_only_switches_the_other_inputs_off(
    signals: frozenset[Signal], kept: tuple[bool, bool, bool]
) -> None:
    store = FakeRecipeStore(corpus())
    asked = HybridQuery(
        OPEN, pantry_terms=(("leeks",),), text="leek", vector=tuple([1.0] + [0.0] * 383), model="m"
    )

    await SignalsOnly(store, signals).retrieve(asked)

    [sent] = store.queries
    assert (bool(sent.pantry_terms), sent.text is not None, sent.vector is not None) == kept


async def test_configs_without_the_semantic_signal_never_embed_the_query() -> None:
    embedder = FakeEmbedder()
    store = await indexed_store(embedder)
    embedder.calls.clear()

    for name in ("trigram-only", "pantry-only"):
        search = build_search(CONFIGS[name], store, embedder)
        await search.search(cli_request("leek"))

    assert embedder.calls == []
    assert search_model_id(CONFIGS["pantry-only"], embedder) is None


async def test_a_variant_searches_its_own_rows_and_hybrid_searches_production() -> None:
    embedder = FakeEmbedder(model_id="mini")
    store = await indexed_store(embedder)

    for name, expected in (
        ("hybrid", "mini"),
        ("hybrid-title-ingredients", "mini#title-ingredients"),
    ):
        store.queries.clear()
        await build_search(CONFIGS[name], store, embedder).search(cli_request("leek"))
        assert store.queries[0].model == expected
        assert search_model_id(CONFIGS[name], embedder) == expected


async def test_preparing_a_variant_indexes_it_beside_production_and_only_once() -> None:
    embedder = FakeEmbedder(model_id="mini")
    store = await indexed_store(embedder)
    production = dict(store.embeddings)
    config = CONFIGS["hybrid-title-ingredients"]

    first = await prepare_index(config, store, embedder)
    second = await prepare_index(config, store, embedder)

    assert first is not None and first.stale == {"new": 4}
    assert second is not None and second.to_embed == 0
    assert {k: v for k, v in store.embeddings.items() if k[1] == "mini"} == production
    assert await store.coverage("mini#title-ingredients") == (4, 4)
    assert await prepare_index(CONFIGS["hybrid"], store, embedder) is None


async def test_the_reranker_reorders_the_top_and_rescores_by_its_order() -> None:
    store = FakeRecipeStore(corpus())
    reranker = ScriptedReranker(["Lemon cake", "Leek pie", "Leek soup"])
    asked = HybridQuery(OPEN, pantry_terms=(("leeks",), ("lemons",)), text="leek", limit=2)

    hits = await Reranked(store, reranker, top_n=3).retrieve(asked)

    # The store is asked for the wider list, the reranker sees all of it.
    assert store.queries[0].limit == 3
    assert [h.id for h in hits] == ["cake", "pie"]
    assert [h.score for h in hits] == [1 / (RRF_K + 1), 1 / (RRF_K + 2)]
    query, documents = reranker.calls[0]
    hydrated = await store.hydrate(["soup", "pie", "cake"])
    assert query == "leek"
    assert sorted(documents) == sorted(rerank_text(r) for r in hydrated.values())


async def test_without_query_text_there_is_nothing_to_rerank_against() -> None:
    reranker = ScriptedReranker([])
    store = FakeRecipeStore(corpus())

    hits = await Reranked(store, reranker).retrieve(
        HybridQuery(OPEN, pantry_terms=(("leeks",),), limit=1)
    )

    assert len(hits) == 1 and reranker.calls == []


def test_a_reranked_config_needs_a_reranker() -> None:
    with pytest.raises(ValueError, match="needs a reranker"):
        build_search(CONFIGS["hybrid+reranker"], FakeRecipeStore(), FakeEmbedder())


def test_rerank_text_is_the_name_cuisine_and_ingredients() -> None:
    recipe = HydratedRecipe("d", "Dal", None, "Indian", 30, 2, (), ("lentils", "ghee"))

    assert rerank_text(recipe) == "Dal (Indian). Ingredients: lentils, ghee"


# ---------------------------------------------------------------- running and scoring


class Clock:
    """Every reading 5 ms after the last, so each search takes 5 ms."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        self.now += 0.005
        return self.now


async def test_cases_are_scored_by_type_with_their_latency() -> None:
    embedder = FakeEmbedder()
    store = await indexed_store(embedder)
    cases = [
        case("ret-1", "leek soup", grades={"soup": 3, "pie": 1}),
        case("ret-2", "lemon cake", grades={"cake": 3}),
        case(
            "ret-3", "what can I make", "pantry", pantry=["chickpeas", "rice"], grades={"curry": 2}
        ),
        # Correctly empty: the only match breaks the allergy.
        case("ret-4", "pastry", "lexical", allergies=["gluten"], grades={"pie": 0}),
    ]

    results = await evaluate(cases, build_search(CONFIGS["hybrid"], store, embedder), clock=Clock())

    by_id = {r.id: r for r in results}
    assert by_id["ret-1"].retrieved[0] == "soup"
    assert by_id["ret-1"].recall_at_5 == 1.0
    assert by_id["ret-3"].reciprocal_rank == 1.0
    assert "pie" not in by_id["ret-4"].retrieved
    assert by_id["ret-4"].recall_at_10 is None and by_id["ret-4"].ndcg_at_10 is None
    assert [r.latency_ms for r in results] == pytest.approx([5.0] * 4)

    rows = breakdown(results)
    assert list(rows) == ["all", "pantry", "lexical", "semantic"]
    assert (rows["all"].cases, rows["all"].scored) == (4, 3)
    assert (rows["semantic"].cases, rows["semantic"].recall_at_5, rows["semantic"].p50_ms) == (
        0,
        None,
        None,
    )
    assert rows["lexical"].cases == 3


def results_of(*latencies: float) -> list[CaseResult]:
    return [
        CaseResult(f"c{i}", "lexical", ("a",), ms, 1.0, 1.0, 1.0, 1.0)
        for i, ms in enumerate(latencies)
    ]


def info(config: EvalConfig, coverage: tuple[int, int] | None = (4, 4)) -> RunInfo:
    return RunInfo(
        config=config,
        run_date=date(2026, 12, 2),
        dataset=Path("evals/datasets/retrieval.jsonl"),
        dataset_sha256="abc",
        model_id="mini",
        coverage=coverage,
        reranker=None,
        indexed=None,
    )


def test_results_are_written_as_dated_json_and_a_markdown_table(tmp_path: Path) -> None:
    json_path, md_path = write_results(
        tmp_path, info(CONFIGS["hybrid"]), results_of(10.0, 20.0, 30.0, 40.0)
    )

    assert json_path.name == "2026-12-02-hybrid.json" and md_path.name == "2026-12-02-hybrid.md"
    payload = json.loads(json_path.read_text())
    assert payload["metrics"]["all"]["latency_ms"] == {"p50": 25.0, "p95": pytest.approx(38.5)}
    assert payload["metrics"]["all"]["recall@5"] == 1.0
    assert set(payload["metrics"]) == {"all", "pantry", "lexical", "semantic"}
    assert payload["retrieval"]["signals"] == ["lexical", "pantry", "semantic"]
    table = md_path.read_text()
    assert (
        "| query_type | cases | scored | recall@5 | recall@10 | MRR | nDCG@10 | p50 ms | p95 ms |"
        in table
    )
    assert "| all | 4 | 4 | 1.000 | 1.000 | 1.000 | 1.000 | 25.0 | 38.5 |" in table
    assert "| semantic | 0 | 0 | – | – | – | – | – | – |" in table


def test_an_incomplete_index_is_called_out_in_the_table(tmp_path: Path) -> None:
    _, md_path = write_results(tmp_path, info(CONFIGS["dense-only"], (3, 4)), results_of(1.0))

    assert "Only 3 of 4 recipes have embeddings" in md_path.read_text()


# ---------------------------------------------------------------- the command


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> pytest.MonkeyPatch:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATABASE_URL", "postgresql://agent:s3cret@db/petra")
    dataset = tmp_path / "evals" / "datasets" / "retrieval.jsonl"
    dataset.parent.mkdir(parents=True)
    dataset.write_text(
        dump_cases(
            [
                case("ret-1", "leek soup", grades={"soup": 3}),
                case("ret-2", "lemon", "semantic", grades={"cake": 2}),
            ]
        )
    )
    return monkeypatch


def opener(store: FakeRecipeStore, embedder: FakeEmbedder, reranker: Reranker) -> cli.EvalOpener:
    @asynccontextmanager
    async def open_eval(_: IndexSettings, config: EvalConfig) -> AsyncIterator[cli.EvalDeps]:
        yield cli.EvalDeps(store, store, embedder, reranker if config.rerank else None)

    return open_eval


@pytest.mark.parametrize("name", sorted(CONFIGS))
def test_every_config_runs_end_to_end(env: pytest.MonkeyPatch, name: str) -> None:
    embedder = FakeEmbedder(model_id="mini")
    store = FakeRecipeStore(corpus())
    for recipe in store.recipes:
        store.embed(recipe.id, StoredEmbedding("mini", "h", tuple(embedder.vector(recipe.title))))
    reranker = ScriptedReranker(["Leek soup"])

    status = cli.main(
        ["eval", "retrieval", "--config", name],
        open_eval=opener(store, embedder, reranker),
        today=lambda: date(2026, 12, 2),
    )

    assert status == 0
    payload = json.loads(Path(f"evals/results/2026-12-02-{name}.json").read_text())
    assert payload["config"] == name and payload["dataset"]["cases"] == 2
    assert Path(f"evals/results/2026-12-02-{name}.md").exists()
    assert reranker.warmed == (name == "hybrid+reranker")


def test_an_unknown_config_is_refused(env: pytest.MonkeyPatch) -> None:
    with pytest.raises(SystemExit) as exit_:
        cli.main(["eval", "retrieval", "--config", "bm25"])

    assert exit_.value.code == 2


def test_a_dataset_with_nothing_labelled_is_refused(
    env: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    Path("evals/datasets/retrieval.jsonl").write_text("")

    status = cli.main(
        ["eval", "retrieval", "--config", "hybrid"],
        open_eval=opener(FakeRecipeStore(), FakeEmbedder(), ScriptedReranker([])),
    )

    assert status == 2
    assert "no labelled cases" in capsys.readouterr().err
