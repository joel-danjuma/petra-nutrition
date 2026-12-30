"""The /v1 routes the API's agent-client calls, at the same paths as the TypeScript agent.

Each validates its body against the contract, so a mismatch is a 400 today.
Handlers land one by one; until then each answers 501.
"""

from typing import Any

from fastapi import APIRouter, Depends, Request

from petra_agent import contract
from petra_agent.auth import require_internal_key
from petra_agent.chat.graph import run_chat_turn
from petra_agent.chat.nodes import ChatDeps
from petra_agent.chat.stream import ChatEventStream
from petra_agent.chat.turn import DEFAULT_MAX_RETRIEVED, ComposedRecipe, Message, Reply, Turn
from petra_agent.enrich import RecipeToEnrich, enrich_recipe, grounded_nutrition
from petra_agent.errors import AgentError
from petra_agent.meal_plan import PlanRequest, generate_meal_plan
from petra_agent.nutrition.analyse import IngredientLine
from petra_agent.nutrition.wire import breakdown_to_contract
from petra_agent.ports import Image
from petra_agent.prompt_store import PROMPTS
from petra_agent.retrieval import RecipeRetrieval, RetrievalRequest, RetrievedRecipe
from petra_agent.runtime import runtime
from petra_agent.vision import ImageError, decode_image, read_receipt, recognise_item

router = APIRouter(prefix="/v1", dependencies=[Depends(require_internal_key)])


def _not_implemented(route: str) -> AgentError:
    return AgentError(501, "NOT_IMPLEMENTED", f"{route} is not implemented yet")


@router.post("/chat", response_model=None)
async def chat(body: contract.ChatRequest, request: Request) -> dict[str, Any]:
    reply = await run_chat_turn(_turn(body), _chat_deps(request))
    return {"success": True, "data": _chat_response(reply)}


def _chat_deps(request: Request) -> ChatDeps:
    current = runtime(request)
    return ChatDeps(
        retrieval=RecipeRetrieval(current.clients.retriever, current.ready_embedder),
        models=current.models,
        prompts=PROMPTS,
        foods=current.foods,
    )


def _chat_response(reply: Reply) -> dict[str, Any]:
    response = contract.ChatResponse(
        content=reply.content,
        type=contract.ChatResponseType(reply.type),
        recipeId=reply.recipe_id,
        recipeIds=list(reply.recipe_ids) or None,
        generatedRecipe=None if reply.recipe is None else _generated_recipe(reply.recipe),
        nutrition=None if reply.nutrition is None else breakdown_to_contract(reply.nutrition),
        assumptions=list(reply.assumptions),
        model=reply.model_id,
        tokensUsed=reply.tokens_used,
        compromises=list(reply.compromises),
    )
    # zod's .optional() rejects null, so absent fields are left out.
    return response.model_dump(mode="json", exclude_none=True)


def _generated_recipe(recipe: ComposedRecipe) -> contract.GeneratedRecipe:
    # Through validation, not field by field: the contract's own bounds apply.
    return contract.GeneratedRecipe.model_validate(
        {
            "title": recipe.title,
            "description": recipe.description,
            "cuisine": recipe.cuisine,
            "servings": recipe.servings,
            "prepTime": recipe.prep_time,
            "cookTime": recipe.cook_time,
            "difficulty": recipe.difficulty,
            "ingredients": [
                {
                    "name": i.name,
                    "amount": i.amount,
                    "unit": i.unit,
                    "notes": i.notes,
                    "staple": i.staple,
                }
                for i in recipe.ingredients
            ],
            "instructions": [
                {"step": s.step, "instruction": s.instruction, "duration": s.duration, "tip": s.tip}
                for s in recipe.steps
            ],
            "safetyNote": recipe.safety_note,
            "zeroWasteNote": recipe.zero_waste_note,
            "inspiredBy": list(recipe.inspired_by),
        }
    )


def _turn(body: contract.ChatRequest) -> Turn:
    context = body.context or contract.AgentContext()
    options = body.options or contract.Options()
    return Turn(
        messages=tuple(Message(m.role.value, m.content) for m in body.messages),
        user_id=body.user.id,
        pantry_names=tuple(context.pantryNames),
        current_pantry_items=tuple(context.currentPantryItems),
        allergies=tuple(context.allergies),
        diets=tuple(context.dietaryRestrictions),
        health_goals=tuple(context.healthGoals),
        profile_unavailable=bool(context.profileUnavailable),
        max_retrieved=(
            DEFAULT_MAX_RETRIEVED if options.maxRetrieved is None else options.maxRetrieved
        ),
        thread_id=options.threadId,
    )


@router.post("/chat/stream", response_model=None)
async def chat_stream(body: contract.ChatRequest, request: Request) -> ChatEventStream:
    deps = _chat_deps(request)
    turn = _turn(body)

    async def run() -> dict[str, Any]:
        return _chat_response(await run_chat_turn(turn, deps))

    return ChatEventStream(run, thread_id=turn.thread_id)


@router.post("/recipes/retrieve", response_model=None)
async def retrieve(body: contract.RetrieveRequest, request: Request) -> dict[str, Any]:
    current = runtime(request)
    retrieval = RecipeRetrieval(current.clients.retriever, current.ready_embedder)
    found = await retrieval.search(
        RetrievalRequest(
            query=body.query,
            pantry=tuple(body.pantry),
            allergies=tuple(body.allergies),
            diets=tuple(body.dietaryRestrictions),
            limit=body.limit,
            owner_id=body.ownerId,
        )
    )
    response = contract.RetrieveResponse(recipes=[_retrieved(r) for r in found])
    return {"success": True, "data": response.model_dump(mode="json")}


