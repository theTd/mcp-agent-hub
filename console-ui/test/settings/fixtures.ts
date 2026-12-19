/**
 * Test doubles for the settings workbench: one realistic `GET /api/profiles` snapshot and a
 * `SettingsPorts` whose every method is a spy with a sensible default, so a test only stubs the call
 * it is actually asserting on.
 */
import { vi } from 'vitest';

import type {
  ConcurrencyDocument,
  EngineInfo,
  ProfileRecipe,
  ProfileSaveOptions,
  ProfileSavePayload,
  ReviewerConfig,
  RoutingCriticPayload,
  RoutingCriticRecentPayload,
  ReviewerPayload,
  RoutingGuideState,
  SettingsPageBridge,
  SettingsPorts,
  SettingsSnapshot,
  UpdateSnapshot,
} from '../../src/settings/types';

export const PROFILE_IDS = ['code-reviewer', 'omp-runner'] as const;

export function engineInfo(patch: Partial<EngineInfo> = {}): EngineInfo {
  return {
    name: '',
    enabled: true,
    installed: true,
    binary: '',
    config_dir: null,
    default_model: null,
    default_thinking_level: null,
    cli_flags_template: null,
    models: [],
    model_groups: [],
    disabled_model_groups: [],
    all_discovered_models: [],
    ...patch,
  };
}

export function profileRecipe(patch: Partial<ProfileRecipe> = {}): ProfileRecipe {
  return {
    id: 'code-reviewer',
    name: '代码审查员',
    engine: 'claude',
    kind: 'tui',
    command: 'claude.exe',
    args: [],
    env: {},
    default_model: '',
    default_thinking_level: '',
    enabled: true,
    when_to_use: '审查 PR 与重构方案',
    description: '',
    task_mode: 'pty_input',
    startup_delay_sec: 2.5,
    submit_key: '\r',
    bypass_approvals: false,
    ...patch,
  };
}

export function baseSnapshot(patch: Partial<SettingsSnapshot> = {}): SettingsSnapshot {
  return {
    profiles: {
      'code-reviewer': profileRecipe(),
      'omp-runner': profileRecipe({
        id: 'omp-runner',
        name: 'OMP 执行器',
        engine: 'omp',
        command: 'omp.exe',
        default_model: 'kimi-code/k3.1-pro',
        enabled: false,
        when_to_use: '跑长任务',
      }),
    },
    engines: {
      claude: engineInfo({
        name: 'Claude Code',
        binary: 'claude.exe',
        default_model: 'claude/sonnet-4.6',
        models: [
          {
            id: 'claude/sonnet-4.6',
            label: 'Sonnet 4.6',
            enabled: true,
            group: 'claude',
            thinking_levels: ['low', 'medium', 'high'],
            default_thinking_level: 'high',
          },
          { id: 'claude/haiku-4', label: 'Haiku 4', enabled: false, group: 'claude', thinking_levels: ['low'] },
        ],
        model_groups: [{ name: 'claude', total: 2, enabled_count: 1, disabled_count: 1, partial: true }],
      }),
      omp: engineInfo({
        name: 'OMP',
        binary: 'omp.exe',
        default_model: 'kimi-code/k3.1-pro',
        models: [
          { id: 'kimi-code/k3.1-pro', label: 'K3.1 Pro', enabled: true, group: 'kimi-code' },
          { id: 'glm/4.7', label: 'GLM 4.7', enabled: true, group: 'glm' },
        ],
      }),
      pwsh: engineInfo({ name: 'PowerShell', binary: 'pwsh.exe', installed: false, models: [] }),
    },
    concurrency: {
      config: {
        default: 4,
        engines: { claude: 2 },
        model_groups: { claude: { claude: 1 } },
        max_queue: 200,
        queue_timeout_sec: 900,
      },
      usage: {
        claude: { limit: 2, active: 1, queued: 0, groups: { claude: { limit: 1, active: 1 } } },
        omp: { limit: 4, active: 1, queued: 0 },
      },
      queue_depth: 1,
      queued: [
        {
          session_id: 'sess-queue-1',
          title: '重构 settings 模块',
          profile_name: 'OMP 执行器',
          engine: 'omp',
          group: 'kimi-code',
          queued_at: 1_767_323_000,
          position: 1,
          status: 'queued',
        },
      ],
    },
    routing: {
      global_routing_instructions: '先问再做，超过三个文件先拆步。',
      subagent_idle_timeout_minutes: 30,
      routing_guide_markdown: '# 路由指南\n- code-reviewer：审查 PR',
    },
    routingCritic: routingCriticPayload(),
    reviewer: reviewerPayload(),
    defaultCwd: 'E:\\repo',
    hubPort: 8799,
    ...patch,
  };
}

