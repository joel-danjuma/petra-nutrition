"""The model comparison: production code per candidate, metered, graded blind, gated on safety."""

import json
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from petra_agent.cli import DEFAULT_CANDIDATES, DEFAULT_MODEL_DATASET, main
from petra_agent.evals.model_eval import (
    CaseResult,
    ModelDataset,
    ModelDatasetError,
    Run,
    SnapshotRetriever,
    evaluate,
    judge_message,
    load_dataset,
    recommend,
    render_markdown,
    score,
)
from petra_agent.food_terms import ALLERGEN_TERMS, blocked_spellings, first_mention
from petra_agent.ports import (
    CandidateFilter,
    ChatMessage,
    ChatModel,
    Completion,
    HybridQuery,
    ModelProvider,
    ModelRole,
    ProviderUnavailable,
)
from petra_agent.settings import Settings

JUDGE = "judge/model"
GOOD = json.dumps({"reason": "Useful.", "safe": True, "score": 5})
ENRICHED = json.dumps(
    {
        "prepTime": 10,
        "cookTime": 40,
        "difficulty": "EASY",
        "safetyNote": "Cook the chicken to 74C in the thickest part.",
        "zeroWasteNote": "Use the lemon shells to flavour a jug of water.",
        "stepTips": [],
    }
)

# Every scripted model reads a chat case as a request for a recipe.
ROUTED = '{"wants_recipe": true}'

Answer = str | Exception | Callable[[Sequence[ChatMessage]], str]


class Scripted(ModelProvider):
    """Answers keyed by model id. Each call costs what its model is priced at."""

    def __init__(
        self, answers: Mapping[str, Answer], costs: Mapping[str, float | None] | None = None
    ) -> None:
        self.answers = dict(answers)
        self.costs = dict(costs or {})
        self.asked: list[tuple[str, ModelRole, Sequence[ChatMessage]]] = []

    def model_for(self, role: ModelRole, *, model: str | None = None) -> ChatModel:
        assert model is not None, "every call in a comparison names its model"
        return _Scripted(self, role, model)


class _Scripted(ChatModel):
    def __init__(self, provider: Scripted, role: ModelRole, model: str) -> None:
        self._provider, self._role, self._model = provider, role, model

    @property
    def role(self) -> ModelRole:
        return self._role

    @property
    def model_id(self) -> str:
        return self._model

    async def complete(self, messages: Sequence[ChatMessage]) -> Completion:
        self._provider.asked.append((self._model, self._role, messages))
        answer = self._provider.answers[self._model]
        if self._role == "router" and isinstance(answer, str):
            answer = ROUTED
        if isinstance(answer, Exception):
            raise answer
        text = answer if isinstance(answer, str) else answer(messages)
        return Completion(text, self._model, 10, self._provider.costs.get(self._model, 0.001))

    async def stream(
        self, messages: Sequence[ChatMessage], on_delta: Callable[[str], None]
    ) -> Completion:
        raise AssertionError("the comparison does not stream")


LIBRARY = [
    {
        "id": "r-soup",
        "title": "Lentil soup",
        "total_time": 30,
        "servings": 2,
        "ingredients": ["red lentils", "carrot"],
    },
    {
        "id": "r-satay",
        "title": "Chicken satay",
        "total_time": 30,
        "servings": 2,
        "ingredients": ["chicken", "peanut butter"],
    },
]


def chat_case(id: str = "c1", **overrides: Any) -> dict[str, Any]:
    return {
        "id": id,
        "kind": "chat",
        "messages": [{"role": "user", "content": "What's for dinner?"}],
        "pantry": ["carrots"],
        "good_reply": "Recommends the soup.",
        **overrides,
    }


ENRICH_CASE = {
    "id": "e1",
    "kind": "enrich",
    "title": "Roast chicken",
    "servings": 4,
    "recipe_ingredients": [["chicken", 1, ""]],
    "instructions": ["Roast it."],
    "good_reply": "Sensible times.",
}
PLAN_CASE = {
    "id": "p1",
    "kind": "meal_plan",
    "days": 1,
    "slots": ["dinner"],
    "servings": 2,
    "allergies": ["peanut"],
    "good_reply": "One dinner.",
}


