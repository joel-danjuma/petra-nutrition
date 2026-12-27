"""petra-agent eval nutrition: the old LLM estimate against the grounded calculation."""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from fakes import FakeFoodDatabase, FakeLLM
from petra_agent.cli import main
from petra_agent.evals.nutrition_eval import (
    WORST,
    CaseResult,
    NutritionDatasetError,
    compare,
    load_nutrition_cases,
    run_case,
)
from petra_agent.ports import (
    FoodDatabase,
    FoodMacros,
    FoodMatch,
    ModelProvider,
    ProviderUnavailable,
)
from petra_agent.settings import Settings

LEEKS = FoodMatch(FoodMacros(61, 1.5, 14.2, 0.3), "usda", "Leeks, raw", 169246, None, 1.0, "FDC SR")


def case(case_id: str = "nut-01", checked: dict[str, float] | None = None, **more: Any) -> str:
    row: dict[str, Any] = {
        "id": case_id,
        "recipe_id": f"r-{case_id}",
        "title": "Leek soup",
        "servings": 2,
        "ingredients": [
            {"name": "leeks", "amount": 400, "unit": "g"},
            {"name": "butter", "amount": 30, "unit": "g"},
        ],
        "instructions": ["Soften the leeks in butter.", "Simmer."],
        "checked": checked,
        **more,
    }
    return json.dumps(row)


def v1_answer(calories: float = 300) -> str:
    return json.dumps(
        {
            "prepTime": 10,
            "cookTime": 25,
            "difficulty": "EASY",
            "nutrition": {"calories": calories, "protein": 4, "carbs": 20, "fat": 18},
            "safetyNote": "Simmer for five minutes before serving.",
            "zeroWasteNote": "Fry the leek tops for a garnish.",
            "stepTips": [],
        }
    )


def write(tmp_path: Path, *rows: str) -> Path:
    path = tmp_path / "checked.jsonl"
    path.write_text("\n".join(rows) + "\n")
    return path


# ---------------------------------------------------------------- dataset


def test_cases_load_and_unchecked_ones_are_allowed(tmp_path: Path) -> None:
    path = write(
        tmp_path, case("a"), case("b", {"calories": 1, "protein": 1, "carbs": 1, "fat": 1})
    )

    cases = load_nutrition_cases(path)

    assert [(c.id, c.checked is None) for c in cases] == [("a", True), ("b", False)]


@pytest.mark.parametrize(
    "rows",
    [
        [case("a"), case("a")],
        [case("a", servings=0)],
        [case("a", checked={"calories": 1, "protein": 1, "carbs": 1})],
        [case("a", surprise=True)],
    ],
)
def test_a_bad_dataset_is_refused_with_its_line(tmp_path: Path, rows: list[str]) -> None:
    with pytest.raises(NutritionDatasetError, match="line"):
        load_nutrition_cases(write(tmp_path, *rows))


# ---------------------------------------------------------------- one case


async def test_the_baseline_is_enrich_prompt_v1_and_grounded_is_analyse(tmp_path: Path) -> None:
    [c] = load_nutrition_cases(write(tmp_path, case()))
    llm = FakeLLM(by_role={"enrich": v1_answer(300)})

    result = await run_case(c, llm, FakeFoodDatabase({"leeks": LEEKS}))

    # v1 is the prompt that asked for macros; the pinned v2 does not.
    [(_, messages)] = [call for call in llm.calls if call[0] == "enrich"]
    assert "Nutrition is PER SERVING" in messages[0].content
    assert result.llm == {"calories": 300, "protein": 4, "carbs": 20, "fat": 18}
    assert result.grounded is not None
    assert result.grounded["calories"] == round((61 * 4 + 717 * 0.3) / 2)
    assert (result.estimated, result.unmatched, result.llm_model) == (False, (), "fake-llm")


async def test_a_failed_baseline_and_an_unmatched_ingredient_are_both_recorded(
    tmp_path: Path,
) -> None:
    [c] = load_nutrition_cases(write(tmp_path, case()))
    llm = FakeLLM(ProviderUnavailable("down"), ProviderUnavailable("down"))

    result = await run_case(c, llm, FakeFoodDatabase({}))

    assert (result.llm, result.llm_error) == (None, "ProviderUnavailable")
    assert result.estimated and result.unmatched == ("leeks (no_match)",)


# ---------------------------------------------------------------- scoring


