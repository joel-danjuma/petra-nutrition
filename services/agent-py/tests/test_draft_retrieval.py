"""Drafting retrieval-eval queries, with a scripted model and an in-memory recipe table."""

import json
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from petra_agent import cli
from petra_agent.evals.draft_retrieval import (
    ALLERGIES,
    DIETS,
    SeedRecipe,
    SeedRecipeSource,
    draft_queries,
    manifest_path,
    write_review,
)
from petra_agent.evals.retrieval_dataset import QUERY_TYPES, load_cases
from petra_agent.ports import (
    ChatMessage,
    ChatModel,
    Completion,
    ModelProvider,
    ModelRole,
    ProviderUnavailable,
)
from petra_agent.settings import Settings

RECIPES = [
    SeedRecipe("r1", "Leek and potato soup", None, (), ("leeks", "potatoes", "butter", "stock")),
    SeedRecipe("r2", "Chickpea curry", "Indian", ("vegan",), ("chickpeas", "coconut", "cumin")),
    SeedRecipe("r3", "Lemon drizzle cake", "British", (), ("flour", "sugar", "butter", "lemons")),
    SeedRecipe("r4", "Prawn noodles", "Thai", (), ("prawns", "rice noodles", "lime", "chilli")),
]  # fmt: skip


class Recipes(SeedRecipeSource):
    def __init__(self, recipes: Sequence[SeedRecipe] = RECIPES) -> None:
        self.recipes = list(recipes)

    async def public_recipes(self) -> list[SeedRecipe]:
        return self.recipes


Brief = dict[str, Any]


def well_behaved(brief: Brief, attempt: int, number: int) -> str:
    """A query of the asked type, new every call."""
    kind = brief["query_type"]
    if kind == "pantry":
        query = f"what can I make with {brief['cook']['pantry'][0]} tonight {number}"
    elif kind == "lexical":
        query = f"{brief['recipe']['title'].lower()} {number}"
    else:
        query = f"something cosy for a cold evening number {number}"
    return json.dumps({"query": query})


class Drafter(ChatModel, ModelProvider):
    """Answers from the brief it is sent, so each reply can fit (or fail) its plan."""

    def __init__(self, write: Callable[[Brief, int, int], str] = well_behaved) -> None:
        self._write = write
        self.calls: list[list[ChatMessage]] = []
        self.asked: list[tuple[ModelRole, str | None]] = []

    def model_for(self, role: ModelRole, *, model: str | None = None) -> ChatModel:
        self.asked.append((role, model))
        return self

    @property
    def role(self) -> ModelRole:
        return "eval_draft"

    @property
    def model_id(self) -> str:
        return "fake-drafter"

    async def complete(self, messages: Sequence[ChatMessage]) -> Completion:
        self.calls.append(list(messages))
        brief = json.loads(messages[-1].content.split("\n\nYour last query")[0])
        attempt = sum("Your last query" in m.content for m in messages)
        return Completion(self._write(brief, attempt, len(self.calls)), self.model_id)

    async def stream(
        self, messages: Sequence[ChatMessage], on_delta: Callable[[str], None]
    ) -> Completion:
        raise AssertionError("drafting never streams")


def briefs(drafter: Drafter) -> list[Brief]:
    return [json.loads(c[-1].content.split("\n\nYour last query")[0]) for c in drafter.calls]


# ---------------------------------------------------------------- what is drafted


async def test_drafts_split_evenly_and_are_never_marked_relevant() -> None:
    drafter = Drafter()

    cases, report = await draft_queries(Recipes(), drafter, count=150, seed=7)

    assert report.complete and report.drafted == 150 and report.recipes == 4
    assert report.by_type(cases) == {t: 50 for t in QUERY_TYPES}
    assert [c.id for c in cases[:3]] == ["ret-0001", "ret-0002", "ret-0003"]
    assert all(c.relevant_recipe_ids == [] and c.graded_relevance == {} for c in cases)
    assert drafter.asked == [("eval_draft", None)]


