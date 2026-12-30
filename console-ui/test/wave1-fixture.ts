/// <reference types="vite/client" />
import { vi } from 'vitest';
import { createGetBudget, mountWave1 } from '../src/wave1';
import { createHubTransport } from '../src/wave0';
import { createUpdateController } from '../src/update-controller';
import { scriptedHub } from './scripted-hub';
import { baseSnapshot } from './settings/fixtures';
import type { Wave1Options } from '../src/wave1';
import html from '../../static/index.html?raw';
// @ts-expect-error Production adapters are browser ES modules.
import { hubApi } from '../../static/js/hub-api.js';
// @ts-expect-error Production adapters are browser ES modules.
import * as workspace from '../../static/js/session-workspace.js';
// @ts-expect-error The legacy modal stack is a browser ES module.
import * as modal from '../../static/js/ui-kit.js';

// The page's modules share this object, so the whole composition talks to the scripted Hub.
Object.assign(hubApi, scriptedHub);

export interface RecordedRequest {
  url: URL;
  method: string;
  init: RequestInit;
  at: number;
}

export function loadPage() {
  document.body.replaceChildren(...new DOMParser().parseFromString(html, 'text/html').body.childNodes);
}

export function json(value: unknown, status = 200): Response {
  return new Response(JSON.stringify(value), { status, headers: { 'Content-Type': 'application/json' } });
}

export const row = (id: string, fields = {}) => ({
  session_id: id, title: id, engine: 'codex', status: 'running', process_alive: true, ...fields,
});
export const pending = (request_id: string, fields = {}) => ({
  request_id, title: '命令确认', prompt: '执行 git status？', kind: 'approval_request',
  waiting_on: 'parent', can_respond: true,
  options: ['Yes, proceed', '', 'For this session', 'Reject'],
  option_actions: ['approve_once', 'other', 'approve_session', 'deny'],
  subject_family: 'exec|git', subject_summary: 'git status',
  ...fields,
});

export function harness(
  sessions: ReturnType<typeof row>[],
  intercept?: (call: RecordedRequest) => Response | Promise<Response> | undefined,
  overrides: Partial<Wave1Options> = {},
) {
  loadPage();
  const calls: RecordedRequest[] = [];
  let rows = sessions;
  const settings = baseSnapshot();
  const fetcher = vi.fn(async (path: string, init: RequestInit = {}) => {
    const call = { url: new URL(path, 'http://localhost'), method: init.method ?? 'GET', init, at: Date.now() };
    calls.push(call);
    const answer = intercept?.(call);
    if (answer) return answer;
    if (call.url.pathname === '/api/sessions') return json({ sessions: rows });
    if (call.url.pathname === '/api/profiles' || call.url.pathname === '/api/profiles/rescan') return json({
      profiles: settings.profiles, engines_catalog: settings.engines, concurrency: settings.concurrency,
      default_cwd: settings.defaultCwd, ...settings.routing,
    });
    if (call.url.pathname === '/api/routing-critic/recent') return json({
      v: 1, window_hours: 168, limit: 50, total: 0,
      summary: { total: 0, pass: 0, warning: 0, high_risk: 0, overridden: 0, error: 0, block_rate: 0, override_rate: 0 },
      items: [],
    });
    if (call.url.pathname === '/api/approval-reviewer/probe') return json({
      ok: true, latency_ms: 12, mode: 'external_api', protocol: 'chat_completions', model: 'gpt-5.1', error_code: null, detail: null,
    });
    if (call.url.pathname === '/api/routing-critic') return json(settings.routingCritic);
    if (call.url.pathname === '/api/approval-reviewer') return json(settings.reviewer);
    const [, , , id, pathType] = call.url.pathname.split('/');
    if (pathType === 'transcript') {
      const session = rows.find((entry) => entry.session_id === id);
      return json({ ...session, entries: [], version: 'v1' });
    }
    if (pathType === 'terminal-ticket') return json({ url: 'ws://localhost/terminal/' + id });
    return json({});
  });
  vi.stubGlobal('fetch', fetcher);
  const sockets: MockSocket[] = [];
  const terminals: MockTerminal[] = [];
  class MockSocket {
    static OPEN = 1;
    readonly readyState = 1;
    close = vi.fn();
    send = vi.fn();
    constructor(readonly url: string) { sockets.push(this); }
  }
  class MockTerminal {
    readonly cols = 80;
    readonly rows = 24;
    options = {};
    loadAddon() {}
    open(host: HTMLElement) {
      const element = document.createElement('div');
      element.className = 'xterm';
      host.append(element);
    }
    onData() {}
    onResize() {}
    reset() {}
    write(_text: string, callback?: () => void) { callback?.(); }
    dispose = vi.fn();
    constructor() { terminals.push(this); }
  }
  class MockFit {
    fit() {}
    proposeDimensions() { return { cols: 80, rows: 24 }; }
  }
  vi.stubGlobal('WebSocket', MockSocket);
  vi.stubGlobal('Terminal', MockTerminal);
  vi.stubGlobal('FitAddon', { FitAddon: MockFit });
  type Wave = ReturnType<typeof mountWave1>;
  workspace.initSessionWorkspace(
    (record: Parameters<Wave['setArchiveRecord']>[0]) => app.setArchiveRecord(record),
    (signal: AbortSignal, start: () => Promise<unknown>) => app.startArchiveGet(signal, start),
  );

  const getBudget = createGetBudget();
  const updateController = createUpdateController({
    client: { kind: 'desktop' },
    transport: createHubTransport({ fetchImpl: (path, init) => init?.method === 'GET'
      ? getBudget(init.signal ?? new AbortController().signal, () => fetch(path, init))
      : fetch(path, init) }),
  });
  const app = mountWave1({
    getBudget, updateController,
    api: { ...hubApi, deleteSession: hubApi.terminateSession },
    adapters: { ...workspace, cancelSession: hubApi.terminateSession },
    onSendMessage: workspace.sendSteerMessage,
    onClearDraft: workspace.clearSessionDraft,
    storage: window.localStorage,
    revealFleet: () => undefined,
    ...overrides,
  });
  modal.initModalSystem();
  return {
    ...app, calls, sockets, terminals, fetcher, setRows: (next: typeof rows) => { rows = next; },
    destroy() { updateController.stop(); app.destroy(); },
  };
}

export function element<T extends HTMLElement = HTMLElement>(selector: string): T {
  const node = document.querySelector<T>(selector);
  if (!node) throw new Error('Missing element ' + selector);
  return node;
}

export function press(key: string, flags: KeyboardEventInit = {}, target = document.activeElement ?? document.body) {
  const event = new KeyboardEvent('keydown', { key, bubbles: true, cancelable: true, ...flags });
  target.dispatchEvent(event);
  return event.defaultPrevented;
}

export function settle() { return vi.advanceTimersByTimeAsync(1); }
