/**
 * The typed contract of the eight-page settings workbench.
 *
 * Two things live here and nowhere else:
 *
 * 1. **Wire models** — the exact shape the Hub sends for `GET /api/profiles`,
 *    `GET /api/approval-reviewer`, `GET /api/hub/desktop-update/status` and friends. They mirror
 *    the Python payload builders field for field, so a page never guesses a key name.
 * 2. **`SettingsPorts`** — the one seam Slice 3C-Wire implements with the live Hub client. The pages
 *    call ports only; they never touch `fetch`, never build a URL and never read a global.
 *
 * Everything else in this module is a pure derivation (validation, parsing, formatting, snippets):
 * no DOM, no React, no I/O — which is what makes the pages testable without a network.
 */
import type { DispatchApi } from '../dispatch-pauses';
import type { ResolvedTheme, ThemePreference } from '../theme-types';
import type {
  DesktopUpdateStatus,
  UpdateActionName,
  UpdateButtonDescriptor,
  UpdateControl,
} from '../update-state';

// ------------------------------------------------------------------------------- pages

export type SettingsPageId =
  | 'profiles'
  | 'engines'
  | 'accounts'
  | 'concurrency'
  | 'routing'
  | 'routing-critic'
  | 'reviewer'
  | 'update'
  | 'mcp';

export interface SettingsPageMeta {
  id: SettingsPageId;
  /** Nav label, also the breadcrumb tail. */
  label: string;
  /** Sprite symbol from `static/index.html` (never a new icon). */
  icon: string;
}

/** Settings pages, in rail order. Labels double as the breadcrumb tail and the guard's page list. */
export const SETTINGS_PAGES: readonly SettingsPageMeta[] = [
  { id: 'profiles', label: 'Profile', icon: '#i-layers' },
  { id: 'engines', label: '引擎与模型', icon: '#i-cpu' },
  { id: 'accounts', label: '登录账号', icon: '#i-account' },
  { id: 'concurrency', label: '并发', icon: '#i-gauge' },
  { id: 'routing', label: '路由总则', icon: '#i-compass' },
  { id: 'routing-critic', label: '路由审查', icon: '#i-search' },
  { id: 'reviewer', label: '审批代理', icon: '#i-shield' },
  { id: 'update', label: '更新与应用', icon: '#i-download' },
  { id: 'mcp', label: 'MCP 接入', icon: '#i-plug' },
];

/** Last opened page, so reopening the workbench lands where the person left it. */
export const SETTINGS_PAGE_STORAGE_KEY = 'subAgentHub.settings.page.v1';

export function isSettingsPageId(value: unknown): value is SettingsPageId {
  return SETTINGS_PAGES.some((page) => page.id === value);
}

export function settingsPageMeta(id: SettingsPageId): SettingsPageMeta {
  return SETTINGS_PAGES.find((page) => page.id === id) ?? SETTINGS_PAGES[0];
}

// ------------------------------------------------------------------------------- engines

/** Console order, most-used first; an unknown engine sorts last but is always listed. */
export const ENGINE_ORDER: readonly string[] = ['omp', 'kimi', 'agy', 'codex', 'claude', 'doubao', 'pwsh'];

export interface EngineModel {
  id: string;
  label?: string | null;
  /** The friendly name discovery reported for this model. */
  display_name?: string | null;
  /** `false` = switched off in the engine catalog; the option stays visible but cannot be picked. */
  enabled?: boolean;
  group?: string | null;
  note?: string | null;
  thinking_levels?: readonly string[] | null;
  default_thinking_level?: string | null;
  context_window?: number | null;
}

export interface ModelGroupSummary {
  name: string;
  total: number;
  enabled_count?: number;
  disabled_count?: number;
  enabled?: boolean;
  partial?: boolean;
  group_disabled?: boolean;
}

export interface EngineInfo {
  name?: string | null;
  enabled?: boolean;
  installed?: boolean | null;
  binary?: string | null;
  config_dir?: string | null;
  default_model?: string | null;
  default_thinking_level?: string | null;
  cli_flags_template?: {
    model?: string | null;
    thinking_level?: string | null;
    thinking?: string | null;
  } | null;
  models?: readonly EngineModel[] | null;
  /** Thinking levels the engine (or discovered models) accept. */
  thinking_levels?: readonly string[] | null;
  model_groups?: readonly ModelGroupSummary[] | null;
  disabled_model_groups?: readonly string[] | null;
  all_discovered_models?: readonly string[] | null;
  available_models?: readonly string[] | null;
  available_thinking_levels?: readonly string[] | null;
  disabled_models?: readonly string[] | null;
  model_notes?: Readonly<Record<string, string>> | null;
}

export function engineName(engine: string, engines: Readonly<Record<string, EngineInfo>>): string {
  const info = engines[engine];
  const name = (info?.name || '').trim();
  return name || engine;
}

/** Catalog order first, then any engine only a profile or a cap knows about. */
export function sortEngineIds(ids: readonly string[]): string[] {
  const rank = (id: string): number => {
    const index = ENGINE_ORDER.indexOf(id);
    return index === -1 ? ENGINE_ORDER.length : index;
  };
  return [...new Set(ids)].sort((a, b) => (rank(a) - rank(b)) || a.localeCompare(b));
}

export function engineModels(
  engine: string,
  engines: Readonly<Record<string, EngineInfo>>,
): EngineModel[] {
  const info = engines[engine];
  const models = Array.isArray(info?.models) ? info?.models ?? [] : [];
  const seen = new Set<string>();
  const out: EngineModel[] = [];
  for (const model of models) {
    const id = String(model?.id ?? '');
    if (!id || seen.has(id)) continue;
    seen.add(id);
    out.push({
      id,
      label: model.label ?? model.display_name ?? null,
      display_name: model.display_name ?? model.label ?? null,
      enabled: model.enabled !== false,
      group: model.group ?? null,
      note: model.note ?? null,
      thinking_levels: model.thinking_levels ?? null,
      default_thinking_level: model.default_thinking_level ?? null,
      ...(model.context_window != null ? { context_window: model.context_window } : {}),
    });
  }
  return out;
}

/** The aggregator prefix of a model id (`vendor/model` → `vendor`); "" when there is none. */
export function extractModelGroup(id: string): string {
  const value = String(id ?? '').trim();
  const slash = value.indexOf('/');
  return slash > 0 ? value.slice(0, slash) : '';
}

export interface ModelGroupView {
  name: string;
  label: string;
  models: EngineModel[];
  total: number;
  enabledCount: number;
  groupDisabled: boolean;
  allEnabled: boolean;
  partial: boolean;
  /** "其他模型": the switchless trailing bucket for ids that carry no prefix. */
  switchless: boolean;
}

/**
 * Group the model list exactly like the console catalog does: declared groups first (in the order
 * their first member appears), then a switchless "其他模型" bucket when prefixed and unprefixed ids
 * coexist. An engine whose ids carry no prefix yields one switchless group, so the page can render a
 * flat list without a special case.
 */
