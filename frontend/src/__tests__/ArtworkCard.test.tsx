import { describe, expect, it, vi } from 'vitest';
import { screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { server } from './server';
import { renderWithQuery } from './utils';
import { ArtworkCard } from '../components/ArtworkCard';

const report = {
  database: { coverage_percentage: 97 }, missing_by_album: [1], missing_by_artist: [],
  summary: { artwork_health: 'healthy' },
};

describe('ArtworkCard', () => {
  it('shows an inline toast on refresh success (no alert)', async () => {
    const alertSpy = vi.spyOn(window, 'alert').mockImplementation(() => {});
    server.use(
      http.get('/api/artwork-report', () => HttpResponse.json(report)),
      http.post('/api/artwork-refresh', () => HttpResponse.json({ ok: true })),
    );
    renderWithQuery(<ArtworkCard />);
    expect(await screen.findByText('97%')).toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: /refresh missing/i }));
    expect(await screen.findByRole('status')).toHaveTextContent(/artwork refresh triggered/i);
    expect(alertSpy).not.toHaveBeenCalled();
  });

  it('shows an inline error toast when refresh fails', async () => {
    const alertSpy = vi.spyOn(window, 'alert').mockImplementation(() => {});
    server.use(
      http.get('/api/artwork-report', () => HttpResponse.json(report)),
      http.post('/api/artwork-refresh', () => new HttpResponse(null, { status: 500 })),
    );
    renderWithQuery(<ArtworkCard />);
    await userEvent.click(await screen.findByRole('button', { name: /refresh missing/i }));
    expect(await screen.findByRole('status')).toHaveTextContent(/failed to trigger artwork refresh/i);
    expect(alertSpy).not.toHaveBeenCalled();
  });
});
