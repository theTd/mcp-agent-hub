import type { TerminalThemeResult } from './terminal-theme';

/**
 * The live terminal of one pane, extracted from the legacy `session-workspace.js` mount and made
 * disposable in the way the workspace actually needs it.
 *
 * The legacy mount had three ways to leak: a ticket fetch that resolved after the pane was gone, a
 * socket whose `onclose` fired after a newer attempt replaced it, and a fit or replay timer that
 * outlived the pane. In a 30-session morning of tab switching, view flips, Split and Wall, that is
 * dozens of xterm instances still holding a socket each. So everything here is per-mount and
 * generation-guarded, `dispose()` is idempotent, and the registry reports what is still alive —
 * `active` is a number the UI (and its tests) can assert on, not a hope.
 *
 * Nothing here reads globals except `defaults`, so a test drives the whole lifecycle with a fake
 * terminal, a fake socket and a fake clock.
 */

export interface TerminalLike {
  cols: number;
  rows: number;
  options: { theme?: unknown; minimumContrastRatio?: number; disableStdin?: boolean };
  open(host: HTMLElement): void;
  resize(cols: number, rows: number): void;
  write(data: string, callback?: () => void): void;
  reset?(): void;
  dispose(): void;
  onData(handler: (data: string) => void): void;
  onResize(handler: () => void): void;
  loadAddon(addon: unknown): void;
}

export interface FitLike {
  fit(): void;
  proposeDimensions?(): { cols: number; rows: number } | undefined;
}

export interface SocketLike {
  readyState: number;
  onopen: ((event?: unknown) => void) | null;
  onmessage: ((event: { data: unknown }) => void) | null;
  onclose: ((event?: unknown) => void) | null;
  send(data: string): void;
  close(): void;
}

export interface ScreenLike {
  terminal: TerminalLike;
  fit: FitLike;
}

export interface Ticket {
  url?: string | null;
  status?: number;
  /** `false`: this connection only watches. Agent terminals are answered through the Hub's cards. */
  input?: boolean;
}

export interface PaneTerminalDefaults {
  createScreen?(): ScreenLike;
  createSocket?(url: string): SocketLike;
  openState?: number;
  readTheme?(): TerminalThemeResult;
  requestFrame?(callback: () => void): number;
  cancelFrame?(handle: number): void;
  setTimeout?(callback: () => void, delay: number): ReturnType<typeof setTimeout>;
  clearTimeout?(handle: ReturnType<typeof setTimeout>): void;
  createObserver?(callback: () => void): { observe(target: Element): void; disconnect(): void } | null;
}

export interface PaneTerminalOptions {
  container: HTMLElement;
  sessionId: string;
  /** Preserve the PTY grid for read-only cursor-addressed output. */
  replayGrid?: { cols: number; rows: number };
  /** Single-use ticket for this attempt; may be aborted by disposal. */
  ticket(sessionId: string, signal: AbortSignal): Promise<Ticket | null>;
  /** `{ type: 'resize', propagate }`: the workspace decides whether this pane drives the PTY size. */
  propagate(): boolean;
  /** A closed socket is only a reconnect while the session is still live. */
  isLive(sessionId: string): boolean;
  onClosed?(): void;
  onInput?(data: string): void;
  /** Called whenever the terminal's geometry may have changed (the pane refits its host). */
  onGeometry?(): void;
  defaults?: PaneTerminalDefaults;
}

export interface PaneTerminalStats {
  active: number;
  created: number;
  disposed: number;
  sockets: number;
  observers: number;
  timers: number;
  frames: number;
  /** Mounts still holding unparsed replay text; must be 0 after teardown. */
  replayBuffers: number;
}

export interface PaneTerminalHandle {
  readonly sessionId: string;
  readonly disposed: boolean;
  fit(): void;
  suspend(): void;
  resume(): void;
  dispose(): void;
}

interface Mount {
  sessionId: string;
  options: PaneTerminalOptions;
  container: HTMLElement;
  host: HTMLElement;
  screen: ScreenLike;
  socket: SocketLike | null;
  observer: { disconnect(): void } | null;
  ticketController: AbortController | null;
  timers: Set<ReturnType<typeof setTimeout>>;
  frames: Set<number>;
  attempt: number;
  retries: number;
  opened: boolean;
  fixedGrid: boolean;
  disposed: boolean;
  suspended: boolean;
  wsOpen: boolean;
  replaying: boolean;
  replayPending: boolean;
  replayChunks: string[];
  lastSent: { cols: number; rows: number; propagate: boolean } | null;
}

