import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { normalizeSession } from '../src/hub-types';
import { createTranscriptPoller } from '../src/transcript-poller';
import type { TranscriptData } from '../src/transcript-poller';

const session = (id: string, fields = {}) =>
  normalizeSession({ session_id: id, status: 'running', process_alive: true, ...fields })!;

let poller: ReturnType<typeof createTranscriptPoller>;

beforeEach(() => {
  vi.useFakeTimers();
  vi.spyOn(document, 'hidden', 'get').mockReturnValue(false);
});
afterEach(() => {
  poller?.destroy();
  vi.useRealTimers();
});

describe('transcript poller', () => {
  it('owns one reader per slot and keeps a 250 ms minimum across rapid slot replacements', async () => {
    const starts: { id: string; at: number }[] = [];
    poller = createTranscriptPoller({ transcript: async (id) => {
      starts.push({ id, at: Date.now() });
      return { entries: [] };
    } });
    const dispose = poller.register(0, session('a'), vi.fn())!;
    poller.register(1, session('b'), vi.fn());
    await vi.advanceTimersByTimeAsync(1);
    const c = poller.register(0, session('c'), vi.fn())!;
    dispose.dispose();
    for (let i = 0; i < 20; i++) c.refresh();
    await vi.advanceTimersByTimeAsync(248);
    expect(starts.map(({ id }) => id)).toEqual(['a', 'b']);
    await vi.advanceTimersByTimeAsync(1);
    expect(starts.map(({ id }) => id).sort()).toEqual(['a', 'b', 'b', 'c']);
    expect(starts[3].at - starts[0].at).toBe(250);
  });

  it('aborts replaced and hidden readers and ignores an older response delivered after the replacement', async () => {
    const requests: { signal: AbortSignal; resolve(data: TranscriptData): void }[] = [];
    poller = createTranscriptPoller({ transcript: (_, __, ___, signal) =>
      new Promise((resolve) => requests.push({ signal, resolve })) });
    const stale = vi.fn();
    const fresh = vi.fn();
    poller.register(0, session('old'), stale);
    await vi.advanceTimersByTimeAsync(1);
    poller.register(0, session('new'), fresh);
    expect(requests[0].signal.aborted).toBe(true);
    await vi.advanceTimersByTimeAsync(249);
    requests[1].resolve({ version: 'new' });
    requests[0].resolve({ version: 'stale' });
    await vi.advanceTimersByTimeAsync(1);
    expect(stale).not.toHaveBeenCalled();
    expect(fresh).toHaveBeenCalledWith({ version: 'new' });
    await vi.advanceTimersByTimeAsync(249);
    vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('hidden');
    document.dispatchEvent(new Event('visibilitychange'));
    expect(requests[2].signal.aborted).toBe(true);
    await vi.advanceTimersByTimeAsync(1000);
    expect(requests).toHaveLength(3);
    vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible');
    document.dispatchEvent(new Event('visibilitychange'));
    await vi.advanceTimersByTimeAsync(1);
    expect(requests).toHaveLength(4);
    poller.setEnabled(false);
    expect(requests[3].signal.aborted).toBe(true);
    await vi.advanceTimersByTimeAsync(1000);
    expect(requests).toHaveLength(4);
  });

  it('coalesces forced refreshes and loads up to 400 entries with no overlapping requests', async () => {
    let finish: (data: TranscriptData) => void = () => undefined;
    const transcript = vi.fn()
      .mockImplementationOnce(() => new Promise<TranscriptData>((resolve) => { finish = resolve; }))
      .mockResolvedValue({ version: 'later' });
    poller = createTranscriptPoller({ transcript });
    const reader = poller.register(0, session('a'), vi.fn())!;
    await vi.advanceTimersByTimeAsync(1);
    expect(transcript.mock.calls[0].slice(0, 3)).toEqual(['a', 80, '']);
    reader.loadMore();
    reader.loadMore();
    reader.loadMore();
    reader.refresh();
    await vi.advanceTimersByTimeAsync(300);
    expect(transcript).toHaveBeenCalledTimes(1);
    finish({ version: 'original' });
    await vi.advanceTimersByTimeAsync(1);
    expect(transcript).toHaveBeenCalledTimes(2);
    expect(transcript.mock.calls[1].slice(0, 3)).toEqual(['a', 400, '']);
  });

  it('uses since until the 10-second full refresh and excludes queued or starting launches', async () => {
    const transcript = vi.fn(async (_id, _limit, since) => since ? { unchanged: true } : { version: 'v1' });
    poller = createTranscriptPoller({ transcript });
    expect(poller.register(0, session('starting', { status: 'starting', process_alive: false }), vi.fn())).toBeNull();
    expect(poller.register(0, session('queued', { queue: { position: 1 } }), vi.fn())).toBeNull();
    expect(poller.register(0, session('pending', { launch_pending: true }), vi.fn())).toBeNull();
    await vi.advanceTimersByTimeAsync(500);
    expect(transcript).not.toHaveBeenCalled();
    poller.register(1, session('ready'), vi.fn());
    await vi.advanceTimersByTimeAsync(10_000);
    const since = transcript.mock.calls.map((call) => call[2]);
    expect(since[0]).toBe('');
    expect(since.slice(1, 40)).toEqual(Array(39).fill('v1'));
    expect(since[40]).toBe('');
  });
});