async def test_profiles_are_random_but_drawn_from_the_vocabulary() -> None:
    cases, _ = await draft_queries(Recipes(), Drafter(), count=150, seed=1)

    assert all(set(c.allergies) <= set(ALLERGIES) for c in cases)
    assert all(c.diet is None or c.diet in DIETS for c in cases)
    assert all(c.pantry for c in cases if c.query_type == "pantry")
    # Varied: some cooks declare nothing, some declare allergies, some a diet.
    assert {bool(c.allergies) for c in cases} == {True, False}
    assert {c.diet is None for c in cases} == {True, False}
    assert len({tuple(c.pantry) for c in cases}) > 100


async def test_a_pantry_query_is_planned_around_the_recipe_it_is_written_from() -> None:
    drafter = Drafter()

    await draft_queries(Recipes(), drafter, count=30, seed=2)

    for brief in briefs(drafter):
        if brief["query_type"] == "pantry":
            have = {p.lower() for p in brief["cook"]["pantry"]}
            assert have & {i.lower() for i in brief["recipe"]["ingredients"]}


async def test_the_same_seed_asks_for_the_same_things() -> None:
    first, second, other = Drafter(), Drafter(), Drafter()

    await draft_queries(Recipes(), first, count=12, seed=3)
    await draft_queries(Recipes(), second, count=12, seed=3)
    await draft_queries(Recipes(), other, count=12, seed=4)

    assert briefs(first) == briefs(second)
    assert briefs(first) != briefs(other)


async def test_the_prompt_never_asks_for_relevance_and_keeps_the_profile_out_of_the_query() -> None:
    drafter = Drafter()

    await draft_queries(Recipes(), drafter, count=3, seed=0)

    system = drafter.calls[0][0].content
    assert "Do not mention the cook's allergies or diet" in system
    assert "relevan" not in system.lower()


# ---------------------------------------------------------------- what is refused


@pytest.mark.parametrize(
    ("bad", "reason"),
    [
        ("Sure! Here is a query: soup", "not_json"),
        (json.dumps({"q": "soup"}), "not_json"),
        (json.dumps({"query": "x"}), "empty"),
        (json.dumps({"query": "word " * 40}), "too_long"),
    ],
)
async def test_a_malformed_reply_is_redrafted_with_the_reason(bad: str, reason: str) -> None:
    def first_bad(brief: Brief, attempt: int, number: int) -> str:
        return bad if attempt == 0 else well_behaved(brief, attempt, number)

    drafter = Drafter(first_bad)

    cases, report = await draft_queries(Recipes(), drafter, count=1, seed=0)

    assert len(cases) == 1 and report.rejected == {reason: 1}
    assert "Your last query was rejected" in drafter.calls[1][-1].content


async def test_a_semantic_query_may_not_name_the_dish() -> None:
    def names_it(brief: Brief, attempt: int, number: int) -> str:
        if brief["query_type"] == "semantic" and attempt == 0:
            title_word = brief["recipe"]["title"].split()[-1]
            return json.dumps({"query": f"a really good {title_word}"})
        return well_behaved(brief, attempt, number)

    cases, report = await draft_queries(Recipes(), Drafter(names_it), count=9, seed=0)

    assert report.rejected == {"names_dish": 3}
    assert len(cases) == 9


async def test_a_lexical_query_must_name_the_dish_or_an_ingredient() -> None:
    def vague(brief: Brief, attempt: int, number: int) -> str:
        if brief["query_type"] == "lexical" and attempt == 0:
            return json.dumps({"query": f"dinner idea {number}"})
        return well_behaved(brief, attempt, number)

    _, report = await draft_queries(Recipes(), Drafter(vague), count=9, seed=0)

    assert report.rejected == {"off_topic": 3}


async def test_a_repeated_query_is_redrafted() -> None:
    def repeats(brief: Brief, attempt: int, number: int) -> str:
        if brief["query_type"] == "semantic" and attempt == 0:
            return json.dumps({"query": "Cosy  dinner!"})
        return well_behaved(brief, attempt, number)

    cases, report = await draft_queries(Recipes(), Drafter(repeats), count=9, seed=0)

    # The first "cosy dinner" is new; the next two repeat it, ignoring case and punctuation.
    assert report.rejected == {"duplicate": 2}
    assert len({c.query for c in cases}) == 9