export function collectModelGroups(
  info: EngineInfo | undefined,
  models: readonly EngineModel[],
): ModelGroupView[] {
  const summaries = new Map<string, ModelGroupSummary>();
  for (const summary of info?.model_groups ?? []) {
    if (summary?.name) summaries.set(summary.name, summary);
  }
  const order: string[] = [];
  const buckets = new Map<string, EngineModel[]>();
  for (const model of models) {
    const group = String(model.group || extractModelGroup(model.id));
    if (!group) continue;
    if (!buckets.has(group)) {
      buckets.set(group, []);
      order.push(group);
    }
    buckets.get(group)?.push(model);
  }
  const ungrouped = models.filter((model) => !String(model.group || extractModelGroup(model.id)));
  const groups: ModelGroupView[] = order.map((name) => {
    const members = buckets.get(name) ?? [];
    const enabledCount = members.filter((model) => model.enabled !== false).length;
    const disabledGroups = info?.disabled_model_groups ?? [];
    return {
      name,
      label: name,
      models: members,
      total: members.length,
      enabledCount,
      groupDisabled: disabledGroups.includes(name) || summaries.get(name)?.group_disabled === true,
      allEnabled: members.length > 0 && enabledCount === members.length,
      partial: enabledCount > 0 && enabledCount < members.length,
      switchless: false,
    };
  });
  if (ungrouped.length) {
    const enabledCount = ungrouped.filter((model) => model.enabled !== false).length;
    groups.push({
      name: '',
      label: groups.length ? '其他模型' : '全部模型',
      models: ungrouped,
      total: ungrouped.length,
      enabledCount,
      groupDisabled: false,
      allEnabled: enabledCount === ungrouped.length,
      partial: enabledCount > 0 && enabledCount < ungrouped.length,
      switchless: true,
    });
  }
  return groups;
}

/**
 * The groups that own a real concurrency cap. The switchless "其他模型" bucket carries the empty
 * name, so it must never become an editable cap key: the Hub would receive `""` as a group.
 */
export function capGroups(groups: readonly ModelGroupView[]): ModelGroupView[] {
  return groups.filter((group) => !group.switchless && Boolean(group.name.trim()));
}

export function engineDefaultModel(
  engine: string,
  engines: Readonly<Record<string, EngineInfo>>,
): string {
  return String(engines[engine]?.default_model ?? '');
}

/**
 * Every model id the catalog has ever discovered: the option list plus `all_discovered_models`,
 * which keeps models that discovery found but the policy filtered out.
 */
export function discoveredModelIds(info: EngineInfo | undefined): string[] {
  const fromOptions = (info?.models ?? []).map((model) => String(model?.id ?? '')).filter(Boolean);
  const all = (info?.all_discovered_models ?? []).map((id) => String(id ?? '')).filter(Boolean);
  return [...new Set([...fromOptions, ...all])];
}

// ------------------------------------------------------------------------------ profiles

/** One profile as the settings show it. The engine, command and approval mode live in the trusted file. */
export interface ProfileRecipe {
  id: string;
  engine: string;
  name?: string | null;
  enabled?: boolean;
  when_to_use?: string | null;
  description?: string | null;
  default_model?: string | null;
  default_thinking_level?: string | null;
  bypass_approvals?: boolean;
  /** Why it cannot start now. */
  unavailable?: string | null;
  /** The trusted profile that this one was made from here. */
  template?: string | null;
  /** `true` when the Hub lets the owner edit every field of this profile here. */
  editable?: boolean;
  /** Whether the Hub allows deleting this row; absent on older Hubs (derived profiles only). */
  removable?: boolean;
  /** Owner-editable fields; present only when `editable`. */
  executable?: string | null;
  cwd?: string | null;
  home?: string | null;
  roots?: readonly string[] | null;
  env?: Readonly<Record<string, string>> | null;
  args?: readonly string[] | null;
  max_concurrency?: number | null;
  mcp_servers?: Readonly<Record<string, unknown>> | null;
  models?: readonly string[] | null;
  loopback_proxy?: string | null;
  [key: string]: unknown;
}

export interface ProfileDraft {
  isNew: boolean;
  /** Whether the owner may edit the command, directories, environment and approval here. */
  editable: boolean;
  id: string;
  name: string;
  /** Only a new profile chooses one; it brings the engine, the command and the approval mode. */
  template: string;
  engine: string;
  enabled: boolean;
  whenToUse: string;
  description: string;
  defaultModel: string;
  defaultThinking: string;
  /** Owner-editable fields. Lines for lists, `KEY=VALUE` for env, JSON for MCP servers. */
  bypassApprovals: boolean;
  executable: string;
  cwd: string;
  home: string;
  roots: string;
  env: string;
  args: string;
  maxConcurrency: string;
  mcpServers: string;
  models: string;
  loopbackProxy: string;
}

export interface ProfileSavePayload {
  id: string;
  template?: string;
  enabled: boolean;
  name: string;
  when_to_use: string;
  description: string;
  default_model: string;
  default_thinking_level: string;
  /** New profiles chosen by engine instead of a template. */
  engine?: string;
  editable?: boolean;
  executable?: string | null;
  cwd?: string | null;
  home?: string | null;
  roots?: readonly string[];
  env?: Readonly<Record<string, string>>;
  args?: readonly string[];
  bypass_approvals?: boolean;
  max_concurrency?: number | null;
  mcp_servers?: Readonly<Record<string, unknown>>;
  models?: readonly string[];
  loopback_proxy?: string | null;
}

export interface ProfileSaveOptions {
  /** Make a new profile. An id that was ever used answers 409 `profile_exists`. */
  createOnly?: boolean;
}

export type ProfileFieldErrors = Partial<Record<
  'id' | 'template' | 'engine' | 'executable' | 'cwd' | 'home' | 'maxConcurrency' | 'mcpServers' | 'env' | 'loopbackProxy',
  string
>>;

const listText = (value: unknown): string[] =>
  (Array.isArray(value) ? value.map((entry) => String(entry ?? '')).filter(Boolean) : []);

/** `KEY=VALUE` lines of the form, as the object the Hub stores. */
export function parseEnvText(text: string): Record<string, string> {
  const out: Record<string, string> = {};
  for (const line of String(text ?? '').split(/\r?\n/)) {
    const trimmed = line.trim();
    if (!trimmed) continue;
    const at = trimmed.indexOf('=');
    if (at <= 0) continue;
    out[trimmed.slice(0, at).trim()] = trimmed.slice(at + 1);
  }
  return out;
}

export function profileDraftFromRecipe(id: string, recipe: ProfileRecipe): ProfileDraft {
  const env = recipe.env && typeof recipe.env === 'object' && !Array.isArray(recipe.env) ? recipe.env : {};
  return {
    isNew: false,
    editable: recipe.editable === true,
    id,
    name: String(recipe.name ?? ''),
    template: recipe.template ?? '',
    engine: recipe.engine,
    enabled: recipe.enabled !== false,
    whenToUse: String(recipe.when_to_use ?? ''),
    description: String(recipe.description ?? ''),
    defaultModel: String(recipe.default_model ?? ''),
    defaultThinking: String(recipe.default_thinking_level ?? ''),
    bypassApprovals: recipe.bypass_approvals === true,
    executable: String(recipe.executable ?? ''),
    cwd: String(recipe.cwd ?? ''),
    home: String(recipe.home ?? ''),
    roots: listText(recipe.roots).join('\n'),
    env: Object.entries(env).map(([key, value]) => `${key}=${String(value ?? '')}`).join('\n'),
    args: listText(recipe.args).join('\n'),
    maxConcurrency: recipe.max_concurrency != null ? String(recipe.max_concurrency) : '',
    mcpServers: recipe.mcp_servers && Object.keys(recipe.mcp_servers).length
      ? JSON.stringify(recipe.mcp_servers, null, 2) : '',
    models: listText(recipe.models).join('\n'),
    loopbackProxy: String(recipe.loopback_proxy ?? ''),
  };
}

/** The profiles that a new one can be made from: enabled, and written in the trusted file. */
export function profileTemplates(recipes: Readonly<Record<string, ProfileRecipe>>): Array<[string, ProfileRecipe]> {
  return sortProfileEntries(recipes).filter(([, recipe]) => !recipe.template && recipe.enabled !== false);
}

