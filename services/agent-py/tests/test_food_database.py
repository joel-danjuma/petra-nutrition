"""FdcOffFoodDatabase and the caches, over a mocked transport: no network."""

from collections.abc import Callable
from typing import Any

import httpx
import pytest

from fakes import FakeCache
from petra_agent.adapters.cache import MemoryCache
from petra_agent.adapters.food_database import (
    FDC_SEARCH,
    HIT_TTL_S,
    MISS_TTL_S,
    FdcOffFoodDatabase,
)
from petra_agent.ports import LookupFailed


def nutrients(**values: float) -> list[dict[str, Any]]:
    ids = {"calories": 1008, "protein": 1003, "carbs": 1005, "fat": 1004, "sodium": 1093}
    return [{"nutrientId": ids[k], "value": v} for k, v in values.items()]


FDC = {
    "foods": [
        {"fdcId": 1, "description": "Chicken ready meal", "dataType": "Branded",
         "foodNutrients": nutrients(calories=230, protein=12, carbs=20, fat=11)},
        {"fdcId": 2, "description": "Chicken, breast, raw", "dataType": "SR Legacy",
         "foodNutrients": nutrients(calories=120, protein=22.5, carbs=0, fat=2.6, sodium=45)},
        {"fdcId": 3, "description": "Chicken, incomplete", "dataType": "Foundation",
         "foodNutrients": nutrients(calories=110, protein=23)},
    ]
}  # fmt: skip
OFF = {
    "products": [
        {"product_name": "No macros", "nutriments": {}},
        {"product_name": "Heinz Beanz", "nutriments": {
            "energy-kcal_100g": 79, "proteins_100g": 4.7, "carbohydrates_100g": 12.5,
            "fat_100g": 0.2, "sodium_100g": 0.24, "fiber_100g": 3.7}},
    ]
}  # fmt: skip

Handler = Callable[[httpx.Request], httpx.Response]


def database(
    handler: Handler, *, fdc_key: str | None = "fdc-key", cache: Any = None
) -> tuple[FdcOffFoodDatabase, list[httpx.Request], Any]:
    seen: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    store = cache if cache is not None else FakeCache()
    http = httpx.AsyncClient(transport=httpx.MockTransport(record))
    return FdcOffFoodDatabase(http, store, fdc_api_key=fdc_key), seen, store


def by_host(fdc: Any, off: Any) -> Handler:
    def handle(request: httpx.Request) -> httpx.Response:
        body = fdc if str(request.url).startswith(FDC_SEARCH) else off
        return body if isinstance(body, httpx.Response) else httpx.Response(200, json=body)

    return handle


async def test_fdc_prefers_reference_rows_with_all_four_macros() -> None:
    db, seen, _ = database(by_host(FDC, OFF))

    match = await db.lookup("Chicken Breasts")

    assert match is not None
    assert (match.source, match.matched_as, match.fdc_id) == ("usda", "Chicken, breast, raw", 2)
    assert match.macros.sodium == 45
    assert seen[0].url.params["query"] == "chicken breast"
    assert seen[0].url.params["dataType"] == "Foundation,SR Legacy,Survey (FNDDS)"


async def test_open_food_facts_answers_when_fdc_has_nothing_and_sodium_becomes_mg() -> None:
    db, _, _ = database(by_host({"foods": []}, OFF))

    match = await db.lookup("baked beans")

    assert match is not None and match.source == "openfoodfacts"
    assert (match.matched_as, match.macros.sodium, match.macros.fiber) == ("Heinz Beanz", 240, 3.7)


async def test_without_an_fdc_key_only_open_food_facts_is_asked() -> None:
    db, seen, _ = database(by_host(FDC, OFF), fdc_key=None)

    await db.lookup("baked beans")

    assert [r.url.host for r in seen] == ["world.openfoodfacts.org"]


async def test_hits_and_confirmed_misses_are_cached_with_their_ttls() -> None:
    db, seen, cache = database(by_host({"foods": []}, {"products": []}))

    assert await db.lookup("unobtainium") is None
    assert await db.lookup("unobtainium") is None
    assert len(seen) == 2  # one FDC and one OFF call, then the cached miss
    assert cache.ttls["nutrition:food:unobtainium"] == MISS_TTL_S

    db2, _, cache2 = database(by_host(FDC, OFF))
    await db2.lookup("chicken")
    assert cache2.ttls["nutrition:food:chicken"] == HIT_TTL_S


async def test_a_cached_hit_round_trips_through_json() -> None:
    cache = MemoryCache()
    db, seen, _ = database(by_host(FDC, OFF), cache=cache)

    first = await db.lookup("chicken")
    second = await db.lookup("chicken")

    assert first == second and len(seen) == 1


async def test_a_database_that_could_not_be_asked_raises_and_is_never_cached() -> None:
    db, seen, cache = database(by_host(httpx.Response(503), httpx.Response(500)))

    with pytest.raises(LookupFailed):
        await db.lookup("leeks")

    assert cache.ttls == {}
    with pytest.raises(LookupFailed):
        await db.lookup("leeks")
    assert len(seen) == 4


async def test_one_source_failing_is_fine_when_the_other_answers() -> None:
    db, _, _ = database(by_host(httpx.Response(503), OFF))

    match = await db.lookup("baked beans")

    assert match is not None and match.source == "openfoodfacts"


async def test_memory_cache_expires_entries() -> None:
    now = [0.0]
    cache = MemoryCache(clock=lambda: now[0])
    await cache.set("k", {"v": 1}, ttl_s=10)

    assert await cache.get("k") == {"v": 1}
    now[0] = 11
    assert await cache.get("k") is None