// xterm answers device-attribute / cursor-position / OSC colour queries found in replayed history
// through onData. Those answers are replies, not typing, and must never reach the PTY.
const OSC_COLOR_QUERY_RE = /\x1b\](?:4;\d+|1[0-9]);\?(?:\x07|\x1b\\)/g;
const OSC_TERMINAL_REPLY_RE = /\x1b\](?:4;\d+|1[0-9]|52|1[01]\d);[^\x07\x1b]*(?:\x07|\x1b\\)/g;
const TERMINAL_REPLY_RE = /^(?:\x1b\[[?>]?[0-9;]*[cRn]|\x1b\](?:4;\d+|1[0-9]|52|1[01]\d);[^\x07\x1b]*(?:\x07|\x1b\\)|\x1bP[^\x1b]*\x1b\\)+$/;

const REPLAY_FALLBACK_MS = 1500;
const MAX_RETRY_MS = 10_000;
const OPEN = 1;

/** The server's explicit end-of-replay marker; every other frame is terminal output. */
export function isReplayEndFrame(data: unknown): boolean {
  if (typeof data !== 'string' || !data.startsWith('{')) return false;
  try {
    const message = JSON.parse(data) as { type?: string } | null;
    return Boolean(message) && message?.type === 'replay_end';
  } catch {
    return false;
  }
}

/**
 * A resumed session's replay is the archived output, then the banner, then the CLI's own stream,
 * which starts at row 1 of *its* screen. Push the pre-banner part into the scrollback so the new
 * output does not paint over the archived text. No banner means an ordinary replay, untouched.
 */
export function withResumeGap(text: string, rows: number): string {
  const marker = '── 已恢复（';
  const at = text.lastIndexOf(marker);
  if (at < 0) return text;
  const lineEnd = text.indexOf('\r\n', at);
  if (lineEnd < 0) return text;
  const split = lineEnd + 2;
  const gap = '\r\n'.repeat(Math.max(1, Number(rows) || 24));
  return text.slice(0, split) + gap + text.slice(split);
}

