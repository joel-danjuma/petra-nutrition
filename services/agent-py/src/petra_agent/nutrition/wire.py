"""``Breakdown`` to the contract's camelCase ``NutritionBreakdown``, at the HTTP edge."""

from petra_agent import contract
from petra_agent.nutrition.analyse import Breakdown


def breakdown_to_contract(breakdown: Breakdown) -> contract.NutritionBreakdown:
    n = breakdown.per_serving
    return contract.NutritionBreakdown(
        perServing=contract.NutritionFacts(
            calories=n.calories,
            protein=n.protein,
            carbs=n.carbs,
            fat=n.fat,
            fiber=n.fiber,
            sugar=n.sugar,
            sodium=n.sodium,
        ),
        servings=breakdown.servings,
        confidence=contract.Confidence(breakdown.confidence),
        items=[
            contract.NutritionProvenance(
                ingredient=item.ingredient,
                grams=None if item.grams is None else contract.Grams(item.grams),
                source=contract.Source(item.source),
                matchedAs=item.matched_as,
                fdcId=item.fdc_id,
                foodCode=item.food_code,
                matchConfidence=item.match_confidence,
                datasetVersion=item.dataset_version,
                reason=None if item.reason is None else contract.Reason(item.reason),
                assumption=item.assumption,
            )
            for item in breakdown.items
        ],
        estimated=breakdown.estimated,
        calculation=breakdown.calculation,
        datasets=list(breakdown.datasets),
    )
