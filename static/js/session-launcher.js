// Sidebar launcher (启动 Sub-Agent): pick a Profile, model and thinking level, preview the exact
// command the hub will run, then start the session in the console (spec F1).
import { hubApi, errorText, capacityFactsText } from './hub-api.js';
import {
  state, prefs, savePrefs, on, emit, engineModels, engineDefaultModel, setActiveSession, upsertSession,
} from './console-state.js';
import { $, $$, escapeHtml, icon, announce, banner, fieldError, setBusy } from './ui-kit.js';

const MAX_RECENT_CWDS = 8;
const PREVIEW_DEBOUNCE_MS = 250;

// idle = nothing to show, ok = preview answered, error = server said ok:false, failed = request failed
// `notice` carries a refusal that is not about the command (a full engine), so the preview keeps
// showing the command it was refused for.
let preview = { status: 'idle', data: null, notice: '' };
let previewSeq = 0;
let previewTimer = 0;
let currentLevel = '';
let reviewerInfo = null;
// True once the person ticked or unticked the box themselves: their choice outranks the global
// default for the rest of this form until the form is reset (profile switch, reviewer change, launch).
let reviewerOptInTouched = false;
const REVIEWER_ENGINES = new Set(['omp', 'agy', 'doubao', 'claude', 'codex', 'kimi']);

export function initSessionLauncher() {
  applyCollapsed(prefs.launcherCollapsed !== false);
  $('#launcherToggle').addEventListener('click', () => {
    const collapsed = !$('#launcherSection').classList.contains('collapsed');
    applyCollapsed(collapsed);
    savePrefs({ launcherCollapsed: collapsed });
  });
  $('#profileSelect').addEventListener('change', () => {
    savePrefs({ lastProfileId: $('#profileSelect').value });
    renderProfileDetails({ reset: true });
  });
  $('#modelSelect').addEventListener('change', () => {
    renderThinkingPills({ keepLevel: true });
    schedulePreview();
  });

  const pills = $('#thinkingPills');
  pills.addEventListener('click', (ev) => {
    const pill = ev.target.closest('[data-level]');
    if (!pill) return;
    selectLevel(pill.dataset.level);
    schedulePreview();
  });
  pills.addEventListener('keydown', onPillsKeydown);

  $('#cwdInput').addEventListener('input', schedulePreview);
  // The task text is not part of the preview payload, so it only re-checks the capacity note.
  $('#taskInput').addEventListener('input', syncCapacityNote);
  $('#approvalSelect').addEventListener('change', () => {
    renderReviewerField();
    schedulePreview();
  });
  $('#reviewerOptIn').addEventListener('change', () => {
    reviewerOptInTouched = true;
    syncReviewerDetails();
    schedulePreview();
  });
  $('#extraArgsInput').addEventListener('input', schedulePreview);
  $('#mcpServersInput').addEventListener('input', schedulePreview);
  $('#disabledMcpInput').addEventListener('input', schedulePreview);
  $('#strictMcpInput').addEventListener('change', schedulePreview);
  if ($('#envInput')) $('#envInput').addEventListener('input', schedulePreview);
  $('#launchBtn').addEventListener('click', launchSession);
  // Ctrl+Enter starts from any field inside the launcher section.
  $('#launcherSection').addEventListener('keydown', (ev) => {
    if (ev.key === 'Enter' && (ev.ctrlKey || ev.metaKey)) {
      ev.preventDefault();
      launchSession();
    }
  });
  $('#whenToUseHint').addEventListener('click', (ev) => ev.currentTarget.classList.toggle('expanded'));

  on('profiles:changed', () => {
    renderProfileOptions({ reset: false });
    renderCwdPlaceholder();
  });
  on('reviewer:changed', (payload) => {
    reviewerInfo = payload;
    applyReviewerDefault();
    renderReviewerField();
    schedulePreview();
  });
  on('hub:connection', (ok) => {
    syncLaunchButton();
    // A lost connection hides the preview line; refresh it once the hub is back.
    if (ok === true) schedulePreview();
  });

  loadReviewerInfo();
  renderCwdHistory();
  renderCwdPlaceholder();
  syncLaunchButton();
}

