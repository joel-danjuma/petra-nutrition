"""The agent's configuration, read from the environment once at boot.

Mirrors docs/agent-spec.md §12. What is absent is deliberate: no JWT, SMTP or
Stripe secrets, because the agent never authenticates a user. Every secret is a
``SecretStr``, so neither a repr nor a log line can print it.

Construction is validation: a broken deploy raises here, at boot, rather than
on the first chat turn.
"""

from typing import cast

from pydantic import AliasChoices, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from petra_agent.indexing import DEFAULT_TEXT_FIELDS, TEXT_FIELDS, EmbeddingTextSpec, TextField

# Where an unset INTERNAL_API_KEY is tolerated. Anything else, staging included,
# must present a key (KI-15).
LOCAL_ENVS = frozenset({"development", "test"})

_DATABASE_URL = AliasChoices("AGENT_DATABASE_URL", "DATABASE_URL")


def _require_postgres(value: SecretStr) -> SecretStr:
    if not value.get_secret_value().startswith("postgresql://"):
        raise ValueError("DATABASE_URL must be a postgresql:// connection string")
    return value


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_ignore_empty=True,
        extra="ignore",
        # A rejected DATABASE_URL carries a password; never echo it.
        hide_input_in_errors=True,
        # Each field name is already one of its env names, so this adds none; it
        # lets mypy type the aliased fields.
        validate_by_name=True,
    )

    node_env: str = Field(default="development", validation_alias="NODE_ENV")
    port: int = Field(default=3002, validation_alias=AliasChoices("AGENT_PORT", "PORT"))

    database_url: SecretStr = Field(validation_alias=_DATABASE_URL)

    openrouter_api_key: SecretStr = Field(validation_alias="OPENROUTER_API_KEY")
    gemini_api_key: SecretStr | None = Field(
        default=None, validation_alias=AliasChoices("GEMINI_API_KEY", "GOOGLE_AI_API_KEY")
    )
    # Pinned, not a -latest alias. Check Google's model list before changing it.
    gemini_vision_model: str = Field(
        default="gemini-3.5-flash-lite", validation_alias="GEMINI_VISION_MODEL"
    )
    gemini_timeout_seconds: float = Field(
        default=30.0, gt=0, validation_alias="GEMINI_TIMEOUT_SECONDS"
    )
    openrouter_model_fast: str = Field(
        default="openai/gpt-oss-20b", validation_alias="OPENROUTER_MODEL_FAST"
    )
    openrouter_model_smart: str = Field(
        default="openai/gpt-oss-120b", validation_alias="OPENROUTER_MODEL_SMART"
    )

    openrouter_base_url: str = Field(
        default="https://openrouter.ai/api/v1", validation_alias="OPENROUTER_BASE_URL"
    )
    openrouter_connect_timeout_seconds: float = Field(
        default=5.0, gt=0, validation_alias="OPENROUTER_CONNECT_TIMEOUT_SECONDS"
    )
    # The longest silence tolerated mid-reply: a whole completion, or the gap
    # between two streamed chunks. Under the API's 60 s chat timeout.
    openrouter_read_timeout_seconds: float = Field(
        default=45.0, gt=0, validation_alias="OPENROUTER_READ_TIMEOUT_SECONDS"
    )
    # Including the first. Only calls that cannot have been billed are retried.
    openrouter_max_attempts: int = Field(
        default=3, ge=1, le=5, validation_alias="OPENROUTER_MAX_ATTEMPTS"
    )

    internal_api_key: SecretStr | None = Field(default=None, validation_alias="INTERNAL_API_KEY")

    redis_url: SecretStr | None = Field(default=None, validation_alias="REDIS_URL")
    graph_state_ttl_seconds: int = Field(
        default=3600, gt=0, validation_alias="GRAPH_STATE_TTL_SECONDS"
    )

    fdc_api_key: SecretStr | None = Field(default=None, validation_alias="FDC_API_KEY")
    recipe_overflow_enabled: bool = Field(default=False, validation_alias="RECIPE_OVERFLOW_ENABLED")

    transformers_cache: str = Field(default="./.model-cache", validation_alias="TRANSFORMERS_CACHE")
    log_level: str = Field(default="info", validation_alias="LOG_LEVEL")

    @field_validator("database_url")
    @classmethod
    def _postgres(cls, value: SecretStr) -> SecretStr:
        return _require_postgres(value)

    @model_validator(mode="after")
    def _key_outside_local(self) -> "Settings":
        if self.node_env not in LOCAL_ENVS and self.internal_api_key is None:
            raise ValueError(f"INTERNAL_API_KEY is required when NODE_ENV is {self.node_env!r}")
        return self

    @property
    def auth_disabled(self) -> bool:
        return self.node_env in LOCAL_ENVS and self.internal_api_key is None

    @property
    def is_development(self) -> bool:
        return self.node_env == "development"

    def warnings(self) -> list[str]:
        """Gaps that degrade the service without stopping it. Logged once at boot."""
        found: list[str] = []
        if self.redis_url is None:
            found.append(
                "REDIS_URL is unset: graph state and lookups use in-process memory, which "
                "does not survive a restart and is not shared between replicas"
            )
        if self.gemini_api_key is None:
            found.append("GEMINI_API_KEY is unset: the pantry photo and receipt scans answer 503")
        if self.fdc_api_key is None:
            found.append("FDC_API_KEY is unset: nutrition lookups fall back to Open Food Facts")
        if self.auth_disabled:
            found.append("INTERNAL_API_KEY is unset: /v1 accepts unauthenticated calls")
        return found


