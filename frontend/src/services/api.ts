// musicstream/frontend/src/services/api.ts
//
// API client. Audit #22: mutating endpoints require Bearer auth on the
// daemon (DAEMON_API_TOKEN).  The token is stored in localStorage so it
// survives tab close / browser restart for operator convenience — paste
// once, use forever (until the operator hits Clear or rotates the token
// server-side).
//
// Trade-off accepted: localStorage IS readable by any XSS payload that
// runs in this origin.  Mitigations:
//  - This dashboard ships zero user-generated content (no comments,
//    no playlists from third parties, no rich text).  XSS surface is
//    effectively the operator's own browser extensions.
//  - The token only authorises the SAME operator's daemon, accessible
//    only over loopback or a trusted authenticated tunnel/proxy. Even a
//    leaked token from this origin can't be used from the public internet.
//  - The token rotates the moment the operator regenerates DAEMON_API_TOKEN
//    in .env and recreates the daemon container; the stale localStorage
//    value silently 401s and the TokenPrompt re-appears.
// Earlier audit hardening used sessionStorage — switched to localStorage
// at user request to avoid re-pasting after every OAuth redirect chain.
//
// We deliberately do NOT bake the token into env at build time:
//  - Vite-style import.meta.env values get inlined into the bundle and
//    served as plain text from /static/assets — anyone who can hit the
//    dashboard can read the token.
//  - Per-deploy rotation of the build artefact is heavyweight.

export interface ApiResponse<T> {
  data: T;
  error: string | null;
  meta: Record<string, unknown>;
}

const API_BASE = '/api/musicstream';
const TOKEN_STORAGE_KEY = 'musicstream.daemonToken';

export function getDaemonToken(): string | null {
  try {
    // Read from localStorage first (durable), then fall back to
    // sessionStorage so any token saved under the previous policy keeps
    // working until the user explicitly clears+re-enters it.
    const stored = localStorage.getItem(TOKEN_STORAGE_KEY);
    if (stored) return stored;
    return sessionStorage.getItem(TOKEN_STORAGE_KEY);
  } catch {
    return null;
  }
}

export function setDaemonToken(token: string | null): void {
  try {
    if (token) {
      localStorage.setItem(TOKEN_STORAGE_KEY, token);
      // Drop any sessionStorage copy left over from older builds so
      // there's only one source of truth.
      sessionStorage.removeItem(TOKEN_STORAGE_KEY);
    } else {
      localStorage.removeItem(TOKEN_STORAGE_KEY);
      sessionStorage.removeItem(TOKEN_STORAGE_KEY);
    }
  } catch {
    // localStorage can throw in private-browsing modes or when the
    // origin's storage quota is exhausted; degrade gracefully.
  }
  if (typeof window !== 'undefined') {
    window.dispatchEvent(new Event('musicstream:token-changed'));
  }
}

export async function fetchApi<T>(
  endpoint: string,
  options?: RequestInit,
): Promise<T> {
  const headers = new Headers(options?.headers || {});
  // Every operational API route requires the operator bearer token.
  const token = getDaemonToken();
  if (token) headers.set('Authorization', `Bearer ${token}`);

  const response = await fetch(`${API_BASE}${endpoint}`, {
    ...options,
    headers,
  });

  // 401/403/503 from the auth gate need to surface as actionable errors.
  if (response.status === 401 || response.status === 403) {
    throw new Error(
      'Daemon rejected your token (HTTP ' +
        response.status +
        '). Re-enter it via the dashboard token prompt.',
    );
  }
  if (response.status === 503) {
    // Could be auth not configured, or the daemon is starting up. Surface
    // the body so the user sees the real reason.
    let detail = 'Daemon unavailable (503).';
    try {
      const body = await response.json();
      if (body?.detail) detail = body.detail;
    } catch {
      // ignore
    }
    throw new Error(detail);
  }

  let result: ApiResponse<T>;
  try {
    result = (await response.json()) as ApiResponse<T>;
  } catch (e) {
    throw new Error(`HTTP ${response.status}: response was not JSON`, { cause: e });
  }

  if (!response.ok || result.error) {
    throw new Error(result.error || `HTTP error! status: ${response.status}`);
  }

  return result.data;
}

async function fetchRaw<T>(url: string, options?: RequestInit): Promise<T> {
  const headers = new Headers(options?.headers || {});
  const token = getDaemonToken();
  if (token) headers.set('Authorization', `Bearer ${token}`);
  const response = await fetch(url, { ...options, headers });
  if (!response.ok) throw new Error(`HTTP error! status: ${response.status}`);
  return response.json() as Promise<T>;
}

