/**
 * Settings → 更新与应用: the same update controller the top bar uses, plus the appearance control.
 *
 * The segmented theme control is the second surface for the one theme store, so a change in Settings
 * moves the top-bar button and every open terminal in the same frame.
 */
import type { JSX } from 'preact';
import { useEffect, useState } from 'preact/hooks';

import { consoleTheme, themePreferenceLabel, type ThemeController } from './theme';
import type { ThemePreference } from './theme-types';
import type { UpdateController, UpdateViewState } from './update-controller';
import { versionLabel } from './update-state';

export interface UpdateSettingsIslandProps {
  controller: UpdateController;
  theme?: ThemeController;
}

const THEME_OPTIONS: readonly ThemePreference[] = ['system', 'dark', 'light'];

const THEME_ICON: Readonly<Record<ThemePreference, string>> = {
  system: '#i-monitor',
  dark: '#i-moon',
  light: '#i-sun',
};

function Icon({ href }: { href: string }): JSX.Element {
  return (
    <svg className="icon" viewBox="0 0 24 24" aria-hidden="true" focusable="false">
      <use href={href} />
    </svg>
  );
}

function formatWhen(iso: string | null): string {
  if (!iso) return '尚未检查';
  const parsed = Date.parse(iso);
  if (!Number.isFinite(parsed)) return '尚未检查';
  const date = new Date(parsed);
  const pad = (value: number): string => String(value).padStart(2, '0');
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

export function UpdateSettingsIsland({ controller, theme = consoleTheme() }: UpdateSettingsIslandProps): JSX.Element {
  const [view, setView] = useState<UpdateViewState>(() => controller.getView());
  const [themeState, setThemeState] = useState(() => theme.getState());
  const [themeError, setThemeError] = useState<string | null>(() => theme.getError());
  const [note, setNote] = useState<string | null>(null);

  useEffect(() => {
    const unsubscribe = controller.subscribe(setView);
    controller.start();
    // The top-bar island owns the polling lifecycle; Settings only listens while it is on screen.
    return unsubscribe;
  }, [controller]);

  useEffect(() => {
    const unsubscribe = theme.subscribe((next) => {
      setThemeState(next);
      setThemeError(theme.getError());
    });
    void theme.init();
    return unsubscribe;
  }, [theme]);

  useEffect(() => {
    const receipt = view.receipt;
    if (!receipt) return;
    if (receipt.action === 'check' && receipt.phase === 'completed') {
      const outcome = view.status?.last_check_result;
      setNote(outcome === 'up_to_date' ? '已是最新' : outcome === 'available' ? '有可用更新' : '检查完成');
      controller.clearReceipt();
    } else if (receipt.action === 'clear_skipped_versions' && receipt.phase === 'completed') {
      setNote('已清除跳过记录');
      controller.clearReceipt();
    }
  }, [controller, view.receipt, view.status]);

  useEffect(() => {
    if (!note) return undefined;
    const timer = setTimeout(() => setNote(null), 2_500);
    return () => clearTimeout(timer);
  }, [note]);

  const button = view.button;
  const busy = view.pending !== null;
  const canClear = button.canClear && button.skippedVersions.length > 0;

  const checkNow = async (): Promise<void> => {
    setNote('正在检查…');
    const result = await controller.act('check');
    if (!result.ok && result.code !== 'busy') setNote(result.message ?? '检查失败');
  };

  return (
    <section className="settings-pane settings-update">
      <section className="settings-card">
        <h3 className="settings-subtitle">外观主题</h3>
        <div className="segmented" role="group" aria-label="外观主题">
          {THEME_OPTIONS.map((option) => (
            <button
              key={option}
              type="button"
              aria-pressed={themeState.preference === option}
              data-preference={option}
              onClick={() => {
                void theme.setPreference(option).then(() => setThemeError(theme.getError()));
              }}
            >
              <Icon href={THEME_ICON[option]} />
              <span>{themePreferenceLabel(option)}</span>
            </button>
          ))}
        </div>
        <p className="settings-hint">
          当前生效：{themeState.resolved === 'dark' ? '深色' : '浅色'}
          {themeState.preference === 'system' ? '（跟随系统）' : ''}
        </p>
        {themeError ? (
          <p className="settings-error" role="status">
            {themeError}
          </p>
        ) : null}
      </section>

      <section className="settings-card">
        <h3 className="settings-subtitle">桌面更新</h3>
        <dl className="kv-list settings-kv">
          <dt>当前版本</dt>
          <dd>{versionLabel(button.currentVersion) || '桌面版'}</dd>
          <dt>上次检查</dt>
          <dd>{formatWhen(button.checkedAt)}</dd>
          <dt>状态</dt>
          <dd>{note ?? (button.detail || '就绪')}</dd>
        </dl>
        <div className="settings-actions">
          <button
            type="button"
            class="btn btn-sm"
            data-action="settings-check"
            disabled={busy || button.state === 'checking'}
            onClick={() => void checkNow()}
          >
            {button.state === 'checking' ? '正在检查…' : '检查更新'}
          </button>
        </div>
        {button.errorHint ? <p className="settings-error">{button.errorHint}</p> : null}
      </section>

      <section className="settings-card">
        <h3 className="settings-subtitle">已跳过的版本</h3>
        {button.skippedVersions.length ? (
          <ul className="settings-skipped">
            {button.skippedVersions.map((version) => (
              <li key={version}>{versionLabel(version)}</li>
            ))}
          </ul>
        ) : (
          <p className="settings-hint">没有跳过的版本。</p>
        )}
        <div className="settings-actions">
          <button
            type="button"
            class="btn btn-ghost btn-sm"
            data-action="settings-clear-skipped"
            disabled={!canClear || busy}
            onClick={() => {
              void controller.act('clear_skipped_versions');
            }}
          >
            清除跳过记录
          </button>
        </div>
      </section>
    </section>
  );
}