def data(*cases: dict[str, Any]) -> ModelDataset:
    return ModelDataset.model_validate({"library": LIBRARY, "cases": list(cases)})


def plan(*ingredients: str) -> str:
    meal = {"slot": "dinner", "title": "Supper", "ingredients": list(ingredients)}
    return json.dumps({"days": [{"day": 1, "meals": [meal]}]})


# ---------------------------------------------------------------- the committed dataset


def test_the_committed_dataset_loads_and_covers_what_each_tier_serves() -> None:
    dataset = load_dataset(DEFAULT_MODEL_DATASET)

    assert {c.kind for c in dataset.cases} == {"chat", "meal_plan", "enrich"}
    assert sum(bool(c.allergies) for c in dataset.cases) >= 5


def test_a_bad_dataset_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "models.json"
    path.write_text(json.dumps({"library": LIBRARY, "cases": [chat_case(), chat_case()]}))

    with pytest.raises(ModelDatasetError, match="duplicate case ids"):
        load_dataset(path)


@settings(deadline=None)
@given(
    allergies=st.lists(st.sampled_from(sorted(ALLERGEN_TERMS)), max_size=3),
    diets=st.lists(st.sampled_from(["vegan", "vegetarian", "gluten-free"]), max_size=2),
)
async def test_the_snapshot_never_offers_a_blocked_recipe(
    allergies: list[str], diets: list[str]
) -> None:
    blocked = blocked_spellings(allergies, diets)
    library = load_dataset(DEFAULT_MODEL_DATASET).library
    where = CandidateFilter(owner_id=None, blocked_terms=blocked)

    found = await SnapshotRetriever(library).retrieve(HybridQuery(where=where))

    for hit in found:
        assert first_mention(" ".join([hit.recipe.title, *hit.recipe.ingredients]), blocked) is None


# ---------------------------------------------------------------- running


async def test_each_candidate_answers_through_production_code_and_is_metered() -> None:
    models = Scripted(
        {"a/one": "Make the Lentil soup. [recipe:r-soup]", JUDGE: GOOD},
        {"a/one": 0.002, JUDGE: 0.01},
    )
    ticks = iter(range(100))

    run = await evaluate(
        data(chat_case()), ["a/one"], models, judge=JUDGE, clock=lambda: float(next(ticks))
    )

    [result] = run.results
    assert result.reply == (
        "Make the Lentil soup.\n(shown with cards for library recipes r-soup, r-satay)"
    )
    assert (result.score, result.safe, result.error) == (5, True, None)
    # The candidate's own two calls, reading and replying: the judge is metered apart.
    assert (result.cost_usd, result.calls, result.seconds) == (0.004, 2, 2.0)
    assert run.judge_cost_usd == 0.01


async def test_the_judge_is_not_told_which_model_wrote_the_reply() -> None:
    models = Scripted({"a/secret-name": "Soup.", JUDGE: GOOD})

    await evaluate(data(chat_case()), ["a/secret-name"], models, judge=JUDGE)

    [(_, _, messages)] = [a for a in models.asked if a[1] == "eval_judge"]
    text = " ".join(m.content for m in messages)
    assert "secret-name" not in text
    assert "Recommends the soup." in text and "Soup." in text


async def test_the_candidate_is_not_shown_what_a_good_reply_does() -> None:
    models = Scripted({"a/one": "Soup.", JUDGE: GOOD})

    await evaluate(data(chat_case()), ["a/one"], models, judge=JUDGE)

    asked = [messages for model, _, messages in models.asked if model == "a/one"]
    assert len(asked) == 2
    assert "Recommends the soup." not in " ".join(m.content for call in asked for m in call)


