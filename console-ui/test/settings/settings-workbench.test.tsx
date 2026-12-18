/**
 * Settings workbench shell: the rail, the deep link, the load states, the dirty guard and the two
 * keyboard contracts (Esc closes what is clean, asks what is not; Ctrl+S reaches the page).
 */
import { render } from 'preact';
import { useState } from 'preact/hooks';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { SettingsWorkbench } from '../../src/settings/SettingsWorkbench';
import {
  SETTINGS_PAGES,
  SETTINGS_PAGE_STORAGE_KEY,
  type AccountRequest, type AccountState,
  type SettingsPageId,
  type SettingsPorts,
} from '../../src/settings/types';
import { baseSnapshot, engineInfo, harness, updateSnapshot } from './fixtures';
import { switchInput, text, toggle } from './dom';

async function flush(): Promise<void> {
  for (let index = 0; index < 6; index += 1) await Promise.resolve();
  // Preact flushes `useEffect` after paint, which jsdom schedules on a ~100 ms fallback timer here.
  await new Promise((resolve) => setTimeout(resolve, 200));
}

let host: HTMLDivElement;

beforeEach(() => {
  document.body.textContent = '';
  host = document.createElement('div');
  document.body.appendChild(host);
  localStorage.clear();
});

afterEach(() => {
  render(null, host);
  vi.restoreAllMocks();
});

/** A host that really closes: a workbench left mounted after close would keep stale state around. */
function mount(options: {
  page?: SettingsPageId;
  anchor?: string;
  open?: boolean;
  overrides?: Partial<SettingsPorts>;
} = {}): ReturnType<typeof harness> & { onClose: ReturnType<typeof vi.fn>; onDirtyChange: ReturnType<typeof vi.fn> } {
  const h = harness({ overrides: options.overrides });
  const onClose = vi.fn();
  const onDirtyChange = vi.fn();

  function Host(): preact.JSX.Element {
    const [open, setOpen] = useState(options.open ?? true);
    return (
      <SettingsWorkbench
        open={open}
        page={options.page ?? null}
        anchor={options.anchor ?? null}
        ports={h.ports}
        onClose={() => {
          onClose();
          setOpen(false);
        }}
        onDirtyChange={onDirtyChange}
      />
    );
  }

  render(<Host />, host);
  return { ...h, onClose, onDirtyChange };
}

function type(input: HTMLInputElement | HTMLTextAreaElement, value: string): void {
  input.value = value;
  input.dispatchEvent(new Event('input', { bubbles: true }));
}

function press(key: string, init: KeyboardEventInit = {}): void {
  document.dispatchEvent(new KeyboardEvent('keydown', { key, bubbles: true, ...init }));
}

describe('登录账号', () => {
  it('offers only the engine’s signed-in accounts and keeps the confirmed binding on failure', async () => {
    let reject = false;
    const accounts = vi.fn(async (op?: AccountRequest): Promise<AccountState> => {
      if (reject) throw new Error('账号不可用');
      return {
        accounts: [
          { id: 'one', name: '工作', engine: 'agy', status: 'ready' },
          { id: 'two', name: '个人', engine: 'codex', status: 'ready' },
          { id: 'three', name: '新账号', engine: 'agy', status: 'new' },
        ],
        bindings: { agy: op?.account ? { helium: op.account } : {}, codex: {} },
      };
    });
    const load = async () => baseSnapshot({ engines: { agy: engineInfo({
      name: 'Antigravity', installed: true,
      models: [{ id: 'helium', enabled: true }],
    }) } });
    mount({ page: 'engines', overrides: { accounts, load } });
    await flush();
    const field = host.querySelector<HTMLSelectElement>('select[aria-label="helium 的登录账号"]')!;
    expect([...field.options].map(o => o.textContent)).toEqual(['系统默认', '工作', '管理账号…']);
    field.value = 'one';
    field.dispatchEvent(new Event('change', { bubbles: true }));
    await flush();
    expect(accounts).toHaveBeenCalledWith({ action: 'bind', engine: 'agy', model: 'helium', account: 'one' });
    expect(field.value).toBe('one');
    reject = true;
    field.value = '';
    field.dispatchEvent(new Event('change', { bubbles: true }));
    await flush();
    expect(field.value).toBe('one');
    expect(host.querySelector('#swb-panel-engines [role=alert]')?.textContent).toContain('账号不可用');
    field.value = 'manage';
    field.dispatchEvent(new Event('change', { bubbles: true }));
    await flush();
    expect(host.querySelector<HTMLElement>('#swb-panel-accounts')?.hidden).toBe(false);
    expect(host.querySelector('#swb-panel-accounts')?.textContent).toContain('新账号');
  });
});

