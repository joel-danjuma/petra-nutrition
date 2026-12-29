# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Petra AI is a full-stack kitchen management application with AI-powered recipe discovery, meal planning, pantry tracking, and smart shopping lists. It is a TypeScript monorepo using pnpm workspaces, split into three independently deployable services.

## Commands

### Development

```bash
pnpm run dev             # Start everything concurrently (api, agent, web, mobile)
pnpm run dev:api         # API gateway only (Express on port 3001)
pnpm run dev:agent       # Agent only (services/agent-py, FastAPI on 3002; needs uv)
pnpm run dev:web         # Web frontend only (Next.js on port 3000)
pnpm run dev:mobile      # Mobile app only (Expo)
```

The API refuses to start in production if the agent is unreachable, and warns
loudly in development. Chat, meal-plan generation and the pantry photo scan all
go through the agent; everything else works without it.

### Building

```bash
pnpm run build           # Build all packages
pnpm --filter @petra/api run build
pnpm --filter @petra/agent run build    # regenerates the read model, then tsc
pnpm --filter @petra/web run build
```

### Testing

```bash
pnpm run test            # Run all tests
pnpm --filter @petra/api test
pnpm --filter @petra/agent test
pnpm --filter @petra/web test
```

Run a single test file:
```bash
pnpm --filter @petra/api exec jest src/path/to/test.spec.ts
```

### Linting & Type Checking

```bash
pnpm run lint            # ESLint across all packages
pnpm run lint:fix        # Auto-fix lint issues
pnpm run type-check      # TypeScript compilation check (no emit)
```

ESLint enforces the service boundary: `services/api` may not import from
`services/agent` or vice versa. The permitted channel is `@petra/agent-contract`.

### Database

```bash
pnpm --filter @petra/api run db:migrate   # Run pending migrations (API owns them)
pnpm --filter @petra/api run db:studio
pnpm --filter @petra/api run db:seed
pnpm run agent:index                      # Embed new/changed recipes (agent-py)
pnpm --filter @petra/api run smoke:agent  # Live checks against a running agent

# The agent's Prisma schema is GENERATED from the API's — never edit it:
pnpm --filter @petra/agent run sync-schema        # regenerate
pnpm --filter @petra/agent run sync-schema:check  # CI drift gate
```

### Docker

```bash
# Start only infrastructure services for local dev
docker-compose -f docker/docker-compose.dev.yml up -d postgres redis

# Full production stack
# (settings from docker/.env; the migrate service applies migrations first)
./scripts/deploy.sh --environment production --skip-tests
```

The agent has no `ports:` block on purpose — it is reachable only from other
containers on `petra-network`, and Caddy does not route to it. Its only
authentication is `INTERNAL_API_KEY`, so publishing it would expose an
unauthenticated model endpoint.

## Architecture

### Monorepo Structure

```
services/
  api/        Express REST API — the public gateway (port 3001)
  agent/      AI service — chat, retrieval, embeddings, vision (port 3002, private)
apps/
  web/        Next.js 14 App Router frontend (port 3000)
  mobile/     React Native / Expo app
packages/
  shared/           Shared types, API client, Zustand stores, design tokens
  agent-contract/   Zod wire contract between the API and the agent
  service-kit/      Logger and HTTP error semantics, shared by both services
  food-measures/    Ingredient identity (keys, synonyms, coverage, staples) and
                    quantity arithmetic, shared by the agent, the API and shared
docker/       Dockerfiles (api, agent, web) and compose files
scripts/      Design-token generation and deployment automation
.github/workflows/ci-cd.yml  GitHub Actions CI/CD
```

### The service split

Three independently deployable services, one repo. The split is invisible to
clients: mobile and web talk to `:3001/api` exactly as before.

| | API (`services/api`) | Agent (`services/agent`) |
|---|---|---|
| Owns | Auth, all persistence, every Prisma migration | Prompts, model choice, retrieval, the embedding index, graph state |
| Holds | JWT secrets, SMTP, Stripe | `GROQ_API_KEY`, `GEMINI_API_KEY`, `FDC_API_KEY` |
| Database | Everything | Reads recipes; owns `recipe_embeddings` only |
| Reachable from | The internet, via Caddy | The API only, on the private network |

