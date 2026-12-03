import { useQuery } from '@tanstack/react-query';
import { AlertTriangle, HeartPulse } from 'lucide-react';
import { getDeepHealth } from '../services/api';
import { StatusBadge } from './StatusBadge';

/** C3: deep-health + adaptive-limiter telemetry on the dashboard. */
export function DeepHealthPanel() {
  const { data, isError } = useQuery({
    queryKey: ['deep-health'],
    queryFn: getDeepHealth,
    refetchInterval: 15000,
    placeholderData: (prev) => prev,
  });

  if (isError && !data) {
    return <div className="card p-4 text-sm text-error">Deep health unavailable.</div>;
  }
  if (!data) {
    return <div className="card p-4 text-sm text-muted animate-pulse">Loading deep health…</div>;
  }

  const backedOff = Object.entries(data.provider_limiter?.providers ?? {})
    .filter(([, m]) => (m.backoff_remaining_s ?? 0) > 0);
  const token = data.spotify_token;

  return (
    <div className="card p-4 space-y-3">
      <div className="flex items-center justify-between">
        <div className="flex items-center space-x-2">
          <HeartPulse size={16} className="text-muted" />
          <h2 className="text-sm uppercase tracking-wider text-muted font-bold">Deep health: {data.status}</h2>
        </div>
        <StatusBadge label={data.status} status={data.status === 'ok' ? 'online' : 'warning'} />
      </div>

      {data.reasons.length > 0 && (
        <ul className="flex flex-wrap gap-2">
          {data.reasons.map((r) => (
            <li key={r} className="text-[11px] font-mono px-2 py-0.5 rounded bg-warning/10 text-warning">{r}</li>
          ))}
        </ul>
      )}

      {backedOff.length > 0 && (
        <div role="alert" className="flex items-start space-x-2 text-xs bg-error/10 border border-error/20 rounded p-2">
          <AlertTriangle size={14} className="text-error mt-0.5" />
          <span>
            Provider backoff:{' '}
            {backedOff.map(([name, m]) => `${name} (${Math.round(m.backoff_remaining_s ?? 0)}s)`).join(', ')}
          </span>
        </div>
      )}

      {(token?.expired || data.spotify_api_auth_failed) && (
        <p className="text-xs text-warning">
          {token?.expired ? 'Spotify token expired' : 'Spotify API auth failing'} — reconnect from Settings.
        </p>
      )}
    </div>
  );
}
