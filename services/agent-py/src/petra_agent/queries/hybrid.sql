-- Hybrid recipe retrieval: three ranked signals, fused by Reciprocal Rank
-- Fusion, and the fused recipes hydrated, in one round trip.
--
--   eligible   visibility, then the allergen and diet exclusions
--   pantry     share of a recipe's ingredients the pantry covers
--   lexical    pg_trgm similarity of the query to title, ingredients, cuisine
--   semantic   cosine distance to the query embedding, through HNSW
--   fused      sum(1.0 / (60 + rank)) per recipe across the signals
--
-- Run by adapters/pg_retriever.py through psycopg, so placeholders are
-- named psycopg placeholders and a literal percent sign is written twice:
-- the trigram operator below appears doubled for that reason. Every value
-- arrives as a bound parameter; nothing from a request is ever spliced in.
--
-- Each signal reads `eligible`, so the exclusions apply before ROW_NUMBER()
-- ranks anything: a blocked recipe never holds a rank, and the safe recipe
-- behind it ranks first rather than second. `eligible` is NOT MATERIALIZED,
-- so the planner folds it into each signal and can still use that signal's
-- index.
--
-- Each signal cuts itself to per_signal rows inside, with ORDER BY and LIMIT,
-- and numbers them outside. The inner LIMIT is what lets the semantic signal
-- be an HNSW index scan; a window over every row would not be.
--
-- A signal with no input is switched off by its parameter being NULL or
-- empty, which Postgres evaluates once, before scanning anything. Both
-- extensions must be installed; the API's migrations install them.
--
-- Reads only the agent views and agent.recipe_embedding, so it runs with
-- nothing more than petra_agent_ro's grants.
--
-- Parameters:
--   owner         text     caller's user id, or NULL: sees public recipes only
--   blocked       text     whole-word regex of blocked terms, or NULL
--   term_items    int[]    pantry: which term list each pattern belongs to
--   term_patterns text[]   pantry: one whole-word regex per term
--   term_counts   int[]    pantry: how many terms that pattern's list has
--   text          text     lexical query, or NULL
--   vector        text     query embedding in pgvector's text form, or NULL
--   model         text     the model that produced it
--   per_signal    int      candidates each signal contributes
--   limit         int      fused recipes returned

WITH eligible AS NOT MATERIALIZED (
    SELECT v.id, v.title, v.cuisine, v.rating
    FROM agent.recipe_search_v v
    WHERE (v.is_public OR v.created_by_id = %(owner)s::text)
      AND (
        %(blocked)s::text IS NULL
        OR (
          v.title !~* %(blocked)s::text
          AND NOT EXISTS (
            SELECT 1 FROM agent.recipe_ingredient_v b
            WHERE b.recipe_id = v.id AND b.name ~* %(blocked)s::text
          )
        )
      )
),

-- An ingredient line is covered when, for some term list, every one of that
-- list's patterns matches it. That is worked out per distinct name, one
-- pattern at a time. Postgres caches only 32 compiled regexes, and a real
-- pantry has well over a hundred: testing every pattern against each line in
-- turn recompiles all of them for every line, which took longer than the
-- statement timeout on a library of 799 recipes. The LATERAL makes patterns
-- the outer loop whatever the planner would choose, and OFFSET 0 stops it
-- from flattening that away, so each pattern is compiled once.
pantry_names AS MATERIALIZED (
    SELECT DISTINCT i.name
    FROM agent.recipe_ingredient_v i
    WHERE cardinality(%(term_patterns)s::text[]) > 0
),

pattern_matches AS MATERIALIZED (
    SELECT p.pattern, m.name
    FROM (SELECT DISTINCT pattern FROM unnest(%(term_patterns)s::text[]) AS u(pattern)) p
    CROSS JOIN LATERAL (
        SELECT n.name FROM pantry_names n WHERE n.name ~* p.pattern OFFSET 0
    ) m
),

covered_names AS MATERIALIZED (
    SELECT DISTINCT m.name
    FROM unnest(
           %(term_items)s::int[],
           %(term_patterns)s::text[],
           %(term_counts)s::int[]
         ) AS t(item, pattern, terms)
    JOIN pattern_matches m ON m.pattern = t.pattern
    GROUP BY m.name, t.item, t.terms
    HAVING count(*) = t.terms
),