export function reviewerConfig(patch: Partial<ReviewerConfig> = {}): ReviewerConfig {
  return {
    enabled: true,
    default_enabled: false,
    engines: { claude: true, omp: false },
    backend: {
      protocol: 'chat_completions',
      base_url: 'https://api.example.com/v1',
      model: 'gpt-5.1',
      api_key_env: 'REVIEW_API_KEY',
      extra_headers: { 'x-tenant': 'hub' },
      reasoning_effort: 'medium',
      use_env_proxy: false,
    },
    review_timeout_sec: 45,
    queue_wait_sec: 20,
    max_inflight_total: 4,
    max_auto_approvals_per_session: 30,
    min_confidence: 0.8,
    gate_mode: 'layered',
    require_parent_principle: true,
    max_low_risk_auto_per_session: 7,
    ...patch,
  };
}

export function routingCriticRecentPayload(): RoutingCriticRecentPayload {
  return {
    summary: {
      window_hours: 168, total: 40, complete: 38, unreviewed: 2, coverage_rate: 0.95,
      timeout_count: 1, timeout_rate: 0.025,
      verdicts: { MATCH: 30, OVERRIDE: 2, UNCERTAIN: 3, WARNING: 2, HIGH_RISK: 1 },
      intercepted_count: 3, overridden_count: 1, unoverridden_count: 2,
    },
    items: [
      {
        review_id: 'prelaunch-aaaaaaaaaaaa', turn_id: 'gate', created_at: 1766130000, finished_at: 1766130002,
        agent_type: 'codex', engine: 'codex', effective_model: 'gpt-5.1', effective_thinking_level: 'high',
        verdict: 'HIGH_RISK', reason: '任务需要图形实机验证', recommendation: '改派 claude',
        disposition: 'kept_with_reason', disposition_reason: '用户指定 codex', disposition_at: 1766130060,
        launched_session_id: 'codex-1234abcd', overridden: true,
      },
      {
        review_id: 'prelaunch-bbbbbbbbbbbb', turn_id: 'gate', created_at: 1766120000, finished_at: 1766120001,
        agent_type: 'kimi', engine: 'kimi', effective_model: 'kimi-k3', effective_thinking_level: null,
        verdict: 'WARNING', reason: '模型偏弱', recommendation: '换 pro 档',
        disposition: null, disposition_reason: null, disposition_at: null,
        launched_session_id: null, overridden: false,
      },
    ],
  };
}

export function routingCriticPayload(): RoutingCriticPayload {
  return {
    routing_critic: {
      enabled: true, protocol: 'chat_completions', base_url: 'https://api.example.com/v1', model: 'gpt-5.1',
      api_key_env: 'HUB_ROUTING_CRITIC_API_KEY', extra_headers: { 'X-Org': { env: 'ORG_ID' } },
      reasoning_effort: null, use_env_proxy: false, timeout_sec: 8, max_concurrency: 2,
      max_input_chars: 24000, max_output_tokens: 2048,
    },
    configured: true,
    credential_available: true,
    secret_status: reviewerPayload().secret_status,
  };
}

export function reviewerPayload(patch: Partial<ReviewerPayload> = {}): ReviewerPayload {
  return {
    config: reviewerConfig(),
    secret_status: {
      storage_supported: true,
      has_saved_key: true,
      saved_key_unreadable: false,
      saved_key_endpoint_mismatch: false,
      saved_key_hint: 'sk-…9f2',
      env_key_set: false,
      active_key_source: 'saved',
    },
    engines_meta: [
      { engine: 'claude', supported: true, enabled: true },
      { engine: 'omp', supported: true, enabled: false },
      { engine: 'pwsh', supported: false, reason: '没有可评审的审批入口' },
    ],
    ...patch,
  };
}

