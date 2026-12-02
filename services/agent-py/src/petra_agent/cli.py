"""``petra-agent``: batch commands that run beside the service, not inside it.

    petra-agent index [--dry-run] [--batch-size N] [--page-size N]

Exit status: 0 when the index is current, 1 when the run failed (every batch
written before the failure stays written, and rerunning resumes), 2 for bad
arguments or configuration.
"""

import argparse
import asyncio
import sys
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import asdict

import asyncpg
from pydantic import ValidationError

from petra_agent.adapters.postgres_index import PostgresEmbeddingIndex
from petra_agent.adapters.sentence_transformer import SentenceTransformerEmbedder
from petra_agent.indexing import IndexReport, build_index
from petra_agent.log import configure_logging, get_logger
from petra_agent.ports import Embedder, EmbeddingIndex
from petra_agent.settings import IndexSettings

log = get_logger(__name__)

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


def _positive(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="petra-agent")
    commands = parser.add_subparsers(dest="command", required=True)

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
) -> int:
    args = _parser().parse_args(argv)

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


if __name__ == "__main__":
    sys.exit(main())
