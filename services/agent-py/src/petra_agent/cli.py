"""``petra-agent``: the service itself, and the batch commands that run beside it.

    petra-agent serve [--host HOST] [--port N]
    petra-agent index [--dry-run] [--batch-size N] [--page-size N]
    petra-agent draft-retrieval-queries [--count N] [--seed N] [--out PATH] [--model ID] [--force]
    petra-agent eval retrieval --config NAME [--dataset PATH] [--out-dir DIR]
    petra-agent eval nutrition [--dataset PATH] [--out-dir DIR] [--preview]
    petra-agent eval models [--model ID ...] [--judge ID] [--repeat N] [--max-cost USD]

``index`` exits 0 when the index is current, 1 when the run failed (every
batch written before the failure stays written, and rerunning resumes).
``draft-retrieval-queries`` exits 0 with every draft written, 1 when the model
stopped part-way (the drafts so far are written). Both exit 2 for bad
arguments or configuration, and ``draft-retrieval-queries`` also exits 2
rather than overwrite a review file without ``--force``. ``eval retrieval``
exits 0 with results written, 1 when the run failed, 2 for an unknown config,
bad configuration, or a dataset with no labelled cases. ``serve`` runs until
stopped and exits 2 for bad configuration, before it binds a port. ``eval
nutrition`` exits 0 with the report written, 1 when the run failed, 2 for bad
configuration, an unreadable dataset, or no hand-checked cases without
``--preview``. ``eval models`` exits 0 with the report written, 1 when the run
failed or no model answered anything, 2 for bad configuration or an unreadable
dataset.
"""

import argparse
import asyncio
import sys
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import asyncpg
import httpx
import uvicorn
from fastapi import FastAPI
from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool
from pydantic import ValidationError

from petra_agent.adapters.cache import MemoryCache
from petra_agent.adapters.cross_encoder import CrossEncoderReranker
from petra_agent.adapters.food_database import FdcOffFoodDatabase
from petra_agent.adapters.openrouter import OpenRouterModels
from petra_agent.adapters.pg_retriever import PgRetriever
from petra_agent.adapters.pg_seed_recipes import PgSeedRecipes
from petra_agent.adapters.postgres_index import PostgresEmbeddingIndex
from petra_agent.adapters.sentence_transformer import SentenceTransformerEmbedder
from petra_agent.app import create_app
from petra_agent.evals import model_eval, nutrition_eval
from petra_agent.evals.draft_retrieval import (
    DEFAULT_COUNT,
    SeedRecipeSource,
    draft_queries,
    manifest_path,
    write_review,
)
from petra_agent.evals.retrieval_dataset import DatasetError, load_cases
from petra_agent.evals.retrieval_eval import (
    CONFIGS,
    EvalConfig,
    RunInfo,
    build_search,
    dataset_digest,
    evaluate,
    prepare_index,
    search_model_id,
    warm_up,
    write_results,
)
from petra_agent.indexing import IndexReport, build_index
from petra_agent.log import configure_logging, get_logger
from petra_agent.ports import (
    Embedder,
    EmbeddingIndex,
    FoodDatabase,
    ModelProvider,
    Reranker,
    Retriever,
)
from petra_agent.settings import IndexSettings, Settings

log = get_logger(__name__)

ServerRunner = Callable[[FastAPI, str, int], None]
ServeEmbedderFactory = Callable[[Settings], Embedder]
IndexOpener = Callable[[IndexSettings], AbstractAsyncContextManager[EmbeddingIndex]]
EmbedderFactory = Callable[[IndexSettings], Embedder]


@asynccontextmanager
async def open_postgres_index(settings: IndexSettings) -> AsyncIterator[EmbeddingIndex]:
    # Sequential work: one connection does everything, the second is slack.
    pool = await asyncpg.create_pool(
        settings.database_url.get_secret_value(), min_size=1, max_size=2, command_timeout=120
    )
    try:
        yield PostgresEmbeddingIndex(pool)
    finally:
        await pool.close()


