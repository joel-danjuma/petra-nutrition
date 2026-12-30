import { Request, Response } from 'express';
import { mealPlanRequestSchema, type MealSlot } from '@petra/agent-contract';
import { MealPlanService } from '../services/meal-plan';
import { agentClient } from '../services/agent-client';
import {
  buildCallerContext,
  readContextAdditions,
} from '../services/caller-context';
import { NotFoundError, ValidationError } from '../middleware/error';
import { logger } from '../utils/logger';

/**
 * A meal-plan request's own pantry and preferences, as caller-context
 * additions. The body names its pantry `pantryItems` and nests diets under
 * `preferences`; everything else in `preferences` stays in the prompt text.
 */
function mealPlanAdditions(pantryItems: unknown, preferences: unknown) {
  return readContextAdditions({
    ...(preferences && typeof preferences === 'object' ? preferences : {}),
    pantryNames: pantryItems,
  });
}

const PLAN_SLOTS: MealSlot[] = ['breakfast', 'lunch', 'dinner'];

const PROFILE_UNREAD =
  'Your profile could not be read, so allergies and diet were not checked. ' +
  'Check every dish before you cook it.';

/**
 * What the caller typed, as one line of wishes for the planner. The web sends
 * `{ notes }`; the mobile app sends its "Dietary preferences" box as a string.
 */
function planWishes(preferences: unknown, goals: unknown): string | undefined {
  const typed =
    preferences && typeof preferences === 'object'
      ? (preferences as Record<string, unknown>).notes
      : preferences;
  const parts = [typed, goals].filter(
    (p): p is string => typeof p === 'string' && p.trim() !== ''
  );
  return parts.length
    ? parts
        .map(p => p.trim())
        .join('. ')
        .slice(0, 500)
    : undefined;
}

export class MealPlanController {
  private mealPlanService: MealPlanService;

  constructor() {
    this.mealPlanService = new MealPlanService();
  }

  async getMealPlans(req: Request, res: Response) {
    const userId = req.user!.id;

    try {
      const result = await this.mealPlanService.getMealPlans(userId, req.query);

      res.json({
        success: true,
        data: result,
        metadata: { timestamp: new Date().toISOString() },
      });
    } catch (error) {
      logger.error('Failed to get meal plans:', error);
      throw error;
    }
  }

  async getById(req: Request, res: Response) {
    const { id } = req.params;
    const userId = req.user!.id;

    try {
      const mealPlan = await this.mealPlanService.getById(id, userId);

      if (!mealPlan) {
        throw new NotFoundError('Meal plan');
      }

      res.json({
        success: true,
        data: mealPlan,
        metadata: { timestamp: new Date().toISOString() },
      });
    } catch (error) {
      logger.error('Failed to get meal plan:', error);
      throw error;
    }
  }

  async create(req: Request, res: Response) {
    const userId = req.user!.id;

    try {
      const mealPlan = await this.mealPlanService.create({ ...req.body, userId });

      logger.info('Meal plan created', { userId, mealPlanId: mealPlan.id });

      res.status(201).json({
        success: true,
        data: mealPlan,
        metadata: { timestamp: new Date().toISOString() },
      });
    } catch (error) {
      logger.error('Failed to create meal plan:', error);
      throw error;
    }
  }

  async update(req: Request, res: Response) {
    const { id } = req.params;
    const userId = req.user!.id;

    try {
      const mealPlan = await this.mealPlanService.update(id, userId, req.body);

      if (!mealPlan) {
        throw new NotFoundError('Meal plan');
      }

      logger.info('Meal plan updated', { userId, mealPlanId: id });

      res.json({
        success: true,
        data: mealPlan,
        metadata: { timestamp: new Date().toISOString() },
      });
    } catch (error) {
      logger.error('Failed to update meal plan:', error);
      throw error;
    }
  }

  async delete(req: Request, res: Response) {
    const { id } = req.params;
    const userId = req.user!.id;

    try {
      const deleted = await this.mealPlanService.delete(id, userId);

      if (!deleted) {
        throw new NotFoundError('Meal plan');
      }

      logger.info('Meal plan deleted', { userId, mealPlanId: id });

      res.json({
        success: true,
        data: { message: 'Meal plan deleted successfully' },
        metadata: { timestamp: new Date().toISOString() },
      });
    } catch (error) {
      logger.error('Failed to delete meal plan:', error);
      throw error;
    }
  }