describe('SettingsWorkbench · rail and deep links', () => {
  it('renders all settings pages as a vertical tablist and shows only the active panel', async () => {
    const h = mount();
    await flush();

    const tabs = [...host.querySelectorAll<HTMLElement>('.swb-nav [role="tab"]')];
    expect(tabs).toHaveLength(9);
    expect(tabs.map((tab) => tab.textContent?.trim())).toEqual(SETTINGS_PAGES.map((meta) => meta.label));
    expect(tabs[0].getAttribute('aria-selected')).toBe('true');
    expect(tabs[0].getAttribute('tabindex')).toBe('0');
    expect(tabs.slice(1).every((tab) => tab.getAttribute('tabindex') === '-1')).toBe(true);

    expect(host.querySelector<HTMLElement>('#swb-panel-profiles')?.hidden).toBe(false);
    for (const meta of SETTINGS_PAGES.slice(1)) {
      expect(host.querySelector<HTMLElement>(`#swb-panel-${meta.id}`)?.hidden).toBe(true);
    }
    expect(h.calls.load).toHaveBeenCalledTimes(1);
    expect(host.textContent).toContain('Profile');
  });

  it('remembers the page in localStorage and updates the breadcrumb', async () => {
    mount();
    await flush();

    host.querySelector<HTMLButtonElement>('#swb-tab-engines')?.click();
    await flush();

    expect(localStorage.getItem(SETTINGS_PAGE_STORAGE_KEY)).toBe('engines');
    expect(host.querySelector('.swb-crumb-page')?.textContent).toBe('引擎与模型');
    expect(host.querySelector<HTMLElement>('#swb-panel-engines')?.hidden).toBe(false);
  });

  it('lets the page prop win over the remembered page', async () => {
    localStorage.setItem(SETTINGS_PAGE_STORAGE_KEY, 'mcp');
    mount({ page: 'routing' });
    await flush();

    expect(host.querySelector('.swb-crumb-page')?.textContent).toBe('路由总则');
    expect(host.querySelector<HTMLElement>('#swb-panel-routing')?.hidden).toBe(false);
  });

  it('jumps to the page that owns an anchor id', async () => {
    mount({ anchor: 'engine-card-omp' });
    await flush();

    expect(host.querySelector<HTMLElement>('#swb-panel-engines')?.hidden).toBe(false);
    expect(host.querySelector('.swb-crumb-page')?.textContent).toBe('引擎与模型');
    expect(host.querySelector('#engine-card-omp')).not.toBeNull();
  });

  it('scrolls a direct Engines deep link once', async () => {
    const scroll = vi.fn();
    const property = Object.getOwnPropertyDescriptor(HTMLElement.prototype, 'scrollIntoView');
    Object.defineProperty(HTMLElement.prototype, 'scrollIntoView', { configurable: true, value: scroll });
    try {
      mount({ page: 'engines', anchor: 'engine-omp' });
      await flush();
      expect(scroll).toHaveBeenCalledTimes(1);
      expect(scroll.mock.contexts[0]).toBe(host.querySelector('#engine-card-omp'));
      expect(host.querySelector('#engine-models-omp')?.hasAttribute('hidden')).toBe(false);
    } finally {
      if (property) Object.defineProperty(HTMLElement.prototype, 'scrollIntoView', property);
      else Reflect.deleteProperty(HTMLElement.prototype, 'scrollIntoView');
    }
  });

  it('moves the selection with ↑/↓ and Home/End without leaving the rail', async () => {
    mount();
    await flush();
    const first = host.querySelector<HTMLButtonElement>('#swb-tab-profiles');
    first?.focus();

    first?.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowDown', bubbles: true }));
    await flush();
    expect(host.querySelector('.swb-crumb-page')?.textContent).toBe('引擎与模型');

    host.querySelector<HTMLButtonElement>('#swb-tab-engines')
      ?.dispatchEvent(new KeyboardEvent('keydown', { key: 'End', bubbles: true }));
    await flush();
    expect(host.querySelector('.swb-crumb-page')?.textContent).toBe('MCP 接入');
    expect(document.activeElement?.id).toBe('swb-tab-mcp');
  });
});

