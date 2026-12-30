/**
 * The Wave 3 Slice 3C-UI domain model: Quick Launch v2, the Ctrl+K command palette and the `?`
 * shortcut sheet, in strict TypeScript.
 *
 * Everything the three surfaces render is a value of a type here, and every port they call is
 * declared here too, so Slice 3C-Wire plugs live Hub state in without the components learning where
 * it came from. The pure helpers at the bottom are the launcher's model — engine rules, defaults,
 * request building and validation — copied from `static/js/session-launcher.js` exactly, so a field
 * that exists in the legacy modal cannot silently disappear here.
 */

// ------------------------------------------------------------------------------ launch model

/** The two profile shapes: an interactive TUI, or a native (non-TUI) launcher. */
export type ProfileKind = 'tui' | 'native';

/** `null` means "inherit the profile"; the three values are the session's own override. */
export type ApprovalMode = 'auto' | 'ask' | 'bypass';

export interface LaunchProfile {
  id: string;
  name: string;
  engine: string;
  /** `undefined` is the legacy default: a TUI profile. */
  kind?: ProfileKind | string | null;
  enabled?: boolean;
  default_model?: string | null;
  default_thinking_level?: string | null;
  /** A profile may say "bypass approvals" itself; the override bar still shows 继承. */
  bypass_approvals?: boolean;
  /** A shell of the owner: it starts without a task. */
  interactive?: boolean;
  description?: string | null;
  when_to_use?: string | null;
}

export interface ModelOption {
  id: string;
  /** Friendly short label the Hub derives from the model's display name. */
  label?: string | null;
  /** The engine's own name for the model (e.g. from its discovery metadata). */
  display_name?: string | null;
  note?: string | null;
  enabled?: boolean;
  thinking_levels?: readonly string[];
  default_thinking_level?: string | null;
}

/** One engine's discoverable model catalogue, keyed by engine id in `EngineCatalog`. */
export interface EngineCatalogEntry {
  engine: string;
  enabled?: boolean;
  label?: string | null;
  kind?: ProfileKind | string | null;
  models?: readonly ModelOption[];
  default_model?: string | null;
}

export type EngineCatalog = Readonly<Record<string, EngineCatalogEntry>>;

/** The Hub's approval-reviewer configuration, flattened to the fields the launcher reads. */
export interface ReviewerConfig {
  enabled: boolean;
  default_enabled?: boolean;
  engines?: Readonly<Record<string, boolean>>;
  /** The profile that reviews on a v1 Hub; empty while none is chosen. */
  agent?: string;
}

/** Every editable field of the Quick Launch form, in one draft. */
export interface LaunchDraft {
  profileId: string;
  title: string;
  task: string;
  cwd: string;
  /** `''` means 模型 = Profile 默认. */
  model: string;
  /** `''` means 思考等级 = 默认. */
  thinkingLevel: string;
  /** `null` means 继承. */
  approvalMode: ApprovalMode | null;
  /**
   * The reviewer switch: `null` inherits the profile/global default, `true` is an explicit opt-in
   * and `false` an explicit opt-out. Never collapse `null` to `false` — a default-on Hub would then
   * be silently switched off for a session nobody asked to change.
   */
  reviewerOverride: boolean | null;
  reviewerNotes: string;
  maxAutoApprovals: string;
  /** Raw `KEY=VALUE` lines; the server parses them, the UI never re-serialises values. */
  env: string;
  extraArgs: string;
  compactionThreshold: string;
  /** Raw JSON text; only names ever reach a preview summary. */
  mcpServers: string;
  disabledMcpServers: string;
  /** One absolute folder, and one command prefix, per line. Only the v1 Hub takes them. */
  extraRoots: string;
  autoPrefixes: string;
  strictMcpConfig: boolean;
}

export type LaunchFieldKey =
  | 'profile'
  | 'title'
  | 'task'
  | 'cwd'
  | 'model'
  | 'thinking'
  | 'approval'
  | 'reviewer'
  | 'env'
  | 'extra_args'
  | 'compaction_threshold'
  | 'mcp_servers'
  | 'disabled_mcp_servers'
  | 'strict_mcp_config';

export type LaunchFieldErrors = Partial<Record<LaunchFieldKey, string>>;

/** Fields a person only sees after opening 高级; a failure there auto-expands the section. */
export const LAUNCH_ADVANCED_FIELDS: readonly LaunchFieldKey[] = [
  'title',
  'env',
  'extra_args',
  'compaction_threshold',
  'mcp_servers',
  'disabled_mcp_servers',
  'strict_mcp_config',
  'reviewer',
];

export function isAdvancedLaunchField(key: LaunchFieldKey): boolean {
  return LAUNCH_ADVANCED_FIELDS.includes(key);
}

export interface LaunchReviewerRequest {
  enabled: boolean;
  notes?: string;
  max_auto_approvals?: number;
}

/** `POST /api/sessions`'s body, exactly as the legacy launcher builds it. */
export interface LaunchRequest {
  profile_id: string;
  task: string | null;
  cwd: string | null;
  title: string | null;
  model: string | null;
  thinking_level: string | null;
  approval_mode: ApprovalMode | null;
  env: string | null;
  extra_args: readonly string[];
  compaction_threshold: string | null;
  mcp_servers: Readonly<Record<string, unknown>>;
  disabled_mcp_servers: readonly string[];
  strict_mcp_config: boolean;
  approval_reviewer: LaunchReviewerRequest | null;
  extra_roots: readonly string[];
  auto_approve_once_prefixes: readonly string[];
}

/**
 * `POST /api/launch-preview`'s body. The task is absent by construction: the preview answers "what
 * would run", and a launch without a task never enters admission, so the text cannot change it.
 */