export function newProfileDraft(template: string, recipes: Readonly<Record<string, ProfileRecipe>>): ProfileDraft {
  return {
    isNew: true, editable: true, id: '', name: '', template, engine: recipes[template]?.engine ?? '', enabled: true,
    whenToUse: '', description: '', defaultModel: '', defaultThinking: '',
    bypassApprovals: false, executable: '', cwd: '', home: '', roots: '', env: '', args: '',
    maxConcurrency: '', mcpServers: '', models: '', loopbackProxy: '',
  };
}

function profileOwnerFields(draft: ProfileDraft): Partial<ProfileSavePayload> {
  const max = draft.maxConcurrency.trim();
  let mcp: Record<string, unknown> | undefined;
  if (draft.mcpServers.trim()) {
    try {
      const parsed: unknown = JSON.parse(draft.mcpServers);
      if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) mcp = parsed as Record<string, unknown>;
    } catch { /* reported by validation */ }
  }
  return {
    executable: draft.executable.trim() || null,
    cwd: draft.cwd.trim() || null,
    home: draft.home.trim() || null,
    roots: draft.roots.split(/\r?\n/).map((line) => line.trim()).filter(Boolean),
    env: parseEnvText(draft.env),
    args: draft.args.split(/\r?\n/).map((line) => line.trim()).filter(Boolean),
    bypass_approvals: draft.bypassApprovals,
    max_concurrency: max ? Number(max) : null,
    mcp_servers: mcp ?? {},
    models: draft.models.split(/\r?\n|,/).map((id) => id.trim()).filter(Boolean),
    loopback_proxy: draft.loopbackProxy.trim() || null,
  };
}

export function profilePayload(draft: ProfileDraft): ProfileSavePayload {
  const base: ProfileSavePayload = {
    id: draft.id.trim(),
    ...(draft.isNew && draft.template ? { template: draft.template } : {}),
    enabled: draft.enabled,
    name: draft.name.trim(),
    when_to_use: draft.whenToUse.trim(),
    description: draft.description.trim(),
    default_model: draft.defaultModel,
    default_thinking_level: draft.defaultThinking.trim(),
  };
  if (draft.isNew) {
    const owner = profileOwnerFields(draft);
    return {
      ...base,
      ...(!draft.template ? { engine: draft.engine.trim() } : {}),
      ...(draft.bypassApprovals ? { bypass_approvals: true } : {}),
      ...(owner.executable ? { executable: owner.executable } : {}),
      ...(owner.cwd ? { cwd: owner.cwd } : {}),
      ...(owner.home ? { home: owner.home } : {}),
      ...(owner.roots?.length ? { roots: owner.roots } : {}),
      ...(Object.keys(owner.env ?? {}).length ? { env: owner.env } : {}),
      ...(owner.args?.length ? { args: owner.args } : {}),
      ...(owner.max_concurrency != null ? { max_concurrency: owner.max_concurrency } : {}),
      ...(Object.keys(owner.mcp_servers ?? {}).length ? { mcp_servers: owner.mcp_servers } : {}),
      ...(owner.models?.length ? { models: owner.models } : {}),
      ...(owner.loopback_proxy ? { loopback_proxy: owner.loopback_proxy } : {}),
    };
  }
  // A trusted-file profile keeps its launch fields to the file itself; an owner-editable profile
  // sends them all, and the Hub merges an empty value back to the file's own.
  if (draft.editable) return { ...base, ...profileOwnerFields(draft) };
  return base;
}

export function validateNewProfile(draft: ProfileDraft, recipes: Readonly<Record<string, ProfileRecipe>>): ProfileFieldErrors {
  const errors: ProfileFieldErrors = {};
  if (draft.isNew) {
    const id = draft.id.trim();
    if (!id) errors.id = '请填写 Profile ID';
    else if (!/^[A-Za-z0-9._:-]{1,95}$/.test(id) || id.endsWith('.')) {
      errors.id = 'ID 只能用英文字母、数字和 . _ : -，最多 95 个字符，且不能以 . 结尾';
    } else if (recipes[id]) errors.id = `ID「${id}」已存在，请换一个`;
    if (!draft.template) {
      if (!draft.engine.trim()) errors.engine = '请选择引擎';
      if (!draft.executable.trim()) errors.executable = '请填写可执行文件路径';
      if (!draft.cwd.trim()) errors.cwd = '请填写默认工作目录';
    }
  }
  const max = draft.maxConcurrency.trim();
  if (max && (!/^\d+$/.test(max) || Number(max) < 1 || Number(max) > 1024)) {
    errors.maxConcurrency = '并发上限需为 1–1024 的整数，留空不限';
  }
  if (draft.mcpServers.trim()) {
    try {
      const parsed: unknown = JSON.parse(draft.mcpServers);
      if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) errors.mcpServers = 'MCP 服务器必须是 JSON 对象';
    } catch { errors.mcpServers = 'MCP 服务器必须是有效 JSON'; }
  }
  if (draft.env.split(/\r?\n/).some((line) => line.trim() !== '' && !line.trim().includes('='))) {
    errors.env = '环境变量每行需为 KEY=VALUE';
  }
  const proxy = draft.loopbackProxy.trim();
  if (proxy && !/^http:\/\/127\.0\.0\.1:\d+$/.test(proxy)) errors.loopbackProxy = '只接受 http://127.0.0.1:端口';
  return errors;
}

/** The `默认` badge on a model row: the engine default, or any profile's explicit default. */
export function profileIdsUsingDefault(
  recipes: Readonly<Record<string, ProfileRecipe>>,
  engine: string,
  model: string,
): string[] {
  return profileIdsUsingAnyDefault(recipes, engine, [model]);
}

/**
 * Every profile of `engine` whose *explicit* default model sits in `models`. A profile that inherits
 * the engine default (`default_model_source === 'engine'`) is not pinned to any one id, so it is not
 * listed: disabling the inherited model does not break a stored choice.
 */
export function profileIdsUsingAnyDefault(
  recipes: Readonly<Record<string, ProfileRecipe>>,
  engine: string,
  models: readonly string[],
): string[] {
  const wanted = new Set(models.filter(Boolean));
  if (!wanted.size) return [];
  return Object.entries(recipes)
    .filter(([, recipe]) => String(recipe.engine ?? '') === engine
      && recipe.default_model_source !== 'engine'
      && wanted.has(String(recipe.default_model ?? '')))
    .map(([id]) => id)
    .sort((a, b) => a.localeCompare(b));
}

/**
 * The model a profile of this engine should fall back to when `removed` is switched off: the engine
 * default when it survives, otherwise the first model that is still enabled. `''` when nothing is
 * left — the caller says 无可用回退 rather than naming a model it is about to disable.
 */
export function fallbackModel(
  models: readonly EngineModel[],
  engine: string,
  engines: Readonly<Record<string, EngineInfo>>,
  removed: readonly string[] = [],
): string {
  const going = new Set(removed);
  const enabled = models.filter((model) => model.enabled !== false && !going.has(model.id));
  const engineDefault = engineDefaultModel(engine, engines);
  if (engineDefault && enabled.some((model) => model.id === engineDefault)) return engineDefault;
  return enabled[0]?.id ?? '';
}

// --------------------------------------------------------------------------- concurrency

export const CONCURRENCY_MAX = 64;
export const MAX_QUEUE = 1000;
export const DEFAULT_MAX_QUEUE = 200;

