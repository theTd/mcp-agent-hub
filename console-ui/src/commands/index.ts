/**
 * The Slice 3C-UI public surface: three surfaces, their ports and models, and the one fuzzy matcher.
 *
 * A host imports from here only; every prop type is re-exported so the wire layer can build the
 * adapters without reaching into a component file.
 */
export { QuickLaunchModal } from './QuickLaunchModal';
export { CommandPalette } from './CommandPalette';
export { ShortcutSheet } from './ShortcutSheet';

export * from './types';

export {
  fuzzyMatches,
  highlightSegments,
  matchText,
  normalizeRanges,
  rankItems,
} from './fuzzy';
export type { FuzzyMatch, FuzzyRange, FuzzySegment, RankedItem, RankOptions } from './fuzzy';
