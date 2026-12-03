import { afterEach, describe, expect, it, vi } from 'vitest';
import { act, renderHook } from '@testing-library/react';
import { useHealthWS } from '../hooks/useHealthWS';

class FakeSocket {
  static last: FakeSocket | null = null;
  onopen: (() => void) | null = null;
  onmessage: ((e: { data: string }) => void) | null = null;
  onerror: ((e: unknown) => void) | null = null;
  onclose: (() => void) | null = null;
  url: string;
  constructor(url: string) { this.url = url; FakeSocket.last = this; }
  close() {}
}

describe('useHealthWS', () => {
  afterEach(() => vi.unstubAllGlobals());

  it('connects and exposes health frames', () => {
    vi.stubGlobal('WebSocket', FakeSocket);
    const { result } = renderHook(() => useHealthWS());
    act(() => FakeSocket.last!.onopen!());
    expect(result.current.isConnected).toBe(true);
    const frame = [{ service: 'Database', status: 'online', updated_at: '2026-12-03T00:00:00Z' }];
    act(() => FakeSocket.last!.onmessage!({ data: JSON.stringify(frame) }));
    expect(result.current.healthData).toEqual(frame);
    act(() => FakeSocket.last!.onmessage!({ data: 'not json' }));
    expect(result.current.healthData).toEqual(frame);
  });
});
