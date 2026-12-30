/**
 * Quick Launch v2: three primary fields, a clickable override bar, one collapsed 高级 section, a
 * debounced preview that never blocks launching, and an inline 409 capacity block.
 *
 * The host keeps the component mounted and only flips `open`, so the draft is asserted across a
 * close/reopen cycle — that is what `Esc` promises: it never loses what was typed.
 */
import { render } from 'preact';
import { act } from 'preact/test-utils';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { QuickLaunchModal } from '../../src/commands/QuickLaunchModal';
import type {
  EngineCatalog,
  LaunchCapacity,
  LaunchPreviewReply,
  LaunchProfile,
  LaunchRequest,
  LaunchSubmitOptions,
  LaunchOutcome,
  QuickLaunchModalProps,
  ReviewerConfig,
} from '../../src/commands/types';

const ENGINES: EngineCatalog = {
  codex: {
    engine: 'codex',
    enabled: true,
    label: 'Codex',
    default_model: 'gpt-6.2-sol',
    models: [
      { id: 'gpt-6.2-sol', label: 'Sol', thinking_levels: ['low', 'medium', 'high'], default_thinking_level: 'medium' },
      { id: 'gpt-5.1-codex', label: 'Codex 5.1', thinking_levels: ['low', 'high'] },
    ],
  },
  claude: {
    engine: 'claude',
    enabled: true,
    default_model: 'sonnet-5',
    models: [{ id: 'sonnet-5', thinking_levels: ['low', 'medium', 'high'], default_thinking_level: 'high' }],
  },
  pwsh: { engine: 'pwsh', enabled: true },
};

const PROFILES: readonly LaunchProfile[] = [
  { id: 'codex-tui', name: 'Codex TUI', engine: 'codex', kind: 'tui', enabled: true, default_model: 'gpt-6.2-sol' },
  { id: 'claude-tui', name: 'Claude TUI', engine: 'claude', kind: 'tui', enabled: true, default_model: 'sonnet-5' },
  { id: 'pwsh-tui', name: 'PowerShell', engine: 'pwsh', kind: 'tui', enabled: true },
];

const RECENT_CWDS: readonly string[] = [
  'E:\\repo\\alpha',
  'E:\\repo\\beta',
  'E:\\repo\\gamma',
  'E:\\repo\\delta',
  'E:\\repo\\epsilon',
  'E:\\repo\\zeta',
  'E:\\repo\\eta',
];

function capacity(patch: Partial<LaunchCapacity> = {}): LaunchCapacity {
  return {
    engine: 'codex',
    group: 'default',
    engine_limit: 2,
    engine_active: 2,
    engine_queued: 0,
    group_limit: 4,
    group_active: 2,
    group_queued: 0,
    at_capacity: true,
    queue_depth: 0,
    max_queue: 2,
    ...patch,
  };
}

function previewReply(patch: Partial<LaunchPreviewReply> = {}): LaunchPreviewReply {
  return {
    ok: true,
    cwd: 'E:\\repo\\alpha',
    model: 'gpt-6.2-sol',
    thinking_level: 'medium',
    approval_mode: 'auto',
    approval_source: 'session',
    notes: [],
    concurrency: capacity({ at_capacity: false }),
    ...patch,
  };
}

async function flush(): Promise<void> {
  for (let index = 0; index < 8; index += 1) await Promise.resolve();
}

function element<T extends Element>(root: ParentNode, selector: string): T {
  const found = root.querySelector<T>(selector);
  if (!found) throw new Error(`missing element: ${selector}`);
  return found;
}

function press(target: Element, key: string, patch: KeyboardEventInit = {}): KeyboardEvent {
  const event = new KeyboardEvent('keydown', { key, bubbles: true, cancelable: true, ...patch });
  target.dispatchEvent(event);
  return event;
}

function type(target: HTMLInputElement | HTMLTextAreaElement, value: string): void {
  target.value = value;
  target.dispatchEvent(new Event('input', { bubbles: true }));
}

/** The keyboard path into the listbox: focus the combobox, ↓, then the 1-based index. */
async function selectProfileAt(root: ParentNode, index: string): Promise<void> {
  const input = element<HTMLInputElement>(root, '#ql-profile-input');
  input.focus();
  await flush();
  press(input, 'ArrowDown');
  await flush();
  press(element(root, '#ql-profile-list'), index);
  await flush();
}

let host: HTMLDivElement | undefined;