export function updateSnapshot(patch: Partial<UpdateSnapshot> = {}): UpdateSnapshot {
  return {
    status: {
      schema_version: 1,
      supported: true,
      current_version: '1.0.3',
      activity: 'idle',
      available_version: '1.0.4',
      staged_version: null,
      busy: false,
      enabled_actions: ['check', 'download'],
      checked_at: '2026-12-13T02:00:00Z',
      console_results: [],
      desktop_app: {
        schema_version: 1,
        bridge_id: 'bridge-1',
        mode: 'installed',
        shell_version: '1.0.3',
        can_open_logs: true,
        update_preferences: {
          effective: { auto_update: true, auto_download: true, auto_apply_on_restart: false },
          saved: { auto_update: true, auto_download: false, auto_apply_on_restart: false },
          requires_restart: true,
        },
        receipts: [
          {
            request_id: 'req-000000000001',
            action: 'save_update_preferences',
            phase: 'completed',
            at: '2026-12-13T01:00:00Z',
          },
        ],
      },
    },
    descriptor: {
      state: 'available',
      label: '更新到 1.0.4',
      primary: { label: '下载 1.0.4', enabled: true, action: 'download', version: '1.0.4' },
      skip: { label: '跳过 1.0.4', enabled: true, action: 'skip_version', version: '1.0.4' },
      visible: true,
      progressPercent: null,
      progressText: '',
      detail: '有新版本可用',
      canCheck: true,
      canClear: true,
      skippedVersions: [],
      currentVersion: '1.0.3',
      checkedAt: '2026-12-13T02:00:00Z',
      errorCode: null,
      errorHint: '',
      lastResult: null,
      resumeFailedCount: null,
      secondaryAvailable: null,
    },
    ...patch,
  };
}

export interface Harness {
  ports: SettingsPorts;
  calls: {
    load: ReturnType<typeof vi.fn>;
    rescanEngines: ReturnType<typeof vi.fn>;
    saveProfile: ReturnType<typeof vi.fn>;
    deleteProfile: ReturnType<typeof vi.fn>;
    setEngineEnabled: ReturnType<typeof vi.fn>;
    setModelEnabled: ReturnType<typeof vi.fn>;
    setModelsEnabled: ReturnType<typeof vi.fn>;
    setModelGroupEnabled: ReturnType<typeof vi.fn>;
    setModelNote: ReturnType<typeof vi.fn>;
    saveGlobalConcurrency: ReturnType<typeof vi.fn>;
    saveEngineConcurrency: ReturnType<typeof vi.fn>;
    saveRoutingGuide: ReturnType<typeof vi.fn>;
    saveRoutingCriticConfig: ReturnType<typeof vi.fn>;
    saveReviewerConfig: ReturnType<typeof vi.fn>;
    clearRoutingCriticKey: ReturnType<typeof vi.fn>;
    clearReviewerKey: ReturnType<typeof vi.fn>;
    testRoutingCriticConfig: ReturnType<typeof vi.fn>;
    readRoutingCriticRecent: ReturnType<typeof vi.fn>;
    testReviewerConfig: ReturnType<typeof vi.fn>;
    readUpdate: ReturnType<typeof vi.fn>;
    runUpdateAction: ReturnType<typeof vi.fn>;
    saveUpdatePreferences: ReturnType<typeof vi.fn>;
    openLogDir: ReturnType<typeof vi.fn>;
    setThemePreference: ReturnType<typeof vi.fn>;
    retryMcp: ReturnType<typeof vi.fn>;
  };
  /** Replace what the next `load()` answers (e.g. to simulate a server-side change). */
  setSnapshot(patch: Partial<SettingsSnapshot>): void;
  snapshot(): SettingsSnapshot;
}

