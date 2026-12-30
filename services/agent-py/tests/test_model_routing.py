"""config/model_routing.toml: the spec's table, and what a bad edit does."""

from pathlib import Path
from typing import get_args

import pytest
from pydantic import ValidationError

from petra_agent.model_routing import ROUTING, load_routing
from petra_agent.ports import ModelRole

# docs/agent-spec.md section 7: tier, temperature, tokens, reasoning, JSON. Row for
# row, except that compose has 5000 tokens, not 3000 (the reason is in the file).
SPEC_TABLE = {
    "router": ("fast", 0.0, 400, "low", True),
    "compose": ("smart", 0.4, 5000, "medium", True),
    "nutrition": ("fast", 0.0, 600, "low", True),
    "respond": ("fast", 0.7, 3000, "low", False),
    "enrich": ("fast", 0.3, 2000, "low", True),
}


@pytest.mark.parametrize(("role", "row"), SPEC_TABLE.items())
def test_the_packaged_routes_match_the_spec(role: ModelRole, row: tuple[object, ...]) -> None:
    route = ROUTING.route(role)

    assert (
        route.tier,
        route.temperature,
        route.max_tokens,
        route.reasoning_effort,
        route.json_mode,
    ) == row


def test_only_the_smart_roles_fall_back_and_every_role_has_a_route() -> None:
    assert {r for r in get_args(ModelRole) if ROUTING.route(r).fallback_tier} == {
        "compose",
        "meal_plan",
    }
    assert ROUTING.route("compose").fallback_tier == "fast"
    assert ROUTING.top_p == 0.9
    assert set(ROUTING.roles) == set(get_args(ModelRole))


VALID = """
top_p = 0.9
{roles}
"""


DEFAULT_ROUTE = 'tier = "fast"\ntemperature = 0.1\nmax_tokens = 10\nreasoning_effort = "low"\n'


def route_with(**fields: str) -> str:
    """The default route's lines, with ``fields`` replacing or adding lines."""
    lines = dict(line.split(" = ", 1) for line in (DEFAULT_ROUTE + "json = false").splitlines())
    lines.update(fields)
    return "\n".join(f"{k} = {v}" for k, v in lines.items())


def roles_toml(**overrides: str) -> str:
    blocks = []
    for role in get_args(ModelRole):
        body = overrides.get(role, route_with())
        if body:
            blocks.append(f"[roles.{role}]\n{body}\n")
    return VALID.format(roles="\n".join(blocks))


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"respond": ""}, "no route for roles"),
        ({"respond": route_with(tier='"slow"')}, "tier"),
        ({"respond": route_with(temperature="3")}, "temperature"),
        ({"respond": route_with(fallback_tier='"fast"')}, "must differ"),
        ({"respond": route_with(seed="1")}, "seed"),
    ],
)
def test_a_bad_edit_fails_to_load(tmp_path: Path, overrides: dict[str, str], message: str) -> None:
    path = tmp_path / "routing.toml"
    path.write_text(roles_toml(**overrides))

    with pytest.raises(ValidationError, match=message):
        load_routing(path)


def test_a_good_file_loads(tmp_path: Path) -> None:
    path = tmp_path / "routing.toml"
    path.write_text(roles_toml())

    assert load_routing(path).route("router").max_tokens == 10
