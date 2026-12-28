import { useEffect, useLayoutEffect, useRef, useState } from 'preact/hooks';
import { ApprovalDeck } from './ApprovalDeck';
import { SteerComposer, clearTerminalDraft } from './SteerComposer';
import type { SteerSendPayload, SteerSendResult, ClearDraftResult } from './SteerComposer';
import { deriveApprovalDeck, interactionKey } from './approval-deck';
import type { ApprovalApi, ApprovalState, SettledResponse } from './approval-deck';
import { engineCode, engineLabel, sessionLabel, statusLabel } from './fleet-derivations';
import type { HubSnapshot, HubStore } from './hub-store';
import { COMPLETED_STATUSES, mergeSteerDeliveries, normalizeContextWindow, normalizeSteerDeliveries } from './hub-types';
import type {
  AttentionItem,
  ContextWindowInfo,
  ContextWindowPayload,
  HubSession,
  InspectorTab,
  SlotView,
} from './hub-types';
import { isStartingSession } from './transcript-poller';
import type { TranscriptData, TranscriptPoller } from './transcript-poller';
import './transcript-diff.css';

type Slot = 0 | 1;
type PaneMode = SlotView | 'starting' | 'archive' | 'missing';

interface TranscriptRenderer {
  update(data: TranscriptData): void;
  reveal(): void;
  jumpToFile?(path: string): boolean;
  dispose(): void;
}

export interface WorkspaceAdapters {
  createTranscriptUiState(): unknown;
  mountTranscript(host: HTMLElement, ui: unknown, options: {
    id: string; onLoadMore(): void; onRetry(): void;
  }): TranscriptRenderer;
  mountTerminal(host: HTMLElement, id: string, propagate: () => boolean): (() => void) | undefined;
  /**
   * Optional: park a background terminal's work while a modal owns the screen (`#historyModal`),
   * then resume it. Adapters that cannot suspend simply omit it.
   */
  suspendTerminal?(id: string, suspended: boolean): void;
  openArchive(id: string, path?: string): void;
  closeArchive(): void;
  cancelSession(id: string): Promise<unknown>;
}

/**
 * What a slot is showing. `mountedTerminalId` is the session whose live terminal this slot already
 * holds: when that process ends, the pane keeps the terminal (last screenful stays readable) instead
 * of snapping to the archive placeholder under the user's cursor.
 */
export function paneDescriptor(
  snapshot: HubSnapshot,
  slot: Slot,
  mountedTerminalId: string | null = null,
) {
  const id = snapshot.splitSlots[slot];
  const session = id ? snapshot.sessions.find((item) => item.session_id === id) : undefined;
  const archive = snapshot.archiveItems.find((item) => item.session_id === id);
  const ended = Boolean(session) && !session?.process_alive && (
    session?.ended_at !== null || COMPLETED_STATUSES.includes(session?.status ?? '')
    || snapshot.persistedSessions.some((item) => item.session_id === id)
  );
  const watchingTerminal = Boolean(id) && mountedTerminalId === id
    && snapshot.slotViews[slot] === 'terminal';
  let mode: PaneMode = 'missing';
  if (session && isStartingSession(session)) mode = 'starting';
  else if (ended && watchingTerminal) mode = 'terminal';
  else if (archive && !session?.process_alive || ended) mode = 'archive';
  else if (session) mode = snapshot.slotViews[slot];
  return {
    id, session, archive, mode,
    key: JSON.stringify([id, mode, session?.created_at]),
  };
}

