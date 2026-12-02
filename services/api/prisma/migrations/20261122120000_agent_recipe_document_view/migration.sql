-- What the agent's indexer embeds a recipe from.
--
-- `recipe_search_v` carries no ingredients or instructions, and petra_agent_ro
-- can read nothing in `public`, so without this the indexer could not build a
-- recipe's text. One row per recipe: the text-bearing recipe columns, plus its
-- ingredient names and instruction steps as ordered arrays. Which of those the
-- embedding actually uses, and how much of the instructions, is the agent's
-- configuration, not this view's.
--
-- Correlated subqueries rather than a join and GROUP BY, so a keyset page
-- (`WHERE id > $1 ORDER BY id LIMIT n`) walks the recipes primary key and
-- aggregates only the rows it returns, using the existing recipeId indexes.
--
-- Not auto-updatable (aggregates), and granted SELECT only. The check in
-- prisma/checks/agent-schema.sql pins its columns.
CREATE VIEW agent.recipe_document_v AS
SELECT
  r.id,
  r.title,
  r.description,
  r.cuisine,
  r."dietaryTags" AS dietary_tags,
  COALESCE(
    (SELECT array_agg(i.name ORDER BY i."order", i.id)
     FROM public.recipe_ingredients i
     WHERE i."recipeId" = r.id),
    '{}'
  ) AS ingredient_names,
  COALESCE(
    (SELECT array_agg(s.instruction ORDER BY s.step, s.id)
     FROM public.recipe_instructions s
     WHERE s."recipeId" = r.id),
    '{}'
  ) AS instructions
FROM public.recipes r;

GRANT SELECT ON agent.recipe_document_v TO petra_agent_ro;
