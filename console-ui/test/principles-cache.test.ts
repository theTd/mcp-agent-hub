import { expect, it, vi } from 'vitest';
import { createPrinciplesCache } from '../src/principles-cache';
import type { ConsolePrincipleRow } from '../src/approval-deck';

const example: ConsolePrincipleRow = {
  principle_id: 'p1', text: '仅查状态', decision: 'permit', subject_kind: 'exec',
  subject_family: 'exec|git', scope: 'group', created_at: 100,
};

it('shares an in-flight request and result between consumers of the same session', async () => {
  const cache = createPrinciplesCache();
  const load = vi.fn(async (_id: string) => ({ principles: [example] }));
  const deck = vi.fn();
  const inspector = vi.fn();
  cache.subscribe('a', 'team', load, deck);
  cache.subscribe('a', 'team', load, inspector);
  await Promise.resolve();
  expect(load).toHaveBeenCalledTimes(1);
  expect(deck).toHaveBeenLastCalledWith({ rows: [example], error: '' });
  expect(inspector).toHaveBeenLastCalledWith({ rows: [example], error: '' });
});

it('reloads mounted group peers, evicts hidden group peers, and leaves unrelated entries cached', async () => {
  const cache = createPrinciplesCache();
  const load = vi.fn(async (_id: string) => ({ principles: [example] }));
  const a = vi.fn();
  const b = vi.fn();
  cache.subscribe('a', 'team', load, a);
  cache.subscribe('b', 'team', load, b);
  const hide = cache.subscribe('c', 'team', load, vi.fn());
  cache.subscribe('d', 'other', load, vi.fn());
  await Promise.resolve();
  hide();
  load.mockClear();
  load.mockResolvedValue({ principles: [] });
  cache.invalidate('a', 'team');
  expect(load.mock.calls.map(([id]) => id)).toEqual(['a', 'b']);
  await Promise.resolve();
  expect(a).toHaveBeenLastCalledWith({ rows: [], error: '' });
  expect(b).toHaveBeenLastCalledWith({ rows: [], error: '' });
  cache.subscribe('c', 'team', load, vi.fn());
  cache.subscribe('d', 'other', load, vi.fn());
  expect(load.mock.calls.map(([id]) => id)).toEqual(['a', 'b', 'c']);
});

it('aborts on last unsubscribe and rejects a late response when the session is reopened', async () => {
  const cache = createPrinciplesCache();
  let resolveOld!: (data: { principles: ConsolePrincipleRow[] }) => void;
  const old = vi.fn((_id: string, _signal: AbortSignal) =>
    new Promise<{ principles: ConsolePrincipleRow[] }>((resolve) => { resolveOld = resolve; }));
  const listener = vi.fn();
  const hide = cache.subscribe('a', null, old, listener);
  hide();
  expect(old.mock.calls[0][1].aborted).toBe(true);
  const fresh = vi.fn();
  cache.subscribe('a', null, async () => ({ principles: [] }), fresh);
  resolveOld({ principles: [example] });
  await Promise.resolve();
  expect(listener).toHaveBeenCalledTimes(1);
  expect(fresh).toHaveBeenLastCalledWith({ rows: [], error: '' });
});
