"""The retrieval eval case: one search and the recipes a person judged relevant to it.

One JSON object per line, in evals/datasets/retrieval.jsonl:

    {"id": "ret-0001", "query": "what can I make with leeks and potatoes",
     "query_type": "pantry", "pantry": ["leeks", "potatoes", "butter"],
     "allergies": ["dairy"], "diet": null,
     "relevant_recipe_ids": ["r-123"], "graded_relevance": {"r-123": 3, "r-456": 1}}

``query_type`` names the retrieval signal the query is written to exercise:

    pantry    led by what the cook has ("what can I make with leeks and potatoes")
    lexical   names the dish or its ingredients ("chickpea curry", "harissa eggs")
    semantic  describes what they want without naming it ("something warming tonight")

``graded_relevance`` maps recipe ids to a grade:

    3  exactly what was asked for, and safe for the profile
    2  a good answer
    1  partially relevant
    0  judged, and not relevant

A recipe that names one of the profile's allergens is never relevant, whatever
the query says. Every id in ``relevant_recipe_ids`` must also be graded 1 or
higher, so the two fields cannot disagree.
"""

import json
from collections.abc import Iterable
from pathlib import Path
from typing import Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

QueryType = Literal["pantry", "lexical", "semantic"]
QUERY_TYPES: tuple[QueryType, ...] = get_args(QueryType)

MAX_GRADE = 3


class RetrievalCase(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(min_length=1)
    query: str = Field(min_length=1)
    query_type: QueryType
    pantry: list[str]
    allergies: list[str]
    diet: str | None
    relevant_recipe_ids: list[str]
    graded_relevance: dict[str, int]

    @model_validator(mode="after")
    def _consistent(self) -> "RetrievalCase":
        out_of_range = {r: g for r, g in self.graded_relevance.items() if not 0 <= g <= MAX_GRADE}
        if out_of_range:
            raise ValueError(f"grades must be 0 to {MAX_GRADE}: {out_of_range}")
        if len(set(self.relevant_recipe_ids)) != len(self.relevant_recipe_ids):
            raise ValueError("relevant_recipe_ids has duplicates")
        ungraded = [r for r in self.relevant_recipe_ids if self.graded_relevance.get(r, 0) < 1]
        if ungraded:
            raise ValueError(f"relevant but not graded 1 or higher: {ungraded}")
        return self

    @property
    def labelled(self) -> bool:
        return bool(self.graded_relevance)


class DatasetError(ValueError):
    """A dataset file that does not parse or validate. The message names the line."""


def load_cases(path: Path) -> list[RetrievalCase]:
    """Every case in a JSONL file, validated; blank lines are skipped. Ids must be unique."""
    cases: list[RetrievalCase] = []
    seen: dict[str, int] = {}
    for number, line in enumerate(path.read_text().splitlines(), start=1):
        if not line.strip():
            continue
        try:
            case = RetrievalCase.model_validate(json.loads(line))
        except (json.JSONDecodeError, ValidationError) as error:
            raise DatasetError(f"{path}:{number}: {error}") from error
        if case.id in seen:
            raise DatasetError(f"{path}:{number}: id {case.id!r} repeats line {seen[case.id]}")
        seen[case.id] = number
        cases.append(case)
    return cases


def dump_cases(cases: Iterable[RetrievalCase]) -> str:
    """JSONL, one case per line, fields in schema order."""
    return "".join(json.dumps(c.model_dump(mode="json"), ensure_ascii=False) + "\n" for c in cases)
