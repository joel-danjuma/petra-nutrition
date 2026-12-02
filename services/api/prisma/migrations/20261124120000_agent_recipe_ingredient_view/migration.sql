-- Ingredient lines, one row each, for the agent's hybrid retrieval query.
--
-- Pantry overlap, the allergen and diet exclusions, and trigram matching on
-- ingredient names all test individual lines. `recipe_document_v` has the
-- names only as an aggregated array, which no index can see into; this view
-- is a plain projection of public.recipe_ingredients, so `name %> $q` reaches
-- the existing recipe_ingredients_name_trgm GIN index and `recipe_id = …`
-- reaches the recipeId index.
--
-- Name and position only: amounts, units and notes are not the agent's to
-- read through this view. It is a simple view and so auto-updatable; the
-- role is granted SELECT and nothing else, and prisma/checks/agent-schema.sql
-- fails if that changes or its columns do.
CREATE VIEW agent.recipe_ingredient_v AS
SELECT
  i."recipeId" AS recipe_id,
  i.name,
  i."order"    AS position
FROM public.recipe_ingredients i;

GRANT SELECT ON agent.recipe_ingredient_v TO petra_agent_ro;
