// Maps hub status / activity strings to the console's Simplified Chinese copy (spec F2).
// Shared by the legacy archive dialog and its session metadata.

export const STATUS_LABELS = {
  starting: '启动中',
  running: '运行中',
  waiting_parent: '等待主 Agent',
  escalated: '审批升级',
  // Concurrency spec: the session is admitted but the engine (or its channel) has no free slot yet.
  queued: '排队中',
  completed: '已完成',
  exited: '已退出',
  terminated: '已终止',
  // Archive spec §7: end reasons the archive list and the record modal show.
  crashed: '异常退出',
  interrupted: '已中断',
  resumed: '已恢复',
  // How a v1 turn ends when it does not complete.
  failed: '失败',
  cancelled: '已取消',
};

/** Archive end-reason label: 已退出 / 异常退出 / 已终止 / 已中断. */
export function endReasonLabel(reason) {
  return STATUS_LABELS[reason] || (reason ? String(reason) : '');
}

export function statusLabel(status, pendingInteraction) {
  if (pendingInteraction?.waiting_on === 'reviewer') return '审批代理评审中';
  return STATUS_LABELS[status] || (status ? String(status) : '未知');
}
