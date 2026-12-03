import { useEffect, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { musicstreamService, type LibraryItem } from '../services/api';
import { Button } from './Button';
import { DataTable } from './DataTable';
import { StatusBadge } from './StatusBadge';

export function LibraryView() {
  const queryClient = useQueryClient();
  const [q, setQ] = useState('');
  const [debouncedQ, setDebouncedQ] = useState('');
  const [fmt, setFmt] = useState('');
  const [statusFilter, setStatusFilter] = useState('');
  const [page, setPage] = useState(1);
  const pageSize = 50;

  // Debounce the search box so typing doesn't hammer the API.
  useEffect(() => {
    const t = setTimeout(() => { setDebouncedQ(q); setPage(1); }, 300);
    return () => clearTimeout(t);
  }, [q]);

  const { data, isLoading } = useQuery({
    queryKey: ['library', debouncedQ, fmt, statusFilter, page],
    queryFn: () =>
      musicstreamService.getLibrary({
        q: debouncedQ || undefined,
        format: fmt || undefined,
        status: statusFilter || undefined,
        page,
        page_size: pageSize,
      }),
    placeholderData: (prev) => prev,
  });

  const unblockMut = useMutation({
    mutationFn: (id: number) => musicstreamService.unblockTrack(id),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ['library'] }),
  });

  const total = data?.total ?? 0;
  const totalPages = Math.max(1, Math.ceil(total / pageSize));

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center gap-2">
        <input
          value={q}
          onChange={(e) => setQ(e.target.value)}
          placeholder="Search title / artist / album…"
          className="flex-1 min-w-[220px] bg-white/5 border border-border rounded-lg px-4 py-2 text-sm text-primary placeholder:text-muted focus:outline-none focus:border-success/40"
        />
        <select
          value={fmt}
          onChange={(e) => { setFmt(e.target.value); setPage(1); }}
          className="bg-white/5 border border-border rounded-lg px-3 py-2 text-sm text-secondary"
        >
          <option value="">All formats</option>
          <option value="mp3">MP3</option>
          <option value="flac">FLAC</option>
        </select>
        <select
          value={statusFilter}
          onChange={(e) => { setStatusFilter(e.target.value); setPage(1); }}
          className="bg-white/5 border border-border rounded-lg px-3 py-2 text-sm text-secondary"
        >
          <option value="">All statuses</option>
          <option value="downloaded">Downloaded</option>
          <option value="pending">Pending</option>
          <option value="failed">Failed</option>
        </select>
      </div>

      <DataTable<LibraryItem>
        data={data?.items ?? []}
        isLoading={isLoading}
        columns={[
          { header: 'Title', accessor: 'title', className: 'text-primary font-medium' },
          { header: 'Artist', accessor: 'artist' },
          { header: 'Album', accessor: (r: LibraryItem) => r.album ?? '-' },
          {
            header: 'Format', accessor: (r: LibraryItem) =>
              <span className="uppercase text-xs opacity-70">{r.format ?? '-'}</span>,
          },
          { header: 'Status', accessor: (r: LibraryItem) =>
            <StatusBadge label={r.status} status={r.status === 'downloaded' ? 'online' : r.status === 'failed' ? 'offline' : 'idle'} /> },
          { header: '', accessor: (r: LibraryItem) =>
            r.blocked
              ? (
                <span className="flex items-center gap-2">
                  <span className="text-[10px] uppercase tracking-widest text-error font-bold">Blocked</span>
                  <Button variant="ghost" size="sm" onClick={() => unblockMut.mutate(r.id)} disabled={unblockMut.isPending}>Unblock</Button>
                </span>
              )
              : null },
        ]}
        maxHeight="calc(100vh - 320px)"
        emptyMessage={debouncedQ ? `No results for "${debouncedQ}"` : 'Library is empty.'}
      />

      <div className="flex items-center justify-between text-xs text-muted px-1">
        <span>{total.toLocaleString()} track(s)</span>
        <div className="flex items-center gap-2">
          <Button variant="ghost" size="sm" onClick={() => setPage((p) => Math.max(1, p - 1))} disabled={page <= 1}>
            Prev
          </Button>
          <span className="font-mono">{page} / {totalPages}</span>
          <Button variant="ghost" size="sm" onClick={() => setPage((p) => Math.min(totalPages, p + 1))} disabled={page >= totalPages}>
            Next
          </Button>
        </div>
      </div>
    </div>
  );
}
