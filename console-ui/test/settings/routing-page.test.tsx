/**
 * Page 4 — `routing`: the two editable values the main agent reads, the generated guide that stays
 * read-only, and the copy affordance (the only thing on the page that touches the clipboard).
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useState } from 'preact/hooks';

import { RoutingPage } from '../../src/settings/RoutingPage';
import type { SettingsSnapshot } from '../../src/settings/types';
import { baseSnapshot, harness, makeBridge } from './fixtures';
import {
  action, bodyText, button, click, fieldControl, flush, makeHost, mount, setValue, stubClipboard, text, unmount, within,
} from './dom';

let host: HTMLDivElement;

/** A guide long enough that the page previews the first 24 lines and offers 展开全部. */
const LONG_GUIDE = [
  '# 路由指南',
  ...Array.from({ length: 30 }, (_unused, index) => `- profile-${index + 1}：第 ${index + 1} 条路由规则`),
].join('\n');

beforeEach(() => {
  host = makeHost();
});

afterEach(() => {
  unmount(host);
  vi.restoreAllMocks();
});

function mountRouting(options: { snapshot?: Partial<SettingsSnapshot> } = {}) {
  const h = harness({ snapshot: options.snapshot });
  const snapshot = h.snapshot();
  const bridge = makeBridge();

  mount(host, (
    <RoutingPage
      data={{ routing: snapshot.routing }}
      loading={false}
      error={null}
      onRetry={() => undefined}
      active
      anchor={null}
      ports={h.ports}
      bridge={bridge}
      errorMessage={null}
    />
  ));

  return { ...h, bridge };
}

/** The page as the workbench renders it: a refresh arrives as a new prop identity. */
function mountRoutingLive() {
  const h = harness();
  const bridge = makeBridge();
  const api: { push: (patch: Partial<SettingsSnapshot>) => void } = { push: () => undefined };

  function Host(): preact.JSX.Element {
    const [snapshot, setSnapshot] = useState<SettingsSnapshot>(() => h.snapshot());
    api.push = (patch) => setSnapshot((prev) => baseSnapshot({ ...prev, ...patch }));
    return (
      <RoutingPage
        data={{ routing: snapshot.routing }}
        loading={false}
        error={null}
        onRetry={() => undefined}
        active
        anchor={null}
        ports={h.ports}
        bridge={bridge}
        errorMessage={null}
      />
    );
  }

  mount(host, <Host />);
  return { ...h, bridge, push: (patch: Partial<SettingsSnapshot>) => api.push(patch) };
}

describe('RoutingPage · draft', () => {
  it('seeds both fields and saves them as one payload', async () => {
    const h = mountRouting();
    await flush();

    const textarea = fieldControl(host, '全局路由指令') as HTMLTextAreaElement;
    expect(textarea.value).toBe('先问再做，超过三个文件先拆步。');
    expect((fieldControl(host, '空闲超时（分钟）') as HTMLInputElement).value).toBe('30');
    expect(action(host, 'save').disabled).toBe(true);

    setValue(textarea, '先问再做。');
    await flush();
    click(action(host, 'save'));
    await flush();

    expect(h.calls.saveRoutingGuide).toHaveBeenCalledWith({
      global_routing_instructions: '先问再做。',
      subagent_idle_timeout_minutes: 30,
    });
    expect(h.bridge.announce).toHaveBeenCalledWith('路由指南已保存');
    expect(button(host, '已保存')).toBeTruthy();
  });

  it('reads 0 as "never close" and rejects a fractional timeout', async () => {
    const h = mountRouting();
    await flush();

    const timeout = fieldControl(host, '空闲超时（分钟）') as HTMLInputElement;
    setValue(timeout, '0');
    await flush();
    expect(bodyText(host)).toContain('当前：不自动关闭');

    setValue(timeout, '1.5');
    await flush();
    click(action(host, 'save'));
    await flush();

    expect(h.calls.saveRoutingGuide).not.toHaveBeenCalled();
    expect(bodyText(host)).toContain('请填写不小于 0 的整数（0 = 不自动关闭）');
    expect(h.bridge.fail).toHaveBeenCalled();
  });

  it('reverts to the snapshot through 还原', async () => {
    mountRouting();
    await flush();

    setValue(fieldControl(host, '全局路由指令'), '改坏了');
    await flush();
    expect(action(host, 'save').disabled).toBe(false);

    click(button(host, '还原'));
    await flush();

    expect((fieldControl(host, '全局路由指令') as HTMLTextAreaElement).value).toBe('先问再做，超过三个文件先拆步。');
    expect(action(host, 'save').disabled).toBe(true);
  });
});

