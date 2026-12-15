/**
 * Bounded, dependency-free line diff used by the routing preset editor.
 *
 * Switching away from a dirty preset draft asks before discarding it and shows what the draft
 * would lose/change relative to the target. Both the input and the rendered rows are capped so a
 * 10k-line instruction block cannot freeze the page or bloat the DOM.
 */
import type { JSX } from 'preact';
import { useMemo } from 'preact/hooks';

export type PresetDiffKind = 'same' | 'add' | 'del' | 'gap';

export interface PresetDiffRow {
  kind: PresetDiffKind;
  text: string;
  oldLine: number | null;
  newLine: number | null;
  /** Lines collapsed into a `gap` row. */
  count?: number;
}

export interface PresetDiffStats {
  rows: PresetDiffRow[];
  totalRows: number;
  added: number;
  removed: number;
  oldTotal: number;
  newTotal: number;
  truncatedInput: boolean;
  truncatedRows: boolean;
}

export const PRESET_DIFF_MAX_INPUT_LINES = 400;
export const PRESET_DIFF_MAX_ROWS = 120;

interface InputLines {
  lines: string[];
  total: number;
}

function splitLines(text: string, maxLines: number): InputLines {
  if (!text) return { lines: [], total: 0 };
  const normalized = text.replace(/\r\n?/g, '\n');
  const all = normalized.split('\n');
  // A trailing newline is a terminator, not an extra blank rule line.
  if (all.length > 1 && all[all.length - 1] === '') all.pop();
  return { lines: all.slice(0, maxLines), total: all.length };
}

interface RawRow {
  kind: 'same' | 'add' | 'del';
  text: string;
  oldLine: number | null;
  newLine: number | null;
}

/** Longest-common-subsequence line diff over two capped line arrays. */
function rawDiff(oldLines: string[], newLines: string[]): RawRow[] {
  const n = oldLines.length;
  const m = newLines.length;
  const width = m + 1;
  const dp = new Uint32Array((n + 1) * width);
  for (let i = n - 1; i >= 0; i -= 1) {
    for (let j = m - 1; j >= 0; j -= 1) {
      if (oldLines[i] === newLines[j]) {
        dp[i * width + j] = dp[(i + 1) * width + j + 1] + 1;
      } else {
        const down = dp[(i + 1) * width + j];
        const right = dp[i * width + j + 1];
        dp[i * width + j] = down >= right ? down : right;
      }
    }
  }

  const rows: RawRow[] = [];
  let i = 0;
  let j = 0;
  let oldLine = 1;
  let newLine = 1;
  while (i < n && j < m) {
    if (oldLines[i] === newLines[j]) {
      rows.push({ kind: 'same', text: oldLines[i], oldLine, newLine });
      i += 1;
      j += 1;
      oldLine += 1;
      newLine += 1;
    } else if (dp[(i + 1) * width + j] >= dp[i * width + j + 1]) {
      rows.push({ kind: 'del', text: oldLines[i], oldLine, newLine: null });
      i += 1;
      oldLine += 1;
    } else {
      rows.push({ kind: 'add', text: newLines[j], oldLine: null, newLine });
      j += 1;
      newLine += 1;
    }
  }
  while (i < n) {
    rows.push({ kind: 'del', text: oldLines[i], oldLine, newLine: null });
    i += 1;
    oldLine += 1;
  }
  while (j < m) {
    rows.push({ kind: 'add', text: newLines[j], oldLine: null, newLine });
    j += 1;
    newLine += 1;
  }
  return rows;
}

/** Keep two lines of context around changes and collapse long unchanged runs. */
function compactRows(rows: RawRow[]): PresetDiffRow[] {
  const out: PresetDiffRow[] = [];
  let index = 0;
  while (index < rows.length) {
    const row = rows[index];
    if (row.kind !== 'same') {
      out.push(row);
      index += 1;
      continue;
    }
    let end = index;
    while (end < rows.length && rows[end].kind === 'same') end += 1;
    const run = rows.slice(index, end);
    if (run.length <= 6) {
      out.push(...run);
    } else {
      out.push(...run.slice(0, 2));
      const omitted = run.length - 4;
      out.push({
        kind: 'gap',
        text: `… 省略 ${omitted} 行未改动`,
        oldLine: null,
        newLine: null,
        count: omitted,
      });
      out.push(...run.slice(-2));
    }
    index = end;
  }
  return out;
}