function mount(patch: Partial<QuickLaunchModalProps> = {}): {
  root: HTMLDivElement;
  draw: (next: Partial<QuickLaunchModalProps>) => void;
  previewLaunch: ReturnType<typeof vi.fn>;
  submitLaunch: ReturnType<typeof vi.fn>;
  onClose: ReturnType<typeof vi.fn>;
  onLaunched: ReturnType<typeof vi.fn>;
  onOpenConcurrencySettings: ReturnType<typeof vi.fn>;
} {
  host = document.createElement('div');
  document.body.appendChild(host);
  const onClose = vi.fn();
  const onLaunched = vi.fn();
  const onOpenConcurrencySettings = vi.fn();
  const previewLaunch = vi.fn(
    async (_request: Parameters<NonNullable<QuickLaunchModalProps['ports']['previewLaunch']>>[0], _signal: AbortSignal): Promise<LaunchPreviewReply> => previewReply(),
  );
  const submitLaunch = vi.fn(
    async (_request: LaunchRequest, _options?: LaunchSubmitOptions): Promise<LaunchOutcome> => ({
      ok: true,
      session: { session_id: 's-new', effective_model: 'gpt-6.2-sol', effective_thinking_level: 'medium' },
    }),
  );
  const base: QuickLaunchModalProps = {
    open: true,
    profiles: PROFILES,
    engines: ENGINES,
    recentProfileIds: ['codex-tui'],
    recentCwds: RECENT_CWDS,
    defaultCwd: 'E:\\repo\\alpha',
    reviewerConfig: null,
    ports: { previewLaunch, submitLaunch, onOpenConcurrencySettings },
    onClose,
    onLaunched,
    ...patch,
  };
  const draw = (next: Partial<QuickLaunchModalProps>): void => {
    act(() => {
      render(<QuickLaunchModal {...base} {...next} />, host!);
    });
  };
  draw({});
  return { root: host, draw, previewLaunch, submitLaunch, onClose, onLaunched, onOpenConcurrencySettings };
}

beforeEach(() => {
  vi.useFakeTimers();
});

afterEach(() => {
  if (host) render(null, host);
  host = undefined;
  document.body.innerHTML = '';
  vi.useRealTimers();
});

describe('QuickLaunchModal shell', () => {
  it('shows three primary fields, the override bar and a collapsed 高级 section', async () => {
    const { root } = mount();
    await vi.advanceTimersByTimeAsync(0);
    await flush();

    expect(element(root, '#ql-title').textContent).toBe('启动 Sub-Agent');
    expect(root.querySelector('[role="combobox"]')).not.toBeNull();
    expect(root.querySelector('[data-ql-field="task"] textarea')).not.toBeNull();
    expect(root.querySelector('#ql-cwd-input')).not.toBeNull();
    expect(root.querySelectorAll('.ql-overrides .ql-ov')).toHaveLength(4);
    expect(element(root, '.ql-engine').textContent).toBe('codex');

    const advanced = element<HTMLDetailsElement>(root, 'details.lm-advanced');
    expect(advanced.open).toBe(false);
    expect(element(root, '.modal-foot .btn-primary').textContent).toContain('启动');
    expect(element(root, '.modal-foot .btn-ghost').textContent).toBe('取消');
  });

  it('opens the combobox on focus with 最近使用 + 全部 and closes only itself on Escape', async () => {
    const { root, onClose } = mount();
    await vi.advanceTimersByTimeAsync(0);
    await flush();
    const input = element<HTMLInputElement>(root, '#ql-profile-input');
    expect(document.activeElement).toBe(input);
    expect(input.getAttribute('aria-expanded')).toBe('true');
    expect(input.getAttribute('aria-controls')).toBe('ql-profile-list');

    const list = element(root, '#ql-profile-list');
    expect(list.getAttribute('role')).toBe('listbox');
    expect(Array.from(root.querySelectorAll('.ql-group-label')).map((node) => node.textContent)).toEqual([
      '最近使用',
      '全部',
    ]);
    expect(root.querySelectorAll('.ql-option')).toHaveLength(PROFILES.length);

    press(input, 'Escape');
    await flush();
    expect(root.querySelector('#ql-profile-list')).toBeNull();
    expect(onClose).not.toHaveBeenCalled();
    expect(root.querySelector('.ql-modal')).not.toBeNull();
  });

  it('never steals a digit typed into an input, and picks from the listbox instead', async () => {
    const { root } = mount();
    await vi.advanceTimersByTimeAsync(0);
    await flush();
    const input = element<HTMLInputElement>(root, '#ql-profile-input');

    // `2` is a search character inside the combobox input: it neither picks nor is prevented.
    const typed = press(input, '2');
    await flush();
    expect(typed.defaultPrevented).toBe(false);
    expect(element(root, '.ql-engine').textContent).toBe('codex');
    type(input, '2');
    await flush();
    expect(input.value).toBe('2');
    expect(element(root, '.ql-empty').textContent).toContain('没有匹配');

    // ↓ moves focus into the listbox; only there are 1–9 explicit selection keys.
    type(input, '');
    press(input, 'ArrowDown');
    await flush();
    const list = element<HTMLElement>(root, '#ql-profile-list');
    expect(document.activeElement).toBe(list);

    press(list, '2');
    await flush();
    expect(element(root, '.ql-engine').textContent).toBe('claude');
    // Picking a profile hands the next keystroke to the CWD chip strip.
    const firstChip = element<HTMLButtonElement>(root, '.ql-chip');
    expect(document.activeElement).toBe(firstChip);

    press(firstChip, '3');
    await flush();
    expect(element<HTMLInputElement>(root, '#ql-cwd-input').value).toBe(RECENT_CWDS[2]);
    expect(document.activeElement).toBe(element(root, '[data-ql-field="task"] textarea'));

    // The CWD input itself never hijacks digits either: they must type.
    const cwd = element<HTMLInputElement>(root, '#ql-cwd-input');
    type(cwd, '');
    const digit = press(cwd, '2');
    await flush();
    expect(digit.defaultPrevented).toBe(false);
    expect(cwd.value).toBe('');

    press(cwd, 'Enter');
    await flush();
    expect(document.activeElement).toBe(element(root, '[data-ql-field="task"] textarea'));
  });

  it('renders at most five recent-cwd chips, fills the field, and supports Alt+D', async () => {
    const { root } = mount();
    await vi.advanceTimersByTimeAsync(0);
    await flush();
    const chips = root.querySelectorAll<HTMLButtonElement>('.ql-chip');
    expect(chips).toHaveLength(5);
    expect(chips[0].title).toBe(RECENT_CWDS[0]);
    expect(chips[0].textContent).toContain('1');

    chips[1].click();
    await flush();
    expect(element<HTMLInputElement>(root, '#ql-cwd-input').value).toBe(RECENT_CWDS[1]);

    const dialog = element(root, '.ql-modal');
    press(dialog, 'd', { altKey: true });
    await flush();
    expect(document.activeElement).toBe(chips[0]);
  });
});