export interface LaunchPreviewRequest {
  profile_id: string;
  cwd: string | null;
  model: string | null;
  thinking_level: string | null;
  approval_mode: ApprovalMode | null;
  env: string | null;
  extra_args: readonly string[];
  compaction_threshold: string | null;
  mcp_servers: Readonly<Record<string, unknown>>;
  disabled_mcp_servers: readonly string[];
  strict_mcp_config: boolean;
  approval_reviewer: LaunchReviewerRequest | null;
  extra_roots: readonly string[];
  auto_approve_once_prefixes: readonly string[];
}

/** The capacity snapshot the Hub attaches to a 409 and to a preview answer. */
export interface LaunchCapacity {
  engine: string;
  group: string | null;
  engine_limit: number | null;
  engine_active: number;
  engine_queued: number;
  group_limit: number | null;
  group_active: number;
  group_queued: number;
  at_capacity: boolean;
  queue_depth: number;
  max_queue: number;
}

export type LaunchFailureCode =
  | 'capacity_full'
  | 'queue_full'
  | 'validation'
  | 'forbidden'
  | 'conflict'
  | 'network'
  | 'unknown';

export interface LaunchFailure {
  status: number;
  code: LaunchFailureCode;
  message: string;
  field?: LaunchFieldKey | null;
  capacity?: LaunchCapacity | null;
}

export interface LaunchPreviewReply {
  ok: boolean;
  error?: string;
  cwd?: string | null;
  model?: string | null;
  thinking_level?: string | null;
  approval_mode?: ApprovalMode | null;
  approval_source?: 'session' | 'profile' | string | null;
  notes?: readonly string[];
  mcp_servers?: Readonly<Record<string, unknown>>;
  disabled_mcp_servers?: readonly string[];
  strict_mcp_config?: boolean;
  approval_reviewer?: { enabled?: boolean } | null;
  concurrency?: LaunchCapacity | null;
}

export interface LaunchSessionSummary {
  session_id: string;
  status?: string | null;
  effective_model?: string | null;
  effective_thinking_level?: string | null;
  queued?: boolean;
}

/** What recents may store: no env, no MCP specs, no extra args, ever. */
export interface LaunchedRecord {
  sessionId: string;
  profileId: string;
  engine: string;
  cwd: string | null;
  model: string | null;
  thinkingLevel: string | null;
  task: string | null;
}

export interface LaunchSubmitOptions {
  queueIfFull?: boolean;
}

export type LaunchOutcome =
  | { ok: true; session: LaunchSessionSummary }
  | { ok: false; failure: LaunchFailure };

/** The three Hub calls the launcher needs. Everything else arrives as props. */
export interface LaunchPorts {
  previewLaunch(request: LaunchPreviewRequest, signal: AbortSignal): Promise<LaunchPreviewReply>;
  submitLaunch(request: LaunchRequest, options?: LaunchSubmitOptions): Promise<LaunchOutcome>;
  /** 调整上限: open Settings → 并发 on this engine, without losing the prepared draft. */
  onOpenConcurrencySettings?(engine: string): void;
}

export interface LaunchSeed {
  profileId?: string;
  task?: string;
  cwd?: string;
}

export interface QuickLaunchModalProps {
  open: boolean;
  profiles: readonly LaunchProfile[];
  engines: EngineCatalog;
  recentProfileIds?: readonly string[];
  recentCwds?: readonly string[];
  defaultCwd?: string | null;
  reviewerConfig?: ReviewerConfig | null;
  /** The v1 Hub: `note` names the fields that stay locked, and what differs per engine follows its table. */
  limit?: { note: string; taskRequired?: boolean };
  /** e.g. the command palette's empty state `新建会话并以此为任务…`. */
  seed?: LaunchSeed | null;
  initialFocus?: 'profile' | 'task';
  ports: LaunchPorts;
  onClose(): void;
  onLaunched?(record: LaunchedRecord, session: LaunchSessionSummary): void;
  /** The element that opened the dialog; focus returns there when it closes. */
  returnFocusTo?: HTMLElement | null;
}

// -------------------------------------------------------------------------------- engine rules

/** Engines whose approval-reviewer opt-in exists at all. */
export const REVIEWER_ENGINES: readonly string[] = ['omp', 'agy', 'doubao', 'claude', 'codex', 'kimi'];

/** Engines with a session-level approval mode. */
export const APPROVAL_ENGINES: readonly string[] = ['codex', 'omp', 'kimi', 'claude', 'agy', 'doubao'];

/** The v1 Hub's own table: how each engine states its compaction threshold, and who takes more. */
export const V1_COMPACTION: Readonly<Record<string, string>> = { claude: '70%', codex: '200000' };
export const EXTRA_ROOT_ENGINES: readonly string[] = ['claude', 'codex'];
export const PREFIX_ENGINES: readonly string[] = ['omp', 'agy'];

/** Engines that accept the session MCP override block. */
export const MCP_ENGINES: readonly string[] = ['codex', 'claude', 'doubao'];

/** Engines that accept `strict_mcp_config`. */
export const STRICT_MCP_ENGINES: readonly string[] = ['claude', 'doubao'];

export interface EngineRules {
  /** The profile is an interactive TUI. */
  tui: boolean;
  /** Doubao + TUI: MCP runs in the Hub's own pool, so there is no inherited source to disable. */
  bridged: boolean;
  extraArgs: boolean;
  mcp: boolean;
  disabledMcp: boolean;
  strictMcp: boolean;
  codexMcpHint: boolean;
  doubaoMcpHint: boolean;
  approval: boolean;
  reviewer: boolean;
  /** Claude/Codex only hand 「批准一次」 to the Hub reviewer under `ask`. */
  reviewerNeedsAsk: boolean;
  models: boolean;
}

export function profileKind(profile: LaunchProfile | null | undefined): string {
  return String(profile?.kind ?? 'tui');
}

