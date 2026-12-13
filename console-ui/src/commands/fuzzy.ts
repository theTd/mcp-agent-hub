/**
 * The one fuzzy matcher behind Quick Launch's profile search and the Ctrl+K palette.
 *
 * It is deterministic: the same query and text always produce the same score and the same ranges,
 * with no locale-, `Intl`- or HTML-dependent step. Scores are integers, so two equal matches compare
 * equal instead of differing in the last float bit.
 *
 * Highlighting is data, never markup: `highlightSegments` returns text runs with a `hit` flag and the
 * caller renders `<mark>` from them. Nothing here builds an HTML string, so no label can inject one.
 */

/** A `[start, end)` range in the *original* text, never split across a surrogate pair. */
export interface FuzzyRange {
  start: number;
  end: number;
}

export interface FuzzyMatch {
  score: number;
  ranges: readonly FuzzyRange[];
}

export interface FuzzySegment {
  text: string;
  hit: boolean;
}

export interface RankedItem<T> {
  item: T;
  score: number;
  /** Ranges into the field that won, for that field's own text. */
  ranges: readonly FuzzyRange[];
  /** Index of the field that produced the score. */
  field: number;
}

export interface RankOptions {
  /** Per-field multipliers, strongest first. Defaults to 8, 6, 4, 2, then 1. */
  weights?: readonly number[];
  limit?: number;
}

const NEG = -1_000_000;
const CHAR = 16;
const EXACT_CASE = 2;
const BOUNDARY = 12;
const CAMEL = 6;
const CONTIGUOUS = 18;
const PREFIX_BONUS = 24;
const EXACT_BONUS = 60;
const CONTIGUOUS_BLOCK_BONUS = 12;
const WHOLE_QUERY_BONUS = 120;
const LEADING_PENALTY_CAP = 8;
const GAP_PENALTY_CAP = 5;

const SEPARATORS = new Set([' ', '\t', '\n', '-', '_', '/', '\\', '.', ':', ',', '(', ')', '[', ']', '{', '}', '+', '|']);

function isUpper(char: string): boolean {
  return char.toLowerCase() !== char && char.toUpperCase() === char;
}

function charScore(text: string, index: number, want: string): number {
  const actual = text[index] ?? '';
  let score = CHAR;
  if (actual === want) score += EXACT_CASE;
  if (index === 0) {
    score += BOUNDARY;
  } else {
    const previous = text[index - 1] ?? '';
    if (SEPARATORS.has(previous)) score += BOUNDARY;
    else if (isUpper(actual)) score += CAMEL;
  }
  return score;
}

function gapPenalty(gap: number): number {
  return -2 * Math.min(gap, GAP_PENALTY_CAP);
}

function mergePositions(positions: readonly number[]): FuzzyRange[] {
  const sorted = [...positions].sort((left, right) => left - right);
  const ranges: FuzzyRange[] = [];
  for (const position of sorted) {
    const last = ranges[ranges.length - 1];
    if (last && position === last.end) last.end = position + 1;
    else if (last && position < last.end) continue;
    else ranges.push({ start: position, end: position + 1 });
  }
  return ranges;
}

interface TokenMatch {
  score: number;
  positions: number[];
}

interface FoldedText {
  /** The lowercased text the DP compares against. */
  folded: string;
  /** Folded index → index in the original text (UTF-16 code units), with an end sentinel. */
  map: number[];
}

/**
 * Lowercase one code point at a time, remembering where each lowered code unit came from: `İ`
 * lowercases to `i` + U+0307, so a folded index is not an index into the original text. Without the
 * map, `matchText('x', 'İX')` would highlight `İ` instead of `X`.
 */
function foldText(text: string): FoldedText {
  const parts: string[] = [];
  const map: number[] = [];
  let index = 0;
  for (const char of text) {
    const lower = char.toLowerCase();
    parts.push(lower);
    for (let offset = 0; offset < lower.length; offset += 1) map.push(index);
    index += char.length;
  }
  map.push(text.length);
  return { folded: parts.join(''), map };
}

/**
 * One whitespace-free token against one text. The DP keeps, for every token prefix, the best score
 * ending on each text index, so a contiguous run always wins over an equally long scattered match —
 * the preference is scored, not guessed by a greedy scan.
 */
