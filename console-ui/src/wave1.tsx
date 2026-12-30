import { render } from 'preact';
import { RoutingSwitcher } from './RoutingSwitcher';
import { AttentionPill } from './AttentionPill';
import { DoubaoDegradedBanner } from './DoubaoDegradedBanner';
import { FleetRail } from './FleetRail';
import { ReadOnlyWall } from './ReadOnlyWall';
import { CommandPalette, failureFromStatus, QuickLaunchModal, ShortcutSheet, type QuickLaunchModalProps } from './commands';
import type {
  EngineCatalog, LaunchedRecord, LaunchOutcome, LaunchPorts, LaunchProfile,
  LaunchSeed, LaunchSessionSummary, PaletteAction, PaletteArchiveSession,
} from './commands';
import { isSettingsPageId, normalizeProfiles, normalizeRoutingCriticRecent, SETTINGS_PAGES, SettingsWorkbench } from './settings';
import type {
  ProfilesPayload, ProfileRecipe, ReviewerProbeResult, RoutingCriticPayload, ReviewerPayload,
  SettingsPageId, SettingsPorts, LoadedSettings, SettingsUpdateStatus, UpdatePreferences, UpdateRequestAck, UpdateSnapshot,
} from './settings';
import { consoleTheme, type ThemeController } from './theme';
import type { UpdateController, UpdateViewState } from './update-controller';
import { banner, clearBanner, snackbar } from './feedback';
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
import { createHubStore, hubConnectionState } from './hub-store';
import type { HubApi, HubSnapshot, StoreStorage } from './hub-store';
import { normalizePendingInteraction, normalizeSession } from './hub-types';
import type { ArchiveRecord, InspectorTab } from './hub-types';
import { installKeybinds, isTextOrTerminalTarget, KEYBIND_CATALOG } from './keybinds';
import { createTranscriptPoller } from './transcript-poller';
import type { TranscriptData, TranscriptRegistration, TranscriptTransport } from './transcript-poller';

interface ConsoleApi {
  engineAccounts?: SettingsPorts['accounts'];
  listProfiles(refresh?: boolean): Promise<ProfilesPayload>;
  rescanProfiles?(): Promise<ProfilesPayload>;
  getRoutingCriticConfig?(): Promise<RoutingCriticPayload | null>;
  getRoutingCriticRecent?(query?: { limit?: number; windowHours?: number }): Promise<unknown>;
  getApprovalReviewerConfig?(): Promise<ReviewerPayload | null>;
  testApprovalReviewerConfig?(): Promise<unknown>;
  saveProfile(profile: ProfileRecipe | Parameters<SettingsPorts['saveProfile']>[0],
    options?: Parameters<SettingsPorts['saveProfile']>[1]): Promise<ProfilesPayload & { profile: ProfileRecipe }>;
  deleteProfile(id: string): Promise<ProfilesPayload>;
  toggleEngine(...args: Parameters<SettingsPorts['setEngineEnabled']>): Promise<ProfilesPayload>;
  toggleEngineModel(...args: Parameters<SettingsPorts['setModelEnabled']>): Promise<ProfilesPayload>;
  toggleEngineModelsBatch(...args: Parameters<SettingsPorts['setModelsEnabled']>): Promise<ProfilesPayload>;
  toggleEngineModelGroup(...args: Parameters<SettingsPorts['setModelGroupEnabled']>): Promise<ProfilesPayload>;
  setModelNote(...args: Parameters<SettingsPorts['setModelNote']>): Promise<ProfilesPayload>;
  saveGlobalConcurrency(...args: Parameters<SettingsPorts['saveGlobalConcurrency']>): Promise<ProfilesPayload>;
  setEngineConcurrency(...args: Parameters<SettingsPorts['saveEngineConcurrency']>): Promise<ProfilesPayload>;
  routingStatus?(signal: AbortSignal): Promise<{ version: number; id: string; source: string }>;
  saveRoutingGuide(...args: Parameters<SettingsPorts['saveRoutingGuide']>): Promise<ProfilesPayload>;
  saveRoutingCriticConfig: SettingsPorts['saveRoutingCriticConfig'];
  saveApprovalReviewerConfig: SettingsPorts['saveReviewerConfig'];
  testRoutingCriticConfig: SettingsPorts['testRoutingCriticConfig'];
  requestDesktopApp(body: { action: 'open_logs' } | {
    action: 'save_update_preferences'; preferences: UpdatePreferences;
  } | { action: 'account_login'; account_id: string }): Promise<UpdateRequestAck>;
  launchPreview: LaunchPorts['previewLaunch'];
  createSession(body: Parameters<LaunchPorts['submitLaunch']>[0] & { queue_if_full: boolean }): Promise<{
    session: unknown;
  }>;
}

const PALETTE_ACTIONS: readonly PaletteAction[] = [
  { id: 'launch', label: '新建会话', keys: ['Ctrl', 'N'] },
  { id: 'attention', label: '跳到第一个需要处理', keys: ['Alt', 'A'] },
  { id: 'wall', label: '切换工作区 / 缩略墙' },
  { id: 'shortcuts', label: '快捷键速查', keys: ['?'] },
];

const UPDATE_REFUSALS: Partial<Record<string, string>> = {
  busy: '正在处理另一个更新操作，请稍后再试',
  conflict: '更新状态已变化，请重新查看',
  rate_limited: '操作过于频繁，请稍后再试',
  unavailable: '更新状态已变化，请刷新后重试',
  unsupported: '当前页面不支持桌面更新',
};