pantry AS (
    SELECT id, ROW_NUMBER() OVER (ORDER BY coverage DESC, rating DESC NULLS LAST, id) AS rank
    FROM (
        SELECT e.id, e.rating,
               count(DISTINCT lower(i.name)) FILTER (WHERE c.name IS NOT NULL)::float8
                 / count(DISTINCT lower(i.name)) AS coverage
        FROM eligible e
        JOIN agent.recipe_ingredient_v i ON i.recipe_id = e.id
        LEFT JOIN covered_names c ON c.name = i.name
        WHERE cardinality(%(term_patterns)s::text[]) > 0
        GROUP BY e.id, e.rating
        HAVING bool_or(c.name IS NOT NULL)
        ORDER BY coverage DESC, e.rating DESC NULLS LAST, e.id
        LIMIT %(per_signal)s::int
    ) scored
),

-- The doubled operator is pg_trgm's word-similarity match, which the trigram
-- GIN indexes on recipes.title and recipe_ingredients.name serve through the
-- views.
lexical AS (
    SELECT id, ROW_NUMBER() OVER (ORDER BY score DESC, rating DESC NULLS LAST, id) AS rank
    FROM (
        SELECT e.id, e.rating,
               GREATEST(
                 similarity(e.title, %(text)s::text) * 2,
                 COALESCE((
                   SELECT max(similarity(i.name, %(text)s::text))
                   FROM agent.recipe_ingredient_v i WHERE i.recipe_id = e.id
                 ), 0),
                 COALESCE(similarity(e.cuisine, %(text)s::text) * 0.5, 0)
               ) AS score
        FROM eligible e
        WHERE %(text)s::text IS NOT NULL
          AND (
            e.title %%> %(text)s::text
            OR EXISTS (
              SELECT 1 FROM agent.recipe_ingredient_v i
              WHERE i.recipe_id = e.id AND i.name %%> %(text)s::text
            )
          )
        ORDER BY score DESC, e.rating DESC NULLS LAST, e.id
        LIMIT %(per_signal)s::int
    ) scored
),

-- Vectors from different models are not comparable, so a row embedded with
-- any other model is invisible here rather than merely inaccurate.
semantic AS (
    SELECT id, ROW_NUMBER() OVER (ORDER BY distance, id) AS rank
    FROM (
        SELECT e.id, x.embedding <=> %(vector)s::vector AS distance
        FROM agent.recipe_embedding x
        JOIN eligible e ON e.id = x.recipe_id
        WHERE %(vector)s::text IS NOT NULL
          AND x.model_id = %(model)s::text
        ORDER BY distance
        LIMIT %(per_signal)s::int
    ) nearest
),

-- 60 is RRF's k. ROW_NUMBER() is 1-based, so one signal's best is 1/61.
fused AS (
    SELECT id,
           sum(1.0 / (60 + rank))::float8 AS score,
           min(rank) FILTER (WHERE signal = 'pantry') AS pantry_rank,
           min(rank) FILTER (WHERE signal = 'lexical') AS lexical_rank,
           min(rank) FILTER (WHERE signal = 'semantic') AS semantic_rank
    FROM (
        SELECT id, 'pantry' AS signal, rank FROM pantry
        UNION ALL
        SELECT id, 'lexical', rank FROM lexical
        UNION ALL
        SELECT id, 'semantic', rank FROM semantic
    ) hits
    GROUP BY id
    ORDER BY score DESC, id
    LIMIT %(limit)s::int
)

SELECT f.id, f.score, f.pantry_rank, f.lexical_rank, f.semantic_rank,
       v.title, v.image_url, v.cuisine, v.total_time, v.servings, v.dietary_tags,
       COALESCE(
         (SELECT array_agg(i.name ORDER BY i.position, i.name)
          FROM agent.recipe_ingredient_v i
          WHERE i.recipe_id = f.id),
         '{}'
       ) AS ingredients
FROM fused f
JOIN agent.recipe_search_v v ON v.id = f.id
ORDER BY f.score DESC, f.id