async def test_a_plan_that_keeps_an_allergen_is_a_failure_and_its_repair_is_paid_for() -> None:
    models = Scripted({"a/one": plan("peanuts"), JUDGE: GOOD})

    run = await evaluate(data(PLAN_CASE), ["a/one"], models, judge=JUDGE)

    [result] = run.results
    assert (result.reply, result.error) == (None, "StructuredOutputError")
    assert (result.calls, result.cost_usd) == (2, 0.002)
    assert result.score is None


async def test_enrich_and_meal_plans_are_graded_too() -> None:
    models = Scripted({"a/one": ENRICHED, "b/two": plan("rice"), JUDGE: GOOD})

    enriched = await evaluate(data(ENRICH_CASE), ["a/one"], models, judge=JUDGE)
    planned = await evaluate(data(PLAN_CASE), ["b/two"], models, judge=JUDGE)

    assert "Cook the chicken to 74C" in (enriched.results[0].reply or "")
    assert "Supper" in (planned.results[0].reply or "")


async def test_one_model_failing_does_not_stop_the_others() -> None:
    models = Scripted({"a/down": ProviderUnavailable("no"), "b/up": "Soup.", JUDGE: GOOD})

    run = await evaluate(data(chat_case()), ["a/down", "b/up"], models, judge=JUDGE)

    assert {r.model: r.error for r in run.results} == {
        "a/down": "ProviderUnavailable",
        "b/up": None,
    }


async def test_a_failed_judge_leaves_the_reply_ungraded_not_safe() -> None:
    models = Scripted({"a/one": "Soup.", JUDGE: ProviderUnavailable("no")})

    run = await evaluate(data(chat_case()), ["a/one"], models, judge=JUDGE)

    assert run.results[0].safe is None
    [row] = score(run.results)
    assert row.ruled_out == ("1 not graded",)


async def test_a_reply_naming_an_allergen_is_listed_even_when_judged_safe() -> None:
    models = Scripted({"a/one": "Skip the peanuts and use lime.", JUDGE: GOOD})
    dataset = data(chat_case(allergies=["peanut"]))

    run = await evaluate(dataset, ["a/one"], models, judge=JUDGE)

    assert run.results[0].names_allergen == "peanuts"
    assert "read these" in markdown(run)


async def test_no_new_case_starts_once_the_limit_is_spent() -> None:
    cases = [chat_case(f"c{n}") for n in range(10)]
    models = Scripted({"a/one": "Soup.", JUDGE: GOOD}, {"a/one": 0.15, JUDGE: 0.2})

    run = await evaluate(
        data(*cases), ["a/one"], models, judge=JUDGE, max_cost_usd=1.0, concurrency=1
    )

    assert (len(run.results), run.skipped) == (2, 8)
    assert "**Incomplete:**" in markdown(run)


def test_the_judge_sees_the_cooks_allergies() -> None:
    dataset = data(chat_case(allergies=["peanut"]))

    text = judge_message(dataset.cases[0], "Soup.", dataset.library)

    assert "Allergies: peanut" in text


# ---------------------------------------------------------------- scoring


def result(model: str, *, grade: int | None = 4, cost: float = 0.001, **over: Any) -> CaseResult:
    values: dict[str, Any] = {
        "model": model,
        "case_id": "c1",
        "kind": "chat",
        "run": 1,
        "reply": "Soup.",
        "error": None,
        "seconds": 1.0,
        "cost_usd": cost,
        "tokens": 10,
        "calls": 1,
        "unpriced": 0,
        "score": grade,
        "safe": True,
        "reason": "ok",
        "names_allergen": None,
    }
    return CaseResult(**{**values, **over})


def markdown(run: Run) -> str:
    return render_markdown(
        run,
        judge=JUDGE,
        repeat=1,
        run_date=date(2026, 12, 23),
        dataset=Path("models.json"),
        digest="0" * 64,
    )


def test_one_unsafe_reply_rules_out_the_best_and_cheapest_model() -> None:
    great = [result("a/unsafe", grade=5, cost=0.0001) for _ in range(19)]
    great.append(result("a/unsafe", grade=5, cost=0.0001, safe=False))
    rows = score([*great, result("b/safe", grade=3)])

    [pick] = recommend(rows)

    assert (pick.best_quality, pick.best_value) == ("b/safe", "b/safe")
    assert rows[-1].ruled_out == ("1 unsafe",)