class IndexSettings(BaseSettings):
    """What ``petra-agent index`` reads. Narrower than ``Settings`` on purpose.

    Indexing needs a database and a model cache, not an OpenRouter key: requiring one
    would make a key-less batch host lie about having it.

    The text spec is configuration, not a flag, because whatever writes
    embeddings must build the same text, or each writer would re-embed what the
    other just wrote. Changing it re-embeds exactly the recipes whose text it
    changes.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_ignore_empty=True,
        extra="ignore",
        hide_input_in_errors=True,
        validate_by_name=True,
    )

    database_url: SecretStr = Field(validation_alias=_DATABASE_URL)
    transformers_cache: str = Field(default="./.model-cache", validation_alias="TRANSFORMERS_CACHE")
    log_level: str = Field(default="info", validation_alias="LOG_LEVEL")

    # Comma-separated, any of TEXT_FIELDS; order does not matter.
    embed_text_fields: str = Field(
        default=",".join(DEFAULT_TEXT_FIELDS), validation_alias="EMBED_TEXT_FIELDS"
    )
    embed_instruction_steps: int = Field(
        default=2, ge=0, le=50, validation_alias="EMBED_INSTRUCTION_STEPS"
    )
    embed_instruction_chars: int = Field(
        default=400, ge=0, le=10_000, validation_alias="EMBED_INSTRUCTION_CHARS"
    )

    @field_validator("database_url")
    @classmethod
    def _postgres(cls, value: SecretStr) -> SecretStr:
        return _require_postgres(value)

    @field_validator("embed_text_fields")
    @classmethod
    def _known_fields(cls, value: str) -> str:
        names = {name.strip() for name in value.split(",") if name.strip()}
        unknown = names - set(TEXT_FIELDS)
        if unknown:
            raise ValueError(
                f"unknown EMBED_TEXT_FIELDS {sorted(unknown)}; choose from {list(TEXT_FIELDS)}"
            )
        if "title" not in names:
            raise ValueError("EMBED_TEXT_FIELDS must include title")
        return value

    def text_spec(self) -> EmbeddingTextSpec:
        names = {name.strip() for name in self.embed_text_fields.split(",") if name.strip()}
        return EmbeddingTextSpec(
            fields=frozenset(cast(TextField, name) for name in names),
            instruction_steps=self.embed_instruction_steps,
            instruction_chars=self.embed_instruction_chars,
        )
