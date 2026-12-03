import { useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { musicstreamService, type BackgroundJob, type ReconcileReport } from '../services/api';
import { Button } from './Button';
import { InlineConfirm, InlineToast } from './InlineToast';
import { useInlineToast } from '../hooks/useInlineToast';

function describeReconcile(report: ReconcileReport): string {
  return `${report.dry_run ? 'Dry run: would link' : 'Linked'} ${report.dry_run ? report.would_link : report.linked} file(s), ` +
    `rejected ${report.rejected}, ${report.duplicate_orphans} duplicate orphan(s) — ${report.reclaimable_gb} GB reclaimable.`;
}

interface Operation {
  label: string;
  run: () => Promise<unknown>;
  confirm?: string;
  describe?: (result: unknown) => string;
}

export function OperationsPanel() {
  const queryClient = useQueryClient();
  const { data: burnRate } = useQuery({
    queryKey: ['burn-rate'], queryFn: musicstreamService.getBurnRate, refetchInterval: 5000,
  });
  const { data: jobs } = useQuery({
    queryKey: ['jobs'], queryFn: musicstreamService.getJobs, refetchInterval: 3000,
  });
  const { toast, show } = useInlineToast();
  const [pending, setPending] = useState<Operation | null>(null);
  const action = useMutation({
    mutationFn: ({ run }: Operation) => run(),
    onSuccess: (_data, operation) => {
      show(operation.describe ? operation.describe(_data) : `${operation.label} started.`);
      queryClient.invalidateQueries({ queryKey: ['jobs'] });
    },
    onError: (error: Error, operation) => show(`${operation.label} failed: ${error.message}`, 'error'),
  });
  const operations: Operation[] = [
    { label: 'Sync', run: musicstreamService.sync },
    { label: 'Full backfill', run: musicstreamService.fullBackfill, confirm: 'Run the full Spotify backfill? This can take a long time.' },
    { label: 'Saved albums', run: musicstreamService.savedAlbumsSync },
    { label: 'Followed artists', run: musicstreamService.followedArtistsSync },
    { label: 'Liked artists', run: musicstreamService.likedArtistsExpand },
    { label: 'Integrity', run: musicstreamService.runIntegrityCheck, confirm: 'Run a full integrity scan in the background?' },
    { label: 'Backup', run: musicstreamService.backup },
    { label: 'Requeue stale', run: musicstreamService.requeueStale, confirm: 'Requeue stale downloading tracks?' },
    { label: 'Reset failed', run: musicstreamService.resetFailed, confirm: 'Reset all failed tracks to pending?' },
    { label: 'Upgrade pass', run: musicstreamService.upgradePass, confirm: 'Requeue eligible downloads for the quality upgrade pass?' },
    { label: 'Discover weekly', run: musicstreamService.discoverWeekly },
    { label: 'Validate metadata', run: musicstreamService.validateInvalidTracks },
    { label: 'Inspect orphans', run: musicstreamService.cleanupOrphansDryRun },
    { label: 'Inspect invalid', run: musicstreamService.cleanupInvalidTracksDryRun },
    // Walks the whole library, so it runs as a background job; its report
    // appears in the jobs list below when it finishes.
    { label: 'Reconcile disk (dry run)', run: musicstreamService.reconcileDiskDryRun },
  ];
  const run = (operation: Operation) => {
    if (operation.confirm) setPending(operation);
    else action.mutate(operation);
  };

  return (
    <div className="pt-6 border-t border-border space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h3 className="text-sm uppercase tracking-widest text-muted font-bold">Operations</h3>
          <p className="text-xs text-secondary mt-1">
            {burnRate ? `${burnRate.rate_per_hour_recent}/hr recent · ${burnRate.rate_per_hour_24h_avg}/hr (24h) · ETA ${burnRate.eta_days_at_24h_rate ?? '—'} days` : 'Loading live burn rate…'}
          </p>
        </div>
      </div>
      {pending?.confirm && (
        <InlineConfirm
          prompt={pending.confirm}
          onConfirm={() => { action.mutate(pending); setPending(null); }}
          onCancel={() => setPending(null)}
        />
      )}
      <InlineToast toast={toast} />
      <div className="flex flex-wrap gap-2">
        {operations.map((operation) => (
          <Button key={operation.label} variant="ghost" size="sm" onClick={() => run(operation)} isLoading={action.isPending}>
            {operation.label}
          </Button>
        ))}
      </div>
      <div className="space-y-1 text-xs">
        {(jobs?.items ?? []).slice(0, 8).map((job: BackgroundJob) => (
          <div key={job.job_id} className="flex gap-2 border-t border-border/50 pt-1">
            <span className="font-mono text-muted">{job.kind}</span>
            <span className={job.status === 'failed' ? 'text-error' : 'text-secondary'}>{job.status}</span>
            {job.error && <span className="text-error truncate">{job.error}</span>}
            {job.kind === 'reconcile_disk' && job.status === 'completed' && job.result != null && (
              <span className="text-secondary truncate">{describeReconcile(job.result as ReconcileReport)}</span>
            )}
          </div>
        ))}
        {!jobs?.items.length && <span className="text-muted">No manual jobs yet.</span>}
      </div>
    </div>
  );
}