const updateSnapshot = (view?: UpdateViewState): UpdateSnapshot => ({
  status: (view?.status ?? null) as SettingsUpdateStatus | null, descriptor: view?.button ?? null,
  answered: view?.answered ?? true,
});

const PREFS_KEY = 'subAgentHub.console.prefs.v1';
const LEGACY_DIALOG = '#historyModal:not([hidden]), #confirmDialog:not([hidden])';
type CommandModal = 'launch' | 'palette' | 'shortcuts';

function readConsolePrefs(storage: StoreStorage | null): Record<string, unknown> {
  try { return JSON.parse(storage?.getItem(PREFS_KEY) ?? '{}') ?? {}; }
  catch { return {}; }
}

function recents(...values: unknown[]): string[] {
  return [...new Set(values.flat().filter((item): item is string =>
    typeof item === 'string' && Boolean(item.trim())))].slice(0, 8);
}

export interface Wave1Options {
  api: HubApi & TranscriptTransport & ApprovalApi & InspectorApi & ConsoleApi & {
    terminalTicket?(id: string, signal: AbortSignal): Promise<Ticket | null>;
  };
  adapters: Omit<WorkspaceAdapters, 'mountTerminal'> & Partial<Pick<WorkspaceAdapters, 'mountTerminal'>>;
  onSendMessage?(id: string, payload: SteerSendPayload): Promise<SteerSendResult>;
  onClearDraft?(id: string): Promise<ClearDraftResult>;
  getBudget?: ReturnType<typeof createGetBudget>;
  /** What the Hub behind `api` cannot do. The controls stay visible, locked, with the reason. */
  limits?: { settings?: SettingsPorts['limits']; launch?: QuickLaunchModalProps['limit'] };
  updateController?: UpdateController | null;
  theme?: ThemeController;
  document?: Document;
  storage?: StoreStorage | null;
  syncLegacy?(snapshot: HubSnapshot): void;
  onShellChange?(snapshot: HubSnapshot): void;
  revealFleet(): void;
}

// Reserve the tenth GET per rolling second for the native desktop shell.
interface GetStart {
  run(): void;
  signal: AbortSignal;
  abort(): void;
}

