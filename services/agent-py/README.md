# petra-agent

Python implementation of Petra's agent service. The behaviour it implements is
specified in [`docs/agent-spec.md`](../../docs/agent-spec.md); the wire contract
is [`packages/agent-contract`](../../packages/agent-contract).

```bash
uv sync
make lint typecheck test
make contract   # regenerate src/petra_agent/contract.py (needs pnpm install at the repo root)
```

## Indexing recipe embeddings

```bash
uv run petra-agent index            # embed what is new, changed, or from another model
uv run petra-agent index --dry-run  # count it; write nothing, load no model
```

Writes `agent.recipe_embedding` through `agent.recipe_document_v`, so it runs
as `petra_agent_ro` (set `AGENT_DATABASE_URL` to that role). Each recipe's text
is hashed; a recipe whose stored row has the same model and hash is skipped
before the model is asked anything, so a second run does no work. A failed run
keeps every batch it wrote, and rerunning resumes.

| Variable | Default | |
|---|---|---|
| `EMBED_TEXT_FIELDS` | `title,ingredients,instructions` | Any of `title`, `description`, `cuisine`, `tags`, `ingredients`, `instructions`; `title` is required |
| `EMBED_INSTRUCTION_STEPS` | `2` | Opening steps used |
| `EMBED_INSTRUCTION_CHARS` | `400` | Then clipped to this many characters, at a word |
| `TRANSFORMERS_CACHE` | `./.model-cache` | Where all-MiniLM-L6-v2 (~90 MB) is cached |

Changing the text settings re-embeds exactly the recipes whose text changes.
To re-embed everything, change the model.

Tests: `PETRA_TEST_POSTGRES_URL` (a disposable pgvector Postgres, as a
superuser) enables the database tests, marked `integration`
(`uv run pytest -m integration`); `PETRA_REQUIRE_POSTGRES=1` makes them fail
rather than skip without one, as CI does. `PETRA_MODEL_TESTS=1` enables the
one that downloads the real model.

## Hybrid retrieval

`POST /v1/recipes/retrieve` (contract: `RetrieveRequest` → `RetrieveResponse`)
runs `retrieval.RecipeRetrieval`, docs/agent-spec.md §5:

- `food_terms.py` turns allergies and diets into blocked spellings, and the
  pantry into term lists. Pure, and a port of the TypeScript `terms.ts` and
  `@petra/food-measures`; the same inputs block the same recipes.
- `adapters/pg_retriever.py` (`PgRetriever`, psycopg 3 async pool) runs
  [`queries/hybrid.sql`](src/petra_agent/queries/hybrid.sql) with bound
  parameters only: a CTE per signal (pantry overlap, `pg_trgm` similarity,
  vector distance), each ranked with `ROW_NUMBER()` after the visibility and
  allergen/diet exclusions, fused by `sum(1.0 / (60 + rank))`, and hydrated,
  in one round trip.
- If a diet leaves nothing, the search reruns with allergies alone. Allergies
  are never relaxed.

Needs `pg_trgm` and `vector` (the API's migrations install both), and
pgvector 0.8 or later: the semantic signal sets `hnsw.iterative_scan` so that
blocked neighbours do not cost it results.