export interface ConcurrencyConfig {
  default?: number | null;
  engines?: Readonly<Record<string, number | null>> | null;
  model_groups?: Readonly<Record<string, Readonly<Record<string, number | null>> | null>> | null;
  max_queue?: number | null;
  queue_timeout_sec?: number | null;
}

export interface ConcurrencyGroupUsage {
  limit?: number | null;
  active?: number | null;
  queued?: number | null;
}

export interface ConcurrencyUsage {
  limit?: number | null;
  active?: number | null;
  queued?: number | null;
  groups?: Readonly<Record<string, ConcurrencyGroupUsage | null>> | null;
}

export interface QueuedLaunch {
  session_id: string;
  title?: string | null;
  profile_name?: string | null;
  engine?: string | null;
  group?: string | null;
  queued_at?: number | null;
  position?: number | null;
  ahead?: number | null;
  status?: string | null;
}

export interface ConcurrencyDocument {
  config?: ConcurrencyConfig | null;
  usage?: Readonly<Record<string, ConcurrencyUsage | null>> | null;
  queue_depth?: number | null;
  queued?: readonly QueuedLaunch[] | null;
}

export interface GlobalConcurrencyUpdate {
  /** `null` = 不限（the Hub stores no `default` key). */
  default: number | null;
  max_queue: number;
}

export interface EngineConcurrencyUpdate {
  /** `null` = 跟随全局上限. */
  max_concurrency: number | null;
  /** Whole-set replacement for this engine's groups; a group left out is cleared. */
  model_group_limits: Record<string, number>;
}

export interface NumericParse {
  value: number | null;
  error: string | null;
}

/** `1..64`, or an empty input for 不限. */
export function parseLimitInput(raw: string): NumericParse {
  const text = String(raw ?? '').trim();
  if (!text) return { value: null, error: null };
  if (!/^\d+$/.test(text)) return { value: null, error: `请填写 1–${CONCURRENCY_MAX} 的整数，或留空表示不限` };
  const value = Number(text);
  if (value < 1 || value > CONCURRENCY_MAX) {
    return { value: null, error: `上限必须在 1–${CONCURRENCY_MAX} 之间，或留空表示不限` };
  }
  return { value, error: null };
}

/** `0..1000`; empty is not a valid queue depth (0 means "no queueing"). */
export function parseQueueInput(raw: string): NumericParse {
  const text = String(raw ?? '').trim();
  if (!text) return { value: null, error: `请填写 0–${MAX_QUEUE} 的整数（0 = 不排队）` };
  if (!/^\d+$/.test(text)) return { value: null, error: `请填写 0–${MAX_QUEUE} 的整数（0 = 不排队）` };
  const value = Number(text);
  if (value > MAX_QUEUE) return { value: null, error: `排队上限最大 ${MAX_QUEUE}` };
  return { value, error: null };
}

export function formatLimit(limit: number | null | undefined): string {
  return typeof limit === 'number' && limit > 0 ? String(limit) : '';
}

/** How full one limit is: `100%` at the cap, `null` when unlimited. */
export function usagePercent(active: number, limit: number | null | undefined): number | null {
  if (typeof limit !== 'number' || limit <= 0) return null;
  const ratio = (Math.max(0, active) / limit) * 100;
  return Math.max(0, Math.min(100, Math.round(ratio)));
}

export type UsageTone = 'ok' | 'warn' | 'full' | 'unlimited';

export function usageTone(active: number, limit: number | null | undefined): UsageTone {
  if (typeof limit !== 'number' || limit <= 0) return 'unlimited';
  if (active >= limit) return 'full';
  if (active / limit >= 0.8) return 'warn';
  return 'ok';
}