def result(
    case_id: str,
    checked: float | None,
    llm: float | None,
    grounded: float | None,
    *,
    estimated: bool = False,
) -> CaseResult:
    def macros(kcal: float | None) -> dict[str, float] | None:
        return None if kcal is None else {"calories": kcal, "protein": 10, "carbs": 10, "fat": 10}

    return CaseResult(
        case_id, f"Dish {case_id}", macros(checked), macros(llm), macros(grounded), estimated
    )


def test_mae_is_over_the_cases_both_methods_answered() -> None:
    results = [
        result("a", 500, 600, 520),  # llm off by 100, grounded by 20
        result("b", 400, 300, 400),  # llm off by 100, grounded by 0
        result("c", 300, None, 310),  # llm failed: left out of both
        result("d", None, 100, 900),  # unchecked: left out of both
    ]

    report = compare(results)

    c = report.comparison
    assert c.cases == 2
    assert c.mae["llm"]["calories"] == 100
    assert c.mae["grounded"]["calories"] == 10
    assert c.mae["grounded"]["protein"] == 0
    assert (report.checked, report.total, report.llm_failed) == (3, 4, 1)


def test_worst_cases_are_ranked_by_calorie_error_and_capped() -> None:
    results = [result(f"r{i}", 500, 500 + i * 10, 500) for i in range(WORST + 3)]

    worst = compare(results).comparison.worst["llm"]

    assert len(worst) == WORST
    assert [w.id for w in worst] == [f"r{i}" for i in range(WORST + 2, 2, -1)]
    assert worst[0].error["calories"] == (WORST + 2) * 10


def test_a_preview_scores_the_llm_against_grounded_without_checked_values() -> None:
    results = [result("a", None, 600, 500, estimated=True), result("b", None, 450, 500)]

    report = compare(results, preview=True)

    assert list(report.comparison.mae) == ["llm"]
    assert report.comparison.mae["llm"]["calories"] == 75
    assert report.grounded_estimated == 1


# ---------------------------------------------------------------- the command


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> pytest.MonkeyPatch:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AGENT_DATABASE_URL", "postgresql://agent@localhost/petra")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")
    return monkeypatch


def run(dataset: Path, out: Path, *flags: str, llm: FakeLLM | None = None) -> int:
    @asynccontextmanager
    async def opener(settings: Settings) -> AsyncIterator[tuple[ModelProvider, FoodDatabase]]:
        yield llm or FakeLLM(by_role={"enrich": v1_answer()}), FakeFoodDatabase({"leeks": LEEKS})

    argv = ["eval", "nutrition", "--dataset", str(dataset), "--out-dir", str(out), *flags]
    return main(argv, open_nutrition_eval=opener, today=lambda: date(2026, 12, 13))


def test_no_checked_cases_exits_2_without_preview(env: pytest.MonkeyPatch, tmp_path: Path) -> None:
    assert run(write(tmp_path, case()), tmp_path / "out") == 2
    assert not (tmp_path / "out").exists()


def test_a_preview_writes_the_disagreement_report(env: pytest.MonkeyPatch, tmp_path: Path) -> None:
    assert run(write(tmp_path, case()), tmp_path / "out", "--preview") == 0

    md = (tmp_path / "out" / "2026-12-13-nutrition-preview.md").read_text()
    assert "No hand-checked values are used here" in md
    assert "| calories (kcal) |" in md


def test_checked_cases_write_mae_and_worst_cases(env: pytest.MonkeyPatch, tmp_path: Path) -> None:
    checked = {"calories": 230.0, "protein": 4.0, "carbs": 15.0, "fat": 8.0}
    dataset = write(tmp_path, case("a", checked), case("b"))

    assert run(dataset, tmp_path / "out") == 0

    md = (tmp_path / "out" / "2026-12-13-nutrition.md").read_text()
    payload = json.loads((tmp_path / "out" / "2026-12-13-nutrition.json").read_text())
    assert "| Macro | LLM (enrich v1) | Grounded |" in md
    assert "## Worst cases, Grounded" in md
    # Only the checked case runs.
    assert [c["id"] for c in payload["cases"]] == ["a"]
    assert payload["report"]["comparison"]["mae"]["llm"]["calories"] == 70


def test_an_unreadable_dataset_exits_2(env: pytest.MonkeyPatch, tmp_path: Path) -> None:
    assert run(tmp_path / "missing.jsonl", tmp_path / "out", "--preview") == 2
