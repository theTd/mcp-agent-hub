/**
 * Page 7 — `mcp`: a read-only page. The endpoint comes in as a prop, the socket belongs to the
 * topbar, and the four snippets are all generated from that one URL so they cannot disagree.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { McpPage } from '../../src/settings/McpPage';
import type { McpBridge } from '../../src/settings/types';
import { harness, makeBridge } from './fixtures';
import {
  all, bodyText, button, click, flush, makeHost, mount, stubClipboard, text, unmount, within, action,
} from './dom';

let host: HTMLDivElement;

beforeEach(() => {
  host = makeHost();
});

afterEach(() => {
  unmount(host);
  vi.restoreAllMocks();
});

const ENDPOINT = 'http://127.0.0.1:8799/mcp';

function mountMcp(state: McpBridge['state'] = 'connected', endpointUrl = ENDPOINT) {
  const h = harness();
  const bridge = makeBridge();

  mount(host, (
    <McpPage
      data={{ state, endpointUrl }}
      loading={false}
      error={null}
      onRetry={() => undefined}
      active
      anchor={null}
      ports={h.ports}
      bridge={bridge}
    />
  ));

  return { ...h, bridge };
}

describe('McpPage · connection', () => {
  it('shows the live endpoint and the socket state it came from', async () => {
    mountMcp();
    await flush();

    expect(text(host, '.swb-conn')).toBe('已连接');
    expect(within(host, '.swb-conn').getAttribute('data-state')).toBe('connected');
    expect(text(host, '.swb-endpoint code')).toBe(ENDPOINT);
  });

  it('asks the topbar socket to retry rather than opening a second one', async () => {
    const h = mountMcp();
    await flush();

    click(action(host, 'mcp-retry'));
    await flush();

    expect(h.calls.retryMcp).toHaveBeenCalledTimes(1);
  });

  it('stays usable while disconnected, with a dash instead of a fake URL', async () => {
    mountMcp('disconnected', '');
    await flush();

    expect(text(host, '.swb-conn')).toBe('未连接');
    expect(within(host, '.swb-conn').getAttribute('data-tone')).toBe('danger');
    expect(text(host, '.swb-endpoint code')).toBe('—');
    expect(bodyText(host)).toContain('还没有拿到端点地址');
    expect(bodyText(host)).toContain('宿主可以先用下面的配置');
  });
});

describe('McpPage · snippets', () => {
  it('switches clients and regenerates the snippet from the same endpoint', async () => {
    mountMcp();
    await flush();

    expect(text(host, '.swb-snippet-head')).toContain('config.toml');
    expect(text(host, '.swb-snippet pre')).toContain(ENDPOINT);

    click(button(host, '通用 JSON'));
    await flush();

    const pre = text(host, '.swb-snippet pre');
    expect(text(host, '.swb-snippet-head')).toContain('mcp.json');
    expect(pre).toContain(ENDPOINT);
    expect(pre).toContain('mcpServers');
  });

  it('copies the active snippet', async () => {
    const writeText = stubClipboard();
    const h = mountMcp();
    await flush();

    const snippet = within(host, '.swb-snippet pre').textContent ?? '';
    click(action(host, 'copy-snippet'));
    await flush();

    expect(writeText).toHaveBeenCalledWith(snippet);
    expect(text(host, '[data-action="copy-snippet"]')).toBe('已复制');
    expect(h.bridge.announce).toHaveBeenCalledWith('Codex 配置 已复制');
  });

  it('fails loudly when the browser denies the clipboard', async () => {
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: undefined });
    const h = mountMcp('connecting');
    await flush();

    click(within(host, '.swb-endpoint button'));
    await flush();

    expect(h.bridge.fail).toHaveBeenCalledWith('复制失败：浏览器没有授予剪贴板权限');
  });
});

describe('McpPage · reference', () => {
  it('lists every tool the hub exposes, as anchors for deep links', async () => {
    mountMcp();
    await flush();

    expect(all(host, '.swb-tool')).toHaveLength(15);
    expect(text(host, '#tool-spawn_subagent .swb-tool-name')).toBe('spawn_subagent');
    expect(text(host, '#tool-spawn_subagent .swb-tool-desc')).toContain('Sub-Agent');
    expect(bodyText(host)).toContain('Hub 对外暴露 15 个工具');
  });

  it('shows the spawn_subagent call sample', async () => {
    mountMcp();
    await flush();

    const blocks = all<HTMLElement>(host, '.code-block pre').map((node) => node.textContent ?? '');
    expect(blocks.some((block) => block.includes('spawn_subagent('))).toBe(true);
    expect(bodyText(host)).toContain('模型名用');
  });
});
