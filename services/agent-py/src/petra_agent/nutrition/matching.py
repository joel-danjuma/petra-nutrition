"""How well a food-database row names an ingredient: a 0..1 score from word overlap.

Both sides go through ``ingredient_words``, so plurals, US/UK synonyms and
preparation words ("chopped", "fresh") already agree. On the database side,
descriptor words that do not change what the food is ("raw", "NFS", "drained
solids") are ignored too, because FoodData Central puts them on nearly every row.

    recall    = shared words / ingredient words   (did the row name all of it?)
    precision = shared words / row words          (does the row add something else?)
    score     = recall * (0.7 + 0.3 * precision)

Recall scales everything: a row naming half the ingredient ("chicken thigh"
against a breast row, "coconut milk" against cow's milk) scores at most 0.5,
under the threshold, however tidy its name. Precision then separates the
right food from a processed one: "chickpeas" scores 1.0 against "Chickpeas,
NFS" and 0.85 against "Chickpeas, puffed".

Deterministic and model-free on purpose: the score is stored as provenance,
so the same row must always get the same score.
"""

from petra_agent.food_terms import ingredient_words

# A row under this is not used: its macros would be another food's. Above
# 0.5, so naming half the ingredient is never enough.
MIN_MATCH_CONFIDENCE = 0.6

# The score of a row that names the whole ingredient and a great deal else.
PRECISION_FLOOR = 0.7

# Descriptors that say how a food was sold, prepared or catalogued, not which
# food it is. Words that change the food ("puffed", "flour", "juice", "dried")
# are deliberately absent.
_NEUTRAL_WORDS = frozenset(
    {
        # Connectives ingredient_words keeps: "beans in tomato sauce".
        "in",
        "on",
        "from",
        "raw",
        "nfs",
        "ns",
        "fresh",
        "plain",
        "regular",
        "unprepared",
        "prepared",
        "mature",
        "seed",
        "drained",
        "solid",
        "liquid",
        "without",
        "salt",
        "added",
        "includes",
        "skin",
        "meat",
        "only",
        "broiler",
        "fryer",
        "commercial",
        "enriched",
        "unenriched",
        "bleached",
        "unbleached",
        "all",
        "purpose",
        "type",
        "variety",
        "us",
        "usda",
        "commodity",
        "food",
        "distribution",
        "program",
    }
)


# Through the same pipeline as the names, so "includes" is held as the
# "include" it becomes; words that pipeline drops entirely need no entry.
NEUTRAL_DESCRIPTORS = frozenset(w for word in _NEUTRAL_WORDS for w in ingredient_words(word))


def match_confidence(ingredient: str, description: str) -> float:
    """0..1, rounded to two places; 0 when the ingredient has no significant words."""
    wanted = set(ingredient_words(ingredient))
    if not wanted:
        return 0.0
    offered = set(ingredient_words(description))
    shared = wanted & offered
    if not shared:
        return 0.0
    # An ingredient word is never neutral, however the row spells it.
    extra = {w for w in offered - shared if w not in NEUTRAL_DESCRIPTORS}
    recall = len(shared) / len(wanted)
    precision = len(shared) / (len(shared) + len(extra))
    score = recall * (PRECISION_FLOOR + (1 - PRECISION_FLOOR) * precision)
    return round(score, 2)