export interface ProviderLimiterMetrics {
  backoff_remaining_s?: number;
  signal_ratio?: number;
  request_count?: number;
  [key: string]: unknown;
}

export interface DeepHealth {
  status: 'ok' | 'degraded';
  reasons: string[];
  db?: boolean;
  scheduler_running?: boolean;
  last_run_age_seconds?: number | null;
  media_ready?: boolean;
  spotify_token?: { present: boolean; hours_left: number | null; expired: boolean; error?: string };
  spotify_api_auth_failed?: boolean;
  provider_limiter?: { enabled: boolean; mode: string; window_s: number; providers: Record<string, ProviderLimiterMetrics> };
}

/** /health/deep answers 200 when healthy and 503 with the same body when
 *  degraded; both are a valid reading, so only other statuses are errors. */
export async function getDeepHealth(): Promise<DeepHealth> {
  const headers = new Headers();
  const token = getDaemonToken();
  if (token) headers.set('Authorization', `Bearer ${token}`);
  const response = await fetch('/health/deep', { headers });
  if (response.status !== 200 && response.status !== 503) {
    throw new Error(`HTTP error! status: ${response.status}`);
  }
  return (await response.json()) as DeepHealth;
}

export interface ReconcileReport {
  dry_run: boolean;
  would_link: number;
  linked: number;
  rejected: number;
  duplicate_orphans: number;
  kept_orphans: number;
  reclaimable_gb: number;
}

export interface BackgroundJob {
  job_id: string;
  kind: string;
  status: 'queued' | 'running' | 'completed' | 'failed';
  queued_at: string;
  started_at: string | null;
  completed_at: string | null;
  error: string | null;
  result: unknown;
}

export interface Track {
  id: number;
  title: string;
  artist: string;
  album: string | null;
  status: string;
  method: string | null;
  updated_at: string | null;
  blocked?: boolean;
}

export interface LibraryItem {
  id: number;
  title: string;
  artist: string;
  album: string | null;
  status: string;
  format: string | null;
  blocked: boolean;
  duration_ms: number | null;
  file_path: string | null;
}

// ── §W4 T39: ListenBrainz history (explicit sync, 30-day local retention) ──
export interface ListenHistoryItem {
  id: number;
  listened_at: string;
  track_id: number | null;
  recording_mbid: string | null;
  track_name: string;
  artist_name: string;
  release_name: string | null;
}

export interface ListenHistorySyncState {
  run_id: number;
  status: string;
  pages_processed: number;
  events_imported: number;
  last_error: string | null;
}

export interface ListenHistoryPage {
  items: ListenHistoryItem[];
  next_cursor: string | null;
  sync: ListenHistorySyncState | null;
}