describe('RoutingPage · generated guide', () => {
  it('renders the hub-rendered guide inside `.swb-guide pre`, not a bare code block', async () => {
    mountRouting();
    await flush();

    expect(text(host, '.swb-guide pre')).toContain('路由指南');
    expect(text(host, '.swb-guide pre')).toContain('code-reviewer');
    expect(host.querySelector('.swb-guide textarea')).toBeNull();
    // `.code-block` carries no wrap rules; the guide must be wrapped by the styled `.swb-guide`.
    expect(host.querySelector('.code-block')).toBeNull();
    expect(within(host, '.swb-guide').classList.contains('is-expanded')).toBe(false);
    expect(within(host, '.swb-guide').classList.contains('is-stale')).toBe(false);
  });

  it('expands the whole guide instead of trapping it in the 360px preview box', async () => {
    mountRouting({ snapshot: { routing: { ...baseSnapshot().routing, routing_guide_markdown: LONG_GUIDE } } });
    await flush();

    // 31 lines: the heading plus the first 23 rules are previewed, the rest wait behind 展开全部.
    expect(text(host, '.swb-guide pre')).toContain('profile-23');
    expect(text(host, '.swb-guide pre')).not.toContain('profile-24');

    click(button(host, '展开全部 31 行'));
    await flush();

    expect(within(host, '.swb-guide').classList.contains('is-expanded')).toBe(true);
    expect(text(host, '.swb-guide pre')).toContain('profile-30');

    click(button(host, '收起'));
    await flush();

    expect(within(host, '.swb-guide').classList.contains('is-expanded')).toBe(false);
    expect(text(host, '.swb-guide pre')).not.toContain('profile-24');
  });

  it('marks the generated guide stale while the instructions above it are unsaved', async () => {
    mountRouting();
    await flush();
    expect(within(host, '.swb-guide').classList.contains('is-stale')).toBe(false);

    setValue(fieldControl(host, '全局路由指令'), '改了一半');
    await flush();
    expect(within(host, '.swb-guide').classList.contains('is-stale')).toBe(true);

    click(button(host, '还原'));
    await flush();
    expect(within(host, '.swb-guide').classList.contains('is-stale')).toBe(false);
  });

  it('copies the guide and flips the button for a moment', async () => {
    const writeText = stubClipboard();
    const h = mountRouting();
    await flush();

    click(action(host, 'copy-guide'));
    await flush();

    expect(writeText).toHaveBeenCalledWith('# 路由指南\n- code-reviewer：审查 PR');
    expect(text(host, '[data-action="copy-guide"]')).toBe('已复制');
    expect(h.bridge.announce).toHaveBeenCalledWith('路由指南已复制');
  });
});

describe('RoutingPage · drafts vs. snapshots', () => {
  it('keeps a dirty draft when a refresh snapshot arrives', async () => {
    const h = mountRoutingLive();
    await flush();

    setValue(fieldControl(host, '全局路由指令'), '改了一半');
    await flush();

    h.push({ routing: baseSnapshot().routing });
    await flush();

    expect((fieldControl(host, '全局路由指令') as HTMLTextAreaElement).value).toBe('改了一半');
    expect(action(host, 'save').disabled).toBe(false);
  });
});
