"""Ingredient identity and the allergen/diet vocabulary, as pure functions.

A port of ``packages/food-measures/src/ingredients.ts`` (identity, plurals,
staples, SQL spellings) and ``services/agent/src/retrieval/terms.ts`` (the
term tables and their expansion), per docs/agent-spec.md §6. No I/O, no
state: the same input gives the same answer on every run, which is what lets
an allergy check be tested exhaustively rather than by example.

Behaviour is the reference implementation's, known issues included, so the
two agents block exactly the same recipes:

- Matching is per word. ``nut`` blocks "pine nuts", not "butternut squash".
- Allergen expansion errs toward over-blocking (KI-11): "peanut" contains
  "nut", so a peanut allergy blocks tree nuts too, and "eggplant" contains
  "egg".
- An unrecognised diet excludes nothing (KI-12).
- A multi-word term never matches a single word (KI-10), and accented letters
  are dropped by ``ingredient_words`` (KI-5).

This filter is not a safety guarantee. Ingredient names are free text, and
cross-contamination is not modelled at all.
"""

import re
from collections.abc import Iterable, Sequence
from itertools import product

# ---------------------------------------------------------------- plurals

# Plurals the suffix rules below would get wrong.
_IRREGULAR = {
    "leaves": "leaf",
    "loaves": "loaf",
    "halves": "half",
    "geese": "goose",
    # -ies to -y is right for "anchovies" and "berries", wrong for these.
    "chillies": "chilli",
    "chilies": "chili",
    "cookies": "cookie",
    "brownies": "brownie",
    "smoothies": "smoothie",
    "veggies": "veggie",
    "molasses": "molasses",
}


def singular(word: str) -> str:
    """One English plural rule for ingredient words: "anchovies" to "anchovy"."""
    w = word.lower()
    if w in _IRREGULAR:
        return _IRREGULAR[w]
    if len(w) <= 3 or w.endswith(("ss", "us")):
        return w
    if len(w) > 4 and w.endswith("ies"):
        return w[:-3] + "y"
    if len(w) > 4 and w.endswith("oes"):
        return w[:-2]
    if re.search(r"(ch|sh|x|z|ss)es$", w):
        return w[:-2]
    if w.endswith("s"):
        return w[:-1]
    return w


def plural_forms(word: str) -> tuple[str, ...]:
    """Every spelling a singular word might appear as, itself first."""
    forms = [word, word + "s"]
    if re.search(r"(ch|sh|x|z|s|o)$", word):
        forms.append(word + "es")
    if re.search(r"[^aeiou]y$", word):
        forms.append(word[:-1] + "ies")
    forms.extend(plural for plural, one in _IRREGULAR.items() if one == word)
    return _unique(forms)


# ---------------------------------------------------------------- vocabulary

# Filler and packaging: "garlic cloves" is garlic, "a tin of tomatoes" is tomatoes.
_NOISE = frozenset(
    [
        "a",
        "an",
        "the",
        "of",
        "and",
        "or",
        "to",
        "as",
        "for",
        "with",
        "into",
        "taste",
        "clove",
        "bunch",
        "handful",
        "pinch",
        "tin",
        "can",
        "jar",
        "bag",
        "pack",
        "packet",
    ]
)

# Preparation, size and quality. Colours are deliberately absent: black pepper
# and red pepper are different things to buy.
_PREP = frozenset(
    [
        "fresh",
        "freshly",
        "large",
        "small",
        "medium",
        "ripe",
        "chopped",
        "sliced",
        "diced",
        "minced",
        "grated",
        "crushed",
        "whole",
        "organic",
        "free",
        "range",
        "extra",
        "virgin",
        "melted",
        "softened",
        "beaten",
        "cooked",
        "boiled",
        "toasted",
        "roasted",
        "peeled",
        "deseeded",
        "trimmed",
        "halved",
        "quartered",
        "cubed",
        "torn",
        "shredded",
        "zested",
        "finely",
        "roughly",
        "thinly",
        "thick",
        "thickly",
        "room",
        "temperature",
        "cold",
        "warm",
        "plain",
        "natural",
        "unsalted",
        "salted",
        "good",
        "quality",
        "boneless",
        "skinless",
        "lean",
        "raw",
        "cracked",
        "coarse",
        "fine",
        "flaky",
        "sea",
        "caster",
        "granulated",
        "optional",
        "needed",
        "required",
    ]
)

