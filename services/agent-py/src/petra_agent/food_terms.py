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

Two differences from the reference, both because it let gluten through: the
gluten list also names pasta shapes, breads, grains and sauces such as soy
sauce, and ``Restrictions`` accepts "gluten-free pasta" for a cook who avoids
gluten, where the word "pasta" alone would refuse it.

This filter is not a safety guarantee. Ingredient names are free text, and
cross-contamination is not modelled at all.
"""

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache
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

PASTA_SHAPES: tuple[str, ...] = (
    "spaghetti", "macaroni", "linguine", "tagliatelle", "fettuccine", "penne", "fusilli",
    "rigatoni", "farfalle", "orzo", "lasagne", "lasagna", "pappardelle", "conchiglie",
    "orecchiette", "cannelloni", "ravioli", "tortellini", "bucatini", "ditalini", "gnocchi",
)  # fmt: skip

NOODLES: tuple[str, ...] = ("udon", "ramen", "soba")

BREADS: tuple[str, ...] = (
    "breadcrumb", "panko", "baguette", "ciabatta", "focaccia", "brioche", "sourdough",
    "crouton", "bagel", "bun", "naan", "chapati", "pitta", "pita", "croissant",
)  # fmt: skip

# Gluten itself: there is no gluten-free version of these.
GLUTEN_GRAINS: tuple[str, ...] = (
    "wheat", "barley", "rye", "couscous", "semolina", "bulgur", "seitan", "spelt",
    "durum", "farro", "freekeh", "malt",
)  # fmt: skip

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
        "flour", "bread", "pasta", "noodle", "pastry", "filo", "cracker", "biscuit",
        "tempura", "wonton", "gyoza", "dumpling", "beer", "lager", "stout",
        "soy sauce", "soya sauce", "teriyaki", "hoisin",
        *PASTA_SHAPES, *NOODLES, *BREADS, *GLUTEN_GRAINS,
    ),
    "egg": ("egg", "mayonnaise", "meringue", "aioli"),
    "soy": ("soy", "soya", "tofu", "edamame", "miso", "tempeh", "tamari", "teriyaki", "hoisin"),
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


@lru_cache(maxsize=256)
def _any_of(spellings: frozenset[str]) -> re.Pattern[str]:
    words = sorted((s for s in spellings if s), key=len, reverse=True)
    return re.compile(r"\b(" + "|".join(re.escape(w) for w in words) + r")\b", re.IGNORECASE)


def mentions(text: str, spellings: Iterable[str]) -> list[re.Match[str]]:
    """Everywhere ``text`` names one of ``spellings`` as a whole word, case-insensitively.

    The in-memory twin of the retrieval SQL's ``~*`` word-boundary match.
    """
    wanted = frozenset(s for s in spellings if s)
    return list(_any_of(wanted).finditer(text)) if wanted else []


def first_mention(text: str, spellings: Iterable[str]) -> str | None:
    """The first of ``spellings`` that ``text`` names, as ``mentions`` finds them."""
    found = mentions(text, spellings)
    return found[0].group(1).lower() if found else None


# ---------------------------------------------------------------- families

# A general word, and the ingredients it is a word for: someone who asks for
# pasta is answered by linguine, and "drain the pasta" is about the penne.
FAMILIES: Mapping[str, tuple[str, ...]] = {
    "pasta": PASTA_SHAPES,
    "noodle": NOODLES,
    "bread": BREADS,
    "fish": tuple(t for t in ALLERGEN_TERMS["fish"] if t not in {"fish", "worcestershire"}),
    "shellfish": tuple(
        t for t in ALLERGEN_TERMS["shellfish"] if t not in {"shellfish", "seafood"}
    ),
    "seafood": tuple(
        t
        for t in (*ALLERGEN_TERMS["fish"], *ALLERGEN_TERMS["shellfish"])
        if t not in {"seafood", "worcestershire"}
    ),
    "cheese": ("parmesan", "mozzarella", "cheddar", "mascarpone", "ricotta", "paneer", "feta",
               "halloumi"),
    "nut": ("almond", "walnut", "pecan", "cashew", "pistachio", "hazelnut", "macadamia"),
}  # fmt: skip


# Foods a recipe can be caught using without listing. A closed list, so an
# unknown word is let through rather than guessed at, and without words that
# are also verbs, cuts or colours ("mince the garlic", "fish out the bay leaf").
FOODS: frozenset[str] = frozenset(
    t
    for t in (
        *(t for listed in ALLERGEN_TERMS.values() for t in listed),
        *MEAT_TERMS,
        *POULTRY_TERMS,
        "garlic", "ginger", "chilli", "lemon", "lime", "orange", "honey", "vinegar", "wine",
        "stock", "broth", "basil", "coriander", "parsley", "thyme", "rosemary", "oregano",
        "cumin", "saffron", "olive", "caper", "leek", "celery", "cabbage", "kale", "spinach",
        "broccoli", "pea", "bean", "lentil", "chickpea", "sweetcorn", "cucumber", "avocado",
        "apple", "banana", "raisin", "coconut", "yeast", "mustard", "ketchup", "sriracha",
        "rice", "quinoa", "potato", "onion", "tomato", "carrot", "mushroom", "courgette",
        "aubergine", "cauliflower",
    )
    if t
    not in {
        "fish", "shellfish", "seafood", "crustacean", "mollusc", "nut", "mince", "steak",
        "burger", "goat", "kidney", "liver", "bass", "cracker", "malt", "stout", "gluten",
    }
)  # fmt: skip


def family_words(words: Iterable[str]) -> frozenset[str]:
    """``words``, and the general word for each: "penne" is also "pasta"."""
    have = frozenset(words)
    return have | {general for general, members in FAMILIES.items() if have & set(members)}


# ---------------------------------------------------------------- one cook's restrictions

_NEVER_GLUTEN_FREE = frozenset(term_spellings(GLUTEN_GRAINS))
_GLUTEN = frozenset(term_spellings(ALLERGEN_TERMS["gluten"]))
_GLUTEN_FREE_POSSIBLE = _GLUTEN - _NEVER_GLUTEN_FREE

# What may stand between "gluten-free" and the food it describes. A closed
# list: with any word allowed, "gluten-free stock pasta" would vouch for pasta.
_BETWEEN = "dried|fresh|plain|self-raising|white|brown|rice|corn|egg|light|dark"
_GLUTEN_FREE = re.compile(
    r"\bgluten[- ]free\s+(?:(?:"
    + _BETWEEN
    + r")\s+){0,2}("
    + "|".join(re.escape(s) for s in sorted(_GLUTEN_FREE_POSSIBLE, key=len, reverse=True))
    # "Gluten-free penne pasta" is one food named twice over.
    + r")(?:\s+(?:pasta|noodles?|bread|flour))?\b",
    re.IGNORECASE,
)
_NOT = re.compile(r"\b(?:not|non|isn't|aren't|never)[\s-]+$", re.IGNORECASE)

# Words people put around an allergy ("severe nut allergy"). Retrieval blocks
# them harmlessly, since no recipe says them; a sentence about the allergy does.
_NOT_FOOD = frozenset(
    {"disease", "allergy", "allergic", "intolerance", "intolerant", "sensitivity", "sensitive",
     "diet", "severe", "mild", "celiac", "coeliac"}
)  # fmt: skip
_NOT_FOOD_SPELLINGS = frozenset(term_spellings(_NOT_FOOD))
_ABOUT_GLUTEN = _NOT_FOOD | {"gluten", "glutenfree"}

# "Nut-free" rules nuts out. "Eggs, free-range" does not rule out eggs.
_RULED_OUT = re.compile(r"[- ]free\b(?![- ]range)", re.IGNORECASE)


def _only_gluten(raw: str) -> bool:
    """A restriction about gluten and nothing else. "Wheat" is not: gluten-free can be wheat."""
    words = set(normalise(raw))
    return bool(words & {"gluten", "glutenfree", "celiac", "coeliac"}) and words <= _ABOUT_GLUTEN


@dataclass(frozen=True, slots=True)
class Restrictions:
    """Everything one cook must not be given, and the one exception to matching by word.

    "Gluten-free pasta" is safe for a cook who avoids gluten and names a word
    that is not. It is accepted only when every restriction the word falls
    under is about gluten itself; a wheat, soy or egg allergy still refuses
    "gluten-free soy sauce" or "gluten-free egg noodles" for what else is in
    them, and a grain that is gluten has no gluten-free version.
    """

    blocked: frozenset[str]
    # Blocked for a reason other than gluten: never excused by "gluten-free".
    absolute: frozenset[str]

    @classmethod
    def of(
        cls, allergies: Iterable[str], diets: Iterable[str], avoid: Iterable[str] = ()
    ) -> "Restrictions":
        """``avoid`` is what the cook ruled out for this one dish: "no mushrooms"."""
        allergies, diets, avoid = tuple(allergies), tuple(diets), tuple(avoid)
        unwanted = frozenset(term_spellings(t for a in avoid for t in _avoided(a)))
        absolute = blocked_spellings(
            [a for a in allergies if not _only_gluten(a)],
            [d for d in diets if not _only_gluten(d)],
        )
        return cls(
            blocked=(blocked_spellings(allergies, diets) - _NOT_FOOD_SPELLINGS) | unwanted,
            absolute=(absolute - _NOT_FOOD_SPELLINGS) | unwanted,
        )

    def _vouched(self, text: str) -> list[re.Match[str]]:
        """Each "gluten-free <food>" in ``text`` that this cook can have."""
        return [
            m
            for m in _GLUTEN_FREE.finditer(text)
            if _NOT.search(text[: m.start()]) is None and first_mention(m[0], self.absolute) is None
        ]

    def found(self, text: str, licensed: frozenset[str] = frozenset()) -> list[re.Match[str]]:
        """Every blocked word in ``text``, except where the text itself rules it out."""
        safe = [m.span() for m in self._vouched(text)]
        return [
            hit
            for hit in mentions(text, self.blocked - (licensed - self.absolute))
            if _RULED_OUT.match(text, hit.end()) is None
            and not any(start <= hit.start() and hit.end() <= end for start, end in safe)
        ]

    def mention(self, text: str, licensed: frozenset[str] = frozenset()) -> str | None:
        """The first blocked word in ``text``, or None when it is safe."""
        hits = self.found(text, licensed)
        return hits[0].group(1).lower() if hits else None

    def licence(self, ingredients: Iterable[str]) -> frozenset[str]:
        """Words a recipe's prose may use alone, because its ingredient list vouches for them.

        With "gluten-free penne" listed, a step may say "drain the pasta".
        """
        words = {singular(m[1].lower()) for name in ingredients for m in self._vouched(name)}
        return frozenset(term_spellings(family_words(words))) - self.absolute

    def gluten_free(self, name: str) -> str | None:
        """``name`` with its gluten foods made gluten-free, if that makes it safe for this cook."""
        swapped = mentions(name, _GLUTEN_FREE_POSSIBLE)
        if not swapped or self.mention(name) is None:
            return None
        out, at = "", 0
        for hit in swapped:
            out += name[at : hit.start()] + "gluten-free " + hit[0]
            at = hit.end()
        out += name[at:]
        return out if self.mention(out) is None else None


def _avoided(raw: str) -> tuple[str, ...]:
    """ "No dairy" means the whole category; "no noodles" means noodles."""
    if singular(raw.strip().lower()) in ALLERGEN_TERMS:
        # As wide as a profile allergy: "no nuts" covers peanuts too.
        return expand_allergen(raw)
    return (raw,)
