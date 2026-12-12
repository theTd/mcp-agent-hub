/**
 * Page 6 — `update`.
 *
 * Reads what the desktop bridge already publishes and never invents a capability: a source-mode hub
 * gets one honest sentence instead of a disabled button wall, a portable shell gets its own wording,
 * and every action comes out of `UpdateButtonDescriptor` (the same projection the toolbar uses).
 *
 * Preferences are written through `POST /api/hub/desktop-update/app-request`, which only *requests*:
 * the receipt comes back `completed` / `rejected` / `failed`, and the card says which.
 */
import type { JSX } from 'preact';
import { useEffect, useMemo, useRef, useState } from 'preact/hooks';

import { Card, FormError, Icon, Pill, ReadonlyRows, Switch, errorText, useFlash } from './SettingsWorkbench';
import { themePreferenceLabel } from '../theme';
import {
  UPDATE_PREFERENCE_LABELS,
  appModeDetail,
  appModeLabel,
  preferencesRequireRestart,
  sortedReceipts,
  type SettingsPageProps,
  type UpdateSnapshot,
  type UpdatePreferences,
} from './types';
import type { ThemePreference } from '../theme';

export interface UpdateAppPageData {
  update: UpdateSnapshot;
  theme: { preference: ThemePreference; resolved: string };
}

export interface UpdateAppPageProps extends SettingsPageProps<UpdateAppPageData> {
  /** Re-reads `GET /status` and hands the fresh snapshot back to the shell. */
  onRefreshUpdate: () => Promise<UpdateSnapshot | null>;
}

const PHASE_LABELS: Record<string, string> = {
  completed: '已完成',
  rejected: '被拒绝',
  failed: '失败',
};

/** How long a preferences save waits for the desktop app's own receipt before giving up. */
const RECEIPT_TIMEOUT_MS = 15000;

const ACTIVITY_LABELS: Record<string, string> = {
  idle: '空闲',
  checking: '正在检查',
  available: '有新版本',
  downloading: '正在下载',
  verifying: '正在校验',
  staged: '已下载待安装',
  applying: '正在安装',
  backoff: '检查退避中',
  failed: '上次失败',
  rolled_back: '已回滚',
  recovery_required: '需要修复',
  unsupported: '不支持',
};

function formatWhen(value: string | null | undefined): string {
  if (!value) return '—';
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return String(value);
  return `${date.toLocaleDateString('zh-CN')} ${date.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' })}`;
}

