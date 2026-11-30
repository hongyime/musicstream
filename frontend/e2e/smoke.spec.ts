import { test, expect } from '@playwright/test';

test('health endpoint responds', async ({ request }) => {
  const res = await request.get('/health');
  expect(res.status()).toBeLessThan(500);
});
