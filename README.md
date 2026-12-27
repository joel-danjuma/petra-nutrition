# Petra AI - Intelligent Kitchen Assistant

Petra AI is a comprehensive kitchen management application that combines artificial intelligence with practical cooking tools. It helps users discover recipes, plan meals, manage pantry inventory, and create smart shopping lists.

## 🏗️ Architecture

A monorepo of three independently deployable services plus the client apps.
Clients only ever talk to the API; the agent sits behind it on a private
network.

```
 web / mobile ──HTTPS──► Caddy ──► API (:3001) ──HTTP + X-Internal-Key──► agent (:3002)
                                     │                                      │
                                     ├── Postgres (all data, all migrations)◄┤ reads recipes,
                                     └── Redis                               │ owns recipe_embedding
                                                                             └── OpenRouter, Gemini, USDA FDC
```

| Service | Path | Stack | Owns |
|---|---|---|---|
| **API gateway** | `services/api` | Express, TypeScript, Prisma | Auth, every table and migration, JWT/SMTP/Stripe secrets |
| **Agent** | `services/agent-py` | Python 3.12, FastAPI, LangGraph | Prompts, model choice, hybrid retrieval, the embedding index, vision; the only holder of `OPENROUTER_API_KEY` and `GEMINI_API_KEY` |
| **Web** | `apps/web` | Next.js 14 App Router | The web UI |
| **Mobile** | `apps/mobile` | React Native, Expo | The mobile UI (coming soon) |

Shared code:

- `packages/agent-contract` — the zod wire contract between the API and the
  agent. The agent's pydantic models (`services/agent-py/src/petra_agent/contract.py`)
  are generated from it with `make contract`, so a drift fails CI rather than
  production.
- `packages/shared` — types, the API client, Zustand stores and design tokens
  for both apps.
- `packages/service-kit` — logger and HTTP error semantics for the API.
- `packages/food-measures` — ingredient identity and quantity arithmetic.

The agent is **stateless with respect to user data**: everything it knows about
the caller (allergies, diet, pantry) arrives in the request, and its database
role can read recipes and write `agent.recipe_embedding`, nothing else. Its
only authentication is `INTERNAL_API_KEY`, which is why no port is published
for it and Caddy never routes to it. Allergen and diet filtering is checked in
code against the model's output, not left to a prompt.

## ✨ Features

### Core Features (Free)
- 🤖 **AI Chat Agent**: Conversational interface powered by Llama 3
- 🍳 **Recipe Discovery**: Search and generate recipes based on preferences
- 👤 **User Profiles**: Personal preferences, dietary restrictions, and health goals
- 📱 **Cross-Platform**: Available on web and mobile

### Premium Features
- 🥘 **Meal Planning**: Multi-day meal plans with nutritional analysis
- 📦 **Pantry Management**: Digital inventory with barcode scanning and image recognition
- 🛒 **Smart Shopping Lists**: Auto-generated from meal plans, cross-referenced with pantry

## 🚀 Quick Start

### Prerequisites