# Form words are kept by ingredient_words, because they change what you are
# holding (tinned tomatoes are not fresh ones); naming them lets a caller set
# the form aside, as the staple lookup does for "ground black pepper".
FORM_WORDS = frozenset(
    {"tinned", "canned", "jarred", "dried", "ground", "powder", "flake", "frozen", "smoked"}
)

# One name per ingredient, whichever side of the Atlantic wrote the recipe.
_SYNONYMS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("spring onion", ("scallion", "green onion")),
    ("courgette", ("zucchini",)),
    ("aubergine", ("eggplant",)),
    ("coriander", ("cilantro",)),
    ("chilli", ("chili",)),
    ("yoghurt", ("yogurt",)),
    ("chickpea", ("garbanzo bean", "garbanzo", "chick pea")),
)

# Variant word sequences, longest first, so "garbanzo bean" beats "garbanzo".
_VARIANTS = sorted(
    (
        (tuple(variant.split(" ")), tuple(canonical.split(" ")))
        for canonical, variants in _SYNONYMS
        for variant in variants
    ),
    key=lambda pair: -len(pair[0]),
)

# Canonical names of more than one word, kept whole by ``ingredient_terms``.
_PHRASES = tuple(tuple(canonical.split(" ")) for canonical, _ in _SYNONYMS if " " in canonical)


def _unique[T](items: Iterable[T]) -> tuple[T, ...]:
    return tuple(dict.fromkeys(items))


def _starts_with(words: Sequence[str], at: int, run: Sequence[str]) -> bool:
    return tuple(words[at : at + len(run)]) == tuple(run)


def _canonicalise(words: list[str]) -> list[str]:
    out: list[str] = []
    i = 0
    while i < len(words):
        hit = next((pair for pair in _VARIANTS if _starts_with(words, i, pair[0])), None)
        if hit is None:
            out.append(words[i])
            i += 1
        else:
            out.extend(hit[1])
            i += len(hit[0])
    return out


# ---------------------------------------------------------------- identity


def ingredient_words(name: str) -> list[str]:
    """The significant words of a name, in order: "2 large free-range Eggs" is ["egg"]."""
    text = re.sub(r"\([^)]*\)", " ", (name or "").lower())
    text = re.sub(r"[^a-z\s-]", " ", text)
    words = (singular(w) for w in re.split(r"[\s-]+", text) if len(w) > 1)
    return _canonicalise([w for w in words if w not in _NOISE and w not in _PREP])


def ingredient_terms(name: str) -> list[str]:
    """``ingredient_words`` with a multi-word canonical name kept whole, for SQL matching."""
    words = ingredient_words(name)
    out: list[str] = []
    i = 0
    while i < len(words):
        phrase = next((p for p in _PHRASES if _starts_with(words, i, p)), None)
        if phrase is None:
            out.append(words[i])
            i += 1
        else:
            out.append(" ".join(phrase))
            i += len(phrase)
    return out


def ingredient_key(name: str) -> str:
    """Two names with the same key are the same thing to buy."""
    return " ".join(ingredient_words(name)) or (name or "").strip().lower()


def same_ingredient(a: str, b: str) -> bool:
    return ingredient_key(a) == ingredient_key(b)


def covers(pantry_name: str, ingredient_name: str) -> bool:
    """True when every significant word of the pantry name is in the ingredient's.

    "Olive oil" covers "extra virgin olive oil"; it does not cover "sesame oil".
    """
    have = ingredient_words(pantry_name)
    if not have:
        return False
    want = set(ingredient_words(ingredient_name))
    return all(w in want for w in have)


# ---------------------------------------------------------------- staples

