/**
 * The fuzzy matcher: subsequence semantics, deterministic scoring, and data-only highlighting.
 *
 * The matcher is the only shared piece between Quick Launch's profile search and the Ctrl+K palette,
 * so these tests pin the properties both surfaces rely on: a miss is `null` (never an empty hit),
 * contiguous runs beat scattered ones, equal inputs compare equal, and highlight ranges never split
 * a surrogate pair and never produce markup.
 */
import { describe, expect, it } from 'vitest';

import {
  fuzzyMatches,
  highlightSegments,
  matchText,
  normalizeRanges,
  rankItems,
} from '../../src/commands/fuzzy';
import type { FuzzyRange } from '../../src/commands/fuzzy';

function splitsSurrogate(text: string, range: FuzzyRange): boolean {
  const before = text.charCodeAt(range.start - 1);
  const after = text.charCodeAt(range.start);
  const high = before >= 0xd800 && before <= 0xdbff;
  const low = after >= 0xdc00 && after <= 0xdfff;
  return high && low;
}

describe('matchText', () => {
  it('treats an empty query as "match everything" with no ranges', () => {
    expect(matchText('', 'anything')).toEqual({ score: 0, ranges: [] });
    expect(matchText('   ', 'anything')).toEqual({ score: 0, ranges: [] });
  });

  it('matches a subsequence and reports the hit characters', () => {
    const match = matchText('cdx', 'codex');
    expect(match).not.toBeNull();
    expect(match?.ranges).toEqual([
      { start: 0, end: 1 },
      { start: 2, end: 3 },
      { start: 4, end: 5 },
    ]);
  });

  it('returns null when the text cannot contain the query in order', () => {
    expect(matchText('zzz', 'codex')).toBeNull();
    expect(matchText('codexx', 'codex')).toBeNull();
    expect(matchText('abc', '')).toBeNull();
  });

  it('prefers a contiguous run over an equally long scattered match', () => {
    const contiguous = matchText('code', 'codex launcher');
    const scattered = matchText('code', 'c-o-d-e launcher');
    expect(contiguous).not.toBeNull();
    expect(scattered).not.toBeNull();
    expect(contiguous!.score).toBeGreaterThan(scattered!.score);
  });

  it('rewards a prefix and an exact match above a mid-string hit', () => {
    const prefix = matchText('codex', 'codex launcher');
    const middle = matchText('codex', 'the codex launcher');
    const exact = matchText('codex', 'codex');
    expect(prefix!.score).toBeGreaterThan(middle!.score);
    expect(exact!.score).toBeGreaterThan(prefix!.score);
  });

  it('scores word boundaries and camel humps above a plain interior run', () => {
    const boundary = matchText('lp', 'codex-launcher-pro');
    const interior = matchText('lp', 'codexlauncherpro');
    expect(boundary!.score).toBeGreaterThan(interior!.score);
  });

  it('is case-insensitive but rewards the exact case', () => {
    const exact = matchText('Codex', 'Codex');
    const folded = matchText('codex', 'Codex');
    expect(exact!.score).toBeGreaterThan(folded!.score);
  });

  it('ANDs whitespace-separated tokens and merges their ranges', () => {
    const match = matchText('cd launch', 'Codex Launcher');
    expect(match).not.toBeNull();
    expect(matchText('cd nope', 'Codex Launcher')).toBeNull();
    const merged = normalizeRanges('Codex Launcher', match!.ranges);
    expect(merged.every((range, index) => index === 0 || range.start > merged[index - 1].end)).toBe(true);
  });

  it('is deterministic for the same query and text', () => {
    expect(matchText('gpt 62', 'gpt-6.2-sol')).toEqual(matchText('gpt 62', 'gpt-6.2-sol'));
  });

  it('backs the boolean predicate', () => {
    expect(fuzzyMatches('cdx', 'codex')).toBe(true);
    expect(fuzzyMatches('cdx', 'claude')).toBe(false);
  });
});

describe('highlightSegments', () => {
  it('returns the whole text as one plain run when there are no ranges', () => {
    expect(highlightSegments('Codex', [])).toEqual([{ text: 'Codex', hit: false }]);
    expect(highlightSegments('', [])).toEqual([]);
  });

  it('reconstructs the original text and flags exactly the ranges', () => {
    const text = 'Codex Launcher';
    const segments = highlightSegments(text, [
      { start: 0, end: 2 },
      { start: 6, end: 8 },
    ]);
    expect(segments.map((segment) => segment.text).join('')).toBe(text);
    expect(segments.filter((segment) => segment.hit).map((segment) => segment.text)).toEqual(['Co', 'La']);
  });

  it('never emits markup, even when the text contains angle brackets', () => {
    const text = '<b>codex</b>';
    const segments = highlightSegments(text, [{ start: 3, end: 8 }]);
    expect(segments.map((segment) => segment.text).join('')).toBe(text);
    expect(segments.some((segment) => segment.hit && segment.text === 'codex')).toBe(true);
    expect(segments.every((segment) => !segment.text.includes('<mark'))).toBe(true);
  });

  it('keeps cuts out of the middle of a surrogate pair', () => {
    const text = '😀 codex';
    const segments = highlightSegments(text, [{ start: 0, end: 1 }]);
    expect(segments.map((segment) => segment.text).join('')).toBe(text);
    for (const segment of highlightSegments(text, [{ start: 1, end: 2 }])) {
      expect(segment.text.length).toBeGreaterThan(0);
    }
  });
});