The agent is **stateless with respect to user data**. Everything it knows about
the caller arrives in the request body; it cannot express a query against users,
pantry or chat because those models do not exist in its schema.

Graph state in Redis does not change that. It is TTL'd working memory for a
conversation in progress, keyed by the API's session id, holding nothing the
request did not already carry. The API still owns the durable transcript.

The dividing line came from `ChatController.buildUserContext`, which used to do
two unrelated jobs — load the user's profile and pantry, and run recipe
retrieval. The first half stayed; the second moved.

### Agent contract (`packages/agent-contract`)

Zod schemas for every request and response between the two services. Both sides
import them, so a contract drift is a type error at build time rather than a
malformed body in production.

Endpoints (all under `/v1`, all requiring `X-Internal-Key`):
`chat`, `chat/stream`, `recipes/retrieve`, `recipes/enrich`,
`meal-plans/generate`, `vision/pantry-items`, `vision/receipt`, `index/rebuild`. `/health` is
unauthenticated.

`chatResponseSchema` carries optional `generatedRecipe`, `nutrition`,
`assumptions` and `compromises`; the SSE envelope adds `node` progress frames
and an `interrupt` frame. All additive and optional, so a client that ignores
them sees the behaviour it saw before.

SSE frames are written and read **only** through the contract's codec
(`frames.ts`: `encodeFrame`, `createFrameDecoder`). The agent encodes with it,
the API decodes the `done` frame with it, and clients decode with it. Never
hand-format or hand-parse `event:`/`data:` lines. The decoder uses no Node APIs,
so it runs in Node, browsers and React Native alike.

### The agent's Prisma schema is generated

`services/agent/prisma/schema.prisma` is a **generated projection** of the API's
schema, limited to the four recipe models. Never edit it by hand — run
`pnpm --filter @petra/agent run sync-schema`. CI runs `sync-schema:check`, so a
schema change the agent has not absorbed fails the pull request that made it,
rather than failing at chat time in production. The agent also probes its read
model at boot, turning a drifted column into a failed deploy.

### API (`services/api`)

Express + TypeScript, layered:
- `src/routes/` — Route definitions (thin, delegates to controllers)
- `src/controllers/` — Request handling and response shaping. The chat
  controller is HTTP framing only; a chat turn lives in
  `services/chat-turn.ts` (`ChatTurns.reply` / `ChatTurns.stream`), which owns
  persisting both messages, the one reply→stored-metadata mapping, and the
  `AgentPort` seam (`agentClient` in production, a fake agent in tests)
