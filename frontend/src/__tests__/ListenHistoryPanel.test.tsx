import { describe, expect, it, vi } from 'vitest';
import { screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { delay, http, HttpResponse } from 'msw';
import { server } from './server';
import { ok, renderWithQuery } from './utils';
import { ListenHistoryPanel } from '../components/ListenHistoryPanel';

function item(id: number, trackName: string) {
  return {
    id,
    listened_at: '2026-12-13T01:00:00+00:00',
    track_id: null,
    recording_mbid: null,
    track_name: trackName,
    artist_name: 'Artist',
    release_name: 'Album',
  };
}

function page(items: ReturnType<typeof item>[], nextCursor: string | null = null, sync: unknown = null) {
  return { items, next_cursor: nextCursor, sync };
}

const completedSync = {
  run_id: 7, status: 'completed', pages_processed: 1, events_imported: 1, last_error: null,
};

describe('ListenHistoryPanel', () => {
  it('shows a loading state then the empty state', async () => {
    server.use(http.get('/api/musicstream/listenbrainz-history', async () => {
      await delay(80);
      return HttpResponse.json(ok(page([])));
    }));
    renderWithQuery(<ListenHistoryPanel />);
    expect(screen.getByText(/loading listen history/i)).toBeInTheDocument();
    expect(await screen.findByText(/no listening history imported yet/i)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /sync now/i })).toBeInTheDocument();
  });

  it('renders imported rows with the completed sync status', async () => {
    server.use(http.get('/api/musicstream/listenbrainz-history', () =>
      HttpResponse.json(ok(page([item(1, 'First Song')], null, completedSync)))));
    renderWithQuery(<ListenHistoryPanel />);
    expect(await screen.findByText('First Song')).toBeInTheDocument();
    expect(screen.getByText('Artist')).toBeInTheDocument();
    expect(screen.getByText(/completed/i)).toBeInTheDocument();
  });

  it('surfaces a partial sync without hiding existing rows', async () => {
    server.use(http.get('/api/musicstream/listenbrainz-history', () =>
      HttpResponse.json(ok(page([item(1, 'Kept Song')], null, {
        run_id: 3, status: 'partial', pages_processed: 1, events_imported: 1,
        last_error: 'timestamp_boundary_ambiguous',
      })))));
    renderWithQuery(<ListenHistoryPanel />);
    expect(await screen.findByText(/last sync partial.*timestamp_boundary_ambiguous/i)).toBeInTheDocument();
    expect(screen.getByText('Kept Song')).toBeInTheDocument();
  });

  it('only contacts ListenBrainz sync after an explicit Sync click', async () => {
    const posts: string[] = [];
    let started = false;
    server.use(
      http.get('/api/musicstream/listenbrainz-history', () =>
        HttpResponse.json(ok(page([item(1, 'Existing Song')], null, started
          ? { run_id: 9, status: 'running', pages_processed: 1, events_imported: 3, last_error: null }
          : completedSync)))),
      http.post('/api/musicstream/listenbrainz-history/sync', ({ request }) => {
        posts.push(new URL(request.url).pathname);
        started = true;
        return HttpResponse.json(ok({ run_id: 9, status: 'running' }));
      }),
    );
    renderWithQuery(<ListenHistoryPanel />);
    await screen.findByText('Existing Song');
    expect(posts).toEqual([]);
    await userEvent.click(screen.getByRole('button', { name: /sync now/i }));
    expect(await screen.findByText(/sync running/i)).toBeInTheDocument();
    expect(posts).toEqual(['/api/musicstream/listenbrainz-history/sync']);
  });

  it('appends the next cursor page on Load more', async () => {
    server.use(http.get('/api/musicstream/listenbrainz-history', ({ request }) => {
      const cursor = new URL(request.url).searchParams.get('cursor');
      if (cursor === '100:1') {
        return HttpResponse.json(ok(page([item(2, 'Second Song')])));
      }
      return HttpResponse.json(ok(page([item(1, 'First Song')], '100:1')));
    }));
    renderWithQuery(<ListenHistoryPanel />);
    await screen.findByText('First Song');
    await userEvent.click(screen.getByRole('button', { name: /load more/i }));
    expect(await screen.findByText('Second Song')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /load more/i })).not.toBeInTheDocument();
  });

  it('downloads a CSV export through the token-aware blob path', async () => {
    const createObjectURL = vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:mock');
    vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {});
    vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
    const formats: (string | null)[] = [];
    server.use(
      http.get('/api/musicstream/listenbrainz-history', () =>
        HttpResponse.json(ok(page([item(1, 'Exported Song')])))),
      http.get('/api/musicstream/listenbrainz-history/export', ({ request }) => {
        formats.push(new URL(request.url).searchParams.get('format'));
        return HttpResponse.text('track_name\nExported Song', {
          headers: { 'Content-Type': 'text/csv' },
        });
      }),
    );
    renderWithQuery(<ListenHistoryPanel />);
    await screen.findByText('Exported Song');
    await userEvent.click(screen.getByRole('button', { name: /export csv/i }));
    expect(await screen.findByText('Exported Song')).toBeInTheDocument();
    expect(formats).toEqual(['csv']);
    expect(createObjectURL).toHaveBeenCalledTimes(1);
  });

  it('cancelling the inline delete confirmation sends nothing', async () => {
    const deletes: string[] = [];
    server.use(
      http.get('/api/musicstream/listenbrainz-history', () =>
        HttpResponse.json(ok(page([item(1, 'Keep Song')])))),
      http.delete('/api/musicstream/listenbrainz-history', ({ request }) => {
        deletes.push(new URL(request.url).pathname);
        return HttpResponse.json(ok({ deleted: 1 }));
      }),
    );
    renderWithQuery(<ListenHistoryPanel />);
    await screen.findByText('Keep Song');
    await userEvent.click(screen.getByRole('button', { name: /delete history/i }));
    expect(screen.getByText(/delete all imported listen history/i)).toBeInTheDocument();
    expect(deletes).toEqual([]);
    await userEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    expect(deletes).toEqual([]);
    expect(screen.getByText('Keep Song')).toBeInTheDocument();
  });

  it('deletes only after inline confirmation and refreshes to empty', async () => {
    let deleted = false;
    server.use(
      http.get('/api/musicstream/listenbrainz-history', () =>
        HttpResponse.json(ok(deleted ? page([]) : page([item(1, 'Doomed Song')])))),
      http.delete('/api/musicstream/listenbrainz-history', () => {
        deleted = true;
        return HttpResponse.json(ok({ deleted: 1 }));
      }),
    );
    renderWithQuery(<ListenHistoryPanel />);
    await screen.findByText('Doomed Song');
    await userEvent.click(screen.getByRole('button', { name: /delete history/i }));
    await userEvent.click(screen.getByRole('button', { name: 'Confirm' }));
    expect(await screen.findByText(/no listening history imported yet/i)).toBeInTheDocument();
  });

  it('shows an unavailable state when the history request fails', async () => {
    server.use(http.get('/api/musicstream/listenbrainz-history', () =>
      HttpResponse.json({ data: null, error: 'boom', meta: {} }, { status: 500 })));
    renderWithQuery(<ListenHistoryPanel />);
    expect(await screen.findByText(/listen history unavailable/i)).toBeInTheDocument();
  });
});