export function createWorkspaceRuntime(adapters: WorkspaceAdapters) {
  const readers = new Map<Slot, { key: string; terminalId: string | null; dispose(): void }>();
  const drafts = new Map<string, unknown>();
  let fileJump: { id: string; path: string } | undefined;
  const transcripts = new Map<string, { jump(path: string): boolean; refresh(): void }>();
  return {
    jumpToFile(id: string, path: string) {
      const reader = transcripts.get(id);
      fileJump = reader?.jump(path) ? undefined : { id, path };
      if (fileJump) reader?.refresh();
    },
    setFileReader(id: string, reader: { jump(path: string): boolean; refresh(): void }) {
      transcripts.set(id, reader);
      return () => { if (transcripts.get(id) === reader) transcripts.delete(id); };
    },
    revealFile(id: string, exhausted: boolean) {
      if (fileJump?.id !== id) return true;
      if (!transcripts.get(id)?.jump(fileJump.path) && !exhausted) return false;
      fileJump = undefined;
      return true;
    },
    mount(slot: Slot, key: string, dispose: () => void, options?: { terminalId?: string }) {
      readers.get(slot)?.dispose();
      const reader = { key, terminalId: options?.terminalId ?? null, dispose };
      readers.set(slot, reader);
      return () => {
        if (readers.get(slot) !== reader) return;
        readers.delete(slot);
        dispose();
      };
    },
    /** The session whose live terminal is mounted in this slot, if any. */
    terminalId(slot: Slot): string | null {
      return readers.get(slot)?.terminalId ?? null;
    },
    reconcile(snapshot: HubSnapshot) {
      // A file jump is only meaningful while its session is still on screen: switching away before
      // the transcript loads must not fire an outdated scroll/flash on a later visit.
      if (fileJump && !snapshot.splitSlots.includes(fileJump.id)) fileJump = undefined;
      for (const [slot, reader] of readers) {
        if (snapshot.viewMode !== 'workspace' || (slot === 1 && !snapshot.splitEnabled)
          || paneDescriptor(snapshot, slot, reader.terminalId).key !== reader.key) {
          readers.delete(slot);
          reader.dispose();
        }
      }
      for (const id of drafts.keys()) if (!snapshot.openTabs.includes(id)) drafts.delete(id);
    },
    stop() {
      for (const reader of readers.values()) reader.dispose();
      readers.clear();
    },
    draft(id: string) {
      if (!drafts.has(id)) drafts.set(id, adapters.createTranscriptUiState());
      return drafts.get(id);
    },
  };
}

export interface WorkspaceProps {
  snapshot: HubSnapshot;
  store: HubStore;
  adapters: WorkspaceAdapters;
  runtime: ReturnType<typeof createWorkspaceRuntime>;
  poller: TranscriptPoller;
  approvals: ApprovalState;
  api: ApprovalApi;
  queue: AttentionItem[];
  settled: SettledResponse | null;
  onSettled(result: SettledResponse): void;
  stepAttention(direction: -1 | 1): void;
  onTranscript(id: string, data: TranscriptData): void;
  openLaunch(): void;
  toggleInspector(): void;
  /**
   * Optional: open the Inspector on `tab` for `sessionId` from the pane `⋯` menu, restoring focus to
   * `trigger` when it closes. Without it the pane calls the store directly, which is all the drawer
   * needs to appear; the hook exists for hosts that also manage focus.
   */
  openInspector?(sessionId: string, tab: InspectorTab, trigger: HTMLElement | null): void;
  /** A modal (`#historyModal`) owns the screen: background terminals and the composer stand down. */
  suspended?: boolean;
  /** Optional transports for the composer; without them it reports that it is not connected. */
  onSendMessage?(sessionId: string, payload: SteerSendPayload): Promise<SteerSendResult>;
  onClearDraft?(sessionId: string): Promise<ClearDraftResult>;
}

/** One row of the pane `⋯` menu. `hint` is the why, for a disabled item; `run` gets its trigger. */
interface PaneMenuItem {
  label: string;
  hint?: string;
  disabled?: boolean;
  run(trigger: HTMLElement | null): void;
}

/**
 * The pane `⋯` menu: the single authority for the actions that used to be scattered across the
 * header. A menu, not a popover of buttons — arrow keys move, Escape closes and returns focus.
 *
 * `open` comes from the store, not from `useState` here: running an item moves tabs, which re-renders
 * this subtree from the outside, and a menu that owns its own open flag can lose a click to a stale
 * closure. Every interaction below is a store commit, so whichever render handles the click, the
 * snapshot — not this component — decides what is on screen.
 */
