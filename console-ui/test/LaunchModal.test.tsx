import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { element, harness, json, press, row, settle } from './wave1-fixture';
// @ts-expect-error The transitional launcher deliberately retains the browser ES module.
import { closeLauncher, initSessionLauncher, launchSession, openLauncher } from '../../static/js/session-launcher.js';
// @ts-expect-error The transitional launcher uses the browser ES module for its profile state.
import { reloadProfiles } from '../../static/js/console-state.js';
// @ts-expect-error The transitional launcher uses the existing browser modal stack.
import { closeModal, openModal, registerModal } from '../../static/js/ui-kit.js';

let app: ReturnType<typeof harness> | undefined;
beforeEach(() => {
  vi.useFakeTimers();
  vi.spyOn(document, 'hidden', 'get').mockReturnValue(false);
  vi.spyOn(HTMLElement.prototype, 'getClientRects').mockImplementation(function (this: HTMLElement) {
    const visible = !this.closest('[hidden], details:not([open])');
    return { length: visible ? 1 : 0 } as DOMRectList;
  });
});
afterEach(() => {
  app?.destroy();
  app = undefined;
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe('Launch Modal', () => {
  it('opens and traps focus, cancels its preview on Escape, and returns to the opener', async () => {
    app = harness([row('a')], undefined, {
      launcher: {
        modal: { open: openModal, close: closeModal, register: registerModal },
        onOpen: openLauncher, onClose: closeLauncher, submit: launchSession,
      },
    });
    initSessionLauncher();
    await settle();
    const opener = element<HTMLButtonElement>('.ws-tab-new');
    opener.focus();
    expect(press('n', { altKey: true })).toBe(true);
    await vi.advanceTimersByTimeAsync(20);
    expect(element('#launchModal').hidden).toBe(false);
    expect(document.activeElement).toBe(element('#profileSelect'));
    const first = element<HTMLElement>('#launchModal .modal-head button');
    const last = element<HTMLElement>('#launchModal .modal-foot [data-close-modal]');
    last.focus();
    expect(press('Tab')).toBe(true);
    expect(document.activeElement).toBe(first);
    expect(press('Tab', { shiftKey: true })).toBe(true);
    expect(document.activeElement).toBe(last);
    expect(press('Escape')).toBe(true);
    expect(element('#launchModal').hidden).toBe(true);
    expect(document.activeElement).toBe(opener);
    await vi.advanceTimersByTimeAsync(300);
    expect(app.calls.filter(({ url }) => url.pathname === '/api/launch-preview')).toHaveLength(0);
  });

  it('shares the click, form and Ctrl+Enter guard, preserves a 409, and opens and focuses the created session', async () => {
    let response: (value: Response) => void = () => undefined;
    let deliverPreview: (value: Response) => void = () => undefined;
    app = harness([], ({ method, url }) => {
      if (url.pathname === '/api/profiles') return json({ profiles: {
        powershell: { engine: 'pwsh', name: 'PowerShell', enabled: true, kind: 'tui' },
      } });
      if (url.pathname === '/api/launch-preview') {
        return new Promise((resolve) => { deliverPreview = resolve; });
      }
      if (method === 'POST' && url.pathname === '/api/sessions') {
        return new Promise((resolve) => { response = resolve; });
      }
      return undefined;
    }, {
      launcher: {
        modal: { open: openModal, close: closeModal, register: registerModal },
        onOpen: openLauncher, onClose: closeLauncher, submit: launchSession,
      },
    });
    initSessionLauncher();
    await reloadProfiles();
    await settle();
    app.store.setViewMode('wall');
    expect(press('n', { ctrlKey: true })).toBe(true);
    const task = element<HTMLTextAreaElement>('#taskInput');
    const cwd = element<HTMLInputElement>('#cwdInput');
    const form = element<HTMLFormElement>('#launcherForm');
    const button = element<HTMLButtonElement>('#launchBtn');
    task.value = 'Review the pending work';
    cwd.value = 'test-worktree';
    cwd.dispatchEvent(new Event('input', { bubbles: true }));
    await vi.advanceTimersByTimeAsync(249);
    expect(app.calls.filter(({ url }) => url.pathname === '/api/launch-preview')).toHaveLength(0);
    await vi.advanceTimersByTimeAsync(1);
    const preview = app.calls.find(({ url }) => url.pathname === '/api/launch-preview');
    expect(preview?.init.signal?.aborted).toBe(false);
    task.focus();
    expect(press('Enter', { ctrlKey: true })).toBe(true);
    form.requestSubmit();
    button.click();
    const creates = () => app!.calls.filter(({ method, url }) => method === 'POST' && url.pathname === '/api/sessions');
    expect(creates()).toHaveLength(1);
    expect(preview?.init.signal?.aborted).toBe(true);
    response(json({ detail: '并发已满' }, 409));
    await settle();
    deliverPreview(json({ ok: false, error: '过期预览' }));
    await settle();
    expect(element('#runPreview').textContent).toContain('并发已满');
    expect(element('#runPreview').textContent).not.toContain('过期预览');
    expect(task.value).toBe('Review the pending work');
    expect(cwd.value).toBe('test-worktree');
    expect(element('#launchModal').hidden).toBe(false);

    button.click();
    expect(creates()).toHaveLength(2);
    const created = row('created', { status: 'queued', process_alive: false });
    app.setRows([created]);
    response(json({ session: created }));
    await settle();
    expect(element('#launchModal').hidden).toBe(true);
    expect(app.store.getSnapshot().viewMode).toBe('workspace');
    expect(app.store.getSnapshot().openTabs).toEqual(['created']);
    expect(document.activeElement).toBe(element('.ws-tab[data-id="created"]'));
  });
});
