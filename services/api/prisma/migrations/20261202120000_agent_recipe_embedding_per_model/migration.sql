-- One embedding per recipe per model, rather than one per recipe.
--
-- A vector is only comparable with vectors from the same model and the same
-- embedded text, and the agent's search already filters on model_id. Keying
-- rows by (recipe_id, model_id) lets several coexist: a replacement model can
-- be indexed beside the live one and switched to once complete, and the
-- retrieval eval indexes its embedding-text variants under their own model ids
-- (for example 'sentence-transformers/all-MiniLM-L6-v2#title-ingredients')
-- without touching production's rows.
--
-- The constraint keeps its name, so the cleanup guard in
-- 20261119120000_agent_schema_recipe_embedding still recognises it. recipe_id
-- leads the key, so lookups by recipe and the cascading foreign key keep an
-- index.
ALTER TABLE agent.recipe_embedding DROP CONSTRAINT recipe_embedding_pkey;
ALTER TABLE agent.recipe_embedding
  ADD CONSTRAINT recipe_embedding_pkey PRIMARY KEY (recipe_id, model_id);