function PaneMoreMenu({
  label, open, slot, sessionId, store, items,
}: {
  label: string;
  open: boolean;
  slot: Slot;
  sessionId: string;
  store: HubStore;
  items: PaneMenuItem[];
}) {
  const root = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const menu = useRef<HTMLDivElement>(null);

  const close = (focusTrigger = false) => {
    store.closePaneMenu();
    if (focusTrigger) trigger.current?.focus();
  };

  useEffect(() => {
    if (!open) return undefined;
    const onPointerDown = (event: PointerEvent) => {
      if (!root.current?.contains(event.target as Node)) store.closePaneMenu();
    };
    document.addEventListener('pointerdown', onPointerDown, true);
    return () => document.removeEventListener('pointerdown', onPointerDown, true);
  }, [open, store]);

  useEffect(() => {
    if (!open) return;
    const first = menu.current?.querySelector<HTMLElement>('[role="menuitem"]:not([aria-disabled="true"])');
    first?.focus();
  }, [open]);

  function onMenuKeydown(event: KeyboardEvent): void {
    if (event.key === 'Escape') {
      event.preventDefault();
      event.stopPropagation();
      close(true);
      return;
    }
    if (event.key !== 'ArrowDown' && event.key !== 'ArrowUp' && event.key !== 'Home' && event.key !== 'End') return;
    const options = Array.from(
      menu.current?.querySelectorAll<HTMLElement>('[role="menuitem"]:not([aria-disabled="true"])') ?? [],
    );
    if (!options.length) return;
    event.preventDefault();
    const current = options.indexOf(document.activeElement as HTMLElement);
    const at = event.key === 'Home' ? 0
      : event.key === 'End' ? options.length - 1
        : (current + (event.key === 'ArrowDown' ? 1 : -1) + options.length) % options.length;
    options[at]?.focus();
  }

  return (
    <div class="ws-more" ref={root}>
      <button type="button" class="icon-btn ws-more-btn" ref={trigger}
        aria-haspopup="menu" aria-expanded={open} aria-label={label} title="更多操作"
        onClick={() => store.togglePaneMenu(slot, sessionId)}>
        <svg class="icon" aria-hidden="true"><use href="#i-more-horizontal" /></svg>
      </button>
      {open && (
        <div class="ws-menu" role="menu" aria-label={label} ref={menu} onKeyDown={onMenuKeydown}>
          {items.map((item, index) => (
            <button key={item.label + index} type="button" role="menuitem" class="ws-menu-item"
              aria-disabled={item.disabled ? 'true' : undefined}
              title={item.hint}
              onClick={() => {
                // A disabled item still explains itself; it just does not run.
                if (item.disabled) return;
                close(true);
                item.run(trigger.current);
              }}>
              <span class="ws-menu-label">{item.label}</span>
              {item.hint && <span class="ws-menu-hint">{item.hint}</span>}
            </button>
          ))}
        </div>
      )}
    </div>
  );
}

/**
 * The poll re-sends the whole reading on every update, and `normalizeContextWindow` builds a fresh
 * object each time: without this the composer would re-render on every streamed token with nothing
 * new to draw. Only the fields the gauge reads are compared.
 */
function sameContextWindow(a: ContextWindowInfo | null, b: ContextWindowInfo | null): boolean {
  if (a === b) return true;
  if (!a || !b) return false;
  return a.used_tokens === b.used_tokens
    && a.window_tokens === b.window_tokens
    && (a.compact_tokens ?? null) === (b.compact_tokens ?? null)
    && Boolean(a.window_estimated) === Boolean(b.window_estimated)
    && Boolean(a.awaiting_post_compact) === Boolean(b.awaiting_post_compact)
    && Boolean(a.compacted) === Boolean(b.compacted)
    && (a.model ?? '') === (b.model ?? '')
    && (a.estimated_note ?? '') === (b.estimated_note ?? '');
}