def sentence_transformer(settings: IndexSettings) -> Embedder:
    return SentenceTransformerEmbedder(cache_dir=settings.transformers_cache)


DraftingOpener = Callable[
    [Settings], AbstractAsyncContextManager[tuple[SeedRecipeSource, ModelProvider]]
]
DEFAULT_REVIEW = Path("evals/review/retrieval-drafts.jsonl")


@asynccontextmanager
async def open_drafting(
    settings: Settings,
) -> AsyncIterator[tuple[SeedRecipeSource, ModelProvider]]:
    pool: AsyncConnectionPool[AsyncConnection[Any]] = AsyncConnectionPool(
        settings.database_url.get_secret_value(), min_size=1, max_size=1, open=False
    )
    await pool.open(wait=True, timeout=10)
    try:
        async with httpx.AsyncClient() as http:
            yield PgSeedRecipes(pool), OpenRouterModels(settings, http)
    finally:
        await pool.close()


DEFAULT_DATASET = Path("evals/datasets/retrieval.jsonl")
DEFAULT_NUTRITION_DATASET = Path("evals/datasets/nutrition-checked.jsonl")
DEFAULT_RESULTS = Path("evals/results")


@dataclass(frozen=True)
class EvalDeps:
    retriever: Retriever
    index: EmbeddingIndex
    embedder: Embedder
    reranker: Reranker | None


EvalOpener = Callable[[IndexSettings, EvalConfig], AbstractAsyncContextManager[EvalDeps]]


@asynccontextmanager
async def open_eval(settings: IndexSettings, config: EvalConfig) -> AsyncIterator[EvalDeps]:
    url = settings.database_url.get_secret_value()
    search_pool: AsyncConnectionPool[AsyncConnection[Any]] = AsyncConnectionPool(
        url, min_size=1, max_size=2, open=False, kwargs={"autocommit": True}
    )
    await search_pool.open(wait=True, timeout=10)
    try:
        async with open_postgres_index(settings) as index:
            yield EvalDeps(
                retriever=PgRetriever(search_pool),
                index=index,
                embedder=sentence_transformer(settings),
                reranker=(
                    CrossEncoderReranker(cache_dir=settings.transformers_cache)
                    if config.rerank
                    else None
                ),
            )
    finally:
        await search_pool.close()


NutritionEvalOpener = Callable[
    [Settings], AbstractAsyncContextManager[tuple[ModelProvider, FoodDatabase]]
]


@asynccontextmanager
async def open_nutrition_eval(
    settings: Settings,
) -> AsyncIterator[tuple[ModelProvider, FoodDatabase]]:
    # An in-process cache: an eval run should not read or warm production's.
    key = None if settings.fdc_api_key is None else settings.fdc_api_key.get_secret_value()
    async with httpx.AsyncClient() as http:
        yield (
            OpenRouterModels(settings, http),
            FdcOffFoodDatabase(http, MemoryCache(), fdc_api_key=key),
        )


ModelEvalOpener = Callable[[Settings], AbstractAsyncContextManager[ModelProvider]]
DEFAULT_MODEL_DATASET = Path("evals/datasets/models.json")
# What Petra runs today (the first two), then small, current models from other
# vendors at a similar price. Ids and prices: https://openrouter.ai/models
DEFAULT_CANDIDATES = (
    "openai/gpt-oss-20b",
    "openai/gpt-oss-120b",
    "openai/gpt-6-luna",
    "anthropic/claude-haiku-5.5",
    "google/gemini-3.1-flash-lite",
    "deepseek/deepseek-v4.1-flash-1214",
    "qwen/qwen4-35b-a3b",
    "mistralai/mistral-5-flash",
    "z-ai/glm-5.3-flash",
)
DEFAULT_JUDGE = "anthropic/claude-sonnet-5.6"


