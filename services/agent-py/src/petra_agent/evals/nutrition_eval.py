"""Old LLM nutrition estimates against the grounded calculation, on hand-checked recipes.

Each case is a frozen snapshot of a recipe: title, servings, the exact
ingredient lines and method, and the per-serving macros someone checked by
hand against that list. A snapshot rather than a recipe id, so a later edit to
the recipe cannot silently invalidate the checked numbers.

Per case, two answers:

- **LLM**: enrich prompt v1, the prompt that used to write nutrition to the
  database, asked exactly as enrich asked it. Reproducing the baseline beats
  reading old database rows, which carry no record of where they came from.
- **Grounded**: ``analyse()``, as enrich now uses it.

The headline is mean absolute error per serving over the cases both methods
answered, so neither is scored on recipes the other skipped. Worst cases are
ranked by calorie error, with the grounded side's unmatched ingredients
listed, because that is usually the explanation.

``--preview`` runs without checked values and reports how far the two methods
disagree instead: useful before the checking is done, never a substitute.
"""

import hashlib
import json
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from datetime import date
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from petra_agent.enrich import (
    LlmNutritionEstimate,
    RecipeToEnrich,
    grounded_nutrition,
    recipe_message,
)
from petra_agent.nutrition.analyse import CALCULATION, IngredientLine
from petra_agent.ports import ChatMessage, FoodDatabase, ModelProvider, ProviderError
from petra_agent.prompt_store import PROMPTS, PromptStore
from petra_agent.structured import StructuredOutputError, chat_ask, structured

MACROS = ("calories", "protein", "carbs", "fat")
UNITS = {"calories": "kcal", "protein": "g", "carbs": "g", "fat": "g"}
BASELINE_PROMPT = "enrich"
BASELINE_VERSION = 1
WORST = 5

Method = Literal["llm", "grounded"]
Macros = dict[str, float]


class NutritionDatasetError(ValueError):
    pass


class CheckedMacros(BaseModel):
    model_config = ConfigDict(extra="forbid")

    calories: float = Field(ge=0)
    protein: float = Field(ge=0)
    carbs: float = Field(ge=0)
    fat: float = Field(ge=0)


