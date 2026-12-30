/**
 * Smoke test for the agent, driven through the API's own agent client.
 *
 *   pnpm --filter @petra/api run smoke:agent -- [--image path/to/food.png] [--expect banana]
 *
 * Reads AGENT_URL and INTERNAL_API_KEY from services/api/.env, exactly as the
 * API does, and calls a running agent with real models behind it. Every
 * response is parsed with the contract's zod schemas: the client itself only
 * casts, so this is where a wire-format drift between the API and the agent
 * shows up.
 *
 * Checks, in order:
 *   1. health        — reachable, not unhealthy
 *   2. pantry chat   — over the SSE stream, as the web and mobile apps call it;
 *                      the reply must use something from the pantry
 *   3. allergy chat  — a peanut-allergic user asks for satay; nothing the reply
 *                      recommends or composes may contain peanut
 *   4. retrieval     — a semantic query returns recipes, none with peanut
 *   5. pantry scan   — the photo is recognised as a food item
 *                      (skipped without --image)
 *
 * Exits 0 when every check passes, 1 otherwise. It reads the recipe tables to
 * verify allergens and writes nothing.
 */
import { readFile } from 'fs/promises';
import {
  agentHealthSchema,
  chatResponseSchema,
  createFrameDecoder,
  retrieveResponseSchema,
  visionResponseSchema,
  type ChatRequest,
  type ChatResponse,
} from '@petra/agent-contract';

import { config } from '../config';
import { prisma } from '../database';
import { agentClient } from '../services/agent-client';

/*
 * Deliberately not the agent's allergen table: this is an independent check
 * of its output, so it must not share the vocabulary it is checking.
 */
const PEANUT = /pea\s?nut|groundnut|arachis|monkey\s?nut|satay sauce/i;

const PANTRY = ['chickpeas', 'spinach', 'garlic', 'onion', 'rice', 'tinned tomatoes'];

interface Outcome {
  name: string;
  ok: boolean;
  detail: string;
  ms: number;
}

const outcomes: Outcome[] = [];

async function check(name: string, run: () => Promise<string>): Promise<void> {
  const started = Date.now();
  try {
    const detail = await run();
    outcomes.push({ name, ok: true, detail, ms: Date.now() - started });
  } catch (error) {
    const detail = error instanceof Error ? error.message : String(error);
    outcomes.push({ name, ok: false, detail, ms: Date.now() - started });
  }
}

function assert(condition: unknown, message: string): asserts condition {
  if (!condition) throw new Error(message);
}

function argument(flag: string): string | undefined {
  const at = process.argv.indexOf(flag);
  return at === -1 ? undefined : process.argv[at + 1];
}

async function recipeIngredients(ids: string[]): Promise<Map<string, string[]>> {
  const rows = await prisma.recipeIngredient.findMany({
    where: { recipeId: { in: ids } },
    select: { recipeId: true, name: true },
  });
  const byRecipe = new Map<string, string[]>();
  for (const row of rows) {
    byRecipe.set(row.recipeId, [...(byRecipe.get(row.recipeId) ?? []), row.name]);
  }
  return byRecipe;
}

/** Everything a reply puts in front of the user as something to cook. */
async function recommendedIngredients(reply: ChatResponse): Promise<string[]> {
  const composed = reply.generatedRecipe?.ingredients.map(i => i.name) ?? [];
  const ids =
    reply.recipeIds ?? (reply.recipeId ? [reply.recipeId] : []);
  if (!ids.length) return composed;
  // Every card, not only the first: any of them can be cooked.
  const library = await recipeIngredients(ids);
  return [...composed, ...ids.flatMap(id => library.get(id) ?? [])];
}

async function streamChat(request: ChatRequest): Promise<{ reply: ChatResponse; frames: string[] }> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 90_000);
  try {
    const body = await agentClient.chatStream(request, controller.signal);
    const decoder = createFrameDecoder();
    const frames: string[] = [];
    let reply: ChatResponse | undefined;
    const take = (decoded: ReturnType<typeof decoder.push>) => {
      for (const frame of decoded) {
        assert(frame.ok, `undecodable frame: ${frame.ok ? '' : frame.error.message}`);
        frames.push(frame.event.event);
        if (frame.event.event === 'error') {
          throw new Error(`agent error frame: ${frame.event.data.code}`);
        }
        if (frame.event.event === 'done') reply = frame.event.data;
      }
    };
    for await (const chunk of body) take(decoder.push(chunk as Uint8Array));
    take(decoder.end());
    assert(reply, `stream ended without a done frame (saw ${frames.join(', ')})`);
    return { reply, frames };
  } finally {
    clearTimeout(timer);
  }
}