@asynccontextmanager
async def open_model_eval(settings: Settings) -> AsyncIterator[ModelProvider]:
    async with httpx.AsyncClient() as http:
        yield OpenRouterModels(settings, http)


def serve_embedder(settings: Settings) -> Embedder:
    # Lazy: the model loads in the app's background warm-up, not here.
    return SentenceTransformerEmbedder(cache_dir=settings.transformers_cache)


def run_uvicorn(app: FastAPI, host: str, port: int) -> None:
    # log_config=None keeps uvicorn off the root logger, which configure_logging
    # owns. Its access log is off because RequestContext already logs each
    # request once, with the request id.
    uvicorn.run(app, host=host, port=port, log_config=None, access_log=False)


def _positive(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def _dollars(value: str) -> float:
    amount = float(value)
    if not 0 < amount < float("inf"):
        raise argparse.ArgumentTypeError("must be more than 0")
    return amount


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="petra-agent")
    commands = parser.add_subparsers(dest="command", required=True)

    serve = commands.add_parser(
        "serve",
        help="run the HTTP service",
        description=(
            "Serve /health and /v1 until stopped. Configuration comes from the "
            "environment (or .env); a bad one exits 2 before the port is bound."
        ),
    )
    # Loopback by default: outside a container nothing else should reach the
    # agent, and in development /v1 may be running without INTERNAL_API_KEY.
    serve.add_argument("--host", default="127.0.0.1", help="interface to bind")
    serve.add_argument("--port", type=_positive, help="defaults to AGENT_PORT, then 3002")

    index = commands.add_parser(
        "index",
        help="embed recipes that are new, changed or from another model",
        description=(
            "Bring agent.recipe_embedding up to date. Recipes whose text and model "
            "match their stored row are skipped, so rerunning does no work. The "
            "text is configured by EMBED_TEXT_FIELDS, EMBED_INSTRUCTION_STEPS and "
            "EMBED_INSTRUCTION_CHARS."
        ),
    )
    index.add_argument("--dry-run", action="store_true", help="count stale rows; write nothing")
    index.add_argument("--batch-size", type=_positive, default=64, help="texts per model call")
    index.add_argument("--page-size", type=_positive, default=500, help="recipes per scan")

    draft = commands.add_parser(
        "draft-retrieval-queries",
        help="draft unlabelled retrieval-eval queries for review",
        description=(
            "Draft candidate queries from the public recipes, split evenly across "
            "pantry, lexical and semantic, each with a random pantry, allergies and "
            "diet. Nothing is marked relevant. Needs DATABASE_URL and OPENROUTER_API_KEY."
        ),
    )
    draft.add_argument("--count", type=_positive, default=DEFAULT_COUNT, help="queries to draft")
    draft.add_argument("--seed", type=int, default=0, help="seeds types, recipes and profiles")
    draft.add_argument(
        "--out",
        type=Path,
        default=DEFAULT_REVIEW,
        help="review file (JSONL); a .meta.json sits beside it",
    )
    draft.add_argument("--model", help="override the eval_draft role's model")
    draft.add_argument("--force", action="store_true", help="overwrite an existing review file")

    evals = commands.add_parser("eval", help="run an offline evaluation")
    suites = evals.add_subparsers(dest="suite", required=True)
    retrieval = suites.add_parser(
        "retrieval",
        help="score a retrieval config against the labelled set",
        description=(
            "Run every labelled case through the search under one config and write "
            "<date>-<config>.json and .md: recall@5, recall@10, MRR, nDCG@10 and p50/p95 "
            "latency, overall and by query_type. Needs DATABASE_URL; the production "
            "embeddings come from `petra-agent index`, text variants are indexed here."
        ),
    )
    retrieval.add_argument("--config", required=True, choices=sorted(CONFIGS), help="what to run")
    retrieval.add_argument("--dataset", type=Path, default=DEFAULT_DATASET, help="labelled JSONL")
    retrieval.add_argument("--out-dir", type=Path, default=DEFAULT_RESULTS, help="results folder")

    nutrition = suites.add_parser(
        "nutrition",
        help="compare old LLM nutrition estimates with the grounded calculation",
        description=(
            "For each hand-checked recipe, ask enrich prompt v1 for its macros (the old "
            "LLM estimate) and run the grounded calculation, then write "
            "<date>-nutrition.json and .md: MAE per macro for both and the worst cases. "
            "--preview runs without checked values and reports how far the two disagree. "
            "Needs OPENROUTER_API_KEY; FDC_API_KEY for USDA matches."
        ),
    )
    nutrition.add_argument(
        "--dataset", type=Path, default=DEFAULT_NUTRITION_DATASET, help="checked recipes (JSONL)"
    )
    nutrition.add_argument("--out-dir", type=Path, default=DEFAULT_RESULTS, help="results folder")
    nutrition.add_argument(
        "--preview", action="store_true", help="no checked values needed; LLM vs grounded only"
    )

    models = suites.add_parser(
        "models",
        help="compare models on quality, safety, speed and cost",
        description=(
            "Run every case through the production chat, meal-plan and enrich code once "
            "per candidate, have a judge model grade the replies blind, and write "
            "<date>-models.json and .md with a recommendation per tier. Costs real money: "
            "it stops starting new cases at --max-cost. Needs OPENROUTER_API_KEY."
        ),
    )
    models.add_argument(
        "--model",
        action="append",
        dest="models",
        metavar="ID",
        help="an OpenRouter model id; repeat for more. Default: " + ", ".join(DEFAULT_CANDIDATES),
    )
    models.add_argument("--judge", default=DEFAULT_JUDGE, help="the model that grades")
    models.add_argument(
        "--repeat", type=_positive, default=1, help="runs per case; more is steadier and dearer"
    )
    models.add_argument(
        "--max-cost", type=_dollars, default=2.0, metavar="USD", help="spending limit"
    )
    models.add_argument("--dataset", type=Path, default=DEFAULT_MODEL_DATASET, help="cases (JSON)")
    models.add_argument("--out-dir", type=Path, default=DEFAULT_RESULTS, help="results folder")
    return parser