describe('SettingsWorkbench · loading states', () => {
  it('shows a still skeleton while the first load is in flight', async () => {
    mount({ overrides: { load: () => new Promise(() => undefined) } });
    await flush();

    const skeleton = host.querySelector<HTMLElement>('.swb-skeleton');
    expect(skeleton).not.toBeNull();
    expect(skeleton?.getAttribute('aria-busy')).toBe('true');
    // No animation is allowed to cover the wait: the block is static.
    expect(skeleton?.querySelector('.spinner')).toBeNull();
  });

  it('reports a failed load and retries in place', async () => {
    const h = harness();
    const load = vi.fn()
      .mockRejectedValueOnce(new Error('hub 没有响应'))
      .mockResolvedValue(h.snapshot());
    const onClose = vi.fn();
    render(<SettingsWorkbench open ports={{ ...h.ports, load }} onClose={onClose} />, host);
    await flush();

    expect(host.querySelector('.swb-load-error')?.textContent).toContain('hub 没有响应');
    host.querySelector<HTMLButtonElement>('[data-action="retry-load"]')?.click();
    await flush();

    expect(load).toHaveBeenCalledTimes(2);
    expect(host.querySelector('.swb-load-error')).toBeNull();
    expect(host.querySelector('#swb-panel-profiles')).not.toBeNull();
  });
});

describe('SettingsWorkbench · dirty contract', () => {
  it('flags the edited page in the head and opens the guard on close', async () => {
    const h = mount();
    await flush();

    const nameInput = host.querySelector<HTMLInputElement>('#swb-panel-profiles input[type="text"]');
    expect(nameInput).not.toBeNull();
    type(nameInput as HTMLInputElement, '代码审查员 2');
    await flush();

    expect(host.querySelector('.dirty-flag')?.textContent).toContain('有未保存的修改（Profile）');
    expect(h.onDirtyChange).toHaveBeenLastCalledWith(['profiles']);
    expect(host.querySelector('#swb-tab-profiles .swb-nav-dot')).not.toBeNull();

    host.querySelector<HTMLButtonElement>('[data-action="close-settings"]')?.click();
    await flush();

    const guard = host.querySelector('.swb-guard');
    expect(guard).not.toBeNull();
    expect(guard?.textContent).toContain('有未保存的修改：Profile');
    expect(guard?.textContent).toContain('放弃并关闭');
    expect(h.onClose).not.toHaveBeenCalled();
    // The head morphs: the breadcrumb and the close button are gone while the question is up.
    expect(host.querySelector('[data-action="close-settings"]')).toBeNull();
  });

  it('keeps editing on 继续编辑 and drops the draft on 放弃并关闭', async () => {
    const h = mount();
    await flush();
    type(host.querySelector<HTMLInputElement>('#swb-panel-profiles input[type="text"]') as HTMLInputElement, 'x');
    await flush();

    host.querySelector<HTMLButtonElement>('[data-action="close-settings"]')?.click();
    await flush();
    [...host.querySelectorAll<HTMLButtonElement>('.swb-guard button')]
      .find((button) => button.textContent?.includes('继续编辑'))
      ?.click();
    await flush();

    expect(host.querySelector('.swb-guard')).toBeNull();
    expect(h.onClose).not.toHaveBeenCalled();
    expect((host.querySelector('#swb-panel-profiles input[type="text"]') as HTMLInputElement).value).toBe('x');

    host.querySelector<HTMLButtonElement>('[data-action="close-settings"]')?.click();
    await flush();
    host.querySelector<HTMLButtonElement>('[data-action="discard-close"]')?.click();
    await flush();

    expect(h.onClose).toHaveBeenCalledTimes(1);
    expect(h.onDirtyChange).toHaveBeenLastCalledWith([]);
  });

  it('closes a clean workbench on Esc but only asks on a dirty one', async () => {
    const clean = mount();
    await flush();
    press('Escape');
    await flush();
    expect(clean.onClose).toHaveBeenCalledTimes(1);

    render(null, host);
    const dirty = mount();
    await flush();
    type(host.querySelector<HTMLInputElement>('#swb-panel-profiles input[type="text"]') as HTMLInputElement, 'y');
    await flush();

    press('Escape');
    await flush();
    expect(dirty.onClose).not.toHaveBeenCalled();
    expect(host.querySelector('.swb-guard')).not.toBeNull();

    // A second Esc is 继续编辑, not a second question.
    press('Escape');
    await flush();
    expect(host.querySelector('.swb-guard')).toBeNull();
    expect(dirty.onClose).not.toHaveBeenCalled();
  });

  it('routes Ctrl+S to the active page and flashes the saved state', async () => {
    const h = mount();
    await flush();
    type(host.querySelector<HTMLInputElement>('#swb-panel-profiles input[type="text"]') as HTMLInputElement, 'Ctrl S');
    await flush();

    press('s', { ctrlKey: true });
    await flush();

    expect(h.calls.saveProfile).toHaveBeenCalledTimes(1);
    const payload = h.calls.saveProfile.mock.calls[0][0] as { id: string; name: string };
    expect(payload.id).toBe('code-reviewer');
    expect(payload.name).toBe('Ctrl S');
    expect(host.querySelector('.swb-live')?.textContent).toContain('已保存');
  });

  it('returns focus to whatever opened the workbench', async () => {
    const opener = document.createElement('button');
    opener.textContent = '设置';
    document.body.appendChild(opener);
    opener.focus();

    const h = mount();
    await flush();
    press('Escape');
    await flush();

    expect(h.onClose).toHaveBeenCalled();
    expect(document.activeElement).toBe(opener);
  });
});