export const musicstreamService = {
  getStats: () =>
    fetchApi<{
      total_tracks: number;
      downloaded: number;
      pending: number;
      failed: number;
      active: number;
      progress_pct: number;
    }>('/stats'),

  getTracks: (status: string) =>
    fetchApi<Track[]>(`/tracks?status=${encodeURIComponent(status)}`),

  getMetrics: () =>
    fetchApi<
      {
        id: string;
        method: string;
        success: number;
        fail: number;
        total: number;
        rate: number;
      }[]
    >('/metrics'),

  resetFailed: () => fetchApi<unknown>('/tracks/reset-failed', { method: 'POST' }),

  sync: () => fetchApi<unknown>('/sync', { method: 'POST' }),

  runIntegrityCheck: () => fetchApi<unknown>('/integrity', { method: 'POST' }),

  backup: () => fetchApi<BackgroundJob>('/backup', { method: 'POST' }),

  getJobs: () => fetchApi<{ items: BackgroundJob[] }>('/jobs'),

  getBurnRate: () => fetchApi<{
    rate_per_hour_recent: number;
    rate_per_hour_24h_avg: number;
    eta_days_at_recent_rate: number | null;
    eta_days_at_24h_rate: number | null;
  }>('/burn-rate'),

  fullBackfill: () => fetchApi<BackgroundJob>('/full-backfill', { method: 'POST' }),
  savedAlbumsSync: () => fetchApi<BackgroundJob>('/saved-albums-sync', { method: 'POST' }),
  followedArtistsSync: () => fetchApi<BackgroundJob>('/followed-artists-sync', { method: 'POST' }),
  likedArtistsExpand: () => fetchApi<BackgroundJob>('/liked-artists-expand', { method: 'POST' }),
  requeueStale: () => fetchApi<{ requeued: number }>('/tracks/requeue-stale', { method: 'POST' }),
  upgradePass: () => fetchApi<unknown>('/upgrade-pass', { method: 'POST' }),
  discoverWeekly: () => fetchApi<unknown>('/discover-weekly', { method: 'POST' }),
  validateInvalidTracks: () => fetchRaw('/admin/validate-invalid-tracks', { method: 'POST' }),
  cleanupOrphansDryRun: () => fetchRaw('/admin/cleanup-orphans?dry_run=true', { method: 'POST' }),
  cleanupInvalidTracksDryRun: () => fetchRaw('/admin/cleanup-invalid-tracks?dry_run=true', { method: 'POST' }),
  reconcileDiskDryRun: () => fetchApi<BackgroundJob>('/reconcile-disk?dry_run=true', { method: 'POST' }),

  getListenHistory: (limit: number = 20, cursor?: string | null) =>
    fetchApi<ListenHistoryPage>(
      `/listenbrainz-history?limit=${limit}${cursor ? `&cursor=${encodeURIComponent(cursor)}` : ''}`,
    ),

  syncListenHistory: () =>
    fetchApi<{ run_id: number; status: string }>('/listenbrainz-history/sync', { method: 'POST' }),

  deleteListenHistory: () =>
    fetchApi<{ deleted: number }>('/listenbrainz-history', { method: 'DELETE' }),

  exportListenHistory: async (format: 'json' | 'csv') => {
    const headers = new Headers();
    const token = getDaemonToken();
    if (token) headers.set('Authorization', `Bearer ${token}`);
    const response = await fetch(`${API_BASE}/listenbrainz-history/export?format=${format}`, { headers });
    if (response.status === 401 || response.status === 403) {
      throw new Error(
        'Daemon rejected your token (HTTP ' +
          response.status +
          '). Re-enter it via the dashboard token prompt.',
      );
    }
    if (!response.ok) throw new Error(`HTTP error! status: ${response.status}`);
    const url = URL.createObjectURL(await response.blob());
    const anchor = document.createElement('a');
    anchor.href = url;
    anchor.download = `listenbrainz-history.${format}`;
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
    URL.revokeObjectURL(url);
  },

  getAuthStatus: () =>
    fetchApi<{
      status: 'authenticated' | 'needs_auth' | 'missing_config';
      client_id: string | null;
      redirect_uri: string;
      token_hours_left?: number | null;
      token_degraded?: boolean;
    }>('/auth/status'),

  getArtworkReport: () => fetchRaw<{
    database: { coverage_percentage: number };
    missing_by_album: unknown[];
    missing_by_artist: unknown[];
    summary: { artwork_health: 'healthy' | 'degraded' };
  }>('/api/artwork-report'),

  refreshArtwork: (mode: string = "missing", limit: number = 10, dryRun: number = 0) =>
    fetchRaw(`/api/artwork-refresh?mode=${mode}&limit=${limit}&dry_run=${dryRun}`, { method: 'POST' }),

  // ── §W3 T24/T25: Library search ──────────────────────────────────────
  getLibrary: (params: {
    q?: string; artist?: string; album?: string; format?: string;
    status?: string; page?: number; page_size?: number;
  }) => {
    const usp = new URLSearchParams();
    if (params.q) usp.set('q', params.q);
    if (params.artist) usp.set('artist', params.artist);
    if (params.album) usp.set('album', params.album);
    if (params.format) usp.set('format', params.format);
    if (params.status) usp.set('status', params.status);
    usp.set('page', String(params.page ?? 1));
    usp.set('page_size', String(params.page_size ?? 50));
    return fetchApi<{
      items: LibraryItem[];
      total: number; page: number; page_size: number;
    }>(`/library?${usp.toString()}`);
  },

  // ── §W3 T13/T26: block / unblock ─────────────────────────────────────
  blockTrack: (id: number) =>
    fetchApi<{ id: number; blocked: boolean }>(`/tracks/${id}/block`, { method: 'POST' }),
  unblockTrack: (id: number) =>
    fetchApi<{ id: number; blocked: boolean }>(`/tracks/${id}/unblock`, { method: 'POST' }),

  // ── §W3 T23: discover-weekly trigger ──────────────────────────────────
  runDiscoverWeekly: () => fetchApi<unknown>('/discover-weekly', { method: 'POST' }),
};