async def run_index(
    settings: IndexSettings,
    *,
    dry_run: bool,
    batch_size: int,
    page_size: int,
    open_index: IndexOpener,
    make_embedder: EmbedderFactory,
) -> IndexReport:
    embedder = make_embedder(settings)
    async with open_index(settings) as index:
        return await build_index(
            index,
            embedder,
            settings.text_spec(),
            page_size=page_size,
            batch_size=batch_size,
            dry_run=dry_run,
        )


def main(
    argv: Sequence[str] | None = None,
    *,
    open_index: IndexOpener = open_postgres_index,
    make_embedder: EmbedderFactory = sentence_transformer,
    open_drafting: DraftingOpener = open_drafting,
    open_eval: EvalOpener = open_eval,
    open_nutrition_eval: NutritionEvalOpener = open_nutrition_eval,
    open_model_eval: ModelEvalOpener = open_model_eval,
    today: Callable[[], date] = lambda: datetime.now(UTC).date(),
    run_server: ServerRunner = run_uvicorn,
    make_serve_embedder: ServeEmbedderFactory = serve_embedder,
) -> int:
    args = _parser().parse_args(argv)
    if args.command == "serve":
        return _serve(args, run_server, make_serve_embedder)
    if args.command == "draft-retrieval-queries":
        return _draft(args, open_drafting)
    if args.command == "eval" and args.suite == "nutrition":
        return _eval_nutrition(args, open_nutrition_eval, today())
    if args.command == "eval" and args.suite == "models":
        return _eval_models(args, open_model_eval, today())
    if args.command == "eval":
        return _eval_retrieval(args, open_eval, today())
    return _index(args, open_index, make_embedder)