async def test_when_the_model_stops_the_drafts_so_far_are_kept() -> None:
    def gives_out(brief: Brief, attempt: int, number: int) -> str:
        if number > 4:
            raise ProviderUnavailable("AI service is currently unavailable")
        return well_behaved(brief, attempt, number)

    cases, report = await draft_queries(Recipes(), Drafter(gives_out), count=10, seed=0)

    assert (len(cases), report.complete) == (4, False)


async def test_a_model_that_never_complies_ends_the_run() -> None:
    _, report = await draft_queries(
        Recipes(), Drafter(lambda *_: "no"), count=3, seed=0, max_attempts=2
    )

    assert (report.drafted, report.complete) == (0, False)
    assert report.model_calls == 20


async def test_no_public_recipes_is_an_error() -> None:
    with pytest.raises(ValueError, match="no public recipes"):
        await draft_queries(Recipes([]), Drafter(), count=3)


# ---------------------------------------------------------------- the review file


async def test_the_review_file_is_valid_jsonl_and_names_no_recipe(tmp_path: Path) -> None:
    cases, report = await draft_queries(Recipes(), Drafter(), count=30, seed=0)
    review = tmp_path / "review" / "drafts.jsonl"

    write_review(review, cases, report, model="fake-drafter", seed=0)

    assert load_cases(review) == cases
    meta = json.loads(manifest_path(review).read_text())
    assert (meta["drafted"], meta["complete"], meta["seed"]) == (30, True, 0)
    # The recipe each query was written from is not recorded: it would steer labelling.
    written = review.read_text() + manifest_path(review).read_text()
    assert not any(f'"{r.id}"' in written for r in RECIPES)


# ---------------------------------------------------------------- the command


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> pytest.MonkeyPatch:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATABASE_URL", "postgresql://agent:s3cret@db/petra")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")
    monkeypatch.setenv("NODE_ENV", "test")
    return monkeypatch


def opener(drafter: Drafter) -> cli.DraftingOpener:
    @asynccontextmanager
    async def open_drafting(_: Settings) -> AsyncIterator[tuple[SeedRecipeSource, ModelProvider]]:
        yield Recipes(), drafter

    return open_drafting


def test_the_command_writes_the_review_file_and_its_manifest(env: pytest.MonkeyPatch) -> None:
    drafter = Drafter()

    status = cli.main(["draft-retrieval-queries", "--count", "6"], open_drafting=opener(drafter))

    review = cli.DEFAULT_REVIEW
    assert status == 0
    assert len(load_cases(review)) == 6
    assert manifest_path(review).exists()
    assert drafter.asked == [("eval_draft", "openai/gpt-oss-20b")]


def test_the_command_will_not_overwrite_a_review_file(env: pytest.MonkeyPatch) -> None:
    cli.DEFAULT_REVIEW.parent.mkdir(parents=True)
    cli.DEFAULT_REVIEW.write_text("labels in progress\n")
    drafter = Drafter()

    status = cli.main(["draft-retrieval-queries"], open_drafting=opener(drafter))

    assert status == 2 and drafter.calls == []
    assert cli.DEFAULT_REVIEW.read_text() == "labels in progress\n"
    assert (
        cli.main(
            ["draft-retrieval-queries", "--count", "3", "--force"], open_drafting=opener(drafter)
        )
        == 0
    )


def test_a_partial_run_writes_what_it_has_and_exits_1(env: pytest.MonkeyPatch) -> None:
    def gives_out(brief: Brief, attempt: int, number: int) -> str:
        if number > 2:
            raise ProviderUnavailable("AI service is currently unavailable")
        return well_behaved(brief, attempt, number)

    status = cli.main(
        ["draft-retrieval-queries", "--count", "6", "--model", "m"],
        open_drafting=opener(Drafter(gives_out)),
    )

    assert status == 1
    assert len(load_cases(cli.DEFAULT_REVIEW)) == 2
    assert json.loads(manifest_path(cli.DEFAULT_REVIEW).read_text())["complete"] is False


def test_missing_configuration_exits_2_without_echoing_secrets(
    env: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env.delenv("OPENROUTER_API_KEY")

    assert cli.main(["draft-retrieval-queries"], open_drafting=opener(Drafter())) == 2
    assert "s3cret" not in capsys.readouterr().err