class CaseIngredient(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    amount: float
    unit: str


class NutritionCase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    recipe_id: str
    title: str
    cuisine: str | None = None
    servings: int = Field(gt=0)
    ingredients: list[CaseIngredient] = Field(min_length=1)
    instructions: list[str] = []
    # Per serving, checked by hand against exactly the lines above. None: not yet.
    checked: CheckedMacros | None = None
    checked_by: str = ""
    notes: str = ""

    def recipe(self) -> RecipeToEnrich:
        return RecipeToEnrich(
            title=self.title,
            cuisine=self.cuisine,
            servings=self.servings,
            ingredients=tuple(IngredientLine(i.name, i.amount, i.unit) for i in self.ingredients),
            instructions=tuple((n, text) for n, text in enumerate(self.instructions, start=1)),
        )


def load_nutrition_cases(path: Path) -> list[NutritionCase]:
    cases: list[NutritionCase] = []
    seen: set[str] = set()
    for number, raw in enumerate(path.read_text().splitlines(), start=1):
        if not raw.strip():
            continue
        try:
            case = NutritionCase.model_validate_json(raw)
        except ValidationError as error:
            raise NutritionDatasetError(f"line {number}: {error}") from error
        if case.id in seen:
            raise NutritionDatasetError(f"line {number}: duplicate id {case.id!r}")
        seen.add(case.id)
        cases.append(case)
    return cases


def dataset_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ---------------------------------------------------------------- one case


@dataclass(frozen=True)
class CaseResult:
    id: str
    title: str
    checked: Macros | None
    llm: Macros | None
    grounded: Macros | None
    estimated: bool | None
    # Unmatched ingredients, each with why: "kohlrabi (no_quantity)".
    unmatched: tuple[str, ...] = ()
    llm_error: str | None = None
    llm_model: str | None = None


async def run_case(
    case: NutritionCase,
    models: ModelProvider,
    foods: FoodDatabase,
    prompts: PromptStore = PROMPTS,
) -> CaseResult:
    recipe = case.recipe()
    llm: Macros | None = None
    llm_error = llm_model = None
    prompt = prompts.get(BASELINE_PROMPT, BASELINE_VERSION)
    try:
        answer = await structured(
            chat_ask(
                models.model_for("enrich"),
                [
                    ChatMessage("system", prompt.render()),
                    ChatMessage("user", recipe_message(recipe)),
                ],
            ),
            LlmNutritionEstimate,
            label="nutrition eval baseline",
        )
    except (ProviderError, StructuredOutputError) as error:
        llm_error = type(error).__name__
    else:
        n = answer.value.nutrition
        llm = {"calories": n.calories, "protein": n.protein, "carbs": n.carbs, "fat": n.fat}
        llm_model = answer.completion.model

    breakdown = await grounded_nutrition(recipe, models, foods)
    grounded: Macros | None = None
    if breakdown is not None and breakdown.counted:
        p = breakdown.per_serving
        grounded = {"calories": p.calories, "protein": p.protein, "carbs": p.carbs, "fat": p.fat}
    unmatched = (
        ()
        if breakdown is None
        else tuple(
            f"{i.ingredient} ({i.reason})" for i in breakdown.items if i.source == "unresolved"
        )
    )
    return CaseResult(
        id=case.id,
        title=case.title,
        checked=None if case.checked is None else case.checked.model_dump(),
        llm=llm,
        grounded=grounded,
        estimated=None if breakdown is None else breakdown.estimated,
        unmatched=unmatched,
        llm_error=llm_error,
        llm_model=llm_model,
    )


async def evaluate(
    cases: Sequence[NutritionCase], models: ModelProvider, foods: FoodDatabase
) -> list[CaseResult]:
    # In order, one at a time: FoodData Central's rate limit is per hour.
    return [await run_case(case, models, foods) for case in cases]


# ---------------------------------------------------------------- scoring


@dataclass(frozen=True)
class WorstCase:
    id: str
    title: str
    reference: Macros
    predicted: Macros
    error: Macros
    estimated: bool | None
    unmatched: tuple[str, ...]


@dataclass(frozen=True)
class Comparison:
    """MAE per macro for each method, over the cases both answered."""

    cases: int
    mae: dict[str, Macros]
    worst: dict[str, list[WorstCase]]


@dataclass(frozen=True)
class Report:
    checked: int
    total: int
    preview: bool
    # Against the checked values, or LLM against grounded in a preview.
    comparison: Comparison
    grounded_estimated: int
    grounded_missing: int
    llm_failed: int
    llm_models: list[str] = field(default_factory=list)


def _predicted(result: CaseResult, method: Method) -> Macros | None:
    return result.llm if method == "llm" else result.grounded


def _error(a: Macros, b: Macros) -> Macros:
    return {m: round(abs(a[m] - b[m]), 1) for m in MACROS}


def _mean(values: Sequence[float]) -> float:
    return round(sum(values) / len(values), 1) if values else 0.0


def _worst(
    results: Sequence[CaseResult], reference: dict[str, Macros], method: Method
) -> list[WorstCase]:
    rows = []
    for r in results:
        predicted = _predicted(r, method)
        ref = reference.get(r.id)
        if predicted is None or ref is None:
            continue
        rows.append(
            WorstCase(
                r.id, r.title, ref, predicted, _error(predicted, ref), r.estimated, r.unmatched
            )
        )
    rows.sort(key=lambda w: (-w.error["calories"], w.id))
    return rows[:WORST]


def compare(results: Sequence[CaseResult], *, preview: bool = False) -> Report:
    """Score both methods against the checked values (or each other, in a preview)."""
    if preview:
        # The grounded figure stands in as the reference, so only the LLM is scored.
        both = [r for r in results if r.llm is not None and r.grounded is not None]
        reference = {r.id: r.grounded for r in both if r.grounded is not None}
        methods: tuple[Method, ...] = ("llm",)
    else:
        both = [
            r
            for r in results
            if r.checked is not None and r.llm is not None and r.grounded is not None
        ]
        reference = {r.id: r.checked for r in both if r.checked is not None}
        methods = ("llm", "grounded")

    mae: dict[str, Macros] = {}
    worst: dict[str, list[WorstCase]] = {}
    for method in methods:
        errors = []
        for r in both:
            predicted = _predicted(r, method)
            if predicted is not None:
                errors.append(_error(predicted, reference[r.id]))
        mae[method] = {m: _mean([e[m] for e in errors]) for m in MACROS}
        worst[method] = _worst(both, reference, method)

    return Report(
        checked=sum(1 for r in results if r.checked is not None),
        total=len(results),
        preview=preview,
        comparison=Comparison(len(both), mae, worst),
        grounded_estimated=sum(1 for r in results if r.estimated),
        grounded_missing=sum(1 for r in results if r.grounded is None),
        llm_failed=sum(1 for r in results if r.llm is None),
        llm_models=sorted({r.llm_model for r in results if r.llm_model}),
    )


# ---------------------------------------------------------------- writing


def _fmt(value: float) -> str:
    return f"{value:g}"


def render_markdown(report: Report, *, run_date: date, dataset: Path, digest: str) -> str:
    c = report.comparison
    title = (
        "Nutrition preview: LLM estimate vs grounded"
        if report.preview
        else ("Nutrition: LLM estimate vs grounded calculation")
    )
    lines = [
        f"# {title}, {run_date.isoformat()}",
        "",
        f"- Dataset: `{dataset}` (sha256 `{digest[:12]}`), "
        f"{report.checked} of {report.total} recipes hand-checked",
        f"- LLM baseline: enrich prompt v{BASELINE_VERSION}"
        + (f", {', '.join(report.llm_models)}" if report.llm_models else ""),
        f"- Grounded: `{CALCULATION}` (USDA FoodData Central, Open Food Facts, staples table)",
        f"- Grounded totals flagged estimated (an ingredient unmatched): "
        f"{report.grounded_estimated} of {report.total}; no grounded nutrition at all: "
        f"{report.grounded_missing}; LLM failed to answer: {report.llm_failed}",
        "",
    ]
    if report.preview:
        lines += [
            "> **No hand-checked values are used here.** This is how far the old LLM estimates "
            "sit from the grounded figures, not how accurate either is.",
            "",
            f"## Mean absolute difference per serving ({c.cases} recipes)",
            "",
            "| Macro | LLM vs grounded |",
            "|---|---|",
        ]
        lines += [f"| {m} ({UNITS[m]}) | {_fmt(c.mae['llm'][m])} |" for m in MACROS]
    else:
        lines += [
            f"## Mean absolute error per serving ({c.cases} recipes both methods answered)",
            "",
            "| Macro | LLM (enrich v1) | Grounded |",
            "|---|---|---|",
        ]
        lines += [
            f"| {m} ({UNITS[m]}) | {_fmt(c.mae['llm'][m])} | {_fmt(c.mae['grounded'][m])} |"
            for m in MACROS
        ]
    reference = "grounded" if report.preview else "checked"
    for method, rows in c.worst.items():
        label = "LLM" if method == "llm" else "Grounded"
        lines += [
            "",
            f"## Worst cases, {label} (by calorie error)",
            "",
            f"| Recipe | {reference.capitalize()} kcal | {label} kcal | Error kcal "
            "| P / C / F error (g) | Unmatched by grounded |",
            "|---|---|---|---|---|---|",
        ]
        for w in rows:
            e = w.error
            lines.append(
                f"| {w.title} (`{w.id}`) | {_fmt(w.reference['calories'])} | "
                f"{_fmt(w.predicted['calories'])} | {_fmt(e['calories'])} | "
                f"{_fmt(e['protein'])} / {_fmt(e['carbs'])} / {_fmt(e['fat'])} | "
                f"{', '.join(w.unmatched) or '—'} |"
            )
    return "\n".join(lines) + "\n"


def write_report(
    out_dir: Path,
    report: Report,
    results: Sequence[CaseResult],
    *,
    run_date: date,
    dataset: Path,
    digest: str,
) -> tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = f"{run_date.isoformat()}-nutrition{'-preview' if report.preview else ''}"
    json_path, md_path = out_dir / f"{stem}.json", out_dir / f"{stem}.md"
    payload = {
        "run_date": run_date.isoformat(),
        "dataset": str(dataset),
        "dataset_sha256": digest,
        "baseline_prompt": f"{BASELINE_PROMPT} v{BASELINE_VERSION}",
        "calculation": CALCULATION,
        "report": asdict(report),
        "cases": [asdict(r) for r in results],
    }
    json_path.write_text(json.dumps(payload, indent=2) + "\n")
    md_path.write_text(render_markdown(report, run_date=run_date, dataset=dataset, digest=digest))
    return json_path, md_path