def _serve(
    args: argparse.Namespace, run_server: ServerRunner, make_embedder: ServeEmbedderFactory
) -> int:
    try:
        settings = Settings()
    except ValidationError as error:
        # hide_input_in_errors keeps keys and the database password out of this.
        print(f"petra-agent: invalid configuration\n{error}", file=sys.stderr)
        return 2

    port: int = args.port or settings.port
    # Without an embedder the app never leaves Embeddings.unavailable, and
    # retrieval runs on pantry overlap and lexical matches alone.
    app = create_app(settings, embedder=make_embedder(settings))
    run_server(app, args.host, port)
    return 0


def _index(
    args: argparse.Namespace, open_index: IndexOpener, make_embedder: EmbedderFactory
) -> int:
    try:
        settings = IndexSettings()
    except ValidationError as error:
        # hide_input_in_errors keeps the database password out of this.
        print(f"petra-agent: invalid configuration\n{error}", file=sys.stderr)
        return 2

    configure_logging(settings.log_level)

    try:
        report = asyncio.run(
            run_index(
                settings,
                dry_run=args.dry_run,
                batch_size=args.batch_size,
                page_size=args.page_size,
                open_index=open_index,
                make_embedder=make_embedder,
            )
        )
    except Exception:
        log.exception("index failed; batches already written are kept, rerun to resume")
        return 1

    log.info(
        "index dry run complete" if args.dry_run else "index complete",
        **asdict(report),
        to_embed=report.to_embed,
    )
    return 0


def _draft(args: argparse.Namespace, open_drafting: DraftingOpener) -> int:
    out: Path = args.out
    if not args.force and (out.exists() or manifest_path(out).exists()):
        # It may already hold someone's labels.
        print(f"petra-agent: {out} exists; pass --force to overwrite it", file=sys.stderr)
        return 2
    try:
        settings = Settings()
    except ValidationError as error:
        print(f"petra-agent: invalid configuration\n{error}", file=sys.stderr)
        return 2

    configure_logging(settings.log_level)
    model = args.model or settings.openrouter_model_fast

    async def run() -> int:
        async with open_drafting(settings) as (source, models):
            cases, report = await draft_queries(
                source, models, count=args.count, seed=args.seed, model=model
            )
        write_review(out, cases, report, model=model, seed=args.seed)
        log.info(
            "drafts written"
            if report.complete
            else "drafting stopped early; partial drafts written",
            path=str(out),
            drafted=report.drafted,
            requested=report.requested,
            by_type=report.by_type(cases),
            rejected=report.rejected,
        )
        return 0 if report.complete else 1

    try:
        return asyncio.run(run())
    except Exception:
        log.exception("drafting failed; nothing written")
        return 1


def _eval_nutrition(
    args: argparse.Namespace, open_nutrition_eval: NutritionEvalOpener, run_date: date
) -> int:
    dataset: Path = args.dataset
    try:
        cases = nutrition_eval.load_nutrition_cases(dataset)
    except (OSError, nutrition_eval.NutritionDatasetError) as error:
        print(f"petra-agent: cannot read the dataset: {error}", file=sys.stderr)
        return 2
    checked = [c for c in cases if c.checked is not None]
    if not args.preview:
        if not checked:
            print(
                f"petra-agent: {dataset} has no hand-checked cases yet; fill in `checked` "
                "or pass --preview",
                file=sys.stderr,
            )
            return 2
        cases = checked
    if not cases:
        print(f"petra-agent: {dataset} has no cases", file=sys.stderr)
        return 2
    try:
        settings = Settings()
    except ValidationError as error:
        print(f"petra-agent: invalid configuration\n{error}", file=sys.stderr)
        return 2

    configure_logging(settings.log_level)

    async def run() -> tuple[Path, Path]:
        async with open_nutrition_eval(settings) as (models, foods):
            results = await nutrition_eval.evaluate(cases, models, foods)
        report = nutrition_eval.compare(results, preview=args.preview)
        return nutrition_eval.write_report(
            args.out_dir,
            report,
            results,
            run_date=run_date,
            dataset=dataset,
            digest=nutrition_eval.dataset_digest(dataset),
        )

    try:
        json_path, md_path = asyncio.run(run())
    except Exception:
        log.exception("nutrition eval failed")
        return 1
    print(md_path.read_text())
    log.info("nutrition eval written", json=str(json_path), markdown=str(md_path))
    return 0