export function diffPresetText(
  current: string,
  target: string,
  options: { maxInputLines?: number; maxRows?: number } = {},
): PresetDiffStats {
  const maxInputLines = Math.max(1, options.maxInputLines ?? PRESET_DIFF_MAX_INPUT_LINES);
  const maxRows = Math.max(1, options.maxRows ?? PRESET_DIFF_MAX_ROWS);
  const before = splitLines(current, maxInputLines);
  const after = splitLines(target, maxInputLines);
  const raw = rawDiff(before.lines, after.lines);
  let added = 0;
  let removed = 0;
  for (const row of raw) {
    if (row.kind === 'add') added += 1;
    else if (row.kind === 'del') removed += 1;
  }
  const truncatedInput = before.total > before.lines.length || after.total > after.lines.length;
  const compacted = added === 0 && removed === 0 ? [] : compactRows(raw);
  const totalRows = compacted.length;
  const rows = compacted.slice(0, maxRows);
  return {
    rows,
    totalRows,
    added,
    removed,
    oldTotal: before.total,
    newTotal: after.total,
    truncatedInput,
    truncatedRows: totalRows > rows.length,
  };
}

export interface PresetDiffProps {
  current: string;
  target: string;
  currentLabel?: string;
  targetLabel?: string;
  maxInputLines?: number;
  maxRows?: number;
}

export function PresetDiff({
  current,
  target,
  currentLabel = '当前草稿',
  targetLabel = '目标预设',
  maxInputLines,
  maxRows,
}: PresetDiffProps): JSX.Element {
  const diff = useMemo(
    () => diffPresetText(current, target, { maxInputLines, maxRows }),
    [current, target, maxInputLines, maxRows],
  );
  const identical = diff.added === 0 && diff.removed === 0 && !diff.truncatedInput;
  const sign = (kind: PresetDiffKind): string => {
    if (kind === 'add') return '+';
    if (kind === 'del') return '−';
    if (kind === 'gap') return '…';
    return ' ';
  };
  return (
    <div class="rp-diff" data-empty={diff.rows.length === 0 ? 'true' : 'false'}>
      <div class="rp-diff-head">
        <span class="rp-diff-title">行级差异</span>
        <span class="rp-diff-stat" aria-label={`新增 ${diff.added} 行，删除 ${diff.removed} 行`}>
          <span class="rp-diff-add">+{diff.added}</span>
          <span class="rp-diff-del">−{diff.removed}</span>
        </span>
        <span class="rp-diff-side" title={`${currentLabel} → ${targetLabel}`}>
          {currentLabel} → {targetLabel}
        </span>
      </div>
      {diff.rows.length === 0 ? (
        <p class="rp-diff-empty">
          {identical ? '规则文本没有行级差异。' : '已比较的范围内没有行级差异。'}
        </p>
      ) : (
        <ol class="rp-diff-rows">
          {diff.rows.map((row, index) => (
            <li class="rp-diff-row" data-kind={row.kind} key={`${index}-${row.kind}`}>
              <span class="rp-diff-sign" aria-hidden="true">{sign(row.kind)}</span>
              <span class="rp-diff-num" aria-hidden="true">{row.oldLine ?? ''}</span>
              <span class="rp-diff-num" aria-hidden="true">{row.newLine ?? ''}</span>
              <code class="rp-diff-text">{row.text || ' '}</code>
            </li>
          ))}
        </ol>
      )}
      {(diff.truncatedInput || diff.truncatedRows) && (
        <p class="rp-diff-note">
          {diff.truncatedInput
            ? `规则较长（共 ${diff.oldTotal}/${diff.newTotal} 行），只比较前 ${Math.max(1, maxInputLines ?? PRESET_DIFF_MAX_INPUT_LINES)} 行。`
            : ''}
          {diff.truncatedRows
            ? `共 ${diff.totalRows} 行差异，只显示前 ${diff.rows.length} 行。`
            : ''}
        </p>
      )}
    </div>
  );
}