/** Opens the launcher for this visit only; the saved collapsed/expanded choice is left alone. */
export function expandLauncher() {
  applyCollapsed(false);
}

function applyCollapsed(collapsed) {
  $('#launcherSection').classList.toggle('collapsed', collapsed);
  $('#launcherToggle').setAttribute('aria-expanded', String(!collapsed));
}

// ------------------------------------------------------------------ profiles
function launchableProfile(p) {
  return p.enabled !== false && state.enginesCatalog[p.engine]?.enabled !== false;
}

function renderProfileOptions({ reset = true } = {}) {
  const sel = $('#profileSelect');
  const previous = sel.value || prefs.lastProfileId;
  const entries = Object.entries(state.profiles).filter(([, p]) => launchableProfile(p));
  sel.innerHTML = '';
  for (const [id, p] of entries) {
    const opt = new Option(p.name || id, id);
    opt.title = id;
    sel.appendChild(opt);
  }
  if (!entries.length) sel.appendChild(new Option('没有已启用的 Profile', ''));
  sel.disabled = entries.length === 0;
  const keep = previous && launchableProfile(state.profiles[previous] || {}) ? previous : entries[0]?.[0] || '';
  sel.value = keep;
  renderProfileDetails({ reset });
  syncLaunchButton();
}

function currentProfile() {
  return state.profiles[$('#profileSelect').value] || {};
}

function renderProfileDetails({ reset }) {
  const p = currentProfile();
  $('#extraArgsField').hidden = (p.kind || 'tui') !== 'tui';
  if (reset || $('#extraArgsField').hidden) $('#extraArgsInput').value = '';
  $('#mcpConfigField').hidden = !['codex', 'claude', 'doubao'].includes(p.engine) || (p.kind || 'tui') !== 'tui';
  // Doubao has no inherited MCP source (its servers come from the Hub's session proxy), so it
  // accepts strict_mcp_config but refuses disabled_mcp_servers: hide the list and clear it.
  const bridged = p.engine === 'doubao' && (p.kind || 'tui') === 'tui';
  $('#strictMcpField').hidden = $('#mcpConfigField').hidden || !['claude', 'doubao'].includes(p.engine);
  $('#disabledMcpField').hidden = $('#mcpConfigField').hidden || bridged;
  $('#codexMcpHint').hidden = $('#mcpConfigField').hidden || p.engine !== 'codex';
  $('#doubaoMcpHint').hidden = !bridged;
  if (reset || $('#mcpConfigField').hidden) resetMcpConfig();
  if ($('#disabledMcpField').hidden) $('#disabledMcpInput').value = '';
  if ($('#strictMcpField').hidden) $('#strictMcpInput').checked = false;
  $('#approvalField').hidden = !['codex', 'omp', 'kimi', 'claude', 'agy', 'doubao'].includes(p.engine);
  if (reset || $('#approvalField').hidden) $('#approvalSelect').value = '';
  if (reset) {
    reviewerOptInTouched = false;
    $('#reviewerNotes').value = '';
    $('#reviewerMax').value = '';
  }
  applyReviewerDefault(p);
  renderReviewerField();
  const models = engineModels(p.engine || '');
  // Engines without a model list (pwsh) get no model / thinking rows at all.
  const showModel = models.length > 0;
  $('#modelField').hidden = !showModel;
  $('#thinkingField').hidden = !showModel;
  renderModelOptions({ keepSelection: !reset });
  renderThinkingPills({ keepLevel: !reset });

  const hint = $('#whenToUseHint');
  const text = (p.when_to_use || p.description || '').trim();
  hint.classList.remove('expanded');
  hint.innerHTML = text
    ? `<div class="hint-text"><span class="hint-label">何时调用</span>${escapeHtml(text)}</div>`
    : '<div class="hint-text hint-empty">尚未填写调用说明，可在「Profile 与模型」中补充。</div>';
  schedulePreview();
}

