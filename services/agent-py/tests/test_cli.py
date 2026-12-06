"""``petra-agent index``: arguments, configuration and exit codes, over the fakes."""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest

from fakes import FakeEmbedder, FakeRecipeStore, StoredRecipe, ingredients
from petra_agent.cli import main
from petra_agent.ports import Embedder, EmbeddingIndex
from petra_agent.settings import IndexSettings

URL = "postgresql://agent@localhost/petra"


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    monkeypatch.setenv("AGENT_DATABASE_URL", URL)
    # The repo's .env must not leak into these tests either.
    monkeypatch.chdir("/")
    return monkeypatch


class Harness:
    def __init__(self, store: FakeRecipeStore) -> None:
        self.store = store
        self.embedder = FakeEmbedder()
        self.settings: list[IndexSettings] = []

    @asynccontextmanager
    async def open_index(self, settings: IndexSettings) -> AsyncIterator[EmbeddingIndex]:
        self.settings.append(settings)
        yield self.store

    def make_embedder(self, settings: IndexSettings) -> Embedder:
        return self.embedder

    def run(self, *argv: str) -> int:
        return main(["index", *argv], open_index=self.open_index, make_embedder=self.make_embedder)


def store(n: int) -> FakeRecipeStore:
    return FakeRecipeStore(
        [StoredRecipe(f"r{i}", f"Dish {i}", ingredients("rice", "peas")) for i in range(n)]
    )


def last_report(capsys: pytest.CaptureFixture[str]) -> dict[str, object]:
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line]
    report: dict[str, object] = lines[-1]
    return report


def test_index_twice_second_run_does_zero_work(
    env: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    harness = Harness(store(5))

    assert harness.run("--batch-size", "2") == 0
    first = last_report(capsys)
    assert (first["event"], first["embedded"], first["written"]) == ("index complete", 5, 5)

    harness.embedder.calls.clear()
    harness.store.upserts.clear()

    assert harness.run("--batch-size", "2") == 0
    second = last_report(capsys)
    assert (second["scanned"], second["to_embed"], second["embedded"]) == (5, 0, 0)
    assert harness.embedder.calls == []
    assert harness.store.upserts == []


def test_dry_run_reports_what_is_pending_and_writes_nothing(
    env: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    harness = Harness(store(3))

    assert harness.run("--dry-run") == 0

    report = last_report(capsys)
    assert (report["event"], report["to_embed"], report["embedded"]) == (
        "index dry run complete",
        3,
        0,
    )
    assert harness.store.upserts == []


def test_the_text_spec_comes_from_the_environment(env: pytest.MonkeyPatch) -> None:
    env.setenv("EMBED_TEXT_FIELDS", "ingredients, title,cuisine")
    env.setenv("EMBED_INSTRUCTION_STEPS", "0")
    harness = Harness(store(1))

    assert harness.run() == 0

    spec = harness.settings[0].text_spec()
    assert spec.fields == {"title", "ingredients", "cuisine"}
    assert spec.instruction_steps == 0


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("EMBED_TEXT_FIELDS", "title,rating"),
        ("EMBED_TEXT_FIELDS", "ingredients"),
        ("EMBED_INSTRUCTION_CHARS", "-1"),
        ("AGENT_DATABASE_URL", "mysql://agent:s3cret@db/petra"),
    ],
)
def test_bad_configuration_exits_2_without_echoing_secrets(
    env: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], name: str, value: str
) -> None:
    env.setenv(name, value)

    assert Harness(store(1)).run() == 2
    assert "s3cret" not in capsys.readouterr().err


def test_a_missing_database_url_exits_2(env: pytest.MonkeyPatch) -> None:
    env.delenv("AGENT_DATABASE_URL")

    assert Harness(store(1)).run() == 2


def test_a_failed_run_exits_1(env: pytest.MonkeyPatch) -> None:
    harness = Harness(store(2))
    harness.store.fail.add("upsert")

    assert harness.run() == 1


@pytest.mark.parametrize(
    "argv", [["index", "--batch-size", "0"], ["index", "--page-size", "x"], [], ["reindex"]]
)
def test_bad_arguments_exit_2(env: pytest.MonkeyPatch, argv: list[str]) -> None:
    with pytest.raises(SystemExit) as exited:
        main(argv)

    assert exited.value.code == 2
