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
  protocols: string[];
  constructor(url: string, protocols: string[] = []) {
    this.url = url;
    this.protocols = protocols;
    FakeSocket.last = this;
  }
  close() {}
}

describe('useHealthWS', () => {
  afterEach(() => {
    localStorage.clear();
    vi.unstubAllGlobals();
  });

  it('connects and exposes health frames', () => {
    localStorage.setItem('musicstream.daemonToken', 'test-token');
    vi.stubGlobal('WebSocket', FakeSocket);
    const { result } = renderHook(() => useHealthWS());
    expect(FakeSocket.last!.protocols).toHaveLength(2);
    expect(FakeSocket.last!.protocols[0]).toBe('musicstream.v1');
    expect(FakeSocket.last!.protocols[1]).toMatch(/^bearer\./);
    act(() => FakeSocket.last!.onopen!());
    expect(result.current.isConnected).toBe(true);
    const frame = [{ service: 'Database', status: 'online', updated_at: '2026-12-03T00:00:00Z' }];
    act(() => FakeSocket.last!.onmessage!({ data: JSON.stringify(frame) }));
    expect(result.current.healthData).toEqual(frame);
    act(() => FakeSocket.last!.onmessage!({ data: 'not json' }));
    expect(result.current.healthData).toEqual(frame);
  });
});
