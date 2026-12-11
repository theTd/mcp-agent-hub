// Global Hub approval reviewer settings, saved credential status and a probe.
import { hubApi, errorText } from './hub-api.js';
import { emit } from './console-state.js';
import {
  $, $$, escapeHtml, icon, morph, confirmDialog, setBusy,
} from './ui-kit.js';

const ROOT = '#reviewerSettings';
const TEST_LABELS = {
  ok: '连通',
  missing_credentials: '缺少密钥',
  auth_failed: '鉴权失败',
  connection_failed: '无法连接',
  timeout: '超时',
  upstream_error: '上游拒绝或响应异常',
  not_configured: '尚未配置端点或模型',
  unsupported: '当前版本不支持探测',
  invalid_request: '请先保存配置',
};
const EFFORTS = ['', 'none', 'minimal', 'low', 'medium', 'high', 'xhigh'];

let data = null;
let dirty = false;
let saving = false;
let testing = false;
let testResult = null;
let loaded = false;

export function initReviewerSettings() {
  const root = $(ROOT);
  if (!root) return;
  root.addEventListener('input', () => {
    dirty = true;
    syncButtons();
  });
  root.addEventListener('change', () => {
    dirty = true;
    syncButtons();
  });
  root.addEventListener('click', (ev) => {
    const action = ev.target.closest('[data-action]')?.dataset.action;
    if (action === 'save') saveReviewerSettings();
    else if (action === 'test') testReviewerSettings();
    else if (action === 'clear-key') clearSavedKey();
  });
}

export function loadReviewerSettings({ force = false } = {}) {
  if (loaded && !force) return;
  loaded = true;
  const root = $(ROOT);
  if (root) root.innerHTML = '<div class="list-empty">加载审批代理配置…</div>';
  hubApi.getApprovalReviewerConfig().then((payload) => {
    data = payload;
    dirty = false;
    testResult = null;
    render();
  }).catch((err) => {
    loaded = false;
    if (root) root.innerHTML = `<div class="reviewer-error">${icon('alert', 'icon-sm')}${escapeHtml(errorText(err))}</div>`;
  });
}

export function isReviewerDirty() {
  return dirty;
}

export function discardReviewerChanges() {
  dirty = false;
  if (data) render();
}

function secretBadges(status) {
  const bits = [];
  if (!status.storage_supported) {
    bits.push('<span class="reviewer-badge tone-warn" title="非 Windows 平台不写入明文密钥">仅环境变量</span>');
  }
  if (status.env_key_set) {
    bits.push('<span class="reviewer-badge tone-ok" title="进程环境变量优先于已保存密钥">环境变量已设置</span>');
  }
  if (status.has_saved_key && status.saved_key_unreadable) {
    bits.push('<span class="reviewer-badge tone-danger" title="换账户或换机后 DPAPI 无法解密；请重新录入或清除">已保存密钥无法解密</span>');
  } else if (status.saved_key_endpoint_mismatch) {
    bits.push('<span class="reviewer-badge tone-danger" title="密钥绑定的是另一个 base_url，已拒绝使用">密钥端点不匹配</span>');
  } else if (status.has_saved_key) {
    bits.push(`<span class="reviewer-badge tone-ok" title="Windows DPAPI 当前用户作用域">已保存 ${escapeHtml(status.saved_key_hint || '')}</span>`);
  } else {
    bits.push('<span class="reviewer-badge" title="尚无已保存密钥">未保存密钥</span>');
  }
  const source = { env: '生效：环境变量', saved: '生效：已保存密钥', none: '生效：无' }[status.active_key_source] || '';
  if (source) bits.push(`<span class="reviewer-badge">${escapeHtml(source)}</span>`);
  return bits.join('');
}

function engineRows(meta, config) {
  const switches = meta.filter((row) => row.supported).map((row) => `
    <label class="switch reviewer-engine" title="${escapeHtml(row.reason || '允许该引擎的会话使用 Hub 模型审批代理')}">
      <input type="checkbox" data-engine="${escapeHtml(row.engine)}" ${config.engines?.[row.engine] ? 'checked' : ''}>
      <span class="switch-track"></span>
      <span>${escapeHtml(row.engine.toUpperCase())}</span>
    </label>`).join('');
  return `<div class="reviewer-engines">${switches}</div>
    <span class="field-help">Claude 和 Codex 仅在显式选择 ask 时使用 Hub 审批代理。默认原生自动审批，升级请求交回主 Agent。</span>`;
}

