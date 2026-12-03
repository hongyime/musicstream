import { describe, expect, it } from 'vitest';
import { screen } from '@testing-library/react';
import { http, HttpResponse } from 'msw';
import { server } from './server';
import { renderWithQuery } from './utils';
import { DeepHealthPanel } from '../components/DeepHealthPanel';

const healthy = {
  status: 'ok', reasons: [], db: true, scheduler_running: true,
  spotify_token: { present: true, hours_left: 20, expired: false },
  spotify_api_auth_failed: false,
  provider_limiter: { enabled: true, mode: 'enforce', window_s: 600, providers: {} },
};

describe('DeepHealthPanel', () => {
  it('shows an ok deep-health status', async () => {
    server.use(http.get('/health/deep', () => HttpResponse.json(healthy)));
    renderWithQuery(<DeepHealthPanel />);
    expect(await screen.findByText(/deep health: ok/i)).toBeInTheDocument();
  });

  it('renders the 503 degraded body with its reasons', async () => {
    server.use(http.get('/health/deep', () => HttpResponse.json(
      { ...healthy, status: 'degraded', reasons: ['last-run-stale', 'media-not-ready'] },
      { status: 503 },
    )));
    renderWithQuery(<DeepHealthPanel />);
    expect(await screen.findByText(/deep health: degraded/i)).toBeInTheDocument();
    expect(screen.getByText('last-run-stale')).toBeInTheDocument();
    expect(screen.getByText('media-not-ready')).toBeInTheDocument();
  });

  it('shows a circuit-breaker banner for providers in backoff', async () => {
    server.use(http.get('/health/deep', () => HttpResponse.json({
      ...healthy,
      provider_limiter: { ...healthy.provider_limiter, providers: {
        musicbrainz: { backoff_remaining_s: 42.5, signal_ratio: 0.6, request_count: 9 },
      } },
    })));
    renderWithQuery(<DeepHealthPanel />);
    const banner = await screen.findByRole('alert');
    expect(banner).toHaveTextContent(/musicbrainz/);
    expect(banner).toHaveTextContent(/43s/);
  });

  it('warns when the Spotify token is expired', async () => {
    server.use(http.get('/health/deep', () => HttpResponse.json({
      ...healthy, spotify_token: { present: true, hours_left: -1, expired: true },
    })));
    renderWithQuery(<DeepHealthPanel />);
    expect(await screen.findByText(/spotify token expired/i)).toBeInTheDocument();
  });
});