export function createGetBudget() {
  const starts: number[] = [];
  const queue = new Set<GetStart>();
  let timer: ReturnType<typeof setTimeout> | undefined;

  function drain() {
    clearTimeout(timer);
    timer = undefined;
    const now = Date.now();
    while (starts.length && now - starts[0] >= 1000) starts.shift();
    for (const job of queue) {
      if (starts.length >= 9) break;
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

/**
 * The Doubao degradation banner's own host, first in `#bannerSlot` so it sits directly under the top
 * bar above the feedback layer's stack; that stack is created and owned by `feedback.ts`, never here.
 */
function mountDoubaoBannerHost(slot: HTMLElement | null): HTMLElement | null {
  if (!slot) return null;
  const host = slot.ownerDocument.createElement('div');
  host.className = 'doubao-banner-host';
  slot.prepend(host);
  return host;
}

export function mountWave1(options: Wave1Options) {
  const doc = options.document ?? document;
  const find = (id: string) => doc.getElementById(id);
  const roots = {
    routing: find('routingIsland'),
    fleet: find('fleetRailMount'),
    workspace: find('workspaceMount'),
    attention: find('attnPillMount'),
    launch: find('quickLaunchMount'),
    palette: find('commandPaletteMount'),
    shortcuts: find('shortcutSheetMount'),
    settings: find('settingsWorkbenchMount'),
    inspector: find('inspectorDrawerMount'),
    historyComposer: find('historyComposerMount'),
    doubaoDegraded: mountDoubaoBannerHost(find('bannerSlot')),
  };
  const source = options.api;
  const lifetime = new AbortController();
  const get = options.getBudget ?? createGetBudget();
  const listArchive: HubApi['listArchive'] = source.listArchive && ((query, options) =>
    get(options?.signal ?? lifetime.signal, () => source.listArchive!(query, options)));
  /** A change that the session rows show: read them again once it is through. */
  const listed = <A extends unknown[], R>(change?: (...args: A) => Promise<R>) => change && (async (...args: A) => {
    const result = await change(...args);
    void store.refreshSessions();
    return result;
  });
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
    releaseControl: listed(source.releaseControl),
    handOff: listed(source.handOff),
    pauseDispatch: listed(source.pauseDispatch),
  };
  const store = createHubStore({
    api, document: doc, storage: options.storage, onLegacySync: options.syncLegacy,
  });
  const transcriptPoller = createTranscriptPoller(api, doc);
  const transcriptReaders = new Map<0 | 1, () => void>();
  let transcriptsEnabled = true;
  const poller = {
    ...transcriptPoller,
    register(...args: Parameters<typeof transcriptPoller.register>) {
      const [slot] = args;
      let reader: TranscriptRegistration | null = null;
      let pages = 0;
      const attach = () => {
        reader = transcriptPoller.register(...args);
        for (let page = 0; page < pages; page += 1) reader?.loadMore();
      };
      transcriptReaders.set(slot, attach);
      attach();
      return {
        loadMore() {
          pages = Math.min(3, pages + 1);
          reader?.loadMore();
        },
        refresh: () => reader?.refresh(),
        dispose() {
          if (transcriptReaders.get(slot) === attach) transcriptReaders.delete(slot);
          reader?.dispose();
        },
      };
    },
  };

  function setTranscriptsEnabled(enabled: boolean) {
    if (transcriptsEnabled === enabled) return;
    transcriptsEnabled = enabled;
    transcriptPoller.setEnabled(enabled);
    if (enabled) {
      // setEnabled(false) drops poller registrations. Reattach visible readers to their existing panes.
      for (const attach of transcriptReaders.values()) attach();
    }
  }

  const theme = options.theme ?? consoleTheme();
  const storage = options.storage ?? null;
  const prefs = readConsolePrefs(storage);
  let recentProfileIds = recents(prefs.recentProfileIds, prefs.lastProfileId);
  let recentCwds = recents(prefs.recentCwds);
  let settingsOpen = false;
  let settingsPage: SettingsPageId | null = null;
  let settingsAnchor: string | null = null;
  let settingsOpener: HTMLElement | null = null;
  let settingsRefresh = 0;
  let commandModal: CommandModal | null = null;
  let commandOpener: HTMLElement | null = null;
  let launchSeed: LaunchSeed | null = null;
  let profileData: ProfilesPayload = {};
  let routingCritic: RoutingCriticPayload | null = null;
  let reviewer: ReviewerPayload | null = null;
  let catalogVersion = 0;
  let routingCriticVersion = 0;
  let reviewerVersion = 0;
  let profiles: LaunchProfile[] = [];
  let engines: EngineCatalog = {};
  let renderedRestartId: string | null = null;
  const inertSiblings = new Set<Element>();
  const approvals = createApprovalState();
  const terminals = createPaneTerminalRegistry({ readTheme: () => readTerminalTheme(doc.documentElement) });
  const terminalHandles = new Map<string, PaneTerminalHandle>();
  const adapters: WorkspaceAdapters = {
    ...options.adapters,
    mountTerminal: options.adapters.mountTerminal ?? ((container, id, propagate) => {
      const session = store.getSnapshot().sessions.find((row) => row.session_id === id);
      const handle = terminals.mount({
        container, sessionId: id, propagate,
        // omp.rs starts this grid and holds it while observing a prompt. The replay
        // stream carries cursor moves but no size changes.
        replayGrid: session?.engine === 'omp' ? { cols: 160, rows: 48 } : undefined,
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
  const routingChannel = roots.routing && typeof BroadcastChannel !== 'undefined'
    ? new BroadcastChannel('hub.routing.changed') : null;
  const syncRouting = async () => {
    try {
      await loadSettings();
      if (destroyed) return;
      settingsRefresh += 1;
      renderSettings(store.getSnapshot());
    } catch {
      if (!destroyed) banner({ message: '同步路由预设失败', tone: 'danger' });
    }
  };
  if (routingChannel) routingChannel.onmessage = syncRouting;
  // Other browser profiles, automatic quota changes and expired overrides have no local sender.
  let checkingRoute = false;
  async function checkRoute() {
    const state = profileData.presets;
    if (checkingRoute || destroyed || doc.hidden || !state?.effective || !source.routingStatus) return;
    checkingRoute = true;
    try {
      const status = await get(lifetime.signal, () => source.routingStatus!(lifetime.signal));
      const expired = [state.temporary, ...Object.values(state.failovers ?? {})]
        .some(item => item && item.until <= Date.now() / 1000);
      if (!destroyed && (status.version !== state.version || status.id !== state.effective.id ||
          status.source !== state.effective.source || expired)) await syncRouting();
    } catch { /* A disconnected console retries on the next visible tick. */ }
    finally { checkingRoute = false; }
  }
  const routeTimer = roots.routing && source.routingStatus ? setInterval(checkRoute, 5000) : undefined;
  doc.addEventListener('visibilitychange', checkRoute);

  async function writeRouting(payload: Parameters<SettingsPorts['saveRoutingGuide']>[0]) {
    const result = await updateCatalog(source.saveRoutingGuide(payload));
    if (!destroyed) routingChannel?.postMessage('refresh');
    return result;
  }

  async function activatePreset(id: string, version: number): Promise<void> {
    try {
      const updated = await writeRouting({
        preset_action: { op: 'activate', id, version },
      });
      if (destroyed || !updated.presets) return;
      const { previous, items, active, version: savedVersion } = updated.presets;
      const name = items.find(p => p.id === active)?.name;
      snackbar({
        message: `全局路由已切换至「${name}」`,
        undo: previous ? { label: '撤销', run: () => { void activatePreset(previous, savedVersion); } } : undefined,
      });
      settingsRefresh += 1;
      renderSettings(store.getSnapshot());
    } catch (error) {
      banner({ message: `切换路由失败：${(error as Error).message}`, tone: 'danger' });
      void syncRouting();
    }
  }

  function cacheProfiles(data: ProfilesPayload) {
    if (data.presets && roots.routing) {
      render(<RoutingSwitcher state={data.presets} activate={activatePreset}
        onTemporary={async (id, minutes) => {
          await writeRouting({ preset_action: { op: 'temporary', id, minutes, version: data.presets!.version } });
          if (destroyed) return;
          settingsRefresh += 1;
          renderSettings(store.getSnapshot());
          snackbar({message: id ? `已临时启用路由，持续 ${minutes} 分钟` : '已取消临时预设'});
        }}
        manage={() => openSettings('routing')} />, roots.routing);
    }
    profileData = { ...profileData, ...data };
    profiles = Object.values(normalizeProfiles(profileData.profiles)).map((profile) => ({
      ...profile, name: profile.name || profile.id,
    }));
    engines = Object.fromEntries(Object.entries(profileData.engines_catalog ?? {}).map(([id, engine]) => {
      const disabled = new Set(engine.disabled_models ?? []);
      const models = engine.models ?? (engine.all_discovered_models ?? engine.available_models ?? []).map((id) => ({
        id, enabled: !disabled.has(id), thinking_levels: engine.available_thinking_levels,
        default_thinking_level: engine.default_thinking_level,
      }));
      return [id, {
        engine: id, enabled: engine.enabled, label: engine.name, default_model: engine.default_model,
        models: models.map((model) => ({ ...model, thinking_levels: model.thinking_levels ?? undefined })),
      }];
    }));
    renderCommands(store.getSnapshot());
  }

  function loadedSettings(current: ProfilesPayload): LoadedSettings {
    return {
      profiles: normalizeProfiles(current.profiles),
      engines: current.engines_catalog ?? {},
      canDeriveProfiles: current.can_derive_profiles === true,
      canEditProfiles: current.can_edit_profiles === true || current.can_derive_profiles === true,
      concurrency: current.concurrency ?? {},
      routing: {
        presets: current.presets,
        global_routing_instructions: current.global_routing_instructions ?? '',
        subagent_idle_timeout_minutes: current.subagent_idle_timeout_minutes ?? 60,
        routing_guide_markdown: current.routing_guide_markdown ?? '',
      },
      routingCritic,
      reviewer,
      defaultCwd: current.default_cwd ?? null,
      hubPort: current.hub_port ?? null,
    };
  }

  const catalogLoads = new Map<boolean, Promise<LoadedSettings>>();
  function loadSettings(refresh = false): Promise<LoadedSettings> {
    const pending = catalogLoads.get(refresh) ?? (!refresh ? catalogLoads.get(true) : undefined);
    if (pending) return pending;
    const version = ++catalogVersion;
    const profilesRequest = get(lifetime.signal, () => source.listProfiles(refresh)).then((data) => {
      if (!destroyed && version === catalogVersion) cacheProfiles(data);
    });
    const routingCriticRequest = refresh && routingCritic ? Promise.resolve() : loadRoutingCritic();
    const reviewerRequest = refresh && reviewer ? Promise.resolve() : loadReviewer();

    const load = Promise.all([profilesRequest, reviewerRequest, routingCriticRequest]).then(() => {
      if (destroyed) throw new DOMException('Aborted', 'AbortError');
      return loadedSettings(profileData);
    }).finally(() => catalogLoads.delete(refresh));
    catalogLoads.set(refresh, load);
    return load;
  }

  function loadRoutingCritic(): Promise<void> {
    if (!source.getRoutingCriticConfig) return Promise.resolve();
    const version = ++routingCriticVersion;
    return get(lifetime.signal, () => source.getRoutingCriticConfig!()).then((data) => {
      if (destroyed || version !== routingCriticVersion) return;
      routingCritic = data;
    });
  }

  function loadReviewer(): Promise<void> {
    if (!source.getApprovalReviewerConfig) return Promise.resolve();
    const version = ++reviewerVersion;
    return get(lifetime.signal, () => source.getApprovalReviewerConfig!()).then((data) => {
      if (destroyed || version !== reviewerVersion) return;
      reviewer = data;
      renderCommands(store.getSnapshot());
    });
  }

  async function updateCatalog<T extends ProfilesPayload>(write: Promise<T>): Promise<T> {
    const data = await write;
    if (!destroyed) {
      catalogVersion += 1;
      cacheProfiles(data);
    }
    return data;
  }

  async function saveRoutingCritic(payload: Parameters<ConsoleApi['saveRoutingCriticConfig']>[0]) {
    const data = await source.saveRoutingCriticConfig(payload);
    if (!destroyed) {
      routingCriticVersion += 1;
      routingCritic = data;
    }
    return data;
  }

  async function saveReviewer(payload: Parameters<ConsoleApi['saveApprovalReviewerConfig']>[0]) {
    const data = await source.saveApprovalReviewerConfig(payload);
    if (!destroyed) {
      reviewerVersion += 1;
      reviewer = data;
      renderCommands(store.getSnapshot());
    }
    return data;
  }

  const settingsPorts: Omit<SettingsPorts, 'mcp'> = {
    limits: options.limits?.settings,
    load: () => loadSettings(),
    accounts: source.engineAccounts,
    dispatchPauses: source.dispatchPauses,
    pauseDispatch: api.pauseDispatch,
    rescanEngines: async () => {
      if (source.rescanProfiles) {
        const data = await updateCatalog(source.rescanProfiles());
        if (destroyed) throw new DOMException('Aborted', 'AbortError');
        return loadedSettings(data);
      }
      return loadSettings(true);
    },
    async saveProfile(payload, options) {
      const data = await updateCatalog(source.saveProfile(payload, options));
      return data.profile;
    },
    async deleteProfile(id) { await updateCatalog(source.deleteProfile(id)); },
    onUndoDeleteProfile({ recipe, name }) {
      snackbar({
        message: `已删除 Profile「${name}」`,
        undo: { label: '撤销', run: () => {
          void updateCatalog(source.saveProfile(recipe, { createOnly: true })).then(
            () => {
              if (destroyed) return;
              settingsRefresh += 1;
              renderSettings(store.getSnapshot());
              snackbar({ message: `已恢复 Profile「${name}」`, tone: 'success' });
            },
            (error) => banner({ message: `恢复 Profile 失败：${error.message}`, tone: 'danger' }),
          );
        } },
      });
    },
    async setEngineEnabled(...args) { await updateCatalog(source.toggleEngine(...args)); },
    async setModelEnabled(...args) { await updateCatalog(source.toggleEngineModel(...args)); },
    async setModelsEnabled(...args) { await updateCatalog(source.toggleEngineModelsBatch(...args)); },
    async setModelGroupEnabled(...args) { await updateCatalog(source.toggleEngineModelGroup(...args)); },
    async setModelNote(...args) { await updateCatalog(source.setModelNote(...args)); },
    async saveGlobalConcurrency(payload) { await updateCatalog(source.saveGlobalConcurrency(payload)); },
    async saveEngineConcurrency(engine, payload) { await updateCatalog(source.setEngineConcurrency(engine, payload)); },
    async saveRoutingGuide(payload) { await writeRouting(payload); },
    saveRoutingCriticConfig: saveRoutingCritic,
    saveReviewerConfig: saveReviewer,
    testRoutingCriticConfig: () => source.testRoutingCriticConfig(),
    async loadRoutingCriticRecent(query) {
      if (!source.getRoutingCriticRecent) throw new Error('当前 Hub 不支持路由复查审计');
      return normalizeRoutingCriticRecent(await source.getRoutingCriticRecent(query));
    },
    async testReviewerConfig(): Promise<ReviewerProbeResult> {
      if (!source.testApprovalReviewerConfig) throw new Error('当前 Hub 不支持测试审批配置');
      const raw = (await source.testApprovalReviewerConfig()) as Record<string, unknown> | null;
      return {
        ok: raw?.ok === true,
        latency_ms: typeof raw?.latency_ms === 'number' ? raw.latency_ms : null,
        mode: typeof raw?.mode === 'string' ? raw.mode : null,
        protocol: typeof raw?.protocol === 'string' ? raw.protocol : null,
        model: typeof raw?.model === 'string' ? raw.model : null,
        error_code: typeof raw?.error_code === 'string' ? raw.error_code : null,
        detail: typeof raw?.detail === 'string' ? raw.detail : null,
      };
    },
    async loginAccount(accountId) {
      const ack = await source.requestDesktopApp({ action: 'account_login', account_id: accountId });
      return { requestId: ack.request_id };
    },
    readUpdate: async () => updateSnapshot(await options.updateController?.refresh()),
    watchUpdate: (listener) => options.updateController?.subscribe((view) => listener(updateSnapshot(view)))
      ?? (() => undefined),
    async runUpdateAction(action, control) {
      const result = await options.updateController?.act(action, control ? {
        version: control.version, stage_id: control.stage_id,
      } : undefined);
      return result ? { ok: result.ok, requestId: result.requestId ?? undefined,
        message: result.message ?? (result.code && UPDATE_REFUSALS[result.code]) }
        : { ok: false, message: '桌面更新不可用' };
    },
    saveUpdatePreferences: (preferences) => source.requestDesktopApp({ action: 'save_update_preferences', preferences }),
    async openLogDir() {
      const { request_id } = await source.requestDesktopApp({ action: 'open_logs' });
      return { ok: true, requestId: request_id };
    },
    readTheme: () => theme.getState(),
    setThemePreference: (preference) => theme.setPreference(preference),
  };

  function renderSettings(snapshot: HubSnapshot) {
    if (!roots.settings) return;
    const ports: SettingsPorts = {
      ...settingsPorts,
      mcp: {
        state: hubConnectionState(snapshot),
        endpointUrl: new URL('/mcp', doc.URL).href,
        retry: () => { void store.refreshSessions(); },
      },
    };
    render(<SettingsWorkbench open={settingsOpen} page={settingsPage} anchor={settingsAnchor}
      onPageChange={selectSettingsPage} onClose={closeSettings} returnFocusTo={settingsOpener}
      refreshKey={settingsRefresh} ports={ports} />, roots.settings);
  }

  function setWorkspaceInert(inert: boolean) {
    if (inert) {
      for (const sibling of roots.settings?.parentElement?.children ?? []) {
        if (sibling === roots.settings || sibling.hasAttribute('inert')) continue;
        sibling.setAttribute('inert', '');
        inertSiblings.add(sibling);
      }
    } else {
      for (const sibling of inertSiblings) sibling.removeAttribute('inert');
      inertSiblings.clear();
    }
  }

  function selectSettingsPage(page: SettingsPageId) {
    settingsPage = page;
    settingsAnchor = null;
    renderSettings(store.getSnapshot());
  }

  function closeSettings() {
    settingsOpen = false;
    settingsPage = null;
    settingsAnchor = null;
    setWorkspaceInert(false);
    redraw(store.getSnapshot());
  }

  function openSettings(page: SettingsPageId | null = null, anchor: string | null = null) {
    if (!roots.settings || doc.querySelector('#confirmDialog:not([hidden])')) return;
    if (!settingsOpen) {
      const active = commandModal ? commandOpener : doc.activeElement;
      settingsOpener = doc.querySelector('.tb-settings');
      if (active?.closest('#updatePopover')) settingsOpener = find('updateButton');
      else if (active instanceof HTMLElement && active !== doc.body && !active.closest('.modal-backdrop')) {
        settingsOpener = active;
      }
    }
    closeCommand(commandModal);
    if (doc.querySelector('#historyModal:not([hidden])')) adapters.closeArchive();
    if (settingsOpen && !page) {
      roots.settings.querySelector<HTMLElement>('.swb-nav-item[aria-selected="true"]')?.focus();
      return;
    }
    settingsOpen = true;
    settingsPage = page;
    settingsAnchor = anchor;
    setWorkspaceInert(true);
    redraw(store.getSnapshot());
  }

  function openCommand(modal: CommandModal, seed: LaunchSeed | null = null) {
    if (doc.querySelector('#confirmDialog:not([hidden])')) return;
    if (commandModal === modal) {
      if (modal === 'palette') closeCommand(modal);
      return;
    }
    if (doc.querySelector('#historyModal:not([hidden])')) adapters.closeArchive();
    if (commandModal === null) {
      const active = doc.activeElement;
      commandOpener = active instanceof HTMLElement && active !== doc.body ? active : null;
    }
    commandModal = modal;
    launchSeed = seed;
    renderCommands(store.getSnapshot());
  }

  function closeCommand(modal: CommandModal | null) {
    if (modal === null || commandModal !== modal) return;
    commandModal = null;
    launchSeed = null;
    renderCommands(store.getSnapshot());
  }

  const openLaunch = (seed?: LaunchSeed) => openCommand('launch', seed);
  const launchPorts: LaunchPorts = {
    previewLaunch: (request, signal) => source.launchPreview(request, signal),
    async submitLaunch(request, options): Promise<LaunchOutcome> {
      try {
        const reply = await source.createSession({ ...request, queue_if_full: options?.queueIfFull === true });
        const session = normalizeSession(reply.session);
        if (!session) return { ok: false, failure: { status: 0, code: 'unknown', message: 'Hub 未返回会话' } };
        if (!destroyed) store.upsertSession(session);
        return { ok: true, session: { ...session, queued: session.status === 'queued' || Boolean(session.queue) } };
      } catch (error) {
        const hub = error as { status?: number; data?: unknown } | null;
        const status = hub?.status ?? 0;
        return {
          ok: false,
          failure: status ? failureFromStatus(status, hub?.data)
            : { status, code: 'network', message: '与 Hub 的连接失败' },
        };
      }
    },
    onOpenConcurrencySettings: (engine) => openSettings('concurrency', engine ? `engine-${engine}` : null),
  };

  function persistLaunchRecents() {
    try {
      storage?.setItem(PREFS_KEY, JSON.stringify({
        ...readConsolePrefs(storage), lastProfileId: recentProfileIds[0] ?? '', recentProfileIds, recentCwds,
      }));
    } catch { /* storage unavailable */ }
  }

  function onLaunched(record: LaunchedRecord, session: LaunchSessionSummary) {
    if (destroyed) return;
    const cwd = store.getSnapshot().sessions.find((row) => row.session_id === record.sessionId)?.cwd;
    recentProfileIds = recents(record.profileId, recentProfileIds);
    recentCwds = recents(cwd ?? record.cwd ?? profileData.default_cwd, recentCwds);
    persistLaunchRecents();
    store.openSession(record.sessionId);
    if (session.queued) snackbar({ message: '会话已加入队列', tone: 'run' });
    else if (commandModal === 'launch' && !settingsOpen) {
      const id = record.sessionId;
      setTimeout(() => { if (!commandModal && !settingsOpen && !destroyed) focusTab(id); }, 0);
    }
    void store.refreshSessions();
  }

  function archiveChoices(snapshot: HubSnapshot) {
    const archive = new Map<string, PaletteArchiveSession>(snapshot.persistedSessions.map((session) => [session.session_id, {
      sessionId: session.session_id, title: session.title, task: session.task, engine: session.engine,
      status: session.status, endedAt: session.ended_at, cwd: session.cwd,
      profileId: session.profile_id, resumable: session.resumable,
    }]));
    for (const record of [...snapshot.archiveItems, ...(historyRecord ? [historyRecord] : [])]) {
      archive.set(record.session_id, {
        sessionId: record.session_id, title: record.title, task: record.last_task ?? record.task_first_line,
        engine: record.engine, status: record.status, endedAt: record.ended_at, cwd: record.cwd,
        profileId: record.profile_id, resumable: record.resumable,
      });
    }
    return archive;
  }

  function renderCommands(snapshot: HubSnapshot) {
    if (roots.launch) render(<QuickLaunchModal open={commandModal === 'launch'} profiles={profiles}
      engines={engines} recentProfileIds={recentProfileIds} recentCwds={recentCwds}
      defaultCwd={profileData.default_cwd ?? snapshot.defaultCwd} reviewerConfig={reviewer?.config} seed={launchSeed} initialFocus={launchSeed?.task === undefined ? 'profile' : 'task'}
      ports={launchPorts} limit={options.limits?.launch} onClose={() => closeCommand('launch')} onLaunched={onLaunched}
      returnFocusTo={commandOpener} />, roots.launch);
    if (roots.palette) {
      const archive = commandModal === 'palette' ? archiveChoices(snapshot) : new Map<string, PaletteArchiveSession>();
      render(<CommandPalette open={commandModal === 'palette'}
        sessions={commandModal === 'palette' ? snapshot.sessions.filter((row) => !archive.has(row.session_id)).map((row) => {
          const pending = row.pending_interaction;
          return {
            sessionId: row.session_id, title: row.title, task: row.task, engine: row.engine, status: row.status,
            updatedAt: row.updated_at, profileId: row.profile_id, cwd: row.cwd,
            pending: pending?.waiting_on === 'parent' && (pending.kind === 'approval_request' || pending.kind === 'question')
              ? { requestId: pending.request_id, kind: pending.kind, title: pending.title || '需要处理',
                summary: pending.subject_summary ?? pending.prompt, createdAt: pending.created_at, canRespond: pending.can_respond }
              : null,
          };
        }) : []} archiveRecords={[...archive.values()]} profiles={profiles} actions={PALETTE_ACTIONS}
        settingsPages={SETTINGS_PAGES} onClose={() => closeCommand('palette')} returnFocusTo={commandOpener}
        onFocusAttention={openAttention} onFocusSession={openTab} onOpenArchiveSession={openArchive}
        onOpenSettingsPage={(page) => { if (isSettingsPageId(page)) openSettings(page); }}
        onLaunchProfile={(profileId) => openLaunch({ profileId })}
        onLaunchWithTask={(task) => openLaunch({ task })}
        onRunAction={(id) => {
          if (id === 'launch') openLaunch();
          else if (id === 'shortcuts') openCommand('shortcuts');
          else if (id === 'attention') focusAttention(store.jumpAttention());
          else if (id === 'wall') store.setViewMode(snapshot.viewMode === 'wall' ? 'workspace' : 'wall');
        }} />, roots.palette);
    }
    if (roots.shortcuts) render(<ShortcutSheet open={commandModal === 'shortcuts'} catalog={KEYBIND_CATALOG}
      onClose={() => closeCommand('shortcuts')} returnFocusTo={commandOpener} />, roots.shortcuts);
  }

  function renderRestartResult(snapshot: HubSnapshot) {
    const result = snapshot.restartResult;
    const id = result?.restart_id ?? null;
    if (renderedRestartId === id) return;
    renderedRestartId = id;
    if (!result) {
      clearBanner('hub-restart');
      return;
    }
    const { restart_id, restored_count, target_count, failed_count, skipped_count } = result;
    const message = failed_count
      ? `Hub 已重启：恢复 ${restored_count}/${target_count}，${failed_count} 个失败`
      : `Hub 已重启：已恢复 ${restored_count}/${target_count} 个会话`;
    banner({
      id: 'hub-restart', scope: 'bannerSlot', tone: failed_count ? 'warning' : 'run',
      message: message + (skipped_count ? ` · ${skipped_count} 个跳过` : ''),
      detailsLabel: '查看详情',
      details: failed_count ? result.failed_sessions.map(({ session_id, code }) => ({
        label: `${session_id} · ${code === 'resume_failed' ? '恢复失败' : code}`,
        run: () => {
          const current = store.getSnapshot();
          if (historyRecord?.session_id === session_id || current.archiveItems.some((record) => record.session_id === session_id)
            || current.persistedSessions.some((row) => row.session_id === session_id)) openArchive(session_id);
        },
      })) : undefined,
      onDismiss: () => {
        void store.ackRestartResult(restart_id).then((ok) => {
          const current = store.getSnapshot();
          if (!ok && !destroyed && current.restartResult?.restart_id === restart_id) {
            renderedRestartId = null;
            renderRestartResult(current);
          }
        });
      },
    });
  }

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
    closeCommand(commandModal);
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
      if (snapshot.viewMode === 'wall') adapters.closeArchive();
    }
    setTranscriptsEnabled(snapshot.viewMode === 'workspace' && !settingsOpen);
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
      onNewSession={() => openLaunch()} onOpenArchiveRecord={openArchive} />, roots.fleet);
    if (roots.doubaoDegraded) render(<DoubaoDegradedBanner degraded={snapshot.doubaoDispatchDegraded ?? null}
      storage={options.storage ?? null} />, roots.doubaoDegraded);
    if (roots.attention) render(<AttentionPill count={sections.attention.length}
      escalated={sections.attention.some((item) => item.escalated)} onReveal={options.revealFleet}
      onOpenTop={() => focusAttention(store.jumpAttention())} doc={doc} />, roots.attention);
    if (roots.workspace) render(snapshot.viewMode === 'workspace'
      ? <Workspace snapshot={snapshot} store={store} adapters={adapters} runtime={runtime}
          poller={poller} approvals={approvals} api={api} queue={queue} settled={settled}
          onSettled={onSettled} stepAttention={stepAttention} onTranscript={onTranscript}
          openLaunch={openLaunch} toggleInspector={toggleInspector} openInspector={openInspector}
          suspended={Boolean(historyRecord) || settingsOpen} onSendMessage={options.onSendMessage} onClearDraft={options.onClearDraft} />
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
    if (roots.historyComposer) render(historyRecord && !historyRecord.read_only
      ? <SteerComposer key={historyRecord.session_id} sessionId={historyRecord.session_id}
        session={null} archive={historyRecord} ended onSend={continueArchive} />
      : null, roots.historyComposer);
    renderSettings(snapshot);
    renderCommands(snapshot);
    renderRestartResult(snapshot);
    options.onShellChange?.(snapshot);
  }

  const modalOpen = () => Boolean(doc.querySelector('.modal-backdrop:not([hidden])'));
  const workspaceOnly = (action: () => void) => () => { if (!modalOpen() && !settingsOpen) action(); };
  const deckClick = (attribute: string, value: string) => {
    if (modalOpen() || settingsOpen) return;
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
    launch: () => openLaunch(),
    settings: () => openSettings(),
    palette: () => openCommand('palette'),
    shortcuts: () => openCommand('shortcuts'),
    closeTab: workspaceOnly(() => {
      const snap = store.getSnapshot();
      const id = snap.splitSlots[snap.activeSlot];
      if (id && snap.viewMode === 'workspace') {
        store.closeTab(id);
        const next = store.getSnapshot();
        focusTab(next.splitSlots[next.activeSlot]);
      }
    }),
    toggleSplit: workspaceOnly(() => {
      if (store.getSnapshot().viewMode === 'workspace') store.toggleSplit();
    }),
    slotViewToggle: workspaceOnly(() => {
      const snapshot = store.getSnapshot();
      if (snapshot.viewMode !== 'workspace') return;
      const slot = snapshot.activeSlot;
      store.setSlotView(slot, snapshot.slotViews[slot] === 'terminal' ? 'transcript' : 'terminal', { moveTerminal: true });
    }),
    inspectorToggle: workspaceOnly(() => {
      const snapshot = store.getSnapshot();
      if (snapshot.viewMode !== 'workspace') return;
      if (snapshot.inspectorOpen) store.closeInspector();
      else openInspector();
    }),
    contextExpand: workspaceOnly(() => {
      const pane = roots.workspace?.querySelector('.ws-pane[data-active="true"]');
      const expand = pane?.querySelector<HTMLElement>('.sc-pending-expand');
      if (expand) expand.click();
      else pane?.querySelector<HTMLTextAreaElement>('form.tx-compose textarea')?.focus();
    }),
    submit: () => {
      if (commandModal === 'launch') {
        roots.launch?.querySelector<HTMLButtonElement>('.modal-foot .btn-primary')?.click();
        return;
      }
      if (commandModal || (settingsOpen && !modalOpen())) return;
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
    escapeScope: (scope, event) => {
      switch (scope) {
        case 'modal':
          if (!commandModal || doc.querySelector(LEGACY_DIALOG)) return false;
          if (event.target instanceof Element && event.target.closest('.modal-backdrop')) return false;
          closeCommand(commandModal);
          return true;
        case 'popover':
          doc.querySelector<HTMLButtonElement>('#updatePopover .upd-pop-close')?.click();
          find('updateButton')?.focus();
          return true;
        case 'pane-menu': store.closePaneMenu(); return true;
        case 'inspector': store.closeInspector(); return true;
        case 'wall': store.setViewMode('workspace'); return true;
        default: return false;
      }
    },
    sessionPrev: workspaceOnly(() => navigate(-1, false)),
    sessionNext: workspaceOnly(() => navigate(1, false)),
    attentionFirst: workspaceOnly(() => focusAttention(store.jumpAttention())),
    attentionPrev: workspaceOnly(() => stepAttention(-1)),
    attentionNext: workspaceOnly(() => stepAttention(1)),
    fleetNext: workspaceOnly(() => navigate(1, true)),
    fleetPrev: workspaceOnly(() => navigate(-1, true)),
    fleetOpen: workspaceOnly(() => fleetRow()?.click()),
    fleetToggleSelect: workspaceOnly(() => {
      const id = fleetRow()?.dataset.id;
      if (id) store.toggleSelection(id);
    }),
    fleetTerminate: workspaceOnly(() => fleetRow()?.querySelector<HTMLButtonElement>('.fl-act-danger')?.click()),
    focusFleetSearch: workspaceOnly(() => {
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
      if (!modalOpen() && !settingsOpen && store.getSnapshot().viewMode === 'workspace') {
        store.setSlotView(store.getSnapshot().activeSlot, view, { moveTerminal: true });
      }
    },
  }, {
    document: doc,
    surface: () => modalOpen() ? 'modal' : settingsOpen ? 'workbench' : 'workspace',
    isPaneMenuOpen: () => Boolean(store.getSnapshot().paneMenu),
    isWallOpen: () => store.getSnapshot().viewMode === 'wall',
    isDeckOpen: () => !isTextOrTerminalTarget(doc.activeElement)
      && Boolean(roots.workspace?.querySelector('.approval-deck:not(.ad-settled)')),
    // The drawer element stays mounted while closed, so openness comes from the store that owns it.
    isInspectorOpen: () => {
      const snapshot = store.getSnapshot();
      return snapshot.inspectorOpen && snapshot.viewMode === 'workspace';
    },
  });

  if (recentProfileIds.length || recentCwds.length) persistLaunchRecents();
  const unsubscribe = store.subscribe(redraw);
  redraw(store.getSnapshot());
  store.start();
  const unsubscribeTheme = theme.subscribe(() => renderSettings(store.getSnapshot()));
  const primeCatalog = () => loadSettings().then(() => clearBanner('profiles-load'), (error) => {
    // A missing or refused credential has its own prompt; the page primes again once it is accepted.
    if (destroyed || (error as { status?: number } | null)?.status === 401) return;
    banner({ id: 'profiles-load', tone: 'danger',
      message: source.getApprovalReviewerConfig ? '无法读取 Profile 或审批代理设置' : '无法读取 Profile',
      action: { label: '重试', run: primeCatalog } });
  });
  void primeCatalog();
  return {
    store, openLaunch, openSettings, openPalette: () => openCommand('palette'),
    openTab, openArchive, setArchiveRecord, startArchiveGet: get, primeCatalog,
    destroy() {
      destroyed = true;
      unsubscribe();
      unsubscribeTheme();
      routingChannel?.close();
      clearInterval(routeTimer);
      doc.removeEventListener('visibilitychange', checkRoute);
      if (roots.routing) render(null, roots.routing);
      clearBanner('hub-restart');
      clearBanner('profiles-load');
      setWorkspaceInert(false);
      store.stop();
      uninstallKeys();
      clearTimeout(settleTimer);
      transcriptPoller.destroy();
      runtime.stop();
      for (const root of Object.values(roots)) if (root) render(null, root);
      roots.doubaoDegraded?.remove();
      lifetime.abort();
      terminals.disposeAll();
      doc.documentElement.removeEventListener('hub:themechange', updateTheme);
      adapters.closeArchive();
    },
  };
}