export function createPaneTerminalRegistry(defaults: PaneTerminalDefaults = {}) {
  const mounts = new Set<Mount>();
  /** One disposer per live handle, so `disposeAll` runs the same idempotent path a pane does. */
  const disposers = new Set<() => void>();
  let created = 0;
  let disposedCount = 0;

  const timeouts = () => defaults.setTimeout ?? ((callback, delay) => setTimeout(callback, delay));
  const clearTimeouts = () => defaults.clearTimeout ?? ((handle: ReturnType<typeof setTimeout>) => clearTimeout(handle));
  const requestFrame = () => defaults.requestFrame
    ?? ((callback: () => void) => requestAnimationFrame(callback));
  const cancelFrame = () => defaults.cancelFrame ?? ((handle: number) => cancelAnimationFrame(handle));

  function later(mount: Mount, callback: () => void, delay: number): ReturnType<typeof setTimeout> {
    const timer = timeouts()(() => {
      mount.timers.delete(timer);
      if (mount.disposed) return;
      callback();
    }, delay);
    mount.timers.add(timer);
    return timer;
  }

  function clearLater(mount: Mount, timer: ReturnType<typeof setTimeout> | null): void {
    if (timer === null) return;
    clearTimeouts()(timer);
    mount.timers.delete(timer);
  }

  function scheduleFit(mount: Mount): void {
    if (mount.disposed) return;
    const handle = requestFrame()(() => {
      mount.frames.delete(handle);
      fit(mount);
    });
    mount.frames.add(handle);
  }

  function geometryOk(mount: Mount): boolean {
    const { host } = mount;
    return Boolean(host.isConnected && host.clientWidth && host.clientHeight);
  }

  function fit(mount: Mount): void {
    if (mount.disposed || mount.suspended || !mount.opened || !geometryOk(mount)) return;
    if (!mount.fixedGrid) {
      try {
        mount.screen.fit.fit();
      } catch {
        // Not measurable yet; the next resize or observer callback retries.
      }
    }
    sendResize(mount);
  }

  function sendResize(mount: Mount, force = false): void {
    const { socket, screen } = mount;
    if (mount.disposed || mount.suspended) return;
    if (!mount.wsOpen || !socket || socket.readyState !== (defaults.openState ?? OPEN)) return;
    const cols = screen.terminal.cols;
    const rows = screen.terminal.rows;
    if (!Number.isFinite(cols) || !Number.isFinite(rows) || cols < 2 || rows < 2) return;
    const propagate = propagateOf(mount);
    const last = mount.lastSent;
    if (!force && last && last.cols === cols && last.rows === rows && last.propagate === propagate) return;
    mount.lastSent = { cols, rows, propagate };
    socket.send(JSON.stringify({ type: 'resize', cols, rows, propagate }));
  }

  function propagateOf(mount: Mount): boolean {
    try {
      return mount.options.propagate();
    } catch {
      return false;
    }
  }

  function finishReplay(mount: Mount): void {
    if (!mount.replayPending || mount.disposed) return;
    const timer = replayTimers.get(mount);
    if (timer) clearLater(mount, timer);
    replayTimers.delete(mount);
    const pending = mount.replayChunks.join('').replace(OSC_COLOR_QUERY_RE, '');
    mount.replayChunks = [];
    mount.replayPending = false;
    if (!pending) {
      mount.replaying = false;
      scheduleFit(mount);
      return;
    }
    const socket = mount.socket;
    mount.screen.terminal.write(withResumeGap(pending, mount.screen.terminal.rows), () => {
      if (mount.socket !== socket) return;
      mount.replaying = false;
      if (!mount.disposed) scheduleFit(mount);
    });
  }

  // `replayTimer` lives beside the mount rather than inside it: TypeScript would otherwise allow a
  // timer field that is never cleared, which is exactly the leak this module exists to prevent.
  const replayTimers = new WeakMap<Mount, ReturnType<typeof setTimeout>>();

  function mountTerminal(options: PaneTerminalOptions): PaneTerminalHandle {
    const host = document.createElement('div');
    host.className = 'term-host';
    let screen: ScreenLike;
    try {
      screen = createScreen();
    } catch {
      // No xterm on the page: say so in the pane and hand back a handle that owns nothing.
      host.textContent = '终端组件无法加载';
      options.container.append(host);
      const inert: PaneTerminalHandle = {
        sessionId: options.sessionId,
        disposed: false,
        fit() {},
        suspend() {},
        resume() {},
        dispose() {
          host.remove();
        },
      };
      return inert;
    }
    const terminal = screen.terminal;

    const mount: Mount = {
      sessionId: options.sessionId,
      options,
      container: options.container,
      host,
      screen,
      socket: null,
      observer: null,
      ticketController: null,
      timers: new Set(),
      frames: new Set(),
      attempt: 0,
      retries: 0,
      opened: false,
      fixedGrid: false,
      disposed: false,
      suspended: false,
      wsOpen: false,
      replaying: false,
      replayPending: false,
      replayChunks: [],
      lastSent: null,
    };
    mounts.add(mount);
    created += 1;

    const setReplayTimer = (delay: number) => {
      const previous = replayTimers.get(mount);
      if (previous) clearLater(mount, previous);
      const timer = later(mount, () => {
        replayTimers.delete(mount);
        finishReplay(mount);
      }, delay);
      replayTimers.set(mount, timer);
    };

    function terminalClosed(): void {
      terminal.write('\r\n\x1b[90m── 终端连接已关闭 ──\x1b[0m\r\n');
      options.onClosed?.();
    }

    function reconnect(): void {
      if (mount.disposed) return;
      if (!options.isLive(mount.sessionId)) {
        terminalClosed();
        return;
      }
      if (mount.retries === 0) terminal.write('\r\n\x1b[90m── 终端连接已断开，正在重连… ──\x1b[0m\r\n');
      mount.retries += 1;
      const delay = Math.min(MAX_RETRY_MS, 1000 * 2 ** (mount.retries - 1));
      later(mount, () => {
        if (!mount.disposed) void connect();
      }, delay);
    }

    let readOnly = false;

    async function connect(): Promise<void> {
      if (mount.disposed) return;
      const controller = new AbortController();
      mount.ticketController = controller;
      const attempt = ++mount.attempt;
      let ticket: Ticket | null;
      try {
        ticket = await options.ticket(mount.sessionId, controller.signal);
      } catch (error) {
        // A response that lands after the pane is gone (or after a newer attempt started) opens
        // nothing and schedules nothing: that is the whole point of the attempt number.
        if (mount.disposed || attempt !== mount.attempt) return;
        if ((error as { status?: number } | null)?.status === 404) {
          terminalClosed();
          return;
        }
        reconnect();
        return;
      }
      if (mount.disposed || attempt !== mount.attempt) return;
      const url = ticket?.url;
      if (!url) {
        reconnect();
        return;
      }
      let socket: SocketLike;
      try {
        socket = createSocket(url);
      } catch {
        reconnect();
        return;
      }
      mount.socket = socket;
      readOnly = ticket?.input === false;
      const grid = readOnly ? options.replayGrid : undefined;
      mount.fixedGrid = Boolean(grid);
      host.classList.toggle('term-fixed-grid', mount.fixedGrid);
      if (terminal.options) terminal.options.disableStdin = readOnly;
      socket.onopen = () => {
        if (mount.disposed || mount.socket !== socket) return;
        // The server replays the whole history on every connect: start from a clean screen.
        if (mount.retries > 0) terminal.reset?.();
        // A pane fit would wrap lines before relative cursor moves are applied,
        // so later updates would overwrite unrelated rows.
        if (grid) terminal.resize(grid.cols, grid.rows);
        mount.retries = 0;
        mount.wsOpen = true;
        mount.lastSent = null;
        mount.replaying = true;
        mount.replayPending = true;
        mount.replayChunks = [];
        // A hub that predates the marker never sends one: write what arrived, leave replay mode.
        setReplayTimer(REPLAY_FALLBACK_MS);
        if (!grid && mount.opened && !mount.suspended && geometryOk(mount)) {
          try {
            screen.fit.fit();
          } catch {
            // ignore: the scheduled fit retries
          }
        }
        sendResize(mount, true);
        scheduleFit(mount);
      };
      socket.onmessage = (event) => {
        if (mount.disposed || mount.socket !== socket) return;
        const data = event.data;
        // The end-of-replay marker is control data, never terminal output — swallow it whatever the
        // replay flag says, or it is typed into the terminal as JSON.
        if (isReplayEndFrame(data)) {
          finishReplay(mount);
          return;
        }
        if (mount.replayPending) {
          // Hold replay frames until the marker so the write and the end of the reply-drop window
          // are one write callback; xterm parses writes asynchronously.
          mount.replayChunks.push(String(data ?? ''));
          return;
        }
        terminal.write(String(data ?? ''));
      };
      socket.onclose = () => {
        // A socket a newer attempt already replaced must not schedule a second reconnect.
        if (mount.disposed || mount.socket !== socket) return;
        if (mount.replayPending) clearLater(mount, replayTimers.get(mount) ?? null);
        replayTimers.delete(mount);
        mount.wsOpen = false;
        reconnect();
      };
    }

    terminal.onData((data) => {
      if (mount.disposed || readOnly) return;
      // Query replies generated by the replayed history are not typing.
      if (mount.replaying && TERMINAL_REPLY_RE.test(data)) return;
      const cleaned = data.replace(OSC_TERMINAL_REPLY_RE, '');
      if (!cleaned) return;
      options.onInput?.(cleaned);
      if (mount.socket && socketOpen(mount)) {
        mount.socket.send(JSON.stringify({ type: 'input', data: cleaned }));
      }
    });
    terminal.onResize(() => sendResize(mount));

    const observerFactory = defaults.createObserver
      ?? (typeof ResizeObserver === 'function'
        ? (callback: () => void) => new ResizeObserver(() => callback())
        : () => null);
    const observer = observerFactory(() => {
      scheduleFit(mount);
      options.onGeometry?.();
    });
    if (observer) {
      observer.observe(host);
      mount.observer = observer;
    }

    options.container.append(host);
    terminal.open(host);
    mount.opened = true;
    scheduleFit(mount);
    void connect();

    const handle: PaneTerminalHandle = {
      get sessionId() {
        return mount.sessionId;
      },
      get disposed() {
        return mount.disposed;
      },
      fit() {
        fit(mount);
      },
      suspend() {
        // A modal owns the screen: stop measuring and stop pushing geometry to the PTY.
        mount.suspended = true;
        for (const frame of mount.frames) cancelFrame()(frame);
        mount.frames.clear();
      },
      resume() {
        if (mount.disposed || !mount.suspended) return;
        mount.suspended = false;
        scheduleFit(mount);
      },
      dispose() {
        if (mount.disposed) return;
        mount.disposed = true;
        disposedCount += 1;
        mounts.delete(mount);
        disposers.delete(handle.dispose);
        for (const timer of mount.timers) clearTimeouts()(timer);
        mount.timers.clear();
        replayTimers.delete(mount);
        for (const frame of mount.frames) cancelFrame()(frame);
        mount.frames.clear();
        mount.ticketController?.abort();
        mount.ticketController = null;
        const socket = mount.socket;
        mount.socket = null;
        if (socket) {
          socket.onopen = null;
          socket.onmessage = null;
          socket.onclose = null;
          try {
            socket.close();
          } catch {
            // already closed
          }
        }
        mount.observer?.disconnect();
        mount.observer = null;
        mount.replayChunks = [];
        mount.replayPending = false;
        mount.replaying = false;
        try {
          terminal.dispose();
        } catch {
          // xterm already torn down
        }
        host.remove();
      },
    };

    // A disposed handle's methods are no-ops, not errors: callers dispose on every path.
    disposers.add(handle.dispose);
    return handle;
  }

  function socketOpen(mount: Mount): boolean {
    return mount.wsOpen && mount.socket !== null
      && mount.socket.readyState === (defaults.openState ?? OPEN);
  }

  function createScreen(): ScreenLike {
    if (defaults.createScreen) return defaults.createScreen();
    const palette = defaults.readTheme?.();
    const TerminalCtor = (globalThis as unknown as {
      Terminal?: new (options: Record<string, unknown>) => TerminalLike;
    }).Terminal;
    const FitCtor = (globalThis as unknown as {
      FitAddon?: { FitAddon: new () => FitLike };
    }).FitAddon?.FitAddon;
    if (!TerminalCtor || !FitCtor) throw new Error('terminal-unavailable');
    const terminal = new TerminalCtor({
      cursorBlink: palette?.cursorBlink,
      fontSize: 13,
      fontFamily: '"Cascadia Mono", "Cascadia Code", Consolas, monospace',
      scrollback: 5000,
      theme: palette?.theme,
      minimumContrastRatio: palette?.minimumContrastRatio,
    });
    const fit = new FitCtor();
    terminal.loadAddon(fit);
    return { terminal, fit };
  }

  function createSocket(url: string): SocketLike {
    if (defaults.createSocket) return defaults.createSocket(url);
    return new WebSocket(url) as unknown as SocketLike;
  }

  return {
    mount: mountTerminal,
    updateTheme() {
      const palette = defaults.readTheme?.();
      if (!palette) return;
      for (const { screen } of mounts) {
        screen.terminal.options.theme = palette.theme;
        screen.terminal.options.minimumContrastRatio = palette.minimumContrastRatio;
      }
    },
    stats(): PaneTerminalStats {
      let sockets = 0;
      let observers = 0;
      let timers = 0;
      let frames = 0;
      let replayBuffers = 0;
      for (const mount of mounts) {
        if (mount.socket) sockets += 1;
        if (mount.observer) observers += 1;
        timers += mount.timers.size;
        frames += mount.frames.size;
        if (mount.replayPending) replayBuffers += 1;
      }
      return {
        active: mounts.size,
        created,
        disposed: disposedCount,
        sockets,
        observers,
        timers,
        frames,
        replayBuffers,
      };
    },
    /** Everything a pane owns must be gone before the workspace hands its slot to the next session. */
    disposeAll(): void {
      for (const dispose of [...disposers]) dispose();
      disposers.clear();
    },
  };
}

export type PaneTerminalRegistry = ReturnType<typeof createPaneTerminalRegistry>;