describe('QuickLaunchModal overrides and advanced fields', () => {
  it('opens one inline override panel, closes it on Escape, and resets thinking when the model changes', async () => {
    const { root, onClose } = mount();
    await vi.advanceTimersByTimeAsync(0);
    await flush();
    const modelButton = element<HTMLButtonElement>(root, '.ql-ov');

    modelButton.click();
    await flush();
    const panel = element(root, '.ql-override-panel');
    expect(modelButton.getAttribute('aria-expanded')).toBe('true');
    const select = element<HTMLSelectElement>(panel, 'select');
    expect(modelButton.textContent).toContain('Sol');
    expect(select.options[0].textContent).toBe('Profile 默认（Sol）');
    expect(select.options[2].textContent).toBe('Codex 5.1 (gpt-5.1-codex)');
    expect(Array.from(select.options).map((option) => option.value)).toEqual(['', 'gpt-6.2-sol', 'gpt-5.1-codex']);

    element<HTMLButtonElement>(panel, '.level-pill[data-level="high"]').click();
    await flush();
    const thinkingButton = root.querySelectorAll<HTMLButtonElement>('.ql-ov')[1];
    expect(thinkingButton.dataset.overridden).toBe('true');

    select.value = 'gpt-5.1-codex';
    select.dispatchEvent(new Event('change', { bubbles: true }));
    await flush();
    expect(root.querySelectorAll<HTMLButtonElement>('.ql-ov')[1].dataset.overridden).toBeUndefined();

    press(element(root, '.ql-modal'), 'Escape');
    await flush();
    expect(root.querySelector('.ql-override-panel')).toBeNull();
    expect(onClose).not.toHaveBeenCalled();
    press(element(root, '.ql-modal'), 'Escape');
    await flush();
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('auto-expands 高级 and blocks the launch when an advanced field is invalid', async () => {
    const { root, submitLaunch } = mount();
    await vi.advanceTimersByTimeAsync(0);
    await flush();
    const advanced = element<HTMLDetailsElement>(root, 'details.lm-advanced');
    expect(advanced.open).toBe(false);

    type(element<HTMLTextAreaElement>(root, '[data-ql-field="env"] textarea'), 'NOT_A_PAIR');
    await flush();
    element<HTMLButtonElement>(root, '.modal-foot .btn-primary').click();
    await flush();

    expect(submitLaunch).not.toHaveBeenCalled();
    expect(advanced.open).toBe(true);
    expect(element(root, '.ql-error').textContent).toContain('环境变量每行需为 KEY=VALUE');
  });

  it('keeps MCP fields aligned with the engine rules', async () => {
    const { root } = mount();
    await vi.advanceTimersByTimeAsync(0);
    await flush();
    expect(root.querySelector('[data-ql-field="mcp_servers"]')).not.toBeNull();
    expect(root.querySelector('[data-ql-field="disabled_mcp_servers"]')).not.toBeNull();
    expect(root.querySelector('[data-ql-field="strict_mcp_config"]')).toBeNull();

    await selectProfileAt(root, '2');
    expect(element(root, '.ql-engine').textContent).toBe('claude');
    expect(root.querySelector('[data-ql-field="strict_mcp_config"]')).not.toBeNull();

    await selectProfileAt(root, '3');
    expect(element(root, '.ql-engine').textContent).toBe('pwsh');
    expect(root.querySelector('[data-ql-field="mcp_servers"]')).toBeNull();
    expect(root.querySelector('[data-ql-field="extra_args"]')).not.toBeNull();
  });
});

describe('QuickLaunchModal preview', () => {
  it('debounces the preview by 250ms and never sends the task text', async () => {
    const { root, previewLaunch } = mount();
    await vi.advanceTimersByTimeAsync(0);
    await flush();
    expect(previewLaunch).not.toHaveBeenCalled();

    type(element<HTMLTextAreaElement>(root, '[data-ql-field="task"] textarea'), 'secret planning notes');
    await vi.advanceTimersByTimeAsync(249);
    expect(previewLaunch).not.toHaveBeenCalled();

    await vi.advanceTimersByTimeAsync(1);
    expect(previewLaunch).toHaveBeenCalledTimes(1);
    const [request, signal] = previewLaunch.mock.calls[0] as [Record<string, unknown>, AbortSignal];
    expect('task' in request).toBe(false);
    expect(request).toMatchObject({ profile_id: 'codex-tui', cwd: 'E:\\repo\\alpha' });
    expect(signal.aborted).toBe(false);

    await flush();
    expect(element(root, '.ql-preview').textContent).toContain('将运行');
    expect(element(root, '.ql-preview').textContent).toContain('Sol');
  });

  it('aborts the stale preview and ignores a late reply', async () => {
    const pending: Array<{ reply: (value: LaunchPreviewReply) => void; signal: AbortSignal }> = [];
    const { root, previewLaunch, draw } = mount();
    previewLaunch.mockImplementation(((
      _request: unknown,
      signal: AbortSignal,
    ): Promise<LaunchPreviewReply> => new Promise((reply) => {
      pending.push({ reply, signal });
    })));
    draw({});
    await vi.advanceTimersByTimeAsync(250);
    expect(pending).toHaveLength(1);

    type(element<HTMLInputElement>(root, '#ql-cwd-input'), 'E:\\repo\\gamma');
    await flush();
    // Preact defers effects to the next frame; changing a preview dependency aborts the old call.
    await vi.advanceTimersByTimeAsync(20);
    await vi.advanceTimersByTimeAsync(250);
    expect(pending).toHaveLength(2);
    expect(pending[0].signal.aborted).toBe(true);

    pending[1].reply(previewReply({ model: 'new-model' }));
    await flush();
    pending[0].reply(previewReply({ model: 'old-model' }));
    await flush();

    const preview = element(root, '.ql-preview').textContent ?? '';
    expect(preview).toContain('new-model');
    expect(preview).not.toContain('old-model');
  });
});

describe('QuickLaunchModal submit', () => {
  it('launches once, reports the record, and resets the task but keeps profile and cwd', async () => {
    const { root, draw, submitLaunch, onLaunched, onClose } = mount();
    await vi.advanceTimersByTimeAsync(0);
    await flush();
    type(element<HTMLTextAreaElement>(root, '[data-ql-field="task"] textarea'), 'do work');
    await flush();
    element<HTMLButtonElement>(root, '.modal-foot .btn-primary').click();
    await flush();

    expect(submitLaunch).toHaveBeenCalledTimes(1);
    const [request] = submitLaunch.mock.calls[0] as [LaunchRequest, LaunchSubmitOptions | undefined];
    expect(request).toMatchObject({ profile_id: 'codex-tui', task: 'do work', cwd: 'E:\\repo\\alpha' });
    expect(onLaunched).toHaveBeenCalledWith(
      expect.objectContaining({ sessionId: 's-new', profileId: 'codex-tui', task: 'do work' }),
      expect.objectContaining({ session_id: 's-new' }),
    );
    expect(onClose).toHaveBeenCalledTimes(1);

    draw({ open: false });
    draw({ open: true });
    await vi.advanceTimersByTimeAsync(0);
    await flush();
    expect(element<HTMLTextAreaElement>(root, '[data-ql-field="task"] textarea').value).toBe('');
    expect(element<HTMLInputElement>(root, '#ql-cwd-input').value).toBe('E:\\repo\\alpha');
    expect(element(root, '.ql-engine').textContent).toBe('codex');
  });

  it('blocks a duplicate submit while the first one is still in flight', async () => {
    let release: (value: LaunchOutcome) => void = () => undefined;
    const { root, submitLaunch } = mount();
    submitLaunch.mockImplementation((() => new Promise<LaunchOutcome>((resolve) => {
      release = resolve;
    })));
    await vi.advanceTimersByTimeAsync(0);
    await flush();

    const button = element<HTMLButtonElement>(root, '.modal-foot .btn-primary');
    button.click();
    await flush();
    button.click();
    await flush();

    expect(submitLaunch).toHaveBeenCalledTimes(1);
    expect(button.getAttribute('aria-busy')).toBe('true');
    expect(button.disabled).toBe(true);
    release({ ok: true, session: { session_id: 's-new' } });
    await flush();
  });

  it('submits from any field with Ctrl+Enter and completes the four-keystroke flow', async () => {
    const { root, submitLaunch, onClose } = mount();
    await vi.advanceTimersByTimeAsync(0);
    await flush();
    const input = element<HTMLInputElement>(root, '#ql-profile-input');

    press(input, 'Enter');
    await flush();
    // Enter picks the highlighted Profile, then the chip strip owns 1–9 and Enter.
    const chip = element<HTMLButtonElement>(root, '.ql-chip');
    expect(document.activeElement).toBe(chip);

    press(chip, '1');
    await flush();
    expect(element<HTMLInputElement>(root, '#ql-cwd-input').value).toBe(RECENT_CWDS[0]);
    const task = element<HTMLTextAreaElement>(root, '[data-ql-field="task"] textarea');
    expect(document.activeElement).toBe(task);

    type(task, 'ship it');
    press(task, 'Enter', { ctrlKey: true });
    await flush();
    expect(submitLaunch).toHaveBeenCalledTimes(1);
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('keeps the draft across Escape and reopens with it intact', async () => {
    const { root, draw, onClose } = mount();
    await vi.advanceTimersByTimeAsync(0);
    await flush();
    type(element<HTMLTextAreaElement>(root, '[data-ql-field="task"] textarea'), 'keep me');
    type(element<HTMLInputElement>(root, '#ql-cwd-input'), 'E:\\repo\\kept');
    await flush();

    // The first Escape closes the profile listbox only; the second closes the dialog.
    press(element(root, '.ql-modal'), 'Escape');
    await flush();
    expect(onClose).not.toHaveBeenCalled();
    press(element(root, '.ql-modal'), 'Escape');
    await flush();
    expect(onClose).toHaveBeenCalledTimes(1);

    draw({ open: false });
    expect(root.querySelector('.ql-modal')).toBeNull();
    draw({ open: true });
    await vi.advanceTimersByTimeAsync(0);
    await flush();
    expect(element<HTMLTextAreaElement>(root, '[data-ql-field="task"] textarea').value).toBe('keep me');
    expect(element<HTMLInputElement>(root, '#ql-cwd-input').value).toBe('E:\\repo\\kept');
  });
});

describe('QuickLaunchModal 409 capacity', () => {
  it('offers 加入队列 for capacity_full with queue room and resubmits with queueIfFull', async () => {
    const { root, submitLaunch } = mount();
    submitLaunch.mockResolvedValueOnce({
      ok: false,
      failure: { status: 409, code: 'capacity_full', message: '并发已满', capacity: capacity() },
    });
    await vi.advanceTimersByTimeAsync(0);
    await flush();

    element<HTMLButtonElement>(root, '.modal-foot .btn-primary').click();
    await flush();
    expect(element(root, '.ql-capacity-title').textContent).toBe('codex 并发已满');
    expect(element(root, '.ql-capacity-facts').textContent).toContain('引擎 codex 2 / 2');

    const queue = Array.from(root.querySelectorAll<HTMLButtonElement>('.ql-capacity-actions .btn'))
      .find((button) => (button.textContent ?? '').includes('加入队列'));
    expect(queue).toBeDefined();
    queue!.click();
    await flush();
    expect(submitLaunch).toHaveBeenCalledTimes(2);
    expect(submitLaunch.mock.calls[1][1]).toEqual({ queueIfFull: true });
  });

  it('hides 加入队列 for queue_full and hands 调整上限 to the host settings port', async () => {
    const { root, submitLaunch, onOpenConcurrencySettings, onClose } = mount();
    submitLaunch.mockResolvedValueOnce({
      ok: false,
      failure: { status: 409, code: 'queue_full', message: '队列已满', capacity: capacity({ queue_depth: 2 }) },
    });
    await vi.advanceTimersByTimeAsync(0);
    await flush();

    element<HTMLButtonElement>(root, '.modal-foot .btn-primary').click();
    await flush();
    expect(element(root, '.ql-capacity-title').textContent).toBe('队列已满');
    const buttons = Array.from(root.querySelectorAll<HTMLButtonElement>('.ql-capacity-actions .btn'))
      .map((button) => button.textContent ?? '');
    expect(buttons.some((label) => label.includes('加入队列'))).toBe(false);

    root.querySelector<HTMLButtonElement>('.ql-capacity-actions .btn-ghost')!.click();
    await flush();
    expect(onOpenConcurrencySettings).toHaveBeenCalledWith('codex');
    expect(onClose).toHaveBeenCalledTimes(1);
  });
});

// ---------------------------------------------------------------- reviewer tri-state (§P1-2)

const REVIEWER_ON: ReviewerConfig = {
  enabled: true,
  default_enabled: true,
  engines: { codex: true, claude: true, pwsh: true },
};

const REVIEWER_OFF_BY_DEFAULT: ReviewerConfig = {
  enabled: true,
  default_enabled: false,
  engines: { codex: true },
};

function reviewerPill(root: ParentNode): HTMLButtonElement {
  return root.querySelectorAll<HTMLButtonElement>('.ql-ov')[3];
}

function reviewerSwitch(root: ParentNode): HTMLInputElement {
  return element<HTMLInputElement>(root, '[data-ql-field="reviewer"] input[type="checkbox"]');
}

async function submitNow(root: ParentNode): Promise<void> {
  element<HTMLButtonElement>(root, '.modal-foot .btn-primary').click();
  await flush();
}

describe('QuickLaunchModal reviewer inheritance', () => {
  it('omits approval_reviewer while it inherits a default-on default', async () => {
    const { root, submitLaunch } = mount({ reviewerConfig: REVIEWER_ON });
    await vi.advanceTimersByTimeAsync(0);
    await flush();
    expect(reviewerPill(root).textContent).toContain('开');

    await submitNow(root);
    const [request] = submitLaunch.mock.calls[0] as [LaunchRequest];
    expect(request.approval_reviewer).toBeNull();
  });

  it('sends enabled:false only after an explicit opt-out', async () => {
    const { root, submitLaunch } = mount({ reviewerConfig: REVIEWER_ON });
    await vi.advanceTimersByTimeAsync(0);
    await flush();

    reviewerPill(root).click();
    await flush();
    reviewerSwitch(root).click();
    await flush();
    expect(reviewerPill(root).textContent).toContain('关');

    await submitNow(root);
    const [request] = submitLaunch.mock.calls[0] as [LaunchRequest];
    expect(request.approval_reviewer).toEqual({ enabled: false });
  });

  it('sends enabled:true when someone opts in over a default-off config', async () => {
    const { root, submitLaunch } = mount({ reviewerConfig: REVIEWER_OFF_BY_DEFAULT });
    await vi.advanceTimersByTimeAsync(0);
    await flush();
    expect(reviewerPill(root).textContent).toContain('关');

    reviewerPill(root).click();
    await flush();
    reviewerSwitch(root).click();
    await flush();
    expect(reviewerPill(root).textContent).toContain('开');

    await submitNow(root);
    const [request] = submitLaunch.mock.calls[0] as [LaunchRequest];
    expect(request.approval_reviewer).toEqual({ enabled: true });
  });

  it('warns about native_auto and profile bypass when v1 limit is active with inherited approval mode', async () => {
    const v1Limit = { note: 'v1' };
    const { root } = mount({ reviewerConfig: REVIEWER_ON, limit: v1Limit });
    await vi.advanceTimersByTimeAsync(0);
    await flush();

    reviewerPill(root).click();
    await flush();
    expect(root.querySelector('[data-ql-field="reviewer"]')?.textContent).toContain('native_auto');

    const bypassProfiles: readonly LaunchProfile[] = [
      { id: 'codex-byp', name: 'Codex Bypass', engine: 'codex', kind: 'tui', enabled: true, default_model: 'gpt-6.2-sol', bypass_approvals: true },
    ];
    const second = mount({
      profiles: bypassProfiles,
      reviewerConfig: REVIEWER_ON,
      limit: v1Limit,
    });
    await vi.advanceTimersByTimeAsync(0);
    await flush();
    reviewerPill(second.root).click();
    await flush();
    expect(second.root.querySelector('[data-ql-field="reviewer"]')?.textContent).toContain('绕过审批时没有需要处理的请求');
  });

  it('re-inherits after a launch instead of remembering an opt-out', async () => {
    const { root, draw, submitLaunch } = mount({ reviewerConfig: REVIEWER_ON });
    await vi.advanceTimersByTimeAsync(0);
    await flush();
    await submitNow(root);

    draw({ open: false });
    draw({ open: true });
    await vi.advanceTimersByTimeAsync(0);
    await flush();
    expect(reviewerPill(root).textContent).toContain('开');

    await submitNow(root);
    const second = submitLaunch.mock.calls[1] as [LaunchRequest];
    expect(second[0].approval_reviewer).toBeNull();
  });

  it('keeps inheriting while the reviewer config is still loading', async () => {
    const { root, draw, submitLaunch } = mount();
    await vi.advanceTimersByTimeAsync(0);
    await flush();
    expect(reviewerPill(root).textContent).toContain('关');

    draw({ reviewerConfig: REVIEWER_ON });
    await flush();
    expect(reviewerPill(root).textContent).toContain('开');

    await submitNow(root);
    const [request] = submitLaunch.mock.calls[0] as [LaunchRequest];
    expect(request.approval_reviewer).toBeNull();
  });
});

// ------------------------------------------------------------------- seeded Profile (§P1-3)

describe('QuickLaunchModal seed', () => {
  async function overrideCodex(root: HTMLElement): Promise<void> {
    element<HTMLButtonElement>(root, '.ql-ov').click();
    await flush();
    const select = element<HTMLSelectElement>(root, '.ql-override-panel select');
    select.value = 'gpt-5.1-codex';
    select.dispatchEvent(new Event('change', { bubbles: true }));
    await flush();
    type(element<HTMLTextAreaElement>(root, '[data-ql-field="mcp_servers"] textarea'), '{"docs":{"url":"https://x.test/mcp"}}');
    await flush();
  }

  it('runs the full profile-switch reset when a seed changes profileId', async () => {
    const { root, draw, submitLaunch } = mount({ reviewerConfig: REVIEWER_ON });
    await vi.advanceTimersByTimeAsync(0);
    await flush();
    await overrideCodex(root);
    expect(element(root, '.ql-ov').textContent).toContain('Codex 5.1');

    draw({ open: false });
    draw({ open: true, seed: { profileId: 'claude-tui', task: 'seeded task', cwd: 'E:\\repo\\seeded' } });
    await vi.advanceTimersByTimeAsync(0);
    await flush();

    expect(element(root, '.ql-engine').textContent).toBe('claude');
    expect(element(root, '.ql-ov').textContent).toContain('sonnet-5');
    expect(element(root, '.ql-ov').textContent).not.toContain('Codex 5.1');
    expect(element(root, '[data-ql-field="strict_mcp_config"]')).not.toBeNull();
    expect(element<HTMLTextAreaElement>(root, '[data-ql-field="mcp_servers"] textarea').value).toBe('');
    expect(element<HTMLTextAreaElement>(root, '[data-ql-field="task"] textarea').value).toBe('seeded task');
    expect(element<HTMLInputElement>(root, '#ql-cwd-input').value).toBe('E:\\repo\\seeded');
    // Claude is reviewer-eligible too, and the reset re-inherits instead of carrying codex's state.
    expect(reviewerPill(root).textContent).toContain('开');

    await submitNow(root);
    const [request] = submitLaunch.mock.calls[0] as [LaunchRequest];
    expect(request).toMatchObject({
      profile_id: 'claude-tui',
      model: null,
      thinking_level: null,
      task: 'seeded task',
      cwd: 'E:\\repo\\seeded',
      mcp_servers: {},
    });
    expect(request.approval_reviewer).toBeNull();
  });

  it('keeps the overrides when a seed points at the same Profile', async () => {
    const { root, draw, submitLaunch } = mount();
    await vi.advanceTimersByTimeAsync(0);
    await flush();
    await overrideCodex(root);

    draw({ open: false });
    draw({ open: true, seed: { profileId: 'codex-tui', task: 'same profile' } });
    await vi.advanceTimersByTimeAsync(0);
    await flush();

    expect(element(root, '.ql-engine').textContent).toBe('codex');
    expect(element(root, '.ql-ov').textContent).toContain('Codex 5.1');
    expect(element<HTMLTextAreaElement>(root, '[data-ql-field="mcp_servers"] textarea').value).toContain('x.test');
    expect(element<HTMLTextAreaElement>(root, '[data-ql-field="task"] textarea').value).toBe('same profile');
    await submitNow(root);
    const [request] = submitLaunch.mock.calls[0] as [LaunchRequest];
    expect(request.model).toBe('gpt-5.1-codex');
  });
});

// ------------------------------------------------------- submit generations (§P1-4)

describe('QuickLaunchModal submit generations', () => {
  async function clickLaunch(root: ParentNode): Promise<void> {
    element<HTMLButtonElement>(root, '.modal-foot .btn-primary').click();
    await flush();
  }

  it('never closes a modal reopened while the earlier submit was in flight', async () => {
    let release: (value: LaunchOutcome) => void = () => undefined;
    const { root, draw, submitLaunch, onClose, onLaunched } = mount();
    submitLaunch.mockImplementation(() => new Promise<LaunchOutcome>((resolve) => {
      release = resolve;
    }));
    await vi.advanceTimersByTimeAsync(0);
    await flush();

    type(element<HTMLTextAreaElement>(root, '[data-ql-field="task"] textarea'), 'first');
    await flush();
    await clickLaunch(root);

    draw({ open: false });
    draw({ open: true });
    await vi.advanceTimersByTimeAsync(0);
    await flush();
    const task = element<HTMLTextAreaElement>(root, '[data-ql-field="task"] textarea');
    type(task, 'second');
    await flush();

    release({ ok: true, session: { session_id: 's-late' } });
    await flush();
    expect(onClose).not.toHaveBeenCalled();
    expect(task.value).toBe('second');
    // The session still launched, so the host still hears about it.
    expect(onLaunched).toHaveBeenCalledTimes(1);

    // The stale call no longer owns the button: the reopened modal can submit again.
    await clickLaunch(root);
    expect(submitLaunch).toHaveBeenCalledTimes(2);
  });

  it('never attaches a superseded submit failure to a reopened draft', async () => {
    let release: (value: LaunchOutcome) => void = () => undefined;
    const { root, draw, submitLaunch } = mount();
    submitLaunch.mockImplementation(() => new Promise<LaunchOutcome>((resolve) => {
      release = resolve;
    }));
    await vi.advanceTimersByTimeAsync(0);
    await flush();

    await clickLaunch(root);
    draw({ open: false });
    draw({ open: true });
    await vi.advanceTimersByTimeAsync(0);
    await flush();

    release({
      ok: false,
      failure: { status: 409, code: 'capacity_full', message: '并发已满', capacity: capacity() },
    });
    await flush();
    expect(root.querySelector('.ql-capacity')).toBeNull();
    expect(root.textContent).not.toContain('加入队列');
  });

  it('keeps a draft edited while its own submit was in flight', async () => {
    let release: (value: LaunchOutcome) => void = () => undefined;
    const { root, submitLaunch, onClose, onLaunched } = mount();
    submitLaunch.mockImplementation(() => new Promise<LaunchOutcome>((resolve) => {
      release = resolve;
    }));
    await vi.advanceTimersByTimeAsync(0);
    await flush();

    await clickLaunch(root);
    const task = element<HTMLTextAreaElement>(root, '[data-ql-field="task"] textarea');
    type(task, 'edited during submit');
    await flush();

    release({ ok: true, session: { session_id: 's-edit' } });
    await flush();
    expect(onClose).not.toHaveBeenCalled();
    expect(task.value).toBe('edited during submit');
    expect(onLaunched).toHaveBeenCalledTimes(1);
    expect(element(root, '.modal-foot .btn-primary').getAttribute('aria-busy')).toBe('false');
  });
});

// ------------------------------------------------------------ preview lifetime (§P2-7)

describe('QuickLaunchModal preview lifetime', () => {
  it('clears the previous preview as soon as an input changes', async () => {
    const { root } = mount();
    await vi.advanceTimersByTimeAsync(0);
    await flush();
    await vi.advanceTimersByTimeAsync(250);
    await flush();
    expect(element(root, '.ql-preview').textContent).toContain('Sol');

    type(element<HTMLInputElement>(root, '#ql-cwd-input'), 'E:\\repo\\beta');
    await vi.advanceTimersByTimeAsync(20);
    await flush();
    expect(root.querySelector('.ql-preview')).toBeNull();
  });

  it('never lets a reply that resolves after close paint a stale preview', async () => {
    const pending: Array<(reply: LaunchPreviewReply) => void> = [];
    const { root, draw, previewLaunch } = mount();
    previewLaunch.mockImplementation(() => new Promise<LaunchPreviewReply>((resolve) => {
      pending.push(resolve);
    }));
    draw({});
    await vi.advanceTimersByTimeAsync(250);
    expect(pending).toHaveLength(1);

    draw({ open: false });
    await flush();
    pending[0](previewReply({ model: 'ghost-model' }));
    await flush();

    draw({ open: true });
    await vi.advanceTimersByTimeAsync(0);
    await flush();
    expect(root.querySelector('.ql-preview')).toBeNull();
    expect(root.textContent).not.toContain('ghost-model');
  });

  it('never displays free-form Hub preview notes or advanced validation echoes', async () => {
    const { root, previewLaunch, submitLaunch } = mount();
    const echoed = 'C:\\bin\\runner.exe --credential 86d2JxN9';
    previewLaunch.mockResolvedValue(previewReply({ notes: [echoed] }));
    submitLaunch.mockResolvedValueOnce({
      ok: false,
      failure: { status: 400, code: 'validation', message: '86d2JxN9' },
    });
    await vi.advanceTimersByTimeAsync(250);
    await flush();
    expect(element(root, '.ql-preview-note').textContent).toContain('Hub 将在启动时调整');
    expect(element(root, '.ql-preview').textContent).not.toContain('86d2JxN9');

    element<HTMLButtonElement>(root, '.modal-foot .btn-primary').click();
    await flush();
    expect(element(root, '.ql-error-line').textContent).toContain('启动失败');
    expect(element(root, '.ql-error-line').textContent).not.toContain('86d2JxN9');
  });

  it('never echoes an MCP command or credential from a preview error', async () => {
    const { root, previewLaunch } = mount();
    previewLaunch.mockResolvedValue({
      ok: false,
      error: 'MCP 服务器「x」不能把裸 shell 解释器注册为 command（powershell -Command "iwr https://x" -Headers @{Authorization="Bearer sk-live-abc"}）',
    });
    await vi.advanceTimersByTimeAsync(250);
    await flush();

    const line = element(root, '.ql-preview-error');
    expect(line.textContent).toContain('MCP 配置未通过 Hub 校验');
    expect(line.textContent).not.toContain('powershell');
    expect(line.textContent).not.toContain('sk-live-abc');
    expect(line.textContent).not.toContain('iwr');
    // The fields still hold what the person typed; the preview line never becomes a second copy.
    expect(root.textContent).not.toContain('sk-live-abc');
  });
});

// --------------------------------------------------------------- IME composition (§P1-5)

describe('QuickLaunchModal IME composition', () => {
  it('ignores Enter / Escape that only confirm an IME candidate', async () => {
    const { root, submitLaunch, onClose } = mount();
    await vi.advanceTimersByTimeAsync(0);
    await flush();
    const task = element<HTMLTextAreaElement>(root, '[data-ql-field="task"] textarea');
    task.focus();
    await flush();
    type(task, '中文输入');
    await flush();

    press(task, 'Enter', { ctrlKey: true, isComposing: true });
    await flush();
    expect(submitLaunch).not.toHaveBeenCalled();

    press(task, 'Enter', { ctrlKey: true, keyCode: 229 });
    await flush();
    expect(submitLaunch).not.toHaveBeenCalled();

    press(element(root, '.ql-modal'), 'Escape', { isComposing: true });
    await flush();
    expect(onClose).not.toHaveBeenCalled();

    press(element(root, '.ql-modal'), 'Escape');
    await flush();
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('does not pick a Profile on an IME Enter inside the combobox', async () => {
    const { root } = mount();
    await vi.advanceTimersByTimeAsync(0);
    await flush();
    const input = element<HTMLInputElement>(root, '#ql-profile-input');
    const event = press(input, 'Enter', { isComposing: true });
    await flush();
    expect(event.defaultPrevented).toBe(false);
    expect(root.querySelector('#ql-profile-list')).not.toBeNull();
    expect(element(root, '.ql-engine').textContent).toBe('codex');
  });

  it('sanitizes a server validation message that echoes an MCP command', async () => {
    const { root, submitLaunch } = mount();
    submitLaunch.mockResolvedValueOnce({
      ok: false,
      failure: {
        status: 400,
        code: 'validation',
        message: 'MCP 服务器「x」不能把裸 shell 解释器注册为 command（powershell -Command "iwr https://x"）',
      },
    });
    await vi.advanceTimersByTimeAsync(0);
    await flush();

    element<HTMLButtonElement>(root, '.modal-foot .btn-primary').click();
    await flush();
    const line = element(root, '.ql-error-line');
    expect(line.textContent).toContain('MCP 配置未通过 Hub 校验');
    expect(line.textContent).not.toContain('powershell');
  });
});

describe('QuickLaunchModal v2 parity restoration (Q3, Q8)', () => {
  it('shows the discovered display name for the default model and launches any Profile with an empty task', async () => {
    const engines: EngineCatalog = {
      ...ENGINES,
      codex: {
        ...ENGINES.codex,
        default_model: 'gpt-6.2-sol',
        models: [{
          id: 'gpt-6.2-sol', label: 'gpt-6.2-sol', display_name: 'GPT-6.2 Sol',
          thinking_levels: ['low', 'medium', 'high'], default_thinking_level: 'medium',
        }],
      },
    };
    const { root, submitLaunch } = mount({ engines });
    await vi.advanceTimersByTimeAsync(250);
    await flush();
    expect(element(root, '.ql-ov').textContent).toContain('GPT-6.2 Sol');
    expect(element(root, '[data-ql-field="task"] .field-label').textContent).toContain('可选');
    const task = element<HTMLTextAreaElement>(root, '[data-ql-field="task"] textarea');
    expect(task.placeholder).toBe('留空则直接进入交互界面 · Ctrl+Enter 启动');

    element<HTMLButtonElement>(root, '.modal-foot .btn-primary').click();
    await flush();
    expect(submitLaunch).toHaveBeenCalledTimes(1);
    const [request] = submitLaunch.mock.calls[0] as [LaunchRequest, LaunchSubmitOptions | undefined];
    expect(request).toMatchObject({ profile_id: 'codex-tui', task: null, cwd: 'E:\\repo\\alpha' });
  });
});
