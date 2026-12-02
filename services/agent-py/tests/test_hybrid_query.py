"""HybridQuery, hybrid.sql's parameters and the blocked-term pattern, without a database.

The SQL's behaviour is tested against Postgres in test_pg_retriever.py.
"""

import re
from collections.abc import Callable

import pytest
from hypothesis import given
from hypothesis import strategies as st

from fakes import FakeRecipeStore, StoredEmbedding, StoredRecipe, ingredients
from petra_agent.adapters.pg_retriever import HYBRID_SQL, parameters, word_pattern
from petra_agent.ports import CandidateFilter, FusedCandidate, HybridQuery, HydratedRecipe, Signal

OPEN = CandidateFilter(owner_id=None, blocked_terms=frozenset())
VECTOR = tuple([1.0] + [0.0] * 383)


# ---------------------------------------------------------------- HybridQuery


def test_a_signal_runs_only_when_its_input_is_present() -> None:
    assert HybridQuery(OPEN).signals == ()
    assert HybridQuery(OPEN, pantry_terms=(("", ""), ()), text=" x ").signals == ()
    assert HybridQuery(
        OPEN, pantry_terms=(("rice",),), text=" pho ", vector=VECTOR, model="m"
    ).signals == ("pantry", "lexical", "semantic")


def test_pantry_items_are_deduplicated_and_cleaned() -> None:
    asked = HybridQuery(OPEN, pantry_terms=(("oil", "olive", "oil", ""), ("",), ("rice",)))

    assert asked.pantry_items == (("oil", "olive"), ("rice",))
    assert HybridQuery(OPEN, text="  pho  ").lexical_text == "pho"


@pytest.mark.parametrize(
    "build, message",
    [
        (lambda: HybridQuery(OPEN, vector=VECTOR), "needs the model"),
        (lambda: HybridQuery(OPEN, model="m"), "needs the model"),
        (lambda: HybridQuery(OPEN, vector=(1.0, 0.0), model="m"), "2 dims"),
        (lambda: HybridQuery(OPEN, per_signal=0), "per_signal"),
        (lambda: HybridQuery(OPEN, per_signal=1001), "per_signal"),
        (lambda: HybridQuery(OPEN, limit=0), "limit"),
    ],
)
def test_impossible_queries_are_refused(build: Callable[[], HybridQuery], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        build()


def test_reasons_list_the_signals_that_ranked_a_candidate() -> None:
    recipe = HydratedRecipe("a", "Soup", None, None, 20, 2, (), ("leek",))
    candidate = FusedCandidate(recipe, 0.1, pantry_rank=3, semantic_rank=1)

    assert (candidate.id, candidate.reasons) == ("a", ("pantry", "semantic"))


# ---------------------------------------------------------------- hybrid.sql

PLACEHOLDER = re.compile(r"%\((\w+)\)s")


def test_the_sql_binds_exactly_the_parameters_the_adapter_supplies() -> None:
    supplied = parameters(HybridQuery(OPEN))

    assert set(PLACEHOLDER.findall(HYBRID_SQL)) == set(supplied)
    # Any other percent sign must be doubled, or psycopg would read it as a placeholder.
    assert "%" not in PLACEHOLDER.sub("", HYBRID_SQL).replace("%%", "")


@pytest.mark.parametrize("signal", ["pantry", "lexical", "semantic"])
def test_every_signal_ranks_only_eligible_recipes(signal: Signal) -> None:
    body = HYBRID_SQL.split(f"\n{signal} AS (", 1)[1].split("\n),", 1)[0]

    assert "ROW_NUMBER()" in body
    assert "JOIN eligible e" in body or "FROM eligible e" in body
    # Every recipe-level read goes through eligible, never the bare view.
    assert "recipe_search_v" not in body


def test_parameters_switch_off_absent_signals_and_carry_the_rest() -> None:
    nothing = parameters(HybridQuery(OPEN, text=" a "))
    everything = parameters(
        HybridQuery(
            CandidateFilter(owner_id="u1", blocked_terms=frozenset({"nut", "nuts"})),
            pantry_terms=(("olive", "oil"), ("rice",)),
            text=" pho ",
            vector=VECTOR,
            model="m",
            per_signal=30,
            limit=5,
        )
    )

    assert (nothing["text"], nothing["vector"], nothing["term_patterns"]) == (None, None, [])
    assert nothing["blocked"] is None
    assert everything == {
        "owner": "u1",
        "blocked": r"\y(nut|nuts)\y",
        "term_items": [0, 0, 1],
        "term_patterns": [r"\y(oil)\y", r"\y(olive)\y", r"\y(rice)\y"],
        "term_counts": [2, 2, 1],
        "text": "pho",
        "vector": "[" + ",".join(["1.0"] + ["0.0"] * 383) + "]",
        "model": "m",
        "per_signal": 30,
        "limit": 5,
    }


# ---------------------------------------------------------------- patterns


def _mentions(term: str, text: str) -> bool:
    return re.search(rf"\b{re.escape(term)}\b", text, re.IGNORECASE) is not None


def _as_python(pattern: str) -> re.Pattern[str]:
    # \y is the ARE word boundary; Python spells it \b. Everything else in the
    # pattern is a literal escape both dialects read the same way.
    return re.compile(pattern.replace(r"\y", r"\b"), re.IGNORECASE)


def test_patterns_match_whole_words_case_insensitively() -> None:
    pattern = word_pattern(["nut", "salt|pepper"])

    assert pattern == r"\y(nut|salt\|pepper)\y"
    assert word_pattern(["", ""]) is None
    compiled = _as_python(pattern)
    assert compiled.search("Pine NUT pesto")
    assert not compiled.search("butternut squash")
    assert not compiled.search("salt")


# Letters that make words, and every character an ARE gives meaning.
ALPHABET = "abnut .|?*+()[]{}^$\\-"
terms = st.text(alphabet=ALPHABET, max_size=6)


@given(blocked=st.frozensets(terms, max_size=4), text=st.text(alphabet=ALPHABET, max_size=24))
def test_a_pattern_matches_exactly_when_some_term_is_a_whole_word(
    blocked: frozenset[str], text: str
) -> None:
    pattern = word_pattern(blocked)
    expected = any(_mentions(t, text) for t in blocked if t)

    if pattern is None:
        assert not expected
    else:
        assert bool(_as_python(pattern).search(text)) == expected


# ---------------------------------------------------------------- the fake


async def test_the_fake_fuses_and_hydrates_the_same_way() -> None:
    store = FakeRecipeStore(
        [
            StoredRecipe("curry", "Chickpea curry", ingredients("chickpeas", "coconut milk")),
            StoredRecipe("salad", "Chickpea salad", ingredients("chickpeas", "cucumber", "feta")),
            StoredRecipe("nutty", "Nut roast", ingredients("chickpeas")),
        ]
    )
    store.embeddings["salad"] = StoredEmbedding("m", "h", VECTOR)
    store.embeddings["curry"] = StoredEmbedding("m", "h", tuple([0.6, 0.8] + [0.0] * 382))
    where = CandidateFilter(owner_id=None, blocked_terms=frozenset({"nut"}))

    hits = await store.retrieve(
        HybridQuery(where, pantry_terms=(("chickpeas",),), vector=VECTOR, model="m")
    )

    assert [(h.id, h.pantry_rank, h.semantic_rank) for h in hits] == [
        ("curry", 1, 2),
        ("salad", 2, 1),
    ]
    assert [h.score for h in hits] == pytest.approx([1 / 61 + 1 / 62] * 2)
    assert hits[0].recipe.ingredients == ("chickpeas", "coconut milk")