export function formatWaitAge(queuedAt: number | null | undefined, nowMs: number): string {
  if (!queuedAt) return '—';
  const seconds = Math.max(0, Math.round(nowMs / 1000 - queuedAt));
  if (seconds < 60) return `${seconds} 秒`;
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes} 分钟`;
  const hours = Math.floor(minutes / 60);
  return minutes % 60 ? `${hours} 小时 ${minutes % 60} 分` : `${hours} 小时`;
}

// ------------------------------------------------------------------------------ routing

export interface RoutingPreset {
  id: string;
  name: string;
  description: string;
  instructions: string;
  version: number;
}

export interface RoutePolicyConfig {
  projects: Record<string, string>;
  fallbacks: Record<string, string>;
  fallback_minutes: number;
}

export interface PresetState {
  effective?: { id: string; name: string; source: string; revision: number };
  policy?: RoutePolicyConfig;
  temporary?: { id: string; until: number } | null;
  failovers?: Record<string, { id: string; until: number }>;
  items: RoutingPreset[];
  active: string;
  previous: string | null;
  version: number;
  revision: number;
}

export type PresetAction =
  | { op: 'policy'; version: number; policy: RoutePolicyConfig }
  | { op: 'temporary'; version: number; id: string; minutes: number }
  | { op: 'restore'; version: number; id: string }
  | { op: 'save'; id: string; name: string; description: string; expected: number;
      activate: boolean; revision: number; expected_timeout: number }
  | { op: 'delete'; id: string; version: number }
  | { op: 'order'; ids: string[]; version: number }
  | { op: 'activate'; id: string; version: number };

export interface RoutingGuideState {
  presets?: PresetState;
  global_routing_instructions: string;
  subagent_idle_timeout_minutes: number;
  routing_guide_markdown: string;
}

export type RoutingGuideUpdate = {
  preset_action?: Extract<PresetAction, { op: 'save' }>;
  global_routing_instructions: string;
  subagent_idle_timeout_minutes: number;
} | { preset_action: Exclude<PresetAction, { op: 'save' }> };

/** `0` is legal and means "never close an idle sub-agent". */
export function parseTimeoutInput(raw: string): NumericParse {
  const text = String(raw ?? '').trim();
  if (!text) return { value: null, error: '请填写不小于 0 的整数（0 = 不自动关闭）' };
  if (!/^\d+$/.test(text)) return { value: null, error: '请填写不小于 0 的整数（0 = 不自动关闭）' };
  const value = Number(text);
  if (value > 100_000) return { value: null, error: '这个值太大了：上限 100000 分钟' };
  return { value, error: null };
}

// ----------------------------------------------------------------------------- reviewer

export type ReviewerGateMode = 'legacy' | 'shadow' | 'layered';

/** Gate fields the settings page never edits — carried through untouched on every PUT. */
export interface ReviewerGateFields {
  gate_mode: ReviewerGateMode;
  require_parent_principle: boolean;
  max_low_risk_auto_per_session: number;
}

export interface ReviewerConfig extends ReviewerGateFields {
  enabled: boolean;
  /** The profile whose model reviews; empty while none is chosen. */
  agent: string;
  engines: Readonly<Record<string, boolean>>;
  review_timeout_sec: number;
  queue_wait_sec: number;
  max_inflight_total: number;
  max_auto_approvals_per_session: number;
  min_confidence: number;
}

export interface ReviewerEngineMeta {
  engine: string;
  supported: boolean;
  enabled?: boolean;
  reason?: string | null;
}

/** The external review backend's masked summary; the key itself never leaves the trusted file. */
export interface ReviewerBackend {
  configured: boolean;
  enabled: boolean;
  protocol: string | null;
  base_url: string | null;
  model: string | null;
  reasoning_effort: string | null;
  timeout_sec: number | null;
  max_concurrency: number | null;
  api_key_configured: boolean;
}

/** `POST /api/approval-reviewer/probe` — a live round trip to the configured reviewer. */
export interface ReviewerProbeResult {
  ok: boolean;
  latency_ms: number | null;
  mode: string | null;
  protocol: string | null;
  model: string | null;
  error_code: string | null;
  detail: string | null;
}

export interface ReviewerPayload {
  config: ReviewerConfig;
  /** The external API reviewer when one is configured; `null` keeps the local Agent only. */
  backend?: ReviewerBackend | null;
  engines_meta: readonly ReviewerEngineMeta[];
  /** The profiles that can review. */
  agents: ReadonlyArray<{ id: string; name: string; model: string | null }>;
}

export interface ReviewerDraft {
  enabled: boolean;
  agent: string;
  engines: Record<string, boolean>;
  reviewTimeoutSec: string;
  queueWaitSec: string;
  maxInflightTotal: string;
  maxAutoApprovalsPerSession: string;
  minConfidence: string;
  gateMode: ReviewerGateMode;
  requireParentPrinciple: boolean;
  maxLowRiskAutoPerSession: number;
}

export type ReviewerConfigUpdate = Omit<ReviewerConfig, keyof ReviewerGateFields>;

export interface ReviewerFieldErrors {
  agent?: string;
  reviewTimeoutSec?: string;
  queueWaitSec?: string;
  maxInflightTotal?: string;
  maxAutoApprovalsPerSession?: string;
  minConfidence?: string;
}

export interface ReviewerValidation {
  errors: ReviewerFieldErrors;
  formError: string | null;
  payload: ReviewerConfigUpdate | null;
}

export function reviewerDraftFromPayload(payload: ReviewerPayload): ReviewerDraft {
  const { config } = payload;
  return {
    enabled: config.enabled === true,
    agent: config.agent,
    engines: { ...(config.engines ?? {}) },
    reviewTimeoutSec: String(config.review_timeout_sec ?? 45),
    queueWaitSec: String(config.queue_wait_sec ?? 20),
    maxInflightTotal: String(config.max_inflight_total ?? 4),
    maxAutoApprovalsPerSession: String(config.max_auto_approvals_per_session ?? 30),
    minConfidence: String(config.min_confidence ?? 0.8),
    gateMode: config.gate_mode ?? 'legacy',
    requireParentPrinciple: config.require_parent_principle === true,
    maxLowRiskAutoPerSession: Number(config.max_low_risk_auto_per_session ?? 0),
  };
}

export function canonicalReviewerDraft(draft: ReviewerDraft): string {
  return JSON.stringify({
    enabled: draft.enabled,
    agent: draft.agent,
    engines: Object.fromEntries(Object.entries(draft.engines).sort(([a], [b]) => a.localeCompare(b))),
    review_timeout_sec: draft.reviewTimeoutSec.trim(),
    queue_wait_sec: draft.queueWaitSec.trim(),
    max_inflight_total: draft.maxInflightTotal.trim(),
    max_auto_approvals_per_session: draft.maxAutoApprovalsPerSession.trim(),
    min_confidence: draft.minConfidence.trim(),
  });
}

function numberInRange(
  raw: string,
  low: number,
  high: number,
  message: string,
): { value: number | null; error: string | null } {
  const text = String(raw ?? '').trim();
  if (!text) return { value: null, error: message };
  const value = Number(text);
  if (!Number.isFinite(value) || value < low || value > high) return { value: null, error: message };
  return { value, error: null };
}

export function validateReviewerDraft(draft: ReviewerDraft): ReviewerValidation {
  const errors: ReviewerFieldErrors = {};
  if (draft.enabled && !draft.agent) errors.agent = '启用审批代理时必须选择评审用的 Profile';

  const timeout = numberInRange(draft.reviewTimeoutSec, 0.01, 300, '单次超时必须在 0.01–300 秒之间');
  if (timeout.error) errors.reviewTimeoutSec = timeout.error;
  const queue = numberInRange(draft.queueWaitSec, 0.01, 300, '排队等待必须在 0.01–300 秒之间');
  if (queue.error) errors.queueWaitSec = queue.error;
  const inflight = numberInRange(draft.maxInflightTotal, 1, 32, '全局并发必须是 1–32 的整数');
  if (inflight.error) errors.maxInflightTotal = inflight.error;
  else if (!Number.isInteger(inflight.value)) errors.maxInflightTotal = '全局并发必须是 1–32 的整数';
  const cap = numberInRange(draft.maxAutoApprovalsPerSession, 0, 1000, '单会话上限必须是 0–1000 的整数');
  if (cap.error) errors.maxAutoApprovalsPerSession = cap.error;
  else if (!Number.isInteger(cap.value)) errors.maxAutoApprovalsPerSession = '单会话上限必须是 0–1000 的整数';
  const confidence = numberInRange(draft.minConfidence, 0, 1, '最低置信度必须在 0–1 之间');
  if (confidence.error) errors.minConfidence = confidence.error;

  const firstError = Object.values(errors).find(Boolean) ?? null;
  const payload: ReviewerConfigUpdate | null = firstError === null && timeout.value !== null
    && queue.value !== null && inflight.value !== null && cap.value !== null && confidence.value !== null
    ? {
      enabled: draft.enabled,
      agent: draft.agent,
      engines: { ...draft.engines },
      review_timeout_sec: timeout.value,
      queue_wait_sec: queue.value,
      max_inflight_total: inflight.value,
      max_auto_approvals_per_session: cap.value,
      min_confidence: confidence.value,
    }
    : null;

  return { errors, formError: firstError, payload };
}

// ----------------------------------------------------------------------------- routing critic

/** `GET /api/routing-critic`. Only the switch can change here; the rest lives in the trusted file. */
export interface RoutingCriticPayload {
  configured: boolean;
  enabled: boolean;
  protocol?: 'chat_completions' | 'responses';
  model?: string;
  reasoning_effort?: string | null;
  timeout_sec?: number;
  max_concurrency?: number;
  max_input_chars?: number;
  max_output_tokens?: number;
  has_key?: boolean;
}

/** A 0–1 ratio as a percentage with one decimal, or `—` when the Hub gave none. */
export function formatRatio(value: number | null | undefined): string {
  if (typeof value !== 'number' || !Number.isFinite(value)) return '—';
  return `${(value * 100).toFixed(1)}%`;
}

/** Epoch seconds as local `MM-DD HH:MM`, or `—`. */
export function formatAuditTime(epochSec: number | null | undefined): string {
  if (typeof epochSec !== 'number' || !Number.isFinite(epochSec) || epochSec <= 0) return '—';
  const at = new Date(epochSec * 1000);
  const two = (n: number): string => String(n).padStart(2, '0');
  return `${two(at.getMonth() + 1)}-${two(at.getDate())} ${two(at.getHours())}:${two(at.getMinutes())}`;
}

export interface RoutingCriticTestResult {
  ok: boolean;
  reason_code?: string;
}

/** `GET /api/routing-critic/recent` — the audit log of the recent verdicts. */
export interface RoutingCriticRecentSummary {
  total: number;
  pass: number;
  warning: number;
  high_risk: number;
  overridden: number;
  error: number;
  block_rate: number;
  override_rate: number;
}

export interface RoutingCriticRecentItem {
  review_id: string;
  session_id: string | null;
  turn_id: string | null;
  created_at: number | null;
  verdict: string;
  agent_type: string | null;
  model: string | null;
  thinking_level: string | null;
  overridden: boolean;
  override_reason: string | null;
  summary: string | null;
  reasons: readonly string[];
  latency_ms: number | null;
  error_code: string | null;
}

export interface RoutingCriticRecent {
  v: number;
  window_hours: number;
  limit: number;
  total: number;
  summary: RoutingCriticRecentSummary;
  items: readonly RoutingCriticRecentItem[];
}

/** Normalizes that payload; anything a Hub omits reads as an empty figure. */
export function normalizeRoutingCriticRecent(raw: unknown): RoutingCriticRecent {
  const data = raw && typeof raw === 'object' ? raw as Record<string, unknown> : {};
  const summary = data.summary && typeof data.summary === 'object' ? data.summary as Record<string, unknown> : {};
  const count = (value: unknown): number => (typeof value === 'number' && Number.isFinite(value) ? value : 0);
  const text = (value: unknown): string | null => (typeof value === 'string' && value ? value : null);
  const items = Array.isArray(data.items) ? data.items.map((rawItem): RoutingCriticRecentItem => {
    const item = rawItem && typeof rawItem === 'object' ? rawItem as Record<string, unknown> : {};
    return {
      review_id: String(item.review_id ?? ''),
      session_id: text(item.session_id),
      turn_id: text(item.turn_id),
      created_at: typeof item.created_at === 'number' ? item.created_at : null,
      verdict: String(item.verdict ?? '').toUpperCase(),
      agent_type: text(item.agent_type),
      model: text(item.model),
      thinking_level: text(item.thinking_level),
      overridden: item.overridden === true,
      override_reason: text(item.override_reason),
      summary: text(item.summary),
      reasons: Array.isArray(item.reasons) ? item.reasons.map((reason) => String(reason)).filter(Boolean) : [],
      latency_ms: typeof item.latency_ms === 'number' ? item.latency_ms : null,
      error_code: text(item.error_code),
    };
  }) : [];
  return {
    v: count(data.v) || 1,
    window_hours: count(data.window_hours) || 168,
    limit: count(data.limit) || 50,
    total: count(data.total),
    summary: {
      total: count(summary.total),
      pass: count(summary.pass),
      warning: count(summary.warning),
      high_risk: count(summary.high_risk),
      overridden: count(summary.overridden),
      error: count(summary.error),
      block_rate: count(summary.block_rate),
      override_rate: count(summary.override_rate),
    },
    items,
  };
}

// ------------------------------------------------------------------------------- update

export type AppMode = 'portable' | 'installed';

export interface UpdatePreferences {
  auto_update: boolean;
  auto_download: boolean;
  auto_apply_on_restart: boolean;
}

export interface UpdatePreferencesBlock {
  effective: UpdatePreferences;
  saved: UpdatePreferences;
  requires_restart: boolean;
}

export type DesktopAppAction = 'open_logs' | 'save_update_preferences' | 'account_login';

export interface DesktopAppReceipt {
  request_id: string;
  action: DesktopAppAction;
  phase: 'completed' | 'rejected' | 'failed';
  at: string;
  error_code?: string | null;
}

export interface DesktopAppInfo {
  schema_version: number;
  bridge_id: string;
  mode: AppMode;
  shell_version: string;
  can_open_logs: boolean;
  /** `true` only when the desktop app can open an engine login window itself. */
  can_login_accounts?: boolean;
  update_preferences: UpdatePreferencesBlock;
  receipts: readonly DesktopAppReceipt[];
}

/** `DesktopUpdateStatus` plus the desktop-app block the app bridge appends to `GET /status`. */
export interface SettingsUpdateStatus extends DesktopUpdateStatus {
  desktop_app?: DesktopAppInfo | null;
}

export interface UpdateSnapshot {
  status: SettingsUpdateStatus | null;
  descriptor: UpdateButtonDescriptor | null;
  /** Whether anything answered yet: only then does a missing status mean "not in the desktop app". */
  answered: boolean;
}

export interface UpdateActionResult {
  ok: boolean;
  requestId?: string;
  message?: string;
}

export interface UpdateRequestAck {
  request_id: string;
}

export const UPDATE_PREFERENCE_LABELS: ReadonlyArray<{
  key: keyof UpdatePreferences;
  label: string;
  help: string;
}> = [
  { key: 'auto_update', label: '自动检查更新', help: '有网时定期向更新源查询新版本，不下载。' },
  { key: 'auto_download', label: '自动下载更新', help: '发现新版本后后台下载并校验，安装仍由你决定。' },
  { key: 'auto_apply_on_restart', label: '重启时自动安装', help: '下次启动桌面应用时直接装好已下载的版本。' },
];

export function appModeLabel(app: DesktopAppInfo): string {
  return app.mode === 'portable' ? '便携版' : '安装版';
}

const APP_ERROR_TEXT: Readonly<Record<string, string>> = {
  invalid_updater_config: '更新设置文件格式不正确',
  read_updater_config_failed: '无法读取更新设置文件',
  create_logs_failed: '无法创建日志目录',
  open_logs_failed: '无法打开日志目录',
};

/** Why the desktop app did not do what it was asked. A code without a sentence is shown as it is. */
export function appErrorText(code: string | null | undefined): string {
  return code ? (Object.hasOwn(APP_ERROR_TEXT, code) ? APP_ERROR_TEXT[code]! : code) : '';
}

export function preferencesRequireRestart(block: UpdatePreferencesBlock | null | undefined): boolean {
  if (!block) return false;
  return block.requires_restart === true
    || UPDATE_PREFERENCE_LABELS.some(({ key }) => block.saved[key] !== block.effective[key]);
}

/** Newest receipts first; the page only ever shows the last few. */
export function sortedReceipts(app: DesktopAppInfo | null | undefined): DesktopAppReceipt[] {
  const receipts = app?.receipts ? [...app.receipts] : [];
  return receipts.sort((a, b) => String(b.at).localeCompare(String(a.at)));
}

// ---------------------------------------------------------------------------------- mcp

export type McpConnectionState = 'connected' | 'connecting' | 'disconnected';

export interface McpBridge {
  readonly state: McpConnectionState;
  readonly endpointUrl: string;
  /** The topbar owns the socket; this only asks it to try again. */
  retry(): void;
}

export interface McpClientTab {
  id: 'codex' | 'claude' | 'cursor' | 'json';
  label: string;
  /** Where the snippet is pasted. */
  where: string;
}

export const MCP_CLIENTS: readonly McpClientTab[] = [
  { id: 'codex', label: 'Codex', where: '粘贴到 ~/.codex/config.toml，再从设好变量的终端启动 Codex。' },
  { id: 'claude', label: 'Claude', where: '粘贴到项目根的 .mcp.json，再从设好变量的终端启动 Claude。' },
  { id: 'cursor', label: 'Cursor', where: '粘贴到 ~/.cursor/mcp.json，再从设好变量的终端启动 Cursor。' },
  { id: 'json', label: '通用 JSON', where: '任何支持 Streamable HTTP 的宿主：把这段 JSON 加进它的 mcpServers。占位内容优先换成宿主自己的环境变量写法，不要提交到仓库。' },
];

function tomlString(value: string): string {
  return `"${value.replace(/\\/g, '\\\\').replace(/"/g, '\\"')}"`;
}