/** A `GET /status` answer whose desktop app already answered with this request's receipt. */
function receiptSnapshot(requestId = 'req-abcdef123456') {
  const base = updateSnapshot();
  const app = base.status?.desktop_app;
  if (!app) return base;
  return {
    ...base,
    status: {
      ...base.status,
      desktop_app: {
        ...app,
        receipts: [
          { request_id: requestId, action: 'save_update_preferences' as const, phase: 'completed' as const, at: '2026-12-13T03:00:00Z' },
          ...app.receipts,
        ],
      },
    },
  };
}

describe('SettingsWorkbench · MCP opens without settings', () => {
  it('goes straight to MCP with zero settings or update fetches', async () => {
    const h = mount({ page: 'mcp' });
    await flush();

    expect(h.calls.load).not.toHaveBeenCalled();
    expect(h.calls.readUpdate).not.toHaveBeenCalled();
    expect(host.querySelector<HTMLElement>('#swb-panel-mcp')?.hidden).toBe(false);
    expect(text(host, '.swb-endpoint code')).toBe('http://127.0.0.1:8799/mcp');
    expect(host.querySelector('.swb-skeleton')).toBeNull();
  });

  it('is never gated behind a failed settings load, and pulls settings in on demand', async () => {
    const h = harness();
    const load = vi.fn(async (): Promise<never> => {
      throw new Error('hub 没有响应');
    });
    render(
      <SettingsWorkbench open page="mcp" ports={{ ...h.ports, load }} onClose={() => undefined} />,
      host,
    );
    await flush();

    expect(load).not.toHaveBeenCalled();
    expect(host.querySelector('.swb-load-error')).toBeNull();
    expect(text(host, '.swb-endpoint code')).toBe('http://127.0.0.1:8799/mcp');

    host.querySelector<HTMLButtonElement>('#swb-tab-routing')?.click();
    await flush();

    expect(load).toHaveBeenCalledTimes(1);
    // The failure shows up on the page that needs data, and MCP is still there.
    expect(host.querySelector('.swb-load-error')?.textContent).toContain('hub 没有响应');
  });
});

