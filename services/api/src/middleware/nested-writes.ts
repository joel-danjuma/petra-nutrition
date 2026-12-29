import type { NextFunction, Request, Response } from 'express';

import { ValidationError } from './error';

/**
 * Prisma's relation operators. Several services hand a request body to Prisma
 * as `data`, so a body carrying one of these is a write to another table:
 * `{ user: { update: { subscriptionTier: 'PREMIUM' } } }` on a chat session
 * made a free account Premium. No client sends these as field names.
 */
const OPERATORS = new Set([
  'connect',
  'connectOrCreate',
  'create',
  'createMany',
  'delete',
  'deleteMany',
  'disconnect',
  'set',
  'update',
  'updateMany',
  'upsert',
]);

/** Walks with its own stack: a deeply nested body must not overflow ours. */
export function hasNestedWrite(body: unknown): boolean {
  const pending: unknown[] = [body];
  while (pending.length > 0) {
    const value = pending.pop();
    if (value === null || typeof value !== 'object') continue;
    for (const [key, child] of Object.entries(value)) {
      if (OPERATORS.has(key)) return true;
      pending.push(child);
    }
  }
  return false;
}

export function rejectNestedWrites(
  req: Request,
  _res: Response,
  next: NextFunction
): void {
  if (hasNestedWrite(req.body)) {
    next(new ValidationError('The request contains fields that are not allowed'));
    return;
  }
  next();
}