STAPLES: tuple[str, ...] = (
    "salt",
    "sea salt",
    "black pepper",
    "ground black pepper",
    "white pepper",
    "oil",
    "olive oil",
    "vegetable oil",
    "sunflower oil",
    "butter",
    "water",
    "dried oregano",
    "dried basil",
    "dried thyme",
    "dried rosemary",
    "dried parsley",
    "dried mixed herbs",
    "bay leaf",
    "chilli flakes",
    "red pepper flakes",
    "paprika",
    "smoked paprika",
    "ground cumin",
    "ground coriander",
    "garlic powder",
    "onion powder",
    "ground cinnamon",
    "ground nutmeg",
    "turmeric",
    "curry powder",
    "cayenne pepper",
    "sugar",
    "plain flour",
)

_STAPLE_KEYS = frozenset(ingredient_key(s) for s in STAPLES)


def is_staple(name: str) -> bool:
    """An exact key match, form words kept: "garlic powder" is a staple, "garlic" is not."""
    words = ingredient_words(name)
    return bool(words) and " ".join(words) in _STAPLE_KEYS


# ---------------------------------------------------------------- spellings


def spellings(term: str) -> tuple[str, ...]:
    """Every spelling of a term: its synonyms, each with its last word singular and plural."""
    key = term.strip().lower()
    group = next(
        (
            (canonical, variants)
            for canonical, variants in _SYNONYMS
            if key == canonical or key in variants
        ),
        None,
    )
    names = (group[0], *group[1]) if group else (key,)
    out: list[str] = []
    for name in names:
        *words, last = name.split()
        out.extend(" ".join([*words, form]) for form in plural_forms(singular(last)))
    return _unique(out)


def term_spellings(terms: Iterable[str]) -> tuple[str, ...]:
    """Every spelling of every non-blank term, each once: what a whole-word matcher needs."""
    return _unique(s for t in terms if t.strip() for s in spellings(t))


# ---------------------------------------------------------------- allergens and diets

ALLERGEN_TERMS: dict[str, tuple[str, ...]] = {
    "shellfish": (
        "shellfish", "seafood", "prawn", "shrimp", "crab", "lobster", "crayfish",
        "langoustine", "scampi", "mussel", "clam", "oyster", "scallop", "squid",
        "calamari", "octopus", "cockle", "whelk", "crustacean", "mollusc", "surimi",
    ),
    "fish": (
        "fish", "anchovy", "salmon", "tuna", "cod", "haddock", "mackerel",
        "sardine", "trout", "bass", "halibut", "monkfish", "pollock", "tilapia",
        "kipper", "worcestershire",
    ),
    "nut": (
        "nut", "almond", "walnut", "pecan", "cashew", "pistachio", "hazelnut",
        "macadamia", "praline", "marzipan", "nutella", "frangipane", "amaretto",
    ),
    "peanut": ("peanut", "groundnut", "satay"),
    "dairy": (
        "milk", "butter", "cheese", "cream", "yoghurt", "yogurt", "ghee", "parmesan",
        "mozzarella", "cheddar", "mascarpone", "ricotta", "creme", "custard",
        "buttermilk", "paneer", "feta", "halloumi",
    ),
    "gluten": (
        "flour", "bread", "breadcrumb", "pasta", "wheat", "barley", "rye", "couscous",
        "noodle", "spaghetti", "macaroni", "pastry", "filo", "panko", "semolina",
        "bulgur", "seitan", "cracker", "biscuit",
    ),
    "egg": ("egg", "mayonnaise", "meringue", "aioli"),
    "soy": ("soy", "soya", "tofu", "edamame", "miso", "tempeh"),
    "sesame": ("sesame", "tahini", "halva"),
    "pork": (
        "pork", "bacon", "ham", "chorizo", "pancetta", "prosciutto", "lardon",
        "gammon", "salami", "pepperoni", "lard",
    ),
}  # fmt: skip

# Kept apart from ALLERGEN_TERMS: diets exclude them, allergies generally do not.
MEAT_TERMS: tuple[str, ...] = (
    "beef", "steak", "mince", "brisket", "veal", "lamb", "mutton", "venison",
    "goat", "oxtail", "liver", "kidney", "tripe", "suet", "gelatin", "gelatine",
    "meatball", "burger", "sausage", "bolognese", "stock cube", "beef stock",
)  # fmt: skip