function matchToken(token: string, text: string): TokenMatch | null {
  const foldedText = foldText(text);
  const foldedToken = foldText(token);
  const needle = foldedToken.folded;
  const haystack = foldedText.folded;
  const n = needle.length;
  const m = haystack.length;
  if (n === 0) return { score: 0, positions: [] };
  if (n > m) return null;

  const dp: number[][] = [];
  const from: number[][] = [];
  for (let row = 0; row < n; row += 1) {
    dp.push(new Array<number>(m).fill(NEG));
    from.push(new Array<number>(m).fill(-1));
  }

  for (let column = 0; column < m; column += 1) {
    if (haystack[column] !== needle[0]) continue;
    const at = foldedText.map[column];
    const want = token[foldedToken.map[0]] ?? '';
    dp[0][column] = charScore(text, at, want) - Math.min(at, LEADING_PENALTY_CAP);
  }

  for (let row = 1; row < n; row += 1) {
    for (let column = row; column < m; column += 1) {
      if (haystack[column] !== needle[row]) continue;
      let best = NEG;
      let bestFrom = -1;
      for (let previous = row - 1; previous < column; previous += 1) {
        const prior = dp[row - 1][previous];
        if (prior <= NEG / 2) continue;
        const gap = column - previous - 1;
        const value = prior + gapPenalty(gap) + (gap === 0 ? CONTIGUOUS : 0);
        if (value > best) {
          best = value;
          bestFrom = previous;
        }
      }
      if (bestFrom < 0) continue;
      const at = foldedText.map[column];
      const want = token[foldedToken.map[row]] ?? '';
      dp[row][column] = best + charScore(text, at, want);
      from[row][column] = bestFrom;
    }
  }

  let best = NEG;
  let end = -1;
  for (let column = n - 1; column < m; column += 1) {
    if (dp[n - 1][column] > best) {
      best = dp[n - 1][column];
      end = column;
    }
  }
  if (end < 0 || best <= NEG / 2) return null;

  const foldedPositions: number[] = [];
  let column = end;
  for (let row = n - 1; row >= 0; row -= 1) {
    foldedPositions.push(column);
    column = from[row][column];
  }
  foldedPositions.reverse();

  const start = foldedPositions[0];
  const span = end - start + 1;
  let score = best;
  if (span === n) score += start === 0 ? EXACT_BONUS : CONTIGUOUS_BLOCK_BONUS;
  else if (start === 0) score += PREFIX_BONUS;
  // A match that skips characters is cheaper than one that keeps the tail together.
  score -= span - n;
  // The caller slices the original text, so every position must be an original code-unit index.
  const positions = foldedPositions.map((position) => foldedText.map[position] ?? 0);
  return { score, positions };
}

/**
 * `null` means "no match", never an empty range list that a caller could mistake for a hit at 0.
 * An empty query matches everything with score 0 and no ranges.
 */
export function matchText(query: string, text: string): FuzzyMatch | null {
  const trimmed = query.trim();
  if (!trimmed) return { score: 0, ranges: [] };
  if (!text) return null;
  const tokens = trimmed.split(/\s+/).filter(Boolean);
  let score = 0;
  const positions: number[] = [];
  for (const token of tokens) {
    const tokenMatch = matchToken(token, text);
    if (!tokenMatch) return null;
    score += tokenMatch.score;
    positions.push(...tokenMatch.positions);
  }
  if (trimmed.toLowerCase() === text.toLowerCase()) score += WHOLE_QUERY_BONUS;
  return { score, ranges: mergePositions(positions) };
}

/** Convenience for a boolean predicate (no ranges needed). */
export function fuzzyMatches(query: string, text: string): boolean {
  return matchText(query, text) !== null;
}

function weightFor(index: number, weights?: readonly number[]): number {
  const explicit = weights?.[index];
  if (typeof explicit === 'number' && Number.isFinite(explicit) && explicit > 0) return explicit;
  return Math.max(1, 8 - index * 2);
}

function spanLength(ranges: readonly FuzzyRange[]): number {
  return ranges.reduce((total, range) => total + Math.max(0, range.end - range.start), 0);
}

