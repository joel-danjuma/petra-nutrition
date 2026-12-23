"""analyse(): what each line's provenance records, and when the totals are estimated."""

from fakes import FakeFoodDatabase
from petra_agent.nutrition.analyse import CALCULATION, IngredientLine, analyse
from petra_agent.nutrition.matching import MIN_MATCH_CONFIDENCE
from petra_agent.nutrition.staples import STAPLES_VERSION
from petra_agent.ports import FoodMacros, FoodMatch

SR = "FDC SR Legacy 2019-04-01"
CHICKPEAS = FoodMatch(
    FoodMacros(139, 7.6, 22.5, 2.6), "usda", "Chickpeas, NFS", 2707414, "41302000", 1.0,
    "FDC Survey (FNDDS) 2024-10-31",
)  # fmt: skip
LEEK = FoodMatch(FoodMacros(61, 1.5, 14.2, 0.3), "usda", "Leeks, raw", 169246, None, 1.0, SR)
# What a search for coconut milk finds when nothing better exists.
COW_MILK = FoodMatch(FoodMacros(61, 3.2, 4.8, 3.3), "usda", "Milk, whole", 171265, None, 0.5, SR)


def line(name: str, amount: float, unit: str = "g") -> IngredientLine:
    return IngredientLine(name, amount, unit)


async def test_a_counted_line_records_its_food_codes_confidence_and_dataset() -> None:
    db = FakeFoodDatabase({"chickpeas": CHICKPEAS})

    result = await analyse([line("chickpeas", 400)], 2, db)

    [item] = result.items
    assert (item.source, item.fdc_id, item.food_code) == ("usda", 2707414, "41302000")
    assert (item.match_confidence, item.dataset_version) == (1.0, "FDC Survey (FNDDS) 2024-10-31")
    assert item.reason is None
    assert not result.estimated
    assert result.calculation == CALCULATION
    assert result.datasets == ("FDC Survey (FNDDS) 2024-10-31",)


async def test_a_staple_records_the_staples_table_as_its_dataset() -> None:
    result = await analyse([line("olive oil", 30)], 1, FakeFoodDatabase({}))

    [item] = result.items
    assert (item.match_confidence, item.dataset_version) == (1.0, STAPLES_VERSION)


async def test_a_weak_match_is_not_counted_but_stays_visible() -> None:
    db = FakeFoodDatabase({"leeks": LEEK, "coconut milk": COW_MILK})

    result = await analyse([line("leeks", 400), line("coconut milk", 400)], 1, db)

    assert COW_MILK.confidence < MIN_MATCH_CONFIDENCE
    rejected = result.items[1]
    assert (rejected.source, rejected.reason) == ("unresolved", "low_confidence")
    assert (rejected.matched_as, rejected.match_confidence) == ("Milk, whole", 0.5)
    # Only the leeks are in the totals: 400 g at 61 kcal per 100 g.
    assert result.per_serving.calories == 244
    assert result.estimated and result.counted == 1
    assert result.datasets == (SR,)


async def test_each_unresolved_line_says_why() -> None:
    db = FakeFoodDatabase({}, failing=["leeks"])

    result = await analyse(
        [line("leeks", 400), line("unobtainium", 10), line("kohlrabi", 2, "")], 1, db
    )

    assert [i.reason for i in result.items] == ["lookup_failed", "no_match", "no_quantity"]
    assert result.estimated and result.counted == 0
    assert result.datasets == ()


async def test_an_excluded_line_does_not_make_the_totals_estimated() -> None:
    db = FakeFoodDatabase({"leeks": LEEK})

    result = await analyse([line("leeks", 400), line("water", 500, "ml")], 1, db)

    assert [i.source for i in result.items] == ["usda", "excluded"]
    assert not result.estimated
