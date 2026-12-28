/**
 * The pane terminal's lifecycle, driven entirely through injected fakes: late tickets, replaced
 * sockets, replay framing, query-reply filtering, backoff, suspend/resume and a 30-session morning
 * of tab switching — with `stats()` as the honest count at every step.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import {
  createPaneTerminalRegistry,
  isReplayEndFrame,
  withResumeGap,
  type FitLike,
  type PaneTerminalHandle,
  type PaneTerminalRegistry,
  type SocketLike,
  type TerminalLike,
  type Ticket,
} from '../src/pane-terminal';

class FakeTerminal implements TerminalLike {
  cols = 120;
  rows = 30;
  options: { theme?: unknown } = {};
  writes: string[] = [];
  disposed = 0;
  openCalls = 0;
  resetCalls = 0;
  dataHandler: ((data: string) => void) | null = null;
  resizeHandler: (() => void) | null = null;
  onParse: ((data: string) => void) | null = null;

  open(): void { this.openCalls += 1; }
  write(data: string, callback?: () => void): void {
    this.writes.push(data);
    // xterm parses asynchronously and answers query sequences *during* the parse, before the
    // write callback reports completion — the order `finishReplay` depends on.
    this.onParse?.(data);
    callback?.();
  }
  reset(): void { this.resetCalls += 1; }
  resize(cols: number, rows: number): void {
    this.cols = cols;
    this.rows = rows;
    this.resizeHandler?.();
  }
  dispose(): void { this.disposed += 1; }
  onData(handler: (data: string) => void): void { this.dataHandler = handler; }
  onResize(handler: () => void): void { this.resizeHandler = handler; }
  loadAddon(): void {}
}

class FakeFit implements FitLike {
  fits = 0;
  /** Throw on the next N calls, the way xterm does before the host has a size. */
  fail = 0;

  fit(): void {
    this.fits += 1;
    if (this.fail > 0) {
      this.fail -= 1;
      throw new Error('no geometry yet');
    }
  }
}

class FakeSocket implements SocketLike {
  readyState = 1;
  onopen: ((event?: unknown) => void) | null = null;
  onmessage: ((event: { data: unknown }) => void) | null = null;
  onclose: ((event?: unknown) => void) | null = null;
  sent: Array<Record<string, unknown>> = [];
  closed = 0;

  constructor(readonly url: string) {}

  send(data: string): void { this.sent.push(JSON.parse(data) as Record<string, unknown>); }
  close(): void { this.closed += 1; this.readyState = 3; }

  open(): void { this.onopen?.(); }
  message(data: unknown): void { this.onmessage?.({ data }); }
  drop(): void { this.readyState = 3; this.onclose?.(); }
}

class FakeObserver {
  observed: Element[] = [];
  disconnected = 0;

  constructor(private readonly callback: () => void) {}

  observe(target: Element): void { this.observed.push(target); }
  disconnect(): void { this.disconnected += 1; }
  poke(): void { this.callback(); }
}

interface PendingTicket {
  sessionId: string;
  signal: AbortSignal;
  resolve(ticket: Ticket | null): void;
  reject(error: unknown): void;
}

function setup(init: { live?: boolean; screenThrows?: boolean } = {}) {
  const terminals: FakeTerminal[] = [];
  const fits: FakeFit[] = [];
  const sockets: FakeSocket[] = [];
  const observers: FakeObserver[] = [];
  const tickets: PendingTicket[] = [];
  const containers: HTMLElement[] = [];
  const propagate = { value: true };
  const onClosed = vi.fn();
  const onInput = vi.fn();
  const onGeometry = vi.fn();
  const isLive = vi.fn(() => init.live ?? true);

  const registry: PaneTerminalRegistry = createPaneTerminalRegistry({
    createScreen: () => {
      if (init.screenThrows) throw new Error('no xterm on this page');
      const terminal = new FakeTerminal();
      const fit = new FakeFit();
      terminals.push(terminal);
      fits.push(fit);
      return { terminal, fit };
    },
    createSocket: (url) => {
      const socket = new FakeSocket(url);
      sockets.push(socket);
      return socket;
    },
    createObserver: (callback) => {
      const observer = new FakeObserver(callback);
      observers.push(observer);
      return observer;
    },
  });

  function mount(sessionId = 's-a', replayGrid?: { cols: number; rows: number }): PaneTerminalHandle {
    const container = document.createElement('div');
    document.body.append(container);
    containers.push(container);
    return registry.mount({
      container,
      sessionId,
      replayGrid,
      ticket: (id, signal) => new Promise<Ticket | null>((resolve, reject) => {
        tickets.push({ sessionId: id, signal, resolve, reject });
      }),
      propagate: () => propagate.value,
      isLive,
      onClosed,
      onInput,
      onGeometry,
    });
  }

  /** Resolve the newest pending ticket with a URL, then let the socket exist. */
  async function handTicket(url = 'ws://hub/term', input?: boolean): Promise<FakeSocket> {
    const pending = tickets[tickets.length - 1];
    pending.resolve({ url, input });
    await settle();
    return sockets[sockets.length - 1];
  }

  return {
    registry, terminals, fits, sockets, observers, tickets, containers,
    propagate, onClosed, onInput, onGeometry, isLive, mount, handTicket,
  };
}

