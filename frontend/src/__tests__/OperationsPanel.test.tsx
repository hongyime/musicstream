import { describe, expect, it, vi } from 'vitest';
import { screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { server } from './server';
import { ok, renderWithQuery } from './utils';
import { OperationsPanel } from '../components/OperationsPanel';

function baseHandlers(posts: string[]) {
  server.use(
    http.get('/api/musicstream/burn-rate', () => HttpResponse.json(ok({
      rate_per_hour_recent: 10, rate_per_hour_24h_avg: 8, eta_days_at_recent_rate: 1, eta_days_at_24h_rate: 2,
    }))),
    http.get('/api/musicstream/jobs', () => HttpResponse.json(ok({ items: [] }))),
    http.post('/api/musicstream/*', ({ request }) => {
      posts.push(new URL(request.url).pathname);
      return HttpResponse.json(ok({ job_id: 'j1', kind: 'x', status: 'queued' }));
    }),
  );
}

describe('OperationsPanel', () => {
  it('asks inline before a destructive operation and never calls window.confirm', async () => {
    const confirmSpy = vi.spyOn(window, 'confirm');
    const posts: string[] = [];
    baseHandlers(posts);
    renderWithQuery(<OperationsPanel />);
    await userEvent.click(screen.getByRole('button', { name: 'Reset failed' }));
    expect(screen.getByText('Reset all failed tracks to pending?')).toBeInTheDocument();
    expect(posts).toEqual([]);
    await userEvent.click(screen.getByRole('button', { name: 'Confirm' }));
    expect(await screen.findByRole('status')).toHaveTextContent(/reset failed started/i);
    expect(posts).toEqual(['/api/musicstream/tracks/reset-failed']);
    expect(confirmSpy).not.toHaveBeenCalled();
  });

  it('cancelling the inline confirm sends nothing', async () => {
    const posts: string[] = [];
    baseHandlers(posts);
    renderWithQuery(<OperationsPanel />);
    await userEvent.click(screen.getByRole('button', { name: 'Full backfill' }));
    await userEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    expect(screen.queryByText(/run the full spotify backfill/i)).not.toBeInTheDocument();
    expect(posts).toEqual([]);
  });

  it('runs a safe operation immediately and shows a toast', async () => {
    const posts: string[] = [];
    baseHandlers(posts);
    renderWithQuery(<OperationsPanel />);
    await userEvent.click(screen.getByRole('button', { name: 'Backup' }));
    expect(await screen.findByRole('status')).toHaveTextContent(/backup started/i);
    expect(posts).toEqual(['/api/musicstream/backup']);
  });

  it('previews a disk reconcile dry run', async () => {
    const posts: string[] = [];
    baseHandlers(posts);
    server.use(http.post('/api/musicstream/reconcile-disk', ({ request }) => {
      posts.push(new URL(request.url).search);
      return HttpResponse.json(ok({
        dry_run: true, would_link: 12, linked: 0, rejected: 2, duplicate_orphans: 3,
        kept_orphans: 1, reclaimable_gb: 1.5,
      }));
    }));
    renderWithQuery(<OperationsPanel />);
    await userEvent.click(screen.getByRole('button', { name: 'Reconcile disk (dry run)' }));
    const toast = await screen.findByRole('status');
    expect(toast).toHaveTextContent(/would link 12/);
    expect(toast).toHaveTextContent(/1.5 GB reclaimable/);
    expect(posts).toEqual(['?dry_run=true']);
  });
});