function renderModelOptions({ keepSelection }) {
  const sel = $('#modelSelect');
  const p = currentProfile();
  const engine = p.engine || '';
  const models = engineModels(engine);
  const previous = keepSelection ? sel.value : '';
  sel.innerHTML = '';
  if (!models.length) return;

  const def = p.default_model || engineDefaultModel(engine);
  const defEntry = def ? models.find((m) => m.id === def) : null;
  const firstEnabled = models.find((m) => m.enabled !== false);
  let label = 'Profile 默认';
  if (def) {
    label = defEntry && defEntry.enabled === false
      ? `Profile 默认（${def} 已停用 → ${firstEnabled?.id || '无可用模型'}）`
      : `Profile 默认（${def}）`;
  }
  sel.appendChild(new Option(label, ''));
  for (const m of models) {
    if (m.enabled === false) continue;
    const opt = new Option(m.id, m.id);
    if (m.note) opt.title = m.note;
    sel.appendChild(opt);
  }
  sel.value = previous && [...sel.options].some((o) => o.value === previous) ? previous : '';
}

// ------------------------------------------------------------ thinking pills
function renderThinkingPills({ keepLevel }) {
  const wrap = $('#thinkingPills');
  const p = currentProfile();
  const models = engineModels(p.engine || '');
  if (!models.length) {
    wrap.innerHTML = '';
    currentLevel = '';
    return;
  }
  const modelId = $('#modelSelect').value;
  const model = modelId
    ? models.find((m) => m.id === modelId)
    : defaultModelEntry(models);
  const levels = (model?.thinking_levels || []).filter(Boolean);
  // Changing the model resets thinking to 默认 when the current level is not supported.
  if (!keepLevel || !levels.includes(currentLevel)) currentLevel = '';

  // V-1: the label is the level a launch with 思考等级 = 默认 would really use, not the selected one.
  const defaultLevel = defaultThinkingLevel();
  const defaultLabel = `默认${defaultLevel ? ` · ${escapeHtml(defaultLevel)}` : ''}`;
  wrap.innerHTML = [`<button type="button" class="level-pill" role="radio" data-level="" aria-checked="${currentLevel === ''}">${defaultLabel}</button>`]
    .concat(levels.map((level) =>
      `<button type="button" class="level-pill" role="radio" data-level="${escapeHtml(level)}" aria-checked="${currentLevel === level}">${escapeHtml(level)}</button>`))
    .join('');
  updatePillTabIndex();
}

function selectLevel(level) {
  currentLevel = level;
  for (const pill of $$('#thinkingPills [data-level]')) {
    pill.setAttribute('aria-checked', String(pill.dataset.level === level));
  }
  updatePillTabIndex();
}

function updatePillTabIndex() {
  for (const pill of $$('#thinkingPills [data-level]')) {
    pill.tabIndex = pill.getAttribute('aria-checked') === 'true' ? 0 : -1;
  }
}

function onPillsKeydown(ev) {
  const keys = ['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown', 'Home', 'End'];
  if (!keys.includes(ev.key)) return;
  const pills = $$('#thinkingPills [data-level]');
  if (!pills.length) return;
  ev.preventDefault();
  const current = Math.max(0, pills.findIndex((pill) => pill.getAttribute('aria-checked') === 'true'));
  let next = current;
  if (ev.key === 'ArrowLeft' || ev.key === 'ArrowUp') next = Math.max(0, current - 1);
  else if (ev.key === 'ArrowRight' || ev.key === 'ArrowDown') next = Math.min(pills.length - 1, current + 1);
  else if (ev.key === 'Home') next = 0;
  else if (ev.key === 'End') next = pills.length - 1;
  const target = pills[next];
  if (!target) return;
  selectLevel(target.dataset.level);
  target.focus();
  schedulePreview();
}

function updateDefaultPillLabel() {
  const pill = $('#thinkingPills [data-level=""]');
  if (!pill) return;
  pill.textContent = `默认${defaultThinkingLevel() ? ` · ${defaultThinkingLevel()}` : ''}`;
}

