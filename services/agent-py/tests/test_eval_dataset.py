"""The retrieval eval schema, and the committed dataset held to it."""

import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from petra_agent.evals.retrieval_dataset import (
    DatasetError,
    RetrievalCase,
    dump_cases,
    load_cases,
)

DATASET = Path(__file__).resolve().parents[1] / "evals" / "datasets" / "retrieval.jsonl"


def row(**overrides: Any) -> dict[str, Any]:
    return {
        "id": "ret-0001",
        "query": "what can I make with leeks",
        "query_type": "pantry",
        "pantry": ["leeks", "potatoes"],
        "allergies": ["dairy"],
        "diet": None,
        "relevant_recipe_ids": ["r1"],
        "graded_relevance": {"r1": 3, "r2": 0},
        **overrides,
    }


def test_a_labelled_case_validates() -> None:
    case = RetrievalCase.model_validate(row())

    assert case.labelled
    assert not RetrievalCase.model_validate(
        row(relevant_recipe_ids=[], graded_relevance={})
    ).labelled


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"query_type": "fuzzy"}, "query_type"),
        ({"query": ""}, "query"),
        ({"diet": ["vegan"]}, "diet"),
        ({"graded_relevance": {"r1": 4}}, "grades must be 0 to 3"),
        ({"graded_relevance": {"r1": -1}}, "grades must be 0 to 3"),
        ({"relevant_recipe_ids": ["r1", "r1"]}, "duplicates"),
        ({"relevant_recipe_ids": ["r2"]}, "relevant but not graded"),
        ({"relevant_recipe_ids": ["r9"]}, "relevant but not graded"),
        ({"notes": "x"}, "notes"),
    ],
)
def test_an_inconsistent_case_is_refused(overrides: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        RetrievalCase.model_validate(row(**overrides))


def test_loading_names_the_line_that_is_wrong(tmp_path: Path) -> None:
    path = tmp_path / "cases.jsonl"
    path.write_text(json.dumps(row()) + "\n\n" + json.dumps(row(query_type="x")) + "\n")

    with pytest.raises(DatasetError, match=r"cases\.jsonl:3"):
        load_cases(path)


def test_ids_are_unique(tmp_path: Path) -> None:
    path = tmp_path / "cases.jsonl"
    path.write_text(json.dumps(row()) + "\n" + json.dumps(row()) + "\n")

    with pytest.raises(DatasetError, match="repeats line 1"):
        load_cases(path)


def test_dumped_cases_load_back_unchanged(tmp_path: Path) -> None:
    cases = [RetrievalCase.model_validate(row()), RetrievalCase.model_validate(row(id="ret-2"))]
    path = tmp_path / "cases.jsonl"
    path.write_text(dump_cases(cases))

    assert load_cases(path) == cases
    assert list(json.loads(path.read_text().splitlines()[0])) == list(row())


def test_the_committed_dataset_is_valid() -> None:
    # Empty until labelled cases are moved in; from then on, held to the schema.
    cases = load_cases(DATASET)

    assert all(case.labelled for case in cases)