function render() {
  const root = $(ROOT);
  if (!root || !data) return;
  const config = data.config || {};
  const backend = config.backend || {};
  const status = data.secret_status || {};
  const keyPlaceholder = status.env_key_set
    ? `环境变量 ${backend.api_key_env || ''} 优先；输入新密钥可另存备用`
    : status.has_saved_key
      ? `已保存 ${status.saved_key_hint || '密钥'}（留空保持不变）`
      : '输入 API Key；Windows 下用 DPAPI 保存，绝不写入配置文件';
  const testText = testResult
    ? `${testResult.ok ? '测试通过' : '测试失败'}：${TEST_LABELS[testResult.error_code] || testResult.error_code}` +
      (testResult.ok ? `（${testResult.latency_ms} ms · ${escapeHtml(testResult.protocol)} · ${escapeHtml(testResult.model)}）` : '')
    : '';
  root.innerHTML = `
    <div class="reviewer-settings">
      <section class="form-section">
        <h5 class="form-section-title">总开关</h5>
        <label class="switch" title="只控制 Hub 模型审批代理；不改变引擎原生审批与 approve-once 前缀规则">
          <input type="checkbox" id="rvEnabled" ${config.enabled ? 'checked' : ''}>
          <span class="switch-track"></span>
          <span>启用自动审批代理（Hub 模型）</span>
        </label>
        <span class="field-help">该开关只控制 Hub 的模型审批代理：关闭后不影响引擎自带审批、bypass 模式或 approve-once 前缀规则。要求审批弹窗存在唯一可确定的「批准一次」选项。</span>

        <label class="switch" title="全局默认：新建会话自动开启，除非该会话显式关闭">
          <input type="checkbox" id="rvDefaultEnabled" ${config.default_enabled ? 'checked' : ''}>
          <span class="switch-track"></span>
          <span>新建会话自动开启审批代理</span>
        </label>
        <span class="field-help">当总开关与对应引擎许可均开启时，新建会话（控制台启动与 MCP 派发）自动启用 Hub 审批代理，除非该会话显式关闭；Claude / Codex 默认原生 auto 仍保持 native_auto，仅显式 ask 模式生效。</span>
      </section>

      <section class="form-section">
        <h5 class="form-section-title">按引擎许可</h5>
        ${engineRows(data.engines_meta || [], config)}
      </section>

      <section class="form-section">
        <h5 class="form-section-title">上游</h5>
        <div class="form-grid">
          <label class="field">
            <span class="field-label">协议</span>
            <select id="rvProtocol">
              <option value="chat_completions" ${backend.protocol !== 'responses' ? 'selected' : ''}>chat_completions</option>
              <option value="responses" ${backend.protocol === 'responses' ? 'selected' : ''}>responses</option>
            </select>
          </label>
          <label class="field">
            <span class="field-label">模型 <code>model</code></span>
            <input id="rvModel" type="text" class="mono-input" value="${escapeHtml(backend.model || '')}" placeholder="例如 reviewer-model" spellcheck="false">
          </label>
          <label class="field full">
            <span class="field-label">端点 <code>base_url</code></span>
            <input id="rvBaseUrl" type="text" class="mono-input" value="${escapeHtml(backend.base_url || '')}" placeholder="https://api.example.com/v1" spellcheck="false">
            <span class="field-help" id="rvBaseWarning" hidden>修改 base_url 后必须重新录入或清除已保存密钥，否则保存会被拒绝。</span>
          </label>
          <label class="field">
            <span class="field-label">思考强度 <code>reasoning_effort</code></span>
            <select id="rvEffort">
              ${EFFORTS.map((value) => `<option value="${value}" ${(backend.reasoning_effort || '') === value ? 'selected' : ''}>${value || '不指定'}</option>`).join('')}
            </select>
          </label>
          <div class="field">
            <span class="field-label">使用环境代理 <code>use_env_proxy</code></span>
            <label class="switch"><input type="checkbox" id="rvProxy" ${backend.use_env_proxy ? 'checked' : ''}><span class="switch-track"></span><span>遵循 HTTP(S)_PROXY</span></label>
          </div>
        </div>
      </section>

      <section class="form-section">
        <h5 class="form-section-title">密钥</h5>
        <div class="reviewer-secret-status">${secretBadges(status)}</div>
        <div class="form-grid">
          <label class="field">
            <span class="field-label">API Key</span>
            <input id="rvApiKey" type="password" class="mono-input" autocomplete="new-password" placeholder="${escapeHtml(keyPlaceholder)}" ${status.storage_supported ? '' : 'disabled'}>
            <span class="field-help">${status.storage_supported
              ? '仅以 Windows DPAPI 当前用户作用域加密保存；不会写进 agent_profiles.json、SQLite、快照、事件或日志。'
              : '当前平台不支持保存密钥，只能用环境变量。'}</span>
          </label>
          <label class="field">
            <span class="field-label">环境变量名 <code>api_key_env</code></span>
            <input id="rvEnvName" type="text" class="mono-input" value="${escapeHtml(backend.api_key_env || '')}" placeholder="HUB_REVIEWER_API_KEY" spellcheck="false">
            <span class="field-help">优先级 <code>env &gt; saved</code>：进程环境变量非空时总是优先使用它。</span>
          </label>
        </div>
        <button type="button" class="btn btn-ghost btn-danger-text" data-action="clear-key" ${status.has_saved_key ? '' : 'disabled'}>
          ${icon('trash', 'icon-sm')}清除已存密钥
        </button>
      </section>

      <section class="form-section">
        <h5 class="form-section-title">限额</h5>
        <div class="form-grid">
          <label class="field"><span class="field-label">单次超时（秒）</span><input id="rvTimeout" type="number" min="0.01" max="300" step="0.1" value="${config.review_timeout_sec ?? 45}"></label>
          <label class="field"><span class="field-label">排队等待（秒）</span><input id="rvQueue" type="number" min="0.01" max="300" step="0.1" value="${config.queue_wait_sec ?? 20}"></label>
          <label class="field"><span class="field-label">全局并发</span><input id="rvInflight" type="number" min="1" max="32" step="1" value="${config.max_inflight_total ?? 4}"></label>
          <label class="field"><span class="field-label">单会话上限</span><input id="rvCap" type="number" min="0" max="1000" step="1" value="${config.max_auto_approvals_per_session ?? 30}"></label>
          <label class="field"><span class="field-label">最低置信度</span><input id="rvConfidence" type="number" min="0" max="1" step="0.01" value="${config.min_confidence ?? 0.8}"></label>
        </div>
      </section>

      <div class="reviewer-actions">
        <span class="dirty-flag" ${dirty ? '' : 'hidden'}>有未保存的修改</span>
        <span class="reviewer-test-result" id="rvTestResult">${escapeHtml(testText)}</span>
        <div class="grow"></div>
        <button type="button" class="btn btn-ghost" data-action="test" ${dirty ? 'disabled' : ''} title="${dirty ? '先保存再测试；测试只读取已保存配置' : '用已保存配置发一次最小零工具探测请求'}">${icon('plug', 'icon-sm')}测试已保存配置</button>
        <button type="button" class="btn btn-primary" data-action="save">${icon('save', 'icon-sm')}保存配置</button>
      </div>
      <div class="reviewer-error" id="rvError" hidden></div>
    </div>`;
  watchBaseUrl();
}