async function settle(): Promise<void> {
  await vi.advanceTimersByTimeAsync(20);
  for (let index = 0; index < 4; index += 1) await Promise.resolve();
}

beforeEach(() => {
  vi.useFakeTimers();
  document.body.textContent = '';
  // jsdom reports 0×0 for every element; the fit path rightly refuses to measure that.
  Object.defineProperty(HTMLElement.prototype, 'clientWidth', { configurable: true, get: () => 800 });
  Object.defineProperty(HTMLElement.prototype, 'clientHeight', { configurable: true, get: () => 400 });
});

afterEach(() => {
  vi.useRealTimers();
  delete (HTMLElement.prototype as unknown as Record<string, unknown>).clientWidth;
  delete (HTMLElement.prototype as unknown as Record<string, unknown>).clientHeight;
});

describe('replay framing', () => {
  it('recognises only the marker frame, never terminal output that happens to start with a brace', () => {
    expect(isReplayEndFrame('{"type":"replay_end"}')).toBe(true);
    expect(isReplayEndFrame('{"type":"output"}')).toBe(false);
    expect(isReplayEndFrame('{not json')).toBe(false);
    expect(isReplayEndFrame('plain text')).toBe(false);
    expect(isReplayEndFrame(null)).toBe(false);
  });

  it('pushes the pre-banner replay into the scrollback, and leaves a plain replay alone', () => {
    const text = 'old output\r\n── 已恢复（3 轮）──\r\nnew output\r\n';
    const gap = withResumeGap(text, 24);
    expect(gap.startsWith('old output\r\n── 已恢复（3 轮）──\r\n')).toBe(true);
    expect(gap.slice('old output\r\n── 已恢复（3 轮）──\r\n'.length)).toBe('\r\n'.repeat(24) + 'new output\r\n');
    expect(withResumeGap('old output\r\n', 24)).toBe('old output\r\n');
  });
});