/** The model a launch with 模型 = Profile 默认 really runs (a disabled default is substituted). */
function defaultModelEntry(models) {
  const p = currentProfile();
  const def = p.default_model || engineDefaultModel(p.engine || '');
  const entry = def ? models.find((m) => m.id === def) : null;
  if (entry && entry.enabled !== false) return entry;
  return models.find((m) => m.enabled !== false) || null;
}

/**
 * V-1: the level a launch with 思考等级 = 默认 would use for the current model choice — the profile
 * default when that model supports it, else the model's default, else the middle level.
 */
function defaultThinkingLevel() {
  const p = currentProfile();
  const models = engineModels(p.engine || '');
  const selectedId = $('#modelSelect').value;
  const entry = selectedId ? models.find((m) => m.id === selectedId) : defaultModelEntry(models);
  if (!entry) return '';
  const levels = (entry.thinking_levels || []).filter(Boolean);
  const profileLevel = p.default_thinking_level || '';
  if (profileLevel && levels.includes(profileLevel)) return profileLevel;
  const modelDefault = entry.default_thinking_level || '';
  if (modelDefault && levels.includes(modelDefault)) return modelDefault;
  return levels.length ? levels[Math.floor(levels.length / 2)] : '';
}

// ----------------------------------------------------------------- preview
function schedulePreview() {
  clearTimeout(previewTimer);
  previewTimer = setTimeout(runPreview, PREVIEW_DEBOUNCE_MS);
}

async function runPreview() {
  const profileId = $('#profileSelect').value;
  const seq = ++previewSeq;
  if (!profileId) {
    preview = { status: 'idle', data: null, notice: '' };
    renderPreview();
    syncLaunchButton();
    return;
  }
  const reviewerOptPreview = sessionReviewerOptIn();
  const body = {
    profile_id: profileId,
    model: $('#modelSelect').value || null,
    thinking_level: currentLevel || null,
    cwd: $('#cwdInput').value.trim() || null,
    env: ($('#envInput')?.value || '').trim() || null,
    approval_mode: sessionApprovalOverride(),
    ...(reviewerOptPreview ? { approval_reviewer: reviewerOptPreview } : {}),
  };
  try {
    try {
      body.extra_args = sessionExtraArgs();
      Object.assign(body, sessionMcpConfig());
    } catch (err) {
      preview = { status: 'error', data: { error: err.message }, notice: '' };
      renderPreview();
      syncLaunchButton();
      return;
    }
    const data = await hubApi.launchPreview(body);
    if (seq !== previewSeq) return;
    if (data && data.ok === false) preview = { status: 'error', data, notice: '' };
    // A fresh answer supersedes whatever refusal the last attempt produced.
    else if (data && data.ok === true) preview = { status: 'ok', data, notice: '' };
    else preview = { status: 'failed', data: null, notice: '' };
  } catch {
    // The hub may not have /api/launch-preview yet; hide the line but keep launching.
    if (seq !== previewSeq) return;
    preview = { status: 'failed', data: null, notice: '' };
  }
  updateDefaultPillLabel();
  renderPreview();
  syncLaunchButton();
}