function WorkspacePane({ slot, props }: { slot: Slot; props: WorkspaceProps }) {
  const { snapshot, store, adapters, runtime, poller, approvals, api, queue, settled, onSettled } = props;
  const { id, session, archive, mode, key } = paneDescriptor(snapshot, slot, runtime.terminalId(slot));
  const active = snapshot.activeSlot === slot;
  const visible = snapshot.viewMode === 'workspace' && (slot === 0 || snapshot.splitEnabled);
  const host = useRef<HTMLDivElement>(null);
  const transcript = useRef<TranscriptRenderer>();
  const [deliveries, setDeliveries] = useState<HubSession['steer_deliveries']>();
  const [contextWindow, setContextWindow] = useState<ContextWindowInfo | null>(null);
  const [cancelBusy, setCancelBusy] = useState(false);
  const [cancelError, setCancelError] = useState('');
  const cancelLock = useRef(false);
  const otherSlot: Slot = slot === 0 ? 1 : 0;
  const inOther = Boolean(id) && snapshot.splitSlots[otherSlot] === id;

  // A different session in a slot that did not remount still owns none of the last one's readings.
  const lastPaneId = useRef(id);
  useEffect(() => {
    if (lastPaneId.current === id) return;
    lastPaneId.current = id;
    setDeliveries(undefined);
    setContextWindow(null);
  }, [id]);

  useLayoutEffect(() => {
    if (!visible || !host.current || !id || !session) return;
    const target = host.current;
    if (mode === 'terminal') {
      const dispose = adapters.mountTerminal(target, id, () => !store.getSnapshot().splitEnabled);
      return dispose && runtime.mount(slot, key, dispose, { terminalId: id });
    }
    if (mode !== 'transcript') return;
    const registration = poller.register(slot, session, (data) => {
      transcript.current?.update(data);
      if (data.steer_deliveries) setDeliveries(normalizeSteerDeliveries(data.steer_deliveries));
      const page = data as TranscriptData & ContextWindowPayload & { has_more?: boolean; limit?: number };
      // The poll's gauge reading, not the row's: a turn moves it several times a second, and a
      // freshly typed message must move the ring before the next `/api/sessions` refresh does.
      setContextWindow((current) => {
        const next = normalizeContextWindow(page.context_window);
        return sameContextWindow(current, next) ? current : next;
      });
      const more = Boolean(page.has_more) && (page.limit ?? 400) < 400;
      if (!page.error && !runtime.revealFile(id, !more)) registration?.loadMore();
      props.onTranscript(id, data);
    });
    const renderer = adapters.mountTranscript(target, runtime.draft(id), {
      id, onLoadMore: () => registration?.loadMore(), onRetry: () => registration?.refresh(),
    });
    transcript.current = renderer;
    const forgetReader = runtime.setFileReader(id, {
      jump: (path) => renderer.jumpToFile?.(path) ?? false,
      refresh: () => registration?.refresh(),
    });
    renderer.reveal();
    return runtime.mount(slot, key, () => {
      registration?.dispose();
      forgetReader();
      renderer.dispose();
      transcript.current = undefined;
      target.replaceChildren();
    });
  }, [visible, key]);


  // A modal owns the screen: the background terminal parks its resize work instead of fighting for
  // layout, and resumes when the modal closes.
  useLayoutEffect(() => {
    if (!props.suspended || !id || mode !== 'terminal') return undefined;
    adapters.suspendTerminal?.(id, true);
    return () => adapters.suspendTerminal?.(id, false);
  }, [props.suspended, id, mode]);

  // The pane menu's 清空终端草稿 ask for this session, as a bump the panes below act on.
  const clearRequest = snapshot.draftClear && snapshot.draftClear.sessionId === id
    ? snapshot.draftClear.seq
    : 0;

  // A live `终端` pane mounts xterm, not the composer: the ask has no banner to reach there, so the
  // pane runs it itself instead of leaving the menu item a no-op.
  useLayoutEffect(() => {
    if (!id || mode !== 'terminal' || !clearRequest) return;
    void clearTerminalDraft(id, clearRequest, props.onClearDraft);
  }, [mode, clearRequest, id]);

  if (!id) return <section class="ws-pane ws-empty">选择会话或启动 Sub-Agent</section>;
  const model = session && (mode === 'transcript' || mode === 'terminal')
    ? deriveApprovalDeck(session, undefined, queue) : null;
  const requestKey = model ? interactionKey(id, model.request.request_id) : '';
  const deckPending = model && !approvals.answered.has(requestKey);
  const showSettled = active && settled?.id === id;
  const title = session ? sessionLabel(session) : archive?.title || id;

  async function cancel() {
    if (!id || cancelLock.current) return;
    cancelLock.current = true;
    setCancelBusy(true);
    setCancelError('');
    try {
      await adapters.cancelSession(id);
      void store.refreshSessions();
    } catch (error) {
      setCancelError(error instanceof Error ? error.message : String(error));
    } finally {
      cancelLock.current = false;
      setCancelBusy(false);
    }
  }

  /** Open the Inspector on a tab, from this pane's `⋯` menu (focus returns to it on close). */
  function openInspector(tab: InspectorTab, trigger: HTMLElement | null) {
    if (props.openInspector) {
      props.openInspector(id!, tab, trigger);
      return;
    }
    store.setActiveSlot(slot);
    store.openInspector(tab, id!);
  }

  const draftLocked = Boolean(session?.turn_open || session?.pending_interaction);
  const menuItems: PaneMenuItem[] = [
    {
      label: snapshot.splitEnabled ? '移至另一栏' : '在另一栏打开',
      disabled: inOther,
      hint: inOther ? '已在另一栏显示' : undefined,
      run: () => store.moveTabToSlot(id!, otherSlot),
    },
    { label: '打开检查器', run: (trigger) => openInspector('overview', trigger) },
    { label: '审批记录', run: (trigger) => openInspector('approvals', trigger) },
  ];
  if (session?.can_clear_draft) {
    menuItems.push({
      label: '清空终端草稿',
      disabled: draftLocked,
      hint: draftLocked ? '当前一轮进行中，结束后可清空' : '清掉 TUI 里未提交的输入（不会重发）',
      run: () => store.requestDraftClear(id!),
    });
  }

  const menuOpen = snapshot.paneMenu?.slot === slot && snapshot.paneMenu?.sessionId === id;

  // The composer belongs to the reading surfaces only. A live terminal keeps xterm (and the Deck
  // when this pane is the focused one) to itself, with no second message box underneath it.
  const readOnly = Boolean(session?.read_only || archive?.read_only);
  const showComposer = mode === 'transcript' || (mode === 'archive' && !readOnly);

  return (
    <section class="ws-pane" data-active={active} data-pane-slot={slot + 1} role="tabpanel"
      aria-label={title} onPointerDown={() => store.setActiveSlot(slot)} onFocusIn={() => store.setActiveSlot(slot)}>
      <header class="pane-head">
        {snapshot.splitEnabled && <span class="ws-slot-num">{slot + 1}</span>}
        <span class="status-dot" data-status={model?.request.escalated_by_reviewer ? 'escalated' : session?.status || archive?.status} />
        <strong class="ws-pane-title" title={title}>{title}</strong>
        <span class="ws-pane-status">{statusLabel(session?.status || archive?.status)}</span>
        {(mode === 'starting' || mode === 'transcript' || mode === 'terminal') && (
          <div class="segmented ws-pane-views" role="group" aria-label="会话视图">
            <button type="button" aria-pressed={snapshot.slotViews[slot] === 'transcript'}
              onClick={() => store.setSlotView(slot, 'transcript')}>记录</button>
            <button type="button" aria-pressed={snapshot.slotViews[slot] === 'terminal'}
              onClick={() => store.setSlotView(slot, 'terminal', { moveTerminal: true })}>终端</button>
          </div>
        )}
        <PaneMoreMenu
          label={`${title} 的更多操作`}
          open={menuOpen}
          slot={slot}
          sessionId={id!}
          store={store}
          items={menuItems}
        />
      </header>
      {(session?.needs_takeover || Boolean(session?.paused_by?.length)) && <div class="ws-notice" role="status">
        <span>{session?.needs_takeover ? '原来的控制者已离开，这个会话等待接管。' : ''}
          {session?.paused_by?.length ? `派发已暂停（${session.paused_by.join('、')}），本轮照常进行，新消息会排队。` : ''}</span>
        <button type="button" class="btn btn-sm" onClick={(event) => openInspector('overview', event.currentTarget)}>处理</button>
      </div>}
      <div class="pane-body">
        {(mode === 'terminal' || mode === 'transcript') && (
          <div class={mode === 'transcript' ? 'transcript-slot' : 'ws-terminal'} ref={host} />
        )}
        {mode === 'starting' && (
          <div class="ws-placeholder">
            <strong>{session?.queue || session?.status === 'queued' ? '等待启动' : '正在启动'}</strong>
            {session?.queue?.position ? <span>排队第 {session.queue.position} 位</span> : null}
            {(session?.queue?.engine || session?.queue?.group) && (
              <span>{[session.queue.engine, session.queue.group].filter(Boolean).join(' · ')}</span>
            )}
            <button class="btn" type="button" disabled={cancelBusy} onClick={() => void cancel()}>取消启动</button>
            {cancelError && <span role="alert" class="ad-error">{cancelError}</span>}
          </div>
        )}
        {mode === 'archive' && <div class="ws-placeholder">
          <strong>会话已结束</strong>
          {readOnly && <span>旧版历史，只读</span>}
          <button class="btn" type="button" onClick={() => adapters.openArchive(id)}>打开会话记录</button>
        </div>}
        {mode === 'missing' && <div class="ws-placeholder">找不到会话 {id}</div>}
      </div>
      {showSettled ? <div class="approval-deck ad-settled" role="status">
        {settled.text}{settled.principleRecorded && <span class="ad-recorded">原则已记录</span>}
      </div>
        : active && deckPending && session && model ? (
          <ApprovalDeck key={requestKey} model={model} session={session} api={api} state={approvals}
            refresh={() => { void store.refreshSessions(); }} accept={onSettled} step={props.stepAttention}
            ownsRequest={() => {
              const latest = store.getSnapshot();
              const open = latest.sessions.find((item) => item.session_id === id)?.pending_interaction;
              return latest.viewMode === 'workspace' && latest.activeSlot === slot && latest.splitSlots[slot] === id
                && open?.request_id === model.request.request_id && open.evidence === model.request.evidence;
            }} />
        ) : deckPending && <button type="button" class="ws-passive" onClick={() => store.setActiveSlot(slot)}>
          {model.approval ? '待审批' : '待回复'} · 切换至此栏
        </button>}
      {showComposer && (
        <SteerComposer
          session={session ?? null}
          sessionId={id!}
          archive={archive ?? null}
          ended={mode === 'archive'}
          deliveries={deliveries && mergeSteerDeliveries(deliveries, session?.steer_deliveries ?? [])}
          contextWindow={contextWindow ?? session?.context_window ?? archive?.context_window ?? null}
          suspended={props.suspended}
          clearRequest={clearRequest}
          onSend={props.onSendMessage}
          onClearDraft={props.onClearDraft}
        />
      )}
      <footer class="pane-foot">
        {session?.current_activity && <span title={session.current_activity}>{session.current_activity}</span>}
        {session?.cwd && <code title={session.cwd}>{session.cwd}</code>}
      </footer>
    </section>
  );
}

