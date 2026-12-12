import { render } from 'preact';
import { AttentionPill } from './AttentionPill';
import { FleetRail } from './FleetRail';
import { ReadOnlyWall } from './ReadOnlyWall';
import { createLaunchModal, LaunchModal } from './LaunchModal';
import type { LaunchModalOptions } from './LaunchModal';
import { createWorkspaceRuntime, focusWorkspaceTab, InspectorDrawer, Workspace } from './Workspace';
import type { WorkspaceAdapters } from './Workspace';
import { createApprovalState, interactionKey, SETTLE_HOLD_MS } from './approval-deck';
import type { ApprovalApi, SettledResponse } from './approval-deck';
import { deriveFleetSections } from './fleet-derivations';
import { createHubStore } from './hub-store';
import type { HubApi, HubSnapshot, StoreStorage } from './hub-store';
import { normalizePendingInteraction } from './hub-types';
import { installKeybinds, isTextOrTerminalTarget } from './keybinds';
import { createTranscriptPoller } from './transcript-poller';
import type { TranscriptData, TranscriptTransport } from './transcript-poller';

export interface Wave1Options {
  api: HubApi & TranscriptTransport & ApprovalApi;
  adapters: WorkspaceAdapters;
  launcher: Pick<LaunchModalOptions, 'submit' | 'modal' | 'onOpen' | 'onClose'>;
  document?: Document;
  storage?: StoreStorage | null;
  syncLegacy?(snapshot: HubSnapshot): void;
  onShellChange?(snapshot: HubSnapshot): void;
  openSettings(): void;
  revealFleet(): void;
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
  };
  const api = options.api;
  const store = createHubStore({
    api, document: doc, storage: options.storage, onLegacySync: options.syncLegacy,
  });
  const poller = createTranscriptPoller(api, doc);
  const approvals = createApprovalState();
  const runtime = createWorkspaceRuntime(options.adapters);
  let lastMode: HubSnapshot['viewMode'];
  let inspectorTrigger: HTMLElement | null = null;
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
    options.adapters.openArchive(id);
  }

  function toggleInspector() {
    const { inspectorOpen } = store.getSnapshot();
    if (!inspectorOpen) inspectorTrigger = roots.workspace?.querySelector('.ws-inspector-toggle') ?? null;
    store.toggleInspector();
    if (inspectorOpen) {
      inspectorTrigger?.focus();
      inspectorTrigger = null;
    }
  }

  function redraw(snapshot: HubSnapshot) {
    if (snapshot.viewMode !== lastMode) {
      lastMode = snapshot.viewMode;
      poller.setEnabled(snapshot.viewMode === 'workspace');
      if (snapshot.viewMode === 'wall') options.adapters.closeArchive();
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
      ? <Workspace snapshot={snapshot} store={store} adapters={options.adapters} runtime={runtime}
          poller={poller} approvals={approvals} api={api} queue={queue} settled={settled}
          onSettled={onSettled} stepAttention={stepAttention} onTranscript={onTranscript}
          openLaunch={launch.open} toggleInspector={toggleInspector} />
      : <ReadOnlyWall snapshot={snapshot} sections={sections} actions={store} />, roots.workspace);
    if (roots.inspector) render(snapshot.inspectorOpen && snapshot.viewMode === 'workspace'
      ? <InspectorDrawer close={toggleInspector} /> : null, roots.inspector);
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
    submit: () => {
      if (launch.isOpen()) {
        doc.querySelector<HTMLFormElement>('#launcherForm')?.requestSubmit();
        return;
      }
      if (modalOpen()) return;
      const active = doc.activeElement;
      if (active?.closest('.xterm')) return;
      const form = active?.closest<HTMLFormElement>('form.ad-feedback, form.tx-compose')
        ?? roots.workspace?.querySelector<HTMLFormElement>('.ws-pane[data-active="true"] .tx-compose');
      if (form && !form.hidden && !form.querySelector('textarea:disabled')) form.requestSubmit();
    },
    escape: () => {
      if (modalOpen()) return false; // The existing modal stack owns the topmost dialog.
      const snapshot = store.getSnapshot();
      if (snapshot.inspectorOpen && snapshot.viewMode === 'workspace') toggleInspector();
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
  });

  if (roots.launch) render(<LaunchModal controller={launch} />, roots.launch);
  const unsubscribe = store.subscribe(redraw);
  redraw(store.getSnapshot());
  store.start();
  return {
    store, launch, openTab,
    destroy() {
      destroyed = true;
      unsubscribe();
      store.stop();
      uninstallKeys();
      clearTimeout(settleTimer);
      poller.destroy();
      runtime.stop();
      options.adapters.closeArchive();
      for (const root of Object.values(roots)) if (root) render(null, root);
    },
  };
}