/** The four paste-ready snippets, all generated from the one endpoint the topbar shows. */
export function mcpSnippet(tab: McpClientTab['id'], endpointUrl: string): string {
  const url = String(endpointUrl ?? '').trim();
  if (tab === 'codex') {
    return ['[mcp_servers.agent-hub]', `url = ${tomlString(url)}`, 'bearer_token_env_var = "HUB_TOKEN"', 'startup_timeout_sec = 30'].join('\n');
  }
  const headers = { Authorization: `Bearer ${tab === 'cursor' ? '${env:HUB_TOKEN}' : tab === 'claude' ? '${HUB_TOKEN}' : '<访问凭据>'}` };
  const server = tab === 'cursor'
    ? { url, headers }
    : { type: tab === 'claude' ? 'http' : 'streamable-http', url, headers };
  return JSON.stringify({ mcpServers: { 'agent-hub': server } }, null, 2);
}

/** Both names are the ones `hub guide` uses. The prompt keeps the token out of the shell history. */
export function hubEnvSnippet(endpointUrl: string): string {
  return [`$env:HUB_API_URL = "${endpointUrl.replace(/\/mcp$/, '')}"`, '$env:HUB_TOKEN = Read-Host "Hub 访问凭据" -MaskInput'].join('\n');
}

export const MCP_CALL_SAMPLE = `spawn_subagent(
  command_id="review-module-1",
  agent_type="omp",
  task="分析并重构模块",
  leaf_worker=True,
  approval_mode="ask"
)`;

