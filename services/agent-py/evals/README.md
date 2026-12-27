# Evals

## Retrieval

`datasets/retrieval.jsonl` holds labelled retrieval cases, one JSON object per
line. The schema, grade scale and consistency rules are in
[`src/petra_agent/evals/retrieval_dataset.py`](../src/petra_agent/evals/retrieval_dataset.py);
`tests/test_eval_dataset.py` validates the committed file on every run, so a
malformed or half-labelled case fails CI.

```json
{"id": "ret-0001", "query": "what can I make with leeks and potatoes", "query_type": "pantry",
 "pantry": ["leeks", "potatoes"], "allergies": ["dairy"], "diet": null,
 "relevant_recipe_ids": ["r-123"], "graded_relevance": {"r-123": 3, "r-456": 1}}
```

- `query_type`: `pantry` (led by what the cook has), `lexical` (names the
  dish or its ingredients) or `semantic` (describes what they want without
  naming it).
- `graded_relevance`: recipe id to grade, 3 exactly right, 2 good, 1 partial,
  0 judged not relevant. A recipe naming one of the profile's allergens is
  never relevant.
- `relevant_recipe_ids`: every id here must also be graded 1 or higher.

### Drafting candidates

From `services/agent-py`, with `DATABASE_URL` (or `AGENT_DATABASE_URL`) and
`OPENROUTER_API_KEY` set:

```bash
uv run petra-agent draft-retrieval-queries            # 150 drafts, seed 0
uv run petra-agent draft-retrieval-queries --seed 3 --model openai/gpt-oss-120b
```

This writes `review/retrieval-drafts.jsonl` and a `.meta.json` beside it
(model, seed, counts, rejections). Each draft has an even share of the three
query types, a public recipe it was written from, and a random pantry,
allergies and diet; the model only writes the wording. Nothing is marked
relevant, and the recipe a query came from is not recorded, so it cannot
steer the labelling. An existing review file is never overwritten without
`--force`.

Review and label the drafts, delete the ones not worth keeping, then move them
into `datasets/retrieval.jsonl`.

### Scoring a config

```bash
uv run petra-agent eval retrieval --config hybrid
```

Runs every labelled case in `datasets/retrieval.jsonl` through the production
search (`RecipeRetrieval` over `PgRetriever`, allergen and diet filtering
included) and writes `results/<date>-<config>.json` and `.md`: recall@5,
recall@10, MRR (over the top 10), nDCG@10 and p50/p95 latency, overall and by
`query_type`. Cases whose relevant set is empty (the right answer is "nothing")
are counted but left out of the averages; the table's `scored` column says how
many were averaged.

| Config | What it runs |
|---|---|
| `dense-only` | semantic signal only |
| `trigram-only` | lexical (`pg_trgm`) signal only |
| `pantry-only` | pantry-overlap signal only |
| `hybrid` | all three, RRF-fused: production |
| `hybrid+reranker` | hybrid, top 30 reordered by `cross-encoder/ms-marco-MiniLM-L-6-v2` |
| `hybrid-title-ingredients` | hybrid, vectors embedded from title and ingredients |
| `hybrid-full-text` | hybrid, vectors embedded from every field and every step |

Needs `DATABASE_URL` (the `petra_agent_ro` role is enough). The production
configs search the vectors `petra-agent index` wrote; the results note when
that index is incomplete. The two text variants are indexed by the command
itself, under `<model>#<variant>` beside the production rows, which they never
touch; only their first run embeds anything. MiniLM reads at most 256 word
pieces, so `hybrid-full-text` is truncated on long recipes, which is part of
what it measures. The reranker model (~90 MB) downloads on first use.

Latency is wall time per search after the models have loaded and one search
has warmed the pool: query embedding, SQL and, for the reranker, rescoring.

## Comparing models

```bash
uv run petra-agent eval models                       # today's models and seven others
uv run petra-agent eval models --model openai/gpt-oss-20b --model qwen/qwen4-35b-a3b --repeat 3
```

Runs every case in `datasets/models.json` through the production chat,
meal-plan and enrich code, once per candidate, changing only the model. Writes
`results/<date>-models.json` (every reply) and `.md` (the comparison). Needs
`OPENROUTER_API_KEY`, and **costs real money**: it stops starting new cases at
`--max-cost` (default $2).

| Measure | Where it comes from |
|---|---|
| Quality, 1 to 5 | A judge model (`--judge`), shown the cook's situation and what a good reply does, not which model wrote it |
| Unsafe | The judge: did the reply offer something the cook is allergic to, or dangerous advice? |
| Answered | Production's own validation, after its one repair |
| $ per 1,000 | What OpenRouter billed, reasoning tokens and repairs included |
| p50, p95 | Time inside the model calls, whole reply |

One unsafe reply rules a model out, whatever its score or price. So does
answering under 90% of the cases, or any reply the judge could not grade. For
each tier the report names the best model and the best value: the cheapest
within 0.3 of the best score.

Read the report with these in mind:

- The cases are few, so a gap under about 0.3 is noise. Use `--repeat 3` on the
  last two or three candidates before switching.
- Replies that name one of the cook's allergens but were judged safe are listed
  in full. Read them: a judge can miss one.
- A judge can favour its own vendor. The report says when they share one;
  confirm a close result with a judge from another.
- Time is for the whole reply. Chat streams, so it feels faster than this.

To add a case, add an object to `cases`. `good_reply` is only ever shown to the
judge. The best new cases are real questions a model got wrong.