/** Which fields this profile's engine actually accepts (mirrors `renderProfileDetails`). */
export function engineRules(
  profile: LaunchProfile | null | undefined,
  engines: EngineCatalog,
): EngineRules {
  const engine = String(profile?.engine ?? '').toLowerCase();
  const tui = profileKind(profile) === 'tui';
  const bridged = engine === 'doubao' && tui;
  const mcp = tui && MCP_ENGINES.includes(engine);
  const models = (engines[engine]?.models?.length ?? 0) > 0;
  return {
    tui,
    bridged,
    extraArgs: tui,
    mcp,
    disabledMcp: mcp && !bridged,
    strictMcp: mcp && STRICT_MCP_ENGINES.includes(engine),
    codexMcpHint: mcp && engine === 'codex',
    doubaoMcpHint: bridged,
    approval: APPROVAL_ENGINES.includes(engine),
    reviewer: tui && REVIEWER_ENGINES.includes(engine),
    reviewerNeedsAsk: engine === 'claude' || engine === 'codex',
    models,
  };
}

export interface ApprovalOption {
  value: ApprovalMode | null;
  label: string;
  hint: string;
}

export const APPROVAL_OPTIONS: readonly ApprovalOption[] = [
  { value: null, label: '继承', hint: '跟随 Profile（默认自动审批，Profile 可设为绕过）' },
  { value: 'auto', label: '自动', hint: '引擎自带审核，不额外拦截' },
  { value: 'ask', label: '高风险需审批', hint: '把高风险操作交回父会话确认' },
  { value: 'bypass', label: '绕过', hint: '全自动，不再询问（谨慎使用）' },
];

export function approvalLabel(mode: ApprovalMode | null): string {
  const found = APPROVAL_OPTIONS.find((option) => option.value === mode);
  return found?.label ?? '继承';
}

// --------------------------------------------------------------------------- launch derivation

export function isLaunchableProfile(
  profile: LaunchProfile | null | undefined,
  engines: EngineCatalog,
): boolean {
  if (!profile) return false;
  if (profile.enabled === false) return false;
  return engines[profile.engine]?.enabled !== false;
}

export function eligibleProfiles(
  profiles: readonly LaunchProfile[],
  engines: EngineCatalog,
): readonly LaunchProfile[] {
  return profiles.filter((profile) => isLaunchableProfile(profile, engines));
}

function modelsFor(profile: LaunchProfile | null | undefined, engines: EngineCatalog): readonly ModelOption[] {
  return engines[String(profile?.engine ?? '')]?.models ?? [];
}

/** The model a launch with 模型 = Profile 默认 really runs (a disabled default is substituted). */
export function defaultModelEntry(
  profile: LaunchProfile | null | undefined,
  engines: EngineCatalog,
): ModelOption | null {
  const models = modelsFor(profile, engines);
  const wanted = profile?.default_model || engines[String(profile?.engine ?? '')]?.default_model || '';
  const entry = wanted ? models.find((model) => model.id === wanted) ?? null : null;
  if (entry && entry.enabled !== false) return entry;
  return models.find((model) => model.enabled !== false) ?? null;
}

/** The model entry a specific choice resolves to; `''` means the profile default. */
export function modelEntry(
  profile: LaunchProfile | null | undefined,
  engines: EngineCatalog,
  modelId: string,
): ModelOption | null {
  if (!modelId) return defaultModelEntry(profile, engines);
  return modelsFor(profile, engines).find((model) => model.id === modelId) ?? null;
}

export function thinkingLevelsFor(
  profile: LaunchProfile | null | undefined,
  engines: EngineCatalog,
  modelId: string,
): readonly string[] {
  const entry = modelEntry(profile, engines, modelId);
  return (entry?.thinking_levels ?? []).filter((level) => Boolean(level));
}

/**
 * V-1: the level a launch with 思考等级 = 默认 would use — the profile default when that model
 * supports it, else the model's default, else the middle level.
 */
export function defaultThinkingLevel(
  profile: LaunchProfile | null | undefined,
  engines: EngineCatalog,
  modelId: string,
): string {
  const entry = modelEntry(profile, engines, modelId);
  if (!entry) return '';
  const levels = thinkingLevelsFor(profile, engines, modelId);
  const profileLevel = profile?.default_thinking_level ?? '';
  if (profileLevel && levels.includes(profileLevel)) return profileLevel;
  const modelDefault = entry.default_thinking_level ?? '';
  if (modelDefault && levels.includes(modelDefault)) return modelDefault;
  return levels.length ? levels[Math.floor(levels.length / 2)] : profileLevel;
}

/** Mirrors `session_manager.resolve_launch`: is the reviewer opt-in on by default? */
export function reviewerDefaultEnabled(
  profile: LaunchProfile | null | undefined,
  config: ReviewerConfig | null | undefined,
): boolean {
  if (!profile || profileKind(profile) !== 'tui') return false;
  if (!REVIEWER_ENGINES.includes(String(profile.engine ?? '').toLowerCase())) return false;
  if (config?.enabled !== true || config.default_enabled !== true) return false;
  return config.engines?.[profile.engine] === true;
}

/** The switch state: an explicit override wins, otherwise the Hub's own default decides. */
export function effectiveReviewerEnabled(
  draft: LaunchDraft,
  profile: LaunchProfile | null | undefined,
  config: ReviewerConfig | null | undefined,
): boolean {
  return draft.reviewerOverride ?? reviewerDefaultEnabled(profile, config);
}

export interface ReviewerAvailability {
  reasons: readonly string[];
  /** Claude/Codex outside `ask` keep native auto-approval; the switch is meaningless there. */
  nativeAuto: boolean;
}