/** The tools of the v1 Hub (`catalog` in `api.rs`), in its order. */
export const MCP_TOOLS: ReadonlyArray<{ name: string; description: string }> = [
  { name: 'list_agent_profiles', description: '列出可用的 Profile，以及模型、能力和占用。' },
  { name: 'list_subagents', description: '列出自己的会话，未结束的在前。' },
  { name: 'spawn_subagent', description: '按 Profile 启动一个会话，引擎满时排队。同一 command_id 只用于重试同样的内容。' },
  { name: 'spawn_subagents', description: '一次启动最多 32 个会话，共用一个等待句柄。' },
  { name: 'create_wait_group', description: '把多个等待句柄合成一个。' },
  { name: 'wait_for_hub', description: '等待一个句柄，直到有审批、完成或失败。' },
  { name: 'respond_to_subagent', description: '答复一个待处理请求。拒绝时必须写明原因。' },
  { name: 'respond_to_subagents', description: '一次答复最多 50 个请求，逐项返回结果。' },
  { name: 'configure_approvals', description: '修改一个会话的规则、放行前缀和审批代理，或撤销原则。' },
  { name: 'send_to_subagent', description: '给会话发下一条消息，在当前轮次之后执行。' },
  { name: 'resume_subagent', description: '继续一个会话，关闭之后也可以。' },
  { name: 'interrupt_subagent', description: '停止当前轮次，保留会话。' },
  { name: 'cancel_queue', description: '取消还没开始的启动或消息。' },
  { name: 'read_subagent_screen', description: '读取终端画面。' },
  { name: 'get_subagent_final_response', description: '读取最终回复，会话关闭后仍可查。' },
  { name: 'collect_and_terminate', description: '收取已结束会话的结果并关闭它。' },
  { name: 'terminate_subagent', description: '终止并归档一个会话。' },
];

export const MCP_STATE_LABELS: Readonly<Record<McpConnectionState, string>> = {
  connected: '已连接',
  connecting: '连接中',
  disconnected: '未连接',
};

// -------------------------------------------------------------------------------- ports

/** What this Hub cannot do on one page. `blocked`: nothing on it works, so only the note is shown. */
export interface SettingsLimit { note: string; blocked?: boolean }

export interface SettingsSnapshot {
  profiles: Record<string, ProfileRecipe>;
  /** Whether the Hub can make and delete profiles. */
  canDeriveProfiles: boolean;
  /** Whether the owner may edit every field of a profile here (v2 owner accounts). */
  canEditProfiles?: boolean;
  engines: Record<string, EngineInfo>;
  concurrency: ConcurrencyDocument;
  routing: RoutingGuideState;
  /** `null`: this Hub has no routing review. */
  routingCritic: RoutingCriticPayload | null;
  reviewer: ReviewerPayload;
  defaultCwd: string | null;
  hubPort: number | null;
}

/** A Hub without the approval reviewer leaves it out; its page is then `blocked`. */
export type LoadedSettings = Omit<SettingsSnapshot, 'reviewer'> & {
  reviewer?: ReviewerPayload | null;
};

/** `GET /api/profiles` — the one payload every data page starts from. */
export interface ProfilesPayload {
  presets?: PresetState;
  profiles?: Record<string, ProfileRecipe> | null;
  can_derive_profiles?: boolean;
  /** True when this Hub lets the console create and edit Profiles in place. */
  can_edit_profiles?: boolean;
  engines_catalog?: Record<string, EngineInfo> | null;
  global_routing_instructions?: string | null;
  subagent_idle_timeout_minutes?: number | null;
  routing_guide_markdown?: string | null;
  default_cwd?: string | null;
  hub_port?: number | null;
  concurrency?: ConcurrencyDocument | null;
}

export type AccountEngine = 'agy' | 'codex';
export interface EngineAccount {
  id: string;
  engine: AccountEngine;
  name: string;
  status: 'new' | 'ready' | 'disabled' | 'missing' | 'undeclared' | 'unsafe';
  /** The Hub made its folder, so its command line can log it in. */
  managed?: boolean;
}
/**
 * How a model spreads new sessions over the engine's account pool: `round_robin` takes members in
 * pool order; `weighted_random` draws in proportion to member weights (weight 0 sits that draw out);
 * `usage_balanced` takes the member with the least recent usage, and falls back to `round_robin`
 * while any member's reading is missing or stale. Every policy skips a member that is cooling down.
 */
export type AccountRoutingPolicy = 'round_robin' | 'weighted_random' | 'usage_balanced';
/** The pool member that stands for the system login; it joins a pool only when the user adds it. */
export const DEFAULT_POOL_MEMBER = 'default';
/** A pool member's weight when none was set, and the largest one the Hub accepts. */
export const DEFAULT_ACCOUNT_WEIGHT = 1;
export const MAX_ACCOUNT_WEIGHT = 100;
/**
 * One pool member's load and recent usage. Times are epoch seconds. A reading that the Hub has no
 * evidence for is absent or `null`, never 0.
 */
export interface AccountUsageSummary {
  /** Sessions running, starting or queued on this member now. */
  inflight: number;
  /** Set while a used-up quota keeps every pool policy away from this member. */
  cooldown_until: number | null;
  /** Tokens counted in the last 5 hours. */
  window_tokens?: number;
  observed_at?: number | null;
  /** Codex 5-hour (primary) and weekly (secondary) rate-limit windows. */
  primary_used_pct?: number | null;
  primary_resets_at?: number | null;
  secondary_used_pct?: number | null;
  secondary_resets_at?: number | null;
  /** Whether `usage_balanced` may trust this reading; otherwise it falls back to round robin. */
  fresh?: boolean;
}
/** What the Hub sends. An older Hub (or fixture) has no pools, policies or weights: read them as empty. */
export interface AccountState {
  accounts: EngineAccount[];
  /** Whether logins can be added and cooldowns cleared here. */
  manageable?: boolean;
  bindings: Record<AccountEngine, Record<string, string>>;
  /** Ordered pool members per engine: account ids and `DEFAULT_POOL_MEMBER`. */
  pools?: Record<AccountEngine, string[]>;
  /** Models that use the pool. A fixed binding of the same model wins over its policy. */
  policies?: Record<AccountEngine, Record<string, AccountRoutingPolicy>>;
  /** Integer weight 0..100 of every current pool member, for `weighted_random`. Unset reads as 1. */
  weights?: Record<AccountEngine, Record<string, number>>;
  /** Usage per pool-capable member (`DEFAULT_POOL_MEMBER` and every account of the engine). */
  usage?: Record<AccountEngine, Record<string, AccountUsageSummary>>;
}
/** The state the pages read: every engine present in bindings, pools, policies, weights and usage. */
export type LoadedAccountState = Required<AccountState>;
export interface AccountRequest {
  action:
    | 'add' | 'rename' | 'bind' | 'disable' | 'enable' | 'pool' | 'policy' | 'weight'
    | 'clear_cooldown' | 'delete';
  engine: AccountEngine;
  account?: string;
  name?: string;
  model?: string;
  /** `pool`: the complete ordered member list. */
  members?: string[];
  /** `policy`: `''` returns the model to the system default. */
  policy?: '' | AccountRoutingPolicy;
  /**
   * `weight`: the pool member (`DEFAULT_POOL_MEMBER` or an account id) whose weight changes;
   * `clear_cooldown`: the member whose cooldown ends now.
   */
  member?: string;
  /** `weight`: an integer 0..`MAX_ACCOUNT_WEIGHT`. */
  weight?: number;
}

