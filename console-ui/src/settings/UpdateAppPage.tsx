/**
 * Page 6 — `update`.
 *
 * Shows what the desktop shell publishes and nothing else: a browser and the installed edition get
 * one honest sentence instead of a disabled button wall, and every action comes out of
 * `UpdateButtonDescriptor` (the same projection the toolbar uses).
 *
 * Every request is answered with 202, which only means "accepted". The receipt with the same id says
 * what became of it, and only then does this page.
 */
import type { JSX } from 'preact';
import { useEffect, useMemo, useRef, useState } from 'preact/hooks';

import { Card, Icon, ReadonlyRows, Switch, errorText, useFlash } from './SettingsWorkbench';
import { themePreferenceLabel } from '../theme';
import { errorHintText, requestStarted } from '../update-state';
import {
  UPDATE_PREFERENCE_LABELS,
  appErrorText,
  appModeLabel,
  preferencesRequireRestart,
  sortedReceipts,
  type SettingsPageProps,
  type SettingsUpdateStatus,
  type UpdateActionResult,
  type UpdateSnapshot,
  type UpdatePreferences,
} from './types';
import type { ThemePreference } from '../theme';
import type { UpdateControl } from '../update-state';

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
  cancelled: '已取消',
  rejected: '被拒绝',
  failed: '失败',
};

/** How long a request waits for any sign of the desktop app before the page stops claiming anything. */
const RECEIPT_TIMEOUT_MS = 15_000;
const RECEIPT_POLL_MS = 1_000;
const NO_RECEIPT = '没有收到桌面应用的回执：操作可能仍在处理，请稍后刷新状态';

interface Receipt { request_id: string; phase: string; error_code?: string | null }

