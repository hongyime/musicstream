import { afterEach, describe, expect, it, vi } from 'vitest';
import { getDeepHealth } from '../services/api';

describe('getDeepHealth', () => {
  afterEach(() => {
    localStorage.clear();
    vi.unstubAllGlobals();
  });

  it('sends the stored bearer token', async () => {
    localStorage.setItem('musicstream.daemonToken', 'test-token');
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(JSON.stringify({ status: 'ok' }), { status: 200 }),
    );
    vi.stubGlobal('fetch', fetchMock);

    await getDeepHealth();

    const [, options] = fetchMock.mock.calls[0];
    expect(new Headers(options.headers).get('Authorization')).toBe('Bearer test-token');
  });
});
