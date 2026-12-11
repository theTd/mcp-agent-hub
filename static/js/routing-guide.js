// "路由总则" tab: edit the global routing instructions and preview what the parent agent receives.
import { hubApi } from './hub-api.js';
import { state, on, reloadProfiles } from './console-state.js';
import { $, banner, copyText, fieldError, morph, setBusy } from './ui-kit.js';

let dirty = false;

export function initRoutingGuide() {
  $('#routingInput').addEventListener('input', () => setDirty(true));
  $('#subagentIdleTimeout').addEventListener('input', () => setDirty(true));
  $('#btnSaveRouting').addEventListener('click', saveRoutingGuide);
  $('#btnCopyRoutingPreview').addEventListener('click', (ev) =>
    copyText($('#routingPreview').textContent, ev.currentTarget, '已复制路由指南'));
  on('profiles:changed', refreshRoutingGuide);
}

export function refreshRoutingGuide() {
  if (!dirty) {
    $('#routingInput').value = state.globalRoutingInstructions;
    $('#subagentIdleTimeout').value = state.subagentIdleTimeoutMinutes;
  }
  $('#routingPreview').textContent = state.routingGuideMarkdown || '（暂无内容）';
}

export async function saveRoutingGuide() {
  const input = $('#subagentIdleTimeout');
  const timeout = Number(input.value);
  if (!input.value.trim() || !Number.isSafeInteger(timeout) || timeout < 0) {
    fieldError(input, '自动关闭时间必须是非负整数（分钟，0 表示禁用）');
    input.focus();
    return;
  }
  fieldError(input, null);
  const btn = $('#btnSaveRouting');
  setBusy(btn, true);
  try {
    await hubApi.saveRoutingGuide($('#routingInput').value, timeout);
    setDirty(false);
    await reloadProfiles(false);
    morph(btn, { state: 'success', text: '已保存 ✓', timeoutMs: 1_600 });
  } catch (err) {
    banner({ id: 'routing-save', tone: 'danger', message: `保存失败：${err.message}` });
  } finally {
    setBusy(btn, false);
  }
}

export function isRoutingDirty() {
  return dirty;
}

export function discardRoutingChanges() {
  setDirty(false);
  refreshRoutingGuide();
}

function setDirty(value) {
  dirty = value;
  $('#routingDirty').hidden = !value;
}
