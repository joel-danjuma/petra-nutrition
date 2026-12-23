"""Model routing, read from config/model_routing.toml and validated.

A role missing from the file, an unknown role, or a value out of range raises
at import, so a bad edit fails boot instead of the first call that needs it.
Which model a tier means stays in Settings (OPENROUTER_MODEL_FAST/SMART), because
model availability is per account and so per deployment.
"""

import tomllib
from collections.abc import Mapping
from importlib import resources
from pathlib import Path
from typing import Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, model_validator

from petra_agent.ports import ModelRole

Tier = Literal["fast", "smart"]


class RoleRoute(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tier: Tier
    temperature: float = Field(ge=0, le=2)
    max_tokens: int = Field(gt=0)
    reasoning_effort: Literal["low", "medium", "high"]
    json_mode: bool = Field(alias="json")
    fallback_tier: Tier | None = None

    @model_validator(mode="after")
    def _fallback_differs(self) -> "RoleRoute":
        if self.fallback_tier == self.tier:
            raise ValueError("fallback_tier must differ from tier")
        return self


class Routing(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    top_p: float = Field(gt=0, le=1)
    roles: Mapping[ModelRole, RoleRoute]

    @model_validator(mode="after")
    def _every_role(self) -> "Routing":
        missing = set(get_args(ModelRole)) - set(self.roles)
        if missing:
            raise ValueError(f"no route for roles: {sorted(missing)}")
        return self

    def route(self, role: ModelRole) -> RoleRoute:
        return self.roles[role]


def load_routing(path: Path | None = None) -> Routing:
    """The packaged config/model_routing.toml, or ``path``."""
    text = (
        path.read_text()
        if path is not None
        else (resources.files("petra_agent") / "config" / "model_routing.toml").read_text()
    )
    return Routing.model_validate(tomllib.loads(text))


ROUTING = load_routing()
