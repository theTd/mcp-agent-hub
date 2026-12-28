/**
 * The top-bar update island: the button, its popover, and the transient labels a click produces.
 *
 * The button is the progress bar (a CSS custom property drives the fill), the popover is the only
 * place the identifiers live, and every action is disabled while a request is unresolved.
 */
import type { JSX } from 'preact';
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'preact/hooks';

import { announce, banner } from './feedback';
import type { UpdateController, UpdateViewState } from './update-controller';
import { errorHintText, formatMiBPair, versionLabel, type UpdateActionName, type UpdateControl } from './update-state';

export interface UpdateIslandProps {
  onOpenSettings?: () => void;
  controller: UpdateController;
  getActiveSessionCount?: () => number;
}

interface Flash {
  text: string;
  tone: 'pending' | 'success' | 'error';
  at: number;
}

const STATE_ICON: Readonly<Record<string, string>> = {
  unsupported: '#i-refresh',
  idle: '#i-refresh',
  checking: '#i-spinner',
  up_to_date: '#i-check-circle',
  available: '#i-download',
  downloading: '#i-spinner',
  verifying: '#i-spinner',
  ready: '#i-arrow-up-circle',
  busy: '#i-spinner',
  applying: '#i-spinner',
  backoff: '#i-refresh',
  failed: '#i-alert-triangle',
  rolled_back: '#i-alert-triangle',
  recovery_required: '#i-alert-triangle',
};

const FLASH_MS = 2_500;
const CHECK_FLASH_MS = 2_500;
const UNSETTLED_MS = 4_000;
/** How long the apply button may stand on `等待你在系统对话框中确认…` before it offers a retry. */
const APPLY_CONFIRM_MS = 10_000;
const POPOVER_GAP = 8;
const POPOVER_PAD = 8;

/**
 * States that are a newer decision than any flash still on screen. A flash answers one click; once the
 * bridge reports one of these, the label must describe the state, never the click that came before.
 */
const FLASH_CLEARING_STATES: ReadonlySet<string> = new Set([
  'available',
  'downloading',
  'verifying',
  'ready',
  'busy',
  'applying',
  'failed',
  'rolled_back',
  'recovery_required',
]);

// `a[href]`, not `[href]`: an icon's `<use href="#i-x">` is not a tab stop.
const FOCUSABLE =
  'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

/**
 * `busy` carries no controls by design (the native dialog owns the decision). The waiting cell still
 * draws the row it was clicked from, so the popover keeps its shape instead of rebuilding mid-dialog:
 * these are the disabled stand-ins when the bridge no longer reports the staged pair.
 */
const STANDBY_SKIP: UpdateControl = { label: '跳过此版', enabled: false, action: 'skip_version' };
const STANDBY_APPLY: UpdateControl = { label: '重启并升级', enabled: false, action: 'apply' };

function Icon({ href, className = 'icon' }: { href: string; className?: string }): JSX.Element {
  return (
    <svg className={className} viewBox="0 0 24 24" aria-hidden="true" focusable="false">
      <use href={href} />
    </svg>
  );
}