/** The request that sets one pool member's weight; it carries no other key, as the Hub requires. */
export function weightRequest(engine: AccountEngine, member: string, weight: number): AccountRequest {
  return { engine, action: 'weight', member, weight };
}

/** The request that ends one pool member's cooldown; it carries no other key, as the Hub requires. */
export function clearCooldownRequest(engine: AccountEngine, member: string): AccountRequest {
  return { engine, action: 'clear_cooldown', member };
}

/**
 * The seam Slice 3C-Wire plugs the live Hub into.
 *
 * Every method maps to exactly one Hub call, so the wrapper is mechanical:
 * `saveProfile` → `POST /api/profiles`, `setEngineEnabled` → `POST /api/engines/{engine}/toggle`,
 * `saveGlobalConcurrency` → `PATCH /api/concurrency`, … Ports reject with an `Error` whose `message`
 * is what the page shows inline; a 409 from `saveProfile` must reach the page as a profile-id error.
 */
export interface SettingsPorts extends Partial<DispatchApi> {
  limits?: Partial<Record<SettingsPageId, SettingsLimit>>;
  accounts?(op?: AccountRequest): Promise<AccountState>;
  /** `GET /api/profiles` (+ concurrency document). */
  load(): Promise<LoadedSettings>;
  /** `GET /api/profiles?refresh=true`. */
  rescanEngines(): Promise<LoadedSettings>;

  saveProfile(payload: ProfileSavePayload, options?: ProfileSaveOptions): Promise<ProfileRecipe>;
  deleteProfile(id: string): Promise<void>;
  /** The shell's undo toast after a delete, offered while the deleted id still counts as retired. */
  onUndoDeleteProfile?(payload: { recipe: ProfileRecipe; name: string }): void;

  setEngineEnabled(engine: string, enabled: boolean): Promise<void>;
  setModelEnabled(engine: string, model: string, enabled: boolean): Promise<void>;
  setModelsEnabled(engine: string, models: readonly string[], enabled: boolean): Promise<void>;
  setModelGroupEnabled(engine: string, group: string, enabled: boolean): Promise<void>;
  /**
   * `POST /api/engines/{engine}/models/toggle`. A note-only write passes no `enabled` (the Hub then
   * keeps the model's current state instead of re-enabling it).
   */
  setModelNote(engine: string, model: string, note: string, enabled?: boolean): Promise<void>;

  saveGlobalConcurrency(payload: GlobalConcurrencyUpdate): Promise<void>;
  saveEngineConcurrency(engine: string, payload: EngineConcurrencyUpdate): Promise<void>;

  saveRoutingGuide(payload: RoutingGuideUpdate): Promise<void>;

  saveRoutingCriticConfig(payload: { enabled: boolean }): Promise<RoutingCriticPayload | null>;
  testRoutingCriticConfig(): Promise<RoutingCriticTestResult>;
  /** `GET /api/routing-critic/recent` — the audit log of the last week. */
  loadRoutingCriticRecent?(query?: { limit?: number; windowHours?: number }): Promise<RoutingCriticRecent>;
  saveReviewerConfig(payload: ReviewerConfigUpdate): Promise<ReviewerPayload>;
  /** `POST /api/approval-reviewer/probe` — a live round trip to the configured reviewer. */
  testReviewerConfig?(): Promise<ReviewerProbeResult>;
  /** Asks the desktop app to open the engine's own login window for a managed account. */
  loginAccount?(accountId: string): Promise<{ requestId: string }>;

  /** `GET /api/hub/desktop-update/status`, now. */
  readUpdate(): Promise<UpdateSnapshot>;
  /** Every later answer to the page's one update poll. Returns the unsubscribe function. */
  watchUpdate(listener: (update: UpdateSnapshot) => void): () => void;
  runUpdateAction(action: UpdateActionName, control: UpdateControl | null): Promise<UpdateActionResult>;
  saveUpdatePreferences(preferences: UpdatePreferences): Promise<UpdateRequestAck>;
  openLogDir(): Promise<UpdateActionResult>;

  setThemePreference(preference: ThemePreference): Promise<void>;
  readTheme(): { preference: ThemePreference; resolved: ResolvedTheme };

  mcp: McpBridge;
}

// ------------------------------------------------------------------------- page bridge

export type SettingsSaveHandler = () => Promise<boolean>;

/**
 * What the shell hands each page. The pages own their drafts; the shell owns the shared chrome
 * (dirty dot, guard, Ctrl+S, foot error). Keeping that split here means no page imports the shell and
 * the module graph stays acyclic.
 */
export interface SettingsPageBridge {
  /** Bumps after every successful `load()` — a page reseeds its draft from fresh `data` then. */
  readonly revision: number;
  /** Bumps when the person chose 放弃并关闭: pages drop their drafts instead of keeping them. */
  readonly discardSignal: number;
  registerSave(handler: SettingsSaveHandler | null): void;
  registerRevert(revert: (() => void) | null): void;
  setDirty(dirty: boolean): void;
  /** Polite announcement in the workbench head (`aria-live`). */
  announce(message: string): void;
  /** Page-level failure banner, rendered above the page's sticky foot. */
  fail(message: string): void;
  clearError(): void;
  refresh(): Promise<void>;
}

export interface SettingsPageProps<T> {
  data: T;
  loading: boolean;
  error: string | null;
  onRetry(): void;
  active: boolean;
  /** `#engine-omp`-style deep link target, or `null`. */
  anchor: string | null;
  ports: SettingsPorts;
  bridge: SettingsPageBridge;
}

// ------------------------------------------------------------------------------ helpers

/** `profile-<id>` / `engine-<id>` ids, used by deep links without a second registry. */
export function anchorId(prefix: 'profile' | 'engine' | 'model', id: string): string {
  return `${prefix}-${String(id).replace(/[^A-Za-z0-9_.-]+/g, '-')}`;
}

export function normalizeProfiles(recipes: unknown): Record<string, ProfileRecipe> {
  const out: Record<string, ProfileRecipe> = {};
  if (!recipes || typeof recipes !== 'object') return out;
  for (const [id, raw] of Object.entries(recipes as Record<string, unknown>)) {
    if (!raw || typeof raw !== 'object') continue;
    const entry = raw as Record<string, unknown>;
    out[id] = { ...(entry as ProfileRecipe), id, engine: String(entry.engine ?? '') };
  }
  return out;
}

/** Sort profiles the way the master column shows them: enabled first, then by name, then by id. */
export function sortProfileEntries(
  recipes: Readonly<Record<string, ProfileRecipe>>,
): Array<[string, ProfileRecipe]> {
  return Object.entries(recipes).sort(([idA, a], [idB, b]) => {
    const disabledA = a.enabled === false ? 1 : 0;
    const disabledB = b.enabled === false ? 1 : 0;
    if (disabledA !== disabledB) return disabledA - disabledB;
    const nameA = String(a.name || idA);
    const nameB = String(b.name || idB);
    return nameA.localeCompare(nameB, 'zh-CN') || idA.localeCompare(idB);
  });
}