export function UpdateAppPage({
  data, loading, anchor, ports, bridge, onRefreshUpdate,
}: UpdateAppPageProps): JSX.Element {
  const status = data.update.status;
  const descriptor = data.update.descriptor;
  const app = status?.desktop_app ?? null;
  const supported = status?.supported === true;

  const savedPrefs = app?.update_preferences?.saved ?? null;
  const [confirmed, setConfirmed] = useState<UpdatePreferences>(() => (
    savedPrefs ?? { auto_update: true, auto_download: false, auto_apply_on_restart: false }
  ));
  const [preferences, setPreferences] = useState<UpdatePreferences>(() => (
    savedPrefs ?? { auto_update: true, auto_download: false, auto_apply_on_restart: false }
  ));
  const preferencesRef = useRef(preferences);
  preferencesRef.current = preferences;

  const [saving, setSaving] = useState(false);
  const [saved, flashSaved] = useFlash();
  const [running, setRunning] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [actionNote, setActionNote] = useState<string | null>(null);
  const [themeBusy, setThemeBusy] = useState(false);

  const noteTimer = useRef<number | null>(null);
  /** The confirmed preferences this page last seeded from; polling tick names change it. */
  const seededPrefs = useRef('');
  /** The `request_id` whose receipt is still outstanding, and the save awaiting it. */
  const [pendingId, setPendingId] = useState<string | null>(null);
  const pendingIdRef = useRef<string | null>(null);
  const settleRef = useRef<((ok: boolean) => void) | null>(null);

  const dirty = UPDATE_PREFERENCE_LABELS.some(({ key }) => preferences[key] !== confirmed[key]);
  const dirtyRef = useRef(dirty);
  dirtyRef.current = dirty;

  const saveRef = useRef<() => Promise<boolean>>(() => Promise.resolve(false));

  useEffect(() => {
    const block = app?.update_preferences;
    if (!block?.saved) return;
    const key = `${status?.bridge_id ?? ''}|${JSON.stringify(block.saved)}`;
    if (seededPrefs.current === key) return;
    // A polling `activity`/`checked_at` change must never overwrite a toggle the person flipped.
    if (dirtyRef.current || saving) return;
    seededPrefs.current = key;
    setConfirmed({ ...block.saved });
    setPreferences({ ...block.saved });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [app?.update_preferences, status?.bridge_id, saving]);

  useEffect(() => {
    bridge.setDirty(dirty);
  }, [bridge, dirty]);

  useEffect(() => {
    bridge.registerSave(() => saveRef.current());
    return () => bridge.registerSave(null);
  }, [bridge]);

  useEffect(() => () => {
    if (noteTimer.current !== null) clearTimeout(noteTimer.current);
    settleRef.current?.(false);
    settleRef.current = null;
  }, []);

  const flashNote = (message: string): void => {
    setActionNote(message);
    clearTimeout(noteTimer.current ?? undefined);
    noteTimer.current = setTimeout(() => setActionNote(null), 4000) as unknown as number;
  };

  const effectivePrefs = app?.update_preferences?.effective ?? null;
  const requiresRestart = preferencesRequireRestart(app?.update_preferences);

  const receipts = useMemo(() => sortedReceipts(app).slice(0, 5), [app]);
  const skipped = descriptor?.skippedVersions ?? [];

  const runAction = async (action: string, run: () => Promise<{ ok: boolean; message?: string }>): Promise<void> => {
    if (running) return;
    setRunning(action);
    setActionError(null);
    try {
      const result = await run();
      if (!result.ok) {
        setActionError(result.message ?? '操作被拒绝');
        return;
      }
      flashNote(result.message ?? '请求已提交');
      await onRefreshUpdate();
    } catch (failure) {
      setActionError(errorText(failure));
    } finally {
      setRunning(null);
    }
  };

  const primary = descriptor?.primary ?? null;
  const secondary = descriptor?.secondaryAvailable ?? null;

  /**
   * HTTP 202 only means "the request was queued". The desktop app answers with a receipt carrying
   * the same `request_id`; only that receipt (completed/rejected/failed) decides the outcome. A
   * receipt for a *different* request is not this save.
   */
  const savePreferences = async (): Promise<boolean> => {
    if (!app || saving) return false;
    const wanted = { ...preferencesRef.current };
    setSaving(true);
    setActionError(null);
    try {
      const ack = await ports.saveUpdatePreferences(wanted);
      const settled = new Promise<boolean>((resolve) => {
        settleRef.current = resolve;
      });
      pendingIdRef.current = ack.request_id;
      setPendingId(ack.request_id);
      // Nudge the snapshot once; the shell's own 2.5 s poll keeps the update page fresh as well.
      void onRefreshUpdate();
      return await settled;
    } catch (failure) {
      const message = errorText(failure);
      setActionError(message);
      bridge.fail(message);
      setSaving(false);
      return false;
    }
  };
  saveRef.current = savePreferences;

  // The receipt for the pending request — and only that request — settles the save.
  useEffect(() => {
    if (!pendingId) return;
    const receipt = (app?.receipts ?? []).find((entry) => entry.request_id === pendingId);
    if (!receipt) return;
    const settle = settleRef.current;
    settleRef.current = null;
    pendingIdRef.current = null;
    setPendingId(null);
    setSaving(false);
    if (receipt.phase === 'completed') {
      const settled = app?.update_preferences?.saved;
      if (settled) {
        seededPrefs.current = `${status?.bridge_id ?? ''}|${JSON.stringify(settled)}`;
        setConfirmed({ ...settled });
        setPreferences({ ...settled });
      }
      flashSaved();
      flashNote(`已保存更新偏好（${pendingId.slice(0, 8)}…）`);
      bridge.announce('更新偏好已保存');
      settle?.(true);
      return;
    }
    const label = PHASE_LABELS[receipt.phase] ?? receipt.phase;
    const code = receipt.error_code ? `（${receipt.error_code}）` : '';
    // The draft stays exactly as the person left it, so a retry is one click.
    const message = `桌面应用${label}了这次保存${code}；开关保持你改过的值，可以重试`;
    setActionError(message);
    bridge.fail(`更新偏好未保存：${label}`);
    settle?.(false);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [pendingId, app]);

  // While a receipt is outstanding, ask the Hub for the status on a short cadence — the shell's own
  // 2.5 s poll may be slower than the desktop app's answer, and the page must work without it.
  const refreshRef = useRef(onRefreshUpdate);
  refreshRef.current = onRefreshUpdate;
  useEffect(() => {
    if (!pendingId) return undefined;
    const timer = setInterval(() => { void refreshRef.current(); }, 1000);
    return () => clearInterval(timer);
  }, [pendingId]);

  useEffect(() => {
    if (!pendingId) return undefined;
    const timer = setTimeout(() => {
      if (pendingIdRef.current !== pendingId) return;
      const settle = settleRef.current;
      settleRef.current = null;
      pendingIdRef.current = null;
      setPendingId(null);
      setSaving(false);
      const message = '没有收到桌面应用的回执：保存可能仍在处理，稍后刷新状态再看';
      setActionError(message);
      bridge.fail(message);
      settle?.(false);
    }, RECEIPT_TIMEOUT_MS) as unknown as number;
    return () => clearTimeout(timer);
  }, [pendingId, bridge]);

  const changeTheme = async (preference: ThemePreference): Promise<void> => {
    if (themeBusy || preference === data.theme.preference) return;
    setThemeBusy(true);
    try {
      await ports.setThemePreference(preference);
    } catch (failure) {
      bridge.fail(`主题切换失败：${errorText(failure)}`);
    } finally {
      setThemeBusy(false);
    }
  };

  return (
    <>
      <header class="swb-page-head">
        <h2 class="swb-page-title">更新与外观</h2>
        <span class="swb-meta">
          {appModeLabel(status)}
          {status?.current_version ? ` · 当前 ${status.current_version}` : ''}
          {loading ? ' · 正在读取…' : ''}
        </span>
        <div class="swb-page-actions">
          {actionNote && <span class="swb-meta" role="status">{actionNote}</span>}
          <button
            type="button"
            class="btn btn-sm"
            data-action="refresh-update"
            disabled={loading}
            onClick={() => { void onRefreshUpdate(); }}
          >
            <Icon name="refresh" />
            刷新状态
          </button>
        </div>
      </header>

      <div class="swb-scroll">
        {anchor === 'update-preferences' && <span id="update-preferences" />}

        <Card title="版本" sub={appModeDetail(status)}>
          {!supported ? (
            <div class="swb-source-note">
              <Icon name="terminal" />
              <div>
                <p class="swb-source-title">源码运行：更新由 git 管理</p>
                <p class="field-help">
                  这个 Hub 不是桌面安装包启动的，没有可检查的发布通道。拉取新代码后重启
                  <code> python server.py</code> 即可；日志就在启动它的终端里。
                </p>
              </div>
            </div>
          ) : (
            <>
              <ReadonlyRows
                rows={[
                  ['当前版本', status?.current_version || '—'],
                  ['通道', appModeLabel(status)],
                  ['上次检查', formatWhen(status?.checked_at)],
                  ['活动', ACTIVITY_LABELS[String(status?.activity ?? '')] ?? (status?.activity || '—')],
                  ['可用版本', status?.available_version || '—'],
                  ['已下载', status?.staged_version || '—'],
                ]}
              />

              {descriptor && descriptor.progressPercent !== null && (
                <div class="swb-progress-row">
                  <span
                    class="swb-progress"
                    role="progressbar"
                    aria-valuenow={descriptor.progressPercent}
                    aria-valuemin={0}
                    aria-valuemax={100}
                  >
                    <span class="swb-progress-fill" style={{ width: `${descriptor.progressPercent}%` }} />
                  </span>
                  <span class="swb-progress-text">{descriptor.progressText}</span>
                </div>
              )}

              {descriptor?.detail && <p class="swb-inline-note">{descriptor.detail}</p>}

              {descriptor?.state === 'failed' || descriptor?.state === 'recovery_required' ? (
                <p class="field-error" role="alert">{descriptor.errorHint || '上次更新没有完成'}</p>
              ) : null}

              <div class="swb-row swb-row-wrap">
                <button
                  type="button"
                  class="btn btn-sm"
                  disabled={!descriptor?.canCheck || running !== null}
                  onClick={() => {
                    if (!descriptor?.canCheck) return;
                    void runAction('check', async () => {
                      const result = await ports.runUpdateAction('check', null);
                      return { ok: result.ok, message: result.ok ? '已开始检查更新' : undefined };
                    });
                  }}
                >
                  {running === 'check' ? <span class="spinner spinner-12" aria-hidden="true" /> : <Icon name="refresh" />}
                  {status?.activity === 'checking' ? '正在检查…' : '检查更新'}
                </button>

                {primary && (
                  <button
                    type="button"
                    class="btn btn-sm btn-primary"
                    data-action={`update-${primary.action}`}
                    disabled={!primary.enabled || running !== null}
                    onClick={() => {
                      void runAction(primary.action, async () => {
                        const result = await ports.runUpdateAction(primary.action, primary);
                        return { ok: result.ok, message: result.ok ? `已请求：${primary.label}` : result.message };
                      });
                    }}
                  >
                    {running === primary.action
                      ? <span class="spinner spinner-12" aria-hidden="true" />
                      : <Icon name={primary.action === 'apply' ? 'arrow-up-circle' : 'download'} />}
                    {primary.label}
                  </button>
                )}

                {secondary && (
                  <>
                    <button
                      type="button"
                      class="btn btn-sm"
                      disabled={!secondary.download.enabled || running !== null}
                      onClick={() => {
                        void runAction('download-secondary', async () => {
                          const result = await ports.runUpdateAction(secondary.download.action, secondary.download);
                          return { ok: result.ok, message: result.ok ? `已请求下载 ${secondary.version}` : result.message };
                        });
                      }}
                    >
                      <Icon name="download" />
                      下载 {secondary.version}
                    </button>
                    {secondary.skip && (
                      <button
                        type="button"
                        class="btn btn-sm btn-ghost"
                        disabled={!secondary.skip.enabled || running !== null}
                        onClick={() => {
                          void runAction('skip-secondary', async () => {
                            const result = await ports.runUpdateAction(secondary.skip.action, secondary.skip);
                            return {
                              ok: result.ok,
                              message: result.ok ? `已跳过 ${secondary.skip.version ?? secondary.version}` : result.message,
                            };
                          });
                        }}
                      >
                        跳过 {secondary.skip.version ?? secondary.version}
                      </button>
                    )}
                  </>
                )}

                {descriptor?.skip && (
                  <button
                    type="button"
                    class="btn btn-sm btn-ghost"
                    disabled={!descriptor.skip.enabled || running !== null}
                    onClick={() => {
                      void runAction('skip', async () => {
                        const result = await ports.runUpdateAction(descriptor.skip!.action, descriptor.skip);
                        return { ok: result.ok, message: result.ok ? `已跳过 ${descriptor.skip!.version ?? ''}` : result.message };
                      });
                    }}
                  >
                    跳过此版本
                  </button>
                )}
              </div>

              {skipped.length > 0 && (
                <div class="swb-row swb-row-wrap">
                  <span class="swb-meta">已跳过的版本</span>
                  {skipped.map((version) => (
                    <code class="swb-skipped" key={version}>{version}</code>
                  ))}
                  <span class="swb-spacer" />
                  <button
                    type="button"
                    class="btn btn-sm btn-ghost"
                    data-action="restore-skipped"
                    disabled={!descriptor?.canClear || running !== null}
                    onClick={() => {
                      void runAction('clear-skip', async () => {
                        const result = await ports.runUpdateAction('clear_skipped_versions', null);
                        return { ok: result.ok, message: result.ok ? '已恢复所有跳过的版本' : result.message };
                      });
                    }}
                  >
                    <Icon name="rotate-ccw" />
                    全部恢复
                  </button>
                </div>
              )}

              {actionError && (
                <p class="field-error" role="alert">{actionError}</p>
              )}
            </>
          )}
        </Card>

        {app && (
          <Card
            title="更新偏好"
            sub="这些开关保存在桌面应用里，不写进 Hub 配置；改动会立即请求，下次启动生效。"
          >
            {UPDATE_PREFERENCE_LABELS.map(({ key, label, help }) => (
              <div class="swb-row" key={key}>
                <Switch
                  checked={preferences[key]}
                  onChange={(next) => setPreferences((current) => ({ ...current, [key]: next }))}
                  label={label}
                />
                <span class="swb-spacer" />
                <span class="swb-meta">{help}</span>
              </div>
            ))}

            {requiresRestart && (
              <p class="swb-inline-note">
                已保存的偏好与生效值不一致：保存后需要重启桌面应用才会全部生效
                {effectivePrefs && savedPrefs && (
                  <>（当前生效：{UPDATE_PREFERENCE_LABELS
                    .filter(({ key }) => effectivePrefs[key])
                    .map(({ label }) => label)
                    .join('、') || '全部关闭'}）</>
                )}
                。
              </p>
            )}

            <div class="swb-row">
              <span class="swb-meta">
                {app.update_preferences?.saved
                  ? `已保存：${UPDATE_PREFERENCE_LABELS.filter(({ key }) => savedPrefs?.[key]).map(({ label }) => label).join('、') || '全部关闭'}`
                  : '尚未读取到已保存的偏好'}
              </span>
              <span class="swb-spacer" />
              <button
                type="button"
                class={saved ? 'btn btn-sm is-saved' : 'btn btn-sm btn-primary'}
                data-action="save-update-preferences"
                disabled={!dirty || saving}
                onClick={() => { void savePreferences(); }}
              >
                {saving ? (
                  <>
                    <span class="spinner spinner-12" aria-hidden="true" />
                    正在保存…
                  </>
                ) : saved ? (
                  <>
                    已保存
                    <Icon name="check" className="icon-xs" />
                  </>
                ) : '保存偏好'}
              </button>
            </div>
          </Card>
        )}

        <Card title="日志">
          {app?.can_open_logs ? (
            <div class="swb-row">
              <span class="swb-meta">更新与启动日志由桌面应用写入本地目录。</span>
              <span class="swb-spacer" />
              <button
                type="button"
                class="btn btn-sm"
                data-action="open-logs"
                disabled={running !== null}
                onClick={() => {
                  void runAction('open-logs', async () => {
                    const result = await ports.openLogDir();
                    return { ok: result.ok, message: result.ok ? '已打开日志目录' : result.message };
                  });
                }}
              >
                <Icon name="folder" />
                打开日志目录
              </button>
            </div>
          ) : (
            <p class="field-help">
              {supported
                ? '当前外壳没有提供日志目录入口。'
                : '源码运行：日志输出在启动终端中查看（python server.py 的那个窗口）。'}
            </p>
          )}
        </Card>

        {receipts.length > 0 && (
          <Card title="最近动作" sub="桌面应用对每次请求的回执，最新的在最上面。">
            <div class="swb-receipts">
              {receipts.map((receipt) => (
                <div class="swb-receipt" key={`${receipt.request_id}-${receipt.at}`}>
                  <span class="swb-receipt-action">{receipt.action === 'open_logs' ? '打开日志' : '保存偏好'}</span>
                  <span class={`swb-receipt-phase is-${receipt.phase}`}>
                    {PHASE_LABELS[receipt.phase] ?? receipt.phase}
                  </span>
                  <span class="swb-meta">{formatWhen(receipt.at)}</span>
                  <span class="swb-spacer" />
                  <code class="swb-meta">{receipt.request_id.slice(0, 8)}…</code>
                  {receipt.error_code && <span class="field-error">{receipt.error_code}</span>}
                </div>
              ))}
            </div>
          </Card>
        )}

        <Card title="外观" sub="主题跟随这台机器保存，切换立即生效，不影响未保存的其他设置。">
          <div class="swb-row">
            <div class="segmented swb-seg" role="group" aria-label="外观主题">
              {(['dark', 'light', 'system'] as ThemePreference[]).map((preference) => (
                <button
                  type="button"
                  key={preference}
                  aria-pressed={data.theme.preference === preference}
                  disabled={themeBusy}
                  onClick={() => { void changeTheme(preference); }}
                >
                  {themePreferenceLabel(preference)}
                </button>
              ))}
            </div>
            <span class="swb-spacer" />
            <span class="swb-meta">
              当前渲染：{data.theme.resolved === 'light' ? '浅色' : '深色'}
            </span>
          </div>
          <p class="field-help">
            两套主题都按 WCAG AA 校验正文对比度；「跟随系统」会随操作系统切换。
          </p>
        </Card>

        <Card title="外壳信息" sub="只读：来自 GET /api/hub/desktop-update/status。">
          <ReadonlyRows
            rows={[
              ['mode', app?.mode ?? '—'],
              ['shell_version', app?.shell_version || '—'],
              ['bridge_id', app?.bridge_id || '—'],
              ['schema_version', app ? String(app.schema_version) : '—'],
            ]}
          />
        </Card>

        {!app && supported && (
          <p class="swb-inline-note">
            <Pill tone="warn">桌面桥未连接</Pill>
            {' '}这次请求没有带上 `desktop_app` 块：可能出现版本不匹配，或页面不在桌面外壳里。
          </p>
        )}
      </div>

      {actionError && !supported && <FormError message={actionError} />}
    </>
  );
}