describe('connect and replay', () => {
  it('mounts a screen, opens the ticket and holds replay frames until the marker', async () => {
    const h = setup();
    const handle = h.mount();
    await settle();
    expect(h.tickets).toHaveLength(1);
    expect(h.tickets[0].sessionId).toBe('s-a');

    const socket = await h.handTicket();
    expect(socket.url).toBe('ws://hub/term');
    expect(h.registry.stats()).toMatchObject({ active: 1, created: 1, sockets: 1, observers: 1 });

    socket.open();
    await settle();
    expect(h.registry.stats().replayBuffers).toBe(1);

    socket.message('history line\r\n');
    await settle();
    expect(h.terminals[0].writes).toEqual([]);

    socket.message('{"type":"replay_end"}');
    await settle();
    expect(h.terminals[0].writes).toEqual(['history line\r\n']);
    expect(h.registry.stats().replayBuffers).toBe(0);
    expect(handle.disposed).toBe(false);
  });

  it('writes replay text anyway when a hub that predates the marker never sends one', async () => {
    const h = setup();
    h.mount();
    await settle();
    const socket = await h.handTicket();
    socket.open();
    await settle();
    socket.message('only output\r\n');
    await settle();

    await vi.advanceTimersByTimeAsync(1500);
    await settle();
    expect(h.terminals[0].writes).toEqual(['only output\r\n']);
    expect(h.registry.stats().replayBuffers).toBe(0);
  });

  it('never lets a replayed query reply reach the PTY, and sends real typing after it', async () => {
    const h = setup();
    h.mount();
    await settle();
    const socket = await h.handTicket();
    socket.open();
    await settle();
    socket.message('history with a cursor-position query\r\n');
    // The replayed write makes xterm answer its own query while the replay window is open.
    h.terminals[0].onParse = () => h.terminals[0].dataHandler?.('\x1b[?1;2c');

    socket.message('{"type":"replay_end"}');
    await settle();
    expect(h.onInput).not.toHaveBeenCalled();
    expect(socket.sent.filter((frame) => frame.type === 'input')).toHaveLength(0);

    h.terminals[0].onParse = null;
    h.terminals[0].dataHandler?.('ls\r');
    expect(h.onInput).toHaveBeenCalledWith('ls\r');
    expect(socket.sent.filter((frame) => frame.type === 'input')).toEqual([{ type: 'input', data: 'ls\r' }]);
  });

  it('uses the source grid for read-only replay, across refits and reconnects', async () => {
    const h = setup();
    const grid = { cols: 160, rows: 48 };
    const handle = h.mount('omp', grid);
    const terminal = h.terminals[0];
    for (const attempt of [0, 1]) {
      const socket = await h.handTicket('ws://hub/term', false);
      socket.open();
      const fits = h.fits[0].fits;
      terminal.onParse = () => expect(terminal).toMatchObject(grid);
      socket.message('prompt');
      socket.message('{"type":"replay_end"}');
      terminal.dataHandler?.('x');
      handle.fit();
      await settle();
      expect(h.fits[0].fits).toBe(fits);
      expect(socket.sent).toEqual([{ type: 'resize', ...grid, propagate: true }]);
      expect(terminal.resetCalls).toBe(attempt);
      if (!attempt) {
        socket.drop();
        await vi.advanceTimersByTimeAsync(1000);
      }
    }
    expect(h.onInput).not.toHaveBeenCalled();
    handle.dispose();
  });

  it('keeps an interactive ticket fitted to the pane and forwards typing', async () => {
    const h = setup();
    const handle = h.mount('shell', { cols: 160, rows: 48 });
    const socket = await h.handTicket('ws://hub/shell', true);
    socket.open();
    socket.message('{"type":"replay_end"}');
    await settle();
    const fits = h.fits[0].fits;
    handle.fit();
    expect(h.fits[0].fits).toBeGreaterThan(fits);
    h.terminals[0].dataHandler?.('ls\r');
    expect(socket.sent).toEqual([
      { type: 'resize', cols: 120, rows: 30, propagate: true },
      { type: 'input', data: 'ls\r' },
    ]);
    handle.dispose();
  });

  it('sends geometry once per change and honours the propagate decision', async () => {
    const h = setup();
    h.mount();
    await settle();
    const socket = await h.handTicket();
    socket.open();
    await settle();

    expect(socket.sent.filter((frame) => frame.type === 'resize')).toEqual([
      { type: 'resize', cols: 120, rows: 30, propagate: true },
    ]);

    h.terminals[0].cols = 100;
    h.terminals[0].resizeHandler?.();
    expect(socket.sent.filter((frame) => frame.type === 'resize')).toHaveLength(2);

    h.propagate.value = false;
    h.terminals[0].resizeHandler?.();
    expect(socket.sent[socket.sent.length - 1]).toEqual({ type: 'resize', cols: 100, rows: 30, propagate: false });
  });
});

describe('disposal', () => {
  it('disposes exactly once, twice asked or not', async () => {
    const h = setup();
    const handle = h.mount();
    await settle();
    const socket = await h.handTicket();
    socket.open();
    socket.message('{"type":"replay_end"}');
    await settle();

    handle.dispose();
    handle.dispose();

    expect(handle.disposed).toBe(true);
    expect(h.terminals[0].disposed).toBe(1);
    expect(socket.closed).toBe(1);
    expect(h.observers[0].disconnected).toBe(1);
    expect(h.containers[0].childElementCount).toBe(0);
    expect(h.registry.stats()).toMatchObject({
      active: 0, created: 1, disposed: 1, sockets: 0, observers: 0, timers: 0, frames: 0, replayBuffers: 0,
    });
  });

  it('opens nothing when the ticket lands after the pane is gone', async () => {
    const h = setup();
    const handle = h.mount();
    await settle();
    const pending = h.tickets[0];
    handle.dispose();
    expect(pending.signal.aborted).toBe(true);

    pending.resolve({ url: 'ws://late' });
    await settle();
    expect(h.sockets).toHaveLength(0);
    expect(h.registry.stats()).toMatchObject({ active: 0, sockets: 0 });
  });

  it('ignores callbacks from a socket a newer attempt already replaced', async () => {
    const h = setup();
    const handle = h.mount();
    await settle();
    const first = await h.handTicket();
    first.open();
    await settle();

    first.drop();
    await vi.advanceTimersByTimeAsync(1000);
    await settle();
    const second = await h.handTicket();
    second.open();
    await settle();
    expect(h.sockets).toHaveLength(2);

    // The replaced socket's close arrives late: no third connection may follow.
    first.drop();
    await vi.advanceTimersByTimeAsync(30_000);
    await settle();
    expect(h.sockets).toHaveLength(2);
    expect(handle.disposed).toBe(false);
  });

  it('tears down a 30-session morning with nothing left alive', async () => {
    const h = setup();
    const handles: PaneTerminalHandle[] = [];
    for (let index = 0; index < 30; index += 1) handles.push(h.mount(`s-${index}`));
    await settle();
    expect(h.tickets).toHaveLength(30);

    for (const pending of [...h.tickets]) pending.resolve({ url: `ws://hub/${pending.sessionId}` });
    await settle();
    for (const socket of h.sockets) socket.open();
    await settle();

    expect(h.registry.stats()).toMatchObject({ active: 30, created: 30, disposed: 0, sockets: 30, observers: 30 });

    for (const handle of handles.slice(0, 15)) handle.dispose();
    expect(h.registry.stats()).toMatchObject({ active: 15, disposed: 15, sockets: 15 });

    h.registry.disposeAll();
    expect(h.registry.stats()).toMatchObject({
      active: 0, created: 30, disposed: 30, sockets: 0, observers: 0, timers: 0, frames: 0, replayBuffers: 0,
    });
    for (const terminal of h.terminals) expect(terminal.disposed).toBe(1);
    // A handle disposed by the sweep is a no-op afterwards.
    handles[29].dispose();
    expect(h.registry.stats().disposed).toBe(30);
  });

  it('hands a pane with no xterm a handle that still tears its host down', () => {
    const h = setup({ screenThrows: true });
    const handle = h.mount();
    expect(h.containers[0].textContent).toBe('终端组件无法加载');
    expect(h.registry.stats()).toMatchObject({ active: 0, created: 0 });

    handle.dispose();
    expect(h.containers[0].childElementCount).toBe(0);
  });
});