POULTRY_TERMS: tuple[str, ...] = (
    "chicken", "turkey", "duck", "goose", "poussin", "quail", "pheasant",
    "chicken stock", "schnitzel",
)  # fmt: skip

_A = ALLERGEN_TERMS
_ANIMAL = (*MEAT_TERMS, *POULTRY_TERMS, *_A["pork"])

# What each diet excludes. Order matters: the first name found in the
# restriction wins.
DIET_EXCLUSIONS: dict[str, tuple[str, ...]] = {
    "pescatarian": _ANIMAL,
    "vegetarian": (*_ANIMAL, *_A["fish"], *_A["shellfish"]),
    "vegan": (*_ANIMAL, *_A["fish"], *_A["shellfish"], *_A["dairy"], *_A["egg"], "honey"),
    "dairy-free": _A["dairy"],
    "gluten-free": _A["gluten"],
    "halal": _A["pork"],
    "kosher": _A["pork"],
}


def normalise(name: str) -> list[str]:
    """The content words of a name or sentence; words of two letters or fewer carry none."""
    return [w for w in ingredient_words(name) if len(w) > 2]


def expand_allergen(raw: str) -> tuple[str, ...]:
    """A free-text allergy as the terms that appear in recipes. Over-blocks by design."""
    key = raw.lower().strip()
    terms = list(normalise(raw))
    for category, listed in ALLERGEN_TERMS.items():
        # "No shellfish", "Shellfish allergy" and "prawns" all reach the same list.
        if category in key or any(t in key for t in listed):
            terms.extend(listed)
    # "Nut allergy" also pulls in peanut, which people expect.
    if "nut" in key:
        terms.extend(ALLERGEN_TERMS["peanut"])
    if "dairy" in key or "lactose" in key:
        terms.extend(ALLERGEN_TERMS["dairy"])
    if "gluten" in key or "celiac" in key or "coeliac" in key:
        terms.extend(ALLERGEN_TERMS["gluten"])
    return _unique(terms)


def expand_diet(raw: str) -> tuple[str, ...]:
    """A free-text diet as the terms a matching recipe must not contain; () if unknown."""
    key = re.sub(r"\s+", "-", raw.lower().strip())
    for diet, excluded in DIET_EXCLUSIONS.items():
        if diet in key or diet.replace("-", "", 1) in key:
            return excluded
    return ()


def allergen_spellings(allergies: Iterable[str]) -> frozenset[str]:
    """Every spelling of every term the allergies expand to. Never relaxed."""
    return frozenset(term_spellings(t for a in allergies for t in expand_allergen(a)))


def blocked_spellings(allergies: Iterable[str], diets: Iterable[str]) -> frozenset[str]:
    """Allergies and diets together, spelled out for a whole-word matcher."""
    diet_terms = term_spellings(t for d in diets for t in expand_diet(d))
    return allergen_spellings(allergies) | frozenset(diet_terms)


def pantry_term_sets(pantry: Iterable[str]) -> tuple[tuple[str, ...], ...]:
    """Each pantry item as alternative term lists, every term of one list required.

    "Olive oils" covers an ingredient containing ("olive" or "olives") and
    ("oil" or "oils"), which is one list per combination of spellings. A name
    with no significant words ("to taste") covers nothing and is dropped.
    """
    out: list[tuple[str, ...]] = []
    for name in pantry:
        terms = ingredient_terms(name)
        if terms:
            out.extend(product(*(spellings(t) for t in terms)))
    return _unique(out)


def first_mention(text: str, spellings: Iterable[str]) -> str | None:
    """The first of ``spellings`` that ``text`` names as a whole word, case-insensitively.

    The in-memory twin of the retrieval SQL's ``~*`` word-boundary match.
    """
    words = sorted({s for s in spellings if s}, key=len, reverse=True)
    if not words:
        return None
    pattern = r"\b(" + "|".join(re.escape(w) for w in words) + r")\b"
    found = re.search(pattern, text, re.IGNORECASE)
    return None if found is None else found.group(1).lower()
