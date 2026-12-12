import { render } from 'preact';
import { AttentionPill } from './AttentionPill';
import { FleetRail } from './FleetRail';
import { ReadOnlyWall } from './ReadOnlyWall';
import { createLaunchModal, LaunchModal } from './LaunchModal';
import type { LaunchModalOptions } from './LaunchModal';
import { createWorkspaceRuntime, focusWorkspaceTab, paneDescriptor, Workspace } from './Workspace';
import type { WorkspaceAdapters } from './Workspace';
import { InspectorDrawer } from './InspectorDrawer';
import type { InspectorApi } from './InspectorDrawer';
import { SteerComposer } from './SteerComposer';
import type { ClearDraftResult, SteerSendPayload, SteerSendResult } from './SteerComposer';
import { createPaneTerminalRegistry } from './pane-terminal';
import type { PaneTerminalHandle, Ticket } from './pane-terminal';
import { readTerminalTheme } from './terminal-theme';
import { createApprovalState, interactionKey, SETTLE_HOLD_MS } from './approval-deck';
import type { ApprovalApi, SettledResponse } from './approval-deck';
import { deriveFleetSections } from './fleet-derivations';
import { createHubStore } from './hub-store';
import type { HubApi, HubSnapshot, StoreStorage } from './hub-store';
import { normalizePendingInteraction } from './hub-types';
import type { ArchiveRecord, InspectorTab } from './hub-types';
import { installKeybinds, isTextOrTerminalTarget } from './keybinds';
import { createTranscriptPoller } from './transcript-poller';
import type { TranscriptData, TranscriptTransport } from './transcript-poller';

export interface Wave1Options {
  api: HubApi & TranscriptTransport & ApprovalApi & InspectorApi & {
    terminalTicket?(id: string, signal: AbortSignal): Promise<Ticket | null>;
  };
  adapters: Omit<WorkspaceAdapters, 'mountTerminal'> & Partial<Pick<WorkspaceAdapters, 'mountTerminal'>>;
  onSendMessage?(id: string, payload: SteerSendPayload): Promise<SteerSendResult>;
  onClearDraft?(id: string): Promise<ClearDraftResult>;
  launcher: Pick<LaunchModalOptions, 'submit' | 'modal' | 'onOpen' | 'onClose'>;
  document?: Document;
  storage?: StoreStorage | null;
  syncLegacy?(snapshot: HubSnapshot): void;
  onShellChange?(snapshot: HubSnapshot): void;
  openSettings(): void;
  revealFleet(): void;
}

interface GetStart {
  run(): void;
  signal: AbortSignal;
  abort(): void;
}

function createGetBudget() {
  const starts: number[] = [];
  const queue = new Set<GetStart>();
  let timer: ReturnType<typeof setTimeout> | undefined;

  function drain() {
    clearTimeout(timer);
    timer = undefined;
    const now = Date.now();
    while (starts.length && now - starts[0] >= 1000) starts.shift();
    for (const job of queue) {
      if (starts.length >= 10) break;
      queue.delete(job);
      job.signal.removeEventListener('abort', job.abort);
      starts.push(Date.now());
      job.run();
    }
    if (queue.size) timer = setTimeout(drain, Math.max(0, starts[0] + 1000 - Date.now()));
  }

  return function get<T>(signal: AbortSignal, start: () => Promise<T>): Promise<T> {
    return new Promise((resolve, reject) => {
      const job: GetStart = {
        signal,
        run: () => {
          try { resolve(start()); } catch (error) { reject(error); }
        },
        abort: () => {
          queue.delete(job);
          reject(signal.reason ?? new DOMException('Aborted', 'AbortError'));
          drain();
        },
      };
      if (signal.aborted) {
        job.abort();
        return;
      }
      queue.add(job);
      signal.addEventListener('abort', job.abort, { once: true });
      drain();
    });
  };
}

