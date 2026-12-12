import type { ConsolePrincipleRow } from './approval-deck';

export interface PrinciplesSnapshot {
  rows: ConsolePrincipleRow[] | null;
  error: string;
}

type Listener = (snapshot: PrinciplesSnapshot) => void;
type Loader = (id: string, signal: AbortSignal) => Promise<{ principles: ConsolePrincipleRow[] }>;
interface Entry {
  group: string | null;
  listeners: Map<Listener, Loader>;
  value: PrinciplesSnapshot;
  request?: AbortController;
}

const pending: PrinciplesSnapshot = { rows: null, error: '' };

export function createPrinciplesCache() {
  const entries = new Map<string, Entry>();

  function publish(entry: Entry, value: PrinciplesSnapshot) {
    entry.value = value;
    for (const listen of entry.listeners.keys()) listen(value);
  }

  function abort(entry: Entry) {
    entry.request?.abort();
    entry.request = undefined;
  }

  async function load(id: string, entry: Entry) {
    const loader = entry.listeners.values().next().value;
    if (!loader || entry.request) return;
    const controller = new AbortController();
    entry.request = controller;
    try {
      const data = await loader(id, controller.signal);
      if (!controller.signal.aborted) publish(entry, { rows: data.principles ?? [], error: '' });
    } catch (error) {
      if (!controller.signal.aborted) publish(entry, {
        rows: null, error: error instanceof Error ? error.message : String(error),
      });
    } finally {
      if (entry.request === controller) entry.request = undefined;
    }
  }

  return {
    subscribe(id: string, group: string | null, loader: Loader, listen: Listener) {
      let entry = entries.get(id);
      if (!entry) {
        entry = { group, value: pending, listeners: new Map() };
        entries.set(id, entry);
      }
      entry.listeners.set(listen, loader);
      if (entry.group !== group) {
        entry.group = group;
        abort(entry);
        publish(entry, pending);
      } else {
        listen(entry.value);
      }
      if (!entry.value.rows) void load(id, entry);
      return () => {
        entry.listeners.delete(listen);
        if (!entry.listeners.size) abort(entry);
      };
    },
    invalidate(id: string, groupName?: string | null) {
      const group = groupName || entries.get(id)?.group;
      for (const [sessionId, entry] of entries) {
        if (sessionId !== id && (!group || group !== entry.group)) continue;
        abort(entry);
        if (entry.listeners.size) {
          publish(entry, pending);
          void load(sessionId, entry);
        } else {
          entries.delete(sessionId);
        }
      }
    },
  };
}