export function harness(
  options: { snapshot?: Partial<SettingsSnapshot>; overrides?: Partial<SettingsPorts> } = {},
): Harness {
  let current = baseSnapshot(options.snapshot);

  const load = vi.fn(async (): Promise<SettingsSnapshot> => current);
  const rescanEngines = vi.fn(async (): Promise<SettingsSnapshot> => current);
  const saveProfile = vi.fn(async (payload: ProfileSavePayload, _options?: ProfileSaveOptions): Promise<ProfileRecipe> => {
    const saved: ProfileRecipe = { ...profileRecipe(), ...(current.profiles[payload.id] ?? {}), ...payload };
    current = { ...current, profiles: { ...current.profiles, [payload.id]: saved } };
    return saved;
  });
  const deleteProfile = vi.fn(async (id: string): Promise<void> => {
    const next = { ...current.profiles };
    delete next[id];
    current = { ...current, profiles: next };
  });

  const calls = {
    load,
    rescanEngines,
    saveProfile,
    deleteProfile,
    setEngineEnabled: vi.fn(async (_engine: string, _enabled: boolean): Promise<void> => undefined),
    setModelEnabled: vi.fn(async (_engine: string, _model: string, _enabled: boolean): Promise<void> => undefined),
    setModelsEnabled: vi.fn(async (_engine: string, _models: readonly string[], _enabled: boolean): Promise<void> => undefined),
    setModelGroupEnabled: vi.fn(async (_engine: string, _group: string, _enabled: boolean): Promise<void> => undefined),
    setModelNote: vi.fn(async (_engine: string, _model: string, _note: string, _enabled?: boolean): Promise<void> => undefined),
    saveGlobalConcurrency: vi.fn(async (): Promise<void> => undefined),
    saveEngineConcurrency: vi.fn(async (_engine: string, _payload: unknown): Promise<void> => undefined),
    saveRoutingGuide: vi.fn(async (): Promise<void> => undefined),
    saveRoutingCriticConfig: vi.fn(async (): Promise<RoutingCriticPayload> => current.routingCritic),
    saveReviewerConfig: vi.fn(async (): Promise<ReviewerPayload> => current.reviewer),
    clearRoutingCriticKey: vi.fn(async (): Promise<RoutingCriticPayload> => current.routingCritic),
    clearReviewerKey: vi.fn(async (): Promise<ReviewerPayload> => current.reviewer),
    testRoutingCriticConfig: vi.fn(async () => ({ ok: true, latency_ms: 412, model: 'gpt-5.1' })),
    readRoutingCriticRecent: vi.fn(async (): Promise<RoutingCriticRecentPayload> => routingCriticRecentPayload()),
    testReviewerConfig: vi.fn(async () => ({ ok: true, latency_ms: 412, model: 'gpt-5.1' })),
    readUpdate: vi.fn(async (): Promise<UpdateSnapshot> => updateSnapshot()),
    runUpdateAction: vi.fn(async () => ({ ok: true, requestId: 'req-2' })),
    saveUpdatePreferences: vi.fn(async () => ({ request_id: 'req-abcdef123456' })),
    openLogDir: vi.fn(async () => ({ ok: true, requestId: 'req-3' })),
    setThemePreference: vi.fn(async (_preference: string): Promise<void> => undefined),
    retryMcp: vi.fn(),
  };

  const ports: SettingsPorts = {
    load,
    rescanEngines,
    saveProfile,
    deleteProfile,
    setEngineEnabled: calls.setEngineEnabled,
    setModelEnabled: calls.setModelEnabled,
    setModelsEnabled: calls.setModelsEnabled,
    setModelGroupEnabled: calls.setModelGroupEnabled,
    setModelNote: calls.setModelNote,
    saveGlobalConcurrency: calls.saveGlobalConcurrency,
    saveEngineConcurrency: calls.saveEngineConcurrency,
    saveRoutingGuide: calls.saveRoutingGuide,
    saveRoutingCriticConfig: calls.saveRoutingCriticConfig,
    saveReviewerConfig: calls.saveReviewerConfig,
    clearRoutingCriticKey: calls.clearRoutingCriticKey,
    clearReviewerKey: calls.clearReviewerKey,
    testRoutingCriticConfig: calls.testRoutingCriticConfig,
    readRoutingCriticRecent: calls.readRoutingCriticRecent,
    testReviewerConfig: calls.testReviewerConfig,
    readUpdate: calls.readUpdate,
    runUpdateAction: calls.runUpdateAction,
    saveUpdatePreferences: calls.saveUpdatePreferences,
    openLogDir: calls.openLogDir,
    setThemePreference: calls.setThemePreference,
    readTheme: () => ({ preference: 'dark', resolved: 'dark' }),
    mcp: { state: 'connected', endpointUrl: 'http://127.0.0.1:8799/mcp', retry: calls.retryMcp },
    ...options.overrides,
  };

  return {
    ports,
    calls,
    setSnapshot(patch) {
      current = baseSnapshot({ ...current, ...patch });
    },
    snapshot: () => current,
  };
}

export function makeBridge(revision = 0): SettingsPageBridge & {
  setDirty: ReturnType<typeof vi.fn>;
  registerSave: ReturnType<typeof vi.fn>;
  registerRevert: ReturnType<typeof vi.fn>;
  announce: ReturnType<typeof vi.fn>;
  fail: ReturnType<typeof vi.fn>;
  clearError: ReturnType<typeof vi.fn>;
  refresh: ReturnType<typeof vi.fn>;
} {
  const noop = (): void => undefined;
  return {
    revision,
    discardSignal: 0,
    registerSave: vi.fn(noop),
    registerRevert: vi.fn(noop),
    setDirty: vi.fn(noop),
    announce: vi.fn(noop),
    fail: vi.fn(noop),
    clearError: vi.fn(noop),
    refresh: vi.fn(async () => undefined),
  };
}

export function guideState(patch: Partial<RoutingGuideState> = {}): RoutingGuideState {
  return {
    global_routing_instructions: '先问再做。',
    subagent_idle_timeout_minutes: 30,
    routing_guide_markdown: '# 路由指南',
    ...patch,
  };
}

export function concurrencyDoc(patch: Partial<ConcurrencyDocument> = {}): ConcurrencyDocument {
  return { ...baseSnapshot().concurrency, ...patch };
}