def _retrieved(recipe: RetrievedRecipe) -> contract.RetrievedRecipe:
    return contract.RetrievedRecipe(
        id=recipe.id,
        title=recipe.title,
        imageUrl=recipe.image_url,
        cuisine=recipe.cuisine,
        totalTime=recipe.total_time,
        servings=recipe.servings,
        dietaryTags=list(recipe.dietary_tags),
        matched=list(recipe.matched),
        missing=list(recipe.missing),
        coverage=recipe.coverage,
        score=recipe.score,
        reasons=list(recipe.reasons),
    )


@router.post("/recipes/enrich", response_model=None)
async def enrich(body: contract.EnrichRecipeRequest, request: Request) -> dict[str, Any]:
    current = runtime(request)
    result = await enrich_recipe(
        RecipeToEnrich(
            title=body.title,
            cuisine=body.cuisine,
            servings=body.servings,
            ingredients=tuple(IngredientLine(i.name, i.amount, i.unit) for i in body.ingredients),
            instructions=tuple((s.step, s.instruction) for s in body.instructions),
        ),
        current.models,
        current.foods,
    )
    n, breakdown = result.nutrition, result.breakdown
    response = contract.EnrichRecipeResponse(
        prepTime=result.prep_time,
        cookTime=result.cook_time,
        difficulty=contract.Difficulty(result.difficulty),
        nutrition=None
        if n is None or breakdown is None
        else contract.Nutrition(
            calories=n.calories,
            protein=n.protein,
            carbs=n.carbs,
            fat=n.fat,
            fiber=n.fiber,
            sugar=n.sugar,
            sodium=n.sodium,
            estimated=breakdown.estimated,
        ),
        nutritionBreakdown=None if breakdown is None else breakdown_to_contract(breakdown),
        safetyNote=result.safety_note,
        zeroWasteNote=result.zero_waste_note,
        stepTips=[contract.StepTip(step=t.step, tip=t.tip) for t in result.step_tips],
    )
    data = response.model_dump(mode="json", exclude_none=True)
    # Null is the answer when nothing could be matched, not an omission.
    data["nutrition"] = None if response.nutrition is None else data["nutrition"]
    return {"success": True, "data": data}


@router.post("/recipes/nutrition", response_model=None)
async def recipe_nutrition(
    body: contract.RecipeNutritionRequest, request: Request
) -> dict[str, Any]:
    """The grounded calculation alone: what the API's nutrition backfill calls."""
    current = runtime(request)
    breakdown = await grounded_nutrition(
        RecipeToEnrich(
            title="",
            cuisine=None,
            servings=body.servings,
            ingredients=tuple(IngredientLine(i.name, i.amount, i.unit) for i in body.ingredients),
            instructions=(),
        ),
        current.models,
        current.foods,
    )
    if breakdown is None:
        raise AgentError(503, "NUTRITION_UNAVAILABLE", "Nutrition could not be calculated")
    response = contract.RecipeNutritionResponse(breakdown=breakdown_to_contract(breakdown))
    return {"success": True, "data": response.model_dump(mode="json", exclude_none=True)}


@router.post("/meal-plans/generate", response_model=None)
async def meal_plan(body: contract.MealPlanRequest, request: Request) -> dict[str, Any]:
    current = runtime(request)
    plan = await generate_meal_plan(
        PlanRequest(
            days=body.days,
            slots=tuple(dict.fromkeys(s.value for s in body.slots)),
            servings=body.servings,
            pantry=tuple(body.pantry),
            allergies=tuple(body.allergies),
            diets=tuple(body.dietaryRestrictions),
            health_goals=tuple(body.healthGoals),
            cuisines=tuple(body.cuisinePreferences),
            notes=body.notes,
            owner_id=body.ownerId,
        ),
        RecipeRetrieval(current.clients.retriever, current.ready_embedder),
        current.models,
    )
    response = contract.MealPlanResponse(
        days=[
            contract.MealPlanDay(
                day=day.day,
                meals=[
                    contract.PlannedMeal(
                        slot=contract.MealSlot(m.slot),
                        title=m.title,
                        description=m.description,
                        recipeId=m.recipe_id,
                        ingredients=list(m.ingredients),
                        prepMinutes=m.prep_minutes,
                    )
                    for m in day.meals
                ],
            )
            for day in plan.days
        ],
        notes=list(plan.notes),
    )
    return {"success": True, "data": response.model_dump(mode="json", exclude_none=True)}


def _image(payload: str) -> Image:
    try:
        return decode_image(payload)
    except ImageError as error:
        raise AgentError(400, "INVALID_IMAGE", str(error)) from error


@router.post("/vision/pantry-items", response_model=None)
async def pantry_items(body: contract.VisionRequest, request: Request) -> dict[str, Any]:
    item = await recognise_item(runtime(request).vision, _image(body.image), body.context)
    return {"success": True, "data": item.model_dump(mode="json", exclude_none=True)}


@router.post("/vision/receipt", response_model=None)
async def receipt(body: contract.ReceiptRequest, request: Request) -> dict[str, Any]:
    result = await read_receipt(runtime(request).vision, _image(body.image))
    return {"success": True, "data": result.model_dump(mode="json", exclude_none=True)}


@router.post("/index/rebuild", response_model=None)
async def rebuild(body: contract.IndexRebuildRequest | None = None) -> None:
    # An empty body is allowed, as in the TypeScript agent.
    raise _not_implemented("/v1/index/rebuild")
