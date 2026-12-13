/**
 * Page 7 — `mcp`.
 *
 * Everything a person needs to point a host at this Hub, and nothing that could change it. The page
 * makes **no network calls of its own**: the socket belongs to the topbar, the endpoint comes in as a
 * prop, and "重试" only asks that socket to try again. Four paste-ready snippets are generated from the
 * one URL, so they can never disagree with the address shown above them.
 */
import type { JSX } from 'preact';
import { useState } from 'preact/hooks';

import { Card, Icon, copyText, useFlash } from './SettingsWorkbench';
import {
  MCP_CALL_SAMPLE,
  MCP_CLIENTS,
  MCP_STATE_LABELS,
  MCP_TOOLS,
  mcpSnippet,
  type McpBridge,
  type McpClientTab,
  type SettingsPageProps,
} from './types';

export interface McpPageData {
  state: McpBridge['state'];
  endpointUrl: string;
}

export interface McpPageProps extends SettingsPageProps<McpPageData> {}

export function McpPage({ data, ports, bridge }: McpPageProps): JSX.Element {
  const [tab, setTab] = useState<McpClientTab['id']>('codex');
  const [copied, flashCopied] = useFlash(1200);

  const endpoint = String(data.endpointUrl ?? '').trim();
  const client = MCP_CLIENTS.find((entry) => entry.id === tab) ?? MCP_CLIENTS[0];
  const snippet = mcpSnippet(tab, endpoint);

  const copy = async (text: string, label: string): Promise<void> => {
    const ok = await copyText(text);
    if (ok) {
      flashCopied();
      bridge.announce(`${label} 已复制`);
    } else {
      bridge.fail('复制失败：浏览器没有授予剪贴板权限');
    }
  };

  const tone = data.state === 'connected' ? 'success' : data.state === 'connecting' ? 'warning' : 'danger';

  return (
    <>
      <header class="swb-page-head">
        <h2 class="swb-page-title">MCP 接入</h2>
        <span class="swb-meta">本页只读：把地址与配置片段交给外部宿主</span>
      </header>

      <div class="swb-scroll">
        <Card title="连接" sub="主 Agent 通过这条 Streamable HTTP 端点调用 Hub；端点由顶部连接状态维护。">
          <div class="swb-row">
            <span class="swb-conn" data-state={data.state} data-tone={tone}>
              <span class="swb-conn-dot" aria-hidden="true" />
              {MCP_STATE_LABELS[data.state]}
            </span>
            <span class="swb-spacer" />
            <button
              type="button"
              class="btn btn-sm"
              data-action="mcp-retry"
              disabled={data.state === 'connecting'}
              onClick={() => ports.mcp.retry()}
            >
              <Icon name="refresh" />
              {data.state === 'connecting' ? '正在连接…' : '让顶部重新连接'}
            </button>
          </div>
          <div class="swb-endpoint">
            <span class="swb-meta">端点</span>
            <code>{endpoint || '—'}</code>
            {endpoint && (
              <button
                type="button"
                class={copied ? 'btn btn-sm is-copied' : 'btn btn-sm'}
                onClick={() => { void copy(endpoint, '端点地址'); }}
              >
                <Icon name={copied ? 'check' : 'copy'} />
                {copied ? '已复制' : '复制'}
              </button>
            )}
          </div>
          {!endpoint && (
            <p class="field-help">还没有拿到端点地址：等顶部连接建立后，这里会自动出现。</p>
          )}
          {data.state !== 'connected' && (
            <p class="swb-inline-note">
              宿主可以先用下面的配置；连接恢复后无需改动。
            </p>
          )}
        </Card>

        <Card title="客户端配置" sub={client?.where}>
          <div class="swb-tabs" role="tablist" aria-label="客户端">
            {MCP_CLIENTS.map((entry) => (
              <button
                type="button"
                key={entry.id}
                class="swb-tab"
                role="tab"
                aria-selected={entry.id === tab}
                onClick={() => setTab(entry.id)}
              >
                {entry.label}
              </button>
            ))}
          </div>
          <div class="swb-snippet">
            <div class="swb-snippet-head">
              <span class="swb-meta">{tab === 'codex' ? 'config.toml' : tab === 'json' ? 'mcp.json' : 'mcp config'}</span>
              <span class="swb-spacer" />
              <button
                type="button"
                class={copied ? 'btn btn-sm is-copied' : 'btn btn-sm'}
                data-action="copy-snippet"
                onClick={() => { void copy(snippet, `${client?.label ?? ''} 配置`); }}
              >
                <Icon name={copied ? 'check' : 'copy'} />
                {copied ? '已复制' : '复制'}
              </button>
            </div>
            <div class="code-block">
              <pre>{snippet}</pre>
            </div>
          </div>
        </Card>

        <Card title="调用示例" sub="主 Agent 最常用的一个调用：按 Profile 起一个会话，模型与思考等级可以直接指定。">
          <div class="swb-snippet">
            <div class="code-block">
              <pre>{MCP_CALL_SAMPLE}</pre>
            </div>
          </div>
          <p class="field-help">
            模型名用 <code>引擎/模型</code> 前缀（例如 <code>kimi-code/k3.1-pro</code>）；不传则用 Profile 的默认值。
          </p>
        </Card>

        <Card title="工具清单" sub={`Hub 对外暴露 ${MCP_TOOLS.length} 个工具，与 MCP 弹窗逐字一致。`}>
          <div class="swb-tool-list">
            {MCP_TOOLS.map((tool) => (
              <div class="swb-tool" key={tool.name} id={`tool-${tool.name}`}>
                <code class="swb-tool-name">{tool.name}</code>
                <span class="swb-tool-desc">{tool.description}</span>
              </div>
            ))}
          </div>
        </Card>
      </div>
    </>
  );
}
