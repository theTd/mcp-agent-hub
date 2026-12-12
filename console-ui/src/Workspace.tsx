import { useLayoutEffect, useRef, useState } from 'preact/hooks';
import { ApprovalDeck } from './ApprovalDeck';
import { deriveApprovalDeck, interactionKey } from './approval-deck';
import type { ApprovalApi, ApprovalState, SettledResponse } from './approval-deck';
import { engineCode, engineLabel, sessionLabel, statusLabel } from './fleet-derivations';
import type { HubSnapshot, HubStore } from './hub-store';
import { COMPLETED_STATUSES } from './hub-types';
import type { AttentionItem, SlotView } from './hub-types';
import { isStartingSession } from './transcript-poller';
import type { TranscriptData, TranscriptPoller } from './transcript-poller';

type Slot = 0 | 1;
type PaneMode = SlotView | 'starting' | 'archive' | 'missing';

interface TranscriptRenderer {
  update(data: TranscriptData): void;
  setPendingInteraction(pending: boolean): void;
  reveal(): void;
  dispose(): void;
}

export interface WorkspaceAdapters {
  createTranscriptUiState(): unknown;
  mountTranscript(host: HTMLElement, ui: unknown, options: {
    id: string; onLoadMore(): void; onRetry(): void;
  }): TranscriptRenderer;
  mountTerminal(host: HTMLElement, id: string, propagate: () => boolean): (() => void) | undefined;
  openArchive(id: string): void;
  openReviewerHistory?(id: string): void;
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
  return {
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
}

function WorkspacePane({ slot, props }: { slot: Slot; props: WorkspaceProps }) {
  const { snapshot, store, adapters, runtime, poller, approvals, api, queue, settled, onSettled } = props;
  const { id, session, archive, mode, key } = paneDescriptor(snapshot, slot, runtime.terminalId(slot));
  const active = snapshot.activeSlot === slot;
  const visible = snapshot.viewMode === 'workspace' && (slot === 0 || snapshot.splitEnabled);
  const host = useRef<HTMLDivElement>(null);
  const transcript = useRef<TranscriptRenderer>();
  const [cancelBusy, setCancelBusy] = useState(false);
  const [cancelError, setCancelError] = useState('');
  const cancelLock = useRef(false);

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
      props.onTranscript(id, data);
    });
    const renderer = adapters.mountTranscript(target, runtime.draft(id), {
      id, onLoadMore: () => registration?.loadMore(), onRetry: () => registration?.refresh(),
    });
    transcript.current = renderer;
    renderer.reveal();
    return runtime.mount(slot, key, () => {
      registration?.dispose();
      renderer.dispose();
      transcript.current = undefined;
      target.replaceChildren();
    });
  }, [visible, key]);

  useLayoutEffect(() => {
    transcript.current?.setPendingInteraction(Boolean(session?.pending_interaction));
  }, [key, visible, session?.pending_interaction]);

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

  return (
    <section class="ws-pane" data-active={active} data-pane-slot={slot + 1} role="tabpanel"
      aria-label={title} onPointerDown={() => store.setActiveSlot(slot)} onFocusIn={() => store.setActiveSlot(slot)}>
      <header class="pane-head">
        {snapshot.splitEnabled && <span class="ws-slot-num">{slot + 1}</span>}
        <span class="status-dot" data-status={model?.request.escalated_by_reviewer ? 'escalated' : session?.status || archive?.status} />
        <strong class="ws-pane-title" title={title}>{title}</strong>
        <span class="ws-pane-status">{statusLabel(session?.status || archive?.status)}</span>
        {id && session && model?.approval && adapters.openReviewerHistory && (
          <button type="button" class="btn btn-ghost btn-sm ws-review-history"
            onClick={() => adapters.openReviewerHistory?.(id)}>审批记录</button>
        )}
        {(mode === 'starting' || mode === 'transcript' || mode === 'terminal') && (
          <div class="segmented ws-pane-views" role="group" aria-label="会话视图">
            <button type="button" aria-pressed={snapshot.slotViews[slot] === 'transcript'}
              onClick={() => store.setSlotView(slot, 'transcript')}>记录</button>
            <button type="button" aria-pressed={snapshot.slotViews[slot] === 'terminal'}
              onClick={() => store.setSlotView(slot, 'terminal', { moveTerminal: true })}>终端</button>
          </div>
        )}
      </header>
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
              return latest.viewMode === 'workspace' && latest.activeSlot === slot && latest.splitSlots[slot] === id
                && latest.sessions.find((item) => item.session_id === id)?.pending_interaction?.request_id
                === model.request.request_id;
            }} />
        ) : deckPending && <button type="button" class="ws-passive" onClick={() => store.setActiveSlot(slot)}>
          {model.approval ? '待审批' : '待回复'} · 切换至此栏
        </button>}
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
  function close(id: string) {
    store.closeTab(id);
    if (tabStrip.current) {
      const updated = store.getSnapshot();
      focusWorkspaceTab(tabStrip.current, updated.splitSlots[updated.activeSlot]);
    }
  }
  return (
    <div class="ws-shell" data-split={snapshot.splitEnabled ? '2' : '1'}>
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
                  aria-selected={id === activeId} tabIndex={id === activeId || (!activeId && index === 0) ? 0 : -1}
                  onClick={() => store.openSession(id)} onAuxClick={(ev) => {
                    if (ev.button === 1) { ev.preventDefault(); close(id); }
                  }} title={title}>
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
      <div class="ws-stage" data-split={snapshot.splitEnabled ? '2' : '1'}>
        <WorkspacePane key={'first-' + snapshot.splitSlots[0]} slot={0} props={props} />
        {snapshot.splitEnabled && <WorkspacePane key={'second-' + snapshot.splitSlots[1]} slot={1} props={props} />}
      </div>
    </div>
  );
}

export function InspectorDrawer({ close }: { close(): void }) {
  const button = useRef<HTMLButtonElement>(null);
  useLayoutEffect(() => { button.current?.focus(); }, []);
  return (
    <aside id="inspectorDrawer" class="ws-inspector" aria-labelledby="inspectorTitle">
      <header><strong id="inspectorTitle">检查器 · Wave 2 交付</strong>
        <button type="button" class="icon-btn" aria-label="关闭检查器" ref={button} onClick={close}>×</button>
      </header>
    </aside>
  );
}
