"""``petra-agent serve``: configuration is checked before a port is bound."""

import pytest
from fastapi import FastAPI

from fakes import FakeEmbedder
from petra_agent.cli import main
from petra_agent.ports import Embedder
from petra_agent.settings import Settings


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    # The repo's .env must not leak into these tests.
    monkeypatch.chdir("/")
    for name in ("AGENT_PORT", "PORT", "NODE_ENV", "INTERNAL_API_KEY", "DATABASE_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AGENT_DATABASE_URL", "postgresql://agent:s3cret@localhost/petra")
    monkeypatch.setenv("OPENROUTER_API_KEY", "gsk-s3cret")
    return monkeypatch


class Server:
    def __init__(self) -> None:
        self.calls: list[tuple[FastAPI, str, int]] = []

    def __call__(self, app: FastAPI, host: str, port: int) -> None:
        self.calls.append((app, host, port))


class Embedders:
    def __init__(self) -> None:
        self.settings: list[Settings] = []

    def __call__(self, settings: Settings) -> Embedder:
        self.settings.append(settings)
        return FakeEmbedder()


def run(*argv: str, server: Server, embedders: Embedders | None = None) -> int:
    return main(["serve", *argv], run_server=server, make_serve_embedder=embedders or Embedders())


def test_serves_the_app_on_loopback_and_the_configured_port(env: pytest.MonkeyPatch) -> None:
    env.setenv("AGENT_PORT", "4100")
    server = Server()

    assert run(server=server) == 0

    [(app, host, port)] = server.calls
    assert isinstance(app, FastAPI)
    assert (host, port) == ("127.0.0.1", 4100)


def test_the_app_gets_an_embedder_from_the_model_cache(env: pytest.MonkeyPatch) -> None:
    # Without one, semantic retrieval never switches on, however full the index.
    env.setenv("TRANSFORMERS_CACHE", "/models")
    embedders = Embedders()

    run(server=Server(), embedders=embedders)

    [settings] = embedders.settings
    assert settings.transformers_cache == "/models"


def test_the_port_defaults_to_3002(env: pytest.MonkeyPatch) -> None:
    server = Server()

    run(server=server)

    assert server.calls[0][2] == 3002


def test_flags_override_host_and_port(env: pytest.MonkeyPatch) -> None:
    env.setenv("AGENT_PORT", "4100")
    server = Server()

    run("--host", "0.0.0.0", "--port", "5000", server=server)

    assert server.calls[0][1:] == ("0.0.0.0", 5000)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("OPENROUTER_API_KEY", None),
        ("AGENT_DATABASE_URL", "mysql://agent:s3cret@db/petra"),
        # Outside development and test, /v1 must not run unauthenticated.
        ("NODE_ENV", "production"),
    ],
)
def test_bad_configuration_exits_2_before_binding(
    env: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    name: str,
    value: str | None,
) -> None:
    if value is None:
        env.delenv(name)
    else:
        env.setenv(name, value)
    server = Server()

    assert run(server=server) == 2
    assert server.calls == []
    assert "s3cret" not in capsys.readouterr().err


def test_a_bad_port_exits_2(env: pytest.MonkeyPatch) -> None:
    with pytest.raises(SystemExit) as exited:
        run("--port", "0", server=Server())

    assert exited.value.code == 2