function formatClock(iso: string | null): string {
  if (!iso) return '';
  const parsed = Date.parse(iso);
  if (!Number.isFinite(parsed)) return '';
  const date = new Date(parsed);
  const pad = (value: number): string => String(value).padStart(2, '0');
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

export function UpdateIsland({ controller, getActiveSessionCount, onOpenSettings }: UpdateIslandProps): JSX.Element | null {
  const [view, setView] = useState<UpdateViewState>(() => controller.getView());
  const [open, setOpen] = useState(false);
  const [flash, setFlash] = useState<Flash | null>(null);
  /** The local `检查中…` face, shown before the first poll can answer an idle click. */
  const [localCheck, setLocalCheck] = useState(false);
  /** The inline `等待你在系统对话框中确认…` state of the apply button, with its locked width. */
  const [applyWait, setApplyWait] = useState<{ width: number } | null>(null);
  const wrapRef = useRef<HTMLDivElement | null>(null);
  const buttonRef = useRef<HTMLButtonElement | null>(null);
  const popRef = useRef<HTMLDivElement | null>(null);
  const applyRef = useRef<HTMLButtonElement | null>(null);
  const flashTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const lastReceiptAt = useRef<number>(0);
  const lastCheckAt = useRef<number>(0);
  const lastUnsettled = useRef(false);
  const justUpdatedBanner = useRef<ReturnType<typeof banner> | null>(null);
  const sawApplyPending = useRef(false);
  /** The last model state drawn, so a flash only drops when the state really moved. */
  const lastModelState = useRef<string>(view.button.state);
  /** Whether the previous view had a click in flight, for the idle -> active edge only. */
  const hadPending = useRef<boolean>(view.pending !== null);

  const startFlash = useCallback((text: string, tone: Flash['tone'], ms: number) => {
    if (flashTimer.current) clearTimeout(flashTimer.current);
    setFlash({ text, tone, at: Date.now() });
    announce(text);
    flashTimer.current = setTimeout(() => {
      flashTimer.current = null;
      setFlash(null);
    }, ms);
  }, []);

  /** Drop a flash the moment it stops being the truth: a new action, or a state it cannot describe. */
  const clearFlash = useCallback(() => {
    if (flashTimer.current) {
      clearTimeout(flashTimer.current);
      flashTimer.current = null;
    }
    setFlash(null);
  }, []);

  useEffect(() => {
    const unsubscribe = controller.subscribe(setView);
    controller.start();
    return () => {
      unsubscribe();
      controller.stop();
      if (flashTimer.current) clearTimeout(flashTimer.current);
    };
  }, [controller]);

  // A receipt is the authority for what a click did; the poll's `checkOutcome` covers a receipt that
  // the shell never got to write (the window reloaded first).
  useEffect(() => {
    const receipt = view.receipt;
    if (receipt && receipt.at > lastReceiptAt.current) {
      lastReceiptAt.current = receipt.at;
      const failed = receipt.phase === 'failed' || receipt.phase === 'rejected';
      if (failed) {
        startFlash('更新未完成', 'error', UNSETTLED_MS);
        // A refusal changes no state, so nothing else on the page would say why.
        if (receipt.phase === 'rejected') {
          banner({ id: 'update-action-failed', tone: 'danger', message: errorHintText(receipt.errorCode), autoClearMs: 6_000 });
        }
      } else if (receipt.phase === 'completed') {
        if (receipt.action === 'check') {
          const outcome = view.status?.last_check_result;
          // The icon already says `success`: a literal `✓` next to `#i-check-circle` drew two checks.
          startFlash(outcome === 'available' ? '有可用更新' : outcome === 'failed' ? '检查失败' : '已是最新', outcome === 'failed' ? 'error' : 'success', CHECK_FLASH_MS);
        } else if (receipt.action === 'skip_version') {
          startFlash('已跳过', 'success', FLASH_MS);
        } else if (receipt.action === 'clear_skipped_versions') {
          startFlash('已恢复', 'success', FLASH_MS);
        }
      }
      controller.clearReceipt();
    }
  }, [controller, startFlash, view.receipt, view.status]);

  useEffect(() => {
    const outcome = view.checkOutcome;
    if (!outcome || outcome.at <= lastCheckAt.current) return;
    lastCheckAt.current = outcome.at;
    if (outcome.outcome === 'up_to_date') startFlash('已是最新', 'success', CHECK_FLASH_MS);
    else if (outcome.outcome === 'available') startFlash('有可用更新', 'success', CHECK_FLASH_MS);
    else startFlash('检查失败', 'error', CHECK_FLASH_MS);
  }, [startFlash, view.checkOutcome]);

  // A flash may never outlive the state it described: `已是最新` from a finished check cannot cover
  // `重启并升级到 v1.0.4…`, and `有可用更新` cannot cover `等待升级确认…`. A layout effect clears it in
  // the same frame the state lands, so the stale label never paints once.
  useLayoutEffect(() => {
    if (lastModelState.current === view.button.state) return;
    lastModelState.current = view.button.state;
    if (FLASH_CLEARING_STATES.has(view.button.state)) clearFlash();
  }, [clearFlash, view.button.state]);

  // A new action owns the label from its first frame, whichever surface started it. Only the
  // idle -> active edge counts: a poll that merely attaches the request id is the same action.
  useLayoutEffect(() => {
    const active = view.pending !== null;
    if (active && !hadPending.current) clearFlash();
    hadPending.current = active;
  }, [clearFlash, view.pending]);

  useEffect(() => {
    if (view.unconfirmed && !lastUnsettled.current) {
      startFlash('暂未确认操作结果', 'pending', UNSETTLED_MS);
    }
    lastUnsettled.current = view.unconfirmed;
  }, [startFlash, view.unconfirmed]);

  // The one-time "this build just upgraded" notice: a banner, not a toast, and never twice per build.
  useEffect(() => {
    const version = view.justUpdatedVersion;
    if (version && !justUpdatedBanner.current) {
      justUpdatedBanner.current = banner({
        id: 'update-just-updated',
        tone: 'success',
        message: `已升级到 v${version}`,
        action: { label: '知道了', run: () => controller.dismissJustUpdated() },
      });
    } else if (!version && justUpdatedBanner.current) {
      justUpdatedBanner.current();
      justUpdatedBanner.current = null;
    }
  }, [controller, view.justUpdatedVersion]);

  useEffect(() => {
    if (!open) return undefined;
    const onPointerDown = (event: Event): void => {
      const target = event.target as Node | null;
      if (target && wrapRef.current?.contains(target)) return;
      setOpen(false);
    };
    document.addEventListener('pointerdown', onPointerDown, true);
    return () => document.removeEventListener('pointerdown', onPointerDown, true);
  }, [open]);

  // Right-align the popover to the button's right edge, kept inside the viewport (§ live audit: it
  // hung off the far right). `position: fixed` means the numbers are viewport coordinates.
  const placePopover = useCallback(() => {
    const pop = popRef.current;
    const anchor = buttonRef.current;
    if (!pop || !anchor) return;
    const rect = anchor.getBoundingClientRect();
    const width = pop.offsetWidth;
    const viewport = window.innerWidth || document.documentElement.clientWidth || 0;
    const left = Math.max(POPOVER_PAD, Math.min(rect.right - width, viewport - width - POPOVER_PAD));
    pop.style.left = `${Math.round(left)}px`;
    pop.style.top = `${Math.round(rect.bottom + POPOVER_GAP)}px`;
  }, []);

  useLayoutEffect(() => {
    if (!open) return undefined;
    placePopover();
    const onResize = (): void => placePopover();
    window.addEventListener('resize', onResize);
    return () => window.removeEventListener('resize', onResize);
  }, [open, placePopover, view.button.state, view.button.label]);

  // Focus the first tab stop, the same control Shift+Tab wraps back to: one focus order for the whole
  // dialog. Escape hands focus back to the button.
  useEffect(() => {
    if (!open) return;
    const pop = popRef.current;
    if (!pop) return;
    const first = pop.querySelector<HTMLElement>(FOCUSABLE);
    first?.focus();
  }, [open]);

  // The inline apply wait: it ends on `applying`, on a receipt that refuses the request (`cancelled` /
  // `failed` / `rejected`), or after 10 s — never merely because the bridge flipped `busy`, which is
  // the native dialog opening, not its answer.
  useEffect(() => {
    if (!applyWait) {
      sawApplyPending.current = false;
      return undefined;
    }
    const timer = setTimeout(() => setApplyWait(null), APPLY_CONFIRM_MS);
    return () => clearTimeout(timer);
  }, [applyWait]);

  useEffect(() => {
    if (!applyWait) return;
    if (view.pending?.action === 'apply') {
      sawApplyPending.current = true;
      return;
    }
    if (view.button.state === 'applying') {
      sawApplyPending.current = false;
      setApplyWait(null);
      return;
    }
    const receipt = view.receipt;
    if (receipt?.action === 'apply'
      && (receipt.phase === 'cancelled' || receipt.phase === 'failed' || receipt.phase === 'rejected')) {
      sawApplyPending.current = false;
      setApplyWait(null);
      return;
    }
    // `busy`: the shell has the confirmation dialog on screen, so `等待你在系统对话框中确认…` is still
    // exactly what is happening. Keep it (and the label's width) until the dialog answers.
    if (view.button.state === 'busy') return;
    if (sawApplyPending.current) {
      // The receipt (or a restarted bridge) released the request without an answer: hand the label back.
      sawApplyPending.current = false;
      setApplyWait(null);
    }
  }, [applyWait, view.pending, view.button.state, view.receipt]);

  const button = view.button;
  if (!button.visible) return null;

  const busy = view.pending !== null;
  const actionInFlight = (action: UpdateActionName): boolean => busy && view.pending?.action === action;
  const progressState = button.state === 'downloading' || button.state === 'verifying';
  // While a download runs, the button is the progress bar: a check's `有可用更新` flash must not
  // repaint it green on top of the fill.
  const activeFlash = progressState ? null : flash;
  const checkingNow = localCheck && (button.state === 'idle' || button.state === 'up_to_date');
  /** The shell's file dialog, then its confirmation: the bridge itself only says that it is busy. */
  const choosing = view.pending?.action === 'choose_local' && button.state !== 'applying';
  const displayState = checkingNow ? 'checking' : choosing ? 'busy' : button.state;
  const verifying = button.state === 'verifying';
  const displayLabel = activeFlash?.text
    ?? (checkingNow ? '检查中…' : choosing ? '等待选择文件…' : verifying ? '校验中…' : button.label ?? '');
  // Only a true idle cross-fades version → `检查更新`; `up_to_date` states its own label, which is
  // the only place `已是最新` can sit next to its one green check.
  const showIdleFaces = displayState === 'idle' && !activeFlash;
  const stateIcon = STATE_ICON[displayState] ?? '#i-refresh';
  const spinning = ['checking', 'downloading', 'verifying', 'busy', 'applying'].includes(displayState);
  const progress = button.progressPercent;
  const style: Record<string, string> = {};
  if (progressState) style['--progress'] = verifying ? '100%' : `${progress ?? 0}%`;
  const showApplyWait = applyWait !== null;
  // `busy` reports no controls, but the dialog it announces is the one this button just opened: keep
  // the staged cell (and the `等待你在系统对话框中确认…` face) until the dialog answers.
  const showReadyCell = button.state === 'ready' || (showApplyWait && button.state === 'busy');
  const skipControl = button.skip ?? (showReadyCell ? STANDBY_SKIP : null);
  const primaryControl = button.primary ?? (showReadyCell ? STANDBY_APPLY : null);

  const run = async (
    action: UpdateActionName,
    target?: { version?: string; stage_id?: string },
    options?: { keepOpen?: boolean },
  ): Promise<boolean> => {
    if (!options?.keepOpen) setOpen(false);
    // The click is the newest truth: whatever the last one flashed (`已是最新`, `有可用更新`) is over.
    clearFlash();
    const result = await controller.act(action, target);
    if (result.ok) return true;
    if (result.code === 'busy') return false;
    if (result.code === 'conflict') {
      startFlash('更新状态已变化', 'pending', 2_000);
      return false;
    }
    if (result.code === 'rate_limited') {
      startFlash('请求过于频繁，请稍后再试', 'pending', 2_500);
      return false;
    }
    if (result.code === 'unavailable') {
      startFlash('更新状态已变化，请重试', 'pending', 2_500);
      return false;
    }
    if (result.code === 'unsupported') return false;
    banner({ id: 'update-action-failed', tone: 'danger', message: result.message ?? '更新请求失败', autoClearMs: 6_000 });
    return false;
  };

  const onButtonClick = (): void => {
    // One action at a time: a second click (even the idle `check`) is refused while one is pending.
    if (busy || localCheck) return;
    if (button.state === 'idle' || button.state === 'up_to_date') {
      // Idle: check now, inline. No popover — the button itself is the whole story.
      if (!button.canCheck) {
        setOpen(true);
        return;
      }
      // `检查中…` replaces the flash in the same frame: a stale `已是最新` must not answer a new click.
      clearFlash();
      setLocalCheck(true);
      void run('check').finally(() => setLocalCheck(false));
      return;
    }
    setOpen((value) => !value);
  };

  const onApply = (): void => {
    const primary = button.primary;
    if (!primary || applyWait) return;
    const width = applyRef.current?.offsetWidth ?? 0;
    setApplyWait({ width });
    // Keep the popover open: the label stands until the system dialog answers.
    void run('apply', { version: primary.version, stage_id: primary.stage_id }, { keepOpen: true })
      .then((ok) => { if (!ok) setApplyWait(null); });
  };

  const onKeyDown = (event: KeyboardEvent): void => {
    if (event.key === 'Escape') {
      event.stopPropagation();
      setOpen(false);
      buttonRef.current?.focus();
      return;
    }
    if (event.key !== 'Tab' || !popRef.current) return;
    const focusable = popRef.current.querySelectorAll<HTMLElement>(FOCUSABLE);
    if (!focusable.length) return;
    const first = focusable[0];
    const last = focusable[focusable.length - 1];
    if (!first || !last) return;
    if (event.shiftKey && document.activeElement === first) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && document.activeElement === last) {
      event.preventDefault();
      first.focus();
    }
  };

  const secondary = button.secondaryAvailable;
  const activeCount = getActiveSessionCount ? getActiveSessionCount() : 0;
  const canRetry = button.canCheck && button.primary?.action === 'check' && button.primary.enabled;
  const progressReadout = formatMiBPair(view.status?.received_bytes, view.status?.total_bytes);
  const hasSize = (Number(view.status?.total_bytes) || 0) > 0;

  return (
    <div class="upd-wrap" ref={wrapRef}>
      <button
        id="updateButton"
        ref={buttonRef}
        type="button"
        class="upd-btn"
        data-state={displayState}
        data-flash={activeFlash?.tone}
        data-busy={busy || checkingNow ? 'true' : undefined}
        data-checking={checkingNow ? 'true' : undefined}
        data-progress={progressState ? 'true' : undefined}
        style={style}
        aria-haspopup="dialog"
        aria-expanded={open}
        aria-busy={busy || checkingNow ? 'true' : undefined}
        aria-disabled={busy || checkingNow ? 'true' : undefined}
        aria-label={displayLabel ? `桌面更新：${displayLabel}` : '桌面更新'}
        title={displayLabel}
        disabled={checkingNow}
        onClick={onButtonClick}
      >
        <span class="upd-glyph">
          <Icon href={stateIcon} className={`icon upd-icon${spinning ? ' is-spinning' : ''}`} />
        </span>
        <span class="upd-text" data-idle={showIdleFaces ? 'true' : undefined}>
          {showIdleFaces ? (
            <>
              <span class="upd-face upd-face-main">{versionLabel(button.currentVersion) || '检查更新'}</span>
              <span class="upd-face upd-face-alt">检查更新</span>
            </>
          ) : (
            <span class="upd-face upd-face-main">{displayLabel}</span>
          )}
        </span>
      </button>

      {open ? (
        <div
          id="updatePopover"
          class="upd-pop"
          role="dialog"
          aria-modal="false"
          aria-label="桌面更新"
          tabIndex={-1}
          ref={popRef}
          onKeyDown={onKeyDown}
        >
          <header class="upd-pop-head">
            <span class="upd-pop-glyph">
              <Icon href={stateIcon} />
            </span>
            <div class="upd-pop-copy">
              <p class="upd-pop-title">{displayLabel || '桌面更新'}</p>
              {/* The numeric progress lives once, under the bar: the header keeps the sentence. */}
              <p class="upd-pop-detail">
                {progressState
                  ? verifying ? '正在校验更新包，完成后即可重启安装。' : '正在下载更新包，完成后会自动校验。'
                  : button.detail}
              </p>
            </div>
            {onOpenSettings ? (
              <button type="button" class="btn btn-ghost btn-sm" onClick={() => {
                setOpen(false);
                onOpenSettings();
              }}>设置</button>
            ) : null}
            <button type="button" class="upd-pop-close" aria-label="关闭" onClick={() => setOpen(false)}>
              <Icon href="#i-x" />
            </button>
          </header>

          {view.conflict ? <p class="upd-note" data-tone="warning">更新状态已变化，已重新读取</p> : null}
          {view.rateLimitedSeconds !== null ? (
            <p class="upd-note" data-tone="warning">请 {view.rateLimitedSeconds} 秒后再试</p>
          ) : null}

          {button.state === 'available' ? (
            <div class="upd-cell">
              <p class="upd-versions">
                <span>{versionLabel(button.currentVersion) || '当前版本'}</span>
                <span class="upd-arrow" aria-hidden="true">→</span>
                <span class="upd-next">{versionLabel(view.status?.available_version)}</span>
              </p>
              <div class="upd-actions">
                {button.skip ? (
                  <button
                    type="button"
                    class="btn btn-ghost btn-sm"
                    data-action="skip"
                    disabled={!button.skip.enabled || busy}
                    onClick={() => void run('skip_version', { version: button.skip?.version })}
                  >
                    跳过此版
                  </button>
                ) : null}
                {button.primary ? (
                  <button
                    type="button"
                    class="btn btn-primary btn-sm"
                    data-action="download"
                    data-primary="true"
                    disabled={!button.primary.enabled || busy}
                    onClick={() => void run('download', { version: button.primary?.version })}
                  >
                    {actionInFlight('download') ? '正在请求下载…' : button.primary.label}
                  </button>
                ) : null}
              </div>
            </div>
          ) : null}

          {showReadyCell ? (
            <div class="upd-cell">
              <p class="upd-callout" data-tone={activeCount > 0 ? 'warning' : 'muted'}>
                {activeCount > 0
                  ? `当前 ${activeCount} 个活跃子代理，将优雅重启并自动恢复`
                  : '当前无活跃子代理'}
              </p>
              <p class="upd-versions">
                <span>{versionLabel(button.currentVersion) || '当前版本'}</span>
                <span class="upd-arrow" aria-hidden="true">→</span>
                <span class="upd-next">{versionLabel(view.status?.staged_version)}</span>
              </p>
              <div class="upd-actions" data-waiting={showApplyWait ? 'true' : undefined}>
                {skipControl ? (
                  <button
                    type="button"
                    class="btn btn-ghost btn-sm"
                    data-action="skip"
                    disabled={!skipControl.enabled || busy || showApplyWait}
                    onClick={() => void run('skip_version', { version: skipControl.version, stage_id: skipControl.stage_id })}
                  >
                    跳过此版
                  </button>
                ) : null}
                <button type="button" class="btn btn-ghost btn-sm" data-action="later" disabled={busy || showApplyWait} onClick={() => setOpen(false)}>
                  稍后
                </button>
                {primaryControl ? (
                  <button
                    type="button"
                    ref={applyRef}
                    class="btn btn-primary btn-sm upd-apply"
                    data-action="apply"
                    data-primary="true"
                    data-waiting={showApplyWait ? 'true' : undefined}
                    disabled={!primaryControl.enabled || busy || showApplyWait}
                    style={showApplyWait && applyWait ? { minWidth: `${Math.round(applyWait.width)}px` } : undefined}
                    onClick={onApply}
                  >
                    {showApplyWait ? (
                      <>
                        <Icon href="#i-spinner" className="icon is-spinning" />
                        <span>等待你在系统对话框中确认…</span>
                      </>
                    ) : (
                      primaryControl.label
                    )}
                  </button>
                ) : null}
              </div>
              {secondary && !showApplyWait ? (
                <div class="upd-secondary">
                  <span>也可升级到</span>
                  <button
                    type="button"
                    class="btn btn-ghost btn-sm"
                    data-action="download-newer"
                    disabled={!secondary.download.enabled || busy}
                    onClick={() => void run('download', { version: secondary.download.version })}
                  >
                    下载 {versionLabel(secondary.version)}
                  </button>
                  <button
                    type="button"
                    class="btn btn-ghost btn-sm"
                    data-action="skip-newer"
                    disabled={!secondary.skip.enabled || busy}
                    onClick={() => void run('skip_version', { version: secondary.skip.version })}
                  >
                    跳过
                  </button>
                </div>
              ) : null}
            </div>
          ) : null}

          {progressState ? (
            <div class="upd-cell">
              <div class="upd-progress" role="progressbar" aria-valuemin={0} aria-valuemax={100} aria-valuenow={verifying ? 100 : progress ?? undefined} aria-label="更新进度">
                <span class="upd-progress-fill" style={{ width: `${verifying ? 100 : progress ?? 0}%` }} />
              </div>
              <p class="upd-progress-meta">
                {hasSize ? <span>{progressReadout}</span> : <span />}
                <span class="upd-progress-percent">{verifying ? '100%' : `${progress ?? 0}%`}</span>
              </p>
            </div>
          ) : null}

          {button.state === 'busy' && !showApplyWait ? (
            <div class="upd-cell">
              <p class="upd-meta">升级确认对话框已打开，请在系统窗口中确认。</p>
            </div>
          ) : null}

          {button.state === 'applying' ? (
            <div class="upd-cell">
              <p class="upd-meta">正在重启，界面会自动恢复。</p>
            </div>
          ) : null}

          {button.state === 'backoff' || button.state === 'failed' || button.state === 'rolled_back' || button.state === 'recovery_required' ? (
            <div class="upd-cell">
              <p class="upd-meta">{button.state === 'backoff' ? button.detail : button.errorHint || button.detail}</p>
              {button.checkedAt ? <p class="upd-meta upd-time">上次检查 {formatClock(button.checkedAt)}</p> : null}
              {canRetry && button.primary ? (
                <div class="upd-actions">
                  <button
                    type="button"
                    class="btn btn-ghost btn-sm"
                    data-action="check"
                    data-primary="true"
                    disabled={!button.primary.enabled || busy}
                    onClick={() => void run('check')}
                  >
                    {actionInFlight('check') ? '正在检查…' : '重试'}
                  </button>
                </div>
              ) : null}
            </div>
          ) : null}

          {button.state === 'idle' || button.state === 'up_to_date' || button.state === 'checking' ? (
            <div class="upd-cell">
              <p class="upd-meta">
                {button.state === 'checking'
                  ? '正在检查更新…'
                  : `${versionLabel(button.currentVersion) ? `当前版本 ${versionLabel(button.currentVersion)}` : '桌面版更新'}${
                    button.checkedAt ? ` · 上次检查 ${formatClock(button.checkedAt)}` : ''
                  }`}
              </p>
              {canRetry && button.primary ? (
                <div class="upd-actions">
                  <button
                    type="button"
                    class="btn btn-ghost btn-sm"
                    data-action="check"
                    data-primary="true"
                    disabled={!button.primary.enabled || busy || button.state === 'checking'}
                    onClick={() => void run('check')}
                  >
                    {actionInFlight('check') ? '正在检查…' : button.primary.label}
                  </button>
                </div>
              ) : null}
            </div>
          ) : null}

          {button.canChooseLocal && !showApplyWait ? (
            <div class="upd-secondary">
              <span>已有更新文件</span>
              <button
                type="button"
                class="btn btn-ghost btn-sm"
                data-action="choose-local"
                disabled={busy}
                onClick={() => void run('choose_local')}
              >
                选择本地文件升级…
              </button>
            </div>
          ) : null}

          {button.skippedVersions.length ? (
            <footer class="upd-skipped">
              <p class="upd-skipped-title">已跳过的版本</p>
              <ul class="upd-skipped-list">
                {button.skippedVersions.map((version) => (
                  <li key={version}>{versionLabel(version)}</li>
                ))}
              </ul>
              {button.canClear ? (
                <button
                  type="button"
                  class="btn btn-ghost btn-sm"
                  data-action="clear-skipped"
                  disabled={busy}
                  onClick={() => void run('clear_skipped_versions')}
                >
                  清除跳过记录
                </button>
              ) : null}
            </footer>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}
