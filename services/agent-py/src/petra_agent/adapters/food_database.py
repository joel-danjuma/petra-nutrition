"""``FoodDatabase`` over USDA FoodData Central, then Open Food Facts, cached.

A port of services/agent/src/nutrition/foods.ts (UsdaFoodDatabase), with the
negative-cache bug fixed (KI-23): a lookup that could not be answered raises
``LookupFailed`` and is never cached as "no such food".

- FoodData Central first, only when FDC_API_KEY is set: reference data types
  only (Foundation, SR Legacy, Survey). Of the rows with all four macros, the
  one whose description best names the ingredient (``match_confidence``) wins,
  data type breaking ties. Ranking by data type alone matched "chickpeas" to
  "Chickpeas, puffed".
- Open Food Facts when FDC has nothing good enough: the best-named product with
  all four macros per 100 g; its sodium is in grams and becomes milligrams.
- The best candidate is returned even under ``MIN_MATCH_CONFIDENCE``, with its
  score: ``analyse`` rejects it, and the provenance shows what was rejected.
- A hit is cached for a day, a confirmed miss for an hour, keyed on the
  normalised name and wrapped so a cached miss differs from no entry. A weak
  candidate found while a source was down is not cached: the source that
  failed might have had a good one.
"""

import math
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Any, Literal

import httpx
from pydantic import BaseModel, ValidationError

from petra_agent.log import get_logger
from petra_agent.nutrition.matching import MIN_MATCH_CONFIDENCE, match_confidence
from petra_agent.nutrition.staples import normalise_food_key
from petra_agent.ports import Cache, FoodDatabase, FoodMacros, FoodMatch, JsonValue, LookupFailed

log = get_logger(__name__)

FDC_SEARCH = "https://api.nal.usda.gov/fdc/v1/foods/search"
OFF_SEARCH = "https://world.openfoodfacts.org/cgi/search.pl"
TIMEOUT_S = 8.0
HIT_TTL_S = 24 * 3600
MISS_TTL_S = 3600
# Bumped when a cached match's shape or selection changes, so old entries are
# not read as new ones.
CACHE_PREFIX = "nutrition:food:v2:"

# FoodData Central nutrient ids.
FDC_NUTRIENTS = {
    1008: "calories",
    1003: "protein",
    1005: "carbs",
    1004: "fat",
    1079: "fiber",
    2000: "sugar",
    1093: "sodium",
}
# Reference rows before branded: "chicken breast" against Branded finds a ready meal.
DATA_TYPE_RANK = {"Foundation": 0, "SR Legacy": 1, "SR-Legacy": 1, "Survey": 2, "Branded": 9}


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value) if math.isfinite(value) else None


def macros_from_fdc(food: dict[str, Any]) -> FoodMacros | None:
    found: dict[str, float] = {}
    for nutrient in food.get("foodNutrients") or []:
        raw_id = nutrient.get("nutrientId", nutrient.get("nutrientNumber"))
        try:
            nutrient_id = int(raw_id)
        except (TypeError, ValueError):
            continue
        name = FDC_NUTRIENTS.get(nutrient_id)
        value = _number(nutrient.get("value"))
        if name is not None and value is not None:
            found[name] = value
    # The four macros are the contract; a zero for a missing one understates the dish.
    if not {"calories", "protein", "carbs", "fat"} <= set(found):
        return None
    return FoodMacros(**found)


def macros_from_off(nutriments: dict[str, Any]) -> FoodMacros | None:
    calories = _number(nutriments.get("energy-kcal_100g"))
    protein = _number(nutriments.get("proteins_100g"))
    carbs = _number(nutriments.get("carbohydrates_100g"))
    fat = _number(nutriments.get("fat_100g"))
    if calories is None or protein is None or carbs is None or fat is None:
        return None
    sodium_g = _number(nutriments.get("sodium_100g"))
    return FoodMacros(
        calories,
        protein,
        carbs,
        fat,
        fiber=_number(nutriments.get("fiber_100g")),
        sugar=_number(nutriments.get("sugars_100g")),
        sodium=None if sodium_g is None else sodium_g * 1000,
    )


class _CachedMacros(BaseModel):
    calories: float
    protein: float
    carbs: float
    fat: float
    fiber: float | None = None
    sugar: float | None = None
    sodium: float | None = None


class _CachedMatch(BaseModel):
    macros: _CachedMacros
    source: Literal["usda", "openfoodfacts"]
    matched_as: str
    fdc_id: int | None = None
    food_code: str | None = None
    confidence: float
    dataset_version: str


class _Envelope(BaseModel):
    """Wrapped, so a cached "no such food" differs from no entry at all."""

    match: _CachedMatch | None


def _encode(match: FoodMatch | None) -> JsonValue:
    if match is None:
        envelope = _Envelope(match=None)
    else:
        envelope = _Envelope(
            match=_CachedMatch(
                macros=_CachedMacros(**asdict(match.macros)),
                source=match.source,
                matched_as=match.matched_as,
                fdc_id=match.fdc_id,
                food_code=match.food_code,
                confidence=match.confidence,
                dataset_version=match.dataset_version,
            )
        )
    encoded: JsonValue = envelope.model_dump(mode="json")
    return encoded


