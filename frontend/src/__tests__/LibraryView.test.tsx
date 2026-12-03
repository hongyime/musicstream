import { describe, expect, it } from 'vitest';
import { screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { server } from './server';
import { ok, renderWithQuery } from './utils';
import { LibraryView } from '../components/LibraryView';

const item = (id: number, title: string) => ({
  id, title, artist: 'Band', album: 'LP', status: 'downloaded', format: 'mp3',
  blocked: false, duration_ms: 180000, file_path: null,
});

describe('LibraryView', () => {
  it('lists library items and the total', async () => {
    server.use(http.get('/api/musicstream/library', () =>
      HttpResponse.json(ok({ items: [item(1, 'Love Song')], total: 1, page: 1, page_size: 50 }))));
    renderWithQuery(<LibraryView />);
    expect(await screen.findByText('Love Song')).toBeInTheDocument();
    expect(screen.getByText(/1 track\(s\)/)).toBeInTheDocument();
  });

  it('sends the search term as q after debounce', async () => {
    const seen: string[] = [];
    server.use(http.get('/api/musicstream/library', ({ request }) => {
      const q = new URL(request.url).searchParams.get('q') ?? '';
      seen.push(q);
      return HttpResponse.json(ok({ items: q ? [item(2, 'Lovely')] : [], total: q ? 1 : 0, page: 1, page_size: 50 }));
    }));
    renderWithQuery(<LibraryView />);
    await userEvent.type(screen.getByPlaceholderText(/search/i), 'love');
    expect(await screen.findByText('Lovely')).toBeInTheDocument();
    await waitFor(() => expect(seen).toContain('love'));
  });

  it('shows an empty-state message', async () => {
    server.use(http.get('/api/musicstream/library', () =>
      HttpResponse.json(ok({ items: [], total: 0, page: 1, page_size: 50 }))));
    renderWithQuery(<LibraryView />);
    expect(await screen.findByText('Library is empty.')).toBeInTheDocument();
  });
});