function watchBaseUrl() {
  const input = $('#rvBaseUrl');
  if (!input) return;
  const original = (data?.config?.backend?.base_url || '').trim();
  const sync = () => {
    const warning = $('#rvBaseWarning');
    if (!warning) return;
    warning.hidden = !(data?.secret_status?.has_saved_key && input.value.trim() !== original);
  };
  input.addEventListener('input', sync);
  sync();
}

function payload() {
  const backend = data?.config?.backend || {};
  const engines = {};
  $$(`${ROOT} [data-engine]`).forEach((box) => {
    engines[box.dataset.engine] = box.checked;
  });
  const apiKey = $('#rvApiKey')?.value || '';
  return {
    enabled: $('#rvEnabled').checked,
    default_enabled: $('#rvDefaultEnabled').checked,
    engines,
    backend: {
      protocol: $('#rvProtocol').value,
      base_url: $('#rvBaseUrl').value.trim(),
      model: $('#rvModel').value.trim(),
      api_key_env: $('#rvEnvName').value.trim(),
      extra_headers: backend.extra_headers || {},
      reasoning_effort: $('#rvEffort').value || null,
      use_env_proxy: $('#rvProxy').checked,
    },
    review_timeout_sec: Number($('#rvTimeout').value),
    queue_wait_sec: Number($('#rvQueue').value),
    max_inflight_total: Number($('#rvInflight').value),
    max_auto_approvals_per_session: Number($('#rvCap').value),
    min_confidence: Number($('#rvConfidence').value),
    ...(apiKey ? { api_key: apiKey } : {}),
  };
}