  async generateMealPlan(req: Request, res: Response) {
    const userId = req.user!.id;
    const { preferences, pantryItems, goals } = req.body;

    const parsedDays = mealPlanRequestSchema.shape.days.safeParse(
      req.body.days ?? 1
    );
    if (!parsedDays.success) {
      throw new ValidationError('days must be a whole number from 1 to 14');
    }
    const days = parsedDays.data;

    const isPremium = req.user!.subscriptionTier === 'PREMIUM';
    if (days > 1 && !isPremium) {
      throw new ValidationError('Multi-day meal plan generation requires a Premium subscription');
    }

    try {
      // The request's pantry and diet ride along as additions: they can add
      // to the profile, never stand in for it. The mobile box is labelled
      // "Dietary preferences", so what is typed there counts as a diet too.
      const { context } = await buildCallerContext(
        req.user!,
        mealPlanAdditions(
          pantryItems,
          typeof preferences === 'string'
            ? { dietaryRestrictions: preferences.split(',') }
            : preferences
        )
      );
      const profile = context.userPreferences as
        | { householdSize?: number | null; cuisinePreferences?: string[] }
        | undefined;

      // The planning endpoint, not a chat message asking for JSON: the agent
      // checks every meal against the allergies and diets before answering.
      const plan = await agentClient.generateMealPlan({
        days,
        slots: PLAN_SLOTS,
        servings: Math.min(12, Math.max(1, profile?.householdSize ?? 2)),
        pantry: context.pantryNames,
        allergies: context.allergies,
        dietaryRestrictions: context.dietaryRestrictions,
        healthGoals: context.healthGoals,
        cuisinePreferences: profile?.cuisinePreferences ?? [],
        notes: planWishes(preferences, goals),
        ownerId: userId,
      });

      const recipes = await this.mealPlanService.recipeCards(
        plan.days.flatMap(d => d.meals.flatMap(m => m.recipeId ?? []))
      );
      // `GeneratedMealPlan` in @petra/shared is this shape, for the clients.
      const data = {
        days: plan.days.map(d => ({
          day: d.day,
          meals: d.meals.map(m => ({
            ...m,
            recipe: (m.recipeId && recipes.get(m.recipeId)) || null,
          })),
        })),
        notes: plan.notes,
        compromises: context.profileUnavailable
          ? [PROFILE_UNREAD, ...plan.compromises]
          : plan.compromises,
      };

      logger.info('Meal plan generated via AI', { userId, days });

      res.json({
        success: true,
        data,
        metadata: { timestamp: new Date().toISOString() },
      });
    } catch (error) {
      logger.error('Failed to generate meal plan:', error);
      throw error;
    }
  }

  async quickSuggestion(req: Request, res: Response) {
    const { mealType, pantryItems, preferences } = req.body;

    try {
      const messages = [
        {
          role: 'user' as const,
          content: `Suggest a quick ${mealType || 'meal'} recipe${pantryItems?.length ? ` using: ${pantryItems.join(', ')}` : ''}${preferences ? ` with preferences: ${JSON.stringify(preferences)}` : ''}. Keep it simple and practical.`,
        },
      ];

      const aiResponse = await agentClient.chat({
        messages,
        ...(await buildCallerContext(
          req.user!,
          mealPlanAdditions(pantryItems, preferences)
        )),
      });

      res.json({
        success: true,
        data: {
          content: aiResponse.content,
          suggestions: aiResponse.suggestions,
        },
        metadata: { timestamp: new Date().toISOString() },
      });
    } catch (error) {
      logger.error('Failed to get quick meal suggestion:', error);
      throw error;
    }
  }

  async duplicate(req: Request, res: Response) {
    const { id } = req.params;
    const userId = req.user!.id;

    try {
      const mealPlan = await this.mealPlanService.duplicate(id, userId);

      if (!mealPlan) {
        throw new NotFoundError('Meal plan');
      }

      logger.info('Meal plan duplicated', { userId, originalId: id, newId: mealPlan.id });

      res.status(201).json({
        success: true,
        data: mealPlan,
        metadata: { timestamp: new Date().toISOString() },
      });
    } catch (error) {
      logger.error('Failed to duplicate meal plan:', error);
      throw error;
    }
  }

  async saveAsTemplate(req: Request, res: Response) {
    const { id } = req.params;
    const userId = req.user!.id;

    try {
      const mealPlan = await this.mealPlanService.saveAsTemplate(id, userId);

      if (!mealPlan) {
        throw new NotFoundError('Meal plan');
      }

      logger.info('Meal plan saved as template', { userId, mealPlanId: id });

      res.json({
        success: true,
        data: mealPlan,
        metadata: { timestamp: new Date().toISOString() },
      });
    } catch (error) {
      logger.error('Failed to save meal plan as template:', error);
      throw error;
    }
  }

  async getNutritionSummary(req: Request, res: Response) {
    const { id } = req.params;
    const userId = req.user!.id;

    try {
      const summary = await this.mealPlanService.getNutritionSummary(id, userId);

      if (!summary) {
        throw new NotFoundError('Meal plan');
      }

      res.json({
        success: true,
        data: summary,
        metadata: { timestamp: new Date().toISOString() },
      });
    } catch (error) {
      logger.error('Failed to get nutrition summary:', error);
      throw error;
    }
  }
}