function quoteArg(value) {
  const text = String(value ?? '');
  return /[\s"']/.test(text) ? `"${text.replace(/"/g, '\\"')}"` : text;
}

const APPROVAL_MODE_LABELS = { auto: '自动审批', ask: '高风险需审批', bypass: '绕过审批' };

function renderPreview() {
  const box = $('#runPreview');
  if (!box) return;
  const notice = preview.notice
    ? `<div class="preview-error preview-capacity">${icon('alert', 'icon-xs')}<span>${escapeHtml(preview.notice)}</span></div>`
    : '';
  if (preview.status === 'failed' || preview.status === 'idle') {
    box.hidden = !notice;
    box.innerHTML = notice;
    return;
  }
  box.hidden = false;
  if (preview.status === 'error') {
    box.innerHTML = `<div class="preview-error">${escapeHtml(preview.data?.error || '无法预览启动参数')}</div>${notice}`;
    return;
  }
  const d = preview.data || {};
  const bits = [];
  if (d.model) bits.push(escapeHtml(d.model));
  if (d.thinking_level) bits.push(`思考 ${escapeHtml(d.thinking_level)}`);
  if (d.approval_mode) bits.push(`${APPROVAL_MODE_LABELS[d.approval_mode] || escapeHtml(d.approval_mode)} · ${d.approval_source === 'session' ? '本次会话' : 'Profile'}`);
  const head = bits.length ? `将运行：${bits.join(' · ')}` : '将运行：该 Profile 不使用模型与思考等级';
  const notes = (Array.isArray(d.notes) ? d.notes : [])
    .map((note) => `<div class="preview-note">${escapeHtml(note)}</div>`).join('');
  const added = Object.keys(d.mcp_servers || {});
  const disabled = d.disabled_mcp_servers || [];
  const mcpSummary = added.length || disabled.length || d.strict_mcp_config
    ? `<div class="preview-note">MCP · ${d.strict_mcp_config ? '仅加载本次指定集合' : '保留其他配置来源'} · 新增：${escapeHtml(added.join('、') || '无')} · 禁用：${escapeHtml(disabled.join('、') || '无')}</div>`
    : '';
  const reviewerNote = d.approval_reviewer?.enabled
    ? `<div class="preview-note">审批代理 · 本次会话已开启，仅对可唯一确定「批准一次」的弹窗生效</div>`
    : '';
  const args = Array.isArray(d.args) ? d.args : [];
  const commandLine = [d.command || '', ...args].map(quoteArg).join(' ').trim();
  const env = Object.entries(d.env || {}).map(([key, value]) => `${key}=${value}`).join('\n');
  // The hub says how loaded the engine is; the note itself follows the task box (syncCapacityNote).
  const capacity = d.concurrency && typeof d.concurrency === 'object' ? d.concurrency : null;
  const capacityNote = capacity
    ? `<div class="preview-note preview-capacity" ${capacityHintText(capacity) ? '' : 'hidden'}>${icon('alert', 'icon-xs')}<span class="pn-text">${escapeHtml(capacityHintText(capacity))}</span></div>`
    : '';
  box.innerHTML = `
    <div class="preview-head">${head}</div>
    ${notes}
    ${mcpSummary}
    ${reviewerNote}
    ${capacityNote}
    <details class="run-command">
      <summary>完整命令</summary>
      <pre class="run-pre">${escapeHtml(commandLine)}</pre>
      ${env ? `<pre class="run-pre run-env">${escapeHtml(env)}</pre>` : ''}
      ${d.cwd ? `<div class="run-cwd">工作目录：<code>${escapeHtml(d.cwd)}</code></div>` : ''}
    </details>
    ${notice}`;
}

/**
 * The "it will be refused" line. Only worth saying when there is a task to submit: a task-less launch
 * never enters admission (`has_work=False`), so it opens an empty interactive terminal even when
 * every slot is taken — nothing queues there, and only the message that opens a turn is checked.
 */
function capacityHintText(capacity) {
  if (!capacity || capacity.at_capacity !== true) return '';
  if (!($('#taskInput')?.value || '').trim()) return '';
  const facts = capacityFactsText(capacity);
  const base = '当前引擎/分组并发已满，带任务的控制台启动将被拒绝；可清空任务先打开空交互终端（发消息时再校验并发），或等已有轮次完成';
  return facts ? `${base}（${facts}）` : base;
}

/** Task text changed: the preview payload did not, so only the capacity note is re-read. */
function syncCapacityNote() {
  const box = $('#runPreview');
  if (!box || box.hidden) return;
  const note = box.querySelector('.preview-capacity');
  if (!note || !note.querySelector('.pn-text')) return;
  const text = capacityHintText(preview.data?.concurrency);
  note.hidden = !text;
  note.querySelector('.pn-text').textContent = text;
}

function syncLaunchButton() {
  const btn = $('#launchBtn');
  if (!btn) return;
  const hasProfile = !!$('#profileSelect').value;
  const connected = state.hubConnected !== false;
  const blocked = preview.status === 'error';
  btn.disabled = !hasProfile || !connected || blocked;
  btn.title = !connected
    ? '与 Hub 的连接已断开，正在重试…'
    : blocked ? '启动参数有误，见上方提示' : '启动 Sub-Agent（Ctrl + Enter）';
}

// ------------------------------------------------------------------ launch
function resetMcpConfig() {
  $('#mcpServersInput').value = '';
  $('#disabledMcpInput').value = '';
  $('#strictMcpInput').checked = false;
  $('#mcpConfigField').open = false;
}

function sessionMcpConfig() {
  if ($('#mcpConfigField').hidden) return {};
  const parse = (id, fallback, label) => {
    const raw = $(id).value.trim();
    try { return raw ? JSON.parse(raw) : fallback; }
    catch { throw new Error(`${label}必须是有效 JSON`); }
  };
  const p = currentProfile();
  // Mirrors session_mcp_config.validate_mcp_engine: Doubao's servers run in the Hub's own pool.
  const bridged = p.engine === 'doubao' && (p.kind || 'tui') === 'tui';
  const servers = parse('#mcpServersInput', {}, '新增 MCP 服务器');
  const disabled = $('#disabledMcpField').hidden ? [] : parse('#disabledMcpInput', [], '禁用 MCP 服务器');
  const object = (v) => v !== null && typeof v === 'object' && !Array.isArray(v);
  const string = (v) => typeof v === 'string' && !v.includes('\u0000');
  const shells = new Set(['cmd', 'cmd.exe', 'powershell', 'powershell.exe', 'pwsh', 'pwsh.exe',
    'bash', 'bash.exe', 'sh', 'sh.exe', 'wsl', 'wsl.exe']);
  const base = (v) => v.replace(/\\/g, '/').split('/').pop().toLowerCase();
  const bareShell = (command) => shells.has(base(String(command).trim().split(/\s+/)[0] || ''));
  if (!object(servers)) throw new Error('新增 MCP 服务器必须是 JSON 对象');
  for (const [name, spec] of Object.entries(servers)) {
    if (!/^[A-Za-z0-9_-]+$/.test(name) || !object(spec)) throw new Error('MCP 名称只能含英文字母、数字、下划线、连字符；配置必须是对象');
    const http = Object.hasOwn(spec, 'url');
    if (http === Object.hasOwn(spec, 'command')) throw new Error(`MCP ${name} 必须且只能提供 url 或 command`);
    const allowed = http ? ['url', 'headers'] : ['command', 'args', 'env'];
    for (const [key, value] of Object.entries(spec)) {
      if (!allowed.includes(key)) throw new Error(`MCP ${name} 不支持字段 ${key}`);
      if (['url', 'command'].includes(key) && (!string(value) || !value.trim())) throw new Error(`MCP ${name}.${key} 必须是非空字符串`);
      if (key === 'url' && !/^https?:\/\/[^/\s]+/i.test(value)) throw new Error(`MCP ${name}.url 必须是 HTTP(S) URL`);
      if (key === 'args' && (!Array.isArray(value) || !value.every(string))) throw new Error(`MCP ${name}.args 必须是字符串数组`);
      if (['headers', 'env'].includes(key) && (!object(value) || !Object.entries(value).every(([k, v]) => string(k) && k.trim() && string(v)))) throw new Error(`MCP ${name}.${key} 必须是字符串键值对象`);
    }
    if (bridged && !http && bareShell(spec.command)) throw new Error(`豆包桥接会话不能把 shell 解释器注册为 MCP ${name} 的 command`);
  }
  if (!Array.isArray(disabled) || !disabled.every((v) => string(v) && v.trim() && v === v.trim())) throw new Error('禁用 MCP 服务器必须是非空名称的 JSON 字符串数组');
  if (disabled.some((name) => Object.hasOwn(servers, name))) throw new Error('同一 MCP 不能同时新增和禁用');
  return { mcp_servers: servers, disabled_mcp_servers: disabled, strict_mcp_config: !$('#strictMcpField').hidden && $('#strictMcpInput').checked };
}

function sessionExtraArgs() {
  if ($('#extraArgsField').hidden) return [];
  const text = $('#extraArgsInput').value.trim();
  if (!text) return [];
  let args;
  try {
    args = JSON.parse(text);
  } catch {
    throw new Error('本次启动参数必须是 JSON 字符串数组，例如 ["--flag", "value"]');
  }
  if (!Array.isArray(args) || args.some((arg) => typeof arg !== 'string' || arg.includes('\u0000'))) {
    throw new Error('本次启动参数必须是字符串数组，且不能包含 NUL 字符');
  }
  return args;
}

/** D13: null inherits (auto by default, bypass if the profile says so); else auto / ask / bypass. */
function sessionApprovalOverride() {
  const value = $('#approvalField').hidden ? '' : $('#approvalSelect').value;
  return value === '' ? null : value;
}

async function loadReviewerInfo() {
  try {
    reviewerInfo = await hubApi.getApprovalReviewerConfig();
  } catch {
    reviewerInfo = null;
  }
  applyReviewerDefault();
  renderReviewerField();
  schedulePreview();
}

/**
 * Mirrors session_manager.resolve_launch: without an explicit value the hub opts a new session in
 * only when the reviewer is on, its default switch is on, and this TUI engine is permitted.
 */
function shouldDefaultOptIn(profile) {
  const p = profile || {};
  const config = reviewerInfo?.config;
  return (p.kind || 'tui') === 'tui'
    && REVIEWER_ENGINES.has(p.engine || '')
    && config?.enabled === true
    && config?.default_enabled === true
    && config?.engines?.[p.engine] === true;
}

/** Re-applies the global default unless the person changed the box for this form. */
function applyReviewerDefault(profile) {
  if (reviewerOptInTouched) return;
  $('#reviewerOptIn').checked = shouldDefaultOptIn(profile || currentProfile());
}

function renderReviewerField() {
  const p = currentProfile();
  const engine = p.engine || '';
  const tui = (p.kind || 'tui') === 'tui';
  const supported = tui && REVIEWER_ENGINES.has(engine);
  $('#reviewerField').hidden = !supported;
  if (!supported) {
    $('#reviewerOptIn').checked = false;
    syncReviewerDetails();
    return;
  }
  const config = reviewerInfo?.config || {};
  const secret = reviewerInfo?.secret_status || {};
  const reasons = [];
  const mode = sessionApprovalOverride();
  if (mode === 'bypass' || (mode === null && p.bypass_approvals === true)) {
    reasons.push('当前为绕过审批模式');
  } else if (mode !== 'ask' && ['claude', 'codex'].includes(engine)) {
    $('#reviewerHint').textContent = '当前为原生自动审批（native_auto），升级请求交回主 Agent。请选择 ask 以使用 Hub 审批代理。';
    syncReviewerDetails();
    return;
  }
  if (!reviewerInfo) reasons.push('审批代理配置尚未加载');
  else {
    if (!config.enabled) reasons.push('全局审批代理未开启');
    if (config.engines?.[engine] !== true) reasons.push(`引擎 ${engine.toUpperCase()} 未获许可`);
    if (secret.active_key_source === 'none') reasons.push('缺少 API Key');
    if (!secret.env_key_set && secret.saved_key_unreadable) reasons.push('已保存密钥无法解密');
    if (!secret.env_key_set && secret.saved_key_endpoint_mismatch) reasons.push('已保存密钥与端点不匹配');
  }
  $('#reviewerHint').textContent = reasons.length
    ? `当前不会生效：${reasons.join('；')}。可在「Profile 与模型 → 审批代理」中检查。`
    : shouldDefaultOptIn(p)
      ? '已按全局设置默认开启；取消勾选可仅对本次会话关闭。'
      : '当前全局与引擎均已开启、凭据可用；勾选后本会话的「批准一次」请求交给 Hub 模型审批。';
  syncReviewerDetails();
}

function syncReviewerDetails() {
  const checked = !$('#reviewerField').hidden && $('#reviewerOptIn').checked;
  $('#reviewerNotesField').hidden = !checked;
  $('#reviewerMaxField').hidden = !checked;
}

/** The create-session opt-in value; null means "do not send the key at all". */
function sessionReviewerOptIn() {
  if ($('#reviewerField').hidden) return null;
  if (!$('#reviewerOptIn').checked) {
    // A default-on Hub opts new sessions in by itself: say so explicitly, or the omitted field
    // would turn the reviewer back on for the very session the person just switched off.
    return shouldDefaultOptIn(currentProfile()) ? { enabled: false } : null;
  }
  const notes = $('#reviewerNotes').value.trim();
  const rawMax = $('#reviewerMax').value.trim();
  const max = rawMax === '' ? null : Number(rawMax);
  return {
    enabled: true,
    ...(notes ? { notes } : {}),
    ...(Number.isFinite(max) ? { max_auto_approvals: max } : {}),
  };
}

async function launchSession() {
  const btn = $('#launchBtn');
  if (btn.disabled) return;
  const profileId = $('#profileSelect').value;
  if (!profileId) {
    const select = $('#profileSelect');
    fieldError(select, '请先在「Profile 与模型」中启用至少一个 Profile');
    select.focus();
    return;
  }
  fieldError($('#profileSelect'), null);
  const p = state.profiles[profileId] || {};
  const task = $('#taskInput').value.trim();
  const cwd = $('#cwdInput').value.trim();
  const env = ($('#envInput')?.value || '').trim();
  const reviewerOpt = sessionReviewerOptIn();
  setBusy(btn, true);
  try {
    const data = await hubApi.createSession({
      profile_id: profileId,
      model: $('#modelSelect').value || null,
      thinking_level: currentLevel || null,
      task: task || null,
      cwd: cwd || null,
      env: env || null,
      approval_mode: sessionApprovalOverride(),
      extra_args: sessionExtraArgs(),
      ...sessionMcpConfig(),
      ...(reviewerOpt ? { approval_reviewer: reviewerOpt } : {}),
    });
    const session = data.session;
    if (!session) throw new Error('服务端没有返回会话信息');
    $('#taskInput').value = '';
    $('#approvalSelect').value = '';
    reviewerOptInTouched = false;
    applyReviewerDefault(p);
    $('#reviewerNotes').value = '';
    $('#reviewerMax').value = '';
    renderReviewerField();
    $('#extraArgsInput').value = '';
    resetMcpConfig();
    schedulePreview();
    if (cwd) rememberCwd(cwd);
    upsertSession(session);
    setActiveSession(session.session_id);
    emit('sessions:refresh-request');
    const model = session.effective_model || preview.data?.model || '';
    const level = session.effective_thinking_level || preview.data?.thinking_level || '';
    const parts = [p.name || profileId, model, level].filter(Boolean);
    // The new row in the sidebar and the collapsing form are the confirmation; no floating message.
    announce(`已启动 ${parts.join(' · ')}`);
    // Collapse for this visit only: the saved collapsed/expanded preference is untouched (decision 10).
    applyCollapsed(true);
  } catch (err) {
    // A 409 is the capacity refusal: keep the prepared command visible and say exactly which limit
    // was full, instead of a message that disappears.
    if (err?.status === 409) {
      const text = errorText(err);
      preview = { ...preview, notice: text };
      renderPreview();
      announce(`启动被拒绝：${text}`);
      return;
    }
    banner({
      id: 'session-launch',
      tone: 'danger',
      message: `启动失败：${errorText(err)}`,
      action: { label: '重试', run: () => { void launchSession(); } },
    });
  } finally {
    setBusy(btn, false);
    syncLaunchButton();
  }
}

function rememberCwd(cwd) {
  const recent = [cwd, ...prefs.recentCwds.filter((c) => c !== cwd)].slice(0, MAX_RECENT_CWDS);
  savePrefs({ recentCwds: recent });
  renderCwdHistory();
}

function renderCwdPlaceholder() {
  $('#cwdInput').placeholder = state.defaultCwd ? `默认：${state.defaultCwd}` : '默认：Hub 当前目录';
}

function renderCwdHistory() {
  $('#cwdHistory').innerHTML = prefs.recentCwds
    .map((cwd) => `<option value="${escapeHtml(cwd)}"></option>`).join('');
}