export function reviewerAvailability(
  profile: LaunchProfile | null | undefined,
  config: ReviewerConfig | null | undefined,
  approvalMode: ApprovalMode | null,
): ReviewerAvailability {
  if (!profile) return { reasons: ['尚未选择 Profile'], nativeAuto: false };
  const mode = approvalMode;
  if (mode === 'bypass' || (mode === null && profile.bypass_approvals === true)) {
    return { reasons: ['当前为绕过审批模式'], nativeAuto: false };
  }
  const engine = String(profile.engine).toLowerCase();
  if (mode !== 'ask' && (engine === 'claude' || engine === 'codex')) {
    return { reasons: ['当前为原生自动审批（native_auto），升级请求交回主 Agent'], nativeAuto: true };
  }
  if (!config) return { reasons: ['审批代理配置尚未加载'], nativeAuto: false };
  const reasons: string[] = [];
  if (!config.enabled) reasons.push('全局审批代理未开启');
  if (config.engines?.[profile.engine] !== true) reasons.push(`引擎 ${profile.engine.toUpperCase()} 未获许可`);
  if (config.agent === '') reasons.push('没有选择评审用的 Profile');
  return { reasons, nativeAuto: false };
}

export function emptyDraft(): LaunchDraft {
  return {
    profileId: '',
    title: '',
    task: '',
    cwd: '',
    model: '',
    thinkingLevel: '',
    approvalMode: null,
    reviewerOverride: null,
    reviewerNotes: '',
    maxAutoApprovals: '',
    env: '',
    extraArgs: '',
    compactionThreshold: '',
    mcpServers: '',
    disabledMcpServers: '',
    strictMcpConfig: false,
    extraRoots: '',
    autoPrefixes: '',
  };
}

export interface DraftDefaultsInput {
  profiles: readonly LaunchProfile[];
  engines: EngineCatalog;
  recentProfileIds?: readonly string[];
  recentCwds?: readonly string[];
  defaultCwd?: string | null;
  seed?: LaunchSeed | null;
}

/** The opening state: last valid recent profile and cwd; every override starts as 继承. */
export function draftDefaults(input: DraftDefaultsInput): LaunchDraft {
  const eligible = eligibleProfiles(input.profiles, input.engines);
  const seeded = input.seed?.profileId
    ? eligible.find((profile) => profile.id === input.seed?.profileId) ?? null
    : null;
  const recent = (input.recentProfileIds ?? [])
    .map((id) => eligible.find((profile) => profile.id === id) ?? null)
    .find((profile) => profile !== null) ?? null;
  const profile = seeded ?? recent ?? eligible[0] ?? null;
  const cwd = input.seed?.cwd ?? input.recentCwds?.[0] ?? input.defaultCwd ?? '';
  return {
    ...emptyDraft(),
    profileId: profile?.id ?? '',
    task: input.seed?.task ?? '',
    cwd,
    // `null` inherits: the switch shows the Hub default and the request omits the key.
    reviewerOverride: null,
  };
}

/** After a successful launch the form keeps its context (profile, cwd) and drops everything else. */
export function draftAfterLaunch(draft: LaunchDraft): LaunchDraft {
  return { ...emptyDraft(), profileId: draft.profileId, cwd: draft.cwd };
}

/** Selecting a profile resets every per-profile override, reviewer state back to 继承. */
export function draftForProfile(draft: LaunchDraft, profileId: string): LaunchDraft {
  return {
    ...draft,
    profileId,
    model: '',
    thinkingLevel: '',
    approvalMode: null,
    // Back to inheriting: the new profile's own default decides, not the old explicit state.
    reviewerOverride: null,
    reviewerNotes: '',
    maxAutoApprovals: '',
    extraArgs: '',
    mcpServers: '',
    disabledMcpServers: '',
    strictMcpConfig: false,
    compactionThreshold: '',
    extraRoots: '',
    autoPrefixes: '',
  };
}

// -------------------------------------------------------------------------------- validation

export interface BuiltLaunch {
  request: LaunchRequest;
  preview: LaunchPreviewRequest;
  errors: LaunchFieldErrors;
}

function stringValue(value: unknown): boolean {
  return typeof value === 'string' && !value.includes('\u0000');
}