- Node.js 22+ and pnpm 11
- Python 3.12 and [uv](https://docs.astral.sh/uv/) (for the agent)
- Docker and Docker Compose
- PostgreSQL 15+ (or use Docker)
- Redis 7+ (or use Docker)

### Development Setup

1. **Clone the repository**
   ```bash
   git clone https://github.com/your-org/petra-ai.git
   cd petra-ai
   ```

2. **Install dependencies**
   ```bash
   npm install
   ```

3. **Set up environment variables**
   ```bash
   # Backend
   cp packages/backend/env.example packages/backend/.env
   # Edit packages/backend/.env with your configuration

   # Web
   cp packages/web/.env.example packages/web/.env.local
   # Edit packages/web/.env.local with your configuration
   ```

4. **Start development services**
   ```bash
   # Start database and Redis with Docker
   docker-compose -f docker/docker-compose.dev.yml up -d postgres redis

   # Run database migrations
   cd packages/backend && npx prisma migrate dev

   # Start all services
   npm run dev
   ```

5. **Access the applications**
   - Web Frontend: http://localhost:3000
   - Backend API: http://localhost:3001
   - API Documentation: http://localhost:3001/docs

### Production Deployment

One Linux server running the whole stack with Docker Compose. Use at least
4 GB of memory (8 GB is comfortable, since the images build on the server) and
20 GB of free disk. The commands assume Ubuntu and root.

1. **Point your domain at the server**: an `A` record with its IP address. Do
   this first, because the HTTPS certificate depends on it.

2. **Install Docker and open the firewall**
   ```bash
   curl -fsSL https://get.docker.com | sh
   ufw allow OpenSSH && ufw allow 80 && ufw allow 443 && ufw --force enable
   ```

3. **Get the code and fill in the settings**
   ```bash
   git clone https://github.com/joel-danjuma/petra-nutrition.git /opt/petra-ai
   cd /opt/petra-ai
   cp docker/.env.example docker/.env && chmod 600 docker/.env
   nano docker/.env
   ```

   Every variable under "Required" must be set, and `SITE_ADDRESS`,
   `CORS_ORIGINS`, `NEXT_PUBLIC_API_URL` and `NEXT_PUBLIC_WEB_URL` must name
   your domain.

4. **Deploy**
   ```bash
   ./scripts/deploy.sh --environment production --skip-tests
   ```

   This builds the images, backs up the database if one is running, applies
   migrations, starts everything and waits until it is healthy. Caddy gets the
   HTTPS certificate by itself. To update later, `git pull` and run it again.

5. **Load recipes, then build the search index.** A new database is empty.
   ```bash
   docker compose -f docker/docker-compose.yml exec -T postgres \
     psql -U postgres -d petra_ai -v ON_ERROR_STOP=1 < recipes.sql
   docker compose -f docker/docker-compose.yml exec agent petra-agent index
   ```

   To make `recipes.sql` from a development database:
   ```bash
   docker exec petra-postgres-dev pg_dump -U postgres -d petra_ai_dev \
     --data-only --disable-triggers -t recipes -t recipe_ingredients \
     -t recipe_instructions -t recipe_nutrition > recipes.sql
   echo 'UPDATE public.recipes SET "createdById" = NULL;' >> recipes.sql
   ```

   The last line drops links to development users, who do not exist in
   production.

#### Beside other sites, with the web app on Netlify

When the server already runs a web server on ports 80 and 443, start only the
backend and let Netlify serve the web app. Do not use `deploy.sh` here: it also
starts Caddy and the web container.

1. In `docker/.env`, leave `SITE_ADDRESS` unset, set `CORS_ORIGINS` and
   `NEXT_PUBLIC_WEB_URL` to the web app's address, and set `API_PORT` if 3001 is
   taken.
2. Build and start the API with what it depends on (Postgres, Redis, the
   migrations and the agent):
   ```bash
   docker compose -f docker/docker-compose.yml build api
   docker compose -f docker/docker-compose.yml build agent
   docker compose -f docker/docker-compose.yml up -d api
   ```
3. Proxy the API's domain to `127.0.0.1:API_PORT` from the existing web server.
   Turn response buffering off, or chat replies arrive all at once.
4. In Netlify, import the repository with the package directory `apps/web`. The
   build settings are in `apps/web/netlify.toml`. Set `NEXT_PUBLIC_API_URL`
   (ending in `/api`) and `NEXT_PUBLIC_WEB_URL`, and redeploy after changing
   either.

Only Caddy (ports 80 and 443) is public. The API and web ports are bound to the
server's loopback address; Postgres, Redis and the agent publish none.

## 🛠️ Development

### Project Structure

```
petra-ai/
├── packages/
│   ├── shared/           # Shared types, API client, state management
│   ├── backend/          # Express.js API server
│   ├── web/             # Next.js web application
│   └── mobile/          # React Native mobile app (coming soon)
├── docker/              # Docker configuration
├── docs/                # Documentation
└── package.json         # Root package.json for monorepo
```

### Available Scripts

```bash
# Development
npm run dev              # Start all services in development
npm run dev:backend      # Start only backend
npm run dev:web          # Start only web frontend

# Building
npm run build            # Build all packages
npm run build:backend    # Build only backend
npm run build:web        # Build only web frontend

# Testing
npm run test             # Run all tests
npm run test:backend     # Run backend tests
npm run test:web         # Run web frontend tests

# Linting
npm run lint             # Lint all packages
npm run lint:fix         # Fix linting issues

# Database
npm run db:migrate       # Run database migrations
npm run db:studio        # Open Prisma Studio
npm run db:seed          # Seed database with sample data
```

### Technology Stack

#### Backend
- **Runtime**: Node.js with TypeScript
- **Framework**: Express.js
- **Database**: PostgreSQL with Prisma ORM
- **Cache**: Redis
- **Authentication**: JWT with refresh tokens
- **AI Integration**: OpenRouter (any vendor's chat model), Gemini vision
- **Email**: Nodemailer
- **File Upload**: Multer with Sharp for image processing

#### Web Frontend
- **Framework**: Next.js 14 with App Router
- **Language**: TypeScript
- **Styling**: Tailwind CSS
- **UI Components**: Radix UI with shadcn/ui
- **State Management**: Zustand
- **Forms**: React Hook Form with Zod validation
- **Animation**: Framer Motion

#### Mobile App (Coming Soon)
- **Framework**: React Native with Expo
- **Navigation**: React Navigation
- **Camera**: Expo Camera and Barcode Scanner
- **Storage**: Expo SecureStore

#### Shared
- **Type Safety**: Zod schemas for runtime validation
- **API Client**: Axios with interceptors
- **State Management**: Zustand stores
- **Utilities**: Date, formatting, and validation helpers

## 🔧 Configuration

### Environment Variables

The keys are split across two `.env` files on purpose: the process that hashes
passwords and signs tokens holds no model provider credentials.

#### API gateway (`services/api/.env`)
```env
# Database. Postgres 15 with pgvector — recipe embeddings are a vector(384)
# column with an HNSW index, and the migrations run `CREATE EXTENSION vector`.
# docker-compose uses pgvector/pgvector:pg15 for exactly this reason.
DATABASE_URL="postgresql://username:password@localhost:5432/petra_ai"

# Redis
REDIS_URL="redis://localhost:6379"

# JWT
JWT_SECRET="your-super-secret-jwt-key-here"
JWT_REFRESH_SECRET="your-super-secret-refresh-key-here"

# Where the agent lives, and the shared secret presented to it.
AGENT_URL="http://localhost:3002"
INTERNAL_API_KEY=""   # required in production

# Email
SMTP_HOST="smtp.gmail.com"
SMTP_USER="your-email@gmail.com"
SMTP_PASS="your-app-password"
```

#### Agent (`services/agent-py/.env`)

Read by `petra-agent serve` (`pnpm run dev:agent`) and `petra-agent index`
(`pnpm run agent:index`), both run from `services/agent-py`.

```env
# Ideally a role with SELECT on the recipe tables and DML on
# recipe_embeddings only.
AGENT_DATABASE_URL="postgresql://username:password@localhost:5432/petra_ai"

# Model providers. The two models can be any id from https://openrouter.ai/models.
OPENROUTER_API_KEY="your-openrouter-api-key"
GEMINI_API_KEY="your-gemini-api-key"   # GOOGLE_AI_API_KEY is also accepted
OPENROUTER_MODEL_FAST="openai/gpt-oss-20b"     # chat, recipe enrichment
OPENROUTER_MODEL_SMART="openai/gpt-oss-120b"   # meal plans

INTERNAL_API_KEY=""   # must match the API's

# Redis, for the chat graph's TTL'd working state and the nutrition lookup
# cache. Unset is supported — both fall back to in-process memory.
REDIS_URL="redis://localhost:6379"
GRAPH_STATE_TTL_SECONDS="3600"

# USDA FoodData Central, for raw-ingredient macros. Free key:
#   https://fdc.nal.usda.gov/api-key-signup.html
# Unset is supported — nutrition falls back to model estimates and labels them
# low-confidence rather than presenting a guess as a measurement.
FDC_API_KEY=""

# Consult an external recipe source when the local corpus is thin. Off by
# default: each hit is a third-party request on a chat turn's critical path,
# and TheMealDB is licensed for development and education only.
RECIPE_OVERFLOW_ENABLED="false"

# Where the ~90MB MiniLM embedding model is cached.
TRANSFORMERS_CACHE="./.model-cache"
```

#### Web Frontend (.env.local)
```env
NEXT_PUBLIC_API_URL="http://localhost:3001/api"
NEXT_PUBLIC_WEB_URL="http://localhost:3000"
```

### AI Service Setup

1. **OpenRouter**: Create a key at
   [openrouter.ai/settings/keys](https://openrouter.ai/settings/keys), add credit,
   and set a spending limit on it. Serves chat, meal plans and enrichment. Requests
   only go to providers that do not store prompts, because prompts carry allergies.
   To choose a model on quality, safety and cost, see
   [Comparing models](services/agent-py/evals/README.md#comparing-models).
2. **Gemini Pro Vision**: Get an API key from
   [Google AI Studio](https://makersuite.google.com/app/apikey). Pantry photo scan.
3. **USDA FoodData Central**: Free key from
   [fdc.nal.usda.gov](https://fdc.nal.usda.gov/api-key-signup.html). Raw-ingredient
   macros. Optional — the nutrition node degrades to labelled estimates without it.

### Building the recipe library

```bash
# A few hundred photographed recipes over HTTP, no key needed.
pnpm --filter @petra/api run db:import-recipes

# Or a downloaded open corpus, streamed from disk and idempotent on source.
# --require-image matters: the app is image-led, and open corpora carry little
# photography.
pnpm --filter @petra/api run db:import-dataset -- ./data/recipes.jsonl --require-image

# Then build the semantic vectors. Only new or changed recipes are embedded, so
# a rerun is cheap and an interrupted run resumes. --dry-run counts what is
# pending without loading the model. ~800 recipes take about six minutes on a
# laptop CPU.
pnpm run agent:index
```

## 📱 Mobile App

The React Native mobile app is planned for Phase 2 and will include:

- Native camera integration for barcode scanning
- Image recognition for fresh produce
- Offline recipe storage
- Push notifications for meal reminders
- Apple Wallet / Google Pay integration for shopping lists

## 🧪 Testing

```bash
# Run all tests
npm run test

# Run tests in watch mode
npm run test:watch

# Run tests with coverage
npm run test:coverage

# Run specific test suites
npm run test packages/backend/src/controllers/auth.test.ts
```

## 📚 API Documentation

The API documentation is automatically generated and available at:
- Development: http://localhost:3001/docs
- Production: https://api.petra-ai.com/docs

### Key Endpoints

- `POST /api/auth/register` - User registration
- `POST /api/auth/login` - User login
- `GET /api/recipes/search` - Search recipes
- `POST /api/recipes/generate` - Generate recipe with AI
- `GET /api/pantry` - Get pantry items
- `POST /api/pantry/scan/barcode` - Scan barcode
- `POST /api/meal-plans/generate` - Generate meal plan
- `POST /api/chat/message` - Send chat message

## 🚀 Deployment

### Google Cloud VM Deployment

1. **Create VM instance**
   ```bash
   gcloud compute instances create petra-ai-vm \
     --zone=us-central1-a \
     --machine-type=e2-standard-2 \
     --image-family=ubuntu-2404-lts-amd64 \
     --image-project=ubuntu-os-cloud \
     --boot-disk-size=50GB
   ```

2. **Allow web traffic** to ports 80 and 443 in the VPC firewall, then follow
   [Production Deployment](#production-deployment) on the VM.

## 🤝 Contributing

1. Fork the repository
2. Create a feature branch: `git checkout -b feature/amazing-feature`
3. Commit your changes: `git commit -m 'Add amazing feature'`
4. Push to the branch: `git push origin feature/amazing-feature`
5. Open a Pull Request

## 📄 License

This project is licensed under the MIT License - see the [LICENSE](LICENSE) file for details.

## 🆘 Support

- 📧 Email: support@petra-ai.com
- 💬 Discord: [Join our community](https://discord.gg/petra-ai)
- 📖 Documentation: [docs.petra-ai.com](https://docs.petra-ai.com)
- 🐛 Bug Reports: [GitHub Issues](https://github.com/your-org/petra-ai/issues)

## 🗺️ Roadmap

### Phase 1 (Current)
- ✅ Core web application
- ✅ AI chat integration
- ✅ Recipe management
- ✅ User authentication
- 🔄 Pantry management
- 🔄 Meal planning

### Phase 2 (Q1 2024)
- 📱 Mobile app launch
- 🔍 Advanced image recognition
- 🛒 Shopping list sharing
- 📊 Nutrition tracking
- 🔔 Smart notifications

### Phase 3 (Q2 2024)
- 🏪 Grocery store integration
- 👥 Family sharing features
- 📈 Advanced analytics
- 🌍 Multi-language support
- 🎯 Personalized recommendations

---

Made with ❤️ by the Petra AI Team
