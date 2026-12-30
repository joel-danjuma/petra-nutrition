"""The reply guard: a blocked food may be ruled out in words, never offered."""

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from petra_agent.chat.guard import GuardedStreamer, asked_about, suggests
from petra_agent.food_terms import Restrictions, expand_allergen
from recipe_strategies import ALLERGIES

SHELLFISH = Restrictions.of(["shellfish allergy"], [])
GLUTEN = Restrictions.of([], ["gluten-free"])
NONE: frozenset[str] = frozenset()


@pytest.mark.parametrize(
    "text",
    [
        "I left out the prawns.",
        "Because of your shellfish allergy, this uses chicken instead of prawns.",
        "Prawns are off the menu with your shellfish allergy.",
        "Prawns are shellfish, so I left them out.",
        "There are no prawns in it.",
        "It is a shellfish-free curry without any crab.",
        "Swap the prawns for chicken.",
        "Chicken and rice.",
    ],
)
def test_ruling_a_food_out_is_fine(text: str) -> None:
    assert suggests(text, SHELLFISH, NONE) is None


@pytest.mark.parametrize(
    "text",
    [
        "Add some prawns.",
        "Swap the chicken for prawns.",
        "No worries, prawns work well.",
        "Avoid overcooking the prawns.",
        "Use crab instead of chicken.",
        "It has no equal: prawn curry.",
        "Replace the chicken with prawns.",
    ],
)
def test_offering_it_is_not(text: str) -> None:
    assert suggests(text, SHELLFISH, NONE) is not None


def test_gluten_free_pasta_may_be_named_and_soy_sauce_may_not() -> None:
    assert suggests("Boil the gluten-free pasta.", GLUTEN, NONE) is None
    assert suggests("Boil the pasta.", GLUTEN, NONE) == "pasta"
    assert suggests("Boil the pasta.", GLUTEN, GLUTEN.licence(["gluten-free penne"])) is None
    assert suggests("A splash of soy sauce.", GLUTEN, NONE) == "soy sauce"


def test_a_question_may_be_answered_about_the_food_it_names() -> None:
    allowed = asked_about("how long do prawns keep?", SHELLFISH)

    assert suggests("Prawns, like all shellfish, keep two days.", SHELLFISH, allowed) is None
    assert suggests("Two days. Crab keeps longer.", SHELLFISH, allowed) == "crab"


OPENINGS = ["Add", "Finish with", "Serve it with", "Try", "Stir in", "Top it with some"]


# No deadline: a correctness property, and a cold first example can be slow.
@settings(deadline=None)
@given(allergy=st.sampled_from(ALLERGIES), opening=st.sampled_from(OPENINGS), data=st.data())
def test_no_expanded_allergen_can_be_offered_streamed_or_whole(
    allergy: str, opening: str, data: st.DataObject
) -> None:
    restrictions = Restrictions.of([allergy], [])
    term = data.draw(st.sampled_from(sorted(set(expand_allergen(allergy)) & restrictions.blocked)))
    text = f"This is quick to make. {opening} {term}. Enjoy it."

    assert suggests(text, restrictions, NONE) is not None
    streamer = GuardedStreamer(restrictions, NONE)
    sent = "".join(streamer.feed(c) for c in text) + streamer.finish(text)
    assert sent == "This is quick to make."


def test_with_nothing_to_avoid_words_go_out_as_they_arrive() -> None:
    streamer = GuardedStreamer(Restrictions.of([], []), NONE)

    assert [streamer.feed(d) for d in ("Add ", "prawns")] == ["Add", " prawns"]


def test_a_safe_reply_arrives_whole() -> None:
    streamer = GuardedStreamer(SHELLFISH, NONE)
    text = "Chicken first. Then rice.\nDone"
    sent = [streamer.feed(c) for c in text]

    assert "".join(sent) + streamer.finish(text) == text