export function focusWorkspaceTab(root: ParentNode, id: string | null) {
  const tabs = Array.from(root.querySelectorAll<HTMLElement>('.ws-tab'));
  (tabs.find((tab) => tab.dataset.id === id) ?? root.querySelector<HTMLElement>('.ws-tab-new'))?.focus();
}

export function Workspace(props: WorkspaceProps) {
  const { snapshot, store } = props;
  const activeId = snapshot.splitSlots[snapshot.activeSlot];
  const sessions = new Map(snapshot.sessions.map((session) => [session.session_id, session]));
  const tabStrip = useRef<HTMLDivElement>(null);
  const stage = useRef<HTMLDivElement>(null);
  /** The tab being dragged, and whether the pointer is over the right half of the stage. */
  const [dragId, setDragId] = useState<string | null>(null);
  const [dropSide, setDropSide] = useState<Slot | null>(null);

  function close(id: string) {
    store.closeTab(id);
    if (tabStrip.current) {
      const updated = store.getSnapshot();
      focusWorkspaceTab(tabStrip.current, updated.splitSlots[updated.activeSlot]);
    }
  }

  function resetDrag() {
    setDragId(null);
    setDropSide(null);
  }

  /**
   * A tab dropped on the right half opens in slot 1 — which splits the pane when there is only one.
   * The menu (`⋯` → 移至另一栏) is the same action without a pointer, and the only one a keyboard
   * can reach; this gesture is an accelerator, not the sole path.
   */
  function onDragOver(event: DragEvent) {
    if (!dragId) return;
    const rect = stage.current?.getBoundingClientRect();
    if (!rect) return;
    const right = event.clientX > rect.left + rect.width / 2;
    event.preventDefault();
    if (event.dataTransfer) event.dataTransfer.dropEffect = 'move';
    setDropSide(right ? 1 : null);
  }

  function onDrop(event: DragEvent) {
    if (!dragId) return;
    event.preventDefault();
    if (dropSide === 1) store.moveTabToSlot(dragId, 1);
    resetDrag();
  }

  return (
    <div class="ws-shell" inert={Boolean(props.suspended)} data-split={snapshot.splitEnabled ? '2' : '1'}
      data-dragging={dragId ? 'tab' : undefined}>
      <div class="ws-tabs" ref={tabStrip}>
        <div class="ws-tabs-scroll" role="tablist" aria-label="打开的会话" onKeyDown={(ev) => {
          if (ev.key !== 'ArrowLeft' && ev.key !== 'ArrowRight') return;
          const ids = snapshot.openTabs;
          if (!ids.length) return;
          const index = ids.indexOf(activeId ?? '');
          const next = ids[(index + (ev.key === 'ArrowRight' ? 1 : -1) + ids.length) % ids.length];
          ev.preventDefault();
          store.openSession(next);
          if (tabStrip.current) focusWorkspaceTab(tabStrip.current, next);
        }}>
          {snapshot.openTabs.map((id, index) => {
            const session = sessions.get(id);
            const title = session ? sessionLabel(session) : id;
            const slot = id === activeId ? snapshot.activeSlot + 1
              : snapshot.splitSlots[0] === id ? 1 : snapshot.splitSlots[1] === id ? 2 : undefined;
            const unread = snapshot.unreadCounts[id] ?? 0;
            return (
              <div class="ws-tab-wrap" key={id} data-selected={id === activeId}>
                <button type="button" class="ws-tab" role="tab" data-id={id} data-slot={slot}
                  draggable
                  aria-selected={id === activeId} tabIndex={id === activeId || (!activeId && index === 0) ? 0 : -1}
                  onClick={() => store.openSession(id)} onAuxClick={(ev) => {
                    if (ev.button === 1) { ev.preventDefault(); close(id); }
                  }}
                  onDragStart={(ev) => {
                    setDragId(id);
                    if (ev.dataTransfer) {
                      ev.dataTransfer.effectAllowed = 'move';
                      ev.dataTransfer.setData('text/plain', id);
                    }
                  }}
                  onDragEnd={resetDrag}
                  title={title}>
                  <span class="status-dot" data-status={session?.pending_interaction?.escalated_by_reviewer ? 'escalated' : session?.status} />
                  <span class="engine-badge" title={engineLabel(session?.engine)}>{engineCode(session?.engine)}</span>
                  <span class="ws-tab-title">{title}</span>
                  {slot && <span class="ws-tab-slot">{slot}</span>}
                  {unread > 0 && <span class="ws-tab-unread" aria-label={unread + ' 条未读'} />}
                </button>
                <button type="button" class="ws-tab-close" aria-label={'关闭 ' + title} tabIndex={-1}
                  onClick={() => close(id)}>×</button>
              </div>
            );
          })}
        </div>
        <button type="button" class="icon-btn ws-tab-new" title="启动 Sub-Agent (Ctrl+N)"
          aria-label="启动 Sub-Agent" onClick={props.openLaunch}>+</button>
        <div class="grow" />
        <button type="button" class="btn btn-ghost btn-sm ws-split-toggle"
          aria-pressed={snapshot.splitEnabled} onClick={() => store.toggleSplit()}>
          <svg class="icon" aria-hidden="true"><use href="#i-columns" /></svg>分屏
        </button>
        <button type="button" class="btn btn-ghost btn-sm ws-inspector-toggle" aria-controls="inspectorDrawer"
          aria-expanded={snapshot.inspectorOpen} onClick={props.toggleInspector}>检查器</button>
      </div>
      <div class="ws-stage" ref={stage} data-split={snapshot.splitEnabled ? '2' : '1'}
        onDragOver={onDragOver} onDragLeave={(ev) => {
          if (ev.currentTarget === ev.target) setDropSide(null);
        }} onDrop={onDrop}>
        <WorkspacePane key={'first-' + snapshot.splitSlots[0]} slot={0} props={props} />
        {snapshot.splitEnabled && <WorkspacePane key={'second-' + snapshot.splitSlots[1]} slot={1} props={props} />}
        <div class="ws-drop-zone" data-visible={dragId ? 'true' : undefined}
          data-active={dropSide === 1 ? 'true' : undefined} aria-hidden="true">
          <span>{snapshot.splitEnabled ? '拖到此处在右栏打开' : '拖到此处分屏打开'}</span>
        </div>
      </div>
    </div>
  );
}
