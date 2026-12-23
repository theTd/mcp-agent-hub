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
/** Which engine accordions are open, keyed by engine id. */
export const SETTINGS_ENGINE_OPEN_KEY = 'subAgentHub.settings.engines.open.v1';

export function isSettingsPageId(value: unknown): value is SettingsPageId {
  return SETTINGS_PAGES.some((page) => page.id === value);
}

export function settingsPageMeta(id: SettingsPageId): SettingsPageMeta {
  return SETTINGS_PAGES.find((page) => page.id === id) ?? SETTINGS_PAGES[0];
}

export function settingsPageLabel(id: SettingsPageId): string {
  return settingsPageMeta(id).label;
}

// ------------------------------------------------------------------------------- engines

/** Console order, most-used first; an unknown engine sorts last but is always listed. */
export const ENGINE_ORDER: readonly string[] = ['omp', 'kimi', 'agy', 'codex', 'claude', 'qoder', 'doubao', 'pwsh'];

/** Launch command a brand-new profile of an engine starts with when discovery knows no binary. */
export const FALLBACK_COMMANDS: Readonly<Record<string, string>> = {
  omp: 'omp.exe',
  kimi: 'kimi.exe',
  agy: 'agy.exe',
  codex: 'codex.cmd',
  claude: 'claude.exe',
  doubao: 'doubao.exe',
  pwsh: 'pwsh.exe',
};

/** Engines whose launch the Hub injects approval flags into; `bypass_approvals` is inert elsewhere. */
export const APPROVAL_ENGINES: readonly string[] = ['omp', 'kimi', 'codex', 'claude', 'agy', 'doubao'];

export const BYPASS_HELP =
  '打开后递归删除、强推、发布等高风险操作会直接执行，不再交给主 Agent 审批；'
  + '已归档会话恢复时也按此开关的当前值启动。';

export const KIND_ONLY_TUI_HELP = '会话形式目前只支持 tui：Hub 的终端复用、审批与消息注入都建立在 TUI 之上。';