def _decode(value: JsonValue) -> _Envelope | None:
    """The cached envelope, or None when there is no usable entry."""
    if value is None:
        return None
    try:
        return _Envelope.model_validate(value)
    except ValidationError:
        return None


def _match(cached: _CachedMatch) -> FoodMatch:
    return FoodMatch(
        FoodMacros(**cached.macros.model_dump()),
        cached.source,
        cached.matched_as,
        cached.fdc_id,
        cached.food_code,
        cached.confidence,
        cached.dataset_version,
    )


def fdc_dataset_version(food: dict[str, Any]) -> str:
    """ "FDC SR Legacy 2019-04-01": the data type and the row's publication date."""
    data_type = str(food.get("dataType") or "unknown type")
    published = food.get("publishedDate") or food.get("publicationDate")
    return f"FDC {data_type} {published}" if published else f"FDC {data_type}"


def off_dataset_version(product: dict[str, Any]) -> str:
    """Open Food Facts is not versioned; a product's last edit is the closest thing."""
    stamp = _number(product.get("last_modified_t"))
    if stamp is None:
        return "Open Food Facts"
    day = datetime.fromtimestamp(stamp, tz=UTC).date().isoformat()
    return f"Open Food Facts, product updated {day}"


def _better(a: FoodMatch | None, b: FoodMatch | None) -> FoodMatch | None:
    if a is None or (b is not None and b.confidence > a.confidence):
        return b
    return a


class FdcOffFoodDatabase(FoodDatabase):
    def __init__(self, http: httpx.AsyncClient, cache: Cache, *, fdc_api_key: str | None) -> None:
        self._http = http
        self._cache = cache
        self._fdc_api_key = fdc_api_key

    async def lookup(self, ingredient_name: str) -> FoodMatch | None:
        key = normalise_food_key(ingredient_name)
        if not key:
            return None
        cache_key = f"{CACHE_PREFIX}{key}"
        cached = _decode(await self._cache.get(cache_key))
        if cached is not None:
            return None if cached.match is None else _match(cached.match)

        failed = False
        match: FoodMatch | None = None
        if self._fdc_api_key:
            try:
                match = await self._from_fdc(key, self._fdc_api_key)
            except httpx.HTTPError as error:
                failed = True
                log.warning("FoodData Central lookup failed", error=type(error).__name__)
        if match is None or match.confidence < MIN_MATCH_CONFIDENCE:
            try:
                match = _better(match, await self._from_open_food_facts(key))
            except httpx.HTTPError as error:
                failed = True
                log.warning("Open Food Facts lookup failed", error=type(error).__name__)

        if failed and (match is None or match.confidence < MIN_MATCH_CONFIDENCE):
            # Not "no such food": we could not ask everyone, and the source
            # that failed might have had a good match. Never cached (KI-23).
            raise LookupFailed(f"no food database answered for {key!r}")
        await self._cache.set(cache_key, _encode(match), HIT_TTL_S if match else MISS_TTL_S)
        return match

    async def _from_fdc(self, query: str, api_key: str) -> FoodMatch | None:
        response = await self._http.get(
            FDC_SEARCH,
            params={
                "api_key": api_key,
                "query": query,
                "pageSize": 10,
                "dataType": "Foundation,SR Legacy,Survey (FNDDS)",
            },
            timeout=TIMEOUT_S,
        )
        response.raise_for_status()
        best: tuple[float, int, FoodMatch] | None = None
        for food in response.json().get("foods") or []:
            macros = macros_from_fdc(food)
            if macros is None:
                continue
            description = str(food.get("description") or query)
            confidence = match_confidence(query, description)
            rank = DATA_TYPE_RANK.get(food.get("dataType") or "", 5)
            code = food.get("foodCode")
            candidate = FoodMatch(
                macros,
                "usda",
                description,
                food.get("fdcId"),
                None if code in (None, "") else str(code),
                confidence,
                fdc_dataset_version(food),
            )
            # Best named first; among equals, reference data before survey data.
            if best is None or (confidence, -rank) > (best[0], -best[1]):
                best = (confidence, rank, candidate)
        return None if best is None else best[2]

    async def _from_open_food_facts(self, query: str) -> FoodMatch | None:
        response = await self._http.get(
            OFF_SEARCH,
            params={
                "search_terms": query,
                "search_simple": 1,
                "action": "process",
                "json": 1,
                "page_size": 5,
            },
            timeout=TIMEOUT_S,
        )
        response.raise_for_status()
        best: FoodMatch | None = None
        for product in response.json().get("products") or []:
            macros = macros_from_off(product.get("nutriments") or {})
            if macros is None:
                continue
            # Product names are often brands ("Heinz Beanz"); the generic name
            # usually says what the food is.
            names = [n for n in (product.get("product_name"), product.get("generic_name")) if n]
            scored = [(match_confidence(query, str(n)), str(n)) for n in names] or [(0.0, query)]
            confidence, _ = max(scored)
            code = product.get("code")
            candidate = FoodMatch(
                macros,
                "openfoodfacts",
                str(names[0]) if names else query,
                None,
                None if code in (None, "") else str(code),
                confidence,
                off_dataset_version(product),
            )
            best = _better(best, candidate)
        return best