function syncButtons() {
  const root = $(ROOT);
  if (!root) return;
  const busy = saving || testing;
  root.querySelectorAll('input, select').forEach((input) => {
    input.disabled = busy || (input.id === 'rvApiKey' && !data?.secret_status?.storage_supported);
  });
  const save = root.querySelector('[data-action="save"]');
  if (save) save.disabled = busy;
  const clear = root.querySelector('[data-action="clear-key"]');
  if (clear) clear.disabled = busy || !data?.secret_status?.has_saved_key;
  const test = root.querySelector('[data-action="test"]');
  if (test) {
    test.disabled = dirty || busy;
    test.title = dirty ? '先保存再测试；测试只读取已保存配置' : '用已保存配置发一次最小零工具探测请求';
  }
  const flag = root.querySelector('.dirty-flag');
  if (flag) flag.hidden = !dirty;
}

function showError(message) {
  const box = $('#rvError');
  if (!box) return;
  box.hidden = !message;
  box.textContent = message || '';
}

export async function saveReviewerSettings() {
  if (!data || saving || testing) return;
  saving = true;
  const button = $(`${ROOT} [data-action="save"]`);
  setBusy(button, true);
  syncButtons();
  showError('');
  try {
    const saved = await hubApi.saveApprovalReviewerConfig(payload());
    data = saved;
    dirty = false;
    testResult = null;
    loaded = true;
    render();
    morph($(`${ROOT} [data-action="save"]`), { state: 'success', text: '已保存 ✓', timeoutMs: 1_600 });
    emit('reviewer:changed', data);
  } catch (err) {
    showError(errorText(err));
  } finally {
    saving = false;
    setBusy(button, false);
    syncButtons();
  }
}

async function testReviewerSettings() {
  if (dirty || saving || testing) return;
  testing = true;
  const button = $(`${ROOT} [data-action="test"]`);
  setBusy(button, true);
  syncButtons();
  showError('');
  try {
    testResult = await hubApi.testApprovalReviewerConfig();
    render();
  } catch (err) {
    showError(errorText(err));
  } finally {
    testing = false;
    setBusy(button, false);
    syncButtons();
  }
}

async function clearSavedKey() {
  if (saving || testing || !data?.secret_status?.has_saved_key) return;
  const ok = await confirmDialog({
    title: '清除已保存的审批代理密钥？',
    message: '清除后若环境变量为空，审批代理会因缺少凭据而停止发键。表单中的其他修改仍待保存。',
    confirmText: '清除密钥',
    danger: true,
  });
  if (!ok || saving || testing) return;
  saving = true;
  syncButtons();
  showError('');
  try {
    data = await hubApi.saveApprovalReviewerConfig({ clear_saved_key: true });
    testResult = null;
    if (dirty) {
      const root = $(ROOT);
      root.querySelector('.reviewer-secret-status').innerHTML = secretBadges(data.secret_status);
      $('#rvBaseWarning').hidden = true;
      $('#rvTestResult').textContent = '';
      $('#rvApiKey').placeholder = '输入新密钥';
    } else {
      render();
    }
    morph($(`${ROOT} [data-action="clear-key"]`), { state: 'success', text: '已清除', timeoutMs: 1_600 });
    emit('reviewer:changed', data);
  } catch (err) {
    showError(errorText(err));
  } finally {
    saving = false;
    syncButtons();
  }
}