export function mountWave1(options: Wave1Options) {
  const doc = options.document ?? document;
  const find = (id: string) => doc.getElementById(id);
  const roots = {
    fleet: find('fleetRailMount'),
    workspace: find('workspaceMount'),
    attention: find('attnPillMount'),
    launch: find('launchModalMount'),
    inspector: find('inspectorDrawerMount'),
    historyComposer: find('historyComposerMount'),
  };
  const source = options.api;
  const lifetime = new AbortController();
  const get = createGetBudget();
  const listArchive: HubApi['listArchive'] = source.listArchive && ((query, options) =>
    get(options?.signal ?? lifetime.signal, () => source.listArchive!(query, options)));
  const api = {
    ...source,
    listSessions: () => get(lifetime.signal, () => source.listSessions()),
    listArchive,
    transcript: (id: string, limit: number, since: string, signal: AbortSignal) =>
      get(signal, () => source.transcript(id, limit, since, signal)),
    listApprovalPrinciples: (id: string, signal = lifetime.signal) =>
      get(signal, () => source.listApprovalPrinciples(id, signal)),
    getSessionDetail: source.getSessionDetail && ((id: string, signal: AbortSignal) =>
      get(signal, () => source.getSessionDetail!(id, signal))),
    getSessionApprovalReviews: source.getSessionApprovalReviews && ((id: string, limit: number, signal: AbortSignal) =>
      get(signal, () => source.getSessionApprovalReviews!(id, limit, signal))),
  };
  const store = createHubStore({
    api, document: doc, storage: options.storage, onLegacySync: options.syncLegacy,
  });
  const poller = createTranscriptPoller(api, doc);
  const approvals = createApprovalState();
  const terminals = createPaneTerminalRegistry({ readTheme: () => readTerminalTheme(doc.documentElement) });
  const terminalHandles = new Map<string, PaneTerminalHandle>();
  const adapters: WorkspaceAdapters = {
    ...options.adapters,
    mountTerminal: options.adapters.mountTerminal ?? ((container, id, propagate) => {
      const handle = terminals.mount({
        container, sessionId: id, propagate,
        ticket: (id, signal) => get(signal, () => source.terminalTicket?.(id, signal) ?? Promise.resolve(null)),
        isLive: (id) => store.getSnapshot().sessions.some((session) => session.session_id === id && session.process_alive),
        onClosed: () => { void store.refreshSessions(); },
      });
      terminalHandles.set(id, handle);
      return () => {
        if (terminalHandles.get(id) === handle) terminalHandles.delete(id);
        handle.dispose();
      };
    }),
    suspendTerminal: options.adapters.suspendTerminal ?? ((id, suspended) => {
      const handle = terminalHandles.get(id);
      if (suspended) handle?.suspend();
      else handle?.resume();
    }),
  };
  const updateTheme = () => terminals.updateTheme();
  doc.documentElement.addEventListener('hub:themechange', updateTheme);
  const runtime = createWorkspaceRuntime(adapters);
  let lastMode: HubSnapshot['viewMode'];
  let lastSplit: boolean;
  let wasInspectorOpen = false;
  let inspectorTrigger: HTMLElement | null = null;
  let historyRecord: ArchiveRecord | null = null;
  let settled: SettledResponse | null = null;
  let settleTimer: ReturnType<typeof setTimeout> | undefined;
  let destroyed = false;
  let lastHint = -Infinity;
  const transcriptMismatches = new Map<string, string>();

  const getSections = (snapshot: HubSnapshot) => deriveFleetSections(snapshot.sessions, {
    query: snapshot.fleetQuery,
    groupBy: snapshot.groupBy,
    collapsedGroups: snapshot.collapsedGroups,
  });
  const focusTab = (id: string | null) => {
    if (roots.workspace) focusWorkspaceTab(roots.workspace, id);
  };
  const openTab = (id: string) => {
    store.openSession(id);
    focusTab(id);
  };
  const focusAttention = (id: string | null) => {
    if (id) focusTab(id);
    roots.workspace?.querySelector<HTMLElement>('.ad-title')?.focus();
  };
  const openAttention = (id: string) => {
    store.openSession(id);
    focusAttention(id);
  };
  const isUnanswered = (item: { sessionId: string; requestId: string | null }) =>
    !approvals.answered.has(interactionKey(item.sessionId, item.requestId ?? ''));
  const launch = createLaunchModal({
    doc,
    ...options.launcher,
    onSuccess(session) {
      store.upsertSession(session);
      store.openSession(session.session_id);
      void store.refreshSessions();
    },
    focusSession: focusTab,
  });

  function stepAttention(direction: -1 | 1) {
    const snapshot = store.getSnapshot();
    const activeId = snapshot.splitSlots[snapshot.activeSlot];
    const requestId = snapshot.sessions.find((session) => session.session_id === activeId)
      ?.pending_interaction?.request_id;
    const queue = getSections(snapshot).attentionQueue.filter(isUnanswered);
    if (!queue.length) return;
    const current = queue.findIndex((item) => item.sessionId === activeId && item.requestId === requestId);
    const index = current < 0 ? (direction === 1 ? 0 : queue.length - 1)
      : (current + direction + queue.length) % queue.length;
    openAttention(queue[index].sessionId);
  }

  function onTranscript(id: string, data: TranscriptData) {
    if (data.error || destroyed) return;
    const session = store.getSnapshot().sessions.find((entry) => entry.session_id === id);
    if (!session) return;
    const snapshot = session.pending_interaction;
    const incoming = normalizePendingInteraction(data.pending_interaction);
    if (incoming?.request_id === snapshot?.request_id && incoming?.waiting_on === snapshot?.waiting_on
      && (!data.status || session.status === data.status)) {
      transcriptMismatches.delete(id);
      return;
    }
    const mismatch = JSON.stringify([
      snapshot?.request_id, snapshot?.waiting_on, session.status, incoming?.request_id, incoming?.waiting_on, data.status,
    ]);
    if (transcriptMismatches.get(id) === mismatch || Date.now() - lastHint < 2500) return;
    transcriptMismatches.set(id, mismatch);
    lastHint = Date.now();
    void store.refreshSessions();
  }

  function onSettled(result: SettledResponse) {
    if (destroyed) return;
    const snapshot = store.getSnapshot();
    const current = snapshot.sessions.find((session) => session.session_id === result.id)?.pending_interaction;
    if (snapshot.viewMode !== 'workspace' || snapshot.splitSlots[snapshot.activeSlot] !== result.id
      || (current && interactionKey(result.id, current.request_id) !== result.key)) {
      redraw(snapshot);
      return;
    }
    settled = result;
    clearTimeout(settleTimer);
    settleTimer = setTimeout(() => {
      settled = null;
      const current = store.getSnapshot();
      if (current.viewMode === 'workspace' && current.splitSlots[current.activeSlot] === result.id
        && result.queueIndex >= 0) {
        const next = getSections(current).attentionQueue.filter(isUnanswered);
        const target = next[result.queueIndex % next.length];
        if (target) openAttention(target.sessionId);
      }
      redraw(store.getSnapshot());
    }, SETTLE_HOLD_MS);
    redraw(snapshot);
  }

  function openArchive(id: string) {
    store.setViewMode('workspace');
    adapters.openArchive(id);
  }

  function toggleInspector() {
    if (store.getSnapshot().inspectorOpen) store.closeInspector();
    else openInspector(undefined, undefined, roots.workspace?.querySelector('.ws-inspector-toggle') ?? null);
  }

  function openInspector(id?: string, tab?: InspectorTab, trigger?: HTMLElement | null) {
    inspectorTrigger = trigger ?? (doc.activeElement instanceof HTMLElement ? doc.activeElement : null);
    if (inspectorTrigger === doc.body || roots.inspector?.contains(inspectorTrigger)) inspectorTrigger = null;
    store.openInspector(tab, id);
  }

  function openFile(id: string, path: string) {
    store.openSession(id);
    const snapshot = store.getSnapshot();
    if (paneDescriptor(snapshot, snapshot.activeSlot).mode === 'archive'
      || !snapshot.sessions.some((session) => session.session_id === id)) {
      adapters.openArchive(id, path);
      return;
    }
    store.setSlotView(snapshot.activeSlot, 'transcript');
    runtime.jumpToFile(id, path);
  }

  async function continueArchive(id: string, payload: SteerSendPayload) {
    const result = await options.onSendMessage?.(id, payload) ?? { ok: false, error: '无法发送消息' };
    if (result.ok && historyRecord?.session_id === id) {
      adapters.closeArchive();
      openTab(id);
    }
    return result;
  }

  function setArchiveRecord(record: ArchiveRecord | null) {
    if (destroyed) return;
    historyRecord = record;
    redraw(store.getSnapshot());
  }

  function redraw(snapshot: HubSnapshot) {
    if (snapshot.viewMode !== lastMode) {
      lastMode = snapshot.viewMode;
      poller.setEnabled(snapshot.viewMode === 'workspace');
      if (snapshot.viewMode === 'wall') adapters.closeArchive();
    }
    runtime.reconcile(snapshot);
    for (const id of transcriptMismatches.keys()) {
      if (!snapshot.splitSlots.includes(id)) transcriptMismatches.delete(id);
    }
    if (approvals.answered.size) {
      const pending = new Set(snapshot.sessions.flatMap((session) => session.pending_interaction
        ? [interactionKey(session.session_id, session.pending_interaction.request_id)] : []));
      for (const key of approvals.answered) if (!pending.has(key)) approvals.answered.delete(key);
    }
    const sections = getSections(snapshot);
    const queue = sections.attentionQueue.filter(isUnanswered);
    if (roots.fleet) render(<FleetRail snapshot={snapshot} sections={sections} actions={store}
      onNewSession={launch.open} onOpenArchiveRecord={openArchive} />, roots.fleet);
    if (roots.attention) render(<AttentionPill count={sections.attention.length}
      escalated={sections.attention.some((item) => item.escalated)} onReveal={options.revealFleet}
      onOpenTop={() => focusAttention(store.jumpAttention())} doc={doc} />, roots.attention);
    if (roots.workspace) render(snapshot.viewMode === 'workspace'
      ? <Workspace snapshot={snapshot} store={store} adapters={adapters} runtime={runtime}
          poller={poller} approvals={approvals} api={api} queue={queue} settled={settled}
          onSettled={onSettled} stepAttention={stepAttention} onTranscript={onTranscript}
          openLaunch={launch.open} toggleInspector={toggleInspector} openInspector={openInspector}
          suspended={Boolean(historyRecord)} onSendMessage={options.onSendMessage} onClearDraft={options.onClearDraft} />
      : <ReadOnlyWall snapshot={snapshot} sections={sections} actions={store} />, roots.workspace);
    if (lastSplit !== snapshot.splitEnabled) {
      lastSplit = snapshot.splitEnabled;
      for (const handle of terminalHandles.values()) handle.fit();
    }
    if (roots.inspector) render(<InspectorDrawer snapshot={snapshot} api={api} principles={approvals.principles}
      setTab={store.setInspectorTab} close={store.closeInspector} openSession={openTab} openFile={openFile}
      updateReviewer={(id, reviewer) => {
        const current = store.getSnapshot().sessions.find((session) => session.session_id === id);
        if (current) store.upsertSession({ ...current, ...reviewer });
      }} />, roots.inspector);
    if (wasInspectorOpen && !snapshot.inspectorOpen) {
      if (inspectorTrigger?.isConnected) inspectorTrigger.focus();
      else if (snapshot.viewMode === 'workspace') focusTab(snapshot.splitSlots[snapshot.activeSlot]);
      inspectorTrigger = null;
    }
    wasInspectorOpen = snapshot.inspectorOpen;
    if (roots.historyComposer) render(historyRecord
      ? <SteerComposer key={historyRecord.session_id} sessionId={historyRecord.session_id}
        session={null} archive={historyRecord} ended onSend={continueArchive} />
      : null, roots.historyComposer);
    options.onShellChange?.(snapshot);
  }

  const modalOpen = () => Boolean(doc.querySelector('.modal-backdrop:not([hidden])'));
  const outsideModal = (action: () => void) => () => { if (!modalOpen()) action(); };
  const deckClick = (attribute: string, value: string) => {
    if (modalOpen()) return;
    const deck = roots.workspace?.querySelector('.approval-deck:not(.ad-settled)');
    deck?.querySelector<HTMLButtonElement>('[' + attribute + '="' + value + '"]')?.click();
  };
  const fleetRow = () => doc.activeElement?.closest<HTMLElement>('.fl-row');
  const navigate = (direction: -1 | 1, fleet: boolean) => {
    const rows = Array.from(roots.fleet?.querySelectorAll<HTMLElement>('.fl-row') ?? []);
    const snapshot = store.getSnapshot();
    if (fleet) {
      const current = rows.findIndex((row) => row === fleetRow());
      const next = current < 0 ? (direction === 1 ? 0 : rows.length - 1) : current + direction;
      rows[Math.max(0, Math.min(rows.length - 1, next))]?.focus();
      return;
    }
    const ids = rows.map((row) => row.dataset.id).filter((id): id is string => Boolean(id));
    const active = snapshot.splitSlots[snapshot.activeSlot];
    const index = ids.indexOf(active ?? '');
    const next = ids[(index + direction + ids.length) % ids.length];
    if (next) openTab(next);
  };
  const uninstallKeys = installKeybinds({
    launch: outsideModal(launch.open),
    settings: outsideModal(options.openSettings),
    closeTab: outsideModal(() => {
      const snap = store.getSnapshot();
      const id = snap.splitSlots[snap.activeSlot];
      if (id && snap.viewMode === 'workspace') {
        store.closeTab(id);
        const next = store.getSnapshot();
        focusTab(next.splitSlots[next.activeSlot]);
      }
    }),
    toggleSplit: outsideModal(() => {
      if (store.getSnapshot().viewMode === 'workspace') store.toggleSplit();
    }),
    slotViewToggle: outsideModal(() => {
      const snapshot = store.getSnapshot();
      if (snapshot.viewMode !== 'workspace') return;
      const slot = snapshot.activeSlot;
      store.setSlotView(slot, snapshot.slotViews[slot] === 'terminal' ? 'transcript' : 'terminal', { moveTerminal: true });
    }),
    inspectorToggle: outsideModal(() => {
      const snapshot = store.getSnapshot();
      if (snapshot.viewMode !== 'workspace') return;
      if (snapshot.inspectorOpen) store.closeInspector();
      else openInspector();
    }),
    contextExpand: outsideModal(() => {
      const pane = roots.workspace?.querySelector('.ws-pane[data-active="true"]');
      const expand = pane?.querySelector<HTMLElement>('.sc-pending-expand');
      if (expand) expand.click();
      else pane?.querySelector<HTMLTextAreaElement>('form.tx-compose textarea')?.focus();
    }),
    submit: () => {
      if (launch.isOpen()) {
        doc.querySelector<HTMLFormElement>('#launcherForm')?.requestSubmit();
        return;
      }
      const active = doc.activeElement;
      if (modalOpen()) {
        const form = active?.closest<HTMLFormElement>('#historyComposerMount form.tx-compose');
        if (form && !form.querySelector('textarea:disabled')) form.requestSubmit();
        return;
      }
      if (active?.closest('.xterm')) return;
      const form = active?.closest<HTMLFormElement>('form.ad-feedback, form.tx-compose')
        ?? roots.workspace?.querySelector<HTMLFormElement>('.ws-pane[data-active="true"] .tx-compose');
      if (form && !form.hidden && !form.querySelector('textarea:disabled')) form.requestSubmit();
    },
    escape: () => {
      if (modalOpen()) return false; // The existing modal stack owns the topmost dialog.
      const snapshot = store.getSnapshot();
      // A pane `⋯` menu is the most specific surface in the console: Escape closes it and nothing
      // else — one keystroke, one layer, even when the Inspector is open behind it.
      if (snapshot.paneMenu) {
        store.closePaneMenu();
        return true;
      }
      if (snapshot.inspectorOpen && snapshot.viewMode === 'workspace') store.closeInspector();
      else if (snapshot.viewMode === 'wall') store.setViewMode('workspace');
      else return false;
      return true;
    },
    sessionPrev: outsideModal(() => navigate(-1, false)),
    sessionNext: outsideModal(() => navigate(1, false)),
    attentionFirst: outsideModal(() => focusAttention(store.jumpAttention())),
    attentionPrev: outsideModal(() => stepAttention(-1)),
    attentionNext: outsideModal(() => stepAttention(1)),
    fleetNext: outsideModal(() => navigate(1, true)),
    fleetPrev: outsideModal(() => navigate(-1, true)),
    fleetOpen: outsideModal(() => fleetRow()?.click()),
    fleetToggleSelect: outsideModal(() => {
      const id = fleetRow()?.dataset.id;
      if (id) store.toggleSelection(id);
    }),
    fleetTerminate: outsideModal(() => fleetRow()?.querySelector<HTMLButtonElement>('.fl-act-danger')?.click()),
    focusFleetSearch: outsideModal(() => {
      options.revealFleet();
      roots.fleet?.querySelector<HTMLInputElement>('.fl-search-input')?.focus();
    }),
    deckApproveOnce: () => deckClick('data-ad-shortcut', 'a'),
    deckApproveSession: () => deckClick('data-ad-shortcut', 's'),
    deckDeny: () => deckClick('data-ad-shortcut', 'r'),
    deckDenyFeedback: () => deckClick('data-ad-shortcut', 'c'),
    deckPrinciple: () => deckClick('data-ad-shortcut', 'p'),
    deckChoice: (index) => deckClick('data-ad-choice', String(index)),
    slotView: (view) => {
      if (!modalOpen() && store.getSnapshot().viewMode === 'workspace') {
        store.setSlotView(store.getSnapshot().activeSlot, view, { moveTerminal: true });
      }
    },
  }, {
    document: doc,
    isDeckOpen: () => !isTextOrTerminalTarget(doc.activeElement)
      && Boolean(roots.workspace?.querySelector('.approval-deck:not(.ad-settled)')),
    // The drawer element stays mounted while closed, so openness comes from the store that owns it.
    isInspectorOpen: () => {
      const snapshot = store.getSnapshot();
      return snapshot.inspectorOpen && snapshot.viewMode === 'workspace';
    },
  });

  if (roots.launch) render(<LaunchModal controller={launch} />, roots.launch);
  const unsubscribe = store.subscribe(redraw);
  redraw(store.getSnapshot());
  store.start();
  return {
    store, launch, openTab, setArchiveRecord, startArchiveGet: get,
    destroy() {
      destroyed = true;
      unsubscribe();
      store.stop();
      uninstallKeys();
      clearTimeout(settleTimer);
      poller.destroy();
      runtime.stop();
      for (const root of Object.values(roots)) if (root) render(null, root);
      lifetime.abort();
      terminals.disposeAll();
      doc.documentElement.removeEventListener('hub:themechange', updateTheme);
      adapters.closeArchive();
    },
  };
}
