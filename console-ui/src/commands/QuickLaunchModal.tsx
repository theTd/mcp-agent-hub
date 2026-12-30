/**
 * Quick Launch v2 (`Ctrl+N` / `Alt+N`): three primary fields, one clickable override bar, one
 * collapsed 高级 section, and a debounced preview that never leaves the form unusable.
 *
 * The host keeps this component mounted and only flips `open`; the draft (task, cwd, overrides,
 * advanced fields) therefore survives every close until a launch succeeds. `Esc` never confirms —
 * it closes the listbox, then the override panel, then the dialog, and the draft stays.
 */
import type { JSX } from 'preact';
import { useEffect, useMemo, useRef, useState } from 'preact/hooks';

import { highlightSegments, matchText, rankItems } from './fuzzy';
import type { FuzzyRange } from './fuzzy';
import {
  APPROVAL_OPTIONS,
  approvalLabel,
  buildLaunch,
  canJoinQueue,
  capacityFacts,
  capacityHeadline,
  defaultModelEntry,
  defaultThinkingLevel,
  draftAfterLaunch,
  draftDefaults,
  draftForProfile,
  effectiveReviewerEnabled,
  engineRules,
  eligibleProfiles,
  firstErrorField,
  hasLaunchErrors,
  isAdvancedLaunchField,
  EXTRA_ROOT_ENGINES,
  PREFIX_ENGINES,
  V1_COMPACTION,
  reviewerAvailability,
  reviewerDefaultEnabled,
  shortenCwd,
  thinkingLevelsFor,
} from './types';
import type {
  ApprovalMode,
  LaunchCapacity,
  LaunchDraft,
  LaunchFailure,
  LaunchFieldErrors,
  LaunchFieldKey,
  LaunchOutcome,
  LaunchPreviewReply,
  LaunchProfile,
  LaunchRequest,
  ModelOption,
  LaunchedRecord,
  LaunchSessionSummary,
  QuickLaunchModalProps,
  ReviewerConfig,
} from './types';
import './commands.css';

const PREVIEW_DEBOUNCE_MS = 250;
const MAX_CWD_CHIPS = 5;
const MAX_RECENT_PROFILES = 3;

type PreviewState =
  | { status: 'idle'; reply: null; note: '' }
  | { status: 'ok'; reply: LaunchPreviewReply; note: '' }
  | { status: 'error'; reply: LaunchPreviewReply | null; note: string }
  | { status: 'failed'; reply: null; note: '' };

const IDLE_PREVIEW: PreviewState = { status: 'idle', reply: null, note: '' };

function Icon({ href, className = 'icon' }: { href: string; className?: string }): JSX.Element {
  return (
    <svg className={className} viewBox="0 0 24 24" aria-hidden="true" focusable="false">
      <use href={href} />
    </svg>
  );
}

function cwdChips(recentCwds: readonly string[] | undefined): string[] {
  const seen = new Set<string>();
  const out: string[] = [];
  for (const cwd of recentCwds ?? []) {
    const trimmed = cwd.trim();
    if (!trimmed || seen.has(trimmed)) continue;
    seen.add(trimmed);
    out.push(trimmed);
    if (out.length >= MAX_CWD_CHIPS) break;
  }
  return out;
}

function focusables(root: HTMLElement): HTMLElement[] {
  const selector = 'button:not([disabled]), input:not([disabled]), textarea:not([disabled]), select:not([disabled]), summary, [tabindex]:not([tabindex="-1"])';
  return Array.from(root.querySelectorAll<HTMLElement>(selector))
    .filter((element) => !element.closest('[hidden]'));
}

interface ProfileRow {
  profile: LaunchProfile;
  ranges: readonly FuzzyRange[];
  group: 'recent' | 'all';
}

/** Highlight ranges for the visible name, which may differ from the field that won the ranking. */
function labelRanges(label: string, query: string): readonly FuzzyRange[] {
  const trimmed = query.trim();
  if (!trimmed) return [];
  return matchText(trimmed, label)?.ranges ?? [];
}

function reviewHint(
  profile: LaunchProfile | null,
  config: ReviewerConfig | null | undefined,
  mode: ApprovalMode | null,
  v1: boolean,
): { text: string; blocked: boolean } {
  // Resolve availability against the actual selected/inherited mode (Codex/Claude inherit native_auto; bypass profiles inherit bypass).
  const availability = reviewerAvailability(profile, config, mode);
  if (availability.nativeAuto) {
    return { text: '当前为原生自动审批（native_auto），升级请求交回主 Agent。请选择「高风险需审批」以使用 Hub 审批代理。', blocked: true };
  }
  if (v1) {
    if (mode === 'bypass' || (mode === null && profile?.bypass_approvals === true)) {
      return { text: '绕过审批时没有需要处理的请求。', blocked: true };
    }
    return config && availability.reasons.length
      ? { text: `现在只有会话规则和原则会生效，审批代理不会：${availability.reasons.join('；')}。`, blocked: true }
      : { text: '开启后先由会话规则、原则和审批代理处理，答不了的仍会问人。', blocked: false };
  }
  if (availability.reasons.length) {
    return { text: `当前不会生效：${availability.reasons.join('；')}。可在「Profile 与模型 → 审批代理」中检查。`, blocked: true };
  }
  if (reviewerDefaultEnabled(profile, config)) {
    return { text: '已按全局设置默认开启；关闭后仅对本次会话生效。', blocked: false };
  }
  return { text: '全局与引擎均已开启、凭据可用；开启后本会话的「批准一次」请求交给 Hub 模型审批。', blocked: false };
}