export interface EngineModel {
  id: string;
  label?: string | null;
  /** `false` = switched off in the engine catalog; the option stays visible but cannot be picked. */
  enabled?: boolean;
  group?: string | null;
  note?: string | null;
  thinking_levels?: readonly string[] | null;
  default_thinking_level?: string | null;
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
      label: model.label ?? null,
      enabled: model.enabled !== false,
      group: model.group ?? null,
      note: model.note ?? null,
      thinking_levels: model.thinking_levels ?? null,
      default_thinking_level: model.default_thinking_level ?? null,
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

export function engineEnabledCount(models: readonly EngineModel[]): number {
  return models.filter((model) => model.enabled !== false).length;
}

/**
 * The groups that own a real concurrency cap. The switchless "其他模型" bucket carries the empty
 * name, so it must never become an editable cap key: the Hub would receive `""` as a group.
 */
export function capGroups(groups: readonly ModelGroupView[]): ModelGroupView[] {
  return groups.filter((group) => !group.switchless && Boolean(group.name.trim()));
}

export function engineThinkingLevels(
  engine: string,
  model: string,
  engines: Readonly<Record<string, EngineInfo>>,
): string[] {
  const info = engines[engine];
  const chosen = model ? engineModels(engine, engines).find((entry) => entry.id === model) : null;
  const levels = chosen ? chosen.thinking_levels ?? [] : info?.available_thinking_levels ?? [];
  return [...new Set(levels.filter((level): level is string => Boolean(level)))];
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

/**
 * One stored profile recipe (`agent_profiles.json` → `profiles[id]`).
 *
 * The index signature is deliberate: the Hub may carry keys this UI does not render (a hand edit, a
 * future field). They are preserved verbatim on write and listed read-only in 高级.
 */
export interface ProfileRecipe {
  id: string;
  engine: string;
  name?: string | null;
  kind?: string | null;
  enabled?: boolean;
  when_to_use?: string | null;
  description?: string | null;
  default_model?: string | null;
  default_thinking_level?: string | null;
  default_model_source?: string | null;
  default_thinking_source?: string | null;
  command?: string | null;
  config_dir?: string | null;
  args?: readonly string[] | null;
  env?: Readonly<Record<string, string>> | null;
  task_mode?: string | null;
  startup_delay_sec?: number | null;
  submit_key?: string | null;
  bypass_approvals?: boolean;
  /** Engine-computed launch view; never written back. */
  model_details?: unknown;
  available_models?: readonly string[] | null;
  available_thinking_levels?: readonly string[] | null;
  all_discovered_models?: readonly string[] | null;
  disabled_models?: readonly string[] | null;
  [key: string]: unknown;
}

/** Keys the editor owns. Everything else is a read-only advanced row. */
export const PROFILE_EDITOR_KEYS: ReadonlySet<string> = new Set([
  'id', 'name', 'engine', 'kind', 'command', 'config_dir', 'args', 'env', 'default_model',
  'default_thinking_level', 'task_mode', 'startup_delay_sec', 'submit_key', 'enabled',
  'when_to_use', 'description', 'bypass_approvals',
]);

/** Values the Hub computes on the way out: showing them as "stored" would be a lie. */
export const PROFILE_COMPUTED_KEYS: ReadonlySet<string> = new Set([
  'model_details', 'available_models', 'available_thinking_levels', 'all_discovered_models',
  'disabled_models', 'model_notes',
]);

export const TASK_MODES: ReadonlyArray<{ value: string; label: string }> = [
  { value: '', label: '未设置（默认 pty_input）' },
  { value: 'omp_positional', label: 'omp_positional · OMP 位置参数 + 会话目录' },
  { value: 'claude_positional', label: 'claude_positional · Claude 位置参数 + 系统提示词' },
  { value: 'codex_positional', label: 'codex_positional · Codex 位置参数' },
  { value: 'agy_interactive_flag', label: 'agy_interactive_flag · AGY -i 交互参数' },
  { value: 'pty_input', label: 'pty_input · 进入 TUI 后自动注入' },
];

export interface ProfileDraft {
  isNew: boolean;
  id: string;
  name: string;
  engine: string;
  enabled: boolean;
  whenToUse: string;
  description: string;
  defaultModel: string;
  defaultThinking: string;
  command: string;
  configDir: string;
  argsText: string;
  envText: string;
  taskMode: string;
  delayText: string;
  submitKeyText: string;
  bypassApprovals: boolean;
  /** The record the draft was opened from; `null` for a brand-new draft. */
  base: ProfileRecipe | null;
}

export interface ProfileSavePayload {
  id: string;
  name: string;
  engine: string;
  kind: 'tui';
  enabled: boolean;
  when_to_use: string | null;
  description: string | null;
  default_model: string | null;
  default_thinking_level: string | null;
  command: string;
  config_dir: string | null;
  args: string[];
  env: Record<string, string> | null;
  task_mode: string | null;
  startup_delay_sec: number | null;
  submit_key?: string | null;
  bypass_approvals: boolean;
}

export interface ProfileSaveOptions {
  /** `POST /api/profiles` with `createOnly`: an existing id answers 409 `profile_exists`. */
  createOnly?: boolean;
}

export interface ProfileFieldErrors {
  id?: string;
  name?: string;
  engine?: string;
  command?: string;
  args?: string;
  env?: string;
  delay?: string;
  model?: string;
  thinking?: string;
  submitKey?: string;
}

export interface ProfileValidation {
  errors: ProfileFieldErrors;
  /** Summary above the sticky foot; `null` when the draft is saveable. */
  formError: string | null;
  payload: ProfileSavePayload | null;
}

export interface DeletedProfileSnapshot {
  id: string;
  name: string;
  recipe: ProfileRecipe;
}

export function formatArgsText(args: readonly string[] | null | undefined): string {
  return (Array.isArray(args) ? args : []).join('\n');
}

/** One argument per line; blank lines are dropped exactly like the console editor does. */
export function parseArgsText(text: string): string[] {
  return String(text ?? '')
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter(Boolean);
}

export function formatEnvText(env: Readonly<Record<string, string>> | null | undefined): string {
  if (!env || typeof env !== 'object') return '';
  return Object.entries(env)
    .filter(([key]) => Boolean(key))
    .map(([key, value]) => `${key}=${value ?? ''}`)
    .join('\n');
}

export interface ParsedEnv {
  env: Record<string, string>;
  error: string | null;
}

/** `KEY=VALUE` per line, `#` comments and blank lines ignored; the first bad line wins. */
export function parseEnvText(text: string): ParsedEnv {
  const env: Record<string, string> = {};
  for (const raw of String(text ?? '').split(/\r?\n/)) {
    const line = raw.trim();
    if (!line || line.startsWith('#')) continue;
    const eq = line.indexOf('=');
    if (eq <= 0) {
      return { env, error: `环境变量格式无效（缺少 '='，应为 KEY=VALUE）：${line}` };
    }
    const key = line.slice(0, eq).trim();
    const value = line.slice(eq + 1).trim();
    if (!key || /[\s=]/.test(key)) {
      return { env, error: `环境变量名「${key}」不能包含空格或等号。` };
    }
    env[key] = value;
  }
  return { env, error: null };
}

/**
 * The model / thinking flag a profile must not hand-write, because the Hub injects its own at launch.
 * Identical to the console editor's rule, engine by engine.
 */
export function injectedFlag(engine: string, args: readonly string[]): string {
  for (let index = 0; index < args.length; index += 1) {
    const arg = args[index];
    if (engine === 'omp') {
      if (arg.startsWith('--model=')) return '--model=';
      if (arg.startsWith('--thinking=')) return '--thinking=';
    } else if (engine === 'kimi') {
      if (arg === '-m' || arg === '--model') return arg;
      if (arg.startsWith('--model=')) return '--model';
    } else if (engine === 'agy' || engine === 'claude') {
      if (arg === '--model' || arg === '--effort') return arg;
      if (arg.startsWith('--model=')) return '--model';
      if (arg.startsWith('--effort=')) return '--effort';
    } else if (engine === 'qoder') {
      if (arg === '--model' || arg === '--reasoning-effort') return arg;
      if (arg.startsWith('--model=')) return '--model';
      if (arg.startsWith('--reasoning-effort=')) return '--reasoning-effort';
      if (arg === '--permission-mode' || arg.startsWith('--permission-mode=')) return '--permission-mode';
      if (arg === '--dangerously-skip-permissions') return arg;
    } else if (engine === 'doubao') {
      if (arg === '--model' || arg === '--effort') return arg;
      if (arg.startsWith('--model=')) return '--model';
      if (arg.startsWith('--effort=')) return '--effort';
      if (arg === '--permission-mode' || arg.startsWith('--permission-mode=')) return '--permission-mode';
      if (arg === '--dangerously-bypass-approvals-and-sandbox') return arg;
    } else if (engine === 'codex') {
      if (arg === '-m' || arg === '--model') return arg;
      if (arg.startsWith('--model=')) return '--model';
      if (arg === '-c') {
        const next = String(args[index + 1] ?? '').trim();
        if (next.startsWith('model_reasoning_effort')) return '-c model_reasoning_effort';
        if (next.startsWith('model=')) return '-c model=';
      }
    }
  }
  return '';
}

/** A control key such as `\r` is stored as one character; the input shows `\r` (two characters). */
export function escapeSubmitKey(value: string | null | undefined): string {
  return String(value ?? '').replace(/[\\\r\n\t]/g, (char) => {
    if (char === '\\') return '\\\\';
    if (char === '\r') return '\\r';
    if (char === '\n') return '\\n';
    return '\\t';
  });
}

export function parseSubmitKeyText(text: string): string {
  let out = '';
  const source = String(text ?? '');
  for (let index = 0; index < source.length; index += 1) {
    const char = source[index];
    if (char !== '\\' || index === source.length - 1) {
      out += char;
      continue;
    }
    const next = source[index + 1];
    if (next === 'r') out += '\r';
    else if (next === 'n') out += '\n';
    else if (next === 't') out += '\t';
    else if (next === '\\') out += '\\';
    else out += `\\${next}`;
    index += 1;
  }
  return out;
}

export function profileDraftFromRecipe(id: string, recipe: ProfileRecipe): ProfileDraft {
  // `default_model_source === 'engine'` means the value was filled in from the catalog on the way
  // out: it is an inherited default, not an override. Seeding it into the select would make any
  // unrelated edit (a rename, a description) pin it as an explicit profile value on save.
  return {
    isNew: false,
    id,
    name: String(recipe.name ?? ''),
    engine: String(recipe.engine ?? ''),
    enabled: recipe.enabled !== false,
    whenToUse: String(recipe.when_to_use ?? ''),
    description: String(recipe.description ?? ''),
    defaultModel: recipe.default_model_source === 'engine' ? '' : String(recipe.default_model ?? ''),
    defaultThinking: recipe.default_thinking_source === 'engine'
      ? ''
      : String(recipe.default_thinking_level ?? ''),
    command: String(recipe.command ?? ''),
    configDir: String(recipe.config_dir ?? ''),
    argsText: formatArgsText(recipe.args),
    envText: formatEnvText(recipe.env),
    taskMode: String(recipe.task_mode ?? ''),
    delayText: recipe.startup_delay_sec === null || recipe.startup_delay_sec === undefined
      ? ''
      : String(recipe.startup_delay_sec),
    submitKeyText: escapeSubmitKey(recipe.submit_key ?? '\r'),
    bypassApprovals: recipe.bypass_approvals === true,
    base: recipe,
  };
}

/**
 * A new, empty draft. `engine` may come from the master column's filter, and the launch command
 * starts from the same engine's most common command so "新建" never lands on a blank command.
 */
export function newProfileDraft(
  engine = '',
  recipes: Readonly<Record<string, ProfileRecipe>> = {},
  engines: Readonly<Record<string, EngineInfo>> = {},
): ProfileDraft {
  const sameEngine = Object.values(recipes).filter((recipe) => String(recipe.engine ?? '') === engine);
  const mostCommon = (pick: (recipe: ProfileRecipe) => string): string => {
    const counts = new Map<string, number>();
    for (const recipe of sameEngine) {
      const value = pick(recipe);
      if (value) counts.set(value, (counts.get(value) ?? 0) + 1);
    }
    return [...counts.entries()].sort((a, b) => b[1] - a[1])[0]?.[0] ?? '';
  };
  const delay = sameEngine
    .map((recipe) => recipe.startup_delay_sec)
    .find((value) => typeof value === 'number');
  return {
    isNew: true,
    id: '',
    name: '',
    engine,
    enabled: true,
    whenToUse: '',
    description: '',
    defaultModel: '',
    defaultThinking: '',
    command: mostCommon((recipe) => String(recipe.command ?? ''))
      || String(engines[engine]?.binary ?? '')
      || FALLBACK_COMMANDS[engine]
      || '',
    configDir: mostCommon((recipe) => String(recipe.config_dir ?? '')),
    argsText: mostCommon((recipe) => formatArgsText(recipe.args)),
    envText: mostCommon((recipe) => formatEnvText(recipe.env)),
    taskMode: mostCommon((recipe) => String(recipe.task_mode ?? '')),
    delayText: String(typeof delay === 'number' ? delay : 2.5),
    submitKeyText: '\\r',
    bypassApprovals: false,
    base: null,
  };
}

function optionalText(value: string): string | null {
  const trimmed = String(value ?? '').trim();
  return trimmed ? trimmed : null;
}

/**
 * The semantic identity of a draft: two drafts with the same canonical text are "the same recipe",
 * whatever whitespace or blank lines the person typed. Dirty detection compares this string.
 */
export function canonicalProfileDraft(draft: ProfileDraft): string {
  const parsedEnv = parseEnvText(draft.envText);
  const env = parsedEnv.env;
  const delay = Number.parseFloat(draft.delayText);
  return JSON.stringify({
    id: draft.id.trim(),
    name: draft.name.trim(),
    engine: draft.engine,
    enabled: draft.enabled,
    when_to_use: draft.whenToUse.trim(),
    description: draft.description.trim(),
    default_model: draft.defaultModel,
    default_thinking_level: draft.defaultThinking,
    command: draft.command.trim(),
    config_dir: draft.engine === 'claude' ? draft.configDir.trim() : '',
    args: parseArgsText(draft.argsText),
    env: Object.keys(env).length ? Object.fromEntries(Object.entries(env).sort()) : null,
    task_mode: draft.taskMode,
    startup_delay_sec: Number.isFinite(delay) ? delay : null,
    submit_key: parseSubmitKeyText(draft.submitKeyText),
    bypass_approvals: draft.bypassApprovals === true,
  });
}

export interface ProfileValidationContext {
  existingIds: readonly string[];
  engines: Readonly<Record<string, EngineInfo>>;
}

/**
 * Local validation, matching the Hub's own rules so a save rarely has to travel to be refused:
 * engine + id + command are required, args must not carry injected flags, env must parse, the model
 * and thinking level must exist for the engine, and a new id must not collide.
 */
export function validateProfileDraft(
  draft: ProfileDraft,
  context: ProfileValidationContext,
): ProfileValidation {
  const errors: ProfileFieldErrors = {};
  const id = draft.id.trim();
  const command = draft.command.trim();
  const name = draft.name.trim() || id;
  const engine = draft.engine.trim();

  if (!engine) errors.engine = '请先选择引擎';
  if (!id) errors.id = '请填写 Profile ID';
  else if (/\s/.test(id)) errors.id = 'ID 不能包含空格';
  else if (draft.isNew && context.existingIds.includes(id)) errors.id = `ID「${id}」已存在，请换一个`;

  if (!command) errors.command = '请填写命令';

  const args = parseArgsText(draft.argsText);
  const flag = injectedFlag(engine, args);
  if (flag) errors.args = `参数里不要写模型或思考等级（${flag}）：Hub 会按启动时的选择自动注入。`;

  const parsedEnv = parseEnvText(draft.envText);
  if (parsedEnv.error) errors.env = parsedEnv.error;

  const delay = Number.parseFloat(draft.delayText);
  if (draft.delayText.trim() && (!Number.isFinite(delay) || delay < 0)) {
    errors.delay = '启动等待必须是不小于 0 的数字（秒）';
  }

  const models = engineModels(engine, context.engines);
  if (draft.defaultModel && models.length && !models.some((model) => model.id === draft.defaultModel)) {
    errors.model = `模型「${draft.defaultModel}」不在 ${engine} 的模型列表里`;
  }
  if (draft.defaultThinking) {
    const levels = engineThinkingLevels(engine, draft.defaultModel, context.engines);
    if (levels.length && !levels.includes(draft.defaultThinking)) {
      errors.thinking = `思考等级「${draft.defaultThinking}」不在该模型的可用等级里`;
    }
  }

  const submitKey = parseSubmitKeyText(draft.submitKeyText);
  if (!submitKey) errors.submitKey = '提交键不能为空（Enter 是 \\r）';

  const firstError = Object.values(errors).find(Boolean) ?? null;
  const ok = firstError === null;
  const payload: ProfileSavePayload | null = ok
    ? {
      id,
      name,
      engine,
      kind: 'tui',
      enabled: draft.enabled,
      when_to_use: optionalText(draft.whenToUse),
      description: optionalText(draft.description),
      default_model: draft.defaultModel || null,
      default_thinking_level: draft.defaultThinking || null,
      command,
      config_dir: engine === 'claude' ? optionalText(draft.configDir) : null,
      args,
      env: Object.keys(parsedEnv.env).length ? parsedEnv.env : null,
      task_mode: draft.taskMode || null,
      startup_delay_sec: Number.isFinite(delay) ? delay : null,
      ...(draft.isNew || draft.submitKeyText !== escapeSubmitKey(draft.base?.submit_key ?? '\r')
        ? { submit_key: submitKey }
        : {}),
      bypass_approvals: draft.bypassApprovals === true,
    }
    : null;

  return { errors, formError: firstError, payload };
}

/** Advanced read-only rows: everything stored that the editor does not own. */
export function extraProfileEntries(recipe: ProfileRecipe | null): Array<[string, unknown]> {
  if (!recipe) return [];
  return Object.entries(recipe).filter(([key]) => {
    if (PROFILE_EDITOR_KEYS.has(key) || PROFILE_COMPUTED_KEYS.has(key)) return false;
    return !key.endsWith('_source');
  });
}

export function formatValue(value: unknown): string {
  if (value === null || value === undefined || value === '') return '—';
  if (typeof value === 'string') return value;
  if (typeof value === 'number' || typeof value === 'boolean') return String(value);
  try {
    return JSON.stringify(value);
  } catch {
    return String(value);
  }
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

export type ReviewerProtocol = 'chat_completions' | 'responses';
export type ReviewerGateMode = 'legacy' | 'shadow' | 'layered';
export type ReviewerKeySource = 'env' | 'saved' | 'none';

export const REVIEWER_PROTOCOLS: ReadonlyArray<{ value: ReviewerProtocol; label: string }> = [
  { value: 'chat_completions', label: 'chat_completions' },
  { value: 'responses', label: 'responses' },
];

export const REVIEWER_EFFORTS: readonly string[] = ['', 'none', 'minimal', 'low', 'medium', 'high', 'xhigh'];

export interface ReviewerBackend {
  protocol: ReviewerProtocol;
  base_url: string;
  model: string;
  api_key_env: string;
  extra_headers: Readonly<Record<string, unknown>>;
  reasoning_effort: string | null;
  use_env_proxy: boolean;
}

/** Gate fields the settings page never edits — carried through untouched on every PUT. */
export interface ReviewerGateFields {
  gate_mode: ReviewerGateMode;
  require_parent_principle: boolean;
  max_low_risk_auto_per_session: number;
}

export interface ReviewerConfig extends ReviewerGateFields {
  enabled: boolean;
  default_enabled: boolean;
  engines: Readonly<Record<string, boolean>>;
  backend: ReviewerBackend;
  review_timeout_sec: number;
  queue_wait_sec: number;
  max_inflight_total: number;
  max_auto_approvals_per_session: number;
  min_confidence: number;
}

export interface ReviewerSecretStatus {
  storage_supported: boolean;
  has_saved_key: boolean;
  saved_key_unreadable: boolean;
  saved_key_endpoint_mismatch: boolean;
  saved_key_hint: string | null;
  env_key_set: boolean;
  env_key_invalid?: boolean;
  active_key_source: ReviewerKeySource;
}

export interface ReviewerEngineMeta {
  engine: string;
  supported: boolean;
  enabled?: boolean;
  reason?: string | null;
}

export interface ReviewerPayload {
  config: ReviewerConfig;
  secret_status: ReviewerSecretStatus;
  engines_meta: readonly ReviewerEngineMeta[];
}

export interface ReviewerTestResult {
  ok: boolean;
  latency_ms?: number | null;
  protocol?: string | null;
  model?: string | null;
  error_code?: string | null;
}

export const REVIEWER_TEST_LABELS: Readonly<Record<string, string>> = {
  ok: '连通',
  missing_credentials: '缺少密钥',
  auth_failed: '鉴权失败',
  connection_failed: '无法连接',
  timeout: '超时',
  upstream_error: '上游拒绝或响应异常',
  not_configured: '尚未配置端点或模型',
  unsupported: '当前版本不支持探测',
  invalid_request: '请先保存配置',
};

export type ReviewerKeyTone = 'success' | 'run' | 'warning' | 'danger' | 'done';

export interface ReviewerKeyState {
  label: string;
  tone: ReviewerKeyTone;
  title: string;
}

/**
 * The one pill that answers "which key is in charge?" — the exact table the brief pins:
 * mismatch / unreadable are danger, a DPAPI copy is success, a live env var is run, an env-only
 * setup is a warning, nothing is done.
 */
export function reviewerKeyState(status: ReviewerSecretStatus | null | undefined): ReviewerKeyState {
  if (!status) return { label: '未保存', tone: 'done', title: '尚未读取密钥状态' };
  if (status.env_key_invalid) {
    return { label: '环境变量含控制字符', tone: 'danger', title: '环境变量含控制字符，密钥已停用，请修复环境变量值。' };
  }
  if (status.saved_key_endpoint_mismatch) {
    return {
      label: '密钥绑定其他地址',
      tone: 'danger',
      title: '已保存的密钥绑定的是另一个 base_url，Hub 已拒绝使用；改回原地址或重新录入。',
    };
  }
  if (status.has_saved_key && status.saved_key_unreadable) {
    return {
      label: '无法解密，请重新录入',
      tone: 'danger',
      title: '换账户或换机后 Windows DPAPI 无法解密这份密钥；请重新录入或清除。',
    };
  }
  if (status.has_saved_key) {
    const hint = status.saved_key_hint ? `（${status.saved_key_hint}）` : '';
    return {
      label: '已保存（DPAPI）',
      tone: 'success',
      title: `密钥以 Windows DPAPI 当前用户作用域加密保存${hint}，绝不写入配置文件。`,
    };
  }
  if (status.env_key_set && status.active_key_source === 'env') {
    return { label: '环境变量生效', tone: 'run', title: '进程环境变量非空时总是优先于已保存密钥。' };
  }
  if (status.env_key_set) {
    return { label: '仅环境变量', tone: 'warning', title: '当前平台只能在环境变量里配置密钥。' };
  }
  return { label: '未保存', tone: 'done', title: '尚无已保存密钥，也读不到环境变量。' };
}

export interface ReviewerDraft {
  enabled: boolean;
  defaultEnabled: boolean;
  engines: Record<string, boolean>;
  protocol: ReviewerProtocol;
  baseUrl: string;
  model: string;
  apiKeyEnv: string;
  reasoningEffort: string;
  useEnvProxy: boolean;
  reviewTimeoutSec: string;
  queueWaitSec: string;
  maxInflightTotal: string;
  maxAutoApprovalsPerSession: string;
  minConfidence: string;
  apiKey: string;
  gateMode: ReviewerGateMode;
  requireParentPrinciple: boolean;
  maxLowRiskAutoPerSession: number;
  extraHeaders: Readonly<Record<string, unknown>>;
}

export interface ReviewerConfigUpdate extends ReviewerGateFields {
  enabled: boolean;
  default_enabled: boolean;
  engines: Record<string, boolean>;
  backend: ReviewerBackend;
  review_timeout_sec: number;
  queue_wait_sec: number;
  max_inflight_total: number;
  max_auto_approvals_per_session: number;
  min_confidence: number;
  api_key?: string;
}

export interface ReviewerFieldErrors {
  baseUrl?: string;
  model?: string;
  apiKeyEnv?: string;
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
  const config = payload.config;
  const backend = config.backend;
  return {
    enabled: config.enabled === true,
    defaultEnabled: config.default_enabled === true,
    engines: { ...(config.engines ?? {}) },
    protocol: backend.protocol === 'responses' ? 'responses' : 'chat_completions',
    baseUrl: String(backend.base_url ?? ''),
    model: String(backend.model ?? ''),
    apiKeyEnv: String(backend.api_key_env ?? ''),
    reasoningEffort: String(backend.reasoning_effort ?? ''),
    useEnvProxy: backend.use_env_proxy === true,
    reviewTimeoutSec: String(config.review_timeout_sec ?? 45),
    queueWaitSec: String(config.queue_wait_sec ?? 20),
    maxInflightTotal: String(config.max_inflight_total ?? 4),
    maxAutoApprovalsPerSession: String(config.max_auto_approvals_per_session ?? 30),
    minConfidence: String(config.min_confidence ?? 0.8),
    apiKey: '',
    gateMode: config.gate_mode ?? 'legacy',
    requireParentPrinciple: config.require_parent_principle === true,
    maxLowRiskAutoPerSession: Number(config.max_low_risk_auto_per_session ?? 0),
    extraHeaders: { ...(backend.extra_headers ?? {}) },
  };
}

export function canonicalReviewerDraft(draft: ReviewerDraft): string {
  return JSON.stringify({
    enabled: draft.enabled,
    default_enabled: draft.defaultEnabled,
    engines: Object.fromEntries(Object.entries(draft.engines).sort(([a], [b]) => a.localeCompare(b))),
    protocol: draft.protocol,
    base_url: draft.baseUrl.trim(),
    model: draft.model.trim(),
    api_key_env: draft.apiKeyEnv.trim(),
    reasoning_effort: draft.reasoningEffort || null,
    use_env_proxy: draft.useEnvProxy,
    review_timeout_sec: draft.reviewTimeoutSec.trim(),
    queue_wait_sec: draft.queueWaitSec.trim(),
    max_inflight_total: draft.maxInflightTotal.trim(),
    max_auto_approvals_per_session: draft.maxAutoApprovalsPerSession.trim(),
    min_confidence: draft.minConfidence.trim(),
    api_key: draft.apiKey,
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

/** One endpoint, two spellings: the key binding and the draft are compared without a trailing slash. */
export function normalizeEndpoint(value: string | null | undefined): string {
  return String(value ?? '').trim().replace(/\/+$/, '').toLowerCase();
}

/**
 * Whether the saved key's endpoint mismatch is *live for this draft*. The Hub computes the flag
 * against the saved config's `base_url`, so once the draft points somewhere else the flag describes
 * a URL the person is already leaving — blocking the save there would trap them (they cannot fix the
 * endpoint because the page refuses to save the endpoint). Entering a new key resolves it anyway.
 */
export function reviewerEndpointMismatch(
  draft: ReviewerDraft,
  secret: ReviewerSecretStatus | null | undefined,
  savedBaseUrl: string,
): boolean {
  if (!secret?.saved_key_endpoint_mismatch) return false;
  if (draft.apiKey.trim()) return false;
  return normalizeEndpoint(draft.baseUrl) === normalizeEndpoint(savedBaseUrl);
}

export function validateReviewerDraft(
  draft: ReviewerDraft,
  secret: ReviewerSecretStatus | null | undefined,
  savedBaseUrl = '',
): ReviewerValidation {
  const errors: ReviewerFieldErrors = {};
  const baseUrl = draft.baseUrl.trim();
  const model = draft.model.trim();

  if (draft.enabled && !/^https?:\/\/\S+$/i.test(baseUrl)) {
    errors.baseUrl = '启用审批代理时必须填写 http(s) 端点';
  }
  if (draft.enabled && !model) errors.model = '启用审批代理时必须填写模型名';
  if (draft.apiKeyEnv.trim() && /\s/.test(draft.apiKeyEnv.trim())) {
    errors.apiKeyEnv = '环境变量名不能包含空格';
  }
  if (!errors.baseUrl && reviewerEndpointMismatch(draft, secret, savedBaseUrl)) {
    errors.baseUrl = '已保存的密钥绑定的是当前的 base_url：录入新密钥，或改到另一个端点后再保存';
  }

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
      default_enabled: draft.defaultEnabled,
      engines: { ...draft.engines },
      backend: {
        protocol: draft.protocol,
        base_url: baseUrl,
        model,
        api_key_env: draft.apiKeyEnv.trim(),
        extra_headers: { ...draft.extraHeaders },
        reasoning_effort: draft.reasoningEffort || null,
        use_env_proxy: draft.useEnvProxy,
      },
      review_timeout_sec: timeout.value,
      queue_wait_sec: queue.value,
      max_inflight_total: inflight.value,
      max_auto_approvals_per_session: cap.value,
      min_confidence: confidence.value,
      gate_mode: draft.gateMode,
      require_parent_principle: draft.requireParentPrinciple,
      max_low_risk_auto_per_session: draft.maxLowRiskAutoPerSession,
      ...(draft.apiKey.trim() ? { api_key: draft.apiKey.trim() } : {}),
    }
    : null;

  return { errors, formError: firstError, payload };
}

export function reviewerTestLabel(result: ReviewerTestResult | null | undefined): string {
  if (!result) return '';
  if (result.ok) {
    const latency = typeof result.latency_ms === 'number' ? `${Math.round(result.latency_ms)} ms` : '';
    return latency ? `连通 · ${latency}` : '连通';
  }
  const code = String(result.error_code ?? '');
  return REVIEWER_TEST_LABELS[code] ?? (code || '测试失败');
}

// ----------------------------------------------------------------------------- routing critic

export const ROUTING_CRITIC_EFFORTS = ['', 'none', 'minimal', 'low', 'medium', 'high'] as const;
export const ROUTING_CRITIC_TEST_LABELS: Readonly<Record<string, string>> = {
  ...REVIEWER_TEST_LABELS, missing_header: '缺少请求头环境变量', quota_exhausted: '额度不足或请求过多',
};

export interface RoutingCriticConfig {
  enabled: boolean;
  protocol: ReviewerProtocol;
  base_url: string;
  model: string;
  api_key_env: string;
  extra_headers: Record<string, { env: string }>;
  reasoning_effort: string | null;
  use_env_proxy: boolean;
  timeout_sec: number;
  max_concurrency: number;
  max_input_chars: number;
  max_output_tokens: number;
}

export interface RoutingCriticPayload {
  routing_critic: RoutingCriticConfig;
  configured: boolean;
  credential_available: boolean;
  secret_status: ReviewerSecretStatus;
}

export interface RoutingCriticDraft {
  enabled: boolean;
  protocol: ReviewerProtocol;
  baseUrl: string;
  model: string;
  apiKeyEnv: string;
  apiKey: string;
  extraHeaders: RoutingCriticConfig['extra_headers'];
  reasoningEffort: string;
  useEnvProxy: boolean;
  timeoutSec: string;
  maxConcurrency: string;
  maxInputChars: string;
  maxOutputTokens: string;
}

export type RoutingCriticConfigUpdate = RoutingCriticConfig & { api_key?: string; clear_saved_key?: boolean };
export type RoutingCriticFieldErrors = Partial<Record<keyof RoutingCriticDraft, string>>;
export interface RoutingCriticValidation {
  errors: RoutingCriticFieldErrors;
  formError: string | null;
  payload: RoutingCriticConfigUpdate | null;
}
export type RoutingCriticTestResult = ReviewerTestResult;

export function routingCriticDraftFromPayload({ routing_critic: cfg }: RoutingCriticPayload): RoutingCriticDraft {
  return {
    enabled: cfg.enabled, protocol: cfg.protocol, baseUrl: cfg.base_url, model: cfg.model,
    apiKeyEnv: cfg.api_key_env, apiKey: '', extraHeaders: cfg.extra_headers,
    reasoningEffort: cfg.reasoning_effort ?? '', useEnvProxy: cfg.use_env_proxy,
    timeoutSec: String(cfg.timeout_sec), maxConcurrency: String(cfg.max_concurrency),
    maxInputChars: String(cfg.max_input_chars), maxOutputTokens: String(cfg.max_output_tokens),
  };
}

export function canonicalRoutingCriticDraft(draft: RoutingCriticDraft): string {
  return JSON.stringify({ ...draft, apiKey: Boolean(draft.apiKey) });
}

// Host names ignore case and default ports. Paths are case-sensitive in the DPAPI binding.
function criticBinding(value: string): string {
  try {
    const url = new URL(value.trim());
    const path = value.trim().replace(/^https?:\/\/[^/]*/i, '').replace(/\/+$/, '');
    return normalizeEndpoint(url.origin) + path;
  } catch {
    return '';
  }
}

export function routingCriticEndpointMismatch(
  draft: RoutingCriticDraft, secret: ReviewerSecretStatus | null | undefined, savedBaseUrl: string,
): boolean {
  return !draft.apiKey.trim() && !!secret && (secret.saved_key_endpoint_mismatch ||
    (secret.has_saved_key && criticBinding(draft.baseUrl) !== criticBinding(savedBaseUrl)));
}

export const ROUTING_CRITIC_LIMITS = [
  ['timeoutSec', '单次超时（秒）', 'timeout_sec', 0.5, 30],
  ['maxConcurrency', '最大并发', 'max_concurrency', 1, 16],
  ['maxInputChars', '最大输入字符数', 'max_input_chars', 4096, 65536],
  ['maxOutputTokens', '最大输出 Token 数', 'max_output_tokens', 128, 8192],
] as const;

export function validateRoutingCriticDraft(
  draft: RoutingCriticDraft, secret: ReviewerSecretStatus | null | undefined, savedBaseUrl: string,
): RoutingCriticValidation {
  const errors: RoutingCriticFieldErrors = {};
  const base = draft.baseUrl.trim();
  const model = draft.model.trim();
  const env = draft.apiKeyEnv.trim();
  const controls = /[\x00-\x1f\x7f]/;
  if (!base && (draft.enabled || draft.apiKey)) errors.baseUrl = '启用路由审查或录入密钥时必须填写 http(s) 端点';
  if (base) {
    try {
      const url = new URL(base);
      if (!/^https?:\/\/[^/]/i.test(base) || /^https?:\/\/[^/]*@/i.test(base) ||
          /[\s\\?#]/.test(base) || controls.test(base) || [...base].length > 512 || url.port === '0') {
        errors.baseUrl = '请输入有效的端点地址，不能包含用户信息、查询或片段';
      } else if (url.protocol === 'http:' && !/^http:\/\/(localhost|127\.0\.0\.1|\[::1\])(:\d+)?(\/|$)/i.test(base)) {
        errors.baseUrl = '非本机端点必须使用 HTTPS';
      }
    } catch {
      errors.baseUrl = '请输入有效的 http(s) 端点';
    }
  }
  if (!errors.baseUrl && routingCriticEndpointMismatch(draft, secret, savedBaseUrl)) {
    errors.baseUrl = '端点与已保存密钥不匹配，请重新录入或清除已保存的密钥';
  }
  if ((draft.enabled && !model) || [...model].length > 160 || controls.test(model)) errors.model = '启用时请填写模型，最多 160 个字符';
  if (!/^[A-Za-z_][A-Za-z0-9_]{0,127}$/.test(env) || env.toUpperCase() === 'HUB_REVIEWER_API_KEY') {
    errors.apiKeyEnv = '请填写独立的密钥环境变量名，最多 128 个字符';
  }
  if (draft.apiKey && (draft.apiKey !== draft.apiKey.trim() || controls.test(draft.apiKey) || [...draft.apiKey].length > 4096)) {
    errors.apiKey = '密钥格式无效';
  }
  for (const [field, label, , min, max] of ROUTING_CRITIC_LIMITS) {
    const n = Number(draft[field]);
    if (!Number.isFinite(n) || n < min || n > max || (field !== 'timeoutSec' && !Number.isInteger(n))) {
      errors[field] = label + '应在 ' + min + '–' + max + ' 之间' + (field === 'timeoutSec' ? '' : '，且为整数');
    }
  }
  const formError = Object.values(errors)[0] ?? null;
  return { errors, formError, payload: formError ? null : {
    enabled: draft.enabled, protocol: draft.protocol, base_url: base, model, api_key_env: env,
    extra_headers: draft.extraHeaders, reasoning_effort: draft.reasoningEffort || null,
    use_env_proxy: draft.useEnvProxy, timeout_sec: Number(draft.timeoutSec),
    max_concurrency: Number(draft.maxConcurrency), max_input_chars: Number(draft.maxInputChars),
    max_output_tokens: Number(draft.maxOutputTokens), ...(draft.apiKey ? { api_key: draft.apiKey } : {}),
  } };
}

/** `GET /api/routing-critic/recent`: the window summary plus the newest refused launches. */
export interface RoutingCriticRecentSummary {
  window_hours: number;
  total: number;
  complete: number;
  unreviewed: number;
  /** `null` when the window holds no review at all. */
  coverage_rate: number | null;
  timeout_count: number;
  timeout_rate: number | null;
  verdicts: Record<string, number>;
  intercepted_count: number;
  overridden_count: number;
  unoverridden_count: number;
}

export interface RoutingCriticRecentItem {
  review_id: string;
  turn_id: string;
  created_at: number | null;
  finished_at: number | null;
  agent_type: string | null;
  engine: string | null;
  effective_model: string | null;
  effective_thinking_level: string | null;
  verdict: 'WARNING' | 'HIGH_RISK' | string;
  reason: string | null;
  recommendation: string | null;
  disposition: string | null;
  disposition_reason: string | null;
  disposition_at: number | null;
  launched_session_id: string | null;
  overridden: boolean;
}

export interface RoutingCriticRecentPayload {
  summary: RoutingCriticRecentSummary;
  items: RoutingCriticRecentItem[];
}

export interface RoutingCriticRecentQuery {
  limit: number;
  window_hours: number;
}

/** A 0..1 ratio as a percentage with at most one decimal (`96.7%`, `2.5%`, `95%`); `—` when there is nothing to divide. */
export function formatRatio(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return '—';
  return `${Math.round(value * 1000) / 10}%`;
}

/** Epoch seconds as local `MM-DD HH:mm`; `—` when unknown. */
export function formatAuditTime(epochSec: number | null | undefined): string {
  if (epochSec === null || epochSec === undefined || !Number.isFinite(epochSec)) return '—';
  const date = new Date(epochSec * 1000);
  const pad = (value: number): string => String(value).padStart(2, '0');
  return `${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

export function routingCriticTestLabel(result: RoutingCriticTestResult | null | undefined): string {
  if (!result) return '';
  if (result.ok) return reviewerTestLabel(result);
  return ROUTING_CRITIC_TEST_LABELS[result.error_code ?? ''] ?? '测试失败';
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

export type DesktopAppAction = 'open_logs' | 'save_update_preferences';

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

export function appModeLabel(status: SettingsUpdateStatus | null): string {
  if (!status || status.supported !== true) return '源码运行';
  return status.desktop_app?.mode === 'portable' ? '便携版' : '安装版';
}

export function appModeDetail(status: SettingsUpdateStatus | null): string {
  if (!status || status.supported !== true) {
    return '源码运行：更新由 git 管理，日志输出在启动终端中查看';
  }
  const version = status.desktop_app?.shell_version || status.current_version || '';
  return status.desktop_app?.mode === 'portable'
    ? `便携版：随应用目录一起移动${version ? `，外壳 ${version}` : ''}`
    : `安装版：装在系统目录，按用户级更新${version ? `，外壳 ${version}` : ''}`;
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
  { id: 'codex', label: 'Codex', where: '粘贴到 ~/.codex/config.toml，重启 Codex 后生效。' },
  { id: 'claude', label: 'Claude', where: '粘贴到项目根的 .mcp.json（或用户级 ~/.claude.json 的 mcpServers）。' },
  { id: 'cursor', label: 'Cursor', where: '粘贴到 ~/.cursor/mcp.json（项目级用 <repo>/.cursor/mcp.json）。' },
  { id: 'json', label: '通用 JSON', where: '任何支持 Streamable HTTP 的宿主：把这段 JSON 加进它的 mcpServers。' },
];

function tomlString(value: string): string {
  return `"${value.replace(/\\/g, '\\\\').replace(/"/g, '\\"')}"`;
}

/** The four paste-ready snippets, all generated from the one endpoint the topbar shows. */
export function mcpSnippet(tab: McpClientTab['id'], endpointUrl: string): string {
  const url = String(endpointUrl ?? '').trim();
  if (tab === 'codex') {
    return ['[mcp_servers.sub-agent-hub]', `url = ${tomlString(url)}`, 'startup_timeout_sec = 30'].join('\n');
  }
  const server = tab === 'cursor'
    ? { url }
    : tab === 'claude'
      ? { type: 'http', url }
      : { type: 'streamable-http', url };
  return JSON.stringify({ mcpServers: { 'sub-agent-hub': server } }, null, 2);
}

export const MCP_CALL_SAMPLE = `spawn_subagent(
  agent_type="omp",
  task="分析并重构模块",
  model="kimi-code/k3.1-pro",
  thinking_level="max",
  env={"CUSTOM_FLAG": "1"}
)`;

/** The exact tool list advertised by the Hub, kept 1:1 with `static/index.html` `#mcpModal`. */
export const MCP_TOOLS: ReadonlyArray<{ name: string; description: string }> = [
  { name: 'list_agent_profiles', description: '列出所有可调用的 Profile、路由指南与模型开关状态。' },
  { name: 'discover_agent_models_and_thinking_levels', description: '重新扫描本机引擎的模型与思考等级，并返回可用列表。' },
  { name: 'spawn_subagent', description: '按指定 Profile、模型与思考等级启动一个 Sub-Agent 会话。' },
  { name: 'spawn_subagents', description: '批量启动多个会话并返回一个 all_settled wait URL。' },
  { name: 'get_subagent_status_and_trace', description: '查询会话执行到第几步、调用了哪些工具与当前活动。' },
  { name: 'get_subagent_final_response', description: '读取会话的最终回复与任务总结，进程结束后仍可查询。' },
  { name: 'send_to_subagent', description: '向运行中的 Sub-Agent 发送消息或补充指令。' },
  { name: 'respond_to_subagent', description: '使用 request_id 幂等回复问题、审批或拒绝反馈。' },
  { name: 'GET wait_url', description: '重复同一个 URL 等待 waiting、ask、done 或 failed。' },
  { name: 'summarize_subagent_transcript', description: '解析引擎原生日志，返回高信噪比的执行摘要。' },
  { name: 'read_subagent_screen', description: '读取 Sub-Agent 的终端画面，可选择附带原始 TUI 文本。' },
  { name: 'list_active_sessions', description: '列出正在运行的会话，以及持久化的历史会话。' },
  { name: 'resume_subagent', description: '恢复已结束或已归档的会话（沿用同一个 session_id），可顺带送入一条消息。' },
  { name: 'list_archived_sessions', description: '列出归档会话：结束原因、结束时间、是否可恢复与不可恢复的原因。' },
  { name: 'terminate_subagent', description: '终止指定会话，并持久化它的最终回复。' },
];

export const MCP_STATE_LABELS: Readonly<Record<McpConnectionState, string>> = {
  connected: '已连接',
  connecting: '连接中',
  disconnected: '未连接',
};

// -------------------------------------------------------------------------------- ports

export interface SettingsSnapshot {
  profiles: Record<string, ProfileRecipe>;
  engines: Record<string, EngineInfo>;
  concurrency: ConcurrencyDocument;
  routing: RoutingGuideState;
  routingCritic: RoutingCriticPayload;
  reviewer: ReviewerPayload;
  defaultCwd: string | null;
  hubPort: number | null;
}

/** `GET /api/profiles` — the one payload every data page starts from. */
export interface ProfilesPayload {
  presets?: PresetState;
  profiles?: Record<string, ProfileRecipe> | null;
  engines_catalog?: Record<string, EngineInfo> | null;
  global_routing_instructions?: string | null;
  subagent_idle_timeout_minutes?: number | null;
  routing_guide_markdown?: string | null;
  default_cwd?: string | null;
  hub_port?: number | null;
  concurrency?: ConcurrencyDocument | null;
}

export interface ReviewerPayloadWire {
  config?: Partial<ReviewerConfig> | null;
  secret_status?: Partial<ReviewerSecretStatus> | null;
  engines_meta?: readonly ReviewerEngineMeta[] | null;
}

export type AccountEngine = 'agy' | 'codex';
export interface EngineAccount {
  id: string;
  engine: AccountEngine;
  name: string;
  status: 'new' | 'ready' | 'pending' | 'failed' | 'disabled' | 'missing';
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
 * One pool member's recent usage, read-only telemetry the Hub gathers from the engine's own
 * transcripts. Times are epoch seconds; a missing reading is `null`, never 0.
 */
export interface AccountUsageSummary {
  /** Tokens counted in the last 5 hours, over `window_sessions` sessions. */
  window_tokens: number;
  window_sessions: number;
  avg_session_tokens: number;
  /** Sessions running, starting or queued on this member now. */
  inflight: number;
  observed_at: number | null;
  /** Codex 5-hour (primary) and weekly (secondary) rate-limit windows. */
  primary_used_pct: number | null;
  primary_resets_at: number | null;
  secondary_used_pct: number | null;
  secondary_resets_at: number | null;
  rate_limit_observed_at: number | null;
  /** Whether `usage_balanced` may trust this reading; otherwise it falls back to round robin. */
  fresh: boolean;
  stale_reason: string | null;
  /** Set while a used-up quota keeps every pool policy away from this member. */
  cooldown_until: number | null;
  cooldown_reason: string | null;
}
/** What the Hub sends. An older Hub (or fixture) has no pools, policies or weights: read them as empty. */
export interface AccountState {
  accounts: EngineAccount[];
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
    | 'add' | 'rename' | 'bind' | 'login' | 'disable' | 'enable' | 'pool' | 'policy' | 'weight'
    | 'clear_cooldown';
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
export interface SettingsPorts {
  accounts?(op?: AccountRequest): Promise<AccountState>;
  /** `GET /api/profiles` (+ concurrency document). */
  load(): Promise<SettingsSnapshot>;
  /** `GET /api/profiles?refresh=true`. */
  rescanEngines(): Promise<SettingsSnapshot>;

  saveProfile(payload: ProfileSavePayload, options?: ProfileSaveOptions): Promise<ProfileRecipe>;
  deleteProfile(id: string): Promise<void>;
  /** L3 undo hook: the shell raises the deleted recipe in a snackbar with 撤销. */
  onUndoDeleteProfile?(snapshot: DeletedProfileSnapshot): void;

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

  saveRoutingCriticConfig(payload: RoutingCriticConfigUpdate): Promise<RoutingCriticPayload>;
  clearRoutingCriticKey(): Promise<RoutingCriticPayload>;
  testRoutingCriticConfig(): Promise<RoutingCriticTestResult>;
  /** `GET /api/routing-critic/recent`: audit stats and the newest refused launches (read-only). */
  readRoutingCriticRecent(query: RoutingCriticRecentQuery): Promise<RoutingCriticRecentPayload>;
  saveReviewerConfig(payload: ReviewerConfigUpdate): Promise<ReviewerPayload>;
  clearReviewerKey(): Promise<ReviewerPayload>;
  testReviewerConfig(): Promise<ReviewerTestResult>;

  /** `GET /api/hub/desktop-update/status`. */
  readUpdate(): Promise<UpdateSnapshot>;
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
