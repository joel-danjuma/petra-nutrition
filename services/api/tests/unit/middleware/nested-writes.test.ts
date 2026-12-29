import type { Request, Response } from 'express';

import {
  hasNestedWrite,
  rejectNestedWrites,
} from '../../../src/middleware/nested-writes';

const premium = { update: { subscriptionTier: 'PREMIUM' } };

describe('nested database writes in a request body', () => {
  it.each([
    ['on a chat session', { title: 'x', user: premium }],
    ['on a recipe', { createdBy: premium }],
    ['inside a list', { meals: [{ recipe: { createdBy: premium } }] }],
    ['a bare delete', { recipe: { delete: true } }],
    ['a connect', { user: { connect: { id: 'someone-else' } } }],
  ])('refuses one %s', (_name, body) => {
    const next = jest.fn();
    rejectNestedWrites({ body } as Request, {} as Response, next);
    expect(next).toHaveBeenCalledWith(
      expect.objectContaining({ statusCode: 400 })
    );
  });

  it.each([
    [undefined],
    [{}],
    [{ title: 'Update the set menu', isActive: true }],
    [{ profile: { age: 30, allergies: ['Peanut'], cookingSkill: null } }],
    [{ items: [{ name: 'create', quantity: 1 }] }],
  ])('lets an ordinary body through: %j', body => {
    const next = jest.fn();
    rejectNestedWrites({ body } as Request, {} as Response, next);
    expect(next).toHaveBeenCalledWith();
  });

  it('survives a very deep body', () => {
    let body: unknown = premium;
    for (let i = 0; i < 100_000; i++) body = { a: body };
    expect(hasNestedWrite(body)).toBe(true);
  });
});
