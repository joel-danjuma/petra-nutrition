import type { Request, Response } from 'express';

import { SubscriptionController } from '../../../src/controllers/subscription';
import { prismaMock } from '../../setup';

describe('subscription upgrade', () => {
  it('refuses, and never writes the tier', async () => {
    const req = {
      user: { id: 'u1', email: 'a@b.c', subscriptionTier: 'FREE' },
      body: {},
    } as unknown as Request;

    await expect(
      new SubscriptionController().upgrade(req, {} as Response)
    ).rejects.toMatchObject({
      statusCode: 403,
      code: 'FEATURE_NOT_AVAILABLE',
    });
    expect(prismaMock.user.update).not.toHaveBeenCalled();
  });
});