- `src/services/` — Domain logic, plus `agent-client.ts`, the typed HTTP client
  for the agent (keep-alive pool, tiered timeouts, no retries on generation),
  and `caller-context.ts`, the **only** producer of an agent request's `user`
  and `context`. Controllers never assemble an `AgentContext` by hand: the
  profile's allergies are the floor, request additions can only be unioned on,
  the pantry is PREMIUM-only, and a failed profile read sets
  `profileUnavailable` (the agent then tells the user allergies weren't checked)
  rather than sending an empty allergy list as though it were true.
- `src/middleware/` — Auth (JWT), validation (Zod), rate limiting, error handling
- `src/database/` — Prisma client, query helpers, transactions
- `prisma/schema.prisma` — **The** source of truth for the database schema

### Agent (`services/agent`)

- `src/orchestrator.ts` — One chat turn, start to finish. Still a pure function
  from request to reply — that is what makes it testable without a database —
  but the turn is now a LangGraph invocation rather than a single model call.
  `runChatTurn` / `runChatTurnStreaming` keep their original signatures, so the
  API and both clients are unaffected by the graph.
- `src/graph/` — The orchestration. See "The chat graph" below.
- `src/llm/provider.ts` — **The provider seam.** `modelFor(node)` resolves a
  per-node config block to a chat model. Nodes name a role, not a model, and
  never import a provider SDK. Groq is the only adapter registered; an
  OpenRouter adapter and an eval harness slot in behind the same interface.
  It is the **only** way to reach a model — enrichment included — and the
  per-node table is the only model-choice policy. Tests register `FakeModel`
  with `setModel(node, …)`.
- `src/llm/chat-prompt.ts` — The system prompt and the reply parser used by the
  graph's respond node.
- `src/llm/enrich.ts` — Structured recipe extraction and its plausibility
  checks. Its nutrition now routes through `src/nutrition` so the recipe
  screen's macros and the chat's cannot disagree about the same dish.
- `src/nutrition/` — Quantity resolution, nutrition-database lookup (USDA
  FoodData Central, Open Food Facts for branded), and summation in TypeScript.
  The model never does the arithmetic.
- `src/retrieval/` — Hybrid retrieval (RRF over pantry overlap, lexical,
  semantic). Candidate generation is indexed SQL (`sql.ts`); fusion stays in
  TypeScript. `terms.ts` holds the allergen/diet vocabulary that both retrieval
  and generation filter on. Name normalisation, plurals, synonyms, pantry
  coverage, staples and SQL term patterns all come from `@petra/food-measures`
  — never add a local normaliser; the API, agent and apps must agree on what
  "the same ingredient" means.
- `src/cache/` — ioredis handle. Nothing here may fail a turn: every operation
  swallows its errors and reports a miss.
- `src/vision/` — Gemini Pro Vision food recognition
- `src/db/` — Narrow Prisma client plus the boot-time read-model probe

Barcode lookup deliberately stayed in the API (`services/barcode.ts`): it is an
external data fetch, not inference.

### The chat graph (`services/agent/src/graph`)

```
                  ┌──────────────► clarify ──► END
                  │  (the answer materially forks the dish)
 START ──► router ┼──────────────► respond ──► END
                  │  (plain conversation)
                  └──► search ─┬► respond ──► END
                               │  (a library recipe genuinely fits)
                               ├► compose ─┬► nutrition ──► respond ──► END
                               │           └► compose  (one bounded retry)
                               └► nutrition ──► respond
```

The edge that matters is `search → compose`. Retrieval that missed used to be
the end of the road — the reply recommended whatever ranked first. Now a
shortlist that does not fit *seeds* a dish that does, which is the same path the
merge case takes: same constraints, same validator, different starting point.

- `state.ts` — The channels. One rule: **everything must survive JSON**, because
  state is checkpointed. Hence no `Set`, no `Map`, no functions — the constraint
  set is derived on demand rather than stored, and the runtime callbacks live in
  `turn-context.ts` (async-local storage) instead.
- `constraints.ts` — The allowed/blocked sets (`STAPLES` itself now lives in
  `@petra/food-measures`). The
  allowed set is about usefulness (a dish cookable tonight); the blocked set is
  about safety and reuses `expandAllergen`/`expandDiet` from retrieval.
- `validate.ts` — Code, not a model. Modelled on `validateEnrichment`: reject,
  don't repair. On failure the specific violations go back to the model for one
  bounded retry, then the turn degrades with the compromise stated.
- `checkpointer.ts` — An ioredis-backed `BaseCheckpointSaver` with a TTL.
  Hand-rolled rather than `@langchain/langgraph-checkpoint-redis`, which needs
  RediSearch; this stack runs plain Redis. Falls back to `MemorySaver` when
  `REDIS_URL` is unset.

**Allergy safety does not depend on a prompt.** The compose prompt states the
exclusions and `validate.ts` checks the output against the same term tables
independently. Tests assert against `expandAllergen` directly, not through a
model.

### Web Frontend (`apps/web`)

Next.js 14 App Router with:
- `src/app/` — Pages and layouts (file-system routing)
- `src/components/` — Reusable React components (shadcn/ui + Radix UI primitives)
- `src/hooks/` — Custom React hooks
- `src/lib/` — Client-side utilities
- Styling: Tailwind CSS
- State: Zustand stores from `@petra/shared`
- HTTP: every call goes through the shared fetch-based client built by
  `createPetraClient` (`packages/shared/src/api`) — token, envelope, one
  `ApiError` shape and 401 refresh live there. Mobile passes `expo/fetch`. Do
  not add raw `fetch` calls or read the token by hand in either app.
- Chat: both apps run a turn through `startChatTurn` from `@petra/shared`
  (`packages/shared/src/chat/`) — it streams, decodes with the contract's codec,
  and resolves to a typed `ChatReply`; history maps through
  `replyFromStoredMessage`. Reply shapes (`GeneratedRecipe`,
  `NutritionBreakdown`, …) come from `@petra/agent-contract`; never redeclare
  them in an app. It falls back to `/chat/message` only when the stream request
  itself is refused — once the API has answered 200 it has stored the user's
  message, so a broken stream is an error, not a resend.
- Forms: React Hook Form + Zod validation

### Database Schema (Prisma)

Core models: `users`, `user_profiles`, `recipes`, `recipe_ingredients`, `recipe_instructions`, `recipe_nutrition`, `pantry_items`, `meal_plans`, `shopping_lists`, `chat_sessions`, `chat_messages`, `user_favorites`, `user_ratings`.

Key enums: `SubscriptionTier` (FREE/PREMIUM), `Difficulty` (EASY/MEDIUM/HARD), `ActivityLevel`, `HealthGoal`.

### API Route Structure

All routes are prefixed `/api/`:
- `/auth` — register, login, refresh, logout, verify-email, password-reset
- `/users` — profile, preferences
- `/recipes` — search, generate (AI), details, similar
- `/pantry` — CRUD, barcode scan, image recognition
- `/meal-plans` — generate (AI), CRUD
- `/shopping-lists` — generate from meal plans, CRUD
- `/chat` — sessions, streaming message endpoint
- `/subscription` — tier info, cancel (upgrade refuses until payments exist)
- `/analytics` — usage tracking

## Code Style

Configured via `eslint.config.mjs` and `.prettierrc`:
- TypeScript strict mode enabled
- No `any` types
- Single quotes, semicolons, 80-char line width, 2-space indent, ES5 trailing commas
- Arrow function parens omitted for single args

## Environment Setup

Each service requires its own `.env`. The keys are deliberately split so that
the process handling passwords and tokens holds no model provider credentials.

`services/api/.env`:
- `DATABASE_URL` — PostgreSQL connection string
- `REDIS_URL` — Redis connection string
- `JWT_SECRET`, `JWT_REFRESH_SECRET`
- `AGENT_URL` — where the agent lives (default `http://localhost:3002`)
- `INTERNAL_API_KEY` — shared secret presented to the agent; required in production
- `SMTP_*` — email configuration

`services/agent/.env`:
- `AGENT_DATABASE_URL` — ideally a role with SELECT on the recipe tables and
  DML on `recipe_embeddings` only
- `GROQ_API_KEY` — chat and structured extraction
- `GOOGLE_AI_API_KEY` (or `GEMINI_API_KEY`) — Gemini Pro Vision
- `GROQ_MODEL_FAST` / `GROQ_MODEL_SMART` — model availability is per-account;
  check with `curl https://api.groq.com/openai/v1/models -H "Authorization: Bearer $GROQ_API_KEY"`
- `INTERNAL_API_KEY` — must match the API's
- `TRANSFORMERS_CACHE` — where the ~90MB MiniLM model is cached

`services/agent-py/.env` (the Python agent, which the API uses) is the same except
that every model goes through OpenRouter: `OPENROUTER_API_KEY` and
`OPENROUTER_MODEL_FAST` / `_SMART` / `_VISION` replace the `GROQ_*` and Gemini keys. Compare models with
`petra-agent eval models` (`services/agent-py/evals/README.md`).

Both services validate their configuration at boot and refuse to start rather
than failing on the first request.

See `README.md` for the full list of required environment variables.
