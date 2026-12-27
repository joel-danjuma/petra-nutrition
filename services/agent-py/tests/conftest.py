from collections.abc import Iterator

import pytest

import pg

# Every variable Settings reads, so a developer's shell can't change a result.
AGENT_ENV = (
    "NODE_ENV",
    "AGENT_PORT",
    "PORT",
    "AGENT_DATABASE_URL",
    "DATABASE_URL",
    "OPENROUTER_API_KEY",
    "OPENROUTER_MODEL_FAST",
    "OPENROUTER_MODEL_SMART",
    "OPENROUTER_MODEL_VISION",
    "OPENROUTER_BASE_URL",
    "OPENROUTER_CONNECT_TIMEOUT_SECONDS",
    "OPENROUTER_READ_TIMEOUT_SECONDS",
    "OPENROUTER_VISION_TIMEOUT_SECONDS",
    "OPENROUTER_MAX_ATTEMPTS",
    "INTERNAL_API_KEY",
    "REDIS_URL",
    "GRAPH_STATE_TTL_SECONDS",
    "FDC_API_KEY",
    "RECIPE_OVERFLOW_ENABLED",
    "TRANSFORMERS_CACHE",
    "LOG_LEVEL",
    "EMBED_TEXT_FIELDS",
    "EMBED_INSTRUCTION_STEPS",
    "EMBED_INSTRUCTION_CHARS",
    "LANGSMITH_TRACING",
    "LANGCHAIN_TRACING_V2",
    "LANGCHAIN_TRACING",
)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in AGENT_ENV:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(scope="module")
def database_url() -> Iterator[str]:
    """A migrated Postgres shared by one module's property tests; see tests/pg.py."""
    yield from pg.module_database()
