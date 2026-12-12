// Process and launch state shared by the legacy console adapters.
const LIVE_STATUSES = new Set(['starting', 'running', 'resumed', 'waiting_parent', 'escalated']);

export const isLive = (session) => typeof session?.process_alive === 'boolean'
  ? session.process_alive : LIVE_STATUSES.has(session?.status);

export const isQueued = (session) => Boolean(session?.queue || session?.launch_pending
  || session?.status === 'queued' || (session?.status === 'starting' && session.process_alive === false));
