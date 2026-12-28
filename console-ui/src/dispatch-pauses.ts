import { useEffect, useRef, useState } from 'preact/hooks';
import type { DispatchPause, DispatchState } from './hub-types';

export type DispatchScope = Pick<DispatchPause, 'scope_kind' | 'scope_id'>;

export interface DispatchApi {
  /** `null`: this Hub has no pauses, or this page may not set them. */
  dispatchPauses(options?: { signal?: AbortSignal }): Promise<DispatchState | null>;
  pauseDispatch(scope: DispatchScope, paused: boolean, revision: number): Promise<DispatchState | null>;
}

export const scopeKey = ({ scope_kind: kind, scope_id: id }: DispatchScope) => `${kind} ${id}`;

/** The pauses in force, read when `active` and again after every change, whether it worked or not. */
export function useDispatch(api: Partial<DispatchApi>, active: boolean) {
  const { dispatchPauses: read, pauseDispatch: write } = api;
  const [state, setState] = useState<DispatchState | null>();
  const [error, setError] = useState('');
  const [busy, setBusy] = useState('');
  const lock = useRef(false);
  const fail = (reason: unknown) => setError(reason instanceof Error ? reason.message : String(reason));

  useEffect(() => {
    if (!active || !read) return undefined;
    const controller = new AbortController();
    read({ signal: controller.signal }).then((next) => {
      if (!controller.signal.aborted) { setState(next); setError(''); }
    }, (reason) => { if (!controller.signal.aborted) fail(reason); });
    return () => controller.abort();
  }, [active, read]);

  const find = (scope: DispatchScope) => state?.pauses.find((pause) => scopeKey(pause) === scopeKey(scope));

  async function set(scope: DispatchScope, paused: boolean): Promise<boolean> {
    if (lock.current || !read || !write) return false;
    lock.current = true;
    setBusy(scopeKey(scope));
    setError('');
    try {
      setState(await write(scope, paused, find(scope)?.scope_revision ?? 0));
      return true;
    } catch (reason) {
      fail(reason);
      // Someone else may have changed it: show what holds now, and let the person decide again.
      await read().then(setState, () => undefined);
      return false;
    } finally {
      lock.current = false;
      setBusy('');
    }
  }

  return { state: read ? state : null, error, busy, find, set };
}
