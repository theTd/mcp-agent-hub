import type { ConsolePendingInteraction, HubSession } from './hub-types';

export const TRANSCRIPT_PAGE = 80;
export const TRANSCRIPT_POLL_MS = 250;
export const TRANSCRIPT_FULL_REFRESH_MS = 10_000;

export interface TranscriptData {
  entries?: unknown[];
  unchanged?: boolean;
  version?: string;
  status?: string;
  pending_interaction?: ConsolePendingInteraction | null;
  error?: string;
}

export interface TranscriptTransport {
  transcript(id: string, limit: number, since: string, signal: AbortSignal): Promise<TranscriptData>;
}

export interface TranscriptRegistration {
  refresh(): void;
  loadMore(): void;
  dispose(): void;
}

interface Reader {
  id: string;
  limit: number;
  force: boolean;
  fullAt: number;
  data: TranscriptData;
  receive(data: TranscriptData): void;
}

interface Slot {
  generation: number;
  lastStart: number;
  reader?: Reader;
  timer?: ReturnType<typeof setTimeout>;
  request?: AbortController;
}

export function isStartingSession(session: HubSession): boolean {
  return Boolean(session.queue || session.launch_pending || session.status === 'queued'
    || (session.status === 'starting' && !session.process_alive));
}

export function createTranscriptPoller(api: TranscriptTransport, doc: Document = document) {
  const slots: [Slot, Slot] = [
    { generation: 0, lastStart: -Infinity },
    { generation: 0, lastStart: -Infinity },
  ];
  let enabled = true;
  let destroyed = false;

  function invalidate(slot: Slot) {
    slot.generation++;
    clearTimeout(slot.timer);
    slot.timer = undefined;
    slot.request?.abort();
    slot.request = undefined;
  }

  function schedule(slot: Slot) {
    if (!enabled || destroyed || doc.hidden || doc.visibilityState === 'hidden'
      || !slot.reader || slot.request || slot.timer !== undefined) return;
    const delay = Math.max(0, TRANSCRIPT_POLL_MS - (Date.now() - slot.lastStart));
    slot.timer = setTimeout(() => {
      slot.timer = undefined;
      void run(slot);
    }, delay);
  }

  async function run(slot: Slot) {
    const reader = slot.reader;
    if (!reader || !enabled || doc.hidden || doc.visibilityState === 'hidden') return;
    const generation = slot.generation;
    const request = new AbortController();
    slot.request = request;
    slot.lastStart = Date.now();
    const since = reader.force || slot.lastStart - reader.fullAt >= TRANSCRIPT_FULL_REFRESH_MS
      ? '' : reader.data.version || '';
    reader.force = false;
    try {
      const data = await api.transcript(reader.id, reader.limit, since, request.signal);
      if (slot.generation !== generation) return;
      if (!data.unchanged) {
        reader.fullAt = Date.now();
        reader.data = data;
        reader.receive(data);
      } else if (reader.data.error) {
        reader.data = { ...reader.data, error: undefined };
        reader.receive(reader.data);
      }
    } catch (error) {
      if (slot.generation !== generation) return;
      reader.data = { ...reader.data, error: error instanceof Error ? error.message : String(error) };
      reader.receive(reader.data);
    } finally {
      if (slot.generation === generation) {
        slot.request = undefined;
        schedule(slot);
      }
    }
  }

  function onVisibilityChange() {
    for (const slot of slots) {
      if (doc.hidden || doc.visibilityState === 'hidden') invalidate(slot);
      else schedule(slot);
    }
  }

  doc.addEventListener('visibilitychange', onVisibilityChange);

  return {
    register(index: 0 | 1, session: HubSession, receive: Reader['receive']): TranscriptRegistration | null {
      if (!enabled || destroyed || isStartingSession(session)) return null;
      const slot = slots[index];
      invalidate(slot);
      const reader: Reader = {
        id: session.session_id, limit: TRANSCRIPT_PAGE, force: true, fullAt: 0,
        data: { entries: [] }, receive,
      };
      slot.reader = reader;
      const refresh = () => {
        if (slot.reader !== reader) return;
        reader.force = true;
        schedule(slot);
      };
      schedule(slot);

      return {
        refresh,
        loadMore() {
          reader.limit = Math.min(400, reader.limit + 120);
          refresh();
        },
        dispose() {
          if (slot.reader !== reader) return;
          invalidate(slot);
          slot.reader = undefined;
        },
      };
    },
    setEnabled(value: boolean) {
      enabled = value;
      if (value) return;
      for (const slot of slots) {
        invalidate(slot);
        slot.reader = undefined;
      }
    },
    destroy() {
      destroyed = true;
      this.setEnabled(false);
      doc.removeEventListener('visibilitychange', onVisibilityChange);
    },
  };
}

export type TranscriptPoller = ReturnType<typeof createTranscriptPoller>;
