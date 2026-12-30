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

## Chat

`POST /v1/chat` runs one turn as a LangGraph graph of plain functions over the
ports (`chat/`):

```
understand -> retrieve -> build_context -> generate -> post_check
                      \-> compose -/     (when no library recipe answers the request)
```

docs/adr/ADR-003-chat-graph-langgraph.md says why LangGraph, and what stays
framework-free.

- **Understand** (`chat/request.py`): the router-role model turns the message
  into a `RecipeRequest`. If it fails, plain word matching reads it instead.
- **Search first** (`chat/matching.py`): up to three library recipes are shown
  as cards, chosen in code. A recipe fits only if it uses every food named, is
  the kind of dish asked for, meets the time limit and breaks no restriction.
- **Compose** (`chat/compose.py`): otherwise the request is split into parts
  ("chicken", "pasta", "stir-fry"), the best library recipe is found for each,
  and one new dish is written from them. Code checks it (blocked foods
  anywhere, unlisted or unused ingredients, servings, time) and gives the model
  one chance to fix it. A recipe that still fails is never shown; the closest
  library recipes are, and the reply says so.
- **Post-check** (`chat/guard.py`): the words around the cards may rule a
  blocked food out but not offer it. A streamed reply goes out a sentence at a
  time when the cook has restrictions, so an unsafe one is never sent.

- **Tools** (`chat/tools.py`): `search_recipes` (the retrieval above, with the
  cook's allergies and diets) and `get_pantry` (from the request context). The
  graph calls them itself for now.
- **Prompts** live in `src/petra_agent/prompts/<name>/v<N>.md`, with `id` and
  `version` front matter that must match the path. The version in use is
  pinned in `config/prompts.toml`, so a new file changes nothing until its pin
  moves.
- **Model routing** (role to tier, temperature, tokens, reasoning, JSON mode,
  rate-limit fallback) is `config/model_routing.toml`, validated at import.
  `OPENROUTER_MODEL_FAST` and `OPENROUTER_MODEL_SMART` choose the model for each
  tier; `petra-agent eval models` compares candidates (`evals/README.md`).
- **Logging:** every response logs `prompt_id`, `prompt_version` and
  `model_id`, never message text or profile data. LangSmith tracing is refused
  at startup, because it would ship prompts to a third party.
- **Streaming:** `POST /v1/chat/stream` sends the contract's `StreamEvent`
  frames over SSE: `node`, sanitised `chunk`s, then `done` or `error`, with a
  `: ping` every 15 s. The text is sanitised with `chat/markdown.py`, a port
  of spec §8 with three gaps closed that property tests found. A client that
  disconnects cancels the model call at once, which closes the upstream
  connection, and the cancellation is logged. Nothing is retried once a token
  has been sent.

## Enrichment, meal plans, nutrition and vision

Every model answer that is data, not prose, goes through `structured.py`: it
is parsed, validated by a Pydantic model and any domain checks, and sent back
to the model **once** with the specific problems if it fails. A second
failure is a 503; nothing unvalidated is returned. Each response logs its
`prompt_id`, `prompt_version` and `model_id`.

- `POST /v1/recipes/enrich` (`enrich.py`, spec §3.5): times, difficulty, a
  safety note, a zero-waste note and up to three **cooking tips** tied to
  real steps. The model's macros are replaced by computed ones unless an
  ingredient could not be resolved.
- **Nutrition analysis** (`nutrition/`, spec §4.7): grams from
  `food_measures.py` (a port of `@petra/food-measures`, checked against the
  TypeScript on 2,371 inputs), staples from a local USDA table, then FoodData
  Central (`FDC_API_KEY`) and Open Food Facts, cached (a day for a hit, an
  hour for a miss). A lookup that could not be made is never cached as "no
  such food".
- `POST /v1/meal-plans/generate` (`meal_plan.py`, new in the contract): days
  × slots, library recipes offered by id, and every meal checked in code
  against the cook's allergies and diet before the plan leaves.
- `POST /v1/vision/pantry-items` and `/v1/vision/receipt` (`vision.py`,
  `OpenRouterVision` in `adapters/openrouter.py`, spec §3.6–3.7): the image
  type sniffed from its bytes, JSON output against a schema.
  `OPENROUTER_MODEL_VISION` defaults to `google/gemini-3.5-flash-lite` and must
  be a model that accepts images; `OPENROUTER_VISION_TIMEOUT_SECONDS` to 30.