// Only classify Hub diagnostics. Free-form responses may echo advanced inputs without a marker.
function hubDiagnostic(text: string | null | undefined, fallback: string): string {
  if (/mcp/i.test(text ?? '')) return 'MCP 配置未通过 Hub 校验：请检查高级选项中的服务器定义';
  if (/env|环境变量/i.test(text ?? '')) return '环境变量未通过 Hub 校验：请检查高级选项';
  if (/args|参数|command/i.test(text ?? '')) return '启动参数未通过 Hub 校验：请检查高级选项';
  // The shipped Hub client turns its fixed codes into plain Chinese sentences ("这个 Profile 已停用").
  // Keep those; a message carrying a path or a URL is held back as a possible echo of what was typed.
  if (text && /[\u3400-\u9fff]/.test(text) && !/[A-Za-z]:[\\/]|https?:\/\//i.test(text)) return text;
  return fallback;
}

function previewDiagnostic(text: string | null | undefined): string {
  return hubDiagnostic(text, '无法预览启动参数：请检查高级选项');
}

function launchedRecord(
  request: LaunchRequest,
  profile: LaunchProfile | null,
  session: LaunchSessionSummary,
): LaunchedRecord {
  return {
    sessionId: session.session_id,
    profileId: request.profile_id,
    engine: String(profile?.engine ?? ''),
    cwd: request.cwd,
    model: session.effective_model ?? request.model,
    thinkingLevel: session.effective_thinking_level ?? request.thinking_level,
    task: request.task,
  };
}

function capacitySummary(capacity: LaunchCapacity | null | undefined): string {
  if (!capacity) return '';
  const limit = capacity.engine_limit === null ? '不限' : String(capacity.engine_limit);
  const group = capacity.group
    ? ` · 分组 ${capacity.group} ${capacity.group_active}/${capacity.group_limit === null ? '不限' : capacity.group_limit}`
    : '';
  return `并发 ${capacity.engine} ${capacity.engine_active}/${limit}${group}`;
}

export function QuickLaunchModal(props: QuickLaunchModalProps): JSX.Element | null {
  const {
    open,
    profiles,
    engines,
    recentProfileIds,
    recentCwds,
    defaultCwd,
    reviewerConfig,
    limit,
    seed,
    initialFocus = 'profile',
    ports,
    onClose,
    onLaunched,
    returnFocusTo,
  } = props;

  const [draft, setDraft] = useState<LaunchDraft>(() => draftDefaults({
    profiles,
    engines,
    recentProfileIds,
    recentCwds,
    defaultCwd,
    seed,
  }));
  const [query, setQuery] = useState('');
  const [listOpen, setListOpen] = useState(false);
  const [activeIndex, setActiveIndex] = useState(0);
  const [panel, setPanel] = useState<'model' | 'thinking' | 'approval' | 'reviewer' | null>(null);
  const [advancedOpen, setAdvancedOpen] = useState(false);
  const [errors, setErrors] = useState<LaunchFieldErrors>({});
  const [failure, setFailure] = useState<LaunchFailure | null>(null);
  const [preview, setPreview] = useState<PreviewState>(IDLE_PREVIEW);
  const [submitting, setSubmitting] = useState(false);

  const dialogRef = useRef<HTMLDivElement | null>(null);
  const profileInputRef = useRef<HTMLInputElement | null>(null);
  const listRef = useRef<HTMLDivElement | null>(null);
  const taskRef = useRef<HTMLTextAreaElement | null>(null);
  const cwdRef = useRef<HTMLInputElement | null>(null);
  const chipRefs = useRef<(HTMLButtonElement | null)[]>([]);
  const openerRef = useRef<HTMLElement | null>(null);
  const previewSeq = useRef(0);
  const wasOpen = useRef(false);
  /** Every open/seed/draft edit starts a new generation; a submit belongs to the one it started in. */
  const generation = useRef(0);
  /** The generation whose submit currently owns `submitting`; `null` when nothing is in flight. */
  const submitOwner = useRef<number | null>(null);

  const eligible = useMemo(() => eligibleProfiles(profiles, engines), [profiles, engines]);
  const profile = useMemo(
    () => profiles.find((entry) => entry.id === draft.profileId) ?? null,
    [profiles, draft.profileId],
  );
  const rules = useMemo(() => engineRules(profile, engines), [profile, engines]);
  const models = engines[String(profile?.engine ?? '')]?.models ?? [];
  const levels = thinkingLevelsFor(profile, engines, draft.model);
  const defaultLevel = defaultThinkingLevel(profile, engines, draft.model);
  const defaultModel = defaultModelEntry(profile, engines);
  const modelText = (model: ModelOption): string => model.display_name || model.label || model.id;
  const modelLabel = (id: string) => {
    const found = models.find((model) => model.id === id);
    return found ? modelText(found) : id;
  };
  const chips = useMemo(() => cwdChips(recentCwds), [recentCwds]);
  const reviewerHint = reviewHint(profile, reviewerConfig, draft.approvalMode, Boolean(limit));
  const engine = String(profile?.engine ?? '').toLowerCase();

  const recentRows = useMemo<ProfileRow[]>(() => {
    if (query.trim()) return [];
    const seen = new Set<string>();
    const rows: ProfileRow[] = [];
    for (const id of recentProfileIds ?? []) {
      if (rows.length >= MAX_RECENT_PROFILES) break;
      if (seen.has(id)) continue;
      const found = eligible.find((entry) => entry.id === id);
      if (!found) continue;
      seen.add(id);
      rows.push({ profile: found, ranges: [], group: 'recent' });
    }
    return rows;
  }, [query, recentProfileIds, eligible]);

  const allRows = useMemo<ProfileRow[]>(() => {
    const trimmed = query.trim();
    if (!trimmed) {
      const taken = new Set(recentRows.map((row) => row.profile.id));
      return eligible
        .filter((entry) => !taken.has(entry.id))
        .map((entry) => ({ profile: entry, ranges: [], group: 'all' }));
    }
    return rankItems(trimmed, eligible, (entry) => [
      entry.name,
      entry.id,
      entry.engine,
      entry.description ?? '',
      entry.when_to_use ?? '',
    ]).map((ranked) => ({ profile: ranked.item, ranges: ranked.ranges, group: 'all' }));
  }, [query, eligible, recentRows]);

  const rows = useMemo(
    () => [...recentRows, ...allRows].map((row) => ({
      ...row,
      ranges: labelRanges(row.profile.name || row.profile.id, query),
    })),
    [recentRows, allRows, query],
  );

  useEffect(() => {
    if (activeIndex < rows.length) return;
    setActiveIndex(rows.length ? rows.length - 1 : 0);
  }, [rows.length, activeIndex]);

  // Opening: reset the transient surfaces, apply the seed, and put focus where the keyboard flow
  // wants it. The draft itself is deliberately *not* reset — that is what survives Esc.
  useEffect(() => {
    if (!open) {
      wasOpen.current = false;
      return undefined;
    }
    if (wasOpen.current) return undefined;
    wasOpen.current = true;
    // A new open owns the form now: an older submit's resolution must never close or overwrite it.
    generation.current += 1;
    submitOwner.current = null;
    setSubmitting(false);
    openerRef.current = returnFocusTo
      ?? (typeof document !== 'undefined' && document.activeElement instanceof HTMLElement
        ? document.activeElement
        : null);
    if (seed && (seed.profileId || seed.task !== undefined || seed.cwd)) {
      setDraft((current) => {
        // A seed that switches Profile gets the exact same reset as picking one by hand: the old
        // profile's model, thinking level, approval mode, reviewer and MCP overrides do not apply.
        const base = seed.profileId && seed.profileId !== current.profileId
          ? draftForProfile(current, seed.profileId)
          : current;
        return {
          ...base,
          ...(seed.profileId ? { profileId: seed.profileId } : {}),
          ...(seed.task !== undefined ? { task: seed.task } : {}),
          ...(seed.cwd ? { cwd: seed.cwd } : {}),
        };
      });
    }
    setErrors({});
    setFailure(null);
    setPanel(null);
    setAdvancedOpen(false);
    setQuery('');
    setActiveIndex(0);
    const timer = setTimeout(() => {
      if (initialFocus === 'task') taskRef.current?.focus();
      else profileInputRef.current?.focus();
    }, 0);
    return () => clearTimeout(timer);
  }, [open, seed, initialFocus, returnFocusTo]);

  // A hub that answers after the dialog closes must not reopen it or update a stale preview.
  useEffect(() => () => {
    previewSeq.current += 1;
  }, []);

  // Closing returns focus to whoever opened the dialog, and invalidates any in-flight submit so a
  // late success cannot wipe the draft that survives Esc.
  useEffect(() => {
    if (open) return;
    generation.current += 1;
    const opener = openerRef.current;
    openerRef.current = null;
    if (opener && opener.isConnected) opener.focus();
  }, [open]);

  // A profile list that arrives after the dialog opened still gets a default selection.
  useEffect(() => {
    if (!open || draft.profileId || !eligible.length) return;
    const profileId = recentProfileIds?.find((id) => eligible.some((entry) => entry.id === id)) ?? eligible[0].id;
    setDraft((current) => current.profileId ? current : draftForProfile(current, profileId));
  }, [open, draft.profileId, eligible, recentProfileIds]);

  // Debounced, abortable preview. Task text is not a dependency: it never reaches the preview body.
  useEffect(() => {
    if (!open) {
      // Closed: invalidate the sequence so a port that ignores the abort still cannot write state.
      previewSeq.current += 1;
      setPreview(IDLE_PREVIEW);
      return undefined;
    }
    if (!draft.profileId) {
      previewSeq.current += 1;
      setPreview(IDLE_PREVIEW);
      return undefined;
    }
    const built = buildLaunch(draft, profile, engines, reviewerConfig);
    const localError = built.errors.extra_args
      ?? built.errors.compaction_threshold
      ?? built.errors.mcp_servers
      ?? built.errors.disabled_mcp_servers
      ?? built.errors.env;
    if (localError) {
      previewSeq.current += 1;
      setPreview({ status: 'error', reply: null, note: localError });
      return undefined;
    }
    const seq = previewSeq.current + 1;
    previewSeq.current = seq;
    // The inputs changed, so whatever is on screen describes a draft that no longer exists.
    setPreview(IDLE_PREVIEW);
    const controller = new AbortController();
    const timer = setTimeout(() => {
      ports.previewLaunch(built.preview, controller.signal)
        .then((reply) => {
          if (previewSeq.current !== seq) return;
          if (reply.ok === false) setPreview({ status: 'error', reply, note: (limit && reply.error) || previewDiagnostic(reply.error) });
          else setPreview({ status: 'ok', reply, note: '' });
        })
        .catch(() => {
          if (previewSeq.current !== seq) return;
          // No preview endpoint (or a transport blip): hide the line, keep launching.
          setPreview({ status: 'failed', reply: null, note: '' });
        });
    }, PREVIEW_DEBOUNCE_MS);
    return () => {
      clearTimeout(timer);
      controller.abort();
      // Even a port that resolves after abort finds a newer sequence and writes nothing.
      previewSeq.current += 1;
    };
  }, [
    open,
    draft.profileId,
    draft.cwd,
    draft.model,
    draft.thinkingLevel,
    draft.approvalMode,
    draft.reviewerOverride,
    draft.reviewerNotes,
    draft.maxAutoApprovals,
    draft.env,
    draft.extraArgs,
    draft.compactionThreshold,
    draft.mcpServers,
    draft.disabledMcpServers,
    draft.strictMcpConfig,
    draft.extraRoots,
    draft.autoPrefixes,
    profile,
    engines,
    reviewerConfig,
    ports,
  ]);

  if (!open) return null;

  const patch = (partial: Partial<LaunchDraft>): void => {
    generation.current += 1;
    setDraft((current) => ({ ...current, ...partial }));
    setErrors({});
    setFailure(null);
  };

  const openList = (): void => {
    setListOpen(true);
  };

  const closeList = (): void => {
    setListOpen(false);
    setQuery('');
  };

  const moveActive = (delta: number): void => {
    if (!rows.length) return;
    setActiveIndex((current) => (current + delta + rows.length) % rows.length);
  };

  const focusCwd = (): void => {
    const chip = chipRefs.current.find((element) => element !== null) ?? null;
    if (chips.length && chip) chip.focus();
    else cwdRef.current?.focus();
  };

  const focusProfileList = (): void => {
    listRef.current?.focus();
  };

  const selectProfile = (row: ProfileRow | undefined): void => {
    if (!row) return;
    generation.current += 1;
    setDraft((current) => draftForProfile(current, row.profile.id));
    setErrors({});
    setFailure(null);
    closeList();
    // The next key is a 1–9 CWD chip (or Enter on one): focus belongs on the chip strip.
    focusCwd();
  };

  const pickIndex = (index: number): boolean => {
    const row = rows[index];
    if (!row) return false;
    selectProfile(row);
    return true;
  };

  const applyChip = (cwd: string): void => {
    patch({ cwd });
    taskRef.current?.focus();
  };

  const togglePanel = (next: 'model' | 'thinking' | 'approval' | 'reviewer'): void => {
    closeList();
    setPanel((current) => (current === next ? null : next));
  };

  const resetOverrides = (): void => {
    generation.current += 1;
    setDraft((current) => ({
      ...current,
      model: '',
      thinkingLevel: '',
      approvalMode: null,
      // 恢复默认 re-inherits: a default-on Hub stays on without an explicit `enabled: true`.
      reviewerOverride: null,
      reviewerNotes: '',
      maxAutoApprovals: '',
    }));
    setPanel(null);
  };

  const focusField = (key: LaunchFieldKey | null): void => {
    if (!key) return;
    setTimeout(() => {
      const field = key === 'profile' ? profileInputRef.current : dialogRef.current?.querySelector<HTMLElement>(`[data-ql-field="${key}"]`);
      field?.focus();
    }, 0);
  };

  // Any profile may start without a task: an empty task opens the interactive session directly.
  const noBypass = Boolean(limit) && !profile?.bypass_approvals;
  const submit = async (queueIfFull = false): Promise<void> => {
    if (submitOwner.current !== null) return;
    const built = buildLaunch(draft, profile, engines, reviewerConfig);
    if (hasLaunchErrors(built.errors)) {
      setErrors(built.errors);
      const first = firstErrorField(built.errors);
      if (first && isAdvancedLaunchField(first)) setAdvancedOpen(true);
      focusField(first);
      return;
    }
    setErrors({});
    setFailure(null);
    // The request is bound to the generation it was built from: if the dialog is reopened, reseeded
    // or edited while this call is in flight, its answer describes a draft nobody is looking at.
    const token = generation.current;
    submitOwner.current = token;
    setSubmitting(true);
    previewSeq.current += 1;
    try {
      const outcome: LaunchOutcome = await ports.submitLaunch(
        built.request,
        queueIfFull ? { queueIfFull: true } : undefined,
      );
      if (generation.current !== token) {
        // Stale success is still a real session: report it, but never touch the newer draft.
        if (outcome.ok) onLaunched?.(launchedRecord(built.request, profile, outcome.session), outcome.session);
        return;
      }
      if (!outcome.ok) {
        setFailure(outcome.failure);
        return;
      }
      const record = launchedRecord(built.request, profile, outcome.session);
      setDraft((current) => draftAfterLaunch(current));
      setErrors({});
      setFailure(null);
      setAdvancedOpen(false);
      setPanel(null);
      setPreview(IDLE_PREVIEW);
      closeList();
      onLaunched?.(record, outcome.session);
      onClose();
    } catch {
      if (generation.current !== token) return;
      setFailure({ status: 0, code: 'network', message: '与 Hub 的连接失败，启动未发出' });
    } finally {
      if (submitOwner.current === token) {
        submitOwner.current = null;
        setSubmitting(false);
      }
    }
  };

  // An IME candidate confirmation also reports Enter/Escape/arrows; never act on those keystrokes.
  const composing = (event: JSX.TargetedKeyboardEvent<HTMLElement>): boolean => (
    event.isComposing || event.keyCode === 229
  );

  const onProfileKeyDown = (event: JSX.TargetedKeyboardEvent<HTMLInputElement>): void => {
    if (composing(event)) return;
    const { key } = event;
    if (key === 'ArrowDown' || key === 'ArrowUp') {
      event.preventDefault();
      // ↓ (or ↑) steps out of the text field and into the listbox; there digits are selection keys.
      if (listOpen) focusProfileList();
      else {
        openList();
        setTimeout(focusProfileList, 0);
      }
      return;
    }
    if (key === 'Enter') {
      event.preventDefault();
      if (listOpen) selectProfile(rows[activeIndex]);
      else openList();
      return;
    }
    if (key === 'Tab' && listOpen) closeList();
  };

  const onListKeyDown = (event: JSX.TargetedKeyboardEvent<HTMLDivElement>): void => {
    if (composing(event)) return;
    const { key } = event;
    if (key === 'ArrowDown' || key === 'ArrowUp') {
      event.preventDefault();
      moveActive(key === 'ArrowDown' ? 1 : -1);
      return;
    }
    if (key === 'Home' || key === 'End') {
      event.preventDefault();
      setActiveIndex(key === 'Home' ? 0 : Math.max(0, rows.length - 1));
      return;
    }
    if (key === 'Enter') {
      event.preventDefault();
      selectProfile(rows[activeIndex]);
      return;
    }
    if (key === 'Escape') {
      // Close only the listbox and hand typing back to the field; the dialog stays open.
      event.preventDefault();
      event.stopPropagation();
      closeList();
      profileInputRef.current?.focus();
      return;
    }
    if (key === 'Tab') {
      event.preventDefault();
      closeList();
      if (event.shiftKey) profileInputRef.current?.focus();
      else taskRef.current?.focus();
      return;
    }
    if (event.ctrlKey || event.metaKey || event.altKey) return;
    if (/^[1-9]$/.test(key)) {
      event.preventDefault();
      pickIndex(Number(key) - 1);
      return;
    }
    if (key === 'Backspace') {
      event.preventDefault();
      setQuery((current) => current.slice(0, -1));
      setActiveIndex(0);
      profileInputRef.current?.focus();
      return;
    }
    if (key.length === 1) {
      // Any other printable key belongs to the search field, not to the listbox.
      event.preventDefault();
      setQuery((current) => current + key);
      setActiveIndex(0);
      profileInputRef.current?.focus();
    }
  };

  const onChipKeyDown = (event: JSX.TargetedKeyboardEvent<HTMLButtonElement>, index: number): void => {
    if (composing(event)) return;
    const { key } = event;
    if (key === 'ArrowRight' || key === 'ArrowLeft') {
      event.preventDefault();
      const delta = key === 'ArrowRight' ? 1 : -1;
      const next = chipRefs.current[(index + delta + chips.length) % chips.length];
      next?.focus();
      return;
    }
    if (key === 'ArrowUp') {
      event.preventDefault();
      cwdRef.current?.focus();
      return;
    }
    if (key === 'Enter' || key === ' ') {
      const cwd = chips[index];
      if (!cwd) return;
      event.preventDefault();
      applyChip(cwd);
      return;
    }
    if (!event.ctrlKey && !event.metaKey && !event.altKey && /^[1-9]$/.test(key)) {
      const cwd = chips[Number(key) - 1];
      if (!cwd) return;
      event.preventDefault();
      applyChip(cwd);
    }
  };

  const onCwdKeyDown = (event: JSX.TargetedKeyboardEvent<HTMLInputElement>): void => {
    if (composing(event)) return;
    if (event.key === 'Enter' && !event.ctrlKey && !event.metaKey && !event.altKey) {
      event.preventDefault();
      taskRef.current?.focus();
      return;
    }
    if (event.key === 'ArrowDown' && !event.ctrlKey && !event.metaKey && !event.altKey) {
      event.preventDefault();
      focusCwd();
    }
    // Digits are text here: `1`–`9` must type, never pick a chip. Chip focus is where they select.
  };

  const onPillsKeyDown = (event: JSX.TargetedKeyboardEvent<HTMLDivElement>): void => {
    if (composing(event)) return;
    const keys = ['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown', 'Home', 'End'];
    if (!keys.includes(event.key)) return;
    const pills = Array.from(event.currentTarget.querySelectorAll<HTMLButtonElement>('[data-level]'));
    if (!pills.length) return;
    event.preventDefault();
    const current = Math.max(0, pills.findIndex((pill) => pill.getAttribute('aria-checked') === 'true'));
    let next = current;
    if (event.key === 'ArrowLeft' || event.key === 'ArrowUp') next = Math.max(0, current - 1);
    else if (event.key === 'ArrowRight' || event.key === 'ArrowDown') next = Math.min(pills.length - 1, current + 1);
    else if (event.key === 'Home') next = 0;
    else next = pills.length - 1;
    const target = pills[next];
    if (!target) return;
    patch({ thinkingLevel: target.dataset.level ?? '' });
    target.focus();
  };

  const onDialogKeyDown = (event: JSX.TargetedKeyboardEvent<HTMLDivElement>): void => {
    // A Chinese IME sends Enter/Escape (keyCode 229) to confirm a candidate; those are not commands.
    if (composing(event)) return;
    if (event.key === 'Escape') {
      event.preventDefault();
      event.stopPropagation();
      if (panel !== null) {
        setPanel(null);
        return;
      }
      if (listOpen) {
        closeList();
        return;
      }
      // Draft stays in memory; Esc never asks for confirmation.
      onClose();
      return;
    }
    if (event.key === 'Enter' && (event.ctrlKey || event.metaKey) && !event.altKey) {
      event.preventDefault();
      void submit();
      return;
    }
    if (event.altKey && !event.ctrlKey && !event.metaKey) {
      const key = event.key.toLowerCase();
      if (key === 'p') {
        event.preventDefault();
        // Alt+P is the explicit keyboard entry into the listbox, where 1–9 select a Profile.
        if (listOpen) focusProfileList();
        else {
          openList();
          setTimeout(focusProfileList, 0);
        }
        return;
      }
      if (key === 't') {
        event.preventDefault();
        taskRef.current?.focus();
        return;
      }
      if (key === 'd') {
        event.preventDefault();
        focusCwd();
        return;
      }
    }
    if (event.key === 'Tab') {
      const root = dialogRef.current;
      if (!root) return;
      const items = focusables(root);
      if (!items.length) return;
      const first = items[0];
      const last = items[items.length - 1];
      const active = document.activeElement;
      if (event.shiftKey && (active === first || active === root)) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && (active === last || active === root)) {
        event.preventDefault();
        first.focus();
      }
    }
  };

  const approvalText = approvalLabel(draft.approvalMode);
  const reviewerOn = effectiveReviewerEnabled(draft, profile, reviewerConfig);
  const reviewerOverridden = reviewerOn !== reviewerDefaultEnabled(profile, reviewerConfig);
  const previewReply = preview.status === 'ok' || preview.status === 'error' ? preview.reply : null;
  const previewBits: string[] = [];
  if (previewReply) {
    if (previewReply.model) previewBits.push(modelLabel(previewReply.model));
    if (previewReply.thinking_level) previewBits.push(`思考 ${previewReply.thinking_level}`);
    if (previewReply.approval_mode) {
      previewBits.push(`${approvalLabel(previewReply.approval_mode)} · ${previewReply.approval_source === 'session' ? '本次会话' : 'Profile'}`);
    }
    if (!previewBits.length) previewBits.push(limit && preview.status === 'error' ? '暂时不能启动' : '该 Profile 不使用模型与思考等级');
    const capacity = capacitySummary(previewReply.concurrency);
    if (capacity) previewBits.push(capacity);
  }
  const addedMcp = Object.keys(previewReply?.mcp_servers ?? {});
  const disabledMcp = previewReply?.disabled_mcp_servers ?? [];
  const mcpLine = previewReply && (addedMcp.length || disabledMcp.length || previewReply.strict_mcp_config)
    ? `MCP · ${previewReply.strict_mcp_config ? '仅加载本次指定集合' : '保留其他配置来源'} · 新增：${addedMcp.join('、') || '无'} · 禁用：${disabledMcp.join('、') || '无'}`
    : '';
  const previewCapacity = previewReply?.concurrency;
  const capacityNotice = previewCapacity?.at_capacity && draft.task.trim()
    ? limit ? '当前引擎并发已满，启动时可以选择加入队列。'
      : '当前引擎 / 分组并发已满，带任务的启动会被拒绝；可清空任务先打开空交互终端，或等已有轮次完成。'
    : '';
  const previewVisible = preview.status === 'ok' || preview.status === 'error' || preview.status === 'failed'
    ? Boolean(previewReply || preview.note)
    : false;

  const capacityFailure = failure && (failure.code === 'capacity_full' || failure.code === 'queue_full')
    ? failure
    : null;
  const showErrorBlock = Boolean(capacityFailure || failure || Object.keys(errors).length);

  const defaultModelLabel = (() => {
    const wanted = profile?.default_model || engines[String(profile?.engine ?? '')]?.default_model || '';
    if (!wanted) return 'Profile 默认';
    const entry = models.find((model) => model.id === wanted);
    const firstEnabled = models.find((model) => model.enabled !== false);
    return entry && entry.enabled === false
      ? `Profile 默认（${modelText(entry)} 已停用 → ${firstEnabled ? modelText(firstEnabled) : '无可用模型'}）`
      : `Profile 默认（${entry ? modelText(entry) : wanted}）`;
  })();

  return (
    <div
      class="modal-backdrop"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <div
        class="modal ql-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="ql-title"
        tabIndex={-1}
        ref={dialogRef}
        onKeyDown={onDialogKeyDown}
      >
        <header class="modal-head">
          <h3 class="modal-title" id="ql-title">
            <Icon href="#i-play" />启动 Sub-Agent
          </h3>
          <span class="grow" />
          <kbd>Esc</kbd>
          <button type="button" class="icon-btn" aria-label="关闭" onClick={onClose}>
            <Icon href="#i-x" />
          </button>
        </header>

        <div class="modal-body ql-body">
          <div
            class="field ql-profile"
            onFocusOut={(event) => {
              const next = event.relatedTarget;
              // Moving input ⇄ listbox stays inside the field; leaving it closes the listbox.
              if (next instanceof Node && event.currentTarget.contains(next)) return;
              if (listOpen) closeList();
            }}
          >
            <label class="field-label" for="ql-profile-input">Profile</label>
            <div class="ql-combo">
              <input
                id="ql-profile-input"
                ref={profileInputRef}
                class="ql-combo-input"
                role="combobox"
                aria-expanded={listOpen}
                aria-controls="ql-profile-list"
                aria-autocomplete="list"
                aria-activedescendant={listOpen && rows.length ? `ql-opt-${activeIndex}` : undefined}
                aria-invalid={errors.profile ? 'true' : undefined}
                aria-label="Profile"
                autoComplete="off"
                spellcheck={false}
                value={listOpen ? query : (profile?.name ?? '')}
                placeholder={profile?.name ?? '搜索 Profile'}
                onInput={(event) => {
                  setQuery(event.currentTarget.value);
                  setListOpen(true);
                  setActiveIndex(0);
                }}
                onFocus={() => {
                  if (!listOpen) openList();
                }}
                onKeyDown={onProfileKeyDown}
              />
              <span class="ql-combo-caret" aria-hidden="true">
                <Icon href="#i-chevron-down" />
              </span>
            </div>
            {listOpen ? (
              <div
                class="ql-list"
                id="ql-profile-list"
                role="listbox"
                aria-label="Profile"
                tabIndex={-1}
                ref={listRef}
                onKeyDown={onListKeyDown}
              >
                {rows.length === 0 ? (
                  <div class="ql-empty">没有匹配「{query.trim()}」的 Profile</div>
                ) : (
                  <>
                    {recentRows.length ? (
                      <div class="ql-group" role="group" aria-label="最近使用">
                        <div class="ql-group-label">最近使用</div>
                        {recentRows.map((row, index) => profileOption(row, index, index === activeIndex, setActiveIndex, selectProfile))}
                      </div>
                    ) : null}
                    {allRows.length ? (
                      <div class="ql-group" role="group" aria-label="全部">
                        <div class="ql-group-label">全部</div>
                        {allRows.map((row, index) => profileOption(
                          row,
                          recentRows.length + index,
                          recentRows.length + index === activeIndex,
                          setActiveIndex,
                          selectProfile,
                        ))}
                      </div>
                    ) : null}
                  </>
                )}
              </div>
            ) : null}
            {errors.profile ? <span class="field-error">{errors.profile}</span> : null}
            <span class="field-help">
              {profile?.engine ? `${profile.engine}${rules.tui ? ' · TUI' : ' · native'}` : '从已启用的 Profile 中选择'}
            </span>
          </div>

          <label class="field" data-ql-field="task">
            <span class="field-label">初始任务 <span class="opt">可选</span></span>
            <textarea
              ref={taskRef}
              rows={4}
              value={draft.task}
              placeholder="留空则直接进入交互界面 · Ctrl+Enter 启动"
              spellcheck={false}
              aria-invalid={errors.task ? 'true' : undefined}
              onInput={(event) => patch({ task: event.currentTarget.value })}
            />
            {errors.task ? <span class="field-error">{errors.task}</span> : null}
          </label>

          <div class="field" data-ql-field="cwd">
            <label class="field-label" for="ql-cwd-input">工作目录 <span class="opt">可选</span></label>
            <input
              id="ql-cwd-input"
              ref={cwdRef}
              type="text"
              class="mono-input"
              value={draft.cwd}
              placeholder={defaultCwd ? `默认：${defaultCwd}` : limit ? '默认：Profile 的工作目录' : '默认：Hub 当前目录'}
              spellcheck={false}
              aria-invalid={errors.cwd ? 'true' : undefined}
              onInput={(event) => patch({ cwd: event.currentTarget.value })}
              onKeyDown={onCwdKeyDown}
            />
            {chips.length ? (
              <div class="ql-cwd-chips" role="group" aria-label="最近使用的工作目录">
                {chips.map((cwd, index) => (
                  <button
                    key={cwd}
                    type="button"
                    class="ql-chip"
                    title={cwd}
                    ref={(element) => {
                      chipRefs.current[index] = element;
                    }}
                    onClick={() => applyChip(cwd)}
                    onKeyDown={(event) => onChipKeyDown(event, index)}
                  >
                    <span class="ql-chip-index" aria-hidden="true">{index + 1}</span>
                    {shortenCwd(cwd)}
                  </button>
                ))}
              </div>
            ) : null}
            {errors.cwd ? <span class="field-error">{errors.cwd}</span> : null}
          </div>

          <div class="ql-overrides" role="group" aria-label="本次启动覆盖">
            <span class="ql-engine">{profile?.engine ?? '—'}</span>
            <span class="ql-dot" aria-hidden="true">·</span>
            <button
              type="button"
              class="ql-ov"
              data-overridden={draft.model ? 'true' : undefined}
              aria-expanded={panel === 'model'}
              onClick={() => togglePanel('model')}
            >
              <span class="ql-ov-label">模型</span>
              {draft.model ? modelLabel(draft.model) : defaultModel ? modelText(defaultModel) : '默认'}
            </button>
            <button
              type="button"
              class="ql-ov"
              data-overridden={draft.thinkingLevel ? 'true' : undefined}
              aria-expanded={panel === 'thinking'}
              onClick={() => togglePanel('thinking')}
            >
              <span class="ql-ov-label">思考</span>
              {draft.thinkingLevel || (defaultLevel ? `默认 · ${defaultLevel}` : '默认')}
            </button>
            <button
              type="button"
              class="ql-ov"
              data-overridden={draft.approvalMode !== null ? 'true' : undefined}
              aria-expanded={panel === 'approval'}
              onClick={() => togglePanel('approval')}
            >
              <span class="ql-ov-label">审批</span>
              {approvalText}
            </button>
            <button
              type="button"
              class="ql-ov"
              data-overridden={reviewerOverridden ? 'true' : undefined}
              aria-expanded={panel === 'reviewer'}
              onClick={() => togglePanel('reviewer')}
            >
              <span class="ql-ov-label">审批代理</span>
              {reviewerOn ? '开' : '关'}
            </button>
          </div>

          {panel ? (
            <div class="ql-override-panel" role="group" aria-label="覆盖 Profile 默认">
              {rules.models ? (
                <>
                  <label class="field" data-ql-field="model">
                    <span class="field-label">模型</span>
                    <select
                      value={draft.model}
                      onChange={(event) => patch({ model: event.currentTarget.value, thinkingLevel: '' })}
                    >
                      <option value="">{defaultModelLabel}</option>
                      {models.filter((model) => model.enabled !== false).map((model) => (
                        <option key={model.id} value={model.id} title={model.note ?? undefined}>
                          {modelText(model) !== model.id ? `${modelText(model)} (${model.id})` : model.id}
                        </option>
                      ))}
                    </select>
                  </label>
                  <div class="field" data-ql-field="thinking">
                    <span class="field-label">思考等级</span>
                    <div class="level-pills" role="radiogroup" aria-label="思考等级" onKeyDown={onPillsKeyDown}>
                      <button
                        type="button"
                        class="level-pill"
                        role="radio"
                        data-level=""
                        aria-checked={draft.thinkingLevel === ''}
                        tabIndex={draft.thinkingLevel === '' ? 0 : -1}
                        onClick={() => patch({ thinkingLevel: '' })}
                      >
                        默认{defaultLevel ? ` · ${defaultLevel}` : ''}
                      </button>
                      {levels.map((level) => (
                        <button
                          key={level}
                          type="button"
                          class="level-pill"
                          role="radio"
                          data-level={level}
                          aria-checked={draft.thinkingLevel === level}
                          tabIndex={draft.thinkingLevel === level ? 0 : -1}
                          onClick={() => patch({ thinkingLevel: level })}
                        >
                          {level}
                        </button>
                      ))}
                    </div>
                    {limit && !levels.length && <input
                      type="text"
                      aria-label="指定思考等级"
                      value={draft.thinkingLevel}
                      placeholder="小写英文，例如 high。Hub 不检查模型是否支持"
                      spellcheck={false}
                      onInput={(event) => patch({ thinkingLevel: event.currentTarget.value.trim() })}
                    />}
                  </div>
                </>
              ) : null}

              {rules.approval ? (
                <div class="field" data-ql-field="approval">
                  <span class="field-label">本次会话审批</span>
                  <div class="ql-seg" role="group" aria-label="本次会话审批">
                    {APPROVAL_OPTIONS.map((option) => (
                      <button
                        key={option.label}
                        type="button"
                        class="ql-seg-btn"
                        aria-pressed={draft.approvalMode === option.value}
                        title={noBypass && option.value === 'bypass' ? '这个 Profile 不允许绕过审批' : option.hint}
                        disabled={noBypass && option.value === 'bypass'}
                        onClick={() => patch({ approvalMode: option.value })}
                      >
                        {option.label}
                      </button>
                    ))}
                  </div>
                </div>
              ) : null}

              {rules.reviewer ? (
                <div class="field" data-ql-field="reviewer">
                  <label class="switch">
                    <input
                      type="checkbox"
                      checked={reviewerOn}
                      onChange={(event) => patch({ reviewerOverride: event.currentTarget.checked })}
                    />
                    <span class="switch-track" />
                    <span class="field-label">启用自动审批代理 <span class="opt">仅本次会话</span></span>
                  </label>
                  <span class={reviewerHint.blocked ? 'field-help warn' : 'field-help'}>{reviewerHint.text}</span>
                </div>
              ) : null}

              <div class="ql-panel-foot">
                <button type="button" class="ql-link" onClick={resetOverrides}>恢复 Profile 默认</button>
              </div>
            </div>
          ) : null}

          <details
            class="lm-advanced ql-advanced"
            open={advancedOpen}
            onToggle={(event) => setAdvancedOpen(event.currentTarget.open)}
          >
            <summary>高级：标题 / 环境变量 / 启动参数 / 压缩 / MCP</summary>
            {limit && <p class="field-help">{limit.note}</p>}
              <label class="field" data-ql-field="title">
                <span class="field-label">会话标题 <span class="opt">可选</span></span>
                <input
                  type="text"
                  value={draft.title}
                  placeholder="留空则由引擎或任务首行决定"
                  spellcheck={false}
                  onInput={(event) => patch({ title: event.currentTarget.value })}
                />
              </label>

              <label class="field" data-ql-field="env">
                <span class="field-label">环境变量 <span class="opt">可选</span></span>
                <textarea
                  rows={2}
                  class="mono-input"
                  spellcheck={false}
                  value={draft.env}
                  disabled={Boolean(limit)}
                  placeholder="每行一个 KEY=VALUE（可覆盖 Profile 内置环境变量）"
                  onInput={(event) => patch({ env: event.currentTarget.value })}
                />
                {errors.env ? <span class="field-error">{errors.env}</span> : null}
              </label>

              {rules.extraArgs ? (
                <label class="field" data-ql-field="extra_args">
                  <span class="field-label">本次启动参数 <span class="opt">可选 · JSON 数组或空格分隔</span></span>
                  <textarea
                    rows={3}
                    class="mono-input"
                    spellcheck={false}
                    value={draft.extraArgs}
                    disabled={Boolean(limit)}
                    placeholder={'["-c", "mcp_servers.unused.enabled=false"]'}
                    onInput={(event) => patch({ extraArgs: event.currentTarget.value })}
                  />
                  <span class="field-help">追加到 Profile 参数后；模型、思考等级和审批使用上方选项。仅用于本次会话及其恢复。</span>
                  {errors.extra_args ? <span class="field-error">{errors.extra_args}</span> : null}
                </label>
              ) : null}

              {limit && EXTRA_ROOT_ENGINES.includes(engine) ? (
                <label class="field" data-ql-field="extra_roots">
                  <span class="field-label">额外可访问目录 <span class="opt">可选 · 每行一个</span></span>
                  <textarea
                    rows={2}
                    class="mono-input"
                    spellcheck={false}
                    value={draft.extraRoots}
                    onInput={(event) => patch({ extraRoots: event.currentTarget.value })}
                  />
                  <span class="field-help">只能选受信配置已经允许的目录。</span>
                </label>
              ) : null}

              {limit && PREFIX_ENGINES.includes(engine) ? (
                <label class="field" data-ql-field="auto_approve_once_prefixes">
                  <span class="field-label">放行前缀 <span class="opt">可选 · 每行一个</span></span>
                  <textarea
                    rows={2}
                    class="mono-input"
                    spellcheck={false}
                    value={draft.autoPrefixes}
                    placeholder="<程序的绝对路径> status"
                    onInput={(event) => patch({ autoPrefixes: event.currentTarget.value })}
                  />
                  <span class="field-help">以程序的绝对路径开头。符合的命令会直接批准一次，不再问人。</span>
                </label>
              ) : null}

              {!limit || V1_COMPACTION[engine] ? <label class="field" data-ql-field="compaction_threshold">
                <span class="field-label">自动压缩阈值 <span class="opt">可选</span></span>
                <input
                  type="text"
                  class="mono-input"
                  value={draft.compactionThreshold}
                  placeholder={limit ? V1_COMPACTION[engine] : '70% 或 200000'}
                  spellcheck={false}
                  onInput={(event) => patch({ compactionThreshold: event.currentTarget.value })}
                />
                <span class="field-help">{!limit ? '百分比（1–99%）或 token 数（≥1000）；留空使用引擎默认。'
                  : engine === 'claude' ? 'Claude 只接受百分比（1–99%）；留空使用引擎默认。'
                    : 'Codex 只接受 token 数（≥1000）；留空使用引擎默认。'}</span>
                {errors.compaction_threshold ? <span class="field-error">{errors.compaction_threshold}</span> : null}
              </label> : null}

              {rules.mcp ? (
                <div class="ql-mcp">
                  <div class="field" data-ql-field="mcp_servers">
                    <span class="field-label">本次 MCP 配置 <span class="opt">可选 · JSON 对象</span></span>
                    <textarea
                      rows={4}
                      class="mono-input"
                      spellcheck={false}
                      value={draft.mcpServers}
                      placeholder={'{"docs":{"url":"https://example.com/mcp"}}'}
                      onInput={(event) => patch({ mcpServers: event.currentTarget.value })}
                    />
                    <span class="field-help">{limit ? '只能填 url 和 headers。要用启动命令的服务器，请写在受信配置里。'
                      : 'HTTP：url、headers；stdio：command、args、env。同名配置遵循 Agent 的原生合并规则。'}</span>
                    {errors.mcp_servers ? <span class="field-error">{errors.mcp_servers}</span> : null}
                  </div>

                  {rules.disabledMcp ? (
                    <div class="field" data-ql-field="disabled_mcp_servers">
                      <span class="field-label">禁用服务器 <span class="opt">JSON 名称数组</span></span>
                      <textarea
                        rows={2}
                        class="mono-input"
                        spellcheck={false}
                        value={draft.disabledMcpServers}
                        placeholder={'["unused"]'}
                        onInput={(event) => patch({ disabledMcpServers: event.currentTarget.value })}
                      />
                      {errors.disabled_mcp_servers ? <span class="field-error">{errors.disabled_mcp_servers}</span> : null}
                    </div>
                  ) : null}

                  {rules.strictMcp ? (
                    <label class="ql-check" data-ql-field="strict_mcp_config">
                      <input
                        type="checkbox"
                        checked={draft.strictMcpConfig}
                        onChange={(event) => patch({ strictMcpConfig: event.currentTarget.checked })}
                      />
                      <span>仅加载本次指定 MCP</span>
                      <span class="field-help">Claude / 豆包：只加载本次指定的服务器；新增列表为空时不加载其他配置来源。企业策略仍然适用。</span>
                    </label>
                  ) : null}

                  {rules.codexMcpHint ? (
                    <span class="field-help">Codex 仅逐项禁用普通 MCP，不能据此排除插件或其他未知来源。</span>
                  ) : null}
                  {rules.doubaoMcpHint ? (
                    <span class="field-help">豆包 CLI 通过 Hub 会话级连接池代理 MCP，无继承来源，仅加载本次配置的服务器；不支持禁用列表。</span>
                  ) : null}
                  <span class="field-help">仅用于本次会话及恢复；连接与认证由 Agent 完成。{!limit && '高级选项可改用启动参数，不可同时重复配置 MCP。'}</span>
                </div>
              ) : null}

              {rules.reviewer && !limit ? (
                <>
                  <label class="field" data-ql-field="reviewer">
                    <span class="field-label">审批备注 <span class="opt">可选</span></span>
                    <textarea
                      rows={2}
                      class="mono-input"
                      spellcheck={false}
                      value={draft.reviewerNotes}
                      placeholder="告诉审批模型：哪些改动是本次任务允许的"
                      disabled={!reviewerOn}
                      onInput={(event) => patch({ reviewerNotes: event.currentTarget.value })}
                    />
                  </label>
                  <label class="field" data-ql-field="reviewer">
                    <span class="field-label">本会话自动审批上限 <span class="opt">可选 · 0–1000</span></span>
                    <input
                      type="number"
                      min={0}
                      max={1000}
                      step={1}
                      value={draft.maxAutoApprovals}
                      placeholder="留空使用全局上限"
                      disabled={!reviewerOn}
                      onInput={(event) => patch({ maxAutoApprovals: event.currentTarget.value })}
                    />
                    {errors.reviewer ? <span class="field-error">{errors.reviewer}</span> : null}
                  </label>
                </>
              ) : null}
          </details>

          {previewVisible ? (
            <div class="ql-preview" role="status" aria-live="polite">
              {preview.status === 'ok' || preview.status === 'error' ? (
                <div class="ql-preview-head">将运行：{previewBits.join(' · ')}</div>
              ) : null}
              {Boolean(previewReply?.notes?.length) && (
                <div class="ql-preview-note">Hub 将在启动时调整部分启动选项。</div>
              )}
              {mcpLine ? <div class="ql-preview-note">{mcpLine}</div> : null}
              {capacityNotice ? <div class="ql-preview-note ql-preview-warn">{capacityNotice}</div> : null}
              {preview.status === 'error' ? <div class="ql-preview-error">{preview.note}</div> : null}
            </div>
          ) : null}
        </div>

        {showErrorBlock ? (
          <div class="ql-error" role="alert">
            {capacityFailure ? (
              <div class="preview-capacity ql-capacity">
                <Icon href="#i-alert-triangle" className="icon icon-xs" />
                <div class="ql-capacity-body">
                  <strong class="ql-capacity-title">{capacityHeadline(capacityFailure)}</strong>
                  <span class="ql-capacity-facts">{capacityFacts(capacityFailure.capacity)}</span>
                  <div class="ql-capacity-actions">
                    {canJoinQueue(capacityFailure) ? (
                      <button
                        type="button"
                        class="btn btn-sm"
                        disabled={submitting}
                        onClick={() => void submit(true)}
                      >
                        加入队列
                      </button>
                    ) : null}
                    <button
                      type="button"
                      class="btn btn-sm btn-ghost"
                      onClick={() => {
                        ports.onOpenConcurrencySettings?.(capacityFailure.capacity?.engine || profile?.engine || '');
                        onClose();
                      }}
                    >
                      调整上限
                    </button>
                  </div>
                </div>
              </div>
            ) : null}
            {failure && !capacityFailure ? (
              <div class="ql-error-line">
                <Icon href="#i-x-circle" className="icon icon-xs" />
                {/* This Hub reports fixed codes, so its sentence cannot echo what was typed. */}
                <span>{(limit && failure.message) || hubDiagnostic(failure.message, '启动失败')}</span>
              </div>
            ) : null}
            {!failure && Object.keys(errors).length ? (
              <div class="ql-error-line">
                <Icon href="#i-alert-triangle" className="icon icon-xs" />
                <span>{errors[firstErrorField(errors) ?? 'profile'] ?? '启动参数有误，见上方提示'}</span>
              </div>
            ) : null}
          </div>
        ) : null}

        <footer class="modal-foot">
          <button type="button" class="btn btn-ghost" onClick={onClose}>取消</button>
          <button
            type="button"
            class="btn btn-primary btn-lg"
            aria-busy={submitting ? 'true' : 'false'}
            disabled={submitting || !profile}
            onClick={() => void submit()}
          >
            {submitting
              ? <span class="spinner spinner-12" aria-hidden="true" />
              : <Icon href="#i-play" />}
            启动 <kbd>Ctrl ↵</kbd>
          </button>
        </footer>
      </div>
    </div>
  );
}

function profileOption(
  row: ProfileRow,
  index: number,
  selected: boolean,
  setActiveIndex: (index: number) => void,
  select: (row: ProfileRow) => void,
): JSX.Element {
  const name = row.profile.name || row.profile.id;
  return (
    <div
      key={row.profile.id}
      id={`ql-opt-${index}`}
      class="ql-option"
      role="option"
      aria-selected={selected}
      data-id={row.profile.id}
      onMouseDown={(event) => event.preventDefault()}
      onMouseEnter={() => setActiveIndex(index)}
      onClick={() => select(row)}
    >
      <span class="ql-option-name">
        {highlightSegments(name, row.ranges).map((segment, at) => (
          segment.hit
            ? <mark key={at} class="cp-hit">{segment.text}</mark>
            : <span key={at}>{segment.text}</span>
        ))}
      </span>
      <span class="ql-option-id">{row.profile.id}</span>
      <span class="ql-option-engine">{row.profile.engine}</span>
      {index < 9 ? <kbd class="ql-option-key">{index + 1}</kbd> : null}
      {selected ? <span class="ql-option-enter">↵</span> : null}
    </div>
  );
}
