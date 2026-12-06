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
    "GROQ_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_AI_API_KEY",
    "GROQ_MODEL_FAST",
    "GROQ_MODEL_SMART",
    "GROQ_BASE_URL",
    "GROQ_CONNECT_TIMEOUT_SECONDS",
    "GROQ_READ_TIMEOUT_SECONDS",
    "GROQ_MAX_ATTEMPTS",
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