/**
 * Rank `items` by their best matching field. Ties break on the tightest match, then the shortest
 * field, then the original order — the last one is what makes the list stable between keystrokes.
 */
export function rankItems<T>(
  query: string,
  items: readonly T[],
  readFields: (item: T) => readonly (string | null | undefined)[],
  options: RankOptions = {},
): RankedItem<T>[] {
  const trimmed = query.trim();
  const ranked: (RankedItem<T> & { order: number; length: number })[] = [];
  items.forEach((item, order) => {
    const fields = readFields(item);
    if (!trimmed) {
      ranked.push({ item, score: 0, ranges: [], field: 0, order, length: 0 });
      return;
    }
    let best: RankedItem<T> | null = null;
    let bestLength = 0;
    for (let index = 0; index < fields.length; index += 1) {
      const text = typeof fields[index] === 'string' ? String(fields[index]) : '';
      if (!text) continue;
      const match = matchText(trimmed, text);
      if (!match) continue;
      const score = match.score * weightFor(index, options.weights);
      if (best === null || score > best.score) {
        best = { item, score, ranges: match.ranges, field: index };
        bestLength = text.length;
      }
    }
    if (best !== null) {
      ranked.push({ item: best.item, score: best.score, ranges: best.ranges, field: best.field, order, length: bestLength });
    }
  });
  ranked.sort((left, right) => (
    right.score - left.score
    || spanLength(left.ranges) - spanLength(right.ranges)
    || left.length - right.length
    || left.order - right.order
  ));
  const limited = options.limit === undefined ? ranked : ranked.slice(0, Math.max(0, options.limit));
  return limited.map(({ item, score, ranges, field }) => ({ item, score, ranges, field }));
}

function clampRange(range: FuzzyRange, length: number): FuzzyRange | null {
  const start = Math.max(0, Math.min(range.start, length));
  const end = Math.max(0, Math.min(range.end, length));
  return end > start ? { start, end } : null;
}

function isHighSurrogate(code: number): boolean {
  return code >= 0xd800 && code <= 0xdbff;
}

function isLowSurrogate(code: number): boolean {
  return code >= 0xdc00 && code <= 0xdfff;
}

/** Move a cut point out of the middle of a surrogate pair, so an emoji is never split in two. */
function safeCut(text: string, index: number, direction: -1 | 1): number {
  let cut = index;
  while (cut > 0 && cut < text.length) {
    const before = text.charCodeAt(cut - 1);
    const after = text.charCodeAt(cut);
    if (!isHighSurrogate(before) || !isLowSurrogate(after)) break;
    cut += direction;
  }
  return cut;
}

/** Sort, clamp, merge overlapping ranges, and keep them clear of surrogate pairs. */
export function normalizeRanges(text: string, ranges: readonly FuzzyRange[]): FuzzyRange[] {
  const prepared = ranges
    .map((range) => clampRange(range, text.length))
    .filter((range): range is FuzzyRange => range !== null)
    .map((range) => ({
      start: safeCut(text, range.start, -1),
      end: safeCut(text, range.end, 1),
    }))
    .sort((left, right) => left.start - right.start || left.end - right.end);
  const merged: FuzzyRange[] = [];
  for (const range of prepared) {
    const last = merged[merged.length - 1];
    if (last && range.start <= last.end) last.end = Math.max(last.end, range.end);
    else merged.push({ ...range });
  }
  return merged;
}

/** Alternating plain/hit runs, ready for `<mark class="cp-hit">`. Never a string of markup. */
export function highlightSegments(text: string, ranges: readonly FuzzyRange[]): readonly FuzzySegment[] {
  if (!text) return [];
  const merged = normalizeRanges(text, ranges);
  if (!merged.length) return [{ text, hit: false }];
  const segments: FuzzySegment[] = [];
  let cursor = 0;
  for (const range of merged) {
    if (range.start > cursor) segments.push({ text: text.slice(cursor, range.start), hit: false });
    segments.push({ text: text.slice(range.start, range.end), hit: true });
    cursor = range.end;
  }
  if (cursor < text.length) segments.push({ text: text.slice(cursor), hit: false });
  return segments;
}