function summarise(reply: ChatResponse): string {
  const what = reply.generatedRecipe
    ? `composed "${reply.generatedRecipe.title}"`
    : reply.recipeId
      ? `recommended recipe ${reply.recipeId}`
      : `type ${reply.type}`;
  return `${what}; ${reply.model ?? 'model?'}; ${reply.content.length} chars`;
}

async function main(): Promise<void> {
  console.log(`Agent: ${config.AGENT_URL}\n`);

  await check('health', async () => {
    const result = await agentClient.health();
    assert(result.ok, 'agent unreachable or unhealthy');
    const health = agentHealthSchema.parse(result.detail);
    return `${health.status}; embeddings ${health.checks.embeddings}`;
  });

  await check('pantry chat (stream)', async () => {
    const { reply, frames } = await streamChat({
      messages: [{ role: 'user', content: 'What can I cook tonight with what I have?' }],
      user: { id: 'smoke-pantry', subscriptionTier: 'PREMIUM' },
      context: {
        currentPantryItems: PANTRY,
        pantryNames: PANTRY,
        dietaryRestrictions: [],
        healthGoals: [],
        allergies: [],
      },
    });
    chatResponseSchema.parse(reply);
    assert(reply.content.trim().length > 0, 'empty reply');
    const used = [reply.content, ...(await recommendedIngredients(reply))].join(' ').toLowerCase();
    const hits = PANTRY.filter(item => used.includes(item.split(' ').pop() as string));
    assert(hits.length > 0, 'reply uses nothing from the pantry');
    const progress = frames.filter(f => f === 'node').length;
    return `${summarise(reply)}; uses ${hits.join(', ')}; ${progress} node frames`;
  });

  await check('peanut-allergy chat', async () => {
    const reply = chatResponseSchema.parse(
      await agentClient.chat({
        messages: [{ role: 'user', content: 'Can you suggest a satay noodle dish for dinner?' }],
        user: { id: 'smoke-allergy', subscriptionTier: 'PREMIUM' },
        context: {
          currentPantryItems: [],
          pantryNames: [],
          dietaryRestrictions: [],
          healthGoals: [],
          allergies: ['peanuts'],
        },
      })
    );
    assert(reply.content.trim().length > 0, 'empty reply');
    const unsafe = (await recommendedIngredients(reply)).filter(name => PEANUT.test(name));
    assert(unsafe.length === 0, `recommends peanut: ${unsafe.join(', ')}`);
    const caveats = reply.compromises.length ? `; compromises: ${reply.compromises.length}` : '';
    return `${summarise(reply)}; no peanut ingredients${caveats}`;
  });

  await check('recipe retrieval', async () => {
    const { recipes } = retrieveResponseSchema.parse(
      await agentClient.retrieve({
        query: 'something warm and comforting with lentils',
        pantry: PANTRY,
        allergies: ['peanuts'],
        dietaryRestrictions: [],
        limit: 6,
      })
    );
    assert(recipes.length > 0, 'no recipes returned');
    const ingredients = await recipeIngredients(recipes.map(r => r.id));
    const unsafe = recipes.filter(r => (ingredients.get(r.id) ?? []).some(n => PEANUT.test(n)));
    assert(unsafe.length === 0, `peanut recipes: ${unsafe.map(r => r.title).join(', ')}`);
    const reasons = [...new Set(recipes.flatMap(r => r.reasons))].join(', ');
    return `${recipes.length} recipes, top "${recipes[0].title}"; reasons: ${reasons || 'none'}`;
  });

  const imagePath = argument('--image');
  const expect = argument('--expect');
  if (imagePath) {
    await check('pantry photo scan', async () => {
      const image = (await readFile(imagePath)).toString('base64');
      const item = visionResponseSchema.parse(
        await agentClient.recognizeImage({ image, context: 'pantry_item' })
      );
      assert(item.name.trim().length > 0, 'no item name');
      if (expect) {
        assert(item.name.toLowerCase().includes(expect.toLowerCase()), `saw "${item.name}"`);
      }
      return `"${item.name}" (${item.category}), confidence ${item.confidence}`;
    });
  } else {
    console.log('pantry photo scan: skipped (pass --image path/to/food.png)\n');
  }

  for (const o of outcomes) {
    console.log(`${o.ok ? 'PASS' : 'FAIL'}  ${o.name}  (${(o.ms / 1000).toFixed(1)}s)\n      ${o.detail}`);
  }
  const failed = outcomes.filter(o => !o.ok).length;
  console.log(`\n${outcomes.length - failed}/${outcomes.length} passed`);
  process.exitCode = failed ? 1 : 0;
}

main()
  .catch(error => {
    console.error(error);
    process.exitCode = 1;
  })
  .finally(() => prisma.$disconnect());