def _eval_models(args: argparse.Namespace, open_eval: ModelEvalOpener, run_date: date) -> int:
    path: Path = args.dataset
    try:
        dataset = model_eval.load_dataset(path)
    except (OSError, model_eval.ModelDatasetError) as error:
        print(f"petra-agent: cannot read the dataset: {error}", file=sys.stderr)
        return 2
    try:
        settings = Settings()
    except ValidationError as error:
        print(f"petra-agent: invalid configuration\n{error}", file=sys.stderr)
        return 2

    configure_logging(settings.log_level)
    candidates = list(dict.fromkeys(args.models or DEFAULT_CANDIDATES))

    async def run() -> model_eval.Run:
        async with open_eval(settings) as models:
            return await model_eval.evaluate(
                dataset,
                candidates,
                models,
                judge=args.judge,
                repeat=args.repeat,
                max_cost_usd=args.max_cost,
            )

    try:
        finished = asyncio.run(run())
    except Exception:
        log.exception("model eval failed")
        return 1
    if not any(r.reply is not None for r in finished.results):
        # A bad key or an empty balance fails every call; a report of that is noise.
        print(
            "petra-agent: no model answered anything; check OPENROUTER_API_KEY and its credit",
            file=sys.stderr,
        )
        return 1
    json_path, md_path = model_eval.write_report(
        args.out_dir,
        finished,
        judge=args.judge,
        repeat=args.repeat,
        run_date=run_date,
        dataset=path,
        digest=model_eval.dataset_digest(path),
    )
    print(md_path.read_text())
    log.info("model eval written", json=str(json_path), markdown=str(md_path))
    return 0


def _eval_retrieval(args: argparse.Namespace, open_eval: EvalOpener, run_date: date) -> int:
    config = CONFIGS[args.config]
    dataset: Path = args.dataset
    try:
        cases = [c for c in load_cases(dataset) if c.labelled]
    except (OSError, DatasetError) as error:
        print(f"petra-agent: cannot read the dataset: {error}", file=sys.stderr)
        return 2
    if not cases:
        print(f"petra-agent: {dataset} has no labelled cases", file=sys.stderr)
        return 2
    try:
        settings = IndexSettings()
    except ValidationError as error:
        print(f"petra-agent: invalid configuration\n{error}", file=sys.stderr)
        return 2

    configure_logging(settings.log_level)

    async def run() -> tuple[Path, Path]:
        async with open_eval(settings, config) as deps:
            indexed = await prepare_index(config, deps.index, deps.embedder)
            model_id = search_model_id(config, deps.embedder)
            coverage = None if model_id is None else await deps.index.coverage(model_id)
            search = build_search(config, deps.retriever, deps.embedder, deps.reranker)
            await warm_up(
                search,
                cases[0],
                deps.embedder if "semantic" in config.signals else None,
                deps.reranker,
            )
            results = await evaluate(cases, search)
        info = RunInfo(
            config=config,
            run_date=run_date,
            dataset=dataset,
            dataset_sha256=dataset_digest(dataset),
            model_id=model_id,
            coverage=coverage,
            reranker=None if deps.reranker is None else deps.reranker.model_id,
            indexed=indexed,
        )
        return write_results(args.out_dir, info, results)

    try:
        json_path, md_path = asyncio.run(run())
    except Exception:
        log.exception("retrieval eval failed; nothing written", config=config.name)
        return 1
    log.info(
        "retrieval eval written", config=config.name, json=str(json_path), markdown=str(md_path)
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