function receiptOf(status: SettingsUpdateStatus | null, id: string): Receipt | undefined {
  return [...(status?.desktop_app?.receipts ?? []), ...(status?.console_results ?? [])]
    .find((entry: Receipt) => entry.request_id === id && entry.phase !== 'started');
}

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
  const alive = useRef(true);
  /** Two clicks can land before the page has drawn the first one. */
  const inFlight = useRef(false);
  const savingRef = useRef(false);
  const statusRef = useRef(status);
  statusRef.current = status;
  const refreshRef = useRef(onRefreshUpdate);
  refreshRef.current = onRefreshUpdate;
  /** The confirmed preferences this page last seeded from; polling tick names change it. */
  const seededPrefs = useRef('');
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
    alive.current = false;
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

  /**
   * The receipt of one request, or `null` when the desktop app stays silent. Once it says that it
   * began, a system dialog may take as long as the person does; a hidden page neither asks nor counts.
   */
  const awaitReceipt = async (id: string): Promise<Receipt | null> => {
    let began = false;
    for (let quiet = 0; alive.current && quiet < RECEIPT_TIMEOUT_MS;) {
      if (!document.hidden) {
        statusRef.current = (await refreshRef.current())?.status ?? statusRef.current;
        const receipt = receiptOf(statusRef.current, id);
        if (receipt) return receipt;
        began = requestStarted(statusRef.current, id) || (began && statusRef.current?.busy === true);
        quiet = began ? 0 : quiet + RECEIPT_POLL_MS;
      }
      await new Promise((resolve) => { setTimeout(resolve, RECEIPT_POLL_MS); });
    }
    return null;
  };

  const runAction = async (
    action: string, run: () => Promise<UpdateActionResult>, done: string, waiting = '请求已提交，等待桌面应用处理…',
  ): Promise<void> => {
    if (inFlight.current) return;
    inFlight.current = true;
    setRunning(action);
    setActionError(null);
    clearTimeout(noteTimer.current ?? undefined);
    setActionNote(null);
    try {
      const result = await run();
      if (!result.ok || !result.requestId) {
        setActionError(result.message ?? '操作被拒绝，请刷新状态后重试');
        return;
      }
      setActionNote(waiting);
      const receipt = await awaitReceipt(result.requestId);
      if (!alive.current) return;
      setActionNote(null);
      if (!receipt) setActionError(NO_RECEIPT);
      else if (receipt.phase === 'completed') flashNote(done);
      else if (receipt.phase === 'cancelled') flashNote('已取消，没有任何改动');
      else setActionError(action === 'open-logs' ? appErrorText(receipt.error_code) || '日志目录没有打开' : errorHintText(receipt.error_code));
    } catch (failure) {
      setActionError(errorText(failure));
    } finally {
      inFlight.current = false;
      setRunning(null);
    }
  };

  const runUpdate = (key: string, control: UpdateControl, done: string, waiting?: string): void => {
    void runAction(key, () => ports.runUpdateAction(control.action, control), done, waiting);
  };

  const primary = descriptor?.primary ?? null;
  const secondary = descriptor?.secondaryAvailable ?? null;

  const savePreferences = async (): Promise<boolean> => {
    if (!app || savingRef.current) return false;
    savingRef.current = true;
    setSaving(true);
    setActionError(null);
    try {
      const { request_id: id } = await ports.saveUpdatePreferences({ ...preferencesRef.current });
      const receipt = await awaitReceipt(id);
      if (!alive.current) return false;
      if (receipt?.phase !== 'completed') {
        // The draft stays exactly as the person left it, so a retry is one click.
        const why = receipt
          ? `桌面应用没有保存${receipt.error_code ? `（${appErrorText(receipt.error_code)}）` : ''}；开关保持你改过的值，可以重试`
          : NO_RECEIPT;
        setActionError(why);
        bridge.fail(why);
        return false;
      }
      const block = statusRef.current?.desktop_app?.update_preferences;
      if (block) {
        seededPrefs.current = `${statusRef.current?.bridge_id ?? ''}|${JSON.stringify(block.saved)}`;
        setConfirmed({ ...block.saved });
        setPreferences({ ...block.saved });
      }
      flashSaved();
      flashNote('已保存更新偏好');
      bridge.announce('更新偏好已保存');
      return true;
    } catch (failure) {
      const message = errorText(failure);
      setActionError(message);
      bridge.fail(message);
      return false;
    } finally {
      savingRef.current = false;
      setSaving(false);
    }
  };
  saveRef.current = savePreferences;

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
          {app ? appModeLabel(app) : '外观设置可用'}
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

        {actionError && <p class="field-error" role="alert">{actionError}</p>}

        <Card title="版本">
          {!supported ? (
            <div class="swb-source-note">
              <Icon name="info" />
              <div>
                <p class="swb-source-title">
                  {app ? '安装版不支持应用内更新' : data.update.answered ? '当前页面不在桌面应用里' : '还没有读到更新状态'}
                </p>
                <p class="field-help">
                  {app ? '只有便携版可以在这里检查和安装更新。'
                    : data.update.answered ? '检查更新、更新偏好和日志目录只在桌面应用自己的窗口里可用。'
                      : '桌面应用还没有答复，可以稍后刷新状态。'}
                </p>
              </div>
            </div>
          ) : (
            <>
              <ReadonlyRows
                rows={[
                  ['当前版本', status?.current_version || '—'],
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
                  data-action="update-check"
                  disabled={!descriptor?.canCheck || running !== null}
                  onClick={() => {
                    void runAction('check', () => ports.runUpdateAction('check', null), '检查完成');
                  }}
                >
                  {running === 'check' ? <span class="spinner spinner-12" aria-hidden="true" /> : <Icon name="refresh" />}
                  {status?.activity === 'checking' ? '正在检查…' : '检查更新'}
                </button>

                {primary && primary.action !== 'check' && (
                  <button
                    type="button"
                    class="btn btn-sm btn-primary"
                    data-action={`update-${primary.action}`}
                    disabled={!primary.enabled || running !== null}
                    onClick={() => {
                      runUpdate(primary.action, primary, primary.action === 'apply' ? '正在重启应用' : '下载完成',
                        primary.action === 'apply' ? '请在系统窗口中确认升级' : undefined);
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
                      onClick={() => runUpdate('download-secondary', secondary.download, `已下载 ${secondary.version}`)}
                    >
                      <Icon name="download" />
                      下载 {secondary.version}
                    </button>
                    {secondary.skip && (
                      <button
                        type="button"
                        class="btn btn-sm btn-ghost"
                        disabled={!secondary.skip.enabled || running !== null}
                        onClick={() => runUpdate('skip-secondary', secondary.skip,
                          `已跳过 ${secondary.skip.version ?? secondary.version}`)}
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
                    onClick={() => runUpdate('skip', descriptor.skip!, `已跳过 ${descriptor.skip!.version ?? ''}`)}
                  >
                    跳过此版本
                  </button>
                )}

                {(descriptor?.canChooseLocal || running === 'choose_local') && (
                  <button
                    type="button"
                    class="btn btn-sm"
                    data-action="update-choose-local"
                    disabled={running !== null}
                    onClick={() => {
                      void runAction('choose_local', () => ports.runUpdateAction('choose_local', null),
                        '正在重启应用', '请在系统窗口中选择文件并确认升级');
                    }}
                  >
                    {running === 'choose_local'
                      ? <span class="spinner spinner-12" aria-hidden="true" />
                      : <Icon name="folder" />}
                    选择本地文件升级…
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
                      void runAction('clear-skip', () => ports.runUpdateAction('clear_skipped_versions', null), '已恢复所有跳过的版本');
                    }}
                  >
                    <Icon name="rotate-ccw" />
                    全部恢复
                  </button>
                </div>
              )}
            </>
          )}
        </Card>

        {app && supported && (
          <Card
            title="更新偏好"
            sub="这些开关保存在桌面应用里，不写进 Hub 配置，下次启动桌面应用时生效。"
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
                已保存的偏好与生效值不一致：重启桌面应用后才会全部生效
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

        {app?.can_open_logs && (
          <Card title="日志">
            <div class="swb-row">
              <span class="swb-meta">更新与启动日志由桌面应用写入本地目录。</span>
              <span class="swb-spacer" />
              <button
                type="button"
                class="btn btn-sm"
                data-action="open-logs"
                disabled={running !== null}
                onClick={() => { void runAction('open-logs', () => ports.openLogDir(), '已打开日志目录'); }}
              >
                <Icon name="folder" />
                打开日志目录
              </button>
            </div>
          </Card>
        )}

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
                  {receipt.error_code && <span class="field-error">{appErrorText(receipt.error_code)}</span>}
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

        {app && (
          <Card title="外壳信息" sub="只读：由桌面应用上报。">
            <ReadonlyRows
              rows={[
                ['mode', app.mode],
                ['shell_version', app.shell_version || '—'],
                ['bridge_id', app.bridge_id || '—'],
                ['schema_version', String(app.schema_version)],
              ]}
            />
          </Card>
        )}
      </div>
    </>
  );
}