describe('reconnect', () => {
  it('backs off 1s, 2s, 4s, 8s and then caps at 10s while the session is live', async () => {
    const h = setup();
    h.mount();
    await settle();
    const socket = await h.handTicket();
    socket.open();
    await settle();

    socket.drop();
    expect(h.tickets).toHaveLength(1);
    await vi.advanceTimersByTimeAsync(999);
    expect(h.tickets).toHaveLength(1);
    await vi.advanceTimersByTimeAsync(1);
    expect(h.tickets).toHaveLength(2);

    const delays = [2000, 4000, 8000, 10_000];
    for (const [index, delay] of delays.entries()) {
      const before = h.tickets.length;
      h.tickets[before - 1].resolve(null);
      // No clock movement here: the next attempt's delay starts now.
      for (let micro = 0; micro < 4; micro += 1) await Promise.resolve();
      await vi.advanceTimersByTimeAsync(delay - 1);
      expect(h.tickets, `attempt ${index + 2}`).toHaveLength(before);
      await vi.advanceTimersByTimeAsync(1);
      expect(h.tickets, `attempt ${index + 2}`).toHaveLength(before + 1);
    }
  });

  it('reports a closed terminal instead of reconnecting once the session is gone', async () => {
    const h = setup({ live: false });
    const handle = h.mount();
    await settle();
    const socket = await h.handTicket();
    socket.open();
    await settle();

    socket.drop();
    await settle();
    expect(h.onClosed).toHaveBeenCalledTimes(1);
    expect(h.terminals[0].writes.join('')).toContain('终端连接已关闭');

    await vi.advanceTimersByTimeAsync(60_000);
    expect(h.tickets).toHaveLength(1);
    expect(handle.disposed).toBe(false);
  });

  it('treats a 404 ticket as a closed session, not a retry', async () => {
    const h = setup();
    h.mount();
    await settle();
    h.tickets[0].reject(Object.assign(new Error('gone'), { status: 404 }));
    await settle();

    expect(h.onClosed).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(60_000);
    expect(h.tickets).toHaveLength(1);
  });
});

describe('suspend, resume and fit', () => {
  it('stops measuring and talking to the PTY while suspended, then catches up', async () => {
    const h = setup();
    const handle = h.mount();
    await settle();
    const socket = await h.handTicket();
    socket.open();
    await settle();
    const sentBefore = socket.sent.length;

    handle.suspend();
    h.terminals[0].resizeHandler?.();
    handle.fit();
    await settle();
    expect(socket.sent).toHaveLength(sentBefore);
    expect(h.registry.stats().frames).toBe(0);

    handle.resume();
    await settle();
    expect(h.registry.stats().frames).toBe(0);
    expect(h.fits[0].fits).toBeGreaterThan(0);
  });

  it('refits when the observer fires and retries a fit that threw', async () => {
    const h = setup();
    const handle = h.mount();
    await settle();
    const socket = await h.handTicket();
    socket.open();
    await settle();
    expect(h.fits[0].fits).toBeGreaterThan(0);

    const fitsBefore = h.fits[0].fits;
    h.observers[0].poke();
    expect(h.onGeometry).toHaveBeenCalledTimes(1);
    await settle();
    expect(h.fits[0].fits).toBe(fitsBefore + 1);

    h.fits[0].fail = 1;
    handle.fit();
    expect(h.fits[0].fits).toBe(fitsBefore + 2);
    handle.fit();
    expect(h.fits[0].fits).toBe(fitsBefore + 3);
  });
});
