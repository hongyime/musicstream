import { useState } from 'react';
import { useMutation, useQuery } from '@tanstack/react-query';
import { AlertTriangle, Download, History, RefreshCw, Trash2 } from 'lucide-react';
import { musicstreamService, type ListenHistoryItem } from '../services/api';
import { Button } from './Button';
import { InlineConfirm } from './InlineToast';
import { StatusBadge } from './StatusBadge';

const PAGE_SIZE = 20;

export function ListenHistoryPanel() {
  const [extraItems, setExtraItems] = useState<ListenHistoryItem[]>([]);
  const [extraCursor, setExtraCursor] = useState<string | null | undefined>(undefined);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [exporting, setExporting] = useState<'json' | 'csv' | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);

  const { data, isLoading, isError, refetch } = useQuery({
    queryKey: ['listen-history'],
    queryFn: () => musicstreamService.getListenHistory(PAGE_SIZE),
    refetchInterval: (query) => (query.state.data?.sync?.status === 'running' ? 3000 : false),
  });

  const resetPaging = () => {
    setExtraItems([]);
    setExtraCursor(undefined);
  };

  const syncMutation = useMutation({
    mutationFn: musicstreamService.syncListenHistory,
    onSuccess: () => {
      setActionError(null);
      resetPaging();
      void refetch();
    },
    onError: (e) => setActionError(e instanceof Error ? e.message : 'History sync could not be started.'),
  });

  const deleteMutation = useMutation({
    mutationFn: musicstreamService.deleteListenHistory,
    onSuccess: () => {
      setActionError(null);
      setConfirmDelete(false);
      resetPaging();
      void refetch();
    },
    onError: (e) => setActionError(e instanceof Error ? e.message : 'Listen history could not be deleted.'),
  });

  const loadMore = async () => {
    const cursor = extraCursor === undefined ? data?.next_cursor : extraCursor;
    if (!cursor) return;
    setActionError(null);
    try {
      const page = await musicstreamService.getListenHistory(PAGE_SIZE, cursor);
      setExtraItems((prev) => [...prev, ...page.items]);
      setExtraCursor(page.next_cursor);
    } catch (e) {
      setActionError(e instanceof Error ? e.message : 'Could not load more history.');
    }
  };

  const exportAs = async (format: 'json' | 'csv') => {
    setActionError(null);
    setExporting(format);
    try {
      await musicstreamService.exportListenHistory(format);
    } catch (e) {
      setActionError(e instanceof Error ? e.message : 'History export failed.');
    } finally {
      setExporting(null);
    }
  };

  const items = [...(data?.items ?? []), ...extraItems];
  const nextCursor = extraCursor === undefined ? (data?.next_cursor ?? null) : extraCursor;
  const sync = data?.sync ?? null;
  const syncRunning = sync?.status === 'running';

  return (
    <div className="card p-4 space-y-3">
      <div className="flex items-center justify-between">
        <div className="flex items-center space-x-2">
          <History size={16} className="text-muted" />
          <h2 className="text-sm uppercase tracking-wider text-muted font-bold">Listen history (30 days)</h2>
        </div>
        {sync && (
          <StatusBadge
            label={sync.status}
            status={sync.status === 'completed' ? 'online' : syncRunning ? 'processing' : 'warning'}
          />
        )}
      </div>

      {syncRunning && (
        <p className="text-xs text-muted">Sync running — {sync.events_imported} listens imported so far.</p>
      )}
      {sync && (sync.status === 'partial' || sync.status === 'failed') && (
        <div role="alert" className="flex items-start space-x-2 text-xs bg-warning/10 border border-warning/20 rounded p-2">
          <AlertTriangle size={14} className="text-warning mt-0.5" />
          <span>
            Last sync {sync.status}
            {sync.last_error ? `: ${sync.last_error}` : ''}. Showing previously imported history.
          </span>
        </div>
      )}

      {isLoading && !data ? (
        <div className="text-sm text-muted animate-pulse">Loading listen history…</div>
      ) : isError && !data ? (
        <div className="text-sm text-error">Listen history unavailable.</div>
      ) : items.length === 0 ? (
        <p className="text-sm text-muted">No listening history imported yet.</p>
      ) : (
        <ul className="space-y-1.5">
          {items.map((item) => (
            <li key={item.id} className="flex items-baseline justify-between gap-3 px-1 py-0.5">
              <span className="min-w-0">
                <span className="text-sm text-primary font-medium">{item.track_name}</span>{' '}
                <span className="text-sm text-secondary">{item.artist_name}</span>
                {item.release_name && <span className="text-xs text-muted"> — {item.release_name}</span>}
              </span>
              <span className="text-[11px] text-muted font-mono whitespace-nowrap">
                {new Date(item.listened_at).toLocaleString()}
              </span>
            </li>
          ))}
        </ul>
      )}

      {nextCursor && items.length > 0 && (
        <Button variant="ghost" size="sm" onClick={loadMore}>
          Load more
        </Button>
      )}

      {actionError && (
        <p role="alert" className="text-xs text-error">{actionError}</p>
      )}

      {confirmDelete ? (
        <InlineConfirm
          prompt="Delete all imported listen history?"
          onConfirm={() => deleteMutation.mutate()}
          onCancel={() => setConfirmDelete(false)}
        />
      ) : (
        <div className="flex flex-wrap gap-2 pt-1">
          <Button
            variant="primary"
            size="sm"
            icon={<RefreshCw size={14} />}
            onClick={() => syncMutation.mutate()}
            isLoading={syncMutation.isPending || syncRunning}
          >
            Sync now
          </Button>
          <Button
            variant="ghost"
            size="sm"
            icon={<Download size={14} />}
            onClick={() => exportAs('json')}
            isLoading={exporting === 'json'}
            disabled={items.length === 0}
          >
            Export JSON
          </Button>
          <Button
            variant="ghost"
            size="sm"
            icon={<Download size={14} />}
            onClick={() => exportAs('csv')}
            isLoading={exporting === 'csv'}
            disabled={items.length === 0}
          >
            Export CSV
          </Button>
          <Button
            variant="ghost"
            size="sm"
            icon={<Trash2 size={14} />}
            onClick={() => setConfirmDelete(true)}
            disabled={items.length === 0 || deleteMutation.isPending}
          >
            Delete history
          </Button>
        </div>
      )}
    </div>
  );
}