describe('normalizeRanges', () => {
  it('sorts, clamps and merges overlapping ranges', () => {
    expect(normalizeRanges('abcdef', [
      { start: 3, end: 5 },
      { start: 0, end: 2 },
      { start: 1, end: 4 },
      { start: 9, end: 12 },
    ])).toEqual([{ start: 0, end: 5 }]);
  });

  it('drops empty and inverted ranges', () => {
    expect(normalizeRanges('abc', [{ start: 2, end: 2 }, { start: 2, end: 1 }])).toEqual([]);
  });

  it('moves a range boundary off a surrogate pair', () => {
    const text = '😀x';
    const ranges = normalizeRanges(text, [{ start: 1, end: 2 }]);
    expect(ranges).toHaveLength(1);
    expect(splitsSurrogate(text, ranges[0])).toBe(false);
  });
});

describe('rankItems', () => {
  const items = [
    { id: 'a', name: 'Claude Code', engine: 'claude' },
    { id: 'b', name: 'Codex', engine: 'codex' },
    { id: 'c', name: 'PowerShell', engine: 'pwsh' },
  ];
  const fields = (item: { id: string; name: string; engine: string }): string[] => [item.name, item.id, item.engine];

  it('returns every item in input order for an empty query', () => {
    const ranked = rankItems('', items, fields);
    expect(ranked.map((entry) => entry.item.id)).toEqual(['a', 'b', 'c']);
    expect(ranked.every((entry) => entry.score === 0 && entry.ranges.length === 0)).toBe(true);
  });

  it('drops non-matching items and keeps the best field', () => {
    const ranked = rankItems('codex', items, fields);
    expect(ranked.map((entry) => entry.item.id)).toEqual(['b']);
    expect(ranked[0].field).toBe(0);
  });

  it('weights earlier fields above later ones', () => {
    const ranked = rankItems('ab', [
      { name: 'ab', id: 'x' },
      { name: 'x', id: 'ab' },
    ], (item) => [item.name, item.id]);
    expect(ranked[0].item.name).toBe('ab');
    expect(ranked[0].score).toBeGreaterThan(ranked[1].score);
  });

  it('breaks ties by original order so the list is stable', () => {
    const ranked = rankItems('same', [
      { id: 'first', name: 'same' },
      { id: 'second', name: 'same' },
    ], (item) => [item.name]);
    expect(ranked.map((entry) => entry.item.id)).toEqual(['first', 'second']);
  });

  it('honours an explicit limit and per-field weights', () => {
    const limited = rankItems('codex', items, fields, { limit: 1 });
    expect(limited).toHaveLength(1);
    const weighted = rankItems('codex', items, fields, { weights: [1, 1, 20] });
    expect(weighted[0].item.id).toBe('b');
  });

  it('is deterministic across calls', () => {
    expect(rankItems('code', items, fields)).toEqual(rankItems('code', items, fields));
  });
});

describe('Unicode case folding', () => {
  it('maps folded indices back to the original text (İX → X)', () => {
    const match = matchText('x', 'İX');
    expect(match).not.toBeNull();
    expect(match!.ranges).toEqual([{ start: 1, end: 2 }]);
    expect(highlightSegments('İX', match!.ranges).filter((segment) => segment.hit).map((segment) => segment.text))
      .toEqual(['X']);
  });

  it('keeps ranges aligned after a lowercase expansion (İXcodex)', () => {
    const text = 'İXcodex';
    const match = matchText('codex', text);
    expect(match).not.toBeNull();
    expect(match!.ranges).toEqual([{ start: 2, end: 7 }]);
    expect(text.slice(2, 7)).toBe('codex');
  });

  it('highlights a dotted capital I query without drift (İstanbul)', () => {
    const text = 'İstanbul';
    const match = matchText('stanbul', text);
    expect(match).not.toBeNull();
    expect(match!.ranges).toEqual([{ start: 1, end: 8 }]);
    expect(text.slice(1, 8)).toBe('stanbul');
    expect(highlightSegments(text, match!.ranges).map((segment) => segment.text).join('')).toBe(text);
  });

  it('still rewards the exact case for plain ASCII after folding', () => {
    expect(matchText('Codex', 'Codex')!.score).toBeGreaterThan(matchText('codex', 'Codex')!.score);
  });
});