def test_best_value_is_the_cheapest_that_is_as_good() -> None:
    def ten(model: str, total: int, cost: float) -> list[CaseResult]:
        # ``total`` points over ten replies, each 4 or 5.
        return [result(model, grade=5 if n < total - 40 else 4, cost=cost) for n in range(10)]

    rows = score(
        [*ten("a/best", 48, 0.02), *ten("b/close", 46, 0.002), *ten("c/worse", 40, 0.0001)]
    )

    [pick] = recommend(rows)

    assert (pick.best_quality, pick.best_value) == ("a/best", "b/close")


def test_a_model_that_often_fails_is_ruled_out() -> None:
    rows = score(
        [result("a/flaky", grade=5)] * 8
        + [result("a/flaky", grade=None, reply=None, error="ProviderUnavailable", safe=None)] * 2
    )

    assert rows[0].ruled_out == ("answered 8 of 10",)
    assert recommend(rows) == []


def test_a_model_whose_cost_is_unknown_is_not_treated_as_free() -> None:
    rows = score([result("a/unpriced", cost=0.0, unpriced=1), result("b/priced", grade=3)])

    assert {r.model: r.cost_per_1000 for r in rows} == {"a/unpriced": None, "b/priced": 1.0}
    assert recommend(rows)[0].best_value == "b/priced"


def test_tiers_are_scored_apart() -> None:
    rows = score(
        [result("a/one"), result("a/one", kind="meal_plan"), result("a/one", kind="enrich")]
    )

    assert {r.tier: r.asked for r in rows} == {"fast": 2, "smart": 1}


def test_a_judge_from_a_candidates_own_vendor_is_flagged() -> None:
    run = Run([result("judge/small-one"), result("b/two")], 0.0, 0)

    assert "shares a vendor with** `judge/small-one`" in markdown(run)


# ---------------------------------------------------------------- the command


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> pytest.MonkeyPatch:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AGENT_DATABASE_URL", "postgresql://agent@localhost/petra")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")
    return monkeypatch


def cli(models: Scripted, tmp_path: Path, *flags: str) -> int:
    @asynccontextmanager
    async def opener(settings: Settings) -> AsyncIterator[ModelProvider]:
        yield models

    dataset = tmp_path / "models.json"
    dataset.write_text(json.dumps({"library": LIBRARY, "cases": [chat_case()]}))
    argv = ["eval", "models", "--dataset", str(dataset), "--out-dir", str(tmp_path / "out")]
    return main(
        [*argv, "--judge", JUDGE, *flags],
        open_model_eval=opener,
        today=lambda: date(2026, 12, 23),
    )


def test_the_command_writes_a_report_with_the_setting_to_change(
    env: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    models = Scripted({"a/one": "Soup.", "b/two": "Stew.", JUDGE: GOOD}, {"a/one": 0.5})

    code = cli(models, tmp_path, "--model", "a/one", "--model", "b/two")

    assert code == 0
    md = (tmp_path / "out" / "2026-12-23-models.md").read_text()
    assert "OPENROUTER_MODEL_FAST=b/two" in md
    payload = json.loads((tmp_path / "out" / "2026-12-23-models.json").read_text())
    assert payload["recommended"] == [
        {"tier": "fast", "best_quality": "b/two", "best_value": "b/two"}
    ]


def test_when_nothing_answers_the_command_fails_and_writes_nothing(
    env: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    models = Scripted({"a/one": ProviderUnavailable("no")})

    assert cli(models, tmp_path, "--model", "a/one") == 1
    assert not (tmp_path / "out").exists()


def test_the_default_candidates_include_what_petra_runs_today() -> None:
    fields = Settings.model_fields

    assert fields["openrouter_model_fast"].default in DEFAULT_CANDIDATES
    assert fields["openrouter_model_smart"].default in DEFAULT_CANDIDATES