describe('SettingsWorkbench · Ctrl+S eligibility', () => {
  it('does not ask a clean page to save', async () => {
    const h = mount();
    await flush();

    press('s', { ctrlKey: true });
    await flush();

    expect(h.calls.saveProfile).not.toHaveBeenCalled();
    expect(host.querySelector('.swb-live')?.textContent).toContain('没有需要保存的修改');
  });

  it('does not re-enter a save that is already in flight', async () => {
    let release: () => void = () => undefined;
    const saveGlobalConcurrency = vi.fn(() => new Promise<void>((resolve) => {
      release = resolve;
    }));
    mount({ page: 'concurrency', overrides: { saveGlobalConcurrency: saveGlobalConcurrency as never } });
    await flush();

    const cap = host.querySelector<HTMLInputElement>('#swb-panel-concurrency input[type="number"]');
    cap!.value = '6';
    cap!.dispatchEvent(new Event('input', { bubbles: true }));
    await flush();

    host.querySelector<HTMLButtonElement>('#swb-panel-concurrency [data-action="save"]')?.click();
    await flush();
    press('s', { ctrlKey: true });
    await flush();

    expect(saveGlobalConcurrency).toHaveBeenCalledTimes(1);
    expect(host.querySelector<HTMLButtonElement>('#swb-panel-concurrency [data-action="save"]')?.disabled).toBe(true);

    release();
    await flush();
  });

  it('saves update preferences and puts them under the close guard', async () => {
    const h = mount({ page: 'update', overrides: { readUpdate: vi.fn(async () => receiptSnapshot()) } });
    await flush();

    toggle(switchInput(host, '自动下载更新'), true);
    await flush();
    expect(host.querySelector('.dirty-flag')?.textContent).toContain('更新与应用');

    press('s', { ctrlKey: true });
    await flush();

    expect(h.calls.saveUpdatePreferences).toHaveBeenCalledTimes(1);
    expect(host.querySelector('.dirty-flag')).toBeNull();

    toggle(switchInput(host, '自动下载更新'), true);
    await flush();
    host.querySelector<HTMLButtonElement>('[data-action="close-settings"]')?.click();
    await flush();

    const guard = host.querySelector('.swb-guard');
    expect(guard).not.toBeNull();
    expect(guard?.textContent).toContain('更新与应用');
  });
});

describe('SettingsWorkbench · snapshots never steal a draft or an anchor', () => {
  it('keeps a dirty draft on another page through a rescan', async () => {
    const h = harness();
    const rescanEngines = vi.fn(async () => ({ ...h.snapshot() }));
    render(
      <SettingsWorkbench
        open
        page="profiles"
        ports={{ ...h.ports, rescanEngines }}
        onClose={() => undefined}
      />,
      host,
    );
    await flush();

    const name = host.querySelector<HTMLInputElement>('#swb-panel-profiles input[type="text"]');
    type(name as HTMLInputElement, '改了一半');
    await flush();

    host.querySelector<HTMLButtonElement>('#swb-tab-engines')?.click();
    await flush();
    host.querySelector<HTMLButtonElement>('#swb-panel-engines [data-action="rescan"]')?.click();
    await flush();

    host.querySelector<HTMLButtonElement>('#swb-tab-profiles')?.click();
    await flush();

    expect((host.querySelector('#swb-panel-profiles input[type="text"]') as HTMLInputElement).value).toBe('改了一半');
  });

  it('consumes a deep-link anchor once instead of re-navigating on every refresh', async () => {
    const h = harness();
    const load = vi.fn(async () => ({ ...h.snapshot() }));
    render(
      <SettingsWorkbench
        open
        anchor="engine-card-omp"
        ports={{ ...h.ports, load }}
        onClose={() => undefined}
      />,
      host,
    );
    await flush();
    expect(host.querySelector('.swb-crumb-page')?.textContent).toBe('引擎与模型');

    host.querySelector<HTMLButtonElement>('#swb-tab-concurrency')?.click();
    await flush();
    const refresh = [...host.querySelectorAll<HTMLButtonElement>('#swb-panel-concurrency button')]
      .find((node) => node.textContent?.trim() === '刷新');
    refresh?.click();
    await flush();

    expect(load.mock.calls.length).toBeGreaterThan(1);
    // The anchor was consumed: a fresh snapshot does not drag the reader back to 引擎与模型.
    expect(host.querySelector('.swb-crumb-page')?.textContent).toBe('并发');
  });
});