function plainObject(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

const SHELLS = new Set([
  'cmd', 'cmd.exe', 'powershell', 'powershell.exe', 'pwsh', 'pwsh.exe',
  'bash', 'bash.exe', 'sh', 'sh.exe', 'wsl', 'wsl.exe',
]);

function commandBasename(value: string): string {
  const parts = value.replace(/\\/g, '/').split('/');
  return (parts[parts.length - 1] ?? '').toLowerCase();
}

/**
 * A command that *starts* with a shell interpreter is the same hazard, args or not. This mirrors
 * `session_mcp_bridge._is_forbidden_shell`: the whole string and, when it has arguments, its first
 * token are both checked by basename — so `powershell.exe -Command …` is caught, not just `pwsh`.
 */
function bareShell(command: string): boolean {
  const text = command.trim();
  if (!text) return false;
  if (SHELLS.has(commandBasename(text))) return true;
  const first = text.split(/\s+/, 1)[0] ?? '';
  return first !== text && SHELLS.has(commandBasename(first));
}

/** `["--flag", "value"]`, or a whitespace-separated line with optional double quotes. */
export function parseExtraArgs(text: string): string[] {
  const trimmed = text.trim();
  if (!trimmed) return [];
  if (trimmed.startsWith('[')) {
    const parsed: unknown = JSON.parse(trimmed);
    if (!Array.isArray(parsed) || !parsed.every((arg) => typeof arg === 'string' && !arg.includes('\u0000'))) {
      throw new Error('本次启动参数必须是字符串数组，且不能包含 NUL 字符');
    }
    return parsed as string[];
  }
  const out: string[] = [];
  let current = '';
  let quoted = false;
  for (const char of trimmed) {
    if (char === '"') {
      quoted = !quoted;
      continue;
    }
    if (!quoted && /\s/.test(char)) {
      if (current) out.push(current);
      current = '';
      continue;
    }
    current += char;
  }
  if (quoted) throw new Error('本次启动参数的引号没有闭合');
  if (current) out.push(current);
  if (!out.length) throw new Error('本次启动参数必须是 JSON 字符串数组，例如 ["--flag", "value"]');
  return out;
}

/** `70%` / `200000` / `200k`, or `''` for "leave it to the engine". */
export function parseCompactionThreshold(text: string): string | null {
  const trimmed = text.trim();
  if (!trimmed) return null;
  const percent = /^(\d+)%$/.exec(trimmed);
  if (percent) {
    const value = Number(percent[1]);
    if (!Number.isInteger(value) || value < 1 || value > 99) {
      throw new Error('自动压缩阈值百分比必须在 1% 到 99% 之间');
    }
    return trimmed;
  }
  const tokens = /^(\d+)(k)?$/i.exec(trimmed);
  if (!tokens) throw new Error('自动压缩阈值写成百分比（如 70%）或 token 数（如 200000、200k）');
  const value = Number(tokens[1]) * (tokens[2] ? 1000 : 1);
  if (!Number.isFinite(value) || value < 1000) throw new Error('自动压缩阈值 token 数至少 1000');
  return trimmed;
}

function mcpOverride(
  draft: LaunchDraft,
  rules: EngineRules,
): Pick<LaunchRequest, 'mcp_servers' | 'disabled_mcp_servers' | 'strict_mcp_config'> & {
  errors: LaunchFieldErrors;
} {
  const errors: LaunchFieldErrors = {};
  if (!rules.mcp) {
    return { mcp_servers: {}, disabled_mcp_servers: [], strict_mcp_config: false, errors };
  }
  let servers: Record<string, unknown> = {};
  const rawServers = draft.mcpServers.trim();
  if (rawServers) {
    try {
      const parsed: unknown = JSON.parse(rawServers);
      if (!plainObject(parsed)) throw new Error('新增 MCP 服务器必须是 JSON 对象');
      servers = parsed;
    } catch (error) {
      errors.mcp_servers = error instanceof Error && error.message !== '新增 MCP 服务器必须是 JSON 对象'
        ? '新增 MCP 服务器必须是有效 JSON'
        : '新增 MCP 服务器必须是 JSON 对象';
      return { mcp_servers: {}, disabled_mcp_servers: [], strict_mcp_config: false, errors };
    }
  }
  for (const [name, spec] of Object.entries(servers)) {
    if (!/^[A-Za-z0-9_-]+$/.test(name) || !plainObject(spec)) {
      errors.mcp_servers = 'MCP 名称只能含英文字母、数字、下划线、连字符；配置必须是对象';
      break;
    }
    const http = Object.hasOwn(spec, 'url');
    if (http === Object.hasOwn(spec, 'command')) {
      errors.mcp_servers = `MCP ${name} 必须且只能提供 url 或 command`;
      break;
    }
    const allowed = http ? ['url', 'headers'] : ['command', 'args', 'env'];
    const bad = Object.keys(spec).find((key) => !allowed.includes(key));
    if (bad) {
      errors.mcp_servers = `MCP ${name} 不支持字段 ${bad}`;
      break;
    }
    if (http) {
      const url = spec.url;
      if (!stringValue(url) || !String(url).trim()) {
        errors.mcp_servers = `MCP ${name}.url 必须是非空字符串`;
        break;
      }
      if (!/^https?:\/\/[^/\s]+/i.test(String(url))) {
        errors.mcp_servers = `MCP ${name}.url 必须是 HTTP(S) URL`;
        break;
      }
    } else {
      const command = spec.command;
      if (!stringValue(command) || !String(command).trim()) {
        errors.mcp_servers = `MCP ${name}.command 必须是非空字符串`;
        break;
      }
      if (rules.bridged && bareShell(String(command))) {
        errors.mcp_servers = `豆包桥接会话不能把 shell 解释器注册为 MCP ${name} 的 command`;
        break;
      }
      if (spec.args !== undefined
        && (!Array.isArray(spec.args) || !spec.args.every((arg) => stringValue(arg)))) {
        errors.mcp_servers = `MCP ${name}.args 必须是字符串数组`;
        break;
      }
    }
    const map = http ? spec.headers : spec.env;
    if (map !== undefined
      && (!plainObject(map)
        || !Object.entries(map).every(([key, value]) => stringValue(key) && key.trim() !== '' && stringValue(value)))) {
      errors.mcp_servers = `MCP ${name}.${http ? 'headers' : 'env'} 必须是字符串键值对象`;
      break;
    }
  }

  let disabled: string[] = [];
  const rawDisabled = rules.disabledMcp ? draft.disabledMcpServers.trim() : '';
  if (rawDisabled) {
    try {
      const parsed: unknown = JSON.parse(rawDisabled);
      if (!Array.isArray(parsed)
        || !parsed.every((name) => stringValue(name) && name === name.trim() && name.trim() !== '')) {
        throw new Error('array');
      }
      disabled = parsed as string[];
    } catch {
      errors.disabled_mcp_servers = '禁用 MCP 服务器必须是非空名称的 JSON 字符串数组';
      return { mcp_servers: servers, disabled_mcp_servers: [], strict_mcp_config: false, errors };
    }
  }
  if (disabled.some((name) => Object.hasOwn(servers, name))) {
    errors.disabled_mcp_servers = '同一 MCP 不能同时新增和禁用';
  }
  return {
    mcp_servers: servers,
    disabled_mcp_servers: disabled,
    strict_mcp_config: rules.strictMcp ? draft.strictMcpConfig : false,
    errors,
  };
}

/** The reviewer request the create-session call may carry; `null` means "do not send the key". */
export function reviewerRequest(draft: LaunchDraft, rules: EngineRules): LaunchReviewerRequest | null {
  if (!rules.reviewer) return null;
  const notes = draft.reviewerNotes.trim();
  const rawMax = draft.maxAutoApprovals.trim();
  const max = rawMax === '' ? null : Number(rawMax);
  // `null` inherits: omit the key so the Hub's own default decides. Only an explicit opt-out may
  // ever send `enabled: false`, otherwise a default-on reviewer is silently switched off.
  if (draft.reviewerOverride === false) return { enabled: false };
  if (draft.reviewerOverride === null && !notes && max === null) return null;
  return {
    enabled: true,
    ...(notes ? { notes } : {}),
    ...(max !== null && Number.isFinite(max) ? { max_auto_approvals: Math.trunc(max) } : {}),
  };
}

const lines = (text: string): string[] => text.split('\n').map((line) => line.trim()).filter(Boolean);

/** Draft → the two wire bodies, with every legacy validation the launcher performs. */
export function buildLaunch(
  draft: LaunchDraft,
  profile: LaunchProfile | null,
  engines: EngineCatalog,
  reviewerConfig: ReviewerConfig | null | undefined,
): BuiltLaunch {
  const rules = engineRules(profile, engines);
  const engine = String(profile?.engine ?? '').toLowerCase();
  const errors: LaunchFieldErrors = {};
  if (!profile) errors.profile = '请先在设置中启用至少一个 Profile';

  let extraArgs: string[] = [];
  if (rules.extraArgs && draft.extraArgs.trim()) {
    try {
      extraArgs = parseExtraArgs(draft.extraArgs);
    } catch (error) {
      errors.extra_args = error instanceof Error ? error.message : '本次启动参数无效';
    }
  }

  let compactionThreshold: string | null = null;
  try {
    compactionThreshold = parseCompactionThreshold(draft.compactionThreshold);
  } catch (error) {
    errors.compaction_threshold = error instanceof Error ? error.message : '自动压缩阈值无效';
  }

  const env = draft.env.trim();
  if (env) {
    const bad = env.split(/\r?\n/).find((line) => {
      const trimmed = line.trim();
      return trimmed !== '' && !trimmed.includes('=');
    });
    if (bad !== undefined) errors.env = '环境变量每行需为 KEY=VALUE';
  }

  const maxApprovals = draft.maxAutoApprovals.trim();
  if (rules.reviewer && effectiveReviewerEnabled(draft, profile, reviewerConfig) && maxApprovals !== '') {
    const value = Number(maxApprovals);
    if (!Number.isInteger(value) || value < 0 || value > 1000) {
      errors.reviewer = '本会话自动审批上限需为 0–1000 的整数';
    }
  }

  const mcp = mcpOverride(draft, rules);
  Object.assign(errors, mcp.errors);

  const request: LaunchRequest = {
    profile_id: draft.profileId,
    task: draft.task.trim() || null,
    cwd: draft.cwd.trim() || null,
    title: draft.title.trim() || null,
    model: rules.models ? draft.model || null : null,
    thinking_level: rules.models ? draft.thinkingLevel || null : null,
    approval_mode: rules.approval ? draft.approvalMode : null,
    env: env || null,
    extra_args: extraArgs,
    compaction_threshold: compactionThreshold,
    mcp_servers: mcp.mcp_servers,
    disabled_mcp_servers: mcp.disabled_mcp_servers,
    strict_mcp_config: mcp.strict_mcp_config,
    approval_reviewer: reviewerRequest(draft, rules),
    extra_roots: EXTRA_ROOT_ENGINES.includes(engine) ? lines(draft.extraRoots) : [],
    auto_approve_once_prefixes: PREFIX_ENGINES.includes(engine) ? lines(draft.autoPrefixes) : [],
  };
  const preview: LaunchPreviewRequest = {
    profile_id: request.profile_id,
    cwd: request.cwd,
    model: request.model,
    thinking_level: request.thinking_level,
    approval_mode: request.approval_mode,
    env: request.env,
    extra_args: request.extra_args,
    compaction_threshold: request.compaction_threshold,
    mcp_servers: request.mcp_servers,
    disabled_mcp_servers: request.disabled_mcp_servers,
    strict_mcp_config: request.strict_mcp_config,
    approval_reviewer: request.approval_reviewer,
    extra_roots: request.extra_roots,
    auto_approve_once_prefixes: request.auto_approve_once_prefixes,
  };
  return { request, preview, errors };
}

export function hasLaunchErrors(errors: LaunchFieldErrors): boolean {
  return Object.keys(errors).length > 0;
}

export function firstErrorField(errors: LaunchFieldErrors): LaunchFieldKey | null {
  const order: LaunchFieldKey[] = [
    'profile', 'task', 'cwd', 'model', 'thinking', 'approval', 'reviewer',
    'title', 'env', 'extra_args', 'compaction_threshold', 'mcp_servers',
    'disabled_mcp_servers', 'strict_mcp_config',
  ];
  return order.find((key) => Boolean(errors[key])) ?? null;
}

// ----------------------------------------------------------------------------------- capacity

function limitText(value: number | null | undefined): string {
  return typeof value === 'number' && Number.isFinite(value) ? String(value) : '不限';
}

function countText(value: number | undefined): string {
  return typeof value === 'number' && Number.isFinite(value) ? String(value) : '?';
}

/** `引擎 codex 2 / 3 · 分组 default 1 / 2 · 排队 1` — the tabular breakdown under the 409 block. */
export function capacityFacts(capacity: LaunchCapacity | null | undefined): string {
  if (!capacity) return '';
  const bits = [`引擎 ${capacity.engine || '?'} ${countText(capacity.engine_active)} / ${limitText(capacity.engine_limit)}`];
  if (capacity.group) {
    bits.push(`分组 ${capacity.group} ${countText(capacity.group_active)} / ${limitText(capacity.group_limit)}`);
  }
  bits.push(`排队 ${countText(capacity.queue_depth)}`);
  return bits.join(' · ');
}

export function capacityHeadline(failure: LaunchFailure): string {
  if (failure.code === 'queue_full') return '队列已满';
  const engine = failure.capacity?.engine || '';
  return engine ? `${engine} 并发已满` : '并发已满';
}

/** 加入队列 exists only when the refusal is about slots, the queue is on, and it has room. */
export function canJoinQueue(failure: LaunchFailure | null | undefined): boolean {
  if (!failure || failure.code !== 'capacity_full') return false;
  const capacity = failure.capacity;
  if (!capacity) return false;
  if (capacity.max_queue <= 0) return false;
  return capacity.queue_depth < capacity.max_queue;
}

/** A bare 409 is a capacity refusal. One that names another reason is a conflict. */
export function failureFromStatus(status: number, payload: unknown): LaunchFailure {
  const body = plainObject(payload) ? payload : {};
  const capacityRaw = plainObject(body.capacity) ? body.capacity : null;
  const capacity = capacityRaw
    ? {
      engine: String(capacityRaw.engine ?? ''),
      group: typeof capacityRaw.group === 'string' && capacityRaw.group ? capacityRaw.group : null,
      engine_limit: numberOrNull(capacityRaw.engine_limit),
      engine_active: numberOrZero(capacityRaw.engine_active),
      engine_queued: numberOrZero(capacityRaw.engine_queued),
      group_limit: numberOrNull(capacityRaw.group_limit),
      group_active: numberOrZero(capacityRaw.group_active),
      group_queued: numberOrZero(capacityRaw.group_queued),
      at_capacity: capacityRaw.at_capacity === true,
      queue_depth: numberOrZero(capacityRaw.queue_depth),
      max_queue: numberOrZero(capacityRaw.max_queue),
    }
    : null;
  const code = String(body.error ?? '');
  const failureCode: LaunchFailureCode = code === 'capacity_full' || code === 'queue_full'
    ? code
    : status === 409
      ? (code ? 'conflict' : 'capacity_full')
      : status === 400 || status === 422
        ? 'validation'
        : status === 403
          ? 'forbidden'
          : status === 404
            ? 'conflict'
            : 'unknown';
  const message = String(body.message ?? body.detail ?? '').trim()
    || (status === 409 ? '并发已满' : `启动失败（HTTP ${status}）`);
  return { status, code: failureCode, message, capacity };
}

function numberOrNull(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

function numberOrZero(value: unknown): number {
  const found = numberOrNull(value);
  return found !== null && found > 0 ? Math.floor(found) : 0;
}

// ---------------------------------------------------------------------------- path shortening

/** `地…\repo\worktree`: the tail is what identifies a directory, the head is noise. */
export function shortenCwd(cwd: string, keep = 2): string {
  const trimmed = cwd.trim();
  if (!trimmed) return '';
  const separator = trimmed.includes('\\') ? '\\' : '/';
  const parts = trimmed.split(/[\\/]+/).filter(Boolean);
  if (parts.length <= keep + 1) return trimmed;
  return `${separator === '\\' ? '…\\' : '…/'}${parts.slice(-keep).join(separator)}`;
}

// -------------------------------------------------------------------------- command palette

export interface PalettePending {
  requestId: string;
  kind: 'approval_request' | 'question';
  title: string;
  summary?: string | null;
  createdAt: number | null;
  canRespond?: boolean;
}

export interface PaletteSession {
  sessionId: string;
  title: string | null;
  task: string | null;
  engine: string;
  status: string;
  pending?: PalettePending | null;
  updatedAt?: number | null;
  profileId?: string | null;
  cwd?: string | null;
}

export interface PaletteArchiveSession {
  sessionId: string;
  title?: string | null;
  task?: string | null;
  engine?: string | null;
  status?: string | null;
  endedAt?: number | null;
  cwd?: string | null;
  profileId?: string | null;
  resumable?: boolean | null;
}

export interface PaletteAction {
  id: string;
  label: string;
  /** Rendered as `<kbd>` chips, e.g. `['Ctrl', 'N']`. */
  keys?: readonly string[];
  keywords?: readonly string[];
  disabled?: boolean;
  disabledReason?: string;
}

export interface PaletteSettingsPage {
  id: string;
  label: string;
  keywords?: readonly string[];
}

export type PaletteChoiceKind = 'session' | 'archive' | 'action' | 'settings' | 'profile';

/** What the person picked last; a tie-breaker only, never a filter. */
export interface PaletteRecentChoice {
  kind: PaletteChoiceKind;
  id: string;
  at?: number | null;
}

export interface CommandPaletteProps {
  open: boolean;
  sessions: readonly PaletteSession[];
  /** Already-cached archive rows; opening or filtering the palette never fetches. */
  archiveRecords?: readonly PaletteArchiveSession[];
  profiles: readonly LaunchProfile[];
  actions: readonly PaletteAction[];
  settingsPages: readonly PaletteSettingsPage[];
  recentChoices?: readonly PaletteRecentChoice[];
  now?: number;
  onClose(): void;
  /** Enter on a 需要处理 row focuses the Deck on that session. */
  onFocusAttention?(sessionId: string, requestId: string): void;
  onFocusSession?(sessionId: string): void;
  onOpenArchiveSession?(sessionId: string): void;
  onRunAction?(actionId: string): void;
  onOpenSettingsPage?(pageId: string): void;
  onLaunchProfile?(profileId: string): void;
  onLaunchWithTask?(task: string): void;
  returnFocusTo?: HTMLElement | null;
}

// ---------------------------------------------------------------------------- shortcut sheet

export type ShortcutLayer = 'T+C' | 'C' | 'C·fleet' | 'C·deck';

export type ShortcutGroup = 'global' | 'workspace' | 'deck' | 'terminal';

export interface ShortcutCatalogEntry {
  group: ShortcutGroup;
  /** Each chord is a list of keys; several chords mean "any of these". */
  keys: readonly (readonly string[])[];
  label: string;
  layer: ShortcutLayer;
  note?: string;
}

export const SHORTCUT_GROUP_ORDER: readonly ShortcutGroup[] = ['global', 'workspace', 'deck', 'terminal'];

export const SHORTCUT_GROUP_LABELS: Readonly<Record<ShortcutGroup, string>> = {
  global: '全局 (T + C)',
  workspace: '工作区与列表 (C 层)',
  deck: '审批台 (C 层)',
  terminal: '终端与输入 (T 层)',
};

/**
 * The one catalogue the sheet renders. Each entry mirrors `keybinds.ts` (`classify`) plus the two
 * surfaces this slice adds (`Ctrl+K`, `?`); the sheet never derives a row of its own, so a keybind
 * change is a data change here and nothing can drift out of sync silently.
 */
export const KEYBIND_CATALOG: readonly ShortcutCatalogEntry[] = [
  { group: 'global', keys: [['Ctrl', 'Enter']], label: '提交当前输入', layer: 'T+C', note: '输入框与终端里都可用' },
  { group: 'global', keys: [['Ctrl', 'N'], ['Alt', 'N']], label: '启动 Sub-Agent（快速启动）', layer: 'T+C' },
  { group: 'global', keys: [['Ctrl', 'K']], label: '打开命令面板', layer: 'C', note: '终端内 Ctrl+K 仍是 TUI 的 kill-line' },
  { group: 'global', keys: [['?']], label: '打开快捷键速查', layer: 'C' },
  { group: 'global', keys: [['Ctrl', ',']], label: '打开设置', layer: 'T+C' },
  { group: 'global', keys: [['Ctrl', 'W'], ['Alt', 'W']], label: '关闭当前标签页', layer: 'T+C' },
  { group: 'global', keys: [['Ctrl', '\\']], label: '切换分屏', layer: 'T+C' },
  { group: 'global', keys: [['Ctrl', 'Alt', 'T']], label: '记录 / 终端视图切换', layer: 'T+C' },
  { group: 'global', keys: [['Ctrl', 'I']], label: '打开 / 关闭检查器', layer: 'T+C' },
  { group: 'global', keys: [['Alt', 'S']], label: '展开补充上下文', layer: 'T+C' },
  { group: 'global', keys: [['Alt', '↑'], ['Alt', '↓']], label: '上一个 / 下一个会话', layer: 'T+C' },
  { group: 'global', keys: [['Alt', 'A']], label: '跳到第一个需要处理', layer: 'T+C' },
  { group: 'global', keys: [['Esc']], label: '关闭最上层浮层', layer: 'T+C', note: '终端里交给 TUI' },
  { group: 'workspace', keys: [['['], [']']], label: '上一个 / 下一个需要处理', layer: 'C' },
  { group: 'workspace', keys: [['/']], label: '聚焦 Fleet 搜索', layer: 'C' },
  { group: 'workspace', keys: [['J'], ['K']], label: '列表下一行 / 上一行', layer: 'C·fleet' },
  { group: 'workspace', keys: [['T']], label: '勾选 / 取消勾选', layer: 'C·fleet' },
  { group: 'workspace', keys: [['Enter']], label: '打开聚焦的会话', layer: 'C·fleet' },
  { group: 'workspace', keys: [['Delete']], label: '终止聚焦的会话', layer: 'C·fleet', note: '两步确认' },
  { group: 'workspace', keys: [['1'], ['2']], label: '记录 / 终端视图', layer: 'C' },
  { group: 'deck', keys: [['A']], label: '批准一次', layer: 'C·deck' },
  { group: 'deck', keys: [['S']], label: '批准本会话', layer: 'C·deck' },
  { group: 'deck', keys: [['R']], label: '拒绝', layer: 'C·deck' },
  { group: 'deck', keys: [['C']], label: '拒绝并反馈', layer: 'C·deck' },
  { group: 'deck', keys: [['P']], label: '设为审批原则', layer: 'C·deck' },
  { group: 'deck', keys: [['1–9']], label: '选择第 1–9 个选项', layer: 'C·deck' },
  { group: 'terminal', keys: [['Esc']], label: '中断当前轮（TUI 自己处理）', layer: 'T+C', note: '裸 Esc 永远先给 TUI' },
  { group: 'terminal', keys: [['Ctrl', 'C']], label: '中断当前进程', layer: 'T+C' },
  { group: 'terminal', keys: [['Ctrl', 'K']], label: 'kill-line（删到行尾）', layer: 'C', note: '.xterm 内不会打开命令面板' },
];

export interface ShortcutSheetProps {
  open: boolean;
  catalog: readonly ShortcutCatalogEntry[];
  onClose(): void;
  returnFocusTo?: HTMLElement | null;
}

/** Groups in catalog order, empty ones dropped; rows keep their catalogue order. */
export function groupShortcutCatalog(
  catalog: readonly ShortcutCatalogEntry[],
): readonly { group: ShortcutGroup; label: string; entries: readonly ShortcutCatalogEntry[] }[] {
  const out: { group: ShortcutGroup; label: string; entries: ShortcutCatalogEntry[] }[] = [];
  for (const group of SHORTCUT_GROUP_ORDER) {
    const entries = catalog.filter((entry) => entry.group === group);
    if (!entries.length) continue;
    out.push({ group, label: SHORTCUT_GROUP_LABELS[group], entries });
  }
  return out;
}
